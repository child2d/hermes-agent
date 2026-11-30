"""Issue-side tests for the Baymax workload identity issuer.

The contract under test is not "our own idea of a token" but the verifier in
sectumsempra-bff ``src/modules/issue-delivery/workload-identity.ts``
(``verifyWorkloadIdentity``). :func:`_mirror_verify` below re-states its
predicates one-for-one, so a drift between the two sides shows up here as a red
test instead of as a 403 from the sandbox.

Everything is self-contained: a throwaway RSA keypair is generated per session,
tokens are verified locally, and no sandbox value (issuer, audience, key) is
referenced. The private key never leaves ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import ModuleType

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

MODULE_PATH = Path(__file__).resolve().parents[1] / "delivery" / "workload_token.py"
ISSUER = "test-workload-issuer"
AUDIENCE = "https://baymax-bff.example/graphql"
SUBJECT = "plankton:hermes:developer"


def _load_module() -> ModuleType:
    """Load ``workload_token.py`` the way the host loads plugin modules: by path."""
    spec = importlib.util.spec_from_file_location("plankton_enterprise_workload_token", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wt = _load_module()


@pytest.fixture(scope="session")
def keypair(tmp_path_factory):
    """A throwaway RSA-2048 keypair written to a session tmp dir (never the repo)."""
    directory = tmp_path_factory.mktemp("workload-key")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path = directory / "workload.key.pem"
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return {"path": str(key_path), "public_pem": public_pem}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Default to *no* configured profile so each test opts in explicitly."""
    for name in (wt.KEY_PATH_ENV, wt.ISSUER_ENV, wt.AUDIENCE_ENV):
        monkeypatch.delenv(name, raising=False)


def _mint(keypair, **overrides):
    kwargs = {
        "key_path": keypair["path"],
        "issuer": ISSUER,
        "audience": AUDIENCE,
        "subject": SUBJECT,
        "delegator_id": 7,
        "issue_id": 42,
        "grant_id": "0f8fad5b-d9cb-469f-a165-70867728950e",
        "execution_ref": "exec-20261130-1",
        "operations": ["read", "evidence"],
    }
    kwargs.update(overrides)
    return wt.mint_workload_token(**kwargs)


def _decode(token, keypair, *, verify_exp=True):
    return jwt.decode(
        token,
        keypair["public_pem"],
        algorithms=["RS256"],
        issuer=ISSUER,
        audience=AUDIENCE,
        options={"verify_exp": verify_exp},
    )


def _mirror_verify(claims, now, issuer=ISSUER, audience=AUDIENCE):
    """One-for-one mirror of ``verifyWorkloadIdentity()``'s claim predicates."""
    numeric = lambda v: isinstance(v, str) and re.fullmatch(r"[1-9][0-9]*", v) is not None
    bounded = lambda v, max_len: isinstance(v, str) and bool(v.strip()) and len(v) <= max_len
    allowed = {"read", "evidence", "submit"}

    assert claims["actor_type"] == "agent"
    assert claims["aud"] == audience
    assert claims["iss"] == issuer
    assert bounded(claims["sub"], 200) and claims["sub"].startswith("plankton:")
    assert numeric(claims["delegator_id"])
    assert numeric(claims["issue_id"])
    assert re.fullmatch(
        r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", claims["grant_id"], re.I
    )
    assert bounded(claims["execution_ref"], 1000)
    assert bounded(claims["jti"], 200)
    assert isinstance(claims["iat"], int) and not isinstance(claims["iat"], bool)
    assert isinstance(claims["exp"], int) and not isinstance(claims["exp"], bool)
    assert claims["iat"] <= now < claims["exp"]
    assert claims["exp"] - claims["iat"] <= 300
    assert isinstance(claims["operations"], list) and claims["operations"]
    assert all(op in allowed for op in claims["operations"])


# --------------------------------------------------------------------------- #
# Happy path: the token is RS256, verifies with the public key, and every claim
# survives the verifier's predicates.
# --------------------------------------------------------------------------- #


def test_minted_token_satisfies_verifier_contract(keypair):
    issued_now = int(time.time())
    token = _mint(keypair)

    header = jwt.get_unverified_header(token)
    assert header["alg"] == "RS256"

    claims = _decode(token, keypair)  # signature + iss + aud + exp all checked
    _mirror_verify(claims, issued_now)

    assert claims["sub"] == SUBJECT
    assert claims["delegator_id"] == "7"  # string, not int: the verifier demands strings
    assert claims["issue_id"] == "42"
    assert claims["grant_id"] == "0f8fad5b-d9cb-469f-a165-70867728950e"
    assert claims["execution_ref"] == "exec-20261130-1"
    assert claims["operations"] == ["read", "evidence"]
    uuid.UUID(claims["jti"])  # uuid4, parses as a UUID
    assert claims["exp"] - claims["iat"] == 120  # default ttl


def test_signature_is_bound_to_the_keypair(keypair):
    """A different RSA key must not verify this token — the signature is load-bearing."""
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other_pem = other.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    token = _mint(keypair)
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(token, other_pem, algorithms=["RS256"], audience=AUDIENCE, issuer=ISSUER)


def test_iat_exp_and_jti_are_deterministic_and_fresh(keypair):
    fixed_now = 1_700_000_000
    first = _decode(_mint(keypair, now=fixed_now, ttl_seconds=300), keypair, verify_exp=False)
    second = _decode(_mint(keypair, now=fixed_now, ttl_seconds=300), keypair, verify_exp=False)

    assert first["iat"] == fixed_now
    assert first["exp"] == fixed_now + 300
    assert first["exp"] - first["iat"] == 300  # boundary value is accepted
    assert first["jti"] != second["jti"]  # uuid4 per mint, so tokens are not replay-identical


def test_operations_accept_string_and_dedupe(keypair):
    claims = _decode(_mint(keypair, operations="read,submit,read"), keypair)
    assert claims["operations"] == ["read", "submit"]


def test_grant_id_is_normalized_to_lowercase(keypair):
    claims = _decode(_mint(keypair, grant_id="0F8FAD5B-D9CB-469F-A165-70867728950E"), keypair)
    assert claims["grant_id"] == "0f8fad5b-d9cb-469f-a165-70867728950e"


def test_numeric_ids_accept_digit_strings(keypair):
    claims = _decode(_mint(keypair, delegator_id="12", issue_id="340"), keypair)
    assert claims["delegator_id"] == "12"
    assert claims["issue_id"] == "340"


# --------------------------------------------------------------------------- #
# Rejection branches: each one is something the verifier would reject anyway
# (minting it would be a footgun), so the issuer must refuse it up front.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("ttl", [0, -1, 301, 3600])
def test_rejects_out_of_range_ttl(keypair, ttl):
    with pytest.raises(wt.WorkloadTokenInputError, match="ttl_seconds"):
        _mint(keypair, ttl_seconds=ttl)


@pytest.mark.parametrize("ttl", [120.0, "120", True])
def test_rejects_non_integer_ttl(keypair, ttl):
    with pytest.raises(wt.WorkloadTokenInputError, match="ttl_seconds"):
        _mint(keypair, ttl_seconds=ttl)


@pytest.mark.parametrize(
    "subject",
    ["", "plankton", "plankton:", "meepo:hermes:developer", "plankton:hermes developer", "plankton:" + "a" * 200],
)
def test_rejects_subject_outside_the_plankton_trust_profile(keypair, subject):
    with pytest.raises(wt.WorkloadTokenInputError, match="subject"):
        _mint(keypair, subject=subject)


@pytest.mark.parametrize("operations", [[], "", " , ", ["read", "delete"], ["READ"], ["read", "admin"]])
def test_rejects_operations_outside_the_contract(keypair, operations):
    with pytest.raises(wt.WorkloadTokenInputError, match="operation"):
        _mint(keypair, operations=operations)


@pytest.mark.parametrize("bad_id", [0, -3, "0", "-1", "007", "1.0", "abc", "", 1.5, True, None])
def test_rejects_non_positive_integer_delegator_id(keypair, bad_id):
    with pytest.raises(wt.WorkloadTokenInputError, match="delegator_id"):
        _mint(keypair, delegator_id=bad_id)


@pytest.mark.parametrize("bad_id", [0, "0", "abc", " 42", "42 "])
def test_rejects_non_positive_integer_issue_id(keypair, bad_id):
    with pytest.raises(wt.WorkloadTokenInputError, match="issue_id"):
        _mint(keypair, issue_id=bad_id)


@pytest.mark.parametrize(
    "grant_id",
    ["not-a-uuid", "", "0f8fad5bd9cb469fa16570867728950e", "urn:uuid:0f8fad5b-d9cb-469f-a165-70867728950e"],
)
def test_rejects_non_uuid_grant_id(keypair, grant_id):
    with pytest.raises(wt.WorkloadTokenInputError, match="grant_id"):
        _mint(keypair, grant_id=grant_id)


@pytest.mark.parametrize("ref", ["", "   ", "x" * 1001])
def test_rejects_blank_or_oversized_execution_ref(keypair, ref):
    with pytest.raises(wt.WorkloadTokenInputError, match="execution_ref"):
        _mint(keypair, execution_ref=ref)


def test_input_error_is_a_value_error(keypair):
    """Callers that only catch ValueError still see bad claims as programmer error."""
    assert issubclass(wt.WorkloadTokenInputError, ValueError)
    assert issubclass(wt.WorkloadTokenConfigError, wt.WorkloadTokenError)


# --------------------------------------------------------------------------- #
# Configuration: nothing is defaulted, nothing sandbox-specific is baked in.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("missing", ["key_path", "issuer", "audience"])
def test_missing_configuration_fails_closed(keypair, missing):
    with pytest.raises(wt.WorkloadTokenConfigError, match="BAYMAX_WORKLOAD"):
        _mint(keypair, **{missing: None})


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_configuration_counts_as_missing(keypair, value):
    with pytest.raises(wt.WorkloadTokenConfigError, match="BAYMAX_WORKLOAD_ISSUER"):
        _mint(keypair, issuer=value)


def test_configuration_can_come_from_the_environment(keypair, monkeypatch):
    monkeypatch.setenv(wt.KEY_PATH_ENV, keypair["path"])
    monkeypatch.setenv(wt.ISSUER_ENV, ISSUER)
    monkeypatch.setenv(wt.AUDIENCE_ENV, AUDIENCE)
    token = wt.mint_workload_token(
        subject=SUBJECT,
        delegator_id=7,
        issue_id=42,
        grant_id="0f8fad5b-d9cb-469f-a165-70867728950e",
        execution_ref="env-exec",
        operations=["read"],
    )
    assert _decode(token, keypair)["execution_ref"] == "env-exec"


def test_missing_key_file_is_a_config_error(tmp_path):
    absent = tmp_path / "absent.key.pem"
    with pytest.raises(wt.WorkloadTokenConfigError, match="BAYMAX_WORKLOAD_KEY_PATH"):
        wt.mint_workload_token(
            key_path=str(absent),
            issuer=ISSUER,
            audience=AUDIENCE,
            subject=SUBJECT,
            delegator_id=7,
            issue_id=42,
            grant_id="0f8fad5b-d9cb-469f-a165-70867728950e",
            execution_ref="exec-1",
            operations=["read"],
        )


def test_non_rsa_key_is_rejected(tmp_path):
    """An EC key would sign something that is not RS256 — refuse it at load time."""
    from cryptography.hazmat.primitives.asymmetric import ec

    ec_key = ec.generate_private_key(ec.SECP256R1())
    path = tmp_path / "ec.key.pem"
    path.write_bytes(
        ec_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    with pytest.raises(wt.WorkloadTokenConfigError, match="RSA"):
        _mint({"path": str(path)})


# --------------------------------------------------------------------------- #
# CLI: stdout carries the token and nothing else.
# --------------------------------------------------------------------------- #


def _run_cli(keypair, *args, extra_env=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("BAYMAX_WORKLOAD_")}
    env.update({wt.KEY_PATH_ENV: keypair["path"], wt.ISSUER_ENV: ISSUER, wt.AUDIENCE_ENV: AUDIENCE})
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(MODULE_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_cli_prints_only_the_token(keypair):
    result = _run_cli(
        keypair,
        "--issue-id", "42",
        "--grant-id", "0f8fad5b-d9cb-469f-a165-70867728950e",
        "--execution-ref", "cli-exec",
        "--delegator-id", "7",
        "--subject", SUBJECT,
        "--operations", "read,submit",
        "--ttl", "90",
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    lines = result.stdout.splitlines()
    assert len(lines) == 1  # no banner, no key path, no claims dump
    token = lines[0]
    assert token.count(".") == 2

    claims = _decode(token, keypair)
    assert claims["operations"] == ["read", "submit"]
    assert claims["execution_ref"] == "cli-exec"
    assert claims["exp"] - claims["iat"] == 90


def test_cli_reports_bad_input_on_stderr_with_nonzero_exit(keypair):
    result = _run_cli(
        keypair,
        "--issue-id", "0",
        "--grant-id", "0f8fad5b-d9cb-469f-a165-70867728950e",
        "--execution-ref", "cli-exec",
        "--delegator-id", "7",
        "--subject", SUBJECT,
    )
    assert result.returncode == 2
    assert result.stdout == ""  # never a partial/echoed token
    assert "issue_id" in result.stderr


def test_cli_fails_closed_without_configuration(keypair):
    result = _run_cli(
        keypair,
        "--issue-id", "42",
        "--grant-id", "0f8fad5b-d9cb-469f-a165-70867728950e",
        "--execution-ref", "cli-exec",
        "--delegator-id", "7",
        "--subject", SUBJECT,
        extra_env={wt.ISSUER_ENV: ""},
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert wt.ISSUER_ENV in result.stderr


# --------------------------------------------------------------------------- #
# Structural guard: this module carries no sandbox configuration and no key.
# --------------------------------------------------------------------------- #


def test_module_carries_no_sandbox_values_or_key_material():
    source = MODULE_PATH.read_text(encoding="utf-8")
    for forbidden in (
        "baymax-sandbox-minimal-comment",
        "baymax-bff-sandbox.shaoke.com",
        "BEGIN RSA PRIVATE KEY",
        "BEGIN PRIVATE KEY",
        "workload-agent.key.pem",
    ):
        assert forbidden not in source
    # The three knobs exist only as environment-variable names.
    assert wt.MAX_TTL_SECONDS == 300
    assert wt.ALLOWED_OPERATIONS == frozenset({"read", "evidence", "submit"})
