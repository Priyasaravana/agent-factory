"""Evidence signed with a key in a customer's KMS (ADR-0054), the core's part: the key types a KMS can hold are
checked by the core and the standalone verifier as strictly as ed25519, and a signer that can't sign leaves the
evidence unsealed, visibly, never signed with another key, until a person seals it again.

The KMS signer itself is licensed (`licensed/…/kms`, tested in `licensed/tests/test_kms.py`); here a test signer
with an ECDSA P-256 key stands in for it through the same extension point."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import PRODUCT, wait_run
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from test_access import MEMBER, OTHER
from test_api import _client
from test_attention import _change, _product

from agent_factory import attention, evidence, extensions, levels, signing
from agent_factory.models import ChangeStatus, EventKind, EventLevel

ROOT = Path(__file__).resolve().parents[2]


def _verifier():
    spec = importlib.util.spec_from_file_location("verify_evidence_kms_core", ROOT / "scripts" / "verify-evidence.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["verify_evidence_kms_core"] = mod
    spec.loader.exec_module(mod)
    return mod


V = _verifier()


class EcSigner:
    """Stands in for a KMS signer: an ECDSA P-256 key, a `kind` and a `key_ref`, and a switch to fail."""

    kind = "test-kms"
    key_ref = "projects/p/keys/evidence/1"

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.broken: str | None = None

    def public_blob(self) -> bytes:
        return signing.blob_of(self.key.public_key())

    def sign(self, message: bytes) -> str:
        if self.broken:
            raise RuntimeError(self.broken)
        r, s = decode_dss_signature(self.key.sign(signing.signed_data(message), ec.ECDSA(hashes.SHA256())))
        return signing.armor(self.public_blob(), signing._mpint(r) + signing._mpint(s), sig_type=signing.ECDSA_P256)

    def trusted(self) -> set[bytes]:
        return {self.public_blob()}


def _rsa_sig(key: rsa.RSAPrivateKey, message: bytes, alg: str) -> str:
    h = hashes.SHA512() if alg == "rsa-sha2-512" else hashes.SHA256()
    raw = key.sign(signing.signed_data(message), padding.PKCS1v15(), h)
    return signing.armor(signing.blob_of(key.public_key()), raw, sig_type=alg)


# --------------------------------------------------------------- the key types --
@pytest.mark.parametrize("alg", ["ecdsa", "rsa-sha2-512", "rsa-sha2-256"])
def test_kms_key_types_check_in_the_core_and_the_verifier(alg):
    m = b'{"files": []}\n'
    if alg == "ecdsa":
        s = EcSigner()
        blob, text = s.public_blob(), s.sign(m)
    else:
        key = rsa.generate_private_key(65537, 3072)
        blob, text = signing.blob_of(key.public_key()), _rsa_sig(key, m, alg)
    assert signing.check(m, text, {blob}).ok
    assert not signing.check(m + b"x", text, {blob}).ok
    assert signing.blob_from_public_line(signing.public_line(blob)) == blob
    assert signing.allowed_signers_line(blob).split()[2] == signing.key_type(blob)
    sig = V.parse_signature(text)
    assert V.signature_valid(m, text, sig, "cryptography") == (True, "cryptography")
    assert V.signature_valid(m + b"x", text, sig, "cryptography")[0] is False
    assert V.keys_from_text(signing.public_line(blob)) == [blob]


def test_sha1_rsa_is_refused_even_when_the_signature_is_right():
    key = rsa.generate_private_key(65537, 3072)
    m = b"m"
    raw = key.sign(signing.signed_data(m), padding.PKCS1v15(), hashes.SHA1())  # noqa: S303 — the case refused
    text = signing.armor(signing.blob_of(key.public_key()), raw, sig_type="ssh-rsa")
    c = signing.check(m, text, {signing.blob_of(key.public_key())})
    assert not c.ok and "unsupported signature algorithm" in c.reason
    with pytest.raises(ValueError, match="not accepted"):
        V.parse_signature(text)


def test_a_signature_type_that_does_not_go_with_its_key_is_refused():
    s = EcSigner()
    r, sv = decode_dss_signature(s.key.sign(signing.signed_data(b"m"), ec.ECDSA(hashes.SHA256())))
    text = signing.armor(s.public_blob(), signing._mpint(r) + signing._mpint(sv), sig_type="ssh-ed25519")
    assert not signing.check(b"m", text, s.trusted()).ok
    with pytest.raises(ValueError):
        V.parse_signature(text)


def _rsa_1024_public() -> rsa.RSAPublicKey:
    """A 1024-bit RSA public key from fixed numbers: refusal needs only the key's size, and generating a weak key
    (even in a test) is what code scanning rightly flags."""
    return rsa.RSAPublicNumbers(65537, (1 << 1023) | 0xC0FFEE1).public_key()


@pytest.mark.parametrize("make", [lambda: ec.generate_private_key(ec.SECP384R1()).public_key(), _rsa_1024_public])
def test_a_weaker_or_other_curve_key_is_refused(make):
    key = make()
    assert not isinstance(key, rsa.RSAPublicKey) or key.key_size == 1024
    with pytest.raises(ValueError):
        signing.blob_of(key)


def test_a_bundle_signed_with_an_ecdsa_key_verifies_away_from_the_factory(tmp_path):
    s = EcSigner()
    folder = tmp_path / "c1"
    folder.mkdir()
    (folder / "events.jsonl").write_text("{}\n")
    evidence.write_manifest(folder, evidence.build_manifest(folder, {"run": {"id": "c1"}}, datetime.now(UTC)))
    (folder / evidence.SIGNATURE).write_text(s.sign((folder / evidence.MANIFEST).read_bytes()))
    fp = signing.fingerprint(s.public_blob())
    assert V.check(folder, fingerprints=[fp], tool="cryptography").code == V.OK
    assert (
        V.check(folder, fingerprints=[signing.fingerprint(EcSigner().public_blob())], tool="cryptography").code
        == V.FAILED
    )
    assert V.main([str(folder), "--key", signing.public_line(s.public_blob()), "--tool", "cryptography"]) == V.OK


# ----------------------------------------------------- a signer that can't sign --
@pytest.fixture
def kms_signer(monkeypatch):
    s = EcSigner()
    reg = extensions.Registry()
    reg.provide("kms", "kms", evidence_signer=lambda _d: s)
    monkeypatch.setattr(extensions, "_active", reg)
    monkeypatch.setattr(extensions, "load", lambda *a, **k: reg)  # the factory loads extensions at start
    monkeypatch.setenv(signing.SIGNER_ENV, "kms")
    return s


def test_publication_error_restores_the_previous_snapshot(tmp_path, monkeypatch):
    folder = tmp_path / "c1"
    folder.mkdir()
    (folder / "events.jsonl").write_bytes(b"old event")
    (folder / evidence.MANIFEST).write_bytes(b"old manifest")
    (folder / evidence.SIGNATURE).write_bytes(b"old signature")
    old = {p.name: p.read_bytes() for p in folder.iterdir()}
    updates = {"events.jsonl": b"new event"}
    manifest = evidence.build_manifest(folder, {}, datetime.now(UTC), updates)
    replace = evidence.os.replace

    def unavailable(src, dst):
        if Path(src).name == evidence.MANIFEST:
            raise OSError("storage unavailable")
        return replace(src, dst)

    monkeypatch.setattr(evidence.os, "replace", unavailable)
    with pytest.raises(OSError, match="storage unavailable"):
        evidence.publish_snapshot(folder, updates, manifest, evidence.render_manifest(manifest), "new signature")
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == old


async def test_an_unsigned_seal_is_held_visible_and_sealed_again_once_the_signer_works(make_factory, kms_signer):
    """ADR-0054's fail-closed rule, end to end: the KMS can't sign, so nothing of the seal is written and nothing
    is signed with the local key; the change still stops normally; the evidence page and Needs-you say why; once
    the KMS is back, "Seal again" seals it, signed in the KMS."""
    f = make_factory()
    f.settings.auth_mode = "gateway"
    kms_signer.broken = "AWS KMS Sign: HTTP 503 (KMSInternalException) (after 3 tries)"
    app, ctx, c = await _client(f)
    async with c:
        product = (await c.post("/api/products", json=PRODUCT.model_dump(), headers=MEMBER)).json()["product"]
        change_id = product["latest_change_id"]
        assert await wait_run(f, change_id) == ChangeStatus.awaiting_feedback  # a seal never fails the change
        folder = f.manager.ws.data_dir / "artifacts" / change_id
        assert not (folder / evidence.SIGNATURE).exists() and not (folder / evidence.MANIFEST).exists()
        assert not (f.manager.ws.data_dir / "keys" / "evidence" / "signing_key").exists(), "never the local key"
        assert evidence.latest_seal(f.store, change_id) is None

        ev = (await c.get(f"/api/changes/{change_id}/evidence", headers=MEMBER)).json()
        assert not ev["sealed"] and "HTTP 503" in ev["seal_problem"]
        failed = [e for e in f.store.list_events(change_id) if e.data and evidence.SEAL_FAILED in e.data]
        assert failed and failed[-1].level == EventLevel.error
        assert failed[-1].data[evidence.SEAL_FAILED]["signer"] == "kms"
        detail = (await c.get(f"/api/changes/{change_id}", headers=MEMBER)).json()
        assert detail["actions"][0]["kind"] == "reseal" and detail["actions"][0]["blocking"]
        needs = (await c.get("/api/attention", headers=MEMBER)).json()
        assert any(a["kind"] == "reseal" and a["change_id"] == change_id for a in needs)
        original = f.store.get_change(change_id)
        assert original is not None
        next_change = original.model_copy(
            update={"id": "following-change", "iteration": original.iteration + 1, "status": ChangeStatus.queued}
        )
        f.store.save_change(next_change)
        needs = (await c.get("/api/attention", headers=MEMBER)).json()
        assert any(a["kind"] == "reseal" and a["change_id"] == change_id for a in needs)

        r = await c.post(f"/api/changes/{change_id}/evidence/seal", headers=MEMBER)
        assert r.status_code == 422 and "still not sealed" in r.json()["detail"]
        assert (await c.post(f"/api/changes/{change_id}/evidence/seal", headers=OTHER)).status_code == 403

        kms_signer.broken = None
        r = await c.post(f"/api/changes/{change_id}/evidence/seal", headers=MEMBER)
        assert r.status_code == 200, r.text
        ev = r.json()
        assert ev["sealed"] and ev["intact"] and ev["signature_ok"] and ev["seal_problem"] is None
        assert ev["signed_by"] == signing.fingerprint(kms_signer.public_blob())
        same = (await c.post(f"/api/changes/{change_id}/evidence/seal", headers=MEMBER)).json()
        assert same["sha256"] == ev["sha256"]
        key = (await c.get("/api/evidence/key", headers=MEMBER)).json()
        assert key["kind"] == "test-kms" and key["key_ref"] == kms_signer.key_ref
        assert key["public_key"].startswith("ecdsa-sha2-nistp256 ")
        needs = (await c.get("/api/attention", headers=MEMBER)).json()
        assert not any(a["kind"] == "reseal" for a in needs)
    await ctx.__aexit__(None, None, None)


async def test_a_failed_later_seal_leaves_the_earlier_seal_and_signature_untouched(make_factory, kms_signer):
    f = make_factory()
    app, ctx, c = await _client(f)
    async with c:
        product = (await c.post("/api/products", json=PRODUCT.model_dump())).json()["product"]
        change_id = product["latest_change_id"]
        assert await wait_run(f, change_id) == ChangeStatus.awaiting_feedback
        folder = f.manager.ws.data_dir / "artifacts" / change_id
        before = {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
        change = f.store.get_change(change_id)
        persisted = f.store.get_product(product["id"])
        assert change and persisted
        f.store.add_event(change_id, EventKind.decision, "the owner updated the decision")
        kms_signer.broken = "the licence expired on 2026-11-01"
        await f.manager._seal(change, persisted)
        assert {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()} == before
        seal = evidence.latest_seal(f.store, change_id)
        assert seal and seal["sha256"] == hashlib.sha256(before[evidence.MANIFEST]).hexdigest()
        assert evidence.verify_seal(f.manager.ws.data_dir, change_id, seal).intact
        assert evidence.seal_problem(f.store, change_id) == "the licence expired on 2026-11-01"
    await ctx.__aexit__(None, None, None)


def test_a_signer_that_cannot_be_set_up_is_unavailable_and_trusts_nothing(tmp_path, monkeypatch):
    def broken(_d):
        raise RuntimeError("AGENT_FACTORY_KMS_PROVIDER must be one of aws, gcp, azure")

    reg = extensions.Registry()
    reg.provide("kms", "kms", evidence_signer=broken)
    monkeypatch.setattr(extensions, "_active", reg)
    monkeypatch.setenv(signing.SIGNER_ENV, "kms")
    with pytest.raises(signing.SignerUnavailable, match="AGENT_FACTORY_KMS_PROVIDER"):
        signing.signer_for(tmp_path)
    assert signing.trusted_keys(tmp_path) == set()


# ------------------------------------------------------------------- pure parts --
def test_the_reseal_action_comes_first_only_while_the_seal_is_unsigned():
    product = _product("priya")
    change = _change(ChangeStatus.awaiting_feedback)
    since = datetime.now(UTC)
    acts = attention.pending_actions(product, change, since, seal_problem="KMS unreachable")
    assert acts[0].kind == "reseal" and acts[0].owner == "priya" and "KMS unreachable" in acts[0].detail
    assert [a.kind for a in acts[1:]] == [a.kind for a in attention.pending_actions(product, change, since)]
    running = change.model_copy(update={"status": ChangeStatus.running})
    assert not any(a.kind == "reseal" for a in attention.pending_actions(product, running, since, seal_problem="x"))


def test_an_unsigned_seal_is_an_error_level_event():
    assert (
        levels.level_of("decision", "evidence not sealed: x", {evidence.SEAL_FAILED: {"reason": "x"}})
        == EventLevel.error
    )


def test_the_key_command_names_where_the_key_is_and_refuses_to_rotate_a_kms_key(
    tmp_path, monkeypatch, capsys, kms_signer
):
    from agent_factory import cli

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    cli._evidence_key("show", False)
    out = capsys.readouterr().out
    assert "held in:         test-kms (projects/p/keys/evidence/1)" in out
    assert signing.fingerprint(kms_signer.public_blob()) in out
    with pytest.raises(SystemExit, match="rotate it there"):
        cli._evidence_key("rotate", True)
