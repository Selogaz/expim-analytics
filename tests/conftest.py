import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("EXPIM_DB", str(tmp_path / "test.db"))
    from app.main import app
    with TestClient(app) as c:  # lifespan сидит пустую БД
        yield c


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("EXPIM_DB", str(tmp_path / "unit.db"))
    from app.db import connect
    from app.ingest import seed
    c = connect()
    seed(c)
    yield c
    c.close()
