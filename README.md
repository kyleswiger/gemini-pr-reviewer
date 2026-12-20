# Gemini PR Reviewer

A blazing-fast, secure, and cost-effective GitHub PR Review automation tool powered by Google's Gemini API and AWS Serverless infrastructure.

## Why this tool?
Current solutions like Gemini Code Assist can be slow or rely on older model versions. This tool is built to use your own Google AI Pro API grants to access the latest models (like Gemini 1.5 Pro). Furthermore, it is designed with a **bi-directional AI workflow** in mind: it structures its feedback so that local AI assistants like Cursor and Claude can easily ingest the review comments and automatically apply the suggested fixes.

## Features
*   **Latest Gemini Models:** Bring your own API key to utilize the bleeding-edge Google AI models.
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
  requirements.txt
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

State lives in S3 (`terraform/backend.hcl`: bucket `kyleswiger-tfstate-495407107865`, key `gemini-pr-reviewer/terraform.tfstate`, DynamoDB lock table `terraform-locks`). See [Deploying](#deploying) for the CI pipeline, its one-time bootstrap, and the one-time migration from local state.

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

The outputs include `webhook_url`. The GitHub webhook target is that URL with `webhook` appended:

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

## Deploying

Every merge to `main` that touches `src/`, `terraform/` or the deploy workflow is deployed by [`deploy.yml`](.github/workflows/deploy.yml): unit tests, build, `terraform plan`, `terraform apply` of that saved plan, then a check that the live function's `CodeSha256` equals the package CI just built (and that `LastModified` is from this run when the plan touched the function). The run summary shows the plan counts and both hashes.

The job runs in the `prod` GitHub Environment. Its required reviewer has to approve each run (Actions tab, or the e-mail GitHub sends) before GitHub mints the OIDC token that the deploy role trusts, so nothing reaches AWS unattended. [`drift.yml`](.github/workflows/drift.yml) plans `main` against the live stack every Monday with a read-only role and fails when the plan is not empty, so a merge that never went live shows up within a week.

Both roles are defined in [`terraform/cicd.tf`](terraform/cicd.tf). They can manage only this stack's resources and **cannot modify themselves**: a change to `cicd.tf` fails the CI apply with AccessDenied and is applied by hand, like the bootstrap below.

### One-time bootstrap (owner)

Needs AWS credentials that can create IAM roles in the account. If state still lives in a local `terraform.tfstate`, do [move local state to S3](#one-time-move-local-state-to-s3) first. Then, from an up-to-date clone:

```bash
git -C ~/gemini-pr-reviewer pull --ff-only
cd ~/gemini-pr-reviewer/terraform
terraform init -backend-config=backend.hcl
terraform plan -out=tfplan      # expect: the code update, plus the two CI roles and their three inline policies
terraform apply tfplan
```

Then, in this order: environments first, so the approval gate exists before CI can assume anything.

```bash
REPO=kyleswiger/gemini-pr-reviewer
ME=$(gh api user -q .id)

# prod: you approve every deploy; only main may deploy
gh api -X PUT "repos/$REPO/environments/prod" --input - <<JSON
{"reviewers":[{"type":"User","id":$ME}],
 "deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}
JSON
gh api -X POST "repos/$REPO/environments/prod/deployment-branch-policies" -f name=main -f type=branch

# drift: no reviewers (it is read-only and runs weekly); only main
gh api -X PUT "repos/$REPO/environments/drift" --input - <<JSON
{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}
JSON
gh api -X POST "repos/$REPO/environments/drift/deployment-branch-policies" -f name=main -f type=branch

# the role ARNs (repository variables, not committed)
gh variable set AWS_DEPLOY_ROLE_ARN -R "$REPO" --body "$(terraform output -raw ci_deploy_role_arn)"
gh variable set AWS_DRIFT_ROLE_ARN  -R "$REPO" --body "$(terraform output -raw ci_drift_role_arn)"

# first CI deploy and first drift check
gh workflow run deploy.yml -R "$REPO"     # approve it in the Actions tab
gh workflow run drift.yml -R "$REPO"
```

Until `AWS_DEPLOY_ROLE_ARN` is set, each deploy run fails at its `preflight` job with a pointer to this section, and touches nothing.

The first CI deploy re-uploads the function code even though `src/` is unchanged: a workstation build contains `.pyc` files for the local Python and shebangs with the local interpreter path, while CI builds without `.pyc` from a fixed-path venv ([`build-lambda-package`](.github/actions/build-lambda-package/action.yml) explains why). From then on CI builds are byte-identical run to run, so an unchanged `main` plans empty.

### Check what is live

```bash
aws lambda get-function-configuration --function-name gemini-pr-reviewer \
  --region us-east-1 --query '{LastModified:LastModified,CodeSha256:CodeSha256}'
gh run list -R kyleswiger/gemini-pr-reviewer --workflow deploy.yml --limit 3
```

`CodeSha256` should match the "Live CodeSha256" in the summary of the last successful deploy run.

### Manual apply (fallback, and for `cicd.tf` changes)

Same commands as the bootstrap's first block. Use it for changes to `cicd.tf` (the CI roles cannot apply those), or when Actions is unavailable. If the apply rebuilt the package (any `src/` change), the workstation build differs from CI's in bytes (local `.pyc` files and console-script shebangs), so the next drift check reports the code hash until a CI deploy runs: follow up with `gh workflow run deploy.yml`.

Afterwards, push a commit to (or reopen) any PR in a repo wired to the webhook and watch `aws logs tail /aws/lambda/gemini-pr-reviewer --follow --region us-east-1` until the `gemini-pr-review` status resolves.

### One-time: move local state to S3

State used to live only in `terraform/terraform.tfstate` on the machine that first applied. Run this once, **from that machine's checkout** (the one holding the `.tfstate` file), before anyone applies from elsewhere:

```bash
cd ~/gemini-pr-reviewer/terraform
terraform init -backend-config=backend.hcl -migrate-state   # answer "yes" to copy local state to S3
terraform plan                                              # must show only the expected code/config changes, no creates of existing resources
mv terraform.tfstate terraform.tfstate.pre-s3 && mv terraform.tfstate.backup terraform.tfstate.backup.pre-s3
```

Keep the `.pre-s3` copies until a successful apply against the S3 state.

## Configuration

All defaults live in `terraform/variables.tf`. Override via `-var` or a `terraform.tfvars` file (git-ignored). Common overrides:

| Variable | Default | Notes |
|---|---|---|
| `aws_region` | `us-east-1` | Where everything deploys. |
| `lambda_architecture` | `x86_64` | Set to `arm64` for cheaper Graviton runs. |
| `lambda_memory_mb` | `512` | More memory also means more CPU — bump if cold starts lag. |
| `lambda_timeout_seconds` | `240` | Must cover the Gemini budget (90s request timeout + 45s retry budget) plus GitHub calls and a 20s reserve for the final status. |
| `log_retention_days` | `14` | CloudWatch retention. |

## Roadmap

See [`MASTER_PLAN.md`](./MASTER_PLAN.md). Phase 2 wires in the GitHub App credentials (installation tokens), fetches PR diffs, and hands them to Gemini.
