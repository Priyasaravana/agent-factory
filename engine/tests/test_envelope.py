"""Envelope encryption and tenant separation (ADR-0055)."""

from __future__ import annotations

import base64
import io
import json
import stat
import urllib.request

import pytest

from agent_factory import envelope, recovery
from agent_factory.envelope import EnvelopeError, LocalKeyring, Scope, ScopeError, TransitKeyring

A, B = "a" * 32, "b" * 32  # two factories = two tenants (ADR-0051 §9: one factory per customer)


def scope(factory: str = A, kind: str = "product", id_: str = "p1", purpose: str = "holdout") -> Scope:
    return Scope(factory, kind, id_, purpose)


@pytest.fixture
def ring_a(tmp_path):
    return LocalKeyring(tmp_path, A)


def test_round_trip_and_fresh_key_and_nonce_per_value(ring_a):
    one = envelope.encrypt(ring_a, scope(), b"secret text")
    two = envelope.encrypt(ring_a, scope(), b"secret text")
    assert envelope.decrypt(ring_a, scope(), one) == b"secret text"
    a, b = json.loads(one), json.loads(two)
    assert a["n"] != b["n"] and a["wdek"] != b["wdek"] and a["ct"] != b["ct"]
    assert b"secret text" not in one.encode()
    assert a["alg"] == "A256GCM" and a["v"] == "afe1" and a["kid"] == "local:1"


def test_kek_files_are_private(tmp_path, ring_a):
    envelope.encrypt(ring_a, scope(), b"x")
    folder = tmp_path / "keys" / "kek" / A
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((folder / "v1.key").stat().st_mode) == 0o600
    assert len((folder / "v1.key").read_bytes()) == 32


def test_a_key_readable_by_others_is_refused(tmp_path, ring_a):
    env = envelope.encrypt(ring_a, scope(), b"x")
    (tmp_path / "keys" / "kek" / A / "v1.key").chmod(0o644)
    with pytest.raises(EnvelopeError, match="0600"):
        envelope.decrypt(LocalKeyring(tmp_path, A), scope(), env)


# -- tenant separation


def test_another_factory_cannot_open_even_with_the_scope_rewritten(tmp_path, ring_a):
    env = envelope.encrypt(ring_a, scope(), b"tenant A data")
    ring_b = LocalKeyring(tmp_path, B)
    with pytest.raises(ScopeError):  # B's keyring refuses A's scope outright
        envelope.decrypt(ring_b, scope(A), env)
    forged = json.loads(env)
    forged["scope"]["factory"] = B
    with pytest.raises(EnvelopeError):  # and with the header rewritten, B's own KEK can't unwrap A's DEK
        envelope.decrypt(ring_b, scope(B), json.dumps(forged))


def test_keyring_never_seals_for_another_factory(ring_a):
    with pytest.raises(ScopeError, match="another factory"):
        envelope.encrypt(ring_a, scope(B), b"x")


def test_envelope_moved_to_another_owner_or_purpose_fails(ring_a):
    env = envelope.encrypt(ring_a, scope(id_="p1"), b"x")
    for other in (scope(id_="p2"), scope(purpose="secret"), scope(kind="change")):
        with pytest.raises(ScopeError):
            envelope.decrypt(ring_a, other, env)
        forged = json.loads(env)
        forged["scope"] = other.as_dict()
        with pytest.raises(EnvelopeError, match="authentication"):  # the tags bind the scope, not only the check
            envelope.decrypt(ring_a, other, json.dumps(forged))


@pytest.mark.parametrize("missing", ["factory", "kind", "id", "purpose"])
def test_no_default_tenant_or_owner(missing):
    parts = {"factory": A, "kind": "product", "id": "p1", "purpose": "holdout"}
    for blank in ("", " ", None, "a/b", "x" * 129):
        parts[missing] = blank
        with pytest.raises(ScopeError):
            Scope(**parts)


@pytest.mark.parametrize("field", ["ct", "n", "wdek", "wn"])
def test_any_altered_byte_fails(ring_a, field):
    env = json.loads(envelope.encrypt(ring_a, scope(), b"hello"))
    raw = bytearray(envelope.b64d(env[field]))
    raw[0] ^= 1
    env[field] = envelope.b64e(bytes(raw))
    with pytest.raises(EnvelopeError):
        envelope.decrypt(ring_a, scope(), json.dumps(env))


def test_errors_never_carry_plaintext_or_keys(tmp_path, ring_a):
    env = json.loads(envelope.encrypt(ring_a, scope(), b"TOPSECRETVALUE"))
    key = (tmp_path / "keys" / "kek" / A / "v1.key").read_bytes()
    env["ct"] = envelope.b64e(b"\0" * 20)
    with pytest.raises(EnvelopeError) as err:
        envelope.decrypt(ring_a, scope(), json.dumps(env))
    text = str(err.value)
    assert "TOPSECRET" not in text and envelope.b64e(key) not in text and key.hex() not in text


# -- rotation


def test_rotate_keeps_old_envelopes_and_rewrap_moves_them(tmp_path, ring_a):
    old_env = envelope.encrypt(ring_a, scope(), b"before")
    assert ring_a.rotate() == ("local:1", "local:2")
    new_env = envelope.encrypt(ring_a, scope(), b"after")
    assert envelope.key_id(new_env) == "local:2"
    assert envelope.decrypt(ring_a, scope(), old_env) == b"before"
    moved = envelope.rewrap(ring_a, scope(), old_env)
    assert envelope.key_id(moved) == "local:2"
    assert json.loads(moved)["ct"] == json.loads(old_env)["ct"]  # data untouched, only the DEK re-wrapped
    ring_a.retire(1)
    assert envelope.decrypt(ring_a, scope(), moved) == b"before"
    with pytest.raises(EnvelopeError, match="not in this factory's keyring"):
        envelope.decrypt(ring_a, scope(), old_env)
    with pytest.raises(EnvelopeError, match="rotate first"):
        ring_a.retire(2)


def test_rewrap_refuses_an_altered_envelope(ring_a):
    env = json.loads(envelope.encrypt(ring_a, scope(), b"x"))
    env["ct"] = envelope.b64e(b"\0" * 17)
    with pytest.raises(EnvelopeError):
        envelope.rewrap(ring_a, scope(), json.dumps(env))


def test_keyring_choice_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv(envelope.KEYRING_ENV, "kms:something")
    with pytest.raises(EnvelopeError):
        envelope.keyring_for(tmp_path, A)
    monkeypatch.setenv(envelope.KEYRING_ENV, "transit:factory-kek")
    assert isinstance(envelope.keyring_for(tmp_path, A), TransitKeyring)
    monkeypatch.delenv(envelope.KEYRING_ENV)
    assert isinstance(envelope.keyring_for(tmp_path, A), LocalKeyring)


# -- transit (OpenBao / Vault): a fake store


class FakeTransit:
    """Transit with derived keys: each context gets its own key; associated data is bound."""

    def __init__(self, derived: bool = True):
        self.derived = derived
        self.calls: list[tuple[str, dict, dict]] = []
        self.store: dict[str, tuple[bytes, str, str]] = {}

    def __call__(self, req: urllib.request.Request):
        if req.data is None:  # GET transit/keys/<key>
            assert req.full_url.endswith("/keys/factory-kek")
            return io.BytesIO(json.dumps({"data": {"derived": self.derived}}).encode())
        body = json.loads(req.data)
        self.calls.append((req.full_url, dict(req.header_items()), body))
        if req.full_url.endswith("/encrypt/factory-kek"):
            ct = f"vault:v1:{len(self.store)}"
            self.store[ct] = (base64.b64decode(body["plaintext"]), body["context"], body["associated_data"])
            reply = {"data": {"ciphertext": ct}}
        else:
            pt, ctx, aad = self.store[body["ciphertext"]]
            if (ctx, aad) != (body["context"], body["associated_data"]):
                raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, None)  # type: ignore[arg-type]
            reply = {"data": {"plaintext": base64.b64encode(pt).decode()}}
        return io.BytesIO(json.dumps(reply).encode())


def test_transit_keeps_the_kek_in_the_store_and_binds_tenant_and_scope(monkeypatch):
    monkeypatch.setenv("VAULT_ADDR", "https://bao.example:8200")
    monkeypatch.setenv("VAULT_TOKEN", "s.tok")
    fake = FakeTransit()
    ring = TransitKeyring(A, "factory-kek", opener=fake)
    env = envelope.encrypt(ring, scope(), b"via transit")
    assert envelope.decrypt(ring, scope(), env) == b"via transit"
    url, headers, body = fake.calls[0]  # after the GET that checked the key is derived
    assert url == "https://bao.example:8200/v1/transit/encrypt/factory-kek"
    assert headers["X-vault-token"] == "s.tok" and "s.tok" not in url
    assert base64.b64decode(body["context"]).decode() == A  # a derived key per factory
    # another factory's transit keyring derives another key: the store refuses
    ring_b = TransitKeyring(B, "factory-kek", opener=fake)
    forged = json.loads(env)
    forged["scope"]["factory"] = B
    with pytest.raises(EnvelopeError, match="HTTP 400"):
        envelope.decrypt(ring_b, scope(B), json.dumps(forged))


def test_a_transit_key_that_is_not_derived_is_refused(monkeypatch):
    monkeypatch.setenv("VAULT_ADDR", "https://bao.example:8200")
    monkeypatch.setenv("VAULT_TOKEN", "t")
    fake = FakeTransit(derived=False)
    with pytest.raises(EnvelopeError, match="not derived"):
        envelope.encrypt(TransitKeyring(A, "factory-kek", opener=fake), scope(), b"x")
    assert fake.store == {}  # nothing was wrapped


def test_transit_needs_https_off_loopback(monkeypatch):
    monkeypatch.setenv("VAULT_TOKEN", "t")
    monkeypatch.setenv("VAULT_ADDR", "http://bao.example:8200")
    with pytest.raises(EnvelopeError, match="https"):
        envelope.encrypt(TransitKeyring(A, "k", opener=FakeTransit()), scope(), b"x")


# -- recovery key: hybrid X25519 + ML-KEM-768


def test_recovery_seal_round_trip_and_wrong_key_fails():
    key, other = recovery.RecoveryKey.generate(), recovery.RecoveryKey.generate()
    pub = recovery.RecoveryPublic.parse(key.public().text())
    sealed = recovery.seal(pub, b"k" * 32, b"aad")
    assert recovery.open_sealed(recovery.RecoveryKey.parse(key.text()), sealed, b"aad") == b"k" * 32
    with pytest.raises(EnvelopeError):
        recovery.open_sealed(other, sealed, b"aad")
    with pytest.raises(EnvelopeError):
        recovery.open_sealed(key, sealed, b"other aad")
    doc = json.loads(sealed)
    assert doc["kem"] == "X25519+ML-KEM-768" and len(envelope.b64d(doc["cm"])) == 1088


def test_every_kek_version_is_escrowed_and_can_be_restored(tmp_path, monkeypatch):
    key = recovery.RecoveryKey.generate()
    pub_file = tmp_path / "recovery.pub"
    pub_file.write_text(key.public().text())
    monkeypatch.setenv(recovery.PUBLIC_ENV, str(pub_file))
    ring = envelope.keyring_for(tmp_path / "data", A)
    env1 = envelope.encrypt(ring, scope(), b"one")
    ring.rotate()
    env2 = envelope.encrypt(ring, scope(), b"two")
    folder = tmp_path / "data" / "keys" / "kek" / A
    assert sorted(p.name for p in folder.glob("*.recovery")) == ["v1.recovery", "v2.recovery"]
    for p in folder.glob("v*.key"):  # the host loses its keys
        p.unlink()
    assert recovery.restore(folder, A, key) == [1, 2]
    fresh = LocalKeyring(tmp_path / "data", A)
    assert envelope.decrypt(fresh, scope(), env1) == b"one"
    assert envelope.decrypt(fresh, scope(), env2) == b"two"
    assert stat.S_IMODE((folder / "v1.key").stat().st_mode) == 0o600


def test_retired_versions_are_not_recoverable(tmp_path, monkeypatch):
    key = recovery.RecoveryKey.generate()
    (tmp_path / "r.pub").write_text(key.public().text())
    monkeypatch.setenv(recovery.PUBLIC_ENV, str(tmp_path / "r.pub"))
    ring = envelope.keyring_for(tmp_path, A)
    old = envelope.encrypt(ring, scope(), b"x")
    ring.rotate()
    envelope.rewrap(ring, scope(), old)
    ring.retire(1)
    folder = tmp_path / "keys" / "kek" / A
    assert not (folder / "v1.recovery").exists()
    assert recovery.restore(folder, A, key) == []  # crypto-shredding holds
    assert stat.S_IMODE((folder / "v2.recovery").stat().st_mode) == 0o600


def test_malformed_recovery_blobs_fail_cleanly():
    key = recovery.RecoveryKey.generate()
    good = json.loads(recovery.seal(key.public(), b"k" * 32, b"a"))
    for bad in (
        {**good, "ex": envelope.b64e(b"\0" * 32)},
        {**good, "cm": "AAAA"},
        {k: v for k, v in good.items() if k != "n"},
    ):
        with pytest.raises(EnvelopeError):
            recovery.open_sealed(key, json.dumps(bad).encode(), b"a")


def test_no_part_written_key_is_ever_visible(tmp_path, ring_a, monkeypatch):
    envelope.encrypt(ring_a, scope(), b"x")
    folder = tmp_path / "keys" / "kek" / A
    real_link = envelope.os.link

    def crash(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(envelope.os, "link", crash)
    with pytest.raises(OSError):
        ring_a.rotate()
    monkeypatch.setattr(envelope.os, "link", real_link)
    assert ring_a.versions() == [1] and sorted(p.name for p in folder.iterdir()) == ["v1.key"]
    assert envelope.decrypt(ring_a, scope(), envelope.encrypt(ring_a, scope(), b"y")) == b"y"


def test_escrow_is_bound_to_its_factory_and_version(tmp_path, monkeypatch):
    key = recovery.RecoveryKey.generate()
    (tmp_path / "r.pub").write_text(key.public().text())
    monkeypatch.setenv(recovery.PUBLIC_ENV, str(tmp_path / "r.pub"))
    envelope.encrypt(envelope.keyring_for(tmp_path, A), scope(), b"x")
    folder = tmp_path / "keys" / "kek" / A
    (folder / "v1.key").unlink()
    with pytest.raises(EnvelopeError):  # replayed as another factory's escrow
        recovery.restore(folder, B, key)


def test_a_set_but_unreadable_recovery_key_fails_closed(tmp_path, monkeypatch):
    (tmp_path / "bad.pub").write_text("not a key")
    monkeypatch.setenv(recovery.PUBLIC_ENV, str(tmp_path / "bad.pub"))
    with pytest.raises(EnvelopeError):
        envelope.keyring_for(tmp_path, A)
