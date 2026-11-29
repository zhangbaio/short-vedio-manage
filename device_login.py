"""Serialize device login and verification with revocations and quota changes."""
from functools import wraps


def serialize_device_login(users, devices, owner_column, hash_token):
    def decorate(activate):
        @wraps(activate)
        def login(db, *, user_row, machine_id, verified_token=None, **kwargs):
            with db:
                # Resolving the device IP can already have acquired the SQLite write lock.
                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                current = db.execute(f"SELECT * FROM {users} WHERE id=?", (user_row["id"],)).fetchone()
                if current is None or any(
                    current[key] != user_row[key] for key in ("username", "email", "password_hash")
                ):
                    raise ValueError("账号信息已变更，请重新登录")
                if verified_token is not None:
                    active = db.execute(
                        f"""SELECT 1 FROM {devices} WHERE {owner_column}=? AND machine_id=?
                            AND token_hash=? AND COALESCE(revoked_at,'')=''""",
                        (current["id"], machine_id, hash_token(verified_token)),
                    ).fetchone()
                    if active is None:
                        raise ValueError("登录凭证已失效，请重新登录")
                return activate(db, user_row=current, machine_id=machine_id, **kwargs)

        return login
    return decorate
