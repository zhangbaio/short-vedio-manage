from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from werkzeug.security import generate_password_hash

import app as manage_app
from test_tt_account_device_limit import _setup_test_app


@pytest.mark.parametrize(("table", "prefix"), [
    ("users", ""), ("tt_users", "/tt"), ("ks_users", "/ks"),
])
def test_device_slots_are_reserved_atomically(tmp_path, monkeypatch, table, prefix):
    client = _setup_test_app(tmp_path, monkeypatch)
    with manage_app.app.app_context():
        db = manage_app.get_db()
        db.execute(
            f"INSERT INTO {table}(username,password_hash,max_devices) VALUES(?,?,2)",
            ("parallel", generate_password_hash("test-password")),
        )
        db.commit()

    login = prefix + "/account/login"
    credentials = {"account": "parallel", "password": "test-password"}
    existing = client.post(login, json={**credentials, "machine_id": "existing"})
    assert existing.status_code == 200
    barrier = Barrier(2)
    original_ip_context = manage_app.get_request_ip_context

    def align_requests(db):
        barrier.wait(timeout=10)
        return original_ip_context(db)

    monkeypatch.setattr(manage_app, "get_request_ip_context", align_requests)

    def login_from(machine):
        response = manage_app.app.test_client().post(login, json={**credentials, "machine_id": machine})
        return machine, response.status_code, response.get_json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = list(pool.map(login_from, ("device-a", "device-b")))
    assert sorted(code for _, code, _ in contenders) == [200, 400]
    machine, _, winner = next(item for item in contenders if item[1] == 200)

    monkeypatch.setattr(manage_app, "get_request_ip_context", original_ip_context)
    assert client.post(login, json={**credentials, "machine_id": machine}).status_code == 200
    logout_body = {"account": "parallel", "machine_id": "existing", "token": existing.get_json()["data"]["token"]}
    assert client.post(prefix + "/account/logout", json=logout_body).status_code == 200
    assert client.post(prefix + "/account/verify", json=logout_body).status_code == 400
    winner_body = {"account": "parallel", "machine_id": machine, "token": winner["data"]["token"]}
    # Use the latest login response because repeated login is allowed to rotate the token.
    winner_body["token"] = client.post(login, json={**credentials, "machine_id": machine}).get_json()["data"]["token"]
    assert client.post(prefix + "/account/verify", json=winner_body).status_code == 200
