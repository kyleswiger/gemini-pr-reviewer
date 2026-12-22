"""End-to-end pipeline + Lambda handler behaviour with GitHub and Gemini stubbed.
No Claude key is configured here; test_claude.py covers the two-provider paths.

Covers: one delivery is processed once (the pipeline never raises, so Lambda's
async retry has nothing to retry), the 503 -> fallback model path through the
real GeminiClient, incomplete reviews (issue #15) never posted as `success`,
the watchdog (also when the self-invoke fails and the review runs inside the
webhook request), and the HMAC check on the HTTP route.

stdlib unittest + httpx.MockTransport only — no network, no test dependencies.
Run: python -m unittest discover -s tests   (or: pytest tests)
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
# main.py builds a boto3 Lambda client at import; it needs a region, not credentials.
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import httpx  # noqa: E402

import gemini  # noqa: E402
import main  # noqa: E402
import reviewer  # noqa: E402

REVIEW = "### 📌 Executive Summary\nLooks good."
OK_BODY = {"candidates": [{"content": {"parts": [{"text": REVIEW}]}, "finishReason": "STOP"}]}
PAYLOAD = {
    "action": "synchronize",
    "repository": {"full_name": "o/r"},
    "pull_request": {"number": 7, "title": "t", "body": "b", "head": {"sha": "abc123"}},
}
FAST = dict(RETRY_BUDGET_SECONDS=1.0, REQUEST_TIMEOUT_SECONDS=1.0, MIN_REQUEST_SECONDS=0.05)


class FakeGitHub:
    """Stands in for GitHubClient; one shared recorder across instances."""

    def __init__(self, diff_error: Exception | None = None) -> None:
        self.statuses: list[tuple[str, str]] = []
        self.reviews: list[str] = []
        self.diff_error = diff_error

    def __call__(self, *args, **kwargs):
        return self

    async def get_pr_diff(self, repo, pr_number):
        if self.diff_error:
            raise self.diff_error
        return "diff --git a/f.py b/f.py\n+x = 1\n"

    async def get_pr_files(self, repo, pr_number):
        return [{"filename": "f.py", "status": "modified", "additions": 1, "deletions": 0}]

    async def post_pr_review(self, repo, pr_number, body, commit_sha=None, event="COMMENT"):
        self.reviews.append(body)
        return {"id": 99}

    async def post_commit_status(self, repo, sha, state, description, **kwargs):
        self.statuses.append((state, description))
        return {}


def _gemini_factory(handler, models=("primary", "lite")):
    calls: list[str] = []

    async def route(request: httpx.Request) -> httpx.Response:
        model = request.url.path.rsplit("/", 1)[-1].split(":", 1)[0]
        calls.append(model)
        return await handler(model, request)

    def factory(*args, **kwargs):
        return gemini.GeminiClient(
            api_key="k",
            model=models[0],
            fallback_models=list(models[1:]),
            transport=httpx.MockTransport(route),
        )

    return factory, calls


async def _ok(model, request):
    return httpx.Response(200, json=OK_BODY)


@mock.patch.multiple(gemini, **FAST)
class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, gh: FakeGitHub, gemini_handler=_ok, timeout=None):
        factory, calls = _gemini_factory(gemini_handler)
        with mock.patch.object(reviewer, "GitHubClient", gh), \
                mock.patch.object(reviewer, "GeminiClient", factory), \
                mock.patch.object(reviewer, "get_anthropic_api_key", return_value=None):
            result = await reviewer.run_pr_review_pipeline(dict(PAYLOAD), timeout_seconds=timeout)
        return result, calls

    async def test_success_posts_review_and_success_status(self):
        gh = FakeGitHub()
        result, calls = await self._run(gh)
        self.assertEqual(
            result, {"success": True, "review_id": 99, "provider": "Gemini", "model": "primary"}
        )
        self.assertEqual(calls, ["primary"])
        self.assertEqual(len(gh.reviews), 1)
        self.assertTrue(gh.reviews[0].endswith(REVIEW))
        self.assertEqual(gh.statuses, [("success", "Gemini review posted")])

    async def test_503_falls_back_to_next_model_and_succeeds(self):
        async def handler(model, request):
            if model == "primary":
                return httpx.Response(503, json={"error": {"code": 503, "message": "high demand"}})
            return httpx.Response(200, json=OK_BODY)

        gh = FakeGitHub()
        result, calls = await self._run(gh, handler)
        self.assertTrue(result["success"])
        self.assertEqual(calls, ["primary", "lite"])
        self.assertEqual(gh.statuses, [("success", "Gemini review posted")])

    async def test_all_models_unavailable_sets_error_and_returns(self):
        async def handler(model, request):
            if model == "primary":
                return httpx.Response(503, json={"error": {"code": 503}})
            raise httpx.ReadTimeout("slow", request=request)

        gh = FakeGitHub()
        result, _ = await self._run(gh, handler)
        self.assertEqual(result, {"success": False, "reason": "gemini_unavailable"})
        self.assertEqual(gh.reviews, [])
        self.assertEqual(gh.statuses, [("error", "Gemini failed: primary 503, lite timeout")])

    async def test_truncated_review_is_never_posted_as_success(self):
        async def handler(model, request):
            body = {
                "candidates": [{
                    "content": {"parts": [{"text": "        .count()\n"}]},
                    "finishReason": "MAX_TOKENS",
                }]
            }
            return httpx.Response(200, json=body)

        gh = FakeGitHub()
        result, calls = await self._run(gh, handler)
        self.assertEqual(result, {"success": False, "reason": "gemini_incomplete"})
        self.assertEqual(calls, ["primary", "lite"])
        self.assertEqual(gh.reviews, [])
        self.assertEqual(
            gh.statuses, [("error", "Gemini review incomplete (MAX_TOKENS) on primary, lite")]
        )

    async def test_truncated_primary_recovers_on_fallback(self):
        async def handler(model, request):
            if model == "primary":
                return httpx.Response(200, json={"candidates": [{"finishReason": "MAX_TOKENS"}]})
            return httpx.Response(200, json=OK_BODY)

        gh = FakeGitHub()
        result, calls = await self._run(gh, handler)
        self.assertTrue(result["success"])
        self.assertEqual(calls, ["primary", "lite"])
        self.assertEqual(gh.statuses, [("success", "Gemini review posted")])

    async def test_unexpected_error_sets_error_status_and_does_not_raise(self):
        # Previously re-raised, so Lambda retried the whole delivery twice.
        request = httpx.Request("GET", "https://api.github.com/repos/o/r/pulls/7")
        err = httpx.HTTPStatusError("502", request=request, response=httpx.Response(502, request=request))
        gh = FakeGitHub(diff_error=err)
        result, calls = await self._run(gh)
        self.assertEqual(result, {"success": False, "reason": "exception", "error": "HTTPStatusError"})
        self.assertEqual(calls, [])
        self.assertEqual(gh.statuses, [("error", "Review failed: HTTPStatusError")])

    async def test_watchdog_sets_error_status_before_lambda_timeout(self):
        async def hang(model, request):
            await asyncio.sleep(3600)

        gh = FakeGitHub()
        with mock.patch.multiple(gemini, REQUEST_TIMEOUT_SECONDS=60.0, RETRY_BUDGET_SECONDS=60.0):
            result, _ = await self._run(gh, hang, timeout=0.2)
        self.assertEqual(result, {"success": False, "reason": "timeout"})
        self.assertEqual(len(gh.statuses), 1)
        self.assertEqual(gh.statuses[0][0], "error")
        self.assertIn("timed out", gh.statuses[0][1])


class _Context:
    def __init__(self, remaining_ms: int) -> None:
        self.remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self) -> int:
        return self.remaining_ms


class HandlerTests(unittest.TestCase):
    def test_async_event_runs_pipeline_once_with_watchdog_and_returns(self):
        pipeline = mock.AsyncMock(return_value={"success": False, "reason": "exception"})
        event = dict(PAYLOAD, is_async_exec=True, delivery="d-1")
        with mock.patch.object(main, "run_pr_review_pipeline", pipeline):
            result = main.handler(event, _Context(240_000))
        self.assertEqual(result, {"success": False, "reason": "exception"})
        pipeline.assert_awaited_once()
        self.assertEqual(pipeline.await_args.kwargs["timeout_seconds"], 240 - main.STATUS_RESERVE_SECONDS)

    def test_watchdog_without_lambda_context_is_unbounded(self):
        self.assertIsNone(main._watchdog_seconds(None))


SECRET = "s3cret"


def _webhook_event() -> dict:
    """A signed webhook as the Lambda receives it (HTTP payload format 2.0)."""
    body = json.dumps(PAYLOAD)
    signature = hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": "/webhook",
        "rawQueryString": "",
        "headers": {
            "content-type": "application/json",
            "x-github-event": "pull_request",
            "x-github-delivery": "d-1",
            "x-hub-signature-256": f"sha256={signature}",
        },
        "requestContext": {
            "http": {"method": "POST", "path": "/webhook", "protocol": "HTTP/1.1", "sourceIp": "127.0.0.1"},
        },
        "body": body,
        "isBase64Encoded": False,
    }


class WebhookDispatchTests(unittest.TestCase):
    """Signed webhooks through the real handler, Mangum and route."""

    def setUp(self):
        # IsolatedAsyncioTestCase clears the current loop, which Mangum needs.
        asyncio.set_event_loop(main._loop)
        self.gh = FakeGitHub()
        self.lambda_client = mock.Mock()
        for patcher in (
            mock.patch.dict(os.environ, {"AWS_LAMBDA_FUNCTION_NAME": "fn"}),
            mock.patch.object(main, "get_webhook_secret", return_value=SECRET),
            mock.patch.object(main, "GitHubClient", self.gh),
            mock.patch.object(main, "_lambda_client", self.lambda_client),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _deliver(self, context) -> tuple[int, dict]:
        response = main.handler(_webhook_event(), context)
        return response["statusCode"], json.loads(response["body"])

    def test_queued_delivery_does_not_run_the_pipeline_in_the_request(self):
        pipeline = mock.AsyncMock()
        with mock.patch.object(main, "run_pr_review_pipeline", pipeline):
            status, body = self._deliver(_Context(240_000))
        self.assertEqual((status, body["status"]), (200, "queued"))
        pipeline.assert_not_awaited()
        self.lambda_client.invoke.assert_called_once()
        kwargs = self.lambda_client.invoke.call_args.kwargs
        self.assertEqual((kwargs["FunctionName"], kwargs["InvocationType"]), ("fn", "Event"))
        self.assertEqual(json.loads(kwargs["Payload"]), dict(PAYLOAD, is_async_exec=True, delivery="d-1"))
        self.assertEqual([state for state, _ in self.gh.statuses], ["pending"])

    def test_failed_self_invoke_past_the_deadline_ends_in_error_not_pending(self):
        async def slow(model, request):
            await asyncio.sleep(4)  # well past the watchdog, then succeeds
            return httpx.Response(200, json=OK_BODY)

        self.lambda_client.invoke.side_effect = RuntimeError("throttled")
        factory, calls = _gemini_factory(slow)
        # Nothing but the reserve is left, so the watchdog is at its 1s floor.
        context = _Context(int(main.STATUS_RESERVE_SECONDS * 1000))
        with mock.patch.object(reviewer, "GitHubClient", self.gh), \
                mock.patch.object(reviewer, "GeminiClient", factory), \
                mock.patch.object(reviewer, "get_anthropic_api_key", return_value=None):
            status, body = self._deliver(context)
        self.assertEqual((status, body), (200, {"success": False, "reason": "timeout"}))
        self.assertEqual(calls, ["primary"])
        self.assertEqual(self.gh.reviews, [])
        self.assertEqual([state for state, _ in self.gh.statuses], ["pending", "error"])
        self.assertIn("timed out", self.gh.statuses[-1][1])

    def test_failed_self_invoke_gets_the_time_left_after_the_invoke(self):
        context = _Context(240_000)

        def slow_failure(**kwargs):
            context.remaining_ms = 200_000
            raise RuntimeError("throttled")

        self.lambda_client.invoke.side_effect = slow_failure
        pipeline = mock.AsyncMock(return_value={"success": True})
        with mock.patch.object(main, "run_pr_review_pipeline", pipeline):
            status, _ = self._deliver(context)
        self.assertEqual(status, 200)
        pipeline.assert_awaited_once()
        self.assertEqual(pipeline.await_args.kwargs["timeout_seconds"], 200 - main.STATUS_RESERVE_SECONDS)


class WebhookAuthTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        self.client = TestClient(main.app)

    def test_unsigned_is_async_exec_body_is_rejected_before_pipeline(self):
        # The HTTP route must never run the pipeline for an unsigned request,
        # even one that claims to be our internal async invocation.
        pipeline = mock.AsyncMock()
        with mock.patch.object(main, "get_webhook_secret", return_value="s3cret"), \
                mock.patch.object(main, "run_pr_review_pipeline", pipeline):
            resp = self.client.post(
                "/webhook",
                json=dict(PAYLOAD, is_async_exec=True),
                headers={"X-GitHub-Event": "pull_request"},
            )
        self.assertEqual(resp.status_code, 401)
        pipeline.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
