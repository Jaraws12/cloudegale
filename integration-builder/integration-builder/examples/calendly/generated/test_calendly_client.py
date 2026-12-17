"""Offline tests. A local stub server replaces Calendly, so no network or token is needed."""
from __future__ import annotations

import json
import logging
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from calendly_client import (
    AuthError,
    BadRequestError,
    CalendlyClient,
    ForbiddenError,
    NotFoundError,
    PageLimitError,
    RateLimitError,
    RedactingFilter,
    ServerError,
    UnsafeUrlError,
    collect_usage,
)


class Stub:
    """Runs `route(path, query, headers) -> (status, headers, body)` on a loopback port."""

    def __init__(self, route):
        self.calls = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parsed = urlparse(self.path)
                query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                outer.calls.append((parsed.path, query, dict(self.headers)))
                status, headers, body = route(parsed.path, query, self.headers)
                data = json.dumps(body).encode()
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        self.stubs = []

    def tearDown(self):
        for stub in self.stubs:
            stub.close()

    def make(self, route, **kwargs):
        stub = Stub(route)
        self.stubs.append(stub)
        client = CalendlyClient("test-token", base_url=stub.url, sleep=self.sleeps.append, **kwargs)
        return stub, client

    def test_token_required(self):
        with self.assertRaises(AuthError):
            CalendlyClient("")

    def test_sends_bearer_token(self):
        user = {"resource": {"uri": "u1", "current_organization": "o1"}}
        stub, client = self.make(lambda p, q, h: (200, {}, user))
        self.assertEqual(client.get_current_user()["uri"], "u1")
        self.assertEqual(stub.calls[0][2]["Authorization"], "Bearer test-token")

    def test_pagination_follows_next_page(self):
        stub_holder = {}

        def route(path, query, headers):
            base = stub_holder["stub"].url
            token = query.get("page_token")
            pages = {
                None: ([1, 2], f"{base}/things?page_token=p2"),
                "p2": ([3, 4], f"{base}/things?page_token=p3"),
                "p3": ([5], None),
            }
            items, nxt = pages[token]
            return 200, {}, {"collection": items, "pagination": {"next_page": nxt}}

        stub, client = self.make(route)
        stub_holder["stub"] = stub
        self.assertEqual(list(client.paginate("/things")), [1, 2, 3, 4, 5])
        self.assertEqual(stub.calls[0][1]["count"], "100")
        self.assertEqual(len(stub.calls), 3)

    def test_page_cap_stops_runaway_loops(self):
        holder = {}

        def route(path, query, headers):
            nxt = f"{holder['stub'].url}/loop?page_token=again"
            return 200, {}, {"collection": [0], "pagination": {"next_page": nxt}}

        stub, client = self.make(route, max_pages=3)
        holder["stub"] = stub
        with self.assertRaises(PageLimitError):
            list(client.paginate("/loop"))
        self.assertEqual(len(stub.calls), 3)

    def test_refuses_links_to_other_hosts(self):
        body = {"collection": [1], "pagination": {"next_page": "https://evil.example/steal"}}
        stub, client = self.make(lambda p, q, h: (200, {}, body))
        with self.assertRaises(UnsafeUrlError):
            list(client.paginate("/things"))
        self.assertEqual(len(stub.calls), 1)

    def test_rate_limit_waits_then_succeeds(self):
        state = {"n": 0}

        def route(path, query, headers):
            state["n"] += 1
            if state["n"] == 1:
                return 429, {"Retry-After": "3"}, {}
            return 200, {}, {"resource": {"uri": "u1"}}

        stub, client = self.make(route)
        self.assertEqual(client.get_current_user()["uri"], "u1")
        self.assertEqual(self.sleeps, [3.0])

    def test_rate_limit_falls_back_to_reset_header(self):
        state = {"n": 0}

        def route(path, query, headers):
            state["n"] += 1
            if state["n"] == 1:
                return 429, {"X-RateLimit-Reset": "42"}, {}
            return 200, {}, {"resource": {}}

        stub, client = self.make(route)
        client.get_current_user()
        self.assertEqual(self.sleeps, [42.0])

    def test_rate_limit_gives_up(self):
        stub, client = self.make(lambda p, q, h: (429, {}, {}), max_retries=2)
        with self.assertRaises(RateLimitError):
            client.get_current_user()
        self.assertEqual(len(stub.calls), 3)
        self.assertEqual(len(self.sleeps), 2)

    def test_server_errors_back_off_then_succeed(self):
        state = {"n": 0}

        def route(path, query, headers):
            state["n"] += 1
            if state["n"] <= 2:
                return 503, {}, {"message": "down"}
            return 200, {}, {"resource": {"uri": "ok"}}

        stub, client = self.make(route)
        self.assertEqual(client.get_current_user()["uri"], "ok")
        self.assertEqual(self.sleeps, [1, 2])

    def test_server_errors_give_up(self):
        stub, client = self.make(lambda p, q, h: (500, {}, {}), max_retries=1)
        with self.assertRaises(ServerError):
            client.get_current_user()

    def test_client_errors_map_to_types_and_do_not_retry(self):
        for status, expected in [(400, BadRequestError), (401, AuthError), (403, ForbiddenError), (404, NotFoundError)]:
            stub, client = self.make(lambda p, q, h, s=status: (s, {}, {"message": "nope"}))
            with self.assertRaises(expected) as ctx:
                client.get_current_user()
            self.assertEqual(ctx.exception.status, status)
            self.assertEqual(len(stub.calls), 1)
        self.assertEqual(self.sleeps, [])

    def test_collect_usage(self):
        holder = {}

        def route(path, query, headers):
            if path == "/users/me":
                return 200, {}, {"resource": {"uri": "me", "current_organization": "org1"}}
            if path == "/organization_memberships":
                users = [
                    {"role": "owner", "created_at": "c", "user": {"uri": "uA", "name": "A", "email": "a@example.com"}},
                    {"role": "user", "created_at": "c", "user": {"uri": "uB", "name": "B", "email": "b@example.com"}},
                    {"role": "user", "created_at": "c", "user": {"uri": "uC", "name": "C", "email": "c@example.com"}},
                ]
                return 200, {}, {"collection": users, "pagination": {"next_page": None}}
            if path == "/scheduled_events":
                events = [
                    {"start_time": "2026-12-01T10:00:00.000000Z", "event_memberships": [{"user": "uA"}]},
                    {"start_time": "2026-12-10T10:00:00.000000Z", "event_memberships": [{"user": "uA"}, {"user": "uB"}]},
                    {"start_time": "2026-12-05T10:00:00.000000Z", "event_memberships": [{"user": "gone"}]},
                ]
                return 200, {}, {"collection": events, "pagination": {"next_page": None}}
            return 404, {}, {}

        stub, client = self.make(route)
        holder["stub"] = stub
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        rows = {r["user_uri"]: r for r in collect_usage(client, days=90, now=now)}

        self.assertEqual(rows["uA"]["meetings"], 2)
        self.assertEqual(rows["uA"]["last_meeting_at"], "2026-12-10T10:00:00.000000Z")
        self.assertEqual(rows["uB"]["meetings"], 1)
        self.assertEqual(rows["uC"]["meetings"], 0)
        self.assertIsNone(rows["uC"]["last_meeting_at"])
        self.assertNotIn("gone", rows)

        events_call = [c for c in stub.calls if c[0] == "/scheduled_events"][0][1]
        self.assertEqual(events_call["organization"], "org1")
        self.assertEqual(events_call["status"], "active")
        self.assertTrue(events_call["min_start_time"].startswith("2026-09-17"))
        self.assertTrue(events_call["max_start_time"].startswith("2026-12-16"))


class LoggingTests(unittest.TestCase):
    def test_redacts_tokens_and_emails(self):
        record = logging.LogRecord("x", logging.INFO, "f", 1, "auth Bearer abc.DEF-123 for jo@example.com", (), None)
        RedactingFilter().filter(record)
        self.assertNotIn("abc.DEF-123", record.msg)
        self.assertNotIn("jo@example.com", record.msg)
        self.assertIn("[redacted]", record.msg)


if __name__ == "__main__":
    unittest.main()
