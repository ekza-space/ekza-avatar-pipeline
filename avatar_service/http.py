"""FastAPI transport for the private Studio checkout service."""
from __future__ import annotations

import io
import json
import re
import sqlite3
from typing import Callable
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, StreamingResponse

from avatar_harness import MAX_IMAGE_BYTES, MAX_RECIPE_BYTES
from .checkout import ArtifactDownload, CheckoutError, CheckoutService
from .studio_auth import InvalidAssertion, StudioAssertions, _decode


PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
MAX_CHECKOUT_BYTES = 8 * (MAX_RECIPE_BYTES + 4096)
IMAGE_TYPES = {"application/octet-stream", "image/png", "image/jpeg", "image/webp"}


def studio_keys(value: str) -> dict[str, bytes]:
    try:
        keys = json.loads(value)
        if not isinstance(keys, dict) or not all(isinstance(secret, str) for secret in keys.values()):
            raise ValueError
        return {key: _decode(secret) for key, secret in keys.items()}
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("AVATAR_STUDIO_ASSERTION_KEYS must map key IDs to unpadded base64url secrets") from exc


def private_json(value, status=200):
    return JSONResponse(value, status_code=status, headers=PRIVATE)


async def authenticated_request(request, assertions, *, limit=0, media_types=()):
    authorization = request.headers.getlist("authorization")
    if len(authorization) != 1 or not 7 < len(authorization[0]) <= 2048:
        raise CheckoutError(401, "authentication_required")

    headers = request.headers
    target = request.url.path
    raw_path = request.scope.get("raw_path")
    if request.scope["query_string"] or (raw_path is not None and raw_path != target.encode("utf-8")):
        raise CheckoutError(400, "invalid_request_target")

    key = headers.getlist("idempotency-key")
    length = headers.getlist("content-length")
    if len(key) > 1 or len(length) > 1 or (length and not re.fullmatch(r"[0-9]{1,12}", length[0])):
        raise CheckoutError(400, "invalid_request_headers")
    if length and int(length[0]) > limit:
        raise CheckoutError(413, "request_too_large")
    encodings = headers.getlist("content-encoding")
    types = headers.getlist("content-type")
    if encodings not in ([], ["identity"]) or (media_types and
            (len(types) != 1 or types[0].partition(";")[0].strip().lower() not in media_types)):
        raise CheckoutError(415, "unsupported_media_type")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise CheckoutError(413, "request_too_large")
        body.extend(chunk)

    body = bytes(body)
    idempotency_key = key[0] if key else None
    try:
        actor = assertions.authenticate(authorization[0], method=request.method, target=target,
                                        body=body, idempotency_key=idempotency_key)
    except InvalidAssertion as exc:
        raise CheckoutError(401, "authentication_required") from exc
    return actor, body, idempotency_key


def parse_json(body: bytes) -> dict:
    try:
        value = json.loads(body.decode("utf-8"))
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise CheckoutError(422, "invalid_json")


class ArtifactResponse(StreamingResponse):
    def __init__(self, artifact: ArtifactDownload):
        self.artifact = artifact
        headers = {
            **PRIVATE,
            "Content-Length": str(artifact.size),
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(artifact.filename, safe='')}",
            "X-Artifact-Sha256": artifact.sha256,
        }
        super().__init__(iter(lambda: artifact.stream.read(64 * 1024), b""), media_type=artifact.media_type,
                         headers=headers)

    async def __call__(self, scope, receive, send):
        with self.artifact:
            await super().__call__(scope, receive, send)


def create_app(service: CheckoutService, assertions: StudioAssertions, *, ready: Callable[[], None]) -> FastAPI:
    app = FastAPI(title="Ekza Avatar Pipeline", docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=False)

    @app.exception_handler(CheckoutError)
    async def checkout_error(_request, error):
        headers = {**PRIVATE, "X-Request-ID": uuid4().hex}
        if error.status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        if error.status == 429:
            headers["Retry-After"] = "60"
        return JSONResponse({"error": {"code": error.code}, "request_id": headers["X-Request-ID"]},
                            status_code=error.status, headers=headers)

    @app.get("/healthz")
    def health():
        return private_json({"status": "ok"})

    @app.get("/readyz")
    def readiness():
        try:
            ready()
        except (OSError, sqlite3.Error):
            return private_json({"status": "unavailable"}, 503)
        return private_json({"status": "ready"})

    @app.get("/v1/catalog")
    async def catalog(request: Request):
        await authenticated_request(request, assertions)
        return private_json(await run_in_threadpool(service.catalog))

    @app.post("/v1/uploads", status_code=201)
    async def upload(request: Request):
        actor, body, _ = await authenticated_request(request, assertions, limit=MAX_IMAGE_BYTES,
                                                       media_types=IMAGE_TYPES)
        result = await run_in_threadpool(service.upload, actor, io.BytesIO(body))
        return private_json(result, 201)

    @app.post("/v1/checkouts", status_code=201)
    async def create_checkout(request: Request):
        actor, body, key = await authenticated_request(request, assertions, limit=MAX_CHECKOUT_BYTES,
                                                        media_types=("application/json",))
        return private_json(await run_in_threadpool(service.create, actor, key, parse_json(body)), 201)

    @app.get("/v1/checkouts")
    async def list_checkouts(request: Request):
        actor, _, _ = await authenticated_request(request, assertions)
        return private_json(await run_in_threadpool(service.list_checkouts, actor))

    @app.get("/v1/checkouts/{checkout_id}")
    async def checkout(request: Request, checkout_id: str):
        actor, _, _ = await authenticated_request(request, assertions)
        return private_json(await run_in_threadpool(service.checkout, actor, checkout_id))

    @app.post("/v1/checkouts/{checkout_id}/payment-proofs", status_code=202)
    async def proof(request: Request, checkout_id: str):
        actor, body, _ = await authenticated_request(request, assertions, limit=1024,
                                                       media_types=("application/json",))
        await run_in_threadpool(service.proof, actor, checkout_id, parse_json(body))
        return private_json({"status": "pending_verification"}, 202)

    @app.get("/v1/jobs/{job_id}")
    async def job(request: Request, job_id: str):
        actor, _, _ = await authenticated_request(request, assertions)
        return private_json(await run_in_threadpool(service.job, actor, job_id))

    @app.get("/v1/jobs/{job_id}/artifacts/{artifact_id}")
    async def artifact(request: Request, job_id: str, artifact_id: str):
        actor, _, _ = await authenticated_request(request, assertions)
        download = await run_in_threadpool(service.artifact, actor, job_id, artifact_id)
        return ArtifactResponse(download)

    @app.post("/v1/jobs/{job_id}/cancel", status_code=204)
    async def cancel(request: Request, job_id: str):
        actor, _, _ = await authenticated_request(request, assertions)
        await run_in_threadpool(service.cancel, actor, job_id)
        return Response(status_code=204, headers=PRIVATE)

    return app
