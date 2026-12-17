"""Command line for the prototype.

  plan      read docs, ask the model for a plan, write plan.json        (AI, needs API key)
  generate  turn an approved plan into code, then check it              (AI, needs API key)
  check     static checks + offline tests on a folder of generated code (no AI)
  sandbox   run generated code against a test account with guard rails  (no AI)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from builder import plan as planlib
from builder import sandbox, validate


def cmd_plan(args) -> int:
    from builder import generate, ingest

    pages = ingest.load_source(args.docs, follow=args.follow, max_pages=args.max_pages)
    print(f"read {len(pages)} page(s)")
    result = generate.extract_plan(ingest.to_prompt_block(pages), args.app, args.wanted)
    problems = planlib.validate_plan(result)
    Path(args.out).write_text(json.dumps(result, indent=2))
    print(f"wrote {args.out}")
    for p in problems:
        print(f"  policy problem: {p}")
    for q in result.get("open_questions", []):
        print(f"  open question: {q}")
    print("Review the plan, then run `generate`. Nothing has been generated yet.")
    return 1 if problems else 0


def _checks(out_dir: Path, plan: dict) -> tuple[list[str], dict]:
    """Static checks, then offline tests in the sandbox. Returns (failures, details)."""
    failures: list[str] = []
    findings = validate.check_dir(out_dir, planlib.allowed_hosts(plan))
    failures += [str(f) for f in findings if f.severity == "error"]
    details: dict = {"static_findings": [str(f) for f in findings]}
    if failures:
        return failures, details
    tests = sorted(out_dir.glob("test_*.py"))
    if not tests:
        return ["no test file was generated"], details
    shim = out_dir / "_run_tests.py"
    shim.write_text("import unittest, sys\nsys.exit(0 if unittest.main(module=None, argv=['x','discover','-s','.'], exit=False).result.wasSuccessful() else 1)\n")
    try:
        result = sandbox.run(shim, allow_loopback=True, timeout=120, max_requests=1000)
    finally:
        shim.unlink(missing_ok=True)
    details["tests_stderr_tail"] = result.stderr[-1500:]
    if not result.ok:
        failures.append("offline tests failed:\n" + result.stderr[-1500:])
    return failures, details


def cmd_generate(args) -> int:
    from builder import generate

    plan = json.loads(Path(args.plan).read_text())
    problems = planlib.validate_plan(plan)
    if problems:
        print("plan fails policy:\n  " + "\n  ".join(problems))
        return 1
    out_dir, feedback = Path(args.out), None
    for attempt in range(1, args.max_repairs + 2):
        result = generate.generate_code(plan, feedback)
        files = generate.write_files(out_dir, result["files"])
        failures, _ = _checks(out_dir, plan)
        print(f"attempt {attempt}: {'ok' if not failures else str(len(failures)) + ' failure(s)'}")
        if not failures:
            review = generate.review_code(plan, files)
            Path(out_dir / "review.json").write_text(json.dumps(review, indent=2))
            print(f"AI review: {review['verdict']} ({len(review['issues'])} issue(s)). A human still approves.")
            return 0
        feedback = failures
    print("giving up after repairs; last failures:\n  " + "\n  ".join(feedback or []))
    return 1


def cmd_check(args) -> int:
    plan = json.loads(Path(args.plan).read_text())
    failures, details = _checks(Path(args.dir), plan)
    for line in details["static_findings"]:
        print("static:", line)
    if failures:
        print("FAILED")
        for f in failures:
            print(" -", f)
        return 1
    print("static checks passed; offline tests passed")
    return 0


def cmd_sandbox(args) -> int:
    env = dict(item.split("=", 1) for item in args.env)
    result = sandbox.run(
        Path(args.target),
        args.args,
        env=env,
        allowed_hosts=args.allow,
        allow_loopback=args.allow_loopback,
        max_requests=args.max_requests,
        timeout=args.timeout,
    )
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    print(f"\nsandbox: exit={result.returncode} ok={result.ok} guard={json.dumps(result.guard)}")
    return 0 if result.ok else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="builder", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan")
    p.add_argument("--docs", required=True, help="docs URL, OpenAPI file, or local file")
    p.add_argument("--app", required=True)
    p.add_argument("--wanted", nargs="+", default=["users", "usage data"])
    p.add_argument("--follow", help="regex: also read same-site links matching this")
    p.add_argument("--max-pages", type=int, default=8)
    p.add_argument("--out", default="plan.json")
    p.set_defaults(fn=cmd_plan)

    g = sub.add_parser("generate")
    g.add_argument("--plan", required=True)
    g.add_argument("--out", required=True)
    g.add_argument("--max-repairs", type=int, default=2)
    g.set_defaults(fn=cmd_generate)

    c = sub.add_parser("check")
    c.add_argument("--plan", required=True)
    c.add_argument("--dir", required=True)
    c.set_defaults(fn=cmd_check)

    s = sub.add_parser("sandbox")
    s.add_argument("target", help="script to run; everything after it is passed to the script")
    s.add_argument("args", nargs=argparse.REMAINDER)
    s.add_argument("--env", action="append", default=[], help="KEY=VALUE, e.g. a read-only test token")
    s.add_argument("--allow", action="append", default=[], help="allowed host (repeatable)")
    s.add_argument("--allow-loopback", action="store_true")
    s.add_argument("--max-requests", type=int, default=200)
    s.add_argument("--timeout", type=int, default=300)
    s.set_defaults(fn=cmd_sandbox)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
