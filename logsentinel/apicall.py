"""One Claude API call, in a short process of its own.

The watcher uses the Python standard library only. The Claude API is called
through Anthropic's SDK, which lives in a small private environment (made by
``python -m logsentinel setup-api``). This file is what runs there: it is
started for one explanation and exits.

The request arrives as one JSON object on standard input::

    {"model": "...", "system": "...", "prompt": "...", "max_tokens": 16000,
     "effort": "medium", "schema": {...}, "fallbacks": true, "timeout": 100}

The result leaves as one JSON object on standard output: ``{"ok": true,
"text": ..., "model": ..., "usage": {...}}`` or ``{"ok": false, "kind": ...,
"detail": ...}``. The API key is in this process's environment only; the SDK
reads ANTHROPIC_API_KEY itself, so the key never appears in this file's data.

Nothing here imports the rest of the package, so it runs as a plain file.
"""
from __future__ import annotations

import json
import sys

FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _usage(message) -> dict:
    usage = getattr(message, "usage", None)
    names = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return {name: int(getattr(usage, name, 0) or 0) for name in names}


def _detail(exc) -> str:
    status = getattr(exc, "status_code", None)
    text = str(getattr(exc, "message", "") or exc)[:300]
    return f"{status}: {text}" if status else text


def _is_credit(exc) -> bool:
    """No credit left, or the organisation's monthly spend cap is reached."""
    return (getattr(exc, "type", "") == "billing_error"
            or getattr(exc, "error_code", "") == "enforced_spend_limit_reached"
            or "credit balance" in str(getattr(exc, "message", "") or exc).lower())


def _failed(kind: str, exc) -> dict:
    return {"ok": False, "kind": "credit" if _is_credit(exc) else kind, "detail": _detail(exc)}


def _send(client, params: dict, fallbacks: bool):
    if fallbacks:
        # A request the model's safety checks decline is run again, inside the
        # same call, on the model Anthropic recommends for that kind of decline.
        return client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **params)
    return client.messages.create(**params)


def call(request: dict, anthropic) -> dict:
    client = anthropic.Anthropic(timeout=float(request.get("timeout") or 100), max_retries=1)
    plain = {
        "model": request["model"],
        "max_tokens": int(request.get("max_tokens") or 16000),
        "messages": [{"role": "user", "content": request["prompt"]}],
    }
    if request.get("system"):
        plain["system"] = request["system"]
    full = dict(plain)
    output_config = {}
    if request.get("effort"):
        output_config["effort"] = request["effort"]
    if request.get("schema"):
        output_config["format"] = {"type": "json_schema", "schema": request["schema"]}
    if output_config:
        full["output_config"] = output_config
    fallbacks = bool(request.get("fallbacks"))

    note = ""
    try:
        message = _send(client, full, fallbacks)
    except anthropic.BadRequestError as exc:
        if _is_credit(exc) or (full == plain and not fallbacks):
            raise
        # The API did not take an optional part of the request. Ask again with
        # the bare request, and say so, so the cause can be fixed.
        note = f"sent without the optional settings, because the API answered {_detail(exc)}"
        message = client.messages.create(**plain)

    result = {"model": getattr(message, "model", request["model"]), "usage": _usage(message)}
    if note:
        result["note"] = note
    stop = getattr(message, "stop_reason", None)
    if stop == "refusal":
        category = getattr(getattr(message, "stop_details", None), "category", None)
        return {**result, "ok": False, "kind": "refused",
                "detail": f"the model declined to answer ({category or 'no reason given'})"}
    text = "".join(block.text for block in message.content if block.type == "text")
    if stop == "max_tokens":
        return {**result, "ok": False, "kind": "bad_output", "detail": "the answer was cut off"}
    return {**result, "ok": True, "text": text}


def main() -> int:
    request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    try:
        import anthropic
    except ImportError:
        result = {"ok": False, "kind": "unavailable",
                  "detail": "the anthropic package is not installed for this Python"}
    else:
        try:
            result = call(request, anthropic)
        except anthropic.AuthenticationError as exc:
            result = _failed("auth", exc)
        except anthropic.PermissionDeniedError as exc:
            result = _failed("auth", exc)
        except anthropic.RateLimitError as exc:
            result = _failed("unavailable", exc)
        except anthropic.APIStatusError as exc:
            result = _failed("unavailable", exc)
        except anthropic.APITimeoutError as exc:
            result = _failed("timeout", exc)
        except anthropic.APIConnectionError as exc:
            result = _failed("unavailable", exc)
    sys.stdout.buffer.write(json.dumps(result).encode("ascii"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
