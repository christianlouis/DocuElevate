"""Start DocuElevate as a real server with two family members, for ``test_privacy_live_e2e.py``.

Run as ``python -m tests.live_privacy_app <port>``. All settings come from the environment that the test
fixture prepares: a file database, real Meilisearch and Qdrant addresses and a stub AI endpoint. Background tasks run
inside the request, so a privacy change has reached both search indexes when the response arrives.
"""

import json
import sys

import uvicorn

from app.celery_app import celery
from app.database import SessionLocal, init_db
from app.main import app
from app.models import FileRecord, LocalUser, UserProfile
from app.utils.local_auth import hash_password
from app.utils.meilisearch_client import index_documents
from app.utils.tribe_scope import ensure_tribe_membership
from app.utils.vector_index import QdrantVectorIndex

PASSWORD = "Family-Test-2026!"  # noqa: S105 - throwaway account of a throwaway database
TRIBE = "tribe-live"
OTHER_TRIBE = "tribe-other"

# (key, owner, tribe, text). Every document carries a nonsense word that nothing else contains.
DOCUMENTS = [
    ("flight", "christian", TRIBE, "Buchung Flug nach Lissabon zebraflug"),
    ("lab", "christian", TRIBE, "Arztbrief Laborbericht zebralabor"),
    ("letter", "christian", TRIBE, "Brief von Svetlana zebrabrief"),
    ("shared", "christian", TRIBE, "Mietvertrag Garage zebragarage"),
    ("julia-school", "julia", TRIBE, "Stundenplan Volkshochschule zebrakurs"),
    ("julia-clinic", "julia", TRIBE, "Rechnung der Klinik zebraklinik"),
    ("stranger", "stranger", OTHER_TRIBE, "Vertrag eines fremden Tribes zebrafremd"),
]


def seed() -> None:
    """Create the accounts, Tribes and documents and write them to both search indexes."""
    init_db()
    with SessionLocal() as db:
        for name in ("christian", "julia", "stranger"):
            email = f"{name}@example.com"
            db.add(
                LocalUser(
                    email=email,
                    username=name,
                    display_name=name.title(),
                    hashed_password=hash_password(PASSWORD),
                    is_active=True,
                    # Julia is an instance admin and a Tribe admin: neither right may open a private document.
                    is_admin=name == "julia",
                )
            )
            db.add(UserProfile(user_id=email, contact_email=email, onboarding_completed=True))
        db.flush()
        for name, tribe, role in (
            ("christian", TRIBE, "member"),
            ("julia", TRIBE, "admin"),
            ("stranger", OTHER_TRIBE, "admin"),
        ):
            ensure_tribe_membership(db, tenant_id="default", tribe_id=tribe, user_id=f"{name}@example.com", role=role)
        records = []
        for key, owner, tribe, text in DOCUMENTS:
            record = FileRecord(
                filehash=f"hash-{key}",
                original_filename=f"{key}.pdf",
                document_title=f"Titel {key}",
                local_filename=f"/tmp/{key}.pdf",  # noqa: S108 - never opened
                owner_id=f"{owner}@example.com",
                tenant_id="default",
                tribe_id=tribe,
                file_size=10,
                mime_type="application/pdf",
                ocr_text=text,
                ai_metadata=json.dumps({"title": f"Titel {key}", "document_type": "Brief"}),
            )
            db.add(record)
            records.append(record)
        db.commit()
        committed = index_documents([(r, r.ocr_text, json.loads(r.ai_metadata)) for r in records])
        if committed != len(records):
            raise RuntimeError("Meilisearch did not take the test documents")
        for record in records:
            QdrantVectorIndex().index_document(record)


if __name__ == "__main__":
    celery.conf.task_always_eager = True
    seed()
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
