from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from filelock import FileLock
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker


class Database:
    def __init__(self, settings):
        self.settings = settings
        self.engine = create_engine(settings.database_url.get_secret_value(), pool_pre_ping=True, hide_parameters=True)
        if self.engine.dialect.name == "sqlite":
            self.lock_root = Path(self.engine.url.database).resolve().parent
            self.lock_root.mkdir(parents=True, exist_ok=True)
            event.listen(self.engine, "connect", self._configure_sqlite)
        elif self.engine.dialect.name != "postgresql":
            raise ValueError("DATABASE_URL must point to SQLite or PostgreSQL.")
        self.session = sessionmaker(self.engine, expire_on_commit=False)

    @staticmethod
    def _configure_sqlite(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA recursive_triggers=ON")
        connection.execute("PRAGMA busy_timeout=5000")

    @contextmanager
    def lock(self, name):
        digest = sha256(name.encode()).digest()
        if self.engine.dialect.name == "postgresql":
            key = int.from_bytes(digest[:8], "big", signed=True)
            with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
                try:
                    yield
                finally:
                    connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
        else:
            with FileLock(self.lock_root / f".search-bot-{digest.hex()[:32]}.lock", timeout=60):
                yield

    def migration_config(self, connection):
        from alembic.config import Config

        config = Config()
        config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
        config.attributes["connection"] = connection
        return config

    def migrate(self):
        from alembic import command

        with self.lock("migrations"), self.engine.begin() as connection:
            command.upgrade(self.migration_config(connection), "head")

