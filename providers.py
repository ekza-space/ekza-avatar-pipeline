"""Vision providers for proposing an avatar recipe from a sketch."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from http.client import HTTPException
from ipaddress import ip_address
import json
import os
import re
from time import monotonic, time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


REQUEST_TIMEOUT = 30
MAX_RESPONSE_BYTES = 1024 * 1024
IMAGE_TYPES = {"image/gif", "image/jpeg", "image/png", "image/webp"}
PROVIDER_RECEIPT = "provider-receipt.json"
PROVIDER_KEYS = {
    "openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "compatible": "AVATAR_COMPATIBLE_API_KEY",
}
RECEIPT_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
TOKEN_FIELDS = (
    "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_write_input_tokens",
    "cache_write_5m_input_tokens", "cache_write_1h_input_tokens", "reasoning_output_tokens",
)
CACHE_WRITE_TOKEN_FIELDS = {
    "cache_write_5m": "cache_write_5m_input_tokens",
    "cache_write_1h": "cache_write_1h_input_tokens",
    "cache_write_30m": "cache_write_30m_input_tokens",
    "cache_write_12h": "cache_write_12h_input_tokens",
}
OPENAI_CACHE_WRITE_DETAILS = {
    CACHE_WRITE_TOKEN_FIELDS["cache_write_30m"]: "ttl_30m_tokens",
    CACHE_WRITE_TOKEN_FIELDS["cache_write_12h"]: "ttl_12h_tokens",
}


class ProviderError(RuntimeError):
    """A provider could not produce usable recipe text."""


@dataclass
class _ResponseMetadata:
    status: int | None = None
    request_id: str | None = None

    def capture(self, status, headers) -> None:
        self.status = status
        if headers:
            self.request_id = _identifier(headers.get("x-request-id")) or _identifier(headers.get("request-id"))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Redirected POSTs must never carry the sketch or the provider key.
        return None


def _key(name: str, *, required: bool = True) -> str | None:
    value = os.environ.get(name, "").strip()
    if not value:
        if required:
            raise ProviderError(f"Set {name} to use this provider.")
        return None
    if not value.isascii() or any(char.isspace() or not char.isprintable() for char in value):
        raise ProviderError(f"{name} is not a valid HTTP credential.")
    return value


def _compatible_url(base_url: str | None) -> tuple[str, bool]:
    message = (
        "Set a compatible base URL using HTTPS or loopback HTTP, "
        "such as http://127.0.0.1:8000/v1."
    )
    if not base_url or any(char.isspace() or not char.isprintable() for char in base_url):
        raise ProviderError(message)
    try:
        parsed = urlsplit(base_url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ProviderError(message) from None
    if (
        not host
        or parsed.username is not None
        or parsed.password is not None
        or port == 0
        or "?" in base_url
        or "#" in base_url
    ):
        raise ProviderError(message)
    try:
        loopback = ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if parsed.scheme != "https":
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority += f":{port}"
        if parsed.scheme != "http" or not loopback or authority != parsed.netloc.lower():
            raise ProviderError(message)
    path = parsed.path.rstrip("/") + "/chat/completions"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", "")), loopback


def provider_configured(provider: str | None, model: str | None, base_url: str | None) -> bool:
    key = PROVIDER_KEYS.get(provider)
    if key is None or not model or not model.strip():
        return False
    try:
        loopback = provider == "compatible" and _compatible_url(base_url)[1]
        _key(key, required=not loopback)
    except ProviderError:
        return False
    return True


def _post_json(
    url: str, headers: dict, payload: dict, name: str, *, loopback: bool = False,
    metadata: _ResponseMetadata | None = None, timeout: int = REQUEST_TIMEOUT,
) -> dict:
    # A proxy from the environment must not export a request intended for a local model.
    handlers = [_NoRedirect()]
    if loopback:
        handlers.append(ProxyHandler({}))
    opener = build_opener(*handlers)
    try:
        request = Request(
            url,
            data=json.dumps(payload, allow_nan=False).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json", **headers},
            method="POST",
        )
        deadline = monotonic() + timeout
        with opener.open(request, timeout=timeout) as response:
            if metadata is not None:
                metadata.capture(response.status, response.headers)
            raw = bytearray()
            while len(raw) <= MAX_RESPONSE_BYTES:
                if monotonic() >= deadline:
                    raise TimeoutError
                chunk = response.read1(min(64 * 1024, MAX_RESPONSE_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
    except HTTPError as error:
        if metadata is not None:
            metadata.capture(error.code, error.headers)
        error.close()
        raise ProviderError(f"{name} returned HTTP {error.code}.") from None
    except (URLError, OSError, ValueError, HTTPException, TypeError):
        raise ProviderError(f"{name} request failed or timed out.") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ProviderError(f"{name} returned an oversized response.")
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise ProviderError(f"{name} returned invalid JSON.") from None
    if not isinstance(body, dict):
        raise ProviderError(f"{name} returned an unexpected response.")
    return body


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _identifier(value) -> str | None:
    return value if isinstance(value, str) and RECEIPT_IDENTIFIER.fullmatch(value) else None


def _tokens(value) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else None


def _usage(provider: str, body: dict) -> dict | None:
    usage = _object(body.get("usage"))
    if provider in ("openai", "anthropic"):
        input_tokens, output_tokens = (_tokens(usage.get(key)) for key in ("input_tokens", "output_tokens"))
        output_details = _object(usage.get("output_tokens_details"))
    else:
        input_tokens, output_tokens = (_tokens(usage.get(key)) for key in ("prompt_tokens", "completion_tokens"))
        output_details = _object(usage.get("completion_tokens_details"))
    if input_tokens is None or output_tokens is None:
        return None

    write_5m = write_1h = None
    write_details = {}
    if provider == "anthropic":
        raw_cache = (usage.get("cache_read_input_tokens"), usage.get("cache_creation_input_tokens"))
        details = _object(usage.get("cache_creation"))
        raw_ttl = (details.get("ephemeral_5m_input_tokens"), details.get("ephemeral_1h_input_tokens"))
        if any(value is not None and _tokens(value) is None for value in (*raw_cache, *raw_ttl)):
            return None
        cached, written = raw_cache
        write_5m, write_1h = raw_ttl
        input_tokens += (cached or 0) + (written or 0)
        if _tokens(input_tokens) is None:
            return None
        reasoning = _tokens(output_details.get("thinking_tokens"))
    else:
        details_key = "input_tokens_details" if provider == "openai" else "prompt_tokens_details"
        details = _object(usage.get(details_key))
        cached, written = details.get("cached_tokens"), details.get("cache_write_tokens")
        if any(value is not None and _tokens(value) is None for value in (cached, written)):
            return None
        if provider == "openai":
            ttl = _object(details.get("cache_write_tokens_details"))
            for field, key in OPENAI_CACHE_WRITE_DETAILS.items():
                if key in ttl:
                    count = _tokens(ttl[key])
                    if count is None and ttl[key] is not None:
                        return None
                    write_details[field] = count
        reasoning = _tokens(output_details.get("reasoning_tokens"))

    if (cached or 0) + (written or 0) > input_tokens:
        return None
    write_total = (write_5m or 0) + (write_1h or 0) + sum(count or 0 for count in write_details.values())
    if write_total > (written or 0):
        return None
    if reasoning is not None and reasoning > output_tokens:
        reasoning = None
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": cached,
        "cache_write_input_tokens": written,
        "cache_write_5m_input_tokens": write_5m,
        "cache_write_1h_input_tokens": write_1h,
        "reasoning_output_tokens": reasoning,
        **write_details,
    }


def _receipt(provider: str, body: dict | None, metadata: _ResponseMetadata) -> dict:
    reply = _object(body)
    tier = reply.get("service_tier") or _object(reply.get("usage")).get("service_tier")
    return {
        "version": 1,
        "observed_at": int(time()),
        "http_status": metadata.status,
        "request_id": metadata.request_id,
        "response_id": _identifier(reply.get("id")),
        "response_model": _identifier(reply.get("model")),
        "service_tier": _identifier(tier),
        "usage": _usage(provider, reply),
    }


def validate_provider_receipt(receipt: dict) -> dict:
    identifiers = ("request_id", "response_id", "response_model", "service_tier")
    if (not isinstance(receipt, dict) or set(receipt) != {"version", "observed_at", "http_status", "usage", *identifiers}
            or type(receipt["version"]) is not int or receipt["version"] != 1
            or type(receipt["observed_at"]) is not int or not 0 <= receipt["observed_at"] < 2**63
            or type(receipt["http_status"]) is not int or not 100 <= receipt["http_status"] <= 599
            or any(receipt[key] is not None and _identifier(receipt[key]) is None for key in identifiers)):
        raise ValueError("Invalid provider receipt")
    usage = receipt["usage"]
    if usage is not None and (
        not isinstance(usage, dict) or not set(TOKEN_FIELDS) <= usage.keys() <= set(TOKEN_FIELDS) | OPENAI_CACHE_WRITE_DETAILS.keys()
        or any(_tokens(usage[key]) is None for key in ("input_tokens", "output_tokens"))
        or any(value is not None and _tokens(value) is None for value in usage.values())
    ):
        raise ValueError("Invalid provider token totals")
    if usage is not None:
        cache_read = usage["cache_read_input_tokens"] or 0
        cache_write = usage["cache_write_input_tokens"] or 0
        write_total = sum(usage.get(field) or 0 for field in CACHE_WRITE_TOKEN_FIELDS.values())
        reasoning = usage["reasoning_output_tokens"] or 0
        if (cache_read + cache_write > usage["input_tokens"] or write_total > cache_write
                or reasoning > usage["output_tokens"]):
            raise ValueError("Provider token breakdown exceeds its totals")
    return receipt


def _content_text(blocks: object, text_type: str) -> str:
    if not isinstance(blocks, list):
        return ""
    return "\n".join(
        block["text"]
        for block in blocks
        if isinstance(block, dict)
        and block.get("type") == text_type
        and isinstance(block.get("text"), str)
    )


def _openai_text(body: dict) -> str:
    items = body.get("output")
    if not isinstance(items, list) or body.get("status") not in (None, "completed"):
        return ""
    return "\n".join(
        _content_text(item.get("content"), "output_text")
        for item in items
        if isinstance(item, dict) and item.get("type") == "message"
    )


def _compatible_text(body: dict) -> str:
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else _content_text(content, "text")


def propose(
    provider: str,
    model: str,
    prompt: str,
    schema: dict,
    image_bytes: bytes,
    media_type: str,
    *,
    base_url: str | None = None,
    compatible_structured_output: bool = False,
    max_output_tokens: int | None = None,
    record_receipt: Callable[[dict], None] | None = None,
    additional_images: tuple[tuple[bytes, str], ...] = (),
    timeout: int | None = None,
    compatible_no_thinking: bool = False,
) -> str:
    """Return provider text for a vision request. The caller validates the recipe."""
    if not model.strip():
        raise ProviderError("Select a vision model.")
    if compatible_structured_output and provider not in ("compatible", "openai-compatible"):
        raise ProviderError("JSON Schema output can be enabled only for a compatible endpoint.")
    images = ((image_bytes, media_type), *additional_images)
    if len(images) > 2 or any(not raw or mime not in IMAGE_TYPES for raw, mime in images):
        raise ProviderError("The provider requires a PNG, JPEG, WebP, or GIF sketch.")

    encoded = [(base64.b64encode(raw).decode("ascii"), mime) for raw, mime in images]
    image_urls = [f"data:{mime};base64,{data}" for data, mime in encoded]

    def request(url, headers, payload, name, **options):
        if timeout is not None:
            options["timeout"] = timeout
        if record_receipt is None:
            return _post_json(url, headers, payload, name, **options)
        metadata = _ResponseMetadata()
        reply = None
        try:
            reply = _post_json(url, headers, payload, name, metadata=metadata, **options)
            return reply
        finally:
            if metadata.status is not None:
                record_receipt(_receipt(provider, reply, metadata))

    if provider == "openai":
        name = "OpenAI"
        body = request(
            "https://api.openai.com/v1/responses",
            {"Authorization": f"Bearer {_key('OPENAI_API_KEY')}"},
            {
                "model": model,
                "store": False,
                **({"max_output_tokens": max_output_tokens} if max_output_tokens is not None else {}),
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": prompt},
                            *({"type": "input_image", "image_url": url, "detail": "auto"} for url in image_urls),
                        ],
                    }
                ],
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "avatar_recipe",
                        "strict": True,
                        "schema": schema,
                    }
                },
            },
            name,
        )
        text = _openai_text(body)
    else:
        instruction = (
            prompt
            + "\n\nReturn only a JSON object matching this JSON schema.\n"
            + json.dumps(schema, allow_nan=False)
        )
        if provider == "anthropic":
            name = "Anthropic"
            body = request(
                "https://api.anthropic.com/v1/messages",
                {
                    "x-api-key": _key("ANTHROPIC_API_KEY"),
                    "anthropic-version": "2023-06-01",
                },
                {
                    "model": model,
                    "max_tokens": 4096 if max_output_tokens is None else max_output_tokens,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                *({
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": mime,
                                        "data": data,
                                    },
                                } for data, mime in encoded),
                                {"type": "text", "text": instruction},
                            ],
                        }
                    ],
                },
                name,
            )
            text = _content_text(body.get("content"), "text")
        elif provider in ("compatible", "openai-compatible"):
            name = "Compatible provider"
            url, loopback = _compatible_url(base_url)
            key = _key("AVATAR_COMPATIBLE_API_KEY", required=not loopback)
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            response_format = {}
            if compatible_structured_output:
                response_format["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "avatar_recipe", "strict": True, "schema": schema},
                }
            body = request(
                url,
                headers,
                {
                    "model": model,
                    **({"reasoning_effort": "none"} if compatible_no_thinking else {}),
                    **({"max_tokens": max_output_tokens} if max_output_tokens is not None else {}),
                    **response_format,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": instruction},
                                *({"type": "image_url", "image_url": {"url": url}} for url in image_urls),
                            ],
                        }
                    ],
                },
                name,
                loopback=loopback,
            )
            text = _compatible_text(body)
        else:
            raise ProviderError("Select the openai, anthropic, or compatible provider.")
    text = text.strip()
    if not text:
        raise ProviderError(f"{name} did not return recipe text.")
    return text
