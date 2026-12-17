"""A stand-in for the Calendly API, for demos and the sandbox rehearsal.

Serves just enough of /users/me, /organization_memberships and /scheduled_events.
It paginates (2 per page), and returns one 429 on the first events call so the retry
path is exercised. Usage: python mock_server.py 8765
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

USERS = [
    ("uA", "Ava Sample", "ava@example.com", "owner"),
    ("uB", "Ben Sample", "ben@example.com", "admin"),
    ("uC", "Chen Sample", "chen@example.com", "user"),
    ("uD", "Dana Sample", "dana@example.com", "user"),
    ("uE", "Eli Sample", "eli@example.com", "user"),
]
EVENTS = [
    ("2026-12-10T10:00:00.000000Z", ["uA", "uB"]),
    ("2026-12-02T09:00:00.000000Z", ["uA"]),
    ("2026-11-20T15:00:00.000000Z", ["uC"]),
    ("2026-10-30T15:00:00.000000Z", ["uA"]),
    ("2026-09-25T12:00:00.000000Z", ["uE"]),
]
state = {"rate_limited_once": False}


def page(items, query, base, path):
    size = 2
    start = int(query.get("page_token", ["0"])[0])
    chunk = items[start : start + size]
    nxt = start + size
    next_page = f"{base}{path}?page_token={nxt}" if nxt < len(items) else None
    return {"collection": chunk, "pagination": {"count": len(chunk), "next_page": next_page}}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        base = f"http://{self.headers['Host']}"
        if self.headers.get("Authorization", "") != "Bearer sandbox-test-token":
            return self.send(401, {"title": "Unauthenticated", "message": "bad token"})
        if parsed.path == "/users/me":
            return self.send(200, {"resource": {"uri": "uA", "current_organization": "org1"}})
        if parsed.path == "/organization_memberships":
            items = [
                {"role": role, "created_at": "2026-01-01T00:00:00.000000Z",
                 "user": {"uri": uri, "name": name, "email": email}}
                for uri, name, email, role in USERS
            ]
            return self.send(200, page(items, query, base, parsed.path))
        if parsed.path == "/scheduled_events":
            if not state["rate_limited_once"]:
                state["rate_limited_once"] = True
                return self.send(429, {"title": "Too Many Requests"}, {"Retry-After": "1"})
            items = [
                {"start_time": start, "event_memberships": [{"user": u} for u in hosts]}
                for start, hosts in EVENTS
            ]
            return self.send(200, page(items, query, base, parsed.path))
        return self.send(404, {"title": "Not Found"})

    def send(self, status, body, headers=None):
        data = json.dumps(body).encode()
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"mock Calendly on http://127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
