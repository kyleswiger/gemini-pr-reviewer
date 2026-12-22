# Gemini PR Reviewer

A blazing-fast, secure, and cost-effective GitHub PR Review automation tool powered by Google's Gemini API and AWS Serverless infrastructure.

## Why this tool?
Current solutions like Gemini Code Assist can be slow or rely on older model versions. This tool is built to use your own Google AI Pro API grants to access the latest models (like Gemini 1.5 Pro). Furthermore, it is designed with a **bi-directional AI workflow** in mind: it structures its feedback so that local AI assistants like Cursor and Claude can easily ingest the review comments and automatically apply the suggested fixes.

## Features
*   **Latest Gemini Models:** Bring your own API key to utilize the bleeding-edge Google AI models.
*   **Claude as a second provider (optional):** With a Claude API key, a Gemini quota error or outage falls back to Claude instead of failing the check. Claude can also be the primary reviewer.
*   **Cursor/Claude Optimized:** Reviews are formatted specifically to be easily parsed and applied by your local AI IDE.
*   **Serverless & Cheap:** Runs on AWS Lambda. You only pay for the milliseconds it takes to run, leveraging AWS's generous free tier. No persistent servers required.
*   **Secure:** Built for public release. Secrets are fetched securely at runtime via AWS SSM or Secrets Manager. Webhook payloads are strictly verified.

## Architecture (Phase 1)

```
GitHub ──webhook──▶ Lambda Function URL ──▶ FastAPI (Mangum) ──▶ SSM Parameter Store
                                             │
                                             └─▶ CloudWatch Logs
```

- **Compute:** single AWS Lambda (Python 3.12) fronted by a public Function URL — no API Gateway, no VPC, sub-100ms cold starts on warm invocations.
- **Auth:** Function URL is unauthenticated at the edge; GitHub's `X-Hub-Signature-256` HMAC is verified in-app (constant-time compare) against a secret pulled from SSM.
- **Secrets:** all secrets live in SSM SecureString parameters under `/gemini-pr-reviewer/*`. Nothing sensitive is stored in this repo or in Terraform state beyond the ARN.
- **Observability:** structured logs → CloudWatch (14-day retention by default).

## Repository Layout

```
src/              Lambda source (FastAPI + Mangum)
  main.py         POST /webhook handler + signature verification
  reviewer.py     pipeline: fetch diff, pick a provider, post review + status
  gemini.py       Gemini client (model fallback, retries)
  claude.py       Claude client (anthropic SDK)
  review_prompt.py instructions both providers share
  ssm_secrets.py  SSM reads
  github.py       GitHub REST client
  requirements.in  direct dependencies
  requirements.txt pinned + hashed lock (uv pip compile)
terraform/        IaC for the Lambda, IAM, Function URL, log group
  main.tf
  variables.tf
  lambda.tf
  outputs.tf
  cicd.tf         GitHub Actions OIDC roles (deploy + drift check); applied by hand
.github/workflows/
  deploy.yml      merge to main -> plan -> apply -> verify (prod environment gate)
  drift.yml       weekly read-only plan; fails when live != main
```

## Prerequisites

- Terraform `>= 1.5`
- AWS credentials with permission to create IAM roles, Lambda functions, and CloudWatch log groups (e.g. `export AWS_PROFILE=...`)
- Python 3.12 + `pip` on the PATH (Terraform shells out to `pip` to build the deployment package)
- A GitHub App or repository webhook secret (a long random string — you'll create it below)

## Deployment

### 1. Create the SSM secret

Create the webhook secret as a `SecureString` under the project prefix. This is the one thing you must do by hand — it intentionally stays out of Terraform so the secret never lands in state.

```bash
aws ssm put-parameter \
  --name "/gemini-pr-reviewer/webhook_secret" \
  --type SecureString \
  --value "$(openssl rand -hex 32)" \
  --region us-east-1
```

Keep the generated value — you'll paste the same string into GitHub when registering the webhook.

### 2. Deploy the Lambda

State lives in S3 (`terraform/backend.hcl`: bucket `kyleswiger-tfstate-495407107865`, key `gemini-pr-reviewer/terraform.tfstate`, DynamoDB lock table `terraform-locks`). See [Deploying](#deploying) for the CI pipeline and its one-time bootstrap (which includes the migration from local state).

```bash
cd terraform
terraform init -backend-config=backend.hcl
terraform plan
terraform apply
```

On apply, Terraform will:
1. `pip install` the Lambda dependencies into `terraform/.build/package/` (Linux wheels pinned to the Lambda architecture).
2. Zip the package + `src/*.py` into `terraform/.build/lambda.zip`.
3. Create the IAM role, scoped SSM read policy, CloudWatch log group, Lambda function, and public Function URL.

The outputs include `webhook_url` (sensitive: `terraform output -raw webhook_url`). The GitHub webhook target is that URL with `webhook` appended:

```
https://<id>.lambda-url.<region>.on.aws/webhook
```

### 3. Register the webhook in GitHub

In the GitHub App (or repo) settings:

- **Payload URL:** `<webhook_url>webhook`
- **Content type:** `application/json`
- **Secret:** the value you put into SSM above
- **Events:** at minimum, `Pull requests`

### 4. Verify

Send a test delivery from GitHub and tail the logs:

```bash
aws logs tail /aws/lambda/gemini-pr-reviewer --follow --region us-east-1
```

Expected: `received github event=pull_request action=opened delivery=<uuid>` and GitHub showing a 200 response within a few hundred ms.

### 5. Add Claude (optional)

Create an API key in the [Claude Console](https://platform.claude.com/) organization that holds your credits (for a Max plan: the organization linked under claude.ai Settings > Billing > API credits). Use a dedicated workspace with a monthly spend limit, so the reviewer cannot use up the balance other projects share. Then store the key:

```bash
aws ssm put-parameter \
  --name /gemini-pr-reviewer/anthropic_api_key \
  --type SecureString \
  --value "<key>" \
  --region us-east-1
```

That is the on switch; no deploy is needed once this code is live. Delete the parameter to turn Claude off (warm Lambdas keep a cached key until they recycle). See [Review providers](#review-providers).

## Deploying

Every merge to `main` that touches `src/`, `terraform/` or the deploy workflow is deployed by [`deploy.yml`](.github/workflows/deploy.yml): unit tests, build, `terraform plan`, `terraform apply` of that saved plan, then two checks:

- **Right bytes:** the live function's `CodeSha256` equals the package CI just built, and `LastModified` is from this run when the plan touched the function.
- **Actually runs:** the job invokes the function with `GET /healthz` (must return 200: the package imports and routes) and an unsigned `POST /webhook` (must return 401: the webhook secret loads from SSM, where a failed read would be 500, and the HMAC gate rejects unsigned bodies). Neither calls GitHub or Gemini. A broken import surfaces as `FunctionError` and fails the run.

The job runs in the `prod` GitHub Environment. Its required reviewer has to approve each run (Actions tab, or the e-mail GitHub sends) before GitHub mints the OIDC token that the deploy role trusts, and only `main` may deploy to it. [`drift.yml`](.github/workflows/drift.yml) plans `main` against the live stack every Monday with a read-only role and fails when the plan is not empty, so a merge that never went live shows up within a week.

Both roles are defined in [`terraform/cicd.tf`](terraform/cicd.tf) and **cannot modify themselves**: a change to `cicd.tf` fails the CI apply with AccessDenied and is applied by hand. The deploy role can rewrite the execution role's inline policy and ship code that runs as it, so it is as powerful as any policy a deploy writes; the `prod` reviewer and the main-only branch rule are the control.

`webhook_url`, `lambda_role_arn` and the CI role ARNs are sensitive outputs (Actions logs are public); read them with `terraform output -raw <name>`.

### One-time bootstrap (owner)

Run in this order. The environments come first, so that when the roles appear there is no moment where a run could name `environment: prod` and get an unprotected, auto-created environment.

**1. Environments** (needs only `gh`):

```bash
REPO=kyleswiger/gemini-pr-reviewer
ME=$(gh api user -q .id)

# prod: you approve every deploy; only main may deploy
gh api -X PUT "repos/$REPO/environments/prod" --input - <<JSON
{"reviewers":[{"type":"User","id":$ME}],
 "deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}
JSON
gh api -X POST "repos/$REPO/environments/prod/deployment-branch-policies" -f name=main -f type=branch

# drift: no reviewers (read-only, weekly); only main
gh api -X PUT "repos/$REPO/environments/drift" --input - <<JSON
{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}
JSON
gh api -X POST "repos/$REPO/environments/drift/deployment-branch-policies" -f name=main -f type=branch
```

**2. Move state to S3 and apply.** State still lives only in `terraform/terraform.tfstate` on the machine that first applied; run this **from that checkout**, with AWS credentials that can create IAM roles:

```bash
git -C ~/gemini-pr-reviewer pull --ff-only
cd ~/gemini-pr-reviewer/terraform
terraform init -backend-config=backend.hcl -migrate-state   # answer "yes" to copy local state to S3
terraform plan -out=tfplan
#   expect: null_resource.lambda_build replaced, aws_lambda_function.webhook updated in place,
#   aws_lambda_function_event_invoke_config.webhook created (first apply after the 2026-12 reliability fix),
#   the two CI roles and their three inline policies created. No creates of other existing resources.
terraform apply tfplan
mv terraform.tfstate terraform.tfstate.pre-s3 && mv terraform.tfstate.backup terraform.tfstate.backup.pre-s3
```

Keep the `.pre-s3` copies until a CI deploy has succeeded against the S3 state.

**3. Wire CI and run it:**

```bash
REPO=kyleswiger/gemini-pr-reviewer
gh variable set AWS_DEPLOY_ROLE_ARN -R "$REPO" --body "$(terraform output -raw ci_deploy_role_arn)"
gh variable set AWS_DRIFT_ROLE_ARN  -R "$REPO" --body "$(terraform output -raw ci_drift_role_arn)"
gh workflow run deploy.yml -R "$REPO"     # approve it in the Actions tab
gh workflow run drift.yml -R "$REPO"      # after the deploy finishes
```

Until `AWS_DEPLOY_ROLE_ARN` is set, each deploy run fails at its `preflight` job with a pointer to this section, and touches nothing.

The first CI deploy re-uploads the function code even though `src/` is unchanged. Both builds install the same hashed wheels without `.pyc`, but pip writes the build interpreter's path into console-script shebangs (`bin/fastapi`, ...) and their `RECORD` lines, so a workstation package never matches CI's byte for byte. CI's own builds do: two builds of the same commit produce the same files and the same `archive_file` hash, so an unchanged `main` plans empty.

### Dependencies

`src/requirements.in` holds the direct dependencies; `src/requirements.txt` is the fully pinned lock with hashes that both builds install (`--require-hashes`, no `--upgrade`), so a commit always packages the same wheels. After editing `requirements.in`, recompile with the command in the lock's header:

```bash
cd src && uv pip compile --generate-hashes --python-version 3.12 --python-platform x86_64-manylinux2014 requirements.in -o requirements.txt
```

The lock carries hashes for every published wheel, so `lambda_architecture = "arm64"` installs from it too. Dependabot's pip entry for `/src` updates the pair.

### Check what is live

```bash
aws lambda get-function-configuration --function-name gemini-pr-reviewer \
  --region us-east-1 --query '{LastModified:LastModified,CodeSha256:CodeSha256}'
gh run list -R kyleswiger/gemini-pr-reviewer --workflow deploy.yml --limit 3
```

`CodeSha256` should match the "Live CodeSha256" in the summary of the last successful deploy run.

### Manual apply (fallback, and for `cicd.tf` changes)

```bash
cd ~/gemini-pr-reviewer/terraform
terraform init -backend-config=backend.hcl
terraform plan -out=tfplan && terraform apply tfplan
```

Use it for changes to `cicd.tf` or to the execution role's existence or trust policy (the CI roles cannot apply those), or when Actions is unavailable. If the apply rebuilt the package (any `src/` change), the workstation build differs from CI's in shebang bytes, so the next drift check reports the code hash until a CI deploy runs: follow up with `gh workflow run deploy.yml`.

Afterwards, push a commit to (or reopen) any PR in a repo wired to the webhook and watch `aws logs tail /aws/lambda/gemini-pr-reviewer --follow --region us-east-1` until the `gemini-pr-review` status resolves.

## Configuration

All defaults live in `terraform/variables.tf`. Override via `-var` or a `terraform.tfvars` file (git-ignored). Common overrides:

| Variable | Default | Notes |
|---|---|---|
| `aws_region` | `us-east-1` | Where everything deploys. |
| `lambda_architecture` | `x86_64` | Set to `arm64` for cheaper Graviton runs. |
| `lambda_memory_mb` | `512` | More memory also means more CPU — bump if cold starts lag. |
| `lambda_timeout_seconds` | `240` | Must cover the Gemini budget (90s request timeout + 45s retry budget) plus GitHub calls and a 20s reserve for the final status. |
| `review_provider` | `gemini` | Who reviews first: `gemini` or `claude`. |
| `claude_model` | `claude-opus-5-6` | A Claude API model id that accepts `claude_effort`; see [Claude models](#claude-models). |
| `claude_effort` | `medium` | `low`, `medium`, `high`, `xhigh` or `max`; not every model takes the last two. Higher finds more, costs more and takes longer. |
| `log_retention_days` | `14` | CloudWatch retention. |

### Review providers

| `REVIEW_PROVIDER` | Claude key in SSM | Behaviour |
|---|---|---|
| `gemini` (default) | no | Gemini only |
| `gemini` | yes | Gemini; Claude when Gemini fails for any reason |
| `claude` | yes | Claude; Gemini when Claude fails for any reason |
| `claude` | no | Gemini, with a note in the review that the Claude key is missing |

"Any reason" covers quota, outages, dropped connections, timeouts, refusals, incomplete reviews and an empty credit balance. It also covers mistakes that will not fix themselves, such as a revoked key or a retired model. Those reviews keep passing the check on the second provider, so look at the "Fallback review" line: with Gemini first, every such review spends Claude credits.

The review names the model that wrote it and, after a fallback, why the first provider was skipped. The commit status stays `gemini-pr-review` whoever reviews. If both providers fail, the status is `error` and names both reasons, shortened to fit GitHub's 140 characters; the log has them in full.

The Lambda reads these environment variables. Terraform sets the first three; the rest have defaults in the code.

| Variable | Default | Notes |
|---|---|---|
| `REVIEW_PROVIDER` | `gemini` | From `review_provider`. |
| `CLAUDE_MODEL` | `claude-opus-5-6` | From `claude_model`. |
| `CLAUDE_REVIEW_EFFORT` | `medium` | From `claude_effort`. |
| `CLAUDE_MAX_OUTPUT_TOKENS` | `16000` | Covers thinking and the review, so it caps the cost of one review. |
| `CLAUDE_REQUEST_TIMEOUT_SECONDS` | `180` | Upper limit; the time left in the Lambda usually applies first. |
| `REVIEW_FALLBACK_RESERVE_SECONDS` | `100` | Time kept for the second provider while the first one runs. |

#### Claude models

Every request sends `claude_effort` as `output_config.effort`, so `claude_model` must be a model that supports it. Others, such as Claude Haiku 4.5 and Claude Sonnet 4.5, reject the request, and every Claude review fails. Anthropic's [effort page](https://platform.claude.com/docs/en/build-with-claude/effort) has the current list; check it before changing the model. As of December 2026:

- **All five levels:** Claude 4.7 and later models, including Claude Haiku 5.5.
- **No `xhigh`:** Claude Opus 4.6 and Claude Sonnet 4.6.
- **No `xhigh` or `max`:** Claude Opus 4.5 (deprecated).

Terraform checks only that `claude_effort` is one of the five levels, not that the model accepts it.

#### Usage

Every Claude attempt that returns usage logs one JSON line. To measure credit use, run this in CloudWatch Logs Insights on `/aws/lambda/gemini-pr-reviewer`:

```
filter event = "claude_usage"
| stats sum(input_tokens), sum(output_tokens), count(*) by model, bin(1d)
```

Requests that time out are billed but return no usage, so the Console's Cost page is the authority. The log group keeps `log_retention_days` (14 by default).

## Roadmap

See [`MASTER_PLAN.md`](./MASTER_PLAN.md). Phase 2 wires in the GitHub App credentials (installation tokens), fetches PR diffs, and hands them to Gemini.
