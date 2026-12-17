from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings

settings = get_settings()

engine = create_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        # A route that raises partway through a write (e.g. analyze_email
        # failing after some objects were added but before commit) must not
        # leave those changes to be flushed by a later, unrelated query on
        # the same connection.
        db.rollback()
        raise
    finally:
        db.close()
