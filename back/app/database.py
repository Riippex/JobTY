import os
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.migrations import reconcile_interrupted_state, run_migrations
from app.models.db import Base

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./data/jobty.db")

# check_same_thread is only relevant for SQLite sync driver, but we pass it via
# connect_args to avoid SQLAlchemy warnings on some versions.
connect_args = (
    {"check_same_thread": False, "timeout": 30}
    if DATABASE_URL.startswith("sqlite")
    else {}
)

engine = create_async_engine(DATABASE_URL, connect_args=connect_args, echo=False)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


async def get_db() -> AsyncSession:  # type: ignore[return]
    async with AsyncSessionLocal() as session:
        yield session


def _ensure_sqlite_parent_dir(target_engine) -> None:
    """Create the parent directory for on-disk SQLite URLs before opening the DB."""
    if target_engine.url.get_backend_name() != "sqlite":
        return
    db_path = target_engine.url.database
    if not db_path or db_path == ":memory:" or db_path.startswith("file:"):
        return
    Path(db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)


async def init_db() -> None:
    """Create all tables, ensure required directories exist, migrate, and reconcile."""
    _ensure_sqlite_parent_dir(engine)

    # Ensure data/profiles directory exists for CV storage
    profiles_dir = Path("data/profiles")
    profiles_dir.mkdir(parents=True, exist_ok=True)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    await run_migrations(engine)
    await reconcile_interrupted_state(engine)
