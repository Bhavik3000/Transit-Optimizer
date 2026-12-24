import os
import sys
from pathlib import Path

import pytest

# Test settings must exist before the app modules are imported.
os.environ.setdefault("GEMINIAI_API_KEY", "test-gemini-key")
os.environ.setdefault("TRANSITLAND_API_KEY", "test-transitland-key")
os.environ.setdefault("SESSION_SECRET", "test-session-secret-that-is-long-enough-for-hs256")
os.environ["DATABASE_URL"] = "sqlite:///" + str(Path(__file__).parent / "test.db")
# Tests bring their own small timetable; never download the real one.
os.environ["TIMETABLE_URL"] = ""
os.environ["TIMETABLE_PATH"] = str(Path(__file__).parent / "missing.npz")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import database  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture()
def client():
    database.Base.metadata.drop_all(bind=database.engine)
    database.init_db()
    # Not used as a context manager, so the lifespan (scheduler) does not start.
    yield TestClient(main.app)
    database.Base.metadata.drop_all(bind=database.engine)
