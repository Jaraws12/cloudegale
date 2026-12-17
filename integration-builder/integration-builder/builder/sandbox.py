"""Run generated code in a locked-down subprocess.

Limits: wall-clock timeout, CPU and memory rlimits, empty environment (only what we pass
in, such as a read-only sandbox token), output size cap, and the request guard.
In production this subprocess would itself live in a container with no network except an
egress proxy that allows the one API host.
"""
from __future__ import annotations

import json
import os
import resource
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

GUARD = Path(__file__).with_name("guard_entry.py")
OUTPUT_CAP = 200_000


@dataclass
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool = False
    guard: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.guard.get("blocked")


def _limits(cpu_seconds: int, memory_mb: int):
    def apply() -> None:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
        resource.setrlimit(resource.RLIMIT_AS, (memory_mb * 2**20, memory_mb * 2**20))
        resource.setrlimit(resource.RLIMIT_FSIZE, (10 * 2**20, 10 * 2**20))

    return apply


def run(
    target: Path,
    args: list[str] | None = None,
    *,
    env: dict[str, str] | None = None,
    allowed_hosts: list[str] | None = None,
    allow_loopback: bool = False,
    max_requests: int = 200,
    timeout: int = 300,
    memory_mb: int = 1024,
) -> SandboxResult:
    target = Path(target).resolve()
    config = {
        "allowed_hosts": allowed_hosts or [],
        "allow_loopback": allow_loopback,
        "max_requests": max_requests,
    }
    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin"), "LANG": "C.UTF-8", **(env or {})}
    cmd = [sys.executable, "-I", str(GUARD), json.dumps(config), str(target), *(args or [])]
    started = time.time()
    try:
        proc = subprocess.run(
            cmd,
            cwd=target.parent,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            preexec_fn=_limits(cpu_seconds=timeout, memory_mb=memory_mb),
        )
        code, out, err, timed_out = proc.returncode, proc.stdout, proc.stderr, False
    except subprocess.TimeoutExpired as exc:
        code, timed_out = -9, True
        out = (exc.stdout or b"").decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = (exc.stderr or b"").decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")

    guard: dict = {}
    for line in err.splitlines():
        if line.startswith("GUARD_SUMMARY "):
            guard = json.loads(line[len("GUARD_SUMMARY "):])
    return SandboxResult(code, out[:OUTPUT_CAP], err[:OUTPUT_CAP], round(time.time() - started, 2), timed_out, guard)
