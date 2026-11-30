"""Workload identity issuer — the *signing* half of the Baymax delivery chain.

The verifying half lives in sectumsempra-bff
(``src/modules/issue-delivery/workload-identity.ts``): a request whose JWT
header says ``alg: RS256`` is not a user token but a **runtime workload
identity** — "this grant lets this agent subject do exactly these things on
exactly this issue, right now". That side is already deployed on the sandbox;
this module is the missing issuer.

The claims emitted here are a verbatim mirror of the verifier's predicates
(``verifyWorkloadIdentity``), so a token that survives :func:`mint_workload_token`
also survives the server:

  * ``actor_type == "agent"``
  * ``sub`` starts with ``plankton:`` and is ≤200 chars
  * ``delegator_id`` / ``issue_id`` are pure decimal strings ``^[1-9][0-9]*$``
  * ``grant_id`` is a lowercase hex UUID (8-4-4-4-12)
  * ``execution_ref`` ≤1000 chars, ``jti`` ≤200 chars
  * ``iat`` / ``exp`` are integers, ``iat <= now < exp``, ``exp - iat <= 300``
  * ``operations`` is a non-empty subset of ``{read, evidence, submit}``
  * ``alg`` RS256, ``iss`` / ``aud`` byte-identical to the trust profile

Design boundary: this module **only** mints. It never reads the sandbox
configuration, never ships a key, never talks to the network, and never logs.
Everything is injected by the caller (or by ``BAYMAX_WORKLOAD_KEY_PATH`` /
``BAYMAX_WORKLOAD_ISSUER`` / ``BAYMAX_WORKLOAD_AUDIENCE``); a missing item is a
hard, explicit failure — no sandbox default ever gets baked in here.

Key handling: the RSA private key is read from a path supplied by the caller,
used once per mint, and never written anywhere. Do not place key material in
this directory, in fixtures, or in a commit.

CLI (prints the token on stdout and nothing else)::

    BAYMAX_WORKLOAD_KEY_PATH=/secure/workload.key.pem \\
    BAYMAX_WORKLOAD_ISSUER=... BAYMAX_WORKLOAD_AUDIENCE=... \\
    python workload_token.py --issue-id 42 --grant-id <uuid> \\
        --execution-ref run-1 --delegator-id 7 --subject plankton:hermes:developer \\
        --operations read,evidence --ttl 120
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
import uuid
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

__all__ = [
    "ALLOWED_OPERATIONS",
    "MAX_TTL_SECONDS",
    "PLANKTON_SUBJECT_PREFIX",
    "WorkloadTokenConfigError",
    "WorkloadTokenError",
    "WorkloadTokenInputError",
    "mint_workload_token",
]

#: Fixed by the verifier: the plankton trust profile only accepts this prefix
#: (``trustProfiles()`` binds the prefix to the profile that verified the token).
PLANKTON_SUBJECT_PREFIX = "plankton:"

#: Fixed by the verifier: the delivery contract has no wider agent operation.
ALLOWED_OPERATIONS = frozenset({"read", "evidence", "submit"})

#: Fixed by the verifier: ``claims.exp - claims.iat > 300`` is rejected.
MAX_TTL_SECONDS = 300

_MAX_SUBJECT_LEN = 200
_MAX_EXECUTION_REF_LEN = 1000
_MAX_JTI_LEN = 200

_NUMERIC = re.compile(r"^[1-9][0-9]*$")
_GRANT_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

KEY_PATH_ENV = "BAYMAX_WORKLOAD_KEY_PATH"
ISSUER_ENV = "BAYMAX_WORKLOAD_ISSUER"
AUDIENCE_ENV = "BAYMAX_WORKLOAD_AUDIENCE"


class WorkloadTokenError(Exception):
    """Base class for every failure this module raises on purpose."""


class WorkloadTokenConfigError(WorkloadTokenError):
    """Required configuration (key path / issuer / audience) is missing or unusable."""


class WorkloadTokenInputError(WorkloadTokenError, ValueError):
    """A caller-supplied claim value would produce a token the verifier rejects."""


def _resolve(explicit: str | None, env_name: str) -> str:
    """Explicit argument wins; otherwise the environment; otherwise a hard failure.

    An empty or whitespace-only value counts as missing — fail closed rather than
    signing with a half-configured profile.
    """
    value = explicit if explicit is not None else os.environ.get(env_name)
    if value is None or not str(value).strip():
        raise WorkloadTokenConfigError(
            f"{env_name} is not configured (pass it explicitly or set the environment variable)"
        )
    return str(value)


def _normalize_numeric(name: str, value: Any) -> str:
    """Accept a positive int or a canonical decimal string; emit the string claim."""
    if isinstance(value, bool):
        raise WorkloadTokenInputError(f"{name} must be a positive integer, not a bool")
    if isinstance(value, int):
        if value <= 0:
            raise WorkloadTokenInputError(f"{name} must be a positive integer, got {value}")
        return str(value)
    if isinstance(value, str):
        if not _NUMERIC.fullmatch(value):
            raise WorkloadTokenInputError(
                f"{name} must match ^[1-9][0-9]*$ (no sign, no zero, no padding), got {value!r}"
            )
        return value
    raise WorkloadTokenInputError(f"{name} must be a positive integer or decimal string, got {type(value).__name__}")


def _normalize_subject(subject: str) -> str:
    if not isinstance(subject, str):
        raise WorkloadTokenInputError("subject must be a string")
    if not subject.startswith(PLANKTON_SUBJECT_PREFIX):
        raise WorkloadTokenInputError(f"subject must start with {PLANKTON_SUBJECT_PREFIX!r}, got {subject!r}")
    if len(subject) > _MAX_SUBJECT_LEN:
        raise WorkloadTokenInputError(f"subject must be at most {_MAX_SUBJECT_LEN} chars, got {len(subject)}")
    identity = subject[len(PLANKTON_SUBJECT_PREFIX) :]
    if not identity.strip():
        raise WorkloadTokenInputError(f"subject must name an identity after {PLANKTON_SUBJECT_PREFIX!r}")
    if any(ch.isspace() for ch in subject):
        # A subject is an identifier joined into audit rows; whitespace there is a
        # spoofing surface (two identities rendering the same in a report).
        raise WorkloadTokenInputError(f"subject must not contain whitespace, got {subject!r}")
    return subject


def _normalize_operations(operations: Iterable[str] | str) -> list[str]:
    if isinstance(operations, str):
        raw: Sequence[str] = operations.split(",")
    elif isinstance(operations, Iterable):
        raw = list(operations)
    else:
        raise WorkloadTokenInputError("operations must be a comma-separated string or an iterable of strings")
    normalized: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise WorkloadTokenInputError(f"operations must be strings, got {type(item).__name__}")
        op = item.strip()
        if not op:
            raise WorkloadTokenInputError("operations must not contain blank entries")
        if op not in ALLOWED_OPERATIONS:
            raise WorkloadTokenInputError(
                f"operation {op!r} is outside the delivery contract; allowed: {sorted(ALLOWED_OPERATIONS)}"
            )
        if op not in normalized:
            normalized.append(op)
    if not normalized:
        raise WorkloadTokenInputError("operations must not be empty")
    return normalized


def _normalize_grant_id(grant_id: str | uuid.UUID) -> str:
    if isinstance(grant_id, uuid.UUID):
        return str(grant_id)
    if not isinstance(grant_id, str):
        raise WorkloadTokenInputError(f"grant_id must be a UUID string, got {type(grant_id).__name__}")
    lowered = grant_id.lower()
    if not _GRANT_ID.fullmatch(lowered):
        raise WorkloadTokenInputError(f"grant_id must be a canonical UUID (8-4-4-4-12 hex), got {grant_id!r}")
    # Verify the group layout is a real UUID, not just the right shape.
    try:
        uuid.UUID(lowered)
    except ValueError as exc:
        raise WorkloadTokenInputError(f"grant_id is not a valid UUID: {grant_id!r}") from exc
    return lowered


def _normalize_execution_ref(execution_ref: str) -> str:
    if not isinstance(execution_ref, str):
        raise WorkloadTokenInputError("execution_ref must be a string")
    if not execution_ref.strip():
        raise WorkloadTokenInputError("execution_ref must not be blank")
    if len(execution_ref) > _MAX_EXECUTION_REF_LEN:
        raise WorkloadTokenInputError(
            f"execution_ref must be at most {_MAX_EXECUTION_REF_LEN} chars, got {len(execution_ref)}"
        )
    return execution_ref


def _normalize_ttl(ttl_seconds: Any) -> int:
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
        raise WorkloadTokenInputError(f"ttl_seconds must be an integer, got {type(ttl_seconds).__name__}")
    if ttl_seconds <= 0:
        raise WorkloadTokenInputError(f"ttl_seconds must be positive, got {ttl_seconds}")
    if ttl_seconds > MAX_TTL_SECONDS:
        raise WorkloadTokenInputError(
            f"ttl_seconds must be at most {MAX_TTL_SECONDS} (verifier rejects exp - iat > {MAX_TTL_SECONDS}), "
            f"got {ttl_seconds}"
        )
    return ttl_seconds


def _load_signing_key(key_path: str):
    """Read the RSA private key from disk for one mint. Never cached, never logged."""
    path = Path(key_path)
    if not path.is_file():
        raise WorkloadTokenConfigError(
            f"workload signing key is not a readable file (check {KEY_PATH_ENV})"
        )
    try:
        material = path.read_bytes()
    except OSError as exc:
        raise WorkloadTokenConfigError(
            f"workload signing key could not be read (check {KEY_PATH_ENV}): {type(exc).__name__}"
        ) from exc

    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
    except ImportError as exc:  # pragma: no cover - cryptography ships with PyJWT[crypto]
        raise WorkloadTokenConfigError("cryptography is required to load the signing key") from exc

    try:
        if b"-----BEGIN" in material:
            key = serialization.load_pem_private_key(material, password=None)
        else:
            key = serialization.load_der_private_key(material, password=None)
    except (ValueError, TypeError) as exc:
        raise WorkloadTokenConfigError(
            "workload signing key is not an unencrypted private key (PEM or DER expected)"
        ) from exc
    if not isinstance(key, rsa.RSAPrivateKey):
        raise WorkloadTokenConfigError("workload signing key must be an RSA private key (RS256)")
    return key


def _sign(payload: dict[str, Any], key) -> str:
    try:
        import jwt
    except ImportError as exc:  # pragma: no cover - PyJWT is a core dependency of the host
        raise WorkloadTokenError("PyJWT is required to sign workload identities") from exc
    return jwt.encode(payload, key, algorithm="RS256")


def mint_workload_token(
    *,
    key_path: str | None = None,
    issuer: str | None = None,
    audience: str | None = None,
    subject: str,
    delegator_id: int | str,
    issue_id: int | str,
    grant_id: str | uuid.UUID,
    execution_ref: str,
    operations: Iterable[str] | str,
    ttl_seconds: int = 120,
    now: int | float | None = None,
) -> str:
    """Mint one short-lived RS256 workload identity for a delivery grant.

    Every value is either passed in or read from ``BAYMAX_WORKLOAD_KEY_PATH`` /
    ``BAYMAX_WORKLOAD_ISSUER`` / ``BAYMAX_WORKLOAD_AUDIENCE``. Nothing is
    defaulted: a missing key path, issuer or audience raises
    :class:`WorkloadTokenConfigError`.

    The returned JWT carries ``actor_type=agent`` and the exact claim set the
    Baymax ``verifyWorkloadIdentity()`` checks. ``jti`` is a fresh uuid4, so two
    mints never collide; ``iat = int(now)`` and ``exp = iat + ttl_seconds``.

    Raises :class:`WorkloadTokenInputError` (a ``ValueError``) for any claim the
    verifier would reject, and :class:`WorkloadTokenConfigError` for missing or
    unusable configuration. Fail-closed by construction: there is no path where
    a bad claim is silently coerced into a valid one.
    """
    resolved_key_path = _resolve(key_path, KEY_PATH_ENV)
    resolved_issuer = _resolve(issuer, ISSUER_ENV)
    resolved_audience = _resolve(audience, AUDIENCE_ENV)

    ttl = _normalize_ttl(ttl_seconds)
    issued_at = int(time.time() if now is None else now)

    payload: dict[str, Any] = {
        "actor_type": "agent",
        "sub": _normalize_subject(subject),
        "delegator_id": _normalize_numeric("delegator_id", delegator_id),
        "issue_id": _normalize_numeric("issue_id", issue_id),
        "grant_id": _normalize_grant_id(grant_id),
        "execution_ref": _normalize_execution_ref(execution_ref),
        "operations": _normalize_operations(operations),
        "iss": resolved_issuer,
        "aud": resolved_audience,
        "iat": issued_at,
        "exp": issued_at + ttl,
        "jti": str(uuid.uuid4()),
    }
    if len(payload["jti"]) > _MAX_JTI_LEN:  # pragma: no cover - uuid4 is 36 chars
        raise WorkloadTokenInputError("jti exceeds the verifier's length bound")

    return _sign(payload, _load_signing_key(resolved_key_path))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="workload_token.py",
        description=(
            "Mint a Baymax workload identity (RS256, ≤300s) and print it. "
            f"Key path / issuer / audience come from {KEY_PATH_ENV}, {ISSUER_ENV}, {AUDIENCE_ENV}."
        ),
    )
    parser.add_argument("--issue-id", required=True, help="Baymax issue id (positive integer)")
    parser.add_argument("--grant-id", required=True, help="delivery grant id (UUID)")
    parser.add_argument("--execution-ref", required=True, help="execution reference for this run")
    parser.add_argument("--delegator-id", required=True, help="delegating user id (positive integer)")
    parser.add_argument("--subject", required=True, help="agent subject, e.g. plankton:hermes:developer")
    parser.add_argument("--operations", default="read", help="comma-separated subset of read,evidence,submit")
    parser.add_argument("--ttl", type=int, default=120, dest="ttl_seconds", help="lifetime in seconds (1-300)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point: stdout is the token and nothing else; failures go to stderr."""
    args = _build_parser().parse_args(argv)
    try:
        token = mint_workload_token(
            subject=args.subject,
            delegator_id=args.delegator_id,
            issue_id=args.issue_id,
            grant_id=args.grant_id,
            execution_ref=args.execution_ref,
            operations=args.operations,
            ttl_seconds=args.ttl_seconds,
        )
    except WorkloadTokenError as exc:
        # No traceback, no key path, no partial token mid-flight.
        print(f"workload_token: {exc}", file=sys.stderr)
        return 2
    print(token)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess in tests
    raise SystemExit(main())
