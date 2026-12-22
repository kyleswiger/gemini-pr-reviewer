"""SSM Parameter Store secret manager with in-memory caching."""
from __future__ import annotations

import logging
import os
import boto3
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger()

SSM_PARAMETER_PREFIX = os.environ.get("SSM_PARAMETER_PREFIX", "/gemini-pr-reviewer")
WEBHOOK_SECRET_PARAM = f"{SSM_PARAMETER_PREFIX}/webhook_secret"
GITHUB_TOKEN_PARAM = f"{SSM_PARAMETER_PREFIX}/github_token"
GEMINI_API_KEY_PARAM = f"{SSM_PARAMETER_PREFIX}/gemini_api_key"
ANTHROPIC_API_KEY_PARAM = f"{SSM_PARAMETER_PREFIX}/anthropic_api_key"

_ssm_client = None
_secret_cache: dict[str, str] = {}


def _get_ssm():
    global _ssm_client
    if _ssm_client is None:
        _ssm_client = boto3.client("ssm")
    return _ssm_client


def get_secret(name: str, fallback_env_var: str | None = None) -> str:
    """Fetch a SecureString parameter from SSM, cached per execution environment.
    
    If parameter is missing or fails to load, attempts fallback_env_var if provided.
    """
    if name in _secret_cache:
        return _secret_cache[name]

    try:
        response = _get_ssm().get_parameter(Name=name, WithDecryption=True)
        val = response["Parameter"]["Value"]
        _secret_cache[name] = val
        return val
    except ClientError as exc:
        if fallback_env_var and os.environ.get(fallback_env_var):
            logger.warning("SSM parameter %s failed; using env var %s", name, fallback_env_var)
            val = os.environ[fallback_env_var]
            _secret_cache[name] = val
            return val
        logger.exception("Failed to fetch SSM parameter %s", name)
        raise RuntimeError(f"unable to load secret {name}") from exc


def get_webhook_secret() -> str:
    return get_secret(WEBHOOK_SECRET_PARAM, fallback_env_var="WEBHOOK_SECRET")


def get_github_token() -> str:
    return get_secret(GITHUB_TOKEN_PARAM, fallback_env_var="GITHUB_TOKEN")


def get_gemini_api_key() -> str:
    return get_secret(GEMINI_API_KEY_PARAM, fallback_env_var="GEMINI_API_KEY")


def get_anthropic_api_key() -> str | None:
    """The Claude API key, or None when it is not configured (feature off).

    Unlike the other secrets this one is optional, so no failure to read it may
    raise. A blank value counts as not configured. A miss is not cached: a key
    created later works without a cold start.
    """
    if ANTHROPIC_API_KEY_PARAM in _secret_cache:
        return _secret_cache[ANTHROPIC_API_KEY_PARAM]
    try:
        response = _get_ssm().get_parameter(Name=ANTHROPIC_API_KEY_PARAM, WithDecryption=True)
    except (ClientError, BotoCoreError) as exc:
        code = exc.response.get("Error", {}).get("Code") if isinstance(exc, ClientError) else None
        if code == "ParameterNotFound":
            logger.info("SSM parameter %s not set; Claude is off", ANTHROPIC_API_KEY_PARAM)
        else:
            logger.exception("Failed to fetch SSM parameter %s", ANTHROPIC_API_KEY_PARAM)
        return os.environ.get("ANTHROPIC_API_KEY", "").strip() or None
    key = response["Parameter"]["Value"].strip()
    if not key:
        logger.warning("SSM parameter %s is blank; Claude is off", ANTHROPIC_API_KEY_PARAM)
        return None
    _secret_cache[ANTHROPIC_API_KEY_PARAM] = key
    return key
