from __future__ import annotations

import datetime
import time
import uuid

import app as manage_app
import pytest
from werkzeug.security import generate_password_hash


def _setup_test_app(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(manage_app, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(manage_app, "DATABASE", str(data_dir / "dramas.db"))
    monkeypatch.setattr(manage_app, "REMOTE_UPLOAD_DIR", str(data_dir / "remote_uploads"))
    monkeypatch.setattr(manage_app, "start_kuaishou_token_refresh_scheduler", lambda: None)
    monkeypatch.setattr(manage_app, "_lookup_ip_region_online", lambda ip: "")
    manage_app.app.config.update(
        TESTING=True,
        SECRET_KEY="test-secret",
        LICENSE_SIGNING_KEY="test-license-signing-secret",
    )
    manage_app.init_db()
    return manage_app.app.test_client()


def _create_license() -> None:
    db = manage_app.get_db()
    db.execute(
        """
        INSERT INTO licenses (
            license_key, license_key_masked, status, edition, licensee,
            max_activations, expires_at, notes
        ) VALUES (?, ?, 'active', 'pro', ?, 1, ?, '')
        """,
        (
            "WXA-SIGNED-TEST-0001",
            "WXA-****-0001",
            "signed-licensee",
            (datetime.datetime.now() + datetime.timedelta(days=30)).isoformat(
                timespec="seconds"
            ),
        ),
    )
    db.commit()


def test_remote_client_requests_are_denied_when_owner_is_disabled(tmp_path, monkeypatch):
    client = _setup_test_app(tmp_path, monkeypatch)
    with manage_app.app.app_context():
        db = manage_app.get_db()
        owner = db.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            ("test-remote-owner", "unused"),
        ).lastrowid
        row, token = manage_app.create_remote_client_record(db, owner_user_id=owner, client_name="test-device")
        client_id = row["client_id"]
        assert manage_app.authenticate_remote_client(db, client_id, token) is not None
        db.execute("UPDATE users SET status='disabled' WHERE id=?", (owner,))
        db.commit()
    response = client.post("/client-api/upload-records/batch", json={"records": []}, headers={
        "X-Remote-Client-Id": client_id, "X-Remote-Client-Token": token,
    })
    assert response.status_code == 401


def test_software_session_endpoints_prohibit_caching(tmp_path, monkeypatch):
    client = _setup_test_app(tmp_path, monkeypatch)
    response = client.post("/client-api/tt/account/verify", json={})
    assert response.status_code == 400
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("product", ["tt", "ks"])
def test_refresh_rotates_once_survives_lost_response_and_stops_after_revocation(tmp_path, monkeypatch, product):
    client = _setup_test_app(tmp_path, monkeypatch)
    users, devices, owner_column = manage_app.device_sessions.DEVICE_TABLES[product]
    with manage_app.app.app_context():
        db = manage_app.get_db()
        owner = db.execute(f"INSERT INTO {users}(username,password_hash) VALUES (?,?)",
                           ("rotation-test", generate_password_hash("test-password"))).lastrowid
        db.commit()

    path = f"/client-api/{product}/account"
    base = {"machine_id": "test-machine", "app_name": "测试助手", "app_version": "1.0", "account": "rotation-test"}
    login = client.post(path + "/login", json={**base, "account": "rotation-test",
                        "password": "test-password", "session_protocol": 2})
    assert login.status_code == 200, login.get_json()
    session = login.get_json()["data"]
    assert 0 < session["access_expires_at"] - time.time() <= 15 * 60 + 1
    assert session["refresh_expires_at"] > session["access_expires_at"]

    verified = client.post(path + "/verify", json={**base, "token": session["token"]})
    assert verified.status_code == 200, verified.get_json()
    assert verified.get_json()["data"]["token"] == session["token"]

    request = {**base, "refresh_token": session["refresh_token"], "request_id": uuid.uuid4().hex}
    rotated = client.post(path + "/refresh", json=request)
    assert rotated.status_code == 200, rotated.get_json()
    renewed = rotated.get_json()["data"]
    assert renewed["token"] != session["token"]
    assert renewed["refresh_token"] != session["refresh_token"]
    assert client.post(path + "/refresh", json=request).get_json()["data"] == renewed
    assert client.post(path + "/refresh", json={**request, "request_id": uuid.uuid4().hex}).status_code == 401
    assert client.post(path + "/verify", json={**base, "token": session["token"]}).status_code != 200
    assert client.post(path + "/refresh", json={**request, "machine_id": "other-machine"}).status_code == 401

    with manage_app.app.app_context():
        db = manage_app.get_db()
        db.execute(f"UPDATE {devices} SET revoked_at=? WHERE {owner_column}=?", (manage_app.now_iso(), owner))
        db.commit()
    assert client.post(path + "/refresh", json={**request, "refresh_token": renewed["refresh_token"]}).status_code == 401
    assert client.post(path + "/refresh", json=request).status_code == 401


def test_license_activate_and_verify_return_signed_ticket(tmp_path, monkeypatch) -> None:
    client = _setup_test_app(tmp_path, monkeypatch)
    with manage_app.app.app_context():
        _create_license()

    request_data = {
        "license_key": "WXA-SIGNED-TEST-0001",
        "machine_id": "license-machine",
        "app_name": "短剧助手",
        "app_version": "0.1.6",
    }
    activate_response = client.post("/license/activate", json=request_data)
    assert activate_response.status_code == 200
    activate_data = activate_response.get_json()["data"]
    activate_claims = manage_app.verify_tt_authorization_ticket(
        activate_data["authorization_ticket"]
    )
    assert activate_claims["subject"] == request_data["license_key"]
    assert activate_claims["machine_id"] == request_data["machine_id"]
    assert activate_claims["token_sha256"] == manage_app.hash_token(
        activate_data["token"]
    )
    assert activate_claims["app_name"] == request_data["app_name"]
    assert activate_claims["app_version"] == request_data["app_version"]
    assert activate_claims["licensee"] == "signed-licensee"

    verify_response = client.post(
        "/license/verify",
        json={**request_data, "token": activate_data["token"]},
    )
    assert verify_response.status_code == 200
    verify_data = verify_response.get_json()["data"]
    verify_claims = manage_app.verify_tt_authorization_ticket(
        verify_data["authorization_ticket"]
    )
    assert verify_claims["subject"] == request_data["license_key"]
    assert verify_claims["token_sha256"] == manage_app.hash_token(
        verify_data["token"]
    )
