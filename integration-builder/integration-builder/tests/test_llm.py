"""Tests the Gemini request shape and response parsing with a stubbed HTTP layer (no key, no network)."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from builder import llm  # noqa: E402
from builder.plan import PLAN_SCHEMA  # noqa: E402
from builder.generate import FILES_SCHEMA, REVIEW_SCHEMA  # noqa: E402

BANNED = {"additionalProperties", "$schema", "pattern", "minLength", "maxLength", "minItems", "maxItems", "default", "$ref"}


def walk(node):
    if isinstance(node, dict):
        yield from node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


class Resp:
    def __init__(self, status, payload):
        self.status_code, self._p, self.text = status, payload, str(payload)

    def json(self):
        return self._p


def ok(args):
    return Resp(200, {"candidates": [{"content": {"parts": [{"functionCall": {"name": "t", "args": args}}]}}]})


CALL = dict(role="generate", system="s", user="u", tool_name="t", tool_description="d", schema={"type": "object"})


class GeminiTests(unittest.TestCase):
    def test_schemas_are_reduced_to_supported_keywords(self):
        for schema in (PLAN_SCHEMA, FILES_SCHEMA, REVIEW_SCHEMA):
            self.assertFalse(BANNED & set(walk(llm.to_gemini_schema(schema))))

    def test_request_shape_forces_the_named_function_and_hides_key_from_url(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k-123"}), \
             mock.patch("requests.post", return_value=ok({"a": 1})) as post:
            self.assertEqual(llm.call_tool(**CALL), {"a": 1})
        url = post.call_args.args[0]
        kw = post.call_args.kwargs
        self.assertNotIn("k-123", url)
        self.assertEqual(kw["headers"]["x-goog-api-key"], "k-123")
        cfg = kw["json"]["tool_config"]["function_calling_config"]
        self.assertEqual((cfg["mode"], cfg["allowed_function_names"]), ("ANY", ["t"]))
        self.assertEqual(kw["json"]["system_instruction"]["parts"][0]["text"], "s")

    def test_model_override(self):
        with mock.patch.dict(os.environ, {"BUILDER_MODEL_REVIEW": "my-model"}):
            self.assertEqual(llm.model_for("review"), "my-model")

    def test_http_error_does_not_leak_key(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k-123"}), \
             mock.patch("requests.post", return_value=Resp(400, {"error": "bad schema"})):
            with self.assertRaises(RuntimeError) as cm:
                llm.call_tool(**CALL)
        self.assertNotIn("k-123", str(cm.exception))

    def test_no_function_call_raises(self):
        blocked = Resp(200, {"candidates": [{"finishReason": "SAFETY", "content": {"parts": [{"text": "no"}]}}]})
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k"}), mock.patch("requests.post", return_value=blocked):
            with self.assertRaises(RuntimeError):
                llm.call_tool(**CALL)

    def test_missing_key_exits(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit):
            llm.call_tool(**CALL)


if __name__ == "__main__":
    unittest.main()
