"""Runs inside the sandbox subprocess: installs a request guard, then runs the target script.

Started as `python -I guard_entry.py '<json config>' <target.py> [args...]`.
The guard sits on requests' transport adapter and enforces, at run time:
  - GET only
  - hosts on the allowlist only
  - a hard cap on the number of requests
It is defense in depth. Real isolation must come from the container and its egress proxy,
because code can always try to bypass an in-process hook.
"""
import atexit
import json
import os
import runpy
import sys
import time

config = json.loads(sys.argv[1])
target = os.path.abspath(sys.argv[2])
sys.argv = [target] + sys.argv[3:]

import requests.adapters as adapters  # noqa: E402

state = {"requests": 0, "blocked": [], "hosts": set(), "started": time.time()}
allowed = set(config.get("allowed_hosts", []))
loopback = {"127.0.0.1", "localhost"}


class GuardViolation(Exception):
    pass


_original_send = adapters.HTTPAdapter.send


def _guarded_send(self, request, **kwargs):
    from urllib.parse import urlparse

    parts = urlparse(request.url)
    host = parts.hostname or ""
    netloc = parts.netloc
    if request.method != "GET":
        state["blocked"].append(f"{request.method} {host}")
        raise GuardViolation(f"blocked {request.method}: sandbox is read-only")
    if host not in allowed and netloc not in allowed and not (config.get("allow_loopback") and host in loopback):
        state["blocked"].append(f"GET {host}")
        raise GuardViolation(f"blocked host {host}: not on the allowlist")
    state["requests"] += 1
    if state["requests"] > config.get("max_requests", 200):
        state["blocked"].append("request cap")
        raise GuardViolation("request cap reached")
    state["hosts"].add(host)
    return _original_send(self, request, **kwargs)


adapters.HTTPAdapter.send = _guarded_send


def _summary():
    sys.stderr.write(
        "GUARD_SUMMARY "
        + json.dumps(
            {
                "requests": state["requests"],
                "blocked": state["blocked"],
                "hosts": sorted(state["hosts"]),
                "seconds": round(time.time() - state["started"], 2),
            }
        )
        + "\n"
    )


atexit.register(_summary)
sys.path.insert(0, os.path.dirname(target))
runpy.run_path(target, run_name="__main__")
