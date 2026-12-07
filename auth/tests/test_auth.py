from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from factory_auth.app import COOKIE, MAX_FAILURES, Settings, create_app
from factory_auth.store import Store, verify_password

ADMIN_PW = "correct-horse-battery"
LOCAL = "http://localhost:8080"  # how the factory is reached: compose binds it to 127.0.0.1


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_ADMIN_PASSWORD", ADMIN_PW)
    store = Store(tmp_path / "auth.db")
    app = create_app(store, Settings(data_dir=tmp_path))
    return TestClient(app, base_url=LOCAL), store


def login(c: TestClient, user="admin", pw=ADMIN_PW):
    return c.post("/auth/login", json={"username": user, "password": pw})


def test_bootstrap_admin_from_secret_reference(env):
    c, store = env
    assert [u.username for u in store.list_users()] == ["admin"]
    assert c.get("/auth/check").status_code == 401
    r = login(c)
    assert r.status_code == 200 and r.json()["role"] == "admin"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    chk = c.get("/auth/check")
    assert chk.status_code == 200 and chk.headers["x-auth-user"] == "admin" and chk.headers["x-auth-role"] == "admin"
    # the immutable account id travels with the name, so the engine can record it on what a person owns
    assert chk.headers["x-auth-uid"] == store.get_user("admin").uid and len(chk.headers["x-auth-uid"]) == 32


def test_generated_password_when_no_reference(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_ADMIN_PASSWORD", raising=False)
    store = Store(tmp_path / "auth.db")
    c = TestClient(create_app(store, Settings(data_dir=tmp_path)), base_url=LOCAL)
    pwfile = tmp_path / "initial-admin-password"
    assert pwfile.exists() and oct(pwfile.stat().st_mode)[-3:] == "600"
    pw = pwfile.read_text().strip()
    assert login(c, pw=pw).status_code == 200
    assert c.get("/auth/check").status_code == 403, "must change the one-time password first"
    assert c.get("/auth/users").status_code == 403
    r = c.post("/auth/me/password", json={"current_password": pw, "new_password": "a-new-long-password"})
    assert r.status_code == 200 and r.json()["must_change"] is False
    assert c.get("/auth/check").status_code == 200
    assert not pwfile.exists(), "the spent one-time password is removed"


def test_wrong_password_and_lockout(env):
    c, store = env
    for _ in range(MAX_FAILURES):
        assert login(c, pw="nope-nope-nope").status_code == 401
    assert login(c).status_code == 429, "locked even with the right password"
    assert any(a["action"] == "sign-in failed" for a in store.audit_log())
    assert login(c, user="ghost", pw="x" * 12).status_code == 401


def test_admin_manages_users_members_cannot(env):
    c, _ = env
    login(c)
    r = c.post("/auth/users", json={"username": "priya", "role": "member", "password": "temporary-pass-1"})
    assert r.status_code == 200 and r.json()["must_change"] is True
    assert c.post("/auth/users", json={"username": "priya", "password": "temporary-pass-1"}).status_code == 409
    assert c.post("/auth/users", json={"username": "shorty", "password": "short"}).status_code == 409

    m = TestClient(c.app, base_url=LOCAL)
    assert login(m, "priya", "temporary-pass-1").status_code == 200
    assert m.get("/auth/check").status_code == 403
    m.post("/auth/me/password", json={"current_password": "temporary-pass-1", "new_password": "priya-long-password"})
    chk = m.get("/auth/check")
    assert chk.status_code == 200 and chk.headers["x-auth-role"] == "member"
    assert m.get("/auth/users").status_code == 403
    assert m.post("/auth/users", json={"username": "evil", "password": "x" * 12}).status_code == 403

    # disabling signs the member out everywhere
    assert c.patch("/auth/users/priya", json={"disabled": True}).status_code == 200
    assert m.get("/auth/check").status_code == 401
    assert login(m, "priya", "priya-long-password").status_code == 401


def test_last_admin_is_protected(env):
    c, _ = env
    login(c)
    assert c.patch("/auth/users/admin", json={"role": "member"}).status_code == 409
    assert c.patch("/auth/users/admin", json={"disabled": True}).status_code == 409
    assert c.delete("/auth/users/admin").status_code == 409


def test_api_tokens(env):
    c, store = env
    login(c)
    r = c.post("/auth/me/tokens", json={"name": "ci"})
    raw = r.json()["token"]
    assert raw.startswith("afk_")
    stored = [r[0] for r in store._db.execute("SELECT token_hash FROM tokens").fetchall()]
    assert raw not in stored and len(stored) == 1, "only the hash is stored"
    bare = TestClient(c.app, base_url=LOCAL)
    chk = bare.get("/auth/check", headers={"Authorization": f"Bearer {raw}"})
    assert chk.status_code == 200 and chk.headers["x-auth-method"] == "token"
    assert (
        bare.post("/auth/me/tokens", json={"name": "x"}, headers={"Authorization": f"Bearer {raw}"}).status_code == 403
    )
    tid = r.json()["id"]
    assert c.delete(f"/auth/me/tokens/{tid}").status_code == 200
    assert bare.get("/auth/check", headers={"Authorization": f"Bearer {raw}"}).status_code == 401


def test_logout_and_session_revocation_on_password_change(env):
    c, _ = env
    login(c)
    other = TestClient(c.app, base_url=LOCAL)
    login(other)
    c.post("/auth/me/password", json={"current_password": ADMIN_PW, "new_password": "rotated-password-9"})
    assert other.get("/auth/check").status_code == 401, "other sessions are signed out"
    assert c.get("/auth/check").status_code == 200, "the current session gets a fresh cookie"
    c.post("/auth/logout")
    assert COOKIE not in c.cookies or c.get("/auth/check").status_code == 401


def test_passwords_are_hashed(env):
    _, store = env
    row = store._db.execute("SELECT pw FROM users WHERE username='admin'").fetchone()[0]
    assert row.startswith("scrypt$") and ADMIN_PW not in row and verify_password(ADMIN_PW, row)


def test_password_cost_is_stored_and_old_hashes_upgrade_at_sign_in(env):
    """S-14 / ASVS V11.4.2: scrypt at OWASP's N=2^16, r=8, p=2, the cost kept with the hash; a hash made at the old
    cost still signs in once and is re-hashed at today's."""
    import hashlib
    import secrets

    from factory_auth.store import needs_rehash

    _, store = env
    row = store._db.execute("SELECT pw FROM users WHERE username='admin'").fetchone()[0]
    assert row.split("$")[1:4] == ["65536", "8", "2"] and not needs_rehash(row)
    salt = secrets.token_bytes(16)
    legacy = f"scrypt${salt.hex()}${hashlib.scrypt(ADMIN_PW.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()}"
    store._q("UPDATE users SET pw=? WHERE username='admin'", (legacy,))
    assert needs_rehash(legacy) and store.authenticate("admin", "wrong-password") is None
    assert store._db.execute("SELECT pw FROM users WHERE username='admin'").fetchone()[0] == legacy
    assert store.authenticate("admin", ADMIN_PW) is not None
    upgraded = store._db.execute("SELECT pw FROM users WHERE username='admin'").fetchone()[0]
    assert upgraded != legacy and not needs_rehash(upgraded) and verify_password(ADMIN_PW, upgraded)
    # a stored cost nobody here would write (a tampered row) is refused, not computed
    assert not verify_password(ADMIN_PW, f"scrypt${2**18}$8$1${salt.hex()}$00")


def test_concurrent_checks_share_the_connection_safely(tmp_path):
    """The gateway asks /auth/check for every API call, several at once, and the
    server answers from a thread pool on one SQLite connection. Rows used to be
    read after the lock was released: "bad parameter or other API misuse",
    scrambled rows and valid sessions seen as missing, which the gateway
    returned as 500s (CI e2e) or spurious 401s."""
    import threading
    from datetime import timedelta

    st = Store(tmp_path / "auth.db")
    st.create_user("admin", ADMIN_PW, "admin")
    sid = st.create_session("admin", timedelta(hours=1))
    errors: list[str] = []

    def check() -> None:
        for _ in range(300):
            try:
                user = st.session_user(sid)
                assert user is not None and user.username == "admin", "valid session seen as missing"
                assert st.get_user("admin") is not None
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=check) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, f"{len(errors)} failures, e.g. {sorted(set(errors))[:3]}"


@pytest.mark.parametrize("host", ["localhost:8080", "127.0.0.1:8080", "[::1]:8080", "factory.localhost"])
def test_plain_http_sign_in_works_on_this_machine(env, host):
    c, _ = env
    assert (
        c.post("/auth/login", json={"username": "admin", "password": ADMIN_PW}, headers={"host": host}).status_code
        == 200
    )


def test_plain_http_sign_in_is_refused_off_this_machine(tmp_path, monkeypatch):
    """S-14 (PR #186 review): without AUTH_COOKIE_SECURE the session cookie crosses the network in clear,
    so sign-in is refused on any host but this machine; with it, the cookie is Secure."""
    monkeypatch.setenv("FACTORY_ADMIN_PASSWORD", ADMIN_PW)
    c = TestClient(
        create_app(Store(tmp_path / "auth.db"), Settings(data_dir=tmp_path)), base_url="http://factory.example.com"
    )
    r = login(c)
    assert r.status_code == 403 and "AUTH_COOKIE_SECURE=true" in r.json()["detail"] and "set-cookie" not in r.headers
    secure = Settings(data_dir=tmp_path / "s", cookie_secure=True)
    c2 = TestClient(create_app(Store(tmp_path / "s.db"), secure), base_url="https://factory.example.com")
    r = login(c2)
    assert r.status_code == 200 and "Secure" in r.headers["set-cookie"]


def test_a_session_unused_past_the_idle_timeout_ends(tmp_path, monkeypatch):
    """S-14: a session left open ends after AUTH_IDLE_MINUTES without use, before its 12 hours."""
    from datetime import timedelta

    from factory_auth import store as store_mod

    monkeypatch.setenv("FACTORY_ADMIN_PASSWORD", ADMIN_PW)
    st = Store(tmp_path / "auth.db")
    c = TestClient(create_app(st, Settings(data_dir=tmp_path, idle_minutes=30)), base_url=LOCAL)
    assert login(c).status_code == 200
    real = store_mod._now
    monkeypatch.setattr(store_mod, "_now", lambda: real() + timedelta(minutes=20))
    assert c.get("/auth/check").status_code == 200, "used within the idle timeout: still signed in"
    monkeypatch.setattr(store_mod, "_now", lambda: real() + timedelta(minutes=45))
    assert c.get("/auth/check").status_code == 200, "20 minutes since the last use, not 45"
    monkeypatch.setattr(store_mod, "_now", lambda: real() + timedelta(minutes=80))
    assert c.get("/auth/check").status_code == 401, "35 minutes unused: the session ended"


def test_sessions_from_before_the_idle_timeout_still_load(tmp_path):
    import sqlite3
    from datetime import timedelta

    db = tmp_path / "auth.db"
    old = sqlite3.connect(db)
    old.execute(
        "CREATE TABLE sessions (id_hash TEXT PRIMARY KEY, username TEXT NOT NULL, expires_at TEXT NOT NULL,"
        " created_at TEXT NOT NULL)"
    )
    old.commit()
    old.close()
    st = Store(db)
    st.create_user("ana", "a-long-password", "member")
    sid = st.create_session("ana", timedelta(hours=1))
    assert st.session_user(sid) is not None
