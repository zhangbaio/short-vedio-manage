"""Rotating software sessions backed by the existing authorized device records."""
import base64
import hashlib
import json
import re
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken

ACCESS_SECONDS = 15 * 60
SESSION_SECONDS = 7 * 24 * 60 * 60
DEVICE_TABLES = {
    "tt": ("tt_users", "tt_user_devices", "tt_user_id"),
    "ks": ("ks_users", "ks_user_devices", "ks_user_id"),
}


def ensure_schema(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS software_device_sessions (
            product TEXT NOT NULL, owner_id INTEGER NOT NULL, machine_id TEXT NOT NULL,
            refresh_hash TEXT NOT NULL UNIQUE, access_hash TEXT NOT NULL, expires_at INTEGER NOT NULL,
            previous_hash TEXT UNIQUE, request_id TEXT, response_ciphertext BLOB,
            PRIMARY KEY(product, owner_id, machine_id)
        )
    """)


def validate_access_claim(payload):
    expires = payload.get("access_exp")
    if expires is not None and (type(expires) is not int or expires <= int(time.time())):
        raise ValueError("软件访问令牌已过期，请刷新会话")
    return payload


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _cipher(secret):
    material = hashlib.sha256(("software-session-retry-v1:" + secret).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(material))


def attach_session(db, product, owner_id, machine_id, response):
    # Called inside the same device-login transaction as the access-token update.
    refresh = secrets.token_urlsafe(48)
    expires = int(time.time()) + SESSION_SECONDS
    db.execute("""
        INSERT INTO software_device_sessions(product,owner_id,machine_id,refresh_hash,access_hash,expires_at)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(product,owner_id,machine_id) DO UPDATE SET
            refresh_hash=excluded.refresh_hash, access_hash=excluded.access_hash, expires_at=excluded.expires_at,
            previous_hash=NULL, request_id=NULL, response_ciphertext=NULL
    """, (product, owner_id, machine_id, token_hash(refresh), token_hash(response["token"]), expires))
    return dict(response, refresh_token=refresh, refresh_expires_at=expires,
                access_expires_at=int(time.time()) + ACCESS_SECONDS)


def rotate(db, product, data, *, signing_secret, ensure_account, issue_access, build_response):
    if not isinstance(data, dict):
        return None
    refresh = data.get("refresh_token")
    request_id = data.get("request_id")
    machine = data.get("machine_id")
    app_name = data.get("app_name")
    app_version = data.get("app_version")
    if not isinstance(refresh, str) or not re.fullmatch(r"[A-Za-z0-9_-]{64}", refresh):
        return None
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        return None
    if not all(isinstance(value, str) and 0 < len(value) <= 128 for value in (machine, app_name, app_version)):
        return None

    users, devices, owner_column = DEVICE_TABLES[product]
    digest = token_hash(refresh)
    with db:
        db.execute("BEGIN IMMEDIATE")
        session = db.execute("""
            SELECT * FROM software_device_sessions
            WHERE product=? AND machine_id=? AND (refresh_hash=? OR previous_hash=?)
        """, (product, machine, digest, digest)).fetchone()
        if session is None or session["expires_at"] <= int(time.time()):
            return None
        owner = session["owner_id"]
        user = db.execute(f"SELECT * FROM {users} WHERE id=?", (owner,)).fetchone()
        device = db.execute(
            f"SELECT * FROM {devices} WHERE {owner_column}=? AND machine_id=? AND COALESCE(revoked_at,'')=''",
            (owner, machine),
        ).fetchone()
        if (not user or not ensure_account(user)[0] or not device or
                not secrets.compare_digest(str(device["token_hash"] or ""), session["access_hash"]) or
                device["app_name"] != app_name):
            return None
        cipher = _cipher(signing_secret)
        replay = secrets.compare_digest(digest, session["previous_hash"] or "")
        if replay:
            if not secrets.compare_digest(request_id, session["request_id"] or ""):
                return None
            try:
                response = json.loads(cipher.decrypt(session["response_ciphertext"]))
            except (InvalidToken, ValueError, TypeError):
                return None
            if response.get("app_version") != app_version:
                return None
            if response.get("access_expires_at", 0) > int(time.time()) + 30:
                return response
            new_refresh = response["refresh_token"]
        else:
            new_refresh = secrets.token_urlsafe(48)

        token = issue_access(user_row=user, machine_id=machine, short_lived=True)
        response = build_response(
            user, machine_id=machine, token=token, logged_in_at=device["logged_in_at"],
            app_name=app_name, app_version=app_version,
        )
        response.update(refresh_token=new_refresh, refresh_expires_at=session["expires_at"], app_version=app_version,
                        access_expires_at=int(time.time()) + ACCESS_SECONDS)
        access_hash = token_hash(token)
        db.execute(
            f"UPDATE {devices} SET token_hash=?, app_version=?, last_verified_at=? WHERE {owner_column}=? AND machine_id=?",
            (access_hash, app_version, response["last_verified_at"], owner, machine),
        )
        db.execute("""
            UPDATE software_device_sessions
            SET refresh_hash=?, access_hash=?, previous_hash=?, request_id=?, response_ciphertext=?
            WHERE product=? AND owner_id=? AND machine_id=?
        """, (token_hash(new_refresh), access_hash, digest, request_id,
              cipher.encrypt(json.dumps(response).encode("utf-8")), product, owner, machine))
        return response


def revoke(db, product, data, now, on_revoked=None):
    refresh = data.get("refresh_token")
    machine = data.get("machine_id")
    if not isinstance(refresh, str) or not re.fullmatch(r"[A-Za-z0-9_-]{64}", refresh) or not isinstance(machine, str):
        return
    _, devices, owner_column = DEVICE_TABLES[product]
    digest = token_hash(refresh)
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT * FROM software_device_sessions WHERE product=? AND machine_id=?
            AND (refresh_hash=? OR (previous_hash=? AND request_id=?))
        """, (product, machine, digest, digest, str(data.get("request_id") or ""))).fetchone()
        if row is None:
            return
        changed = db.execute(f"""
            UPDATE {devices} SET revoked_at=? WHERE {owner_column}=? AND machine_id=?
            AND token_hash=? AND COALESCE(revoked_at,'')=''
        """, (now, row["owner_id"], machine, row["access_hash"]))
        if changed.rowcount and on_revoked is not None:
            on_revoked(row["owner_id"], machine)
        db.execute("DELETE FROM software_device_sessions WHERE product=? AND owner_id=? AND machine_id=?",
                   (product, row["owner_id"], machine))
