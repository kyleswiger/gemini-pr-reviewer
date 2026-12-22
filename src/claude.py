"""Claude API client (first-party Messages API) for PR review generation."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import TYPE_CHECKING, Any

from review_prompt import REQUIRED_REVIEW_MARKER, SYSTEM_PROMPT, build_user_content, clip_status
from ssm_secrets import get_anthropic_api_key

# `anthropic` is imported inside the functions that use it, not here: it takes
# over a second to import even on a fast machine, and this module loads on every
# cold start, including the webhook path that has to answer GitHub within 10s.
if TYPE_CHECKING:
    import anthropic

logger = logging.getLogger()

DEFAULT_MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-6")

# How much the model thinks before and while writing. Thinking is billed as
# output, so this is the main cost and latency control on Opus 5.6, where
# thinking cannot be turned off. (Not CLAUDE_EFFORT: Claude Code exports that
# into its own shells, which would leak into local runs.)
EFFORT = os.environ.get("CLAUDE_REVIEW_EFFORT", "medium")

# Covers thinking plus the review text.
MAX_OUTPUT_TOKENS = int(os.environ.get("CLAUDE_MAX_OUTPUT_TOKENS", "16000"))

# Ceiling for one review, SDK retries included. The reviewer usually passes a
# smaller `time_budget` (what is left of the Lambda's time).
REQUEST_TIMEOUT_SECONDS = float(os.environ.get("CLAUDE_REQUEST_TIMEOUT_SECONDS", "180"))
CONNECT_TIMEOUT_SECONDS = 10.0
MIN_REQUEST_SECONDS = 10.0  # do not start a (billed) request with less time than this

# Lets the API retry a safety refusal on the model Anthropic recommends for it,
# inside the same call. Security-related diffs can trip the classifiers.
REFUSAL_FALLBACK_BETA = "server-side-fallback-2026-07-01"

SHORT_DESCRIPTION_MAX = 80


class ClaudeUnavailable(RuntimeError):
    """Claude produced no postable review. `status_description` says why, in a
    form that fits a commit status."""

    def __init__(self, description: str) -> None:
        self.status_description = clip_status(description)
        self.short_description = clip_status(description, SHORT_DESCRIPTION_MAX)
        super().__init__(self.status_description)


class ClaudeClient:
    def __init__(
        self,
        api_key: str | None = None,
        model: str = DEFAULT_MODEL,
        http_client: Any = None,
    ) -> None:
        self.api_key = api_key or get_anthropic_api_key()
        if not self.api_key:
            raise ClaudeUnavailable("Claude API key not configured")
        self.model = model
        self._http_client = http_client  # tests inject an httpx2 MockTransport client here
        self.used_model: str | None = None  # the model that wrote the review

    async def generate_review(
        self,
        pr_title: str,
        pr_body: str,
        files_summary: str,
        diff_content: str,
        time_budget: float | None = None,
    ) -> str:
        """Return a finished review, or raise ClaudeUnavailable.

        Every failure becomes ClaudeUnavailable, whatever its type. Only
        cancellation (the pipeline's watchdog) passes through.
        """
        cap = REQUEST_TIMEOUT_SECONDS if time_budget is None else min(REQUEST_TIMEOUT_SECONDS, time_budget)
        if cap < MIN_REQUEST_SECONDS:
            raise ClaudeUnavailable("Claude not tried: no time left")
        deadline = asyncio.get_running_loop().time() + cap

        try:
            import anthropic
        except Exception as exc:
            logger.exception("The anthropic package cannot be imported")
            raise ClaudeUnavailable(f"Claude SDK failed to load ({type(exc).__name__})") from exc

        logger.info("Calling Claude API (%s) for PR analysis...", self.model)
        try:
            # The SDK's own timeout is per attempt and it retries, so the whole
            # call is capped here as well.
            async with asyncio.timeout_at(deadline):
                message = await self._request(
                    cap, build_user_content(pr_title, pr_body, files_summary, diff_content)
                )
            review = _extract_review(message, self.model)
            # Not always self.model: names the fallback model when it took over.
            self.used_model = message.model
            return review
        except ClaudeUnavailable:
            raise
        except (TimeoutError, anthropic.APITimeoutError) as exc:
            # Tokens generated before the cut are billed, but no usage arrives.
            logger.error("Claude %s timed out after <=%.0fs; its usage is not logged", self.model, cap)
            raise ClaudeUnavailable(f"Claude timed out on {self.model}") from exc
        except anthropic.AnthropicError as exc:
            description = _describe_error(exc, self.model)
            logger.error(
                "Claude API error on %s: %s (request_id=%s)",
                self.model,
                description,
                getattr(exc, "request_id", None),
            )
            raise ClaudeUnavailable(description) from exc
        except Exception as exc:
            # The SDK lets some malformed responses out as plain exceptions: a
            # 200 without an event stream is an AssertionError, a broken event
            # a JSONDecodeError.
            logger.exception("Claude %s failed with an unexpected %s", self.model, type(exc).__name__)
            raise ClaudeUnavailable(f"Claude failed: {type(exc).__name__}") from exc

    async def _request(self, timeout: float, user_content: str) -> anthropic.types.beta.BetaMessage:
        import anthropic

        async with anthropic.AsyncAnthropic(
            api_key=self.api_key,
            timeout=anthropic.Timeout(timeout, connect=CONNECT_TIMEOUT_SECONDS),
            http_client=self._http_client,
        ) as client:
            # No cache_control: the only stable prefix is SYSTEM_PROMPT, about
            # 500 tokens, which is right at Opus 5.6's 512-token caching minimum.
            async with client.beta.messages.stream(
                model=self.model,
                max_tokens=MAX_OUTPUT_TOKENS,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_content}],
                output_config={"effort": EFFORT},
                fallbacks="default",
                betas=[REFUSAL_FALLBACK_BETA],
            ) as stream:
                message = await stream.get_final_message()
                _log_usage(message, self.model, stream.request_id)
                return message


def _describe_error(exc: anthropic.AnthropicError, model: str) -> str:
    """Map an SDK exception to a commit status description."""
    import anthropic

    # Most specific first: EnforcedSpendLimitReachedError is a RateLimitError,
    # and every status class is an APIStatusError.
    if isinstance(exc, anthropic.AuthenticationError):
        return "Claude API key rejected (401)"
    if isinstance(exc, anthropic.PaymentRequiredError):
        return f"Claude billing problem (402): {_api_message(exc)}"
    if isinstance(exc, anthropic.PermissionDeniedError):
        return f"Claude API access denied (403): {_api_message(exc)}"
    if isinstance(exc, anthropic.NotFoundError):
        return f"Claude model {model} not found or not available to this key (404)"
    if isinstance(exc, anthropic.EnforcedSpendLimitReachedError):
        return "Claude monthly spend cap reached (429)"
    if isinstance(exc, anthropic.RateLimitError):
        return "Claude rate limited (429)"
    if isinstance(exc, anthropic.APIStatusError):
        # Includes 400, which is also how an empty credit balance and a
        # workspace spend limit are reported; they carry no code to branch on,
        # so the API's own sentence is passed through. An error event inside a
        # stream has status 200 and is identified by its type instead.
        label = exc.status_code if exc.status_code >= 400 else exc.type
        return f"Claude error {label}: {_api_message(exc)}"
    if isinstance(exc, anthropic.APIConnectionError):
        return "Claude API unreachable"
    return f"Claude failed: {type(exc).__name__}"


def _api_message(exc: anthropic.APIStatusError) -> str:
    return " ".join(str(exc.api_message or "no details").split())


def _log_usage(message: anthropic.types.beta.BetaMessage, requested_model: str, request_id: str | None) -> None:
    """One JSON line per billed attempt, for measuring credit burn in CloudWatch.

    Top-level `usage` covers only the attempt that answered. When a refusal
    made a second model run, `iterations` lists every attempt.
    """
    for attempt in message.usage.iterations or [message.usage]:
        logger.info(
            json.dumps(
                {
                    "event": "claude_usage",
                    "model": getattr(attempt, "model", None) or message.model,
                    "requested_model": requested_model,
                    "input_tokens": attempt.input_tokens,
                    "output_tokens": attempt.output_tokens,
                    "cache_read_input_tokens": attempt.cache_read_input_tokens or 0,
                    "cache_creation_input_tokens": attempt.cache_creation_input_tokens or 0,
                    "stop_reason": message.stop_reason,
                    "request_id": request_id,
                }
            )
        )


def _extract_review(message: anthropic.types.beta.BetaMessage, model: str) -> str:
    """Return the finished review text, or raise ClaudeUnavailable.

    Same rule as Gemini's (issue #15): never return a fragment. Text blocks are
    joined because a fallback model continues the text the first one started.
    """
    if message.stop_reason == "refusal":
        category = message.stop_details.category if message.stop_details else None
        logger.error("Claude %s declined the review (category=%s)", model, category)
        raise ClaudeUnavailable(f"Claude declined to review this change ({category or 'refusal'})")

    text = "".join(b.text for b in message.content if b.type == "text")
    if message.stop_reason != "end_turn":
        reason = str(message.stop_reason).upper()
    elif not text.strip():
        reason = "EMPTY"
    elif REQUIRED_REVIEW_MARKER not in text.lower():
        reason = "MALFORMED"
    else:
        return text
    logger.error("Claude %s returned an incomplete review (reason=%s chars=%d)", model, reason, len(text))
    raise ClaudeUnavailable(f"Claude review incomplete ({reason}) on {model}")
