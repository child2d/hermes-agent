"""Issue-side tests for the Baymax workload identity issuer.

Three layers, on purpose with different authority:

* **Claim shape** — ``_decode`` + ``_mirror_verify``: local, always runs. This only
  asserts the *shape* of the claim set (types, prefixes, value space, window
  arithmetic) and is a Python restatement, so it proves nothing about what the
  JavaScript verifier does and is not the authority on boundary values.
* **Issuer behaviour** — ``test_issuer_refuses_*`` / ``test_rejects_*``: local,
  always runs, and the durable guard for the UTF-16 code-unit and ECMAScript-trim
  rules. These assert on our module, not on the server.
* **Cross-repo contract** — ``test_real_verifier_*``: the authority on what the
  server accepts. They compile and run the real ``verifyWorkloadIdentity`` from
  sectumsempra-bff (``src/modules/issue-delivery/workload-identity.ts``), so they
  need node, that checkout (``BAYMAX_BFF_REPO``, default
  ``~/Repository/shaoke/codeup/sectumsempra-bff``) and its typescript install; if
  any of the three is missing they skip with an explicit reason rather than fail
  green.

Local-only part: the RSA keypair is generated into a session ``tmp_path`` and no
sandbox value (issuer, audience, key) appears in this file; the private key never
leaves the temp directory. Not local: the contract tests reach into the BFF
checkout and shell out to node.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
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
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    key_path = directory / "workload.key.pem"
    key_path.write_bytes(private_pem)
    key_path.chmod(0o600)
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return {"path": str(key_path), "public_pem": public_pem, "private_pem": private_pem}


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


_JS_WHITESPACE = (
    "\t\n\v\f\r "
    "\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def _js_len(value: str) -> int:
    """ECMAScript ``String.prototype.length``: UTF-16 code units.

    Spelled out here (rather than reusing the module's helper) so this assertion has
    an independent source of truth for the arithmetic.
    """
    return len(value.encode("utf-16-le")) // 2


def _js_trim(value: str) -> str:
    """ECMAScript ``String.prototype.trim()`` over the WhiteSpace + LineTerminator set."""
    start, end = 0, len(value)
    while start < end and value[start] in _JS_WHITESPACE:
        start += 1
    while end > start and value[end - 1] in _JS_WHITESPACE:
        end -= 1
    return value[start:end]


def _mirror_verify(claims, now, issuer=ISSUER, audience=AUDIENCE):
    """Claim-*shape* restatement of ``verifyWorkloadIdentity()``.

    Scope, deliberately limited: this proves the claim set has the right types,
    prefixes and value space. It is **not** the authority on boundary values — a
    restatement written in one language cannot prove what the JS verifier does.
    That is what ``test_real_verifier_*`` below is for: those tests run the actual
    compiled ``workload-identity.ts``.
    """
    numeric = lambda v: isinstance(v, str) and re.fullmatch(r"[1-9][0-9]*", v) is not None
    bounded = lambda v, max_len: isinstance(v, str) and bool(_js_trim(v)) and _js_len(v) <= max_len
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
    # One clock for both sides: minting at the wall clock and then judging `iat` against
    # a *second* clock read makes the assertion flaky across a second boundary.
    fixed_now = int(time.time())
    token = _mint(keypair, now=fixed_now)

    header = jwt.get_unverified_header(token)
    assert header["alg"] == "RS256"

    claims = _decode(token, keypair)  # signature + iss + aud + exp all checked
    _mirror_verify(claims, fixed_now)
    assert claims["iat"] == fixed_now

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


def test_cli_requires_explicit_operations(keypair):
    """No silent default: omitting --operations must fail instead of minting ["read"]."""
    result = _run_cli(
        keypair,
        "--issue-id", "42",
        "--grant-id", "0f8fad5b-d9cb-469f-a165-70867728950e",
        "--execution-ref", "cli-exec",
        "--delegator-id", "7",
        "--subject", SUBJECT,
    )
    assert result.returncode == 2
    assert result.stdout == ""  # a missing scope must never produce a token
    assert "--operations" in result.stderr


def test_cli_reports_bad_input_on_stderr_with_nonzero_exit(keypair):
    result = _run_cli(
        keypair,
        "--issue-id", "0",
        "--grant-id", "0f8fad5b-d9cb-469f-a165-70867728950e",
        "--execution-ref", "cli-exec",
        "--delegator-id", "7",
        "--subject", SUBJECT,
        "--operations", "read",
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
        "--operations", "read",
        extra_env={wt.ISSUER_ENV: ""},
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert wt.ISSUER_ENV in result.stderr


# --------------------------------------------------------------------------- #
# ECMAScript semantics. The verifier is JavaScript, so a bound of "≤200" means
# 200 UTF-16 code units and "blank" means empty after String.prototype.trim().
# Python ``len``/``str.strip`` are different functions: using them mints tokens
# the server is guaranteed to reject.
# --------------------------------------------------------------------------- #


def test_utf16_length_counts_code_units_not_code_points():
    assert wt.utf16_length("abc") == 3
    assert wt.utf16_length("\u00e9") == 1  # é: one unit
    assert wt.utf16_length("\U0001f600") == 2  # emoji: surrogate pair
    trap = "plankton:" + "\U0001f600" * 100
    assert wt.utf16_length(trap) == 209
    assert len(trap) == 109  # what Python len() would have said: comfortably "inside" 200


def test_ecmascript_trim_is_not_python_str_strip():
    assert wt.ecmascript_trim("\ufeff\t\n \u3000") == ""
    assert wt.ecmascript_trim("\u3000x\u3000") == "x"
    # U+001C is whitespace to Python but not to ECMAScript: String.trim() keeps it.
    assert wt.ecmascript_trim("\x1cx") == "\x1cx"
    assert "\x1c".isspace()  # the two notions really do differ
    assert "\ufeff".strip() == "\ufeff"  # and Python strip() does not remove a BOM


@pytest.mark.parametrize(
    "overrides",
    [
        {"subject": "plankton:" + "\U0001f600" * 100},  # 209 UTF-16 units / 109 code points
        {"subject": "plankton:\ufeff"},  # identity is a BOM: blank under String.trim()
        {"subject": "plankton:\u3000"},  # ideographic space: blank under String.trim()
        {"execution_ref": "\U0001f600" * 501},  # 1002 units / 501 code points
        {"execution_ref": "\U0001f600" * 500 + "a"},  # 1001 units / 501 code points
        {"execution_ref": "\ufeff"},  # blank under String.trim(), non-blank for str.strip()
        {"subject": "plankton:a\U0001f600" + "\u00a0"},  # NBSP trailing: whitespace in JS
    ],
)
def test_issuer_refuses_ecmascript_boundary_violations(keypair, overrides):
    """Each of these would be signed today by a Python-semantics issuer and rejected by the server."""
    with pytest.raises(wt.WorkloadTokenInputError):
        _mint(keypair, **overrides)


# --------------------------------------------------------------------------- #
# Contract tests against the REAL verifier.
#
# The verifier under test is the compiled `workload-identity.ts` from the
# sectumsempra-bff checkout (path from `BAYMAX_BFF_REPO`, default
# ~/Repository/shaoke/codeup/sectumsempra-bff): compiled by that repo's own tsc
# with that repo's own @nestjs/jwt 11 / jsonwebtoken 9 — i.e. the same code and
# the same runtime the sandbox runs, not a restatement of its rules. It is a
# cross-repo fixture: when node/that checkout/tsc are absent the tests skip
# loudly, and the Python-level regressions above keep guarding the boundary.
# --------------------------------------------------------------------------- #

_RV_DRIVER = r"""
const fs = require('fs');
const path = require('path');
require('reflect-metadata');
const { verifyWorkloadIdentity } = require(path.join(__dirname, 'build', 'workload-identity.js'));
const cases = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const out = cases.map((c) => {
  try {
    return { name: c.name, ok: true, claims: verifyWorkloadIdentity(c.token, c.env, c.now) };
  } catch (err) {
    return { name: c.name, ok: false, message: err && err.message, code: err && err.name };
  }
});
process.stdout.write(JSON.stringify(out));
"""


def _bff_repo() -> Path:
    raw = os.environ.get("BAYMAX_BFF_REPO")
    return Path(raw).expanduser() if raw else Path.home() / "Repository/shaoke/codeup/sectumsempra-bff"


@pytest.fixture(scope="session")
def real_verifier(tmp_path_factory):
    """Compile the BFF verifier once and return ``run(cases) -> verdicts``."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed: cannot run the real sectumsempra-bff verifier")
    assert node is not None  # narrowed for the closure below
    repo = _bff_repo()
    verifier_ts = repo / "src" / "modules" / "issue-delivery" / "workload-identity.ts"
    if not verifier_ts.is_file():
        pytest.skip(f"verifier source not found ({verifier_ts}); set BAYMAX_BFF_REPO to the BFF checkout")
    tsc = repo / "node_modules" / ".bin" / "tsc"
    if not tsc.is_file():
        pytest.skip(f"typescript is not installed in {repo}/node_modules")

    workdir = tmp_path_factory.mktemp("real-verifier")
    build = workdir / "build"
    compiled = subprocess.run(
        [
            str(tsc), str(verifier_ts),
            "--outDir", str(build),
            "--module", "commonjs",
            "--target", "ES2021",
            "--experimentalDecorators",
            "--emitDecoratorMetadata",
            "--esModuleInterop",
            "--skipLibCheck",
        ],
        capture_output=True,
        text=True,
        cwd=str(repo),
        check=False,
    )
    assert compiled.returncode == 0, f"tsc failed:\n{compiled.stdout}\n{compiled.stderr}"
    assert (build / "workload-identity.js").is_file(), "tsc emitted no workload-identity.js"
    driver = workdir / "rv_driver.cjs"
    driver.write_text(_RV_DRIVER, encoding="utf-8")

    env = dict(os.environ)
    env["NODE_PATH"] = str(repo / "node_modules")
    env["PATH"] = str(Path(node).parent) + os.pathsep + env.get("PATH", "")

    def run(cases):
        cases_file = workdir / "cases.json"
        cases_file.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
        done = subprocess.run(
            [node, str(driver), str(cases_file)],
            capture_output=True, text=True, env=env, cwd=str(workdir), check=False,
        )
        assert done.returncode == 0, f"verifier driver failed:\n{done.stdout}\n{done.stderr}"
        return json.loads(done.stdout)

    return run


def _verifier_env(keypair) -> dict:
    return {
        "BAYMAX_AGENT_PUBLIC_KEY": keypair["public_pem"].decode("ascii"),
        "BAYMAX_AGENT_ISSUER": ISSUER,
        "BAYMAX_AGENT_AUDIENCE": AUDIENCE,
    }


def _handcraft(keypair, now, **overrides):
    """Sign a token directly, bypassing the module's validation (to probe the verifier)."""
    claims = {
        "actor_type": "agent",
        "sub": SUBJECT,
        "delegator_id": "7",
        "issue_id": "42",
        "grant_id": "0f8fad5b-d9cb-469f-a165-70867728950e",
        "execution_ref": "handcrafted-1",
        "operations": ["read"],
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "exp": now + 60,
        "jti": str(uuid.uuid4()),
    }
    claims.update(overrides)
    return jwt.encode(claims, keypair["private_pem"], algorithm="RS256")


def test_real_verifier_rejects_the_python_length_traps(real_verifier, keypair):
    """The three shapes Challenger measured: Python-legal, ECMAScript-oversized.

    Signed by hand here so the verdict is the verifier's alone — it does not depend
    on our module refusing anything.
    """
    now = int(time.time())
    traps = {
        "subject 100 emoji": {"sub": "plankton:" + "\U0001f600" * 100},
        "execution_ref 501 emoji": {"execution_ref": "\U0001f600" * 501},
        "execution_ref BOM only": {"execution_ref": "\ufeff"},
    }
    cases = [
        {"name": name, "token": _handcraft(keypair, now, **overrides), "env": _verifier_env(keypair), "now": now}
        for name, overrides in traps.items()
    ]
    verdicts = {row["name"]: row for row in real_verifier(cases)}
    for name in traps:
        assert verdicts[name]["ok"] is False, f"{name}: real verifier unexpectedly accepted it"
    # Why the trap was invisible to Python checks: len() says these are well inside bounds.
    assert len(traps["subject 100 emoji"]["sub"]) <= 200
    assert len(traps["execution_ref 501 emoji"]["execution_ref"]) <= 1000
    assert traps["execution_ref BOM only"]["execution_ref"].strip() == "\ufeff"


def test_real_verifier_accepts_module_tokens_at_the_ecmascript_boundary(real_verifier, keypair):
    """The other direction: anything we mint must be accepted — no false mints."""
    now = int(time.time())
    legal = {
        "subject 200 units exactly": {"subject": "plankton:" + "\U0001f600" * 95 + "a"},
        "subject 199 units": {"subject": "plankton:" + "\U0001f600" * 95},
        "execution_ref 1000 units exactly": {"execution_ref": "\U0001f600" * 500},
        "execution_ref single emoji": {"execution_ref": "\U0001f642"},
        "execution_ref U+001C (Python whitespace, JS not)": {"execution_ref": "\x1c"},
        "subject with CJK": {"subject": "plankton:\u5f00\u53d1\u8005"},
    }
    cases = []
    for name, overrides in legal.items():
        token = _mint(keypair, now=now, **overrides)
        cases.append({"name": name, "token": token, "env": _verifier_env(keypair), "now": now})

    verdicts = {row["name"]: row for row in real_verifier(cases)}
    failures = {name: verdicts[name].get("message") for name in legal if not verdicts[name]["ok"]}
    assert not failures, f"real verifier rejected tokens this issuer minted: {failures}"

    # The boundary values really are at the boundary (not accidentally tiny).
    assert wt.utf16_length(legal["subject 200 units exactly"]["subject"]) == 200
    assert wt.utf16_length(legal["execution_ref 1000 units exactly"]["execution_ref"]) == 1000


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
