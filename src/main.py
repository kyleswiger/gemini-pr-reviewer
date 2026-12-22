"""GitHub webhook receiver for the Gemini PR Reviewer."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os

import boto3
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from mangum import Mangum

from github import GitHubClient
from ssm_secrets import get_webhook_secret
from reviewer import run_pr_review_pipeline

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

_lambda_client = boto3.client("lambda")

# Held back from the Lambda's remaining time when a review starts, so
# the watchdog in run_pr_review_pipeline can still write the `error` status
# before Lambda kills the sandbox (a kill leaves the required check `pending`).
STATUS_RESERVE_SECONDS = 20.0


def verify_signature(payload: bytes, signature_header: str | None, secret: str) -> bool:
    """Constant-time verification of GitHub's X-Hub-Signature-256 header."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    provided = signature_header.split("=", 1)[1]
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, provided)


async def _set_pending_status(payload: dict, delivery: str) -> None:
    """Flip the head commit's gemini-pr-review status to pending."""
    repo = payload.get("repository", {}).get("full_name")
    sha = payload.get("pull_request", {}).get("head", {}).get("sha")
    if not repo or not sha:
        logger.warning("no repo/sha for pending status delivery=%s", delivery)
        return
    try:
        await GitHubClient().post_commit_status(
            repo=repo,
            sha=sha,
            state="pending",
            description="Automated review in progress…",
        )
    except Exception:
        # Includes RuntimeError from an unavailable GitHub token. Never let a
        # status write stop us from acknowledging the webhook.
        logger.exception("Failed to set pending status delivery=%s", delivery)


app = FastAPI(title="Gemini PR Reviewer", version="0.2.0")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhook")
async def webhook(request: Request) -> JSONResponse:
    body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")
    event = request.headers.get("X-GitHub-Event", "unknown")
    delivery = request.headers.get("X-GitHub-Delivery", "unknown")

    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError:
        logger.warning("malformed json delivery=%s", delivery)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="invalid json"
        )

    # Internal async invocations never come through HTTP — `handler` dispatches
    # them before Mangum. An `is_async_exec` body here is just an unsigned
    # request and must clear the HMAC check like any other: this route used to
    # run the pipeline for it *before* the check, letting anyone trigger a
    # review and a `success` status on an arbitrary repo/sha.

    # Validate webhook secret from SSM
    try:
        secret = get_webhook_secret()
    except RuntimeError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="webhook secret unavailable",
        )

    if not verify_signature(body, signature, secret):
        logger.warning("invalid signature event=%s delivery=%s", event, delivery)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid signature"
        )

    action = payload.get("action", "n/a")
    logger.info(
        "received github event=%s action=%s delivery=%s", event, action, delivery
    )

    # Only process pull_request events for relevant actions
    if event == "pull_request" and action in ("opened", "synchronize", "reopened", "edited"):
        # Mark the head commit pending before any work starts. A ruleset that
        # requires `gemini-pr-review` then blocks the merge from this moment
        # until the pipeline reports back — including if the pipeline dies.
        await _set_pending_status(payload, delivery)

        function_name = os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
        if function_name:
            # Asynchronously invoke self to decouple review pipeline from GitHub's 10s timeout
            payload["is_async_exec"] = True
            payload["delivery"] = delivery
            logger.info("Queuing async Lambda invocation function=%s delivery=%s", function_name, delivery)
            try:
                _lambda_client.invoke(
                    FunctionName=function_name,
                    InvocationType="Event",  # Async execution
                    Payload=json.dumps(payload),
                )
                return JSONResponse(
                    status_code=200,
                    content={"received": True, "status": "queued", "event": event, "action": action},
                )
            except Exception:
                logger.exception("Failed to trigger async Lambda invocation")

        # The self-invoke failed, or this is a local run: review inside the
        # request. On Lambda it needs the same watchdog as the async run, or a
        # kill at the Lambda timeout leaves the check `pending`. The caller has
        # usually hung up by then; the commit status is the real answer. Mangum
        # puts the Lambda context in the scope; a local server has none, and
        # nothing there kills the run, so it gets no deadline.
        timeout = _watchdog_seconds(request.scope.get("aws.context"))
        logger.info("Reviewing inside the request delivery=%s watchdog=%ss", delivery, timeout)
        result = await run_pr_review_pipeline(payload, timeout_seconds=timeout)
        return JSONResponse(status_code=200, content=result)

    return JSONResponse(
        status_code=200,
        content={"received": True, "status": "ignored", "event": event, "action": action},
    )


_mangum = Mangum(app, lifespan="off")

# One loop for the container's lifetime, NOT asyncio.run: run() closes its
# loop and clears the thread's current loop on exit, so the next *webhook*
# request served by the same warm container dies inside Mangum's own
# asyncio.get_event_loop() with "There is no current event loop" — a 500 to
# GitHub and a dropped delivery. A persistent loop keeps both entry paths
# happy for the life of the sandbox.
_loop = asyncio.new_event_loop()
asyncio.set_event_loop(_loop)


def handler(event, context):
    """Lambda entrypoint.

    Two event shapes arrive here: API Gateway HTTP events (the webhook), and
    our own async self-invocations, which carry the raw GitHub payload plus
    is_async_exec. Mangum can only route the former — handing it the async
    payload raises "unable to infer a handler" and the review silently never
    runs — so the async shape is dispatched to the pipeline directly.
    """
    if isinstance(event, dict) and event.get("is_async_exec") is True:
        delivery = event.get("delivery", "unknown")
        timeout = _watchdog_seconds(context)
        logger.info(
            "Executing async PR review pipeline delivery=%s watchdog=%ss", delivery, timeout
        )
        # Always returns normally (see run_pr_review_pipeline), so Lambda's
        # async retry never reprocesses this delivery.
        return _loop.run_until_complete(run_pr_review_pipeline(event, timeout_seconds=timeout))
    return _mangum(event, context)


def _watchdog_seconds(context) -> float | None:
    get_remaining = getattr(context, "get_remaining_time_in_millis", None)
    if get_remaining is None:
        return None
    return max(get_remaining() / 1000.0 - STATUS_RESERVE_SECONDS, 1.0)
