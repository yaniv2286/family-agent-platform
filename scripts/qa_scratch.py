"""Shared QA isolation: snapshot the app's sqlite databases into a temp dir
and point the env vars at the copies - BEFORE importing database/main.

The QA bots exercise the real persistence layer, so every turn writes chat
history, points, mastery, wallet and lesson state. They must never mutate
the developer's (or production's) data. (6.12 incident: a simulate_children
run filled the real logs with bot conversations under all four kids' names -
it read as if the kids had worked when nobody had.)
"""
import os
import re
import sqlite3
import tempfile
from pathlib import Path


def load_env_file_early() -> None:
    env_path = Path(".env")
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def _sqlite_path(url: str):
    m = re.match(r"sqlite(?:\+aiosqlite)?:///(.*)", url.strip())
    return m.group(1) if m else None


def redirect_dbs_to_scratch() -> None:
    """Copy DATABASE_URL / TUTOR_HISTORY_DATABASE_URL sqlite files into a
    temp dir and repoint the env vars at the copies. Refuses non-sqlite URLs
    outright - simulating directly against a real database is never OK."""
    load_env_file_early()
    scratch = Path(tempfile.mkdtemp(prefix="koko_qa_"))
    for var, default in (
        ("DATABASE_URL", "sqlite+aiosqlite:///./family_platform.db"),
        ("TUTOR_HISTORY_DATABASE_URL", "sqlite+aiosqlite:///./tutor_history.db"),
    ):
        url = os.environ.get(var, default)
        path = _sqlite_path(url)
        if path is None:
            raise SystemExit(
                f"{var} is not a sqlite file URL - refusing to simulate "
                "directly against a real database. Point it at a scratch "
                "sqlite file first.")
        src = Path(path)
        dst = scratch / src.name
        if src.exists():
            sconn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
            dconn = sqlite3.connect(str(dst))
            sconn.backup(dconn)
            dconn.close()
            sconn.close()
        else:
            # No source file: still redirect to an empty scratch db so real
            # data can never be touched; missing tables/users will fail fast.
            sqlite3.connect(str(dst)).close()
        os.environ[var] = f"sqlite+aiosqlite:///{dst.as_posix()}"
