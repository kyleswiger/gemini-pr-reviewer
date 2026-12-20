"""Gemini API client for PR code analysis and review generation."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import httpx
from ssm_secrets import get_gemini_api_key

logger = logging.getLogger()

GEMINI_API_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# Pinned id, never a `-latest` alias. Free-tier quota is metered *per model*,
# so the id we send is the quota bucket. `gemini-flash-latest` silently
# re-pointed to gemini-3.6-flash, whose free tier is 20 requests/**day**, and
# every review after the 20th of the day failed the required check outright.
DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")

# Tried in order once the primary model's quota is spent. Each id is its own
# free-tier bucket, so exhausting one still leaves a review path open.
FALLBACK_MODELS = [
    m.strip()
    for m in os.environ.get(
        "GEMINI_FALLBACK_MODELS", "gemini-3.5-flash-lite,gemini-3.1-flash-lite"
    ).split(",")
    if m.strip()
]

# Total wall-clock we will spend sleeping between retries. Must stay well
# under the Lambda timeout — see the timeout invariant in CLAUDE.md.
RETRY_BUDGET_SECONDS = float(os.environ.get("GEMINI_RETRY_BUDGET_SECONDS", "45"))
# generateContent is not streamed: nothing arrives until the whole review is
# written, so httpx's *read* timeout is really a cap on generation time. At 45s
# a thinking model on a large diff routinely hit ReadTimeout after Google had
# already done the work; 90s fits observed generation times. Worst case for all
# Gemini work is RETRY_BUDGET + REQUEST_TIMEOUT = 135s, well inside the 240s
# Lambda timeout (terraform/variables.tf) — see the invariant in CLAUDE.md.
REQUEST_TIMEOUT_SECONDS = float(os.environ.get("GEMINI_REQUEST_TIMEOUT_SECONDS", "90"))
CONNECT_TIMEOUT_SECONDS = 10.0
MAX_ATTEMPTS_PER_MODEL = 4

# Thinking tokens count against maxOutputTokens. At 4096 a long think left too
# little room for the review itself and the answer came back cut off
# (finishReason MAX_TOKENS) — the fragment reviews of issue #15.
MAX_OUTPUT_TOKENS = int(os.environ.get("GEMINI_MAX_OUTPUT_TOKENS", "8192"))

# SYSTEM_PROMPT requires this heading. A response without it is not the
# formatted review (a fragment, or reasoning text), whatever finishReason says.
REQUIRED_REVIEW_MARKER = "executive summary"

_DURATION_RE = re.compile(r"^([0-9.]+)s$")


# A new request is not started with less than this much wall-clock left
# before the hard deadline — it could not plausibly finish, and starting it
# only turns "no review" into "no review, later".
MIN_REQUEST_SECONDS = 10.0

STATUS_DESCRIPTION_MAX = 140  # GitHub truncates commit status descriptions here


class _ModelUnavailable(Exception):
    """One model cannot serve this request; the caller may try the next one.

    `kind` is "quota" (429), "unavailable" (5xx, `status` holds the code),
    "timeout" (transport timeout, or our own wall-clock cap on the request) or
    "incomplete" (200, but not a finished review: `reason` holds the
    finishReason, block reason, or EMPTY/MALFORMED).
    """

    def __init__(
        self,
        model: str,
        kind: str,
        status: int | None = None,
        retry_after: float | None = None,
        daily: bool = False,
        reason: str | None = None,
    ) -> None:
        self.model = model
        self.kind = kind
        self.status = status
        self.retry_after = retry_after
        self.daily = daily
        self.reason = reason
        super().__init__(f"{model} {self.label}")

    @property
    def label(self) -> str:
        if self.kind == "quota":
            return "quota"
        if self.kind == "timeout":
            return "timeout"
        if self.kind == "incomplete":
            return f"incomplete ({self.reason})"
        return str(self.status)


class GeminiUnavailable(RuntimeError):
    """Every candidate model failed with a fall-through error (429/5xx/timeout).

    Carries `status_description` so the commit status says *why* — the failure
    kind and the models — instead of the useless `Review failed: <ExcClass>`.
    """

    def __init__(self, failures: list[_ModelUnavailable], skipped: list[str] | None = None) -> None:
        self.failures = failures
        self.skipped = skipped or []
        self.status_description = _describe_failures(failures, self.skipped)
        super().__init__(self.status_description)


class GeminiQuotaExhausted(GeminiUnavailable):
    """Every candidate model answered 429 RESOURCE_EXHAUSTED."""


class GeminiIncomplete(GeminiUnavailable):
    """Every candidate answered, but none returned a finished review
    (truncated, blocked, empty, or missing the required format)."""


def _describe_failures(failures: list[_ModelUnavailable], skipped: list[str]) -> str:
    models = ", ".join(f.model for f in failures) or "none"
    kinds = {f.kind for f in failures}
    if kinds == {"quota"}:
        waits = [f.retry_after for f in failures if f.retry_after]
        hint = f"; retry in ~{int(min(waits))}s" if waits else ""
        text = f"Gemini quota exhausted ({models}){hint}"
    elif kinds == {"unavailable"}:
        codes = "/".join(dict.fromkeys(str(f.status) for f in failures))
        text = f"Gemini unavailable ({codes}) on {models}"
    elif kinds == {"timeout"}:
        text = f"Gemini timed out on {models}"
    elif kinds == {"incomplete"}:
        reasons = "/".join(dict.fromkeys(str(f.reason) for f in failures))
        text = f"Gemini review incomplete ({reasons}) on {models}"
    else:
        text = "Gemini failed: " + ", ".join(f"{f.model} {f.label}" for f in failures)
    if skipped:
        text += f"; no time left for {', '.join(skipped)}"
    if len(text) > STATUS_DESCRIPTION_MAX:
        text = text[: STATUS_DESCRIPTION_MAX - 1] + "\u2026"
    return text


def _error_details(body: dict) -> list[dict]:
    return body.get("error", {}).get("details") or []


def _retry_delay(body: dict) -> float | None:
    """Google's own RetryInfo hint, in seconds.

    Blind exponential backoff is useless against this API: it answers a
    per-minute 429 with `retryDelay: 32s` while 2s/4s/8s never clears the
    window, so all four attempts burn quota and fail together.
    """
    for detail in _error_details(body):
        if str(detail.get("@type", "")).endswith("RetryInfo"):
            match = _DURATION_RE.match(str(detail.get("retryDelay", "")))
            if match:
                return float(match.group(1))
    return None


def _quota_ids(body: dict) -> list[str]:
    ids = []
    for detail in _error_details(body):
        if str(detail.get("@type", "")).endswith("QuotaFailure"):
            for violation in detail.get("violations") or []:
                ids.append(str(violation.get("quotaId", "")))
    return ids


def _is_daily_quota(body: dict) -> bool:
    """True for a per-day cap, which no amount of waiting inside one Lambda
    invocation will clear — the only useful move is a different model."""
    return any("PerDay" in quota_id for quota_id in _quota_ids(body))


def _json_or_empty(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


SYSTEM_PROMPT = """You are Gemini PR Reviewer, an expert AI staff software engineer and code reviewer.
Your mission is to perform a thorough, constructive, and highly actionable code review for a GitHub Pull Request.

Target Audience for Review:
The developer and AI coding assistants (e.g. Cursor, Claude, Antigravity). Your review must provide clear explanations AND structured, copy-pasteable instructions for an AI assistant to apply all recommended changes automatically.

Review Criteria:
1. Correctness & Logic: Check for subtle bugs, race conditions, edge-case failures, unhandled exceptions.
2. Architecture & Design: Clean abstractions, proper error handling, alignment with project patterns.
3. Security & Data Protection: No hardcoded secrets, input sanitization, OWASP top 10 compliance.
4. Performance & Efficiency: Unnecessary DB queries, allocations, blocking I/O on async loops.

Formatting Requirements for Your Response:
Structure your response in Markdown with these exact sections:

### 📌 Executive Summary
A concise 2-3 sentence overview of the pull request changes, overall risk assessment, and key strengths.

### 🔍 Key Findings & Assessment
Categorize findings by severity:
- 🔴 **Critical / Blockers** (Bugs, security risks, breaking changes)
- 🟡 **Improvements & Suggestions** (Refactoring, edge cases, performance)
- 🟢 **Positives** (Well-written code, good patterns)

### 📝 Detailed File-by-File Review
For each modified file where changes are suggested, explain the context, the issue, and show proposed edits with standard diff syntax (`diff`) or code blocks.

### 🤖 AI Assistant Copy-Paste Directive
Include a dedicated section formatted as a blockquote / checklist that a developer can copy-paste directly into Cursor / Claude / Antigravity to automatically execute all approved modifications.
Example format:
```markdown
<PR_REVIEW_ACTIONS>
- [ ] Task 1: Fix edge case in `path/to/file.py` line XX. Replace function Y with Z.
- [ ] Task 2: Refactor DB query in `path/to/db.py` to use parameterized queries.
</PR_REVIEW_ACTIONS>
```
"""


class GeminiClient:
    def __init__(
        self,
        api_key: str | None = None,
        model: str = DEFAULT_MODEL,
        fallback_models: list[str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_key = api_key or get_gemini_api_key()
        self.model = model
        self.fallback_models = FALLBACK_MODELS if fallback_models is None else fallback_models
        self._transport = transport  # tests inject httpx.MockTransport here

    async def generate_review(
        self,
        pr_title: str,
        pr_body: str,
        files_summary: str,
        diff_content: str,
    ) -> str:
        """Call Gemini API to generate a code review for a PR diff."""
        # Truncate diff if extremely large to fit token context comfortably
        max_diff_len = 80_000
        truncated_diff = diff_content[:max_diff_len]
        if len(diff_content) > max_diff_len:
            truncated_diff += f"\n\n... [Diff truncated at {max_diff_len} chars out of {len(diff_content)} total chars]"

        user_content = f"""
## Pull Request Details
**Title:** {pr_title}
**Description:**
{pr_body or 'No description provided.'}

## Changed Files Summary
{files_summary}

## Unified Diff
```diff
{truncated_diff}
```
"""

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": SYSTEM_PROMPT},
                        {"text": user_content},
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": MAX_OUTPUT_TOKENS,
            },
        }

        candidates = [self.model] + [m for m in self.fallback_models if m != self.model]
        failures: list[_ModelUnavailable] = []
        skipped: list[str] = []

        loop = asyncio.get_running_loop()
        # Timeout invariant (CLAUDE.md): Lambda timeout > client timeout + retry
        # budget. `deadline` bounds retry sleeps, as before; `hard_deadline`
        # bounds every request, so all Gemini work — across every candidate —
        # ends within RETRY_BUDGET_SECONDS + REQUEST_TIMEOUT_SECONDS.
        deadline = loop.time() + RETRY_BUDGET_SECONDS
        hard_deadline = deadline + REQUEST_TIMEOUT_SECONDS

        timeout = httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS)
        async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
            for i, model in enumerate(candidates):
                if hard_deadline - loop.time() < MIN_REQUEST_SECONDS:
                    skipped = candidates[i:]
                    logger.warning(
                        "Gemini time budget spent; not trying %s", ", ".join(skipped)
                    )
                    break
                logger.info("Calling Gemini API (%s) for PR analysis...", model)
                try:
                    return await self._generate(
                        client, model, payload, deadline, hard_deadline
                    )
                except _ModelUnavailable as exc:
                    failures.append(exc)
                    logger.warning(
                        "Gemini %s unavailable (%s, daily=%s, retry_after=%ss)%s",
                        exc.model,
                        exc.label,
                        exc.daily,
                        exc.retry_after,
                        "; falling back to next model" if model != candidates[-1] else "",
                    )

        if failures and all(f.kind == "quota" for f in failures):
            raise GeminiQuotaExhausted(failures, skipped)
        if failures and all(f.kind == "incomplete" for f in failures):
            raise GeminiIncomplete(failures, skipped)
        raise GeminiUnavailable(failures, skipped)

    async def _generate(
        self,
        client: httpx.AsyncClient,
        model: str,
        payload: dict,
        deadline: float,
        hard_deadline: float,
    ) -> str:
        """One model's request + retry loop.

        Raises _ModelUnavailable on 429, on 5xx once retries run out, on any
        timeout, and on a 200 that is not a finished review — each means "this
        model can't serve us now, try the next". An incomplete answer is not
        retried on the same model: at temperature 0.2 it would most likely be
        cut off the same way, and it already spent a full generation.
        """
        # The key travels in a header, never the URL: httpx logs every request
        # URL at INFO, so a ?key= query string ends up in CloudWatch verbatim.
        url = GEMINI_API_ENDPOINT.format(model=model)

        loop = asyncio.get_running_loop()
        for attempt in range(1, MAX_ATTEMPTS_PER_MODEL + 1):
            # httpx's timeout is per phase (connect, each read), not per request,
            # so a slow trickle could outlive it; cap the whole request here.
            cap = min(REQUEST_TIMEOUT_SECONDS, hard_deadline - loop.time())
            try:
                resp = await asyncio.wait_for(
                    client.post(url, json=payload, headers={"x-goog-api-key": self.api_key}),
                    timeout=cap,
                )
            except (httpx.TimeoutException, asyncio.TimeoutError) as exc:
                # A timeout already spent up to a full request budget; retrying
                # the same model would spend another. Move on.
                logger.error(
                    "Gemini %s timed out after <=%.1fs (attempt %d/%d): %s",
                    model,
                    cap,
                    attempt,
                    MAX_ATTEMPTS_PER_MODEL,
                    type(exc).__name__,
                )
                raise _ModelUnavailable(model, "timeout") from exc
            if resp.status_code == 200:
                return _extract_review(_json_or_empty(resp), model)

            # 429/5xx are routine for generativelanguage.googleapis.com under
            # load (observed: 503 UNAVAILABLE failing a review outright, which
            # left a required gemini-pr-review check stuck red on a transient).
            # Anything else 4xx is a real request problem — no retry.
            body = _json_or_empty(resp)
            retryable = resp.status_code == 429 or resp.status_code >= 500
            hinted = _retry_delay(body)
            daily = resp.status_code == 429 and _is_daily_quota(body)
            delay = hinted if hinted is not None else 2 ** attempt
            remaining = deadline - asyncio.get_running_loop().time()
            # A per-day cap cannot clear inside this invocation, and a wait we
            # cannot afford is not a wait — either way, stop burning quota on
            # this model and let the caller try the next one.
            out_of_road = daily or delay > remaining or attempt == MAX_ATTEMPTS_PER_MODEL

            logger.error(
                "Gemini API error %d on %s (attempt %d/%d%s): %s",
                resp.status_code,
                model,
                attempt,
                MAX_ATTEMPTS_PER_MODEL,
                ", giving up" if out_of_road or not retryable else f", retrying in {delay:.0f}s",
                str(body.get("error", {}).get("message", resp.text))[:300],
            )

            if resp.status_code == 429 and out_of_road:
                raise _ModelUnavailable(model, "quota", 429, hinted, daily)
            if resp.status_code >= 500 and out_of_road:
                raise _ModelUnavailable(model, "unavailable", resp.status_code, hinted)
            if not retryable:
                resp.raise_for_status()
            await asyncio.sleep(delay)

        raise RuntimeError("unreachable: retry loop exited without a verdict")


def _extract_review(data: dict, model: str) -> str:
    """Return the finished review text, or raise _ModelUnavailable("incomplete").

    Never returns a fragment (issue #15): the text of every non-thought part is
    joined, and the result is rejected unless the candidate finished normally
    (finishReason STOP, when the API reports one), is non-empty, and carries
    the Executive Summary heading SYSTEM_PROMPT requires.
    """
    candidates = data.get("candidates") or []
    if not candidates:
        block = (data.get("promptFeedback") or {}).get("blockReason")
        logger.error("Gemini %s returned no candidates (blockReason=%s)", model, block)
        raise _ModelUnavailable(model, "incomplete", reason=block or "NO_CANDIDATES")

    candidate = candidates[0] if isinstance(candidates[0], dict) else {}
    finish = candidate.get("finishReason")
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(
        str(p.get("text", ""))
        for p in parts
        if isinstance(p, dict) and not p.get("thought")
    )

    reason = None
    if finish is not None and finish != "STOP":
        reason = str(finish)
    elif not text.strip():
        reason = "EMPTY"
    elif REQUIRED_REVIEW_MARKER not in text.lower():
        reason = "MALFORMED"
    if reason:
        logger.error(
            "Gemini %s returned an incomplete review (reason=%s finishReason=%s chars=%d)",
            model,
            reason,
            finish,
            len(text),
        )
        raise _ModelUnavailable(model, "incomplete", reason=reason)
    return text
