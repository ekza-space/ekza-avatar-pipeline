"""Vision providers for proposing an avatar recipe from a sketch."""

from __future__ import annotations

import base64
from http.client import HTTPException
from ipaddress import ip_address
import json
import os
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


REQUEST_TIMEOUT = 30
MAX_RESPONSE_BYTES = 1024 * 1024
IMAGE_TYPES = {"image/gif", "image/jpeg", "image/png", "image/webp"}


class ProviderError(RuntimeError):
    """A provider could not produce usable recipe text."""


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


def _post_json(
    url: str, headers: dict, payload: dict, name: str, *, loopback: bool = False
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
        deadline = monotonic() + REQUEST_TIMEOUT
        with opener.open(request, timeout=REQUEST_TIMEOUT) as response:
            raw = bytearray()
            while len(raw) <= MAX_RESPONSE_BYTES:
                if monotonic() >= deadline:
                    raise TimeoutError
                chunk = response.read1(min(64 * 1024, MAX_RESPONSE_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
    except HTTPError as error:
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
) -> str:
    """Return provider text for a vision request. The caller validates the recipe."""
    if not model.strip():
        raise ProviderError("Select a vision model.")
    if not image_bytes or media_type not in IMAGE_TYPES:
        raise ProviderError("The provider requires a PNG, JPEG, WebP, or GIF sketch.")

    image = base64.b64encode(image_bytes).decode("ascii")
    image_url = f"data:{media_type};base64,{image}"
    if provider == "openai":
        name = "OpenAI"
        body = _post_json(
            "https://api.openai.com/v1/responses",
            {"Authorization": f"Bearer {_key('OPENAI_API_KEY')}"},
            {
                "model": model,
                "store": False,
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": prompt},
                            {"type": "input_image", "image_url": image_url, "detail": "auto"},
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
            body = _post_json(
                "https://api.anthropic.com/v1/messages",
                {
                    "x-api-key": _key("ANTHROPIC_API_KEY"),
                    "anthropic-version": "2023-06-01",
                },
                {
                    "model": model,
                    "max_tokens": 4096,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": media_type,
                                        "data": image,
                                    },
                                },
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
            body = _post_json(
                url,
                headers,
                {
                    "model": model,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": instruction},
                                {"type": "image_url", "image_url": {"url": image_url}},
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
