"""Look at the open tax suggestions again after every ten answers."""

from app.celery_app import celery
from app.database import SessionLocal
from app.utils.tax_review import run


@celery.task(name="app.tasks.tax_review.review_tax_suggestions", soft_time_limit=540, time_limit=600)
def review_tax_suggestions(review_id: int) -> str:
    """Do one stored run. Safe to run twice: a finished run is not done again."""
    with SessionLocal() as db:
        return run(db, review_id)
