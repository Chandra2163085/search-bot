from contextlib import contextmanager

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver


class EncryptedCheckpointSerializer:
    def __init__(self, cipher):
        self.cipher = cipher
        self.codec = JsonPlusSerializer()

    def dumps_typed(self, value):
        kind, data = self.codec.dumps_typed(value)
        return "fernet", self.cipher.encrypt(kind.encode() + b"\0" + data)

    def loads_typed(self, value):
        kind, data = value
        if kind != "fernet":
            raise ValueError("Unexpected checkpoint format.")
        codec, payload = self.cipher.decrypt(data).split(b"\0", 1)
        return self.codec.loads_typed((codec.decode(), payload))


@contextmanager
def checkpointer(db):
    import sqlite3
    from contextlib import closing

    settings = db.settings
    serializer = EncryptedCheckpointSerializer(settings.cipher())
    if db.engine.dialect.name == "postgresql":
        settings.require("checkpoint_dsn")
        with PostgresSaver.from_conn_string(
            settings.checkpoint_dsn.get_secret_value(), serde=serializer
        ) as saver:
            with db.lock("checkpoints-setup"):
                saver.setup()
            yield saver
    else:
        settings.require("checkpoint_path")
        path = settings.checkpoint_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, check_same_thread=False, timeout=30)) as connection:
            yield SqliteSaver(connection, serde=serializer)

