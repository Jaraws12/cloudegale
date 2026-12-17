"""Entry point. Prints one JSON row per user. Needs CALENDLY_TOKEN in the environment."""
from __future__ import annotations

import argparse
import json
import logging
import sys

from calendly_client import CalendlyClient, CalendlyError, collect_usage, configure_logging


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Pull Calendly users and meeting usage")
    parser.add_argument("--days", type=int, default=90, help="usage window in days")
    parser.add_argument("--max-pages", type=int, default=500)
    parser.add_argument("--base-url", help="sandbox or mock server only")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    configure_logging(logging.DEBUG if args.verbose else logging.INFO)
    options = {"max_pages": args.max_pages}
    if args.base_url:
        options["base_url"] = args.base_url
    try:
        client = CalendlyClient.from_env(**options)
        rows = collect_usage(client, days=args.days)
    except CalendlyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    json.dump(rows, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
