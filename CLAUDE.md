# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A GitHub PR review bot: a single AWS Lambda receives `pull_request` webhooks, pulls the PR diff, asks the Gemini API (or the Claude API, see "Two providers") for a review, and posts it back as a PR review comment plus a `gemini-pr-review` commit status. Reviews are deliberately formatted for downstream AI assistants (the `<PR_REVIEW_ACTIONS>` checklist block in `src/review_prompt.py`'s `SYSTEM_PROMPT`).

Phase roadmap lives in `MASTER_PLAN.md`; product intent in `REQUIREMENTS.md`. Phases 1–3 are implemented; Phase 4 (docs polish, public release) is partially done — CI exists, but as Claude-based review rather than lint/type-check.

## Commands

Deployment *is* the build — Terraform hashes `src/**/*.{py,txt}` (`local.src_hash` in `terraform/main.tf`) and re-runs `pip install` + zip whenever source changes. There is no separate build step.

Merges to `main` touching `src/`/`terraform/` deploy via `.github/workflows/deploy.yml` (OIDC role from `terraform/cicd.tf`, gated by the `prod` environment's required reviewer; plan → apply → live `CodeSha256` check → invoke `/healthz` (200) and an unsigned `/webhook` (401)). `drift.yml` plans weekly with a read-only role and fails on a non-empty plan. CI pre-builds `terraform/.build/package` with `.github/actions/build-lambda-package` — keep its `pip install` in sync with `null_resource.lambda_build`. Builds are reproducible so the drift plan stays empty: `src/requirements.txt` is a hashed lock compiled from `src/requirements.in` (recompile with the command in its header; never hand-edit it), installed with `--require-hashes --no-compile` and no `--upgrade`. The deploy role is as powerful as any inline policy it writes to the execution role; the `prod` environment's reviewer is the control. The CI roles cannot change themselves: edits to `cicd.tf` are applied by hand (README "Deploying").

```bash
cd terraform && terraform init -backend-config=backend.hcl && terraform apply   # manual fallback / cicd.tf changes (state in S3)
terraform fmt && terraform validate
aws logs tail /aws/lambda/gemini-pr-reviewer --follow --region us-east-1
```

Secrets are created by hand as SSM `SecureString` parameters under `/gemini-pr-reviewer/` — Terraform never touches their values, only grants read access:

```bash
aws ssm put-parameter --name "/gemini-pr-reviewer/webhook_secret" --type SecureString --value "$(openssl rand -hex 32)" --region us-east-1
# also required: /gemini-pr-reviewer/github_token, /gemini-pr-reviewer/gemini_api_key
# optional: /gemini-pr-reviewer/anthropic_api_key (absent = Claude off)
```

Tests are stdlib `unittest` (no extra deps; `pytest tests` also runs them) under `tests/`, using `httpx.MockTransport` injected via `GeminiClient(transport=...)`, and `httpx2.MockTransport` via `ClaudeClient(http_client=...)` (the `anthropic` SDK is built on `httpx2` and rejects `httpx` objects): `python -m unittest discover -s tests`. There is no linter. `ci.yml` compiles `src/`, resolves `requirements.txt`, runs the tests, and checks Terraform; `deploy.yml`/`drift.yml` are above, `release.yml` is release-please, and the rest are `anthropics/claude-code-action` review jobs. `.venv/` is a local sandbox for importing/poking at `src/` — note it runs Python 3.14 while the Lambda package is built for **3.12** (`--python-version 3.12` in `terraform/lambda.tf`), so it is not a faithful runtime.

For local runs, every secret getter in `src/ssm_secrets.py` falls back to an env var when the SSM read raises `ClientError`: `WEBHOOK_SECRET`, `GITHUB_TOKEN`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`.

## Architecture

```
GitHub ─webhook─▶ Lambda Function URL ─▶ Mangum ─▶ FastAPI /webhook (main.py)
                                                     │  HMAC verify, set pending status
                                                     └─ self-invoke (InvocationType=Event)
                                                          └▶ reviewer.py ─▶ github.py + gemini.py / claude.py
```

- `src/main.py` — webhook entry. Verifies `X-Hub-Signature-256`, sets the commit status to `pending`, then asynchronously self-invokes the same Lambda so GitHub gets a 200 well inside its timeout. `handler = Mangum(app)` is the Lambda entrypoint (`main.handler`).
- `src/reviewer.py` — pipeline orchestration and the *only* place that guarantees the commit status resolves. `run_pr_review_pipeline` wraps `_run_pr_review_pipeline` so every exit path writes `success`/`error`. Also picks the provider and splits the time between them (`_generate_review`).
- `src/github.py` — REST client (PAT/token bearer auth, not GitHub App JWT yet). Diff fetch, files list, review post, commit status.
- `src/gemini.py` — direct HTTP call to `generativelanguage.googleapis.com` (no SDK), with model fallback and retries.
- `src/claude.py` — Claude Messages API through the `anthropic` SDK, streamed. `generate_review` turns every failure, a failed SDK import included, into `ClaudeUnavailable`; only cancellation passes through. `anthropic` is imported lazily because it costs over a second and the webhook path does not need it; `/healthz` therefore does not prove that it imports, the unit tests do. `test_webhook_entrypoint_does_not_import_anthropic` guards this.
- `src/review_prompt.py` — system prompt, 80k-char diff truncation and the required-heading marker, shared by both providers.
- `src/ssm_secrets.py` — SSM reads cached per execution environment in a module-level dict; cache survives warm invocations, so a rotated secret needs a cold start.
- `terraform/` — one Lambda, one public Function URL (`authorization_type = "NONE"`), IAM role with scoped SSM read + KMS decrypt-via-SSM + self-invoke, explicit log group. `cicd.tf` adds the GitHub Actions deploy and drift roles.

### Invariants worth knowing

- **The Function URL is unauthenticated at the edge.** All auth is the constant-time HMAC compare in `verify_signature`. Any change that lets a request reach the pipeline before that check is a security regression.
- **`COMMIT_STATUS_CONTEXT = "gemini-pr-review"`** (`src/github.py`) is the string branch rulesets reference. Renaming it orphans the required check everywhere it's configured.
- **Status writes fail open, the gate fails closed.** `post_commit_status` swallows its own errors so a status write never aborts a review; the consequence is a check stuck on `pending`, which blocks the merge.
- Lambda timeout is 240s; Gemini's request timeout (`GEMINI_REQUEST_TIMEOUT_SECONDS`) is 90s and its retry budget (`GEMINI_RETRY_BUDGET_SECONDS`) 45s, plus `STATUS_RESERVE_SECONDS` (20s, `main.py`) held back for the watchdog's final status. `test_default_budget_fits_lambda_timeout` checks the sum against the Terraform default. The Lambda timeout must stay above the sum, or a retry that honors Google's `retryDelay` gets killed mid-sleep. `generate_review` enforces the sum across *all* candidate models: retry sleeps must end before `deadline` (start + retry budget), every request is wall-clock capped (`asyncio.wait_for`, since httpx's timeout is per read) to end by `hard_deadline` (`deadline` + client timeout), and a fallback model is not started with less than `MIN_REQUEST_SECONDS` left.
- **Two providers.** `REVIEW_PROVIDER` (`gemini` default, or `claude`) goes first; the other runs when the first fails with any exception, including permanent ones (Gemini 400/403/404 from a revoked key or retired model) and dropped connections; the review header, status and log keep the first one's reason. Gemini first without a Claude key in SSM is Gemini alone: its full budget, and its own exceptions and statuses. With both in play, the first provider's `time_budget` is what remains of the watchdog minus `FALLBACK_RESERVE_SECONDS` (100s) and `POST_RESERVE_SECONDS` (10s). A shorter Gemini budget comes out of its retry sleeps, not its 90s request; `test_default_budget_fits_lambda_timeout` covers this too. `describe_error` in `gemini.py` leaves out Google's error message on purpose: the text goes into PR comments, and some of those messages quote the API key.
- **Claude requests:** `claude-opus-5-6` answers 400 to `temperature`/`top_p`/`top_k`, a `thinking` setting other than adaptive, prefill and forced `tool_choice`; depth is `output_config.effort`. `fallbacks: "default"` lets the API retry a safety refusal on another model within the call, so the model that answered can differ from `CLAUDE_MODEL` (the review and the `claude_usage` log line name the real one). The SDK does the retries; do not add a loop.
- **Free-tier Gemini quota is metered per model id, so the model id *is* the quota bucket.** `GEMINI_MODEL` must be a pinned id, never a `-latest` alias (Terraform validates this): `gemini-flash-latest` silently re-pointed to `gemini-3.6-flash`, whose free tier is 20 requests/**day**, and every review past the 20th of a day failed the required check with `Review failed: HTTPStatusError`. `GEMINI_FALLBACK_MODELS` is tried in order once the primary is out of quota (429), unavailable (5xx after retries), or timed out — each id is an independent quota bucket. When all fail, the commit status names the kind and models (`Gemini unavailable (503) on X, Y`, `Gemini timed out on X, Y`).
- **One delivery, one run.** `run_pr_review_pipeline` never raises: every outcome is a final status plus a normal return, and `aws_lambda_function_event_invoke_config` sets async retries to 0. A raise used to make Lambda retry the self-invocation twice (duplicate reviews, 3× Gemini quota). Transient Gemini failures are retried inside `GeminiClient` instead.
- **No `success` over an unfinished review (issue #15).** `_extract_review` joins non-thought text parts and rejects anything without `finishReason: STOP`, empty text, or no "Executive Summary" heading; that model falls through to the next, and if all are incomplete the status is `error` (`Gemini review incomplete (MAX_TOKENS) on X, Y`).

### Async self-invoke path

`main.py` self-invokes with the parsed GitHub payload plus `is_async_exec`. Mangum cannot route that shape, so `handler()` dispatches it straight to the pipeline before Mangum. The FastAPI route never honours `is_async_exec`: an HTTP body carrying it is an unsigned request like any other and must pass the HMAC check (`test_unsigned_is_async_exec_body_is_rejected_before_pipeline`).

If the self-invoke raises, the route reviews inside the request, under the same watchdog (`_watchdog_seconds`, measured after the failed invoke, from the Lambda context Mangum puts in `request.scope["aws.context"]`). GitHub stops waiting after 10s, so such a delivery usually shows as failed even when the review completes; the commit status is the result.
