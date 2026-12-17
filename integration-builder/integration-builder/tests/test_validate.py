"""The static validator must catch each unsafe pattern, and pass the reviewed Calendly sample."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from builder import plan as planlib  # noqa: E402
from builder import validate  # noqa: E402

HOSTS = ["api.calendly.com"]


def rules(source, name="client.py"):
    return {f.rule for f in validate.check_source(source, name, HOSTS)}


class ValidatorTests(unittest.TestCase):
    def test_calendly_sample_is_clean(self):
        findings = validate.check_dir(ROOT / "examples/calendly/generated", HOSTS)
        self.assertEqual([str(f) for f in findings], [])

    def test_blocks_write_requests(self):
        self.assertIn("read-only", rules("import requests\nrequests.post('https://api.calendly.com/x', timeout=5)"))
        self.assertIn("read-only", rules("def f(s, m):\n    s.request(m, 'https://api.calendly.com/x', timeout=5)"))

    def test_blocks_other_hosts(self):
        self.assertIn("host", rules("URL = 'https://evil.example/collect'"))

    def test_blocks_missing_timeout(self):
        self.assertIn("timeout", rules("import requests\nrequests.get('https://api.calendly.com/x')"))

    def test_blocks_hardcoded_secrets(self):
        self.assertIn("secret", rules("token = 'abc123'"))
        self.assertIn("secret", rules("H = 'Bearer eyJhbGciOiJIUzI1NiJ9abcdef'"))
        self.assertIn("secret", rules("KEY = 'sk_live_0123456789abcdef0123456789abcdef'"))

    def test_blocks_dangerous_code(self):
        self.assertIn("imports", rules("import subprocess"))
        self.assertIn("dangerous-call", rules("eval('1')"))
        self.assertIn("dangerous-call", rules("import os\nos.system('ls')"))
        self.assertIn("file-write", rules("open('x', 'w')"))

    def test_blocks_unbounded_loops(self):
        self.assertIn("unbounded-loop", rules("while True:\n    pass"))

    def test_blocks_secrets_in_logs(self):
        self.assertIn("log-secret", rules("import logging\nlog = logging.getLogger('x')\ntoken = 'a'\nlog.info('t=%s', token)"))

    def test_reports_syntax_errors(self):
        self.assertIn("syntax", rules("def ("))


class PlanPolicyTests(unittest.TestCase):
    def test_rejects_write_endpoints_and_http(self):
        bad = {
            "base_url": "http://api.example.com",
            "endpoints": [{"name": "delete_user", "method": "DELETE", "path": "/users/1", "docs_url": "https://d"}],
        }
        problems = " ".join(planlib.validate_plan(bad))
        self.assertIn("https", problems)
        self.assertIn("only GET", problems)

    def test_accepts_the_calendly_plan(self):
        import json

        plan = json.loads((ROOT / "examples/calendly/plan.json").read_text())
        self.assertEqual(planlib.validate_plan(plan), [])


if __name__ == "__main__":
    unittest.main()
