import json
import re
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from docx import Document
from pypdf import PdfReader
from sqlalchemy import update

from .models import Resume, User

MAX_RESUME_BYTES = 10 * 1024 * 1024
MIME_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
}


def parse_text(data, suffix):
    if suffix == ".pdf":
        return "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(data)).pages)
    if suffix == ".docx":
        return "\n".join(p.text for p in Document(BytesIO(data)).paragraphs)
    if suffix == ".txt":
        return data.decode("utf-8-sig")
    raise ValueError("Use a PDF, DOCX or UTF-8 text resume.")


def parse_profile(text, user):
    links = re.findall(r"https?://[^\s<>]+", text)
    parts = user.full_name.split()
    match = re.search(r"(?im)^\s*(?:technical\s+)?skills\s*(?::[ \t]*|\r?\n)([^\r\n]+)", text)
    skills = [value.strip() for value in re.split(r"[,|•;]", match[1]) if value.strip()] if match else []
    return {
        "full_name": user.full_name, "first_name": parts[0], "last_name": " ".join(parts[1:]),
        "email": user.email,
        "phone": next(iter(re.findall(r"(?<!\w)(?:\+\d{1,3}[ .-]?)?\d[\d ().-]{8,}\d", text)), ""),
        "linkedin": next((url for url in links if "linkedin.com/" in url.lower()), ""),
        "github": next((url for url in links if "github.com/" in url.lower()), ""),
        "skills": skills,
    }


def import_resume(db, user_id, file, overrides=None):
    with file.open("rb") as stream:
        data = stream.read(MAX_RESUME_BYTES + 1)
    return import_resume_bytes(db, user_id, file.name, data, overrides)


def import_resume_bytes(db, user_id, file_name, data, overrides=None):
    file = Path(file_name)
    if not data or len(data) > MAX_RESUME_BYTES:
        raise ValueError("Resume size must be between 1 byte and 10 MiB.")
    raw = parse_text(data, file.suffix.lower())
    if not raw.strip():
        raise ValueError("Resume has no extractable text.")
    cipher = db.settings.cipher()
    storage = (db.settings.data_dir / "resumes" / f"{uuid4().hex}.enc").resolve()
    with db.lock(f"resume:{user_id}"):
        storage.parent.mkdir(parents=True, exist_ok=True)
        try:
            with db.session.begin() as session:
                user = session.get(User, user_id)
                if user is None:
                    raise ValueError("Unknown user.")
                profile = parse_profile(raw, user) | (overrides or {})
                session.execute(update(Resume).where(Resume.user_id == user_id).values(is_active=False))
                storage.write_bytes(cipher.encrypt(data))
                resume = Resume(
                    user_id=user_id, file_name=file.name, storage_path=str(storage),
                    raw_text=cipher.encrypt(raw.encode()).decode(),
                    parsed_profile_json={"encrypted": cipher.encrypt(json.dumps(profile).encode()).decode()},
                )
                session.add(resume)
                session.flush()
                return resume.id
        except Exception:
            storage.unlink(missing_ok=True)
            raise


def read_profile(db, resume):
    return json.loads(db.settings.cipher().decrypt(resume.parsed_profile_json["encrypted"]))


def resume_payload(db, resume):
    return {
        "name": resume.file_name,
        "mimeType": MIME_TYPES[Path(resume.file_name).suffix.lower()],
        "buffer": db.settings.cipher().decrypt(Path(resume.storage_path).read_bytes()),
    }

