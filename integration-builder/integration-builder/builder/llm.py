"""Model access (Gemini). One function: force the model to answer through a typed function call.

Forcing a function call (mode ANY with a single allowed name) means the output is JSON that
matches a schema, never free text that we would have to parse.

Uses the REST API through `requests`, so there is no SDK to install. The key is read from
GEMINI_API_KEY (or GOOGLE_API_KEY) and sent in a header, never in the URL, and never logged.
Model names can be overridden per stage, e.g. BUILDER_MODEL_REVIEW=gemini-2.5-pro.
"""
from __future__ import annotations

import os

API_ROOT = "https://generativelanguage.googleapis.com/v1beta"

# Default model per stage. Check Google's current model list and override with the env vars below.
DEFAULT_MODELS = {
    "extract": "gemini-2.5-flash",   # reads long docs, fills the plan schema
    "generate": "gemini-2.5-pro",    # writes the client, tests and entry point
    "review": "gemini-2.5-pro",      # independent second pass over plan + code
}


def model_for(role: str) -> str:
    return os.environ.get(f"BUILDER_MODEL_{role.upper()}") or DEFAULT_MODELS[role]


# Gemini accepts an OpenAPI-style subset of JSON Schema. Keep only what it documents.
_KEEP = {"type", "description", "enum", "properties", "required", "items", "nullable"}


def to_gemini_schema(schema):
    """Strip JSON Schema keywords Gemini rejects (additionalProperties, $schema, pattern, ...)."""
    if isinstance(schema, list):
        return [to_gemini_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {}
    for key, value in schema.items():
        if key not in _KEEP:
            continue
        if key == "properties":
            out[key] = {name: to_gemini_schema(sub) for name, sub in value.items()}
        elif key == "items":
            out[key] = to_gemini_schema(value)
        else:
            out[key] = value
    return out


def _api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise SystemExit("Set GEMINI_API_KEY to run the AI stages.")
    return key


def call_tool(
    *,
    role: str,
    system: str,
    user: str,
    tool_name: str,
    tool_description: str,
    schema: dict,
    max_tokens: int = 16000,
) -> dict:
    try:
        import requests
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("pip install requests") from exc

    body = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "tools": [{"function_declarations": [{
            "name": tool_name,
            "description": tool_description,
            "parameters": to_gemini_schema(schema),
        }]}],
        "tool_config": {"function_calling_config": {"mode": "ANY", "allowed_function_names": [tool_name]}},
        "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.2},
    }
    resp = requests.post(
        f"{API_ROOT}/models/{model_for(role)}:generateContent",
        headers={"x-goog-api-key": _api_key(), "content-type": "application/json"},
        json=body,
        timeout=300,
    )
    if resp.status_code != 200:
        # Error bodies from Google do not echo the key, but cap the length anyway.
        raise RuntimeError(f"Gemini API error {resp.status_code}: {resp.text[:500]}")
    data = resp.json()
    candidates = data.get("candidates") or []
    for part in (candidates[0].get("content", {}).get("parts", []) if candidates else []):
        call = part.get("functionCall")
        if call and call.get("name") == tool_name:
            return call.get("args") or {}
    reason = candidates[0].get("finishReason") if candidates else data.get("promptFeedback")
    raise RuntimeError(f"the model did not return a function call (finish reason: {reason})")
