import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

# Тестовые значения задаются ДО импорта main.py: настоящий .env и рабочая БД не используются.
os.environ.setdefault("BOT_TOKEN", "123456789:AAFakeTokenForLocalTestsOnly_abcdefghijk")
os.environ.setdefault("CHAT_ID", "-1003833433815")
os.environ.setdefault("REPORT_CHAT_ID", "-1004475647982")
_TMP_DIR = Path(tempfile.mkdtemp(prefix="imperium_bot_tests_"))
os.environ["DB_PATH"] = str(_TMP_DIR / "module_smoke.sqlite3")

import main  # noqa: E402


@pytest.fixture
def tmp_db(tmp_path):
    db = main.Database(str(tmp_path / "test.sqlite3"))
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def use_db(tmp_db, monkeypatch):
    monkeypatch.setattr(main, "db", tmp_db)
    return tmp_db
