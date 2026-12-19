"""The helper that makes the one API call, run against a stand-in for Anthropic's SDK."""
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

from logsentinel import apicall, explain


def fake_sdk(script):
    """A module shaped like the parts of ``anthropic`` that apicall uses.

    ``script`` is a list of things the API does, one per request: a message
    (dict) to return or an exception to raise.
    """
    sdk = types.ModuleType("anthropic")

    class APIError(Exception):
        def __init__(self, message="", status_code=None, type="", error_code=""):
            super().__init__(message)
            self.message, self.status_code, self.type, self.error_code = message, status_code, type, error_code

    class APIStatusError(APIError):
        pass

    class APIConnectionError(APIError):
        pass

    for name, base in (("BadRequestError", APIStatusError), ("AuthenticationError", APIStatusError),
                       ("PermissionDeniedError", APIStatusError), ("RateLimitError", APIStatusError),
                       ("APITimeoutError", APIConnectionError)):
        setattr(sdk, name, type(name, (base,), {}))
    sdk.APIStatusError, sdk.APIConnectionError = APIStatusError, APIConnectionError
    sdk.calls = []

    def answer(kind, kwargs):
        sdk.calls.append((kind, kwargs))
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        usage = types.SimpleNamespace(**step.get("usage", {"input_tokens": 100, "output_tokens": 50}))
        blocks = [types.SimpleNamespace(type=kind_, text=text, thinking=text) for kind_, text in step["content"]]
        details = types.SimpleNamespace(category=step.get("category"))
        return types.SimpleNamespace(content=blocks, usage=usage, model=step.get("model", kwargs["model"]),
                                     stop_reason=step.get("stop_reason", "end_turn"), stop_details=details)

    class Client:
        def __init__(self, **kwargs):
            sdk.client_options = kwargs
            self.messages = types.SimpleNamespace(create=lambda **kw: answer("plain", kw))
            self.beta = types.SimpleNamespace(messages=types.SimpleNamespace(create=lambda **kw: answer("beta", kw)))

    sdk.Anthropic = Client
    return sdk


REQUEST = {"model": "claude-sonnet-5-5", "system": "be brief", "prompt": "the document", "max_tokens": 16000,
           "effort": "medium", "schema": {"type": "object"}, "fallbacks": True, "timeout": 105}
GOOD = {"content": [("thinking", ""), ("text", '{"summary": "ok"}')]}


class Call(unittest.TestCase):
    def test_the_full_request(self):
        sdk = fake_sdk([dict(GOOD)])
        result = apicall.call(dict(REQUEST), sdk)
        self.assertEqual(result, {"ok": True, "text": '{"summary": "ok"}', "model": "claude-sonnet-5-5",
                                  "usage": {"input_tokens": 100, "output_tokens": 50,
                                            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}})
        (kind, sent), = sdk.calls
        self.assertEqual(kind, "beta")
        self.assertEqual((sent["betas"], sent["fallbacks"]), (["server-side-fallback-2026-07-01"], "default"))
        self.assertEqual(sent["output_config"], {"effort": "medium",
                                                 "format": {"type": "json_schema", "schema": {"type": "object"}}})
        self.assertEqual((sent["model"], sent["max_tokens"], sent["system"]), ("claude-sonnet-5-5", 16000, "be brief"))
        self.assertEqual(sent["messages"], [{"role": "user", "content": "the document"}])
        for never in ("tools", "thinking", "temperature", "api_key"):
            self.assertNotIn(never, sent)
        self.assertEqual(sdk.client_options, {"timeout": 105.0, "max_retries": 1})  # the key is not passed by hand

    def test_the_small_request_of_the_key_check(self):
        sdk = fake_sdk([{"content": [("text", "OK")]}])
        request = {"model": "claude-haiku-5-5", "system": "", "prompt": "Reply with the single word OK.",
                   "max_tokens": 1024, "effort": "", "schema": None, "fallbacks": False, "timeout": 75}
        self.assertEqual(apicall.call(request, sdk)["text"], "OK")
        (kind, sent), = sdk.calls
        self.assertEqual(kind, "plain")
        self.assertEqual(sorted(sent), ["max_tokens", "messages", "model"])

    def test_an_optional_part_the_api_rejects_is_left_out_and_reported(self):
        script = []
        sdk = fake_sdk(script)
        script += [sdk.BadRequestError("fallbacks: Extra inputs are not permitted", status_code=400,
                                       type="invalid_request_error"), dict(GOOD)]
        result = apicall.call(dict(REQUEST), sdk)
        self.assertTrue(result["ok"])
        self.assertIn("400: fallbacks: Extra inputs", result["note"])
        self.assertEqual([kind for kind, _ in sdk.calls], ["beta", "plain"])
        self.assertEqual(sorted(sdk.calls[1][1]), ["max_tokens", "messages", "model", "system"])

    def test_a_declined_or_cut_off_answer(self):
        declined = apicall.call(dict(REQUEST), fake_sdk([{"content": [], "stop_reason": "refusal",
                                                          "category": "cyber"}]))
        self.assertEqual((declined["ok"], declined["kind"]), (False, "refused"))
        self.assertIn("cyber", declined["detail"])
        self.assertEqual(declined["usage"]["input_tokens"], 100)
        cut = apicall.call(dict(REQUEST), fake_sdk([{"content": [("text", '{"summ')], "stop_reason": "max_tokens"}]))
        self.assertEqual((cut["ok"], cut["kind"]), (False, "bad_output"))


class Main(unittest.TestCase):
    """The file run the way the runner runs it, with a stand-in SDK on the path."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sdk_dir = Path(self.tmp.name) / "sdk"
        self.sdk_dir.mkdir()

    def run_helper(self, behaviour, with_sdk=True, request=REQUEST):
        if with_sdk:
            (self.sdk_dir / "anthropic.py").write_text(STAND_IN.replace("BEHAVIOUR", behaviour), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("ANTHROPIC", "CLAUDE"))}
        env.update(PYTHONPATH=str(self.sdk_dir), ANTHROPIC_API_KEY="sk-ant-api03-TESTONLY")
        proc = subprocess.run([sys.executable, str(explain.API_SCRIPT)], input=json.dumps(request),
                              capture_output=True, text=True, env=env, cwd=self.tmp.name, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("TESTONLY", proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def test_answer(self):
        # The stand-in answers with a snowman in the text: nothing on the way may break on such a character.
        result = self.run_helper("return message(chr(123) + '\"summary\": \"it froze ' + chr(0x2603) + '\"' + chr(125))")
        self.assertEqual((result["ok"], json.loads(result["text"])), (True, {"summary": "it froze \u2603"}))

    def test_each_failure_has_its_kind(self):
        cases = {
            "raise AuthenticationError('invalid x-api-key', 401, 'authentication_error')": "auth",
            "raise PermissionDeniedError('not allowed', 403, 'permission_error')": "auth",
            "raise BadRequestError('Your credit balance is too low to access the Anthropic API.', 400, "
            "'invalid_request_error')": "credit",
            "raise APIStatusError('payment problem', 402, 'billing_error')": "credit",
            "raise RateLimitError('spend cap', 429, 'rate_limit_error', 'enforced_spend_limit_reached')": "credit",
            "raise RateLimitError('slow down', 429, 'rate_limit_error')": "unavailable",
            "raise APIStatusError('overloaded', 529, 'overloaded_error')": "unavailable",
            "raise APITimeoutError('timed out')": "timeout",
            "raise APIConnectionError('no route')": "unavailable",
        }
        for behaviour, kind in cases.items():
            result = self.run_helper(behaviour)
            self.assertEqual((result["ok"], result["kind"]), (False, kind), behaviour)
            self.assertTrue(result["detail"])

    def test_without_the_package(self):
        result = self.run_helper("", with_sdk=False)
        self.assertEqual((result["ok"], result["kind"]), (False, "unavailable"))
        self.assertIn("not installed", result["detail"])


STAND_IN = '''
import os, types


class APIError(Exception):
    def __init__(self, message="", status_code=None, type="", error_code=""):
        super().__init__(message)
        self.message, self.status_code, self.type, self.error_code = message, status_code, type, error_code


class APIStatusError(APIError): pass
class APIConnectionError(APIError): pass
class BadRequestError(APIStatusError): pass
class AuthenticationError(APIStatusError): pass
class PermissionDeniedError(APIStatusError): pass
class RateLimitError(APIStatusError): pass
class APITimeoutError(APIConnectionError): pass


def message(text):
    return types.SimpleNamespace(
        content=[types.SimpleNamespace(type="text", text=text)], model="claude-sonnet-5-5", stop_reason="end_turn",
        stop_details=None, usage=types.SimpleNamespace(input_tokens=10, output_tokens=5))


def create(**kwargs):
    assert os.environ["ANTHROPIC_API_KEY"].startswith("sk-ant-")
    BEHAVIOUR


class Anthropic:
    def __init__(self, **kwargs):
        self.messages = types.SimpleNamespace(create=create)
        self.beta = types.SimpleNamespace(messages=types.SimpleNamespace(create=create))
'''


if __name__ == "__main__":
    unittest.main()
