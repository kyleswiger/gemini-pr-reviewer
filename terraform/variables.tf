variable "aws_region" {
  description = "AWS region for the deployment."
  type        = string
  default     = "us-east-1"
}

variable "project_name" {
  description = "Prefix used to name created AWS resources."
  type        = string
  default     = "gemini-pr-reviewer"
}

variable "ssm_parameter_prefix" {
  description = "SSM Parameter Store path under which secrets live (no trailing slash)."
  type        = string
  default     = "/gemini-pr-reviewer"
}

variable "lambda_runtime" {
  description = "Python runtime for the Lambda function."
  type        = string
  default     = "python3.12"
}

variable "lambda_architecture" {
  description = "Lambda CPU architecture."
  type        = string
  default     = "x86_64"
  validation {
    condition     = contains(["x86_64", "arm64"], var.lambda_architecture)
    error_message = "lambda_architecture must be either x86_64 or arm64."
  }
}

variable "lambda_timeout_seconds" {
  description = "Lambda timeout for PR diff processing and review generation. Must exceed the Gemini request timeout (90s) + GEMINI_RETRY_BUDGET_SECONDS (45s) + GitHub calls + the 20s status reserve in main.py. With a Claude key configured, reviewer.py splits the same time so the second provider keeps 100s."
  type        = number
  default     = 240
  validation {
    condition     = var.lambda_timeout_seconds >= 180 && var.lambda_timeout_seconds <= 900
    error_message = "lambda_timeout_seconds must be 180-900: the Gemini budget alone is 135s, plus GitHub calls and the 20s status reserve."
  }
}

variable "gemini_model" {
  description = "Gemini model id used for reviews. Pin an explicit version — free-tier quota is metered per model, and a `-latest` alias silently moves the reviewer onto whatever bucket Google repoints it to."
  type        = string
  default     = "gemini-3.5-flash"
  validation {
    condition     = !endswith(var.gemini_model, "-latest")
    error_message = "gemini_model must be a pinned model id, not a -latest alias."
  }
}

variable "gemini_fallback_models" {
  description = "Models tried, in order, once the primary model's quota is exhausted. Each is its own free-tier bucket."
  type        = list(string)
  default     = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
}

variable "review_provider" {
  description = "Provider that reviews first. The other one steps in when it is unavailable. Claude needs the SSM SecureString <ssm_parameter_prefix>/anthropic_api_key, created by hand; without it only Gemini runs."
  type        = string
  default     = "gemini"
  validation {
    condition     = contains(["gemini", "claude"], var.review_provider)
    error_message = "review_provider must be either gemini or claude."
  }
}

variable "claude_model" {
  description = "Claude model id used for reviews (Claude API)."
  type        = string
  default     = "claude-opus-5-6"
}

variable "claude_effort" {
  description = "Claude thinking effort: higher finds more, costs more output tokens and takes longer."
  type        = string
  default     = "medium"
  validation {
    condition     = contains(["low", "medium", "high", "xhigh", "max"], var.claude_effort)
    error_message = "claude_effort must be one of low, medium, high, xhigh, max."
  }
}

variable "lambda_memory_mb" {
  description = "Lambda memory size in MB."
  type        = number
  default     = 512
}

variable "log_retention_days" {
  description = "Retention (in days) for the Lambda's CloudWatch log group."
  type        = number
  default     = 14
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default = {
    Project   = "gemini-pr-reviewer"
    ManagedBy = "Terraform"
  }
}
