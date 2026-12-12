# SPDX-License-Identifier: LicenseRef-AgentFactory-Commercial
# Copyright 2026 The Agent Software Factory authors. See licensed/LICENSE.
"""Evidence signed by a key in AWS KMS (ADR-0054), against moto's KMS over TLS: the factory's own SigV4 client and
SSHSIG encoding, a key moto made, and two verifiers that aren't the signer: the core's `signing.check` and, where
OpenSSH is installed, `ssh-keygen -Y verify`."""

from __future__ import annotations

import shutil
import subprocess

import pytest
from agent_factory import signing

from agent_factory_licensed import kms

REGION = "us-east-1"


class _Licensed:
    def grants(self, feature: str) -> bool:
        return True

    def why_not(self, feature: str) -> str:
        return ""


@pytest.fixture
def aws_env(aws_kms, tls, monkeypatch):
    import boto3

    for k, v in {
        "AWS_ACCESS_KEY_ID": "standin",
        "AWS_SECRET_ACCESS_KEY": "standin-secret",
        "AWS_DEFAULT_REGION": REGION,
    }.items():
        monkeypatch.setenv(k, v)
    client = boto3.client("kms", region_name=REGION, endpoint_url=aws_kms, verify=str(tls["ca"]))

    def env_for(spec: str) -> dict[str, str]:
        key = client.create_key(KeyUsage="SIGN_VERIFY", KeySpec=spec)["KeyMetadata"]["Arn"]
        return {
            "AGENT_FACTORY_KMS_PROVIDER": "aws",
            "AGENT_FACTORY_KMS_KEY": key,
            "AGENT_FACTORY_KMS_ENDPOINT": aws_kms,
            "AWS_ACCESS_KEY_ID": "standin",
            "AWS_SECRET_ACCESS_KEY": "standin-secret",
        }

    return env_for


@pytest.mark.parametrize("spec", ["ECC_NIST_P256", "RSA_2048", "RSA_3072"])
def test_a_kms_key_signs_evidence_that_independent_verifiers_accept(aws_env, tmp_path, spec):
    signer = kms.factory(_Licensed(), aws_env(spec))(tmp_path / "data")
    manifest = b'{"run": "c1", "files": {"spec.md": "ab12"}}'
    sig = signer.sign(manifest)
    trusted = signer.trusted()
    assert signer.public_blob() in trusted
    assert signing.check(manifest, sig, trusted).ok, "the core verifier accepts the KMS signature"
    assert not signing.check(manifest + b" ", sig, trusted).ok, "a changed manifest fails"
    if shutil.which("ssh-keygen"):
        allowed = tmp_path / "allowed_signers"
        allowed.write_text(f"evidence {signing.public_line(signer.public_blob())}\n")
        (tmp_path / "manifest.json").write_bytes(manifest)
        (tmp_path / "manifest.json.sig").write_text(sig)
        r = subprocess.run(  # noqa: S603, S607 — OpenSSH as an independent verifier
            [
                "ssh-keygen",
                "-Y",
                "verify",
                "-f",
                str(allowed),
                "-I",
                "evidence",
                "-n",
                "agent-factory-evidence",
                "-s",
                str(tmp_path / "manifest.json.sig"),
            ],
            input=manifest,
            capture_output=True,
        )
        assert r.returncode == 0, r.stderr.decode()[-300:]


def test_a_key_that_is_not_for_signing_is_refused(aws_env, tmp_path, aws_kms, tls):
    import boto3

    client = boto3.client("kms", region_name=REGION, endpoint_url=aws_kms, verify=str(tls["ca"]))
    env = aws_env("ECC_NIST_P256")
    env["AGENT_FACTORY_KMS_KEY"] = client.create_key(KeyUsage="ENCRYPT_DECRYPT")["KeyMetadata"]["Arn"]
    signer = kms.factory(_Licensed(), env)(tmp_path / "data")
    with pytest.raises(Exception, match="(?i)sign|usage|key"):
        signer.sign(b"{}")


def test_a_kms_that_is_not_trusted_over_tls_is_never_called(aws_env, tmp_path, monkeypatch):
    import certifi

    env = aws_env("ECC_NIST_P256")
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())  # the session CA is no longer trusted
    signer = kms.factory(_Licensed(), env)(tmp_path / "data")
    with pytest.raises(Exception):  # noqa: B017 — any refusal; what matters is that nothing is signed
        signer.sign(b"{}")
