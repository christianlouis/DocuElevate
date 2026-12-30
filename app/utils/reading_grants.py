"""Let another member of the Tribe read all your letters, and take that back.

Which letters this opens is decided on every access by :func:`app.utils.user_scope.granted_file_ids`. Nothing is
copied or delivered, so taking it back works at once and completely.
"""

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import ReadingGrant
from app.utils.user_scope import tribe_peer_user_ids


def readers_of(db: Session, giver_id: str) -> set[str]:
    """Return the ids of everyone *giver_id* lets read their letters."""
    return {str(user_id) for (user_id,) in db.query(ReadingGrant.reader_id).filter_by(giver_id=giver_id)}


def givers_for(db: Session, reader_id: str) -> set[str]:
    """Return the ids of everyone who lets *reader_id* read their letters."""
    return {str(user_id) for (user_id,) in db.query(ReadingGrant.giver_id).filter_by(reader_id=reader_id)}


def allow(db: Session, giver_id: str, reader_id: str) -> bool:
    """Let *reader_id* read the letters of *giver_id*. Commits. Return ``False`` when they already could.

    The caller checked that *giver_id* is signed in and that both share a Tribe.
    """
    if reader_id in readers_of(db, giver_id):
        return False
    db.add(ReadingGrant(giver_id=giver_id, reader_id=reader_id))
    try:
        db.commit()
    except IntegrityError:  # a second click at the same moment was faster
        db.rollback()
        return False
    return True


def end(db: Session, giver_id: str, reader_id: str) -> bool:
    """Take it back. Commits. Return whether there was anything to take back."""
    ended = db.query(ReadingGrant).filter_by(giver_id=giver_id, reader_id=reader_id).delete(synchronize_session=False)
    db.commit()
    return bool(ended)


def end_without_shared_tribe(db: Session, user_id: str) -> None:
    """Remove what *user_id* gave to or got from people they share no Tribe with any more. The caller commits.

    Such an entry opens nothing, but it would come back to life if they shared a Tribe again.
    """
    db.flush()
    peers = tribe_peer_user_ids(user_id)
    db.query(ReadingGrant).filter(
        or_(
            (ReadingGrant.giver_id == user_id) & ReadingGrant.reader_id.notin_(peers),
            (ReadingGrant.reader_id == user_id) & ReadingGrant.giver_id.notin_(peers),
        )
    ).delete(synchronize_session=False)


def forget_person(db: Session, user_id: str) -> int:
    """Remove every entry of a deleted account. The caller commits."""
    return int(
        db.query(ReadingGrant)
        .filter(or_(ReadingGrant.giver_id == user_id, ReadingGrant.reader_id == user_id))
        .delete(synchronize_session=False)
    )
