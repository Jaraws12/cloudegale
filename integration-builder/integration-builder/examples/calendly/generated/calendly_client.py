"""Calendly integration: API client, auth, pagination, error handling, logging.

Generated from the Calendly developer docs (see ../plan.json for the reviewed plan).
Read-only by design: this module only sends GET requests, to a single host.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator, Optional
from urllib.parse import urlparse

import requests

log = logging.getLogger("integration.calendly")

BASE_URL = "https://api.calendly.com"
PAGE_SIZE = 100  # documented maximum for the `count` parameter
MAX_RETRY_WAIT_SECONDS = 120
DEFAULT_RATE_LIMIT_WAIT_SECONDS = 60  # X-RateLimit-Reset is "typically 60 seconds"


# --------------------------------------------------------------------- logging
class RedactingFilter(logging.Filter):
    """Masks bearer tokens and e-mail addresses before a log record is emitted."""

    _TOKEN = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)
    _EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        message = self._TOKEN.sub(r"\1[redacted]", message)
        message = self._EMAIL.sub("[email]", message)
        record.msg, record.args = message, ()
        return True


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    handler.addFilter(RedactingFilter())
    log.addHandler(handler)
    log.setLevel(level)
    log.propagate = False


# ---------------------------------------------------------------------- errors
class CalendlyError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class BadRequestError(CalendlyError):
    """400: the request was malformed. Do not retry."""


class AuthError(CalendlyError):
    """401: the token is missing, expired or revoked. Do not retry."""


class ForbiddenError(CalendlyError):
    """403: the token lacks a scope, or the user's role or plan is too low."""


class NotFoundError(CalendlyError):
    """404: the resource does not exist."""


class RateLimitError(CalendlyError):
    """429 that persisted after all retries."""


class ServerError(CalendlyError):
    """5xx or a network failure that persisted after all retries."""


class PageLimitError(CalendlyError):
    """Pagination hit max_pages. Stops runaway loops."""


class UnsafeUrlError(CalendlyError):
    """A pagination link pointed at a different host. Refused."""


_ERRORS = {
    400: BadRequestError,
    401: AuthError,
    403: ForbiddenError,
    404: NotFoundError,
}


# ---------------------------------------------------------------------- client
class CalendlyClient:
    def __init__(
        self,
        token: str,
        *,
        base_url: str = BASE_URL,
        timeout: float = 30,
        max_retries: int = 5,
        max_pages: int = 500,
        session: Optional[requests.Session] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not token:
            raise AuthError("A Calendly personal access token or OAuth token is required")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.max_pages = max_pages
        self._sleep = sleep
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "integration-builder/1.0",
            }
        )

    @classmethod
    def from_env(cls, **kwargs) -> "CalendlyClient":
        """Reads CALENDLY_TOKEN. In production this variable is injected from the vault."""
        return cls(os.environ.get("CALENDLY_TOKEN", ""), **kwargs)

    # -- transport -------------------------------------------------------------
    def _resolve(self, path_or_url: str) -> str:
        if not path_or_url.startswith(("http://", "https://")):
            return self.base_url + path_or_url
        if urlparse(path_or_url).netloc != urlparse(self.base_url).netloc:
            raise UnsafeUrlError("Refusing to follow a link to another host")
        return path_or_url

    @staticmethod
    def _retry_after(resp: requests.Response) -> float:
        raw = resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Reset")
        try:
            wait = float(raw) if raw is not None else DEFAULT_RATE_LIMIT_WAIT_SECONDS
        except ValueError:
            wait = DEFAULT_RATE_LIMIT_WAIT_SECONDS
        return min(max(wait, 1.0), MAX_RETRY_WAIT_SECONDS)

    @staticmethod
    def _error_message(resp: requests.Response) -> str:
        try:
            body = resp.json()
            text = body.get("message") or body.get("title") or ""
        except ValueError:
            text = resp.text[:200]
        return f"HTTP {resp.status_code} {text}".strip()

    def _get(self, path_or_url: str, params: Optional[dict] = None) -> dict:
        url = self._resolve(path_or_url)
        shown = urlparse(url).path  # never log the query string, it can hold e-mails
        for attempt in range(self.max_retries + 1):
            last_attempt = attempt == self.max_retries
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as exc:
                if last_attempt:
                    raise ServerError(f"Network failure on {shown}: {type(exc).__name__}") from exc
                delay = min(2 ** attempt, 30)
                log.warning("network error on %s, retrying in %ss", shown, delay)
                self._sleep(delay)
                continue

            if resp.status_code == 429:
                wait = self._retry_after(resp)
                if last_attempt:
                    raise RateLimitError(f"Rate limited on {shown}", status=429)
                log.warning("429 on %s, sleeping %.0fs", shown, wait)
                self._sleep(wait)
                continue
            if resp.status_code >= 500:
                if last_attempt:
                    raise ServerError(self._error_message(resp), status=resp.status_code)
                delay = min(2 ** attempt, 30)
                log.warning("%s on %s, retrying in %ss", resp.status_code, shown, delay)
                self._sleep(delay)
                continue
            if resp.ok:
                log.debug("GET %s -> %s", shown, resp.status_code)
                return resp.json()
            error_cls = _ERRORS.get(resp.status_code, CalendlyError)
            raise error_cls(self._error_message(resp), status=resp.status_code)
        raise ServerError(f"Retries exhausted on {shown}")  # unreachable, keeps type checkers calm

    def paginate(self, path: str, params: Optional[dict] = None) -> Iterator[dict]:
        """Yields every item of a collection, following pagination.next_page."""
        first = dict(params or {})
        first.setdefault("count", PAGE_SIZE)
        url: Optional[str] = path
        pages = 0
        while url:
            if pages >= self.max_pages:
                raise PageLimitError(f"Stopped after {self.max_pages} pages on {path}")
            data = self._get(url, first if pages == 0 else None)
            pages += 1
            yield from data.get("collection", [])
            url = (data.get("pagination") or {}).get("next_page")
        log.info("fetched %s in %d page(s)", path, pages)

    # -- endpoints ---------------------------------------------------------------
    def get_current_user(self) -> dict:
        """GET /users/me. Includes current_organization."""
        return self._get("/users/me")["resource"]

    def list_users(self, organization_uri: str) -> Iterator[dict]:
        """GET /organization_memberships. Yields one normalized user per membership."""
        for item in self.paginate("/organization_memberships", {"organization": organization_uri}):
            user = item.get("user") or {}
            yield {
                "user_uri": user.get("uri"),
                "name": user.get("name"),
                "email": user.get("email"),
                "role": item.get("role"),
                "created_at": item.get("created_at"),
            }

    def list_scheduled_events(
        self, organization_uri: str, min_start_time: str, max_start_time: str
    ) -> Iterator[dict]:
        """GET /scheduled_events for the whole organization. Needs an admin or owner token."""
        params = {
            "organization": organization_uri,
            "status": "active",
            "min_start_time": min_start_time,
            "max_start_time": max_start_time,
            "sort": "start_time:asc",
        }
        return self.paginate("/scheduled_events", params)


# ----------------------------------------------------------------------- usage
def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def collect_usage(
    client: CalendlyClient, days: int = 90, now: Optional[datetime] = None
) -> list[dict]:
    """One row per user: meetings hosted in the window, and the most recent one.

    Calendly has no usage endpoint. Usage is derived from scheduled events, counted
    once per host (event_memberships). Users with no meetings are included.
    """
    now = now or datetime.now(timezone.utc)
    org = client.get_current_user()["current_organization"]
    rows = {u["user_uri"]: {**u, "meetings": 0, "last_meeting_at": None} for u in client.list_users(org)}

    events = client.list_scheduled_events(org, _iso(now - timedelta(days=days)), _iso(now))
    for event in events:
        started = event.get("start_time")
        for member in event.get("event_memberships", []):
            row = rows.get(member.get("user"))
            if row is None or not started:
                continue  # a former member, or an event we cannot date
            row["meetings"] += 1
            if row["last_meeting_at"] is None or _parse(started) > _parse(row["last_meeting_at"]):
                row["last_meeting_at"] = started
    log.info("usage collected for %d users", len(rows))
    return sorted(rows.values(), key=lambda r: (-r["meetings"], r["email"] or ""))
