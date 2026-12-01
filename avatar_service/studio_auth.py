"""Validate a request-bound Studio backend assertion, not an end-user token."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import re
import time
from uuid import UUID


TOKEN_TYPE = "ekza-avatar-request+jwt"
ISSUER = "ekza-studio"
AUDIENCE = "ekza-avatar-pipeline"
MAX_LIFETIME = 60
KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
SEGMENT = re.compile(r"[A-Za-z0-9_-]+")
CLAIMS = {"iss", "aud", "sub", "iat", "exp", "method", "target", "body_sha256", "idempotency_key"}


class InvalidAssertion(ValueError):
    """Studio authentication is missing or invalid."""


@dataclass(frozen=True)
class StudioPrincipal:
    account_id: str


def _decode(segment: str) -> bytes:
    if not SEGMENT.fullmatch(segment):
        raise InvalidAssertion("Invalid Studio assertion")
    data = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    if base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii") != segment:
        raise InvalidAssertion("Invalid Studio assertion")
    return data


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidAssertion("Duplicate assertion field")
        result[key] = value
    return result


def _object(segment):
    value = json.loads(_decode(segment).decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(value, dict):
        raise InvalidAssertion("Invalid Studio assertion")
    return value


class StudioAssertions:
    def __init__(self, keys: dict[str, bytes], *, now=time.time):
        if not keys or any(
            not isinstance(kid, str) or not KEY_ID.fullmatch(kid)
            or not isinstance(secret, bytes) or len(secret) < 32
            for kid, secret in keys.items()
        ):
            raise ValueError("Configure at least one Studio key of 32 bytes or more")
        self._keys = dict(keys)
        self._now = now

    def authenticate(
        self, authorization: str, *, method: str, target: str, body: bytes, idempotency_key: str | None,
    ) -> StudioPrincipal:
        if not isinstance(authorization, str) or not 7 < len(authorization) <= 2048:
            raise InvalidAssertion("Studio authentication required")
        scheme, _, assertion = authorization.partition(" ")
        if scheme.lower() != "bearer":
            raise InvalidAssertion("Studio authentication required")
        try:
            header_token, claims_token, signature_token = assertion.split(".")
            header = _object(header_token)
            if (set(header) != {"alg", "typ", "kid"} or header.get("alg") != "HS256"
                    or header.get("typ") != TOKEN_TYPE or not isinstance(header.get("kid"), str)):
                raise InvalidAssertion("Invalid Studio assertion")
            key = self._keys.get(header["kid"])
            if key is None:
                raise InvalidAssertion("Invalid Studio assertion")
            signed = f"{header_token}.{claims_token}".encode("ascii")
            if not hmac.compare_digest(_decode(signature_token), hmac.digest(key, signed, "sha256")):
                raise InvalidAssertion("Invalid Studio assertion")
            claims = _object(claims_token)
            if set(claims) != CLAIMS:
                raise InvalidAssertion("Invalid Studio assertion")
            now = int(self._now())
            issued, expires = claims["iat"], claims["exp"]
            account = claims["sub"]
            if (
                claims["iss"] != ISSUER or claims["aud"] != AUDIENCE
                or type(issued) is not int or type(expires) is not int
                or not (issued <= now + 5 and now < expires and 0 < expires - issued <= MAX_LIFETIME)
                or not isinstance(account, str) or str(UUID(account)) != account
                or claims["method"] != method or method not in ("GET", "POST")
                or claims["target"] != target or not target.startswith("/v1/")
                or claims["body_sha256"] != hashlib.sha256(body).hexdigest()
                or claims["idempotency_key"] != idempotency_key
            ):
                raise InvalidAssertion("Invalid Studio assertion")
            return StudioPrincipal(account)
        except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
            raise InvalidAssertion("Invalid Studio assertion") from exc
