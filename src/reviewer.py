"""Orchestrator for the Gemini PR review pipeline."""
from __future__ import annotations

import asyncio
import logging
from github import GitHubClient
from gemini import GeminiClient, GeminiIncomplete, GeminiQuotaExhausted, GeminiUnavailable

logger = logging.getLogger()


async def run_pr_review_pipeline(payload: dict, timeout_seconds: float | None = None) -> dict:
    """Process a pull_request webhook payload and post review to GitHub.

    Wraps the pipeline so the `gemini-pr-review` commit status always resolves.
    The status reports whether a review *completed*, not whether Gemini liked
    the change — the gate is "an agentic review ran against this commit".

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
        result = await asyncio.wait_for(_run_pr_review_pipeline(payload), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        logger.error("PR review for %s@%s exceeded its %ss watchdog", repo, sha, timeout_seconds)
        await _report_status(repo, sha, "error", "Review timed out; push a commit or redeliver to retry")
        return {"success": False, "reason": "timeout"}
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
    return "Gemini review posted"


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


async def _run_pr_review_pipeline(payload: dict) -> dict:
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
    gemini_client = GeminiClient()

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

    # Step 2: Generate review with Gemini
    review_markdown = await gemini_client.generate_review(
        pr_title=pr_title,
        pr_body=pr_body,
        files_summary=files_summary,
        diff_content=diff_content,
    )

    # Step 3: Post review comment to GitHub PR
    header = (
        "## 🤖 Gemini Automated Code Review\n\n"
        "> *Reviewed automatically by [Gemini PR Reviewer](https://github.com/kyleswiger/gemini-pr-reviewer)*\n\n"
    )
    full_body = header + review_markdown

    result = await gh_client.post_pr_review(
        repo=repo_full_name,
        pr_number=pr_number,
        body=full_body,
        commit_sha=head_sha,
        event="COMMENT",
    )

    logger.info("Successfully posted review for %s #%d!", repo_full_name, pr_number)
    return {"success": True, "review_id": result.get("id")}
