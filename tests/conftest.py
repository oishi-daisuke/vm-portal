import pytest
from fastapi.testclient import TestClient

from tests.fakes import ORIGIN, FakePve, fake_uuid, settings_for
from vm_portal import auth
from vm_portal.app import create_app
from vm_portal.db import Database

PASSWORD = "correct-horse-battery"


@pytest.fixture(scope="session")
def password_hash():
    return auth.hash_password(PASSWORD)


@pytest.fixture
def fake_pve():
    return FakePve()


@pytest.fixture
def db(tmp_path, password_hash):
    database = Database(str(tmp_path / "portal.sqlite3"))
    database.add_tenant("tenant-a")
    database.add_tenant("tenant-b")
    a, b = database.tenant_id("tenant-a"), database.tenant_id("tenant-b")
    database.add_user("alice", password_hash, a, ["step1-operator"])
    database.add_user("bob", password_hash, b, ["step1-operator"])
    database.add_user("norole", password_hash, a, [])
    database.add_user("carol", password_hash, a, ["step3-manager"])
    database.assign_vm(9001, a, fake_uuid(9001))
    database.assign_vm(9002, b, fake_uuid(9002))
    database.assign_vm(9003, a, fake_uuid(9003))
    database.assign_vm(9004, a, fake_uuid(9004))
    return database


@pytest.fixture
def app(tmp_path, fake_pve, db):
    return create_app(settings_for(tmp_path), pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())


@pytest.fixture
def client(app):
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as test_client:
        yield test_client


@pytest.fixture
def login(app):
    clients = []

    def _login(username):
        test_client = TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})
        test_client.__enter__()
        clients.append(test_client)
        response = test_client.post("/api/login", json={"username": username, "password": PASSWORD})
        assert response.status_code == 200
        return test_client

    yield _login
    for test_client in clients:
        test_client.__exit__(None, None, None)
