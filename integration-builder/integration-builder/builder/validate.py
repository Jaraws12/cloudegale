"""Static checks on generated code. Runs before anything executes.

Deterministic and model-free, so a model cannot talk its way past it.
This is one layer. It catches the obvious and the accidental, not a determined attacker,
which is why the sandbox and the human approval gate exist too.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

ALLOWED_ROOTS = {
    "__future__", "argparse", "collections", "contextlib", "csv", "dataclasses", "datetime",
    "enum", "functools", "io", "itertools", "json", "logging", "os", "re", "requests", "sys",
    "time", "typing", "urllib",
}
TEST_ONLY_ROOTS = {"http", "threading", "unittest"}
BANNED_CALLS = {"eval", "exec", "compile", "__import__"}
BANNED_ATTRS = {
    "system", "popen", "execv", "execve", "spawnv", "remove", "unlink", "rmdir", "rename",
    "write_text", "write_bytes", "mkdir", "makedirs",
}
WRITE_VERBS = {"post", "put", "patch", "delete"}
LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}
SECRET_WORDS = ("token", "secret", "password", "authorization", "headers", "api_key")
SECRET_NAMES = {"token", "secret", "password", "api_key", "apikey", "client_secret"}
URL_RE = re.compile(r"https?://([^/\s:\"'?#]+)")
BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9\-_.=]{16,}")
BLOB_RE = re.compile(r"^[A-Za-z0-9_\-.]{32,}$")


@dataclass
class Finding:
    rule: str
    file: str
    line: int
    message: str
    severity: str = "error"

    def __str__(self) -> str:
        return f"{self.file}:{self.line} [{self.rule}] {self.message}"


def _names_in(node: ast.AST) -> list[str]:
    found = []
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            found.append(child.id)
        elif isinstance(child, ast.Attribute):
            found.append(child.attr)
    return found


def check_source(
    source: str, filename: str, allowed_hosts: list[str], local_modules: set[str] | None = None
) -> list[Finding]:
    is_test = Path(filename).name.startswith("test_")
    try:
        tree = ast.parse(source, filename)
    except SyntaxError as exc:
        return [Finding("syntax", filename, exc.lineno or 0, f"syntax error: {exc.msg}")]

    out: list[Finding] = []

    def add(rule: str, node: ast.AST, message: str) -> None:
        out.append(Finding(rule, filename, getattr(node, "lineno", 0), message))

    roots = ALLOWED_ROOTS | (local_modules or set()) | (TEST_ONLY_ROOTS if is_test else set())
    for node in ast.walk(tree):
        # ---- imports
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in roots:
                    add("imports", node, f"import of '{alias.name}' is not on the allowlist")
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if (node.module or "").split(".")[0] not in roots:
                add("imports", node, f"import from '{node.module}' is not on the allowlist")

        # ---- calls
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in BANNED_CALLS:
                add("dangerous-call", node, f"{func.id}() is not allowed")
            if isinstance(func, ast.Name) and func.id == "open":
                mode = node.args[1] if len(node.args) > 1 else next(
                    (k.value for k in node.keywords if k.arg == "mode"), None
                )
                if isinstance(mode, ast.Constant) and any(c in str(mode.value) for c in "wax+"):
                    add("file-write", node, "opening files for writing is not allowed")
            if isinstance(func, ast.Attribute):
                attr = func.attr
                if attr in BANNED_ATTRS:
                    add("dangerous-call", node, f".{attr}() is not allowed")
                if attr in WRITE_VERBS:
                    add("read-only", node, f".{attr}() looks like a write request; only GET is allowed")
                if attr == "request":
                    first = node.args[0] if node.args else None
                    if not (isinstance(first, ast.Constant) and str(first.value).upper() == "GET"):
                        add("read-only", node, ".request() must use a literal 'GET'")
                owner = func.value
                is_http = attr in {"get", "request", "head"} and (
                    (isinstance(owner, ast.Name) and owner.id in {"requests", "session"})
                    or (isinstance(owner, ast.Attribute) and owner.attr == "session")
                )
                if is_http and not any(k.arg == "timeout" for k in node.keywords):
                    add("timeout", node, "HTTP call without a timeout")
                if attr in LOG_METHODS and isinstance(owner, (ast.Name, ast.Attribute)):
                    owner_name = owner.id if isinstance(owner, ast.Name) else owner.attr
                    if owner_name in {"log", "logger", "logging"}:
                        for arg in node.args[1:]:
                            if any(w in n.lower() for n in _names_in(arg) for w in SECRET_WORDS):
                                add("log-secret", node, "a log call includes a token, header or secret")

        # ---- loops
        elif isinstance(node, ast.While):
            if isinstance(node.test, ast.Constant) and node.test.value in (True, 1):
                add("unbounded-loop", node, "`while True` is not allowed; bound every loop")

        # ---- secrets in literals
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                name = target.id if isinstance(target, ast.Name) else getattr(target, "attr", "")
                if name.lower() in SECRET_NAMES and isinstance(node.value, ast.Constant):
                    if isinstance(node.value.value, str) and node.value.value and not is_test:
                        add("secret", node, f"'{name}' is assigned a literal; read it from the environment")

        # ---- string literals: hosts, bearer tokens, key-like blobs
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            # Test files may mention other hosts on purpose (e.g. to prove a cross-host
            # pagination link is refused). They only ever run with loopback-only network,
            # enforced by the sandbox guard, so the static host rule applies to product code.
            for host in [] if is_test else URL_RE.findall(text):
                bare = host.split("@")[-1]
                if bare not in allowed_hosts:
                    add("host", node, f"URL to '{bare}' is not in the allowed hosts {allowed_hosts}")
            if BEARER_RE.search(text):
                add("secret", node, "a literal bearer token is in the code")
            if BLOB_RE.match(text) and not text.startswith(("http", "integration")) and not is_test:
                add("secret", node, "a long key-like string literal is in the code")

    return out


def check_dir(path: Path, allowed_hosts: list[str]) -> list[Finding]:
    findings: list[Finding] = []
    files = sorted(Path(path).glob("*.py"))
    if not files:
        return [Finding("empty", str(path), 0, "no .py files found")]
    local = {f.stem for f in files}
    for file in files:
        findings += check_source(file.read_text(encoding="utf-8"), file.name, allowed_hosts, local)
    return findings


def passed(findings: list[Finding]) -> bool:
    return not any(f.severity == "error" for f in findings)
