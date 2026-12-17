"""The reviewable integration plan: what the AI understood from the docs.

Stage 1 of the pipeline produces this JSON. A human approves it (step 2 in the UI)
before any code is generated, so the customer reviews facts, not source code.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

_STR = {"type": "string"}
_NULLABLE_STR = {"type": ["string", "null"]}

ENDPOINT_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "snake_case method name, e.g. list_users"},
        "method": {"type": "string", "enum": ["GET"], "description": "Only GET is allowed."},
        "path": {"type": "string", "description": "Path starting with /"},
        "purpose": _STR,
        "scope": {**_NULLABLE_STR, "description": "OAuth scope or permission the docs require"},
        "plan_required": {**_NULLABLE_STR, "description": "Subscription tier, if the docs restrict it"},
        "query_params": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": _STR, "required": {"type": "boolean"}, "description": _STR},
                "required": ["name"],
            },
        },
        "items_path": {**_NULLABLE_STR, "description": "Key holding the list of items, e.g. collection"},
        "docs_url": {"type": "string", "description": "Docs page this was read from"},
        "confidence": {
            "type": "string",
            "enum": ["high", "medium", "derived"],
            "description": "derived = not stated by the docs, inferred from other endpoints",
        },
        "notes": _STR,
    },
    "required": ["name", "method", "path", "purpose", "docs_url", "confidence"],
}

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "app": _STR,
        "base_url": {"type": "string", "description": "https base URL of the API"},
        "auth": {
            "type": "object",
            "properties": {
                "methods": {"type": "array", "items": _STR},
                "header": _STR,
                "scheme": _STR,
                "scopes": {"type": "array", "items": _STR},
                "docs_url": _STR,
            },
            "required": ["methods", "header", "docs_url"],
        },
        "rate_limit": {
            "type": "object",
            "properties": {
                "summary": _STR,
                "limit": {"type": ["integer", "null"]},
                "window_seconds": {"type": ["integer", "null"]},
                "headers": {"type": "array", "items": _STR},
                "retry_after_header": _NULLABLE_STR,
                "docs_url": _STR,
            },
            "required": ["summary", "docs_url"],
        },
        "pagination": {
            "type": "object",
            "properties": {
                "style": {"type": "string", "enum": ["cursor", "offset", "page", "link_header", "none"]},
                "next_field": {**_NULLABLE_STR, "description": "JSON path of the next link or token"},
                "size_param": _NULLABLE_STR,
                "max_size": {"type": ["integer", "null"]},
                "docs_url": _STR,
            },
            "required": ["style", "docs_url"],
        },
        "errors": {
            "type": "object",
            "properties": {"statuses": {"type": "array", "items": {"type": "integer"}}, "body_hint": _STR},
        },
        "endpoints": {"type": "array", "items": ENDPOINT_SCHEMA},
        "usage_definition": {**_STR, "description": "How 'usage' is defined, and whether it is derived"},
        "open_questions": {
            "type": "array",
            "items": _STR,
            "description": "Anything the docs do not state. Never guess.",
        },
    },
    "required": ["app", "base_url", "auth", "rate_limit", "pagination", "endpoints"],
}

_SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")


def validate_plan(plan: dict) -> list[str]:
    """Policy checks that run before a human sees the plan. Returns a list of problems."""
    problems: list[str] = []
    base = urlparse(plan.get("base_url", ""))
    if base.scheme != "https" or not base.hostname:
        problems.append("base_url must be an https URL")
    endpoints = plan.get("endpoints") or []
    if not endpoints:
        problems.append("plan has no endpoints")
    seen: set[str] = set()
    for ep in endpoints:
        name = ep.get("name", "?")
        if ep.get("method") != "GET":
            problems.append(f"{name}: only GET endpoints are allowed (got {ep.get('method')})")
        if not str(ep.get("path", "")).startswith("/"):
            problems.append(f"{name}: path must start with /")
        if not _SNAKE.match(name):
            problems.append(f"{name}: name must be snake_case")
        if name in seen:
            problems.append(f"{name}: duplicate endpoint name")
        seen.add(name)
        if not str(ep.get("docs_url", "")).startswith("https://"):
            problems.append(f"{name}: missing docs_url, so a reviewer cannot check it")
    return problems


def allowed_hosts(plan: dict) -> list[str]:
    host = urlparse(plan["base_url"]).hostname
    return [host] if host else []
