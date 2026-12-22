"""Orchestrator for the PR review pipeline (Gemini and Claude)."""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, replace

from claude import ClaudeClient, ClaudeUnavailable
from github import GitHubClient
from gemini import (
    GeminiClient,
    GeminiIncomplete,
    GeminiQuotaExhausted,
    GeminiUnavailable,
    describe_error,
)
from review_prompt import STATUS_DESCRIPTION_MAX, clip_status
from ssm_secrets import get_anthropic_api_key

logger = logging.getLogger()

# Which provider reviews first: "gemini" (Claude steps in, if a Claude key is
# configured) or "claude" (Gemini steps in). Any failure of the first one counts.
REVIEW_PROVIDER = os.environ.get("REVIEW_PROVIDER", "gemini").strip().lower()

# Kept for the second provider while the first one runs. Without it Gemini's
# full 135s budget would leave a fallback about 75s of the 220s watchdog, too
# little for a long review. With it the first provider still gets about 110s:
# one full-length 90s Gemini request, and less time sleeping between retries.
FALLBACK_RESERVE_SECONDS = float(os.environ.get("REVIEW_FALLBACK_RESERVE_SECONDS", "100"))

# Kept for posting the finished review to GitHub before the watchdog fires.
POST_RESERVE_SECONDS = 10.0


@dataclass(frozen=True)
class ProviderFailure:
    """Why one provider produced no review."""

    status_description: str
    short_description: str


@dataclass(frozen=True)
class Review:
    markdown: str
    provider: str  # "Gemini" or "Claude"
    model: str | None
    # Set when the preferred provider failed first.
    fallback_from: ProviderFailure | None = None


class AllProvidersUnavailable(RuntimeError):
    """The preferred provider and the fallback both failed."""

    def __init__(self, first: ProviderFailure, second: ProviderFailure) -> None:
        full = f"{first.status_description}; {second.status_description}"
        text = full
        if len(text) > STATUS_DESCRIPTION_MAX:
            text = f"{first.short_description}; {second.short_description}"
        if len(text) > STATUS_DESCRIPTION_MAX:
            # Cut both evenly, so the first can never push the second out.
            half = (STATUS_DESCRIPTION_MAX - len("; ")) // 2
            text = "; ".join(clip_status(f.short_description, half) for f in (first, second))
        self.status_description = text
        super().__init__(full)


async def run_pr_review_pipeline(payload: dict, timeout_seconds: float | None = None) -> dict:
    """Process a pull_request webhook payload and post review to GitHub.

    Wraps the pipeline so the `gemini-pr-review` commit status always resolves.
    The status reports whether a review *completed*, not whether the model
    liked the change — the gate is "an agentic review ran against this commit".

    Never raises: every outcome is a final status plus a normal return. A raise
    from the async self-invocation makes Lambda retry the whole delivery (twice
    by default), which re-posted reviews and re-spent Gemini quota for one
    webhook. Transient Gemini failures are retried *inside* GeminiClient
    (backoff + model fallback, bounded by its deadlines) instead.

    `timeout_seconds` is a watchdog: the Lambda handler passes what is left of
    its own timeout minus a reserve, so a stuck pipeline still ends with an
    `error` status instead of a Lambda kill that leaves the check `pending`.
    """
    repo = payload.get("repository", {}).get("full_name")
    sha = payload.get("pull_request", {}).get("head", {}).get("sha")

    try:
        deadline = None
        if timeout_seconds is not None:
            deadline = asyncio.get_running_loop().time() + timeout_seconds
        result = await asyncio.wait_for(
            _run_pr_review_pipeline(payload, deadline), timeout=timeout_seconds
        )
    except asyncio.TimeoutError:
        logger.error("PR review for %s@%s exceeded its %ss watchdog", repo, sha, timeout_seconds)
        await _report_status(repo, sha, "error", "Review timed out; push a commit or redeliver to retry")
        return {"success": False, "reason": "timeout"}
    except AllProvidersUnavailable as exc:
        logger.error("PR review: no provider available for %s@%s: %s", repo, sha, exc)
        await _report_status(repo, sha, "error", exc.status_description)
        return {"success": False, "reason": "all_providers_unavailable"}
    except GeminiQuotaExhausted as exc:
        # Deliberately NOT re-raised. Lambda retries an async invocation twice,
        # and each retry re-runs every candidate model — against a per-day cap
        # that is 6 more wasted requests and the same red status at the end.
        logger.error("PR review out of Gemini quota for %s@%s: %s", repo, sha, exc)
        await _report_status(repo, sha, "error", exc.status_description)
        return {"success": False, "reason": "quota_exhausted"}
    except GeminiIncomplete as exc:
        # Every candidate answered but none finished the review (issue #15:
        # truncated at MAX_TOKENS, blocked, or unformatted). Posting the
        # fragment under a `success` status would pass the gate on a review
        # that never happened, so nothing is posted and the check goes red.
        logger.error("PR review incomplete for %s@%s: %s", repo, sha, exc)
        await _report_status(repo, sha, "error", exc.status_description)
        return {"success": False, "reason": "gemini_incomplete"}
    except GeminiUnavailable as exc:
        # Every candidate answered 5xx or timed out. Also not re-raised: the
        # attempt already spent up to RETRY_BUDGET + REQUEST_TIMEOUT seconds,
        # and two Lambda retries of that would just triple the bill. Push a
        # new commit (or redeliver the webhook) to try again.
        logger.error("PR review: Gemini unavailable for %s@%s: %s", repo, sha, exc)
        await _report_status(repo, sha, "error", exc.status_description)
        return {"success": False, "reason": "gemini_unavailable"}
    except Exception as exc:
        # Not re-raised either (see docstring): the status already says the
        # review failed, and a Lambda retry would only repeat the work.
        logger.exception("PR review pipeline failed for %s@%s", repo, sha)
        await _report_status(repo, sha, "error", f"Review failed: {type(exc).__name__}")
        return {"success": False, "reason": "exception", "error": type(exc).__name__}

    if result.get("success"):
        await _report_status(repo, sha, "success", _describe(result))
    else:
        await _report_status(
            repo, sha, "error", f"Review did not run: {result.get('reason', 'unknown')}"
        )
    return result


def _describe(result: dict) -> str:
    if result.get("reason") == "empty_diff":
        return "No reviewable changes in this pull request"
    text = f"{result['provider']} review posted"
    if result.get("fallback_reason"):
        text += f" ({result['fallback_reason']})"
    return clip_status(text)


async def _report_status(repo: str | None, sha: str | None, state: str, description: str) -> None:
    if not repo or not sha:
        logger.warning("no repo/sha available; skipping %s status", state)
        return
    try:
        await GitHubClient().post_commit_status(
            repo=repo, sha=sha, state=state, description=description
        )
    except Exception:
        logger.exception("Failed to report %s status for %s@%s", state, repo, sha)


async def _gemini_review(pr: dict, time_budget: float | None) -> Review:
    client = GeminiClient()
    markdown = await client.generate_review(**pr, time_budget=time_budget)
    return Review(markdown, "Gemini", client.used_model)


async def _claude_review(pr: dict, time_budget: float | None) -> Review:
    client = ClaudeClient()
    markdown = await client.generate_review(**pr, time_budget=time_budget)
    return Review(markdown, "Claude", client.used_model)


def _provider_failure(provider: str, exc: Exception) -> ProviderFailure:
    if isinstance(exc, (GeminiUnavailable, ClaudeUnavailable)):
        return ProviderFailure(exc.status_description, exc.short_description)
    # Mostly Gemini's plain errors: a 400/403/404 (revoked key, retired model)
    # or a dropped connection. The clients have not logged a traceback.
    logger.error("%s failed with %s", provider, type(exc).__name__, exc_info=exc)
    text = describe_error(exc) if provider == "Gemini" else f"{provider} failed: {type(exc).__name__}"
    return ProviderFailure(clip_status(text), clip_status(text))


async def _generate_review(pr: dict, deadline: float | None) -> Review:
    """Run the preferred provider, then the other one if it fails in any way.

    A permanent error (revoked key, retired model) falls back too: the review
    still runs, and its header, the status and the log name the error.
    `deadline` is the watchdog's, on the event loop's clock (None: no limit).
    """
    if REVIEW_PROVIDER == "claude":
        first, second = ("Claude", _claude_review), ("Gemini", _gemini_review)
    else:
        if REVIEW_PROVIDER != "gemini":
            logger.warning("Unknown REVIEW_PROVIDER %r; using gemini", REVIEW_PROVIDER)
        if get_anthropic_api_key() is None:
            # Gemini alone: its own errors and its full time budget.
            return await _gemini_review(pr, None)
        first, second = ("Gemini", _gemini_review), ("Claude", _claude_review)

    def budget(reserve: float) -> float | None:
        if deadline is None:
            return None
        return max(deadline - asyncio.get_running_loop().time() - reserve, 0.0)

    first_name, first_review = first
    second_name, second_review = second
    # `except Exception` leaves CancelledError alone: that is the watchdog.
    try:
        return await first_review(pr, budget(POST_RESERVE_SECONDS + FALLBACK_RESERVE_SECONDS))
    except Exception as exc:
        failure = _provider_failure(first_name, exc)
    logger.warning("Falling back to %s: %s", second_name, failure.status_description)
    try:
        review = await second_review(pr, budget(POST_RESERVE_SECONDS))
    except Exception as exc:
        raise AllProvidersUnavailable(failure, _provider_failure(second_name, exc)) from exc
    return replace(review, fallback_from=failure)


def _format_review(review: Review) -> str:
    header = (
        f"## 🤖 {review.provider} Automated Code Review\n\n"
        "> *Reviewed automatically by [Gemini PR Reviewer](https://github.com/kyleswiger/gemini-pr-reviewer)"
        f" using `{review.model}`*\n"
    )
    if review.fallback_from:
        header += f">\n> *Fallback review: {review.fallback_from.status_description}*\n"
    return f"{header}\n{review.markdown}"


async def _run_pr_review_pipeline(payload: dict, deadline: float | None = None) -> dict:
    pr_data = payload.get("pull_request", {})
    repo_data = payload.get("repository", {})

    repo_full_name = repo_data.get("full_name")
    pr_number = pr_data.get("number")
    pr_title = pr_data.get("title", "Untitled PR")
    pr_body = pr_data.get("body", "")
    head_sha = pr_data.get("head", {}).get("sha")

    if not repo_full_name or not pr_number:
        logger.error("Missing repository full_name or PR number in payload")
        return {"success": False, "reason": "invalid_payload"}

    logger.info(
        "Starting PR review pipeline for %s #%d (head_sha=%s)",
        repo_full_name,
        pr_number,
        head_sha,
    )

    gh_client = GitHubClient()

    # Step 1: Fetch PR diff & file list
    diff_content = await gh_client.get_pr_diff(repo_full_name, pr_number)
    files = await gh_client.get_pr_files(repo_full_name, pr_number)

    if not diff_content.strip():
        logger.info("PR %s #%d has empty diff. Skipping review.", repo_full_name, pr_number)
        return {"success": True, "reason": "empty_diff"}

    files_summary_lines = []
    for f in files:
        filename = f.get("filename", "unknown")
        status = f.get("status", "modified")
        additions = f.get("additions", 0)
        deletions = f.get("deletions", 0)
        files_summary_lines.append(f"- `{filename}` ({status}): +{additions} / -{deletions}")

    files_summary = "\n".join(files_summary_lines)

    # Step 2: Generate the review
    review = await _generate_review(
        {
            "pr_title": pr_title,
            "pr_body": pr_body,
            "files_summary": files_summary,
            "diff_content": diff_content,
        },
        deadline,
    )

    # Step 3: Post review comment to GitHub PR
    result = await gh_client.post_pr_review(
        repo=repo_full_name,
        pr_number=pr_number,
        body=_format_review(review),
        commit_sha=head_sha,
        event="COMMENT",
    )

    logger.info(
        "Successfully posted %s review (%s) for %s #%d!",
        review.provider,
        review.model,
        repo_full_name,
        pr_number,
    )
    outcome = {
        "success": True,
        "review_id": result.get("id"),
        "provider": review.provider,
        "model": review.model,
    }
    if review.fallback_from:
        outcome["fallback_reason"] = review.fallback_from.short_description
    return outcome
