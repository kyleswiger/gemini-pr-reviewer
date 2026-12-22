"""ClaudeClient against a stubbed Claude API, and the two-provider pipeline.

Hermetic: the real `anthropic` SDK runs over httpx2.MockTransport (the SDK is
built on httpx2, not httpx), Gemini over httpx.MockTransport. No network, no key.
Run: python -m unittest discover -s tests   (or: pytest tests)
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

import httpx  # noqa: E402
import httpx2  # noqa: E402
from anthropic import DefaultAsyncHttpxClient  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

import claude  # noqa: E402
import gemini  # noqa: E402
import reviewer  # noqa: E402
import ssm_secrets  # noqa: E402
from test_gemini import _daily_429, _status  # noqa: E402
from test_pipeline import FAST, PAYLOAD, FakeGitHub, _gemini_factory, _ok  # noqa: E402

REVIEW = "### 📌 Executive Summary\nClaude says fine."
MODEL = "claude-opus-5-6"
LOW_CREDIT = (
    "Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits."
)


def _sse(blocks, stop_reason="end_turn", model=MODEL, stop_details=None, iterations=None):
    """A complete Messages API event stream."""
    events = [{
        "type": "message_start",
        "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 1200, "output_tokens": 1,
                      "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        },
    }]
    for i, block in enumerate(blocks):
        start = {**block, "text": ""} if block["type"] == "text" else block
        events.append({"type": "content_block_start", "index": i, "content_block": start})
        if block["type"] == "text":
            delta = {"type": "text_delta", "text": block["text"]}
            events.append({"type": "content_block_delta", "index": i, "delta": delta})
        events.append({"type": "content_block_stop", "index": i})
    usage = {"output_tokens": 340}
    if iterations:
        usage["iterations"] = iterations
    events.append({
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None, "stop_details": stop_details},
        "usage": usage,
    })
    events.append({"type": "message_stop"})
    return _stream(events)


def _stream(events):
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream", "request-id": "req_1"}, text=body
    )


def _text(text=REVIEW):
    return {"type": "text", "text": text}


def _error(status, type_, message="nope", details=None):
    error = {"type": type_, "message": message}
    if details:
        error["details"] = details
    return httpx2.Response(
        status, headers={"x-should-retry": "false"}, json={"type": "error", "error": error}
    )


def _claude_client(response, requests=None, api_key="sk-test"):
    async def route(request):
        if requests is not None:
            requests.append(request)
        result = response() if callable(response) else response
        return await result if asyncio.iscoroutine(result) else result

    return claude.ClaudeClient(
        api_key=api_key, http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(route))
    )


async def _review(client, **kwargs):
    return await client.generate_review("t", "b", "- `f.py`", "diff --git a/f.py b/f.py", **kwargs)


class ClaudeClientTests(unittest.IsolatedAsyncioTestCase):
    async def _fails(self, response):
        with self.assertRaises(claude.ClaudeUnavailable) as ctx:
            await _review(_claude_client(response))
        self.assertLessEqual(len(ctx.exception.status_description), 140)
        return ctx.exception.status_description

    async def test_request_shape_and_text_only_result(self):
        requests = []
        thinking = {"type": "thinking", "thinking": "hmm", "signature": "s"}
        client = _claude_client(_sse([thinking, _text()]), requests)
        self.assertEqual(await _review(client), REVIEW)
        self.assertEqual(client.used_model, MODEL)

        body = json.loads(requests[0].content)
        self.assertEqual(body["model"], MODEL)
        self.assertTrue(body["stream"])
        self.assertEqual(body["output_config"], {"effort": "medium"})
        self.assertEqual(body["fallbacks"], "default")
        self.assertIn(claude.REFUSAL_FALLBACK_BETA, requests[0].headers["anthropic-beta"])
        self.assertEqual([m["role"] for m in body["messages"]], ["user"])
        # Each of these is a 400 on claude-opus-5-6.
        for rejected in ("temperature", "top_p", "top_k", "thinking", "tool_choice"):
            self.assertNotIn(rejected, body)

    async def test_prompt_does_not_name_a_provider_persona(self):
        self.assertNotIn("You are Gemini", claude.SYSTEM_PROMPT)
        self.assertIs(claude.SYSTEM_PROMPT, gemini.SYSTEM_PROMPT)

    async def test_usage_is_logged_as_json(self):
        with self.assertLogs(level="INFO") as logs:
            await _review(_claude_client(_sse([_text()])))
        usage = [json.loads(r.getMessage()) for r in logs.records if "claude_usage" in r.getMessage()]
        self.assertEqual(usage, [{
            "event": "claude_usage", "model": MODEL, "requested_model": MODEL,
            "input_tokens": 1200, "output_tokens": 340,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            "stop_reason": "end_turn", "request_id": "req_1",
        }])

    async def test_server_side_refusal_fallback_joins_text_and_logs_every_attempt(self):
        def attempt(type_, model):
            return {"type": type_, "model": model, "input_tokens": 10, "output_tokens": 5,
                    "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

        switch = {"type": "fallback", "from": {"model": MODEL}, "to": {"model": "other-model"},
                  "trigger": {"type": "refusal", "category": "cyber"}}
        client = _claude_client(_sse(
            [_text(REVIEW), switch, _text(" More.")],
            iterations=[attempt("message", MODEL), attempt("fallback_message", "other-model")],
        ))
        with self.assertLogs(level="INFO") as logs:
            self.assertEqual(await _review(client), REVIEW + " More.")
        self.assertEqual(client.used_model, "other-model")
        usage = [json.loads(r.getMessage()) for r in logs.records if "claude_usage" in r.getMessage()]
        self.assertEqual([u["model"] for u in usage], [MODEL, "other-model"])

    async def test_refusal_is_not_a_review(self):
        details = {"type": "refusal", "category": "cyber", "explanation": "x"}
        text = await self._fails(_sse([_text()], "refusal", stop_details=details))
        self.assertEqual(text, "Claude declined to review this change (cyber)")

    async def test_unfinished_reviews_are_rejected(self):
        for response, reason in (
            (_sse([_text()], "max_tokens"), "MAX_TOKENS"),
            (_sse([]), "EMPTY"),
            (_sse([_text("looks fine")]), "MALFORMED"),
        ):
            with self.subTest(reason):
                self.assertEqual(
                    await self._fails(response), f"Claude review incomplete ({reason}) on {MODEL}"
                )

    async def test_api_errors_have_readable_descriptions(self):
        spend_cap = {"error_code": "enforced_spend_limit_reached"}
        for response, expected in (
            (_error(401, "authentication_error"), "Claude API key rejected (401)"),
            (_error(400, "invalid_request_error", LOW_CREDIT), "Claude error 400: Your credit balance is too low"),
            (_error(402, "billing_error", LOW_CREDIT), "Claude billing problem (402): Your credit balance"),
            (_error(403, "permission_error", "no access"), "Claude API access denied (403): no access"),
            (_error(404, "not_found_error"), f"Claude model {MODEL} not found"),
            (_error(429, "rate_limit_error"), "Claude rate limited (429)"),
            (_error(429, "rate_limit_error", details=spend_cap), "Claude monthly spend cap reached (429)"),
            (_error(529, "overloaded_error", "Overloaded"), "Claude error 529: Overloaded"),
        ):
            with self.subTest(expected):
                self.assertTrue((await self._fails(response)).startswith(expected))

    async def test_error_event_inside_a_stream(self):
        event = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
        self.assertEqual(await self._fails(_stream([event])), "Claude error overloaded_error: Overloaded")

    async def test_hung_request_is_cut_at_the_time_budget(self):
        async def hang():
            await asyncio.sleep(3600)

        with mock.patch.object(claude, "MIN_REQUEST_SECONDS", 0.01):
            with self.assertRaises(claude.ClaudeUnavailable) as ctx:
                await asyncio.wait_for(_review(_claude_client(hang), time_budget=0.1), 5)
        self.assertEqual(ctx.exception.status_description, f"Claude timed out on {MODEL}")

    async def test_malformed_200_responses_become_claude_unavailable(self):
        def ok(body, content_type):
            return httpx2.Response(200, headers={"content-type": content_type}, text=body)

        for name, response in (
            ("empty", ok("", "text/event-stream")),
            ("html", ok("<html>proxy error</html>", "text/html")),
            ("broken event", ok("event: message_start\ndata: {oops\n\n", "text/event-stream")),
        ):
            with self.subTest(name):
                self.assertTrue((await self._fails(response)).startswith("Claude failed: "))

    async def test_missing_sdk_becomes_claude_unavailable(self):
        client = _claude_client(_sse([_text()]))
        with mock.patch.dict(sys.modules, {"anthropic": None}):  # None makes the import fail
            with self.assertRaises(claude.ClaudeUnavailable) as ctx:
                await _review(client)
        self.assertEqual(
            ctx.exception.status_description, "Claude SDK failed to load (ModuleNotFoundError)"
        )

    async def test_cancellation_is_not_converted(self):
        started = asyncio.Event()

        async def hang():
            started.set()
            await asyncio.sleep(3600)

        task = asyncio.create_task(_review(_claude_client(hang)))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_no_time_left_makes_no_request(self):
        requests = []
        with self.assertRaises(claude.ClaudeUnavailable):
            await _review(_claude_client(_sse([_text()]), requests), time_budget=1.0)
        self.assertEqual(requests, [])


async def _quota(model, request):
    return _daily_429()


async def _gemini_503(model, request):
    return _status(503, "UNAVAILABLE")


def _gemini_status(code):
    async def handler(model, request):
        return _status(code, "X", "Consumer 'api_key:SECRET' has been suspended")
    return handler


def _gemini_raises(exc_type):
    async def handler(model, request):
        raise exc_type("boom", request=request)
    return handler


class _FakeProvider:
    """A client that records its time budget, then fails, answers or hangs."""

    used_model = "fake"

    def __init__(self, outcome):
        self.outcome = outcome
        self.time_budget = "not called"

    def __call__(self):
        return self

    async def generate_review(self, *, time_budget=None, **pr):
        self.time_budget = time_budget
        if self.outcome == "hang":
            await asyncio.sleep(3600)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


@mock.patch.multiple(gemini, **FAST)
class ProviderSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, *, gemini_handler=_ok, claude_response=None, provider="gemini", key="sk-test", timeout=None):
        """Run the pipeline; returns (result, github, gemini calls, claude requests)."""
        gh = FakeGitHub()
        gemini_client, gemini_calls = _gemini_factory(gemini_handler)
        claude_requests: list = []

        def claude_client():
            if key is None:
                return claude.ClaudeClient()
            return _claude_client(claude_response or _sse([_text()]), claude_requests)

        with mock.patch.multiple(
            reviewer,
            GitHubClient=gh,
            GeminiClient=gemini_client,
            ClaudeClient=claude_client,
            REVIEW_PROVIDER=provider,
            get_anthropic_api_key=lambda: key,
        ), mock.patch.object(claude, "get_anthropic_api_key", return_value=key):
            result = await reviewer.run_pr_review_pipeline(dict(PAYLOAD), timeout_seconds=timeout)
        self.assertEqual(len(gh.statuses), 1)
        self.assertLessEqual(len(gh.statuses[0][1]), 140)
        return result, gh, gemini_calls, claude_requests

    async def test_gemini_ok_never_calls_claude(self):
        result, gh, _, claude_requests = await self._run()
        self.assertEqual(result["provider"], "Gemini")
        self.assertEqual(claude_requests, [])
        self.assertEqual(gh.statuses, [("success", "Gemini review posted")])
        self.assertIn("using `primary`", gh.reviews[0])
        self.assertNotIn("Fallback review", gh.reviews[0])

    async def test_gemini_quota_falls_back_to_claude(self):
        result, gh, gemini_calls, claude_requests = await self._run(gemini_handler=_quota)
        self.assertTrue(result["success"])
        self.assertEqual(gemini_calls, ["primary", "lite"])
        self.assertEqual(len(claude_requests), 1)
        self.assertEqual(gh.statuses, [("success", "Claude review posted (Gemini failed: quota)")])
        self.assertEqual(len(gh.reviews), 1)
        self.assertIn("## 🤖 Claude Automated Code Review", gh.reviews[0])
        self.assertIn(f"using `{MODEL}`", gh.reviews[0])
        self.assertIn("Fallback review: Gemini quota exhausted (primary, lite)", gh.reviews[0])
        self.assertTrue(gh.reviews[0].endswith(REVIEW))

    async def test_no_claude_key_keeps_the_gemini_error(self):
        result, gh, _, claude_requests = await self._run(gemini_handler=_quota, key=None)
        self.assertEqual(result, {"success": False, "reason": "quota_exhausted"})
        self.assertEqual(claude_requests, [])
        self.assertEqual(gh.reviews, [])
        self.assertEqual(gh.statuses, [("error", "Gemini quota exhausted (primary, lite)")])

    async def test_claude_primary_never_calls_gemini(self):
        _, gh, gemini_calls, _ = await self._run(provider="claude")
        self.assertEqual(gemini_calls, [])
        self.assertEqual(gh.statuses, [("success", "Claude review posted")])
        self.assertNotIn("Fallback review", gh.reviews[0])

    async def test_claude_primary_falls_back_to_gemini(self):
        for name, response in (
            ("max_tokens", _sse([_text()], "max_tokens")),
            ("low credit", _error(400, "invalid_request_error", LOW_CREDIT)),
        ):
            with self.subTest(name):
                result, gh, gemini_calls, _ = await self._run(provider="claude", claude_response=response)
                self.assertEqual(result["provider"], "Gemini")
                self.assertEqual(gemini_calls, ["primary"])
                self.assertEqual(gh.statuses[0][0], "success")
                self.assertIn("Fallback review: Claude", gh.reviews[0])

    async def test_claude_primary_without_a_key_uses_gemini(self):
        _, gh, _, _ = await self._run(provider="claude", key=None)
        self.assertEqual(
            gh.statuses, [("success", "Gemini review posted (Claude API key not configured)")]
        )

    async def test_both_failing_names_both_in_the_error_status(self):
        for response, expected in (
            (_sse([], "refusal"), "Claude declined to review this change (refusal)"),
            (_sse([_text()], "max_tokens"), f"Claude review incomplete (MAX_TOKENS) on {MODEL}"),
            (_error(401, "authentication_error"), "Claude API key rejected (401)"),
            (_error(400, "invalid_request_error", LOW_CREDIT), "Your credit balance is too low"),
        ):
            with self.subTest(expected):
                result, gh, _, _ = await self._run(gemini_handler=_gemini_503, claude_response=response)
                self.assertEqual(result, {"success": False, "reason": "all_providers_unavailable"})
                self.assertEqual(gh.reviews, [])
                state, text = gh.statuses[0]
                self.assertEqual(state, "error")
                self.assertTrue(text.startswith("Gemini "))
                self.assertIn(expected, text)

    async def test_plain_gemini_errors_fall_back_to_claude(self):
        for handler, reason in (
            (_gemini_status(400), "Gemini error 400 on primary"),
            (_gemini_status(403), "Gemini error 403 on primary"),
            (_gemini_status(404), "Gemini error 404 on primary"),
            (_gemini_raises(httpx.ConnectError), "Gemini unreachable (ConnectError)"),
            (_gemini_raises(httpx.RemoteProtocolError), "Gemini unreachable (RemoteProtocolError)"),
        ):
            with self.subTest(reason), self.assertLogs(level="WARNING") as logs:
                _, gh, _, _ = await self._run(gemini_handler=handler)
                self.assertEqual(gh.statuses, [("success", f"Claude review posted ({reason})")])
                self.assertIn(f"Fallback review: {reason}", gh.reviews[0])
                self.assertNotIn("SECRET", gh.reviews[0])  # reviews are public
                self.assertIn(reason, "\n".join(logs.output))

    async def test_plain_gemini_errors_are_unchanged_without_a_claude_key(self):
        for handler, name in (
            (_gemini_status(403), "HTTPStatusError"),
            (_gemini_raises(httpx.ConnectError), "ConnectError"),
        ):
            with self.subTest(name):
                result, gh, _, _ = await self._run(gemini_handler=handler, key=None)
                self.assertEqual(result, {"success": False, "reason": "exception", "error": name})
                self.assertEqual(gh.statuses, [("error", f"Review failed: {name}")])

    async def test_unexpected_claude_failures_fall_back_to_gemini(self):
        html = httpx2.Response(200, headers={"content-type": "text/html"}, text="<html>")
        _, gh, _, _ = await self._run(provider="claude", claude_response=html)
        self.assertEqual(gh.statuses[0][0], "success")
        with mock.patch.dict(sys.modules, {"anthropic": None}):
            _, gh, gemini_calls, _ = await self._run(provider="claude")
        self.assertEqual(gemini_calls, ["primary"])
        self.assertIn("Fallback review: Claude SDK failed to load", gh.reviews[0])

    async def test_claude_then_plain_gemini_error_names_both(self):
        result, gh, _, _ = await self._run(
            provider="claude",
            claude_response=_error(401, "authentication_error"),
            gemini_handler=_gemini_status(400),
        )
        self.assertEqual(result["reason"], "all_providers_unavailable")
        self.assertEqual(
            gh.statuses, [("error", "Claude API key rejected (401); Gemini error 400 on primary")]
        )

    async def test_long_reasons_are_cut_evenly(self):
        failures = [reviewer.ProviderFailure(c * 140, c * 140) for c in "ab"]
        text = reviewer.AllProvidersUnavailable(*failures).status_description
        self.assertEqual(text, f"{'a' * 68}…; {'b' * 68}…")

    async def _run_fakes(self, first, second, timeout):
        gh = FakeGitHub()
        with mock.patch.multiple(
            reviewer, GitHubClient=gh, GeminiClient=first, ClaudeClient=second,
            REVIEW_PROVIDER="gemini", get_anthropic_api_key=lambda: "k",
        ):
            result = await reviewer.run_pr_review_pipeline(dict(PAYLOAD), timeout_seconds=timeout)
        return result, gh

    async def test_both_providers_get_a_bounded_budget(self):
        first, second = _FakeProvider(RuntimeError("x")), _FakeProvider(REVIEW)
        with mock.patch.multiple(reviewer, FALLBACK_RESERVE_SECONDS=100.0, POST_RESERVE_SECONDS=10.0):
            await self._run_fakes(first, second, timeout=220.0)
        self.assertAlmostEqual(first.time_budget, 110.0, delta=2)
        self.assertAlmostEqual(second.time_budget, 210.0, delta=2)

    async def test_watchdog_during_the_fallback_still_sets_error(self):
        first, second = _FakeProvider(RuntimeError("x")), _FakeProvider("hang")
        result, gh = await self._run_fakes(first, second, timeout=0.2)
        self.assertNotEqual(second.time_budget, "not called")
        self.assertEqual(result, {"success": False, "reason": "timeout"})
        self.assertEqual(gh.reviews, [])
        self.assertEqual([state for state, _ in gh.statuses], ["error"])

    async def test_a_hung_gemini_leaves_the_reserve_for_claude(self):
        async def hang(model, request):
            await asyncio.sleep(3600)

        with mock.patch.multiple(gemini, RETRY_BUDGET_SECONDS=60.0, REQUEST_TIMEOUT_SECONDS=60.0), \
                mock.patch.multiple(reviewer, FALLBACK_RESERVE_SECONDS=3.0, POST_RESERVE_SECONDS=0.5), \
                mock.patch.object(claude, "MIN_REQUEST_SECONDS", 0.1):
            result, gh, _, _ = await self._run(gemini_handler=hang, timeout=4.0)
        self.assertEqual(result["provider"], "Claude")
        self.assertEqual(gh.statuses[0][0], "success")


class ColdStartTests(unittest.TestCase):
    def test_webhook_entrypoint_does_not_import_anthropic(self):
        # A fresh interpreter: this test module has imported it already.
        code = "import sys, main; sys.exit('anthropic' in sys.modules)"
        src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
        env = {**os.environ, "AWS_DEFAULT_REGION": "us-east-1"}
        done = subprocess.run([sys.executable, "-c", code], cwd=src, env=env, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr.decode() or "anthropic was imported")


class AnthropicKeyTests(unittest.TestCase):
    def setUp(self):
        self.ssm = mock.Mock()
        for patcher in (
            mock.patch.object(ssm_secrets, "_ssm_client", self.ssm),
            mock.patch.object(ssm_secrets, "_secret_cache", {}),
            mock.patch.dict(os.environ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("ANTHROPIC_API_KEY", None)

    def test_missing_or_unreadable_parameter_means_off(self):
        for code in ("ParameterNotFound", "AccessDeniedException"):
            with self.subTest(code):
                self.ssm.get_parameter.side_effect = ClientError({"Error": {"Code": code}}, "GetParameter")
                self.assertIsNone(ssm_secrets.get_anthropic_api_key())

    def test_blank_parameter_means_off_on_warm_calls_too(self):
        self.ssm.get_parameter.return_value = {"Parameter": {"Value": " \n"}}
        self.assertIsNone(ssm_secrets.get_anthropic_api_key())
        self.assertIsNone(ssm_secrets.get_anthropic_api_key())

    def test_key_is_read_from_the_prefix_and_cached(self):
        self.ssm.get_parameter.return_value = {"Parameter": {"Value": "sk-test\n"}}
        self.assertEqual(ssm_secrets.get_anthropic_api_key(), "sk-test")
        self.assertEqual(ssm_secrets.get_anthropic_api_key(), "sk-test")
        self.ssm.get_parameter.assert_called_once_with(
            Name="/gemini-pr-reviewer/anthropic_api_key", WithDecryption=True
        )


if __name__ == "__main__":
    unittest.main()
