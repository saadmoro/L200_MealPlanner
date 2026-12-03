"""Secure secret retrieval via Google Cloud Secret Manager with local env fallback.

Never hardcode API keys or database credentials in source code. In production on Cloud Run
or Agent Runtime, secrets are injected via Terraform `secret_key_ref` or fetched dynamically
from Google Cloud Secret Manager (`google-cloud-secret-manager`). Locally, values resolve
cleanly from the gitignored `.env` environment variables.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache

from app.logging_utils import get_structured_logger, log_structured

_logger = get_structured_logger("meal_planner.secrets")


@lru_cache(maxsize=32)
def fetch_secret_from_gcp(
    secret_id: str,
    project_id: str,
    version: str = "latest",
) -> str | None:
    """Fetch a secret payload from Google Cloud Secret Manager."""
    try:
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        resource_name = f"projects/{project_id}/secrets/{secret_id}/versions/{version}"
        response = client.access_secret_version(request={"name": resource_name})
        return response.payload.data.decode("utf-8").strip()
    except Exception as exc:
        log_structured(
            _logger,
            logging.WARNING,
            "secret_manager_fallback",
            "Could not fetch secret from Secret Manager; falling back to environment variable.",
            secret_id=secret_id,
            error_type=type(exc).__name__,
        )
        return None


def get_secret(
    secret_id: str,
    env_var: str,
    project_id: str | None = None,
    default: str | None = None,
) -> str | None:
    """Retrieve a secret securely: Secret Manager when enabled in GCP, else env var.

    Precedence:
    1. Environment variable `env_var` if already injected (e.g., via Cloud Run `secret_key_ref`
       or local `.env`).
    2. Google Cloud Secret Manager (`secret_id`) when `USE_SECRET_MANAGER=true` (or when
       `GOOGLE_CLOUD_PROJECT` is set and the env var is absent).
    3. `default`.
    """
    env_val = os.environ.get(env_var)
    if env_val:
        return env_val

    resolved_project = project_id or os.environ.get("GOOGLE_CLOUD_PROJECT")
    use_sm = os.environ.get("USE_SECRET_MANAGER", "").lower() == "true"
    if resolved_project and (use_sm or env_val is None):
        if use_sm:
            fetched = fetch_secret_from_gcp(secret_id=secret_id, project_id=resolved_project)
            if fetched is not None:
                return fetched

    return default


def resolve_db_password(project_name: str = "meal-planner") -> str | None:
    """Resolve the Cloud SQL database password via Cloud Run secret injection or Secret Manager."""
    return get_secret(
        secret_id=f"{project_name}-db-password",
        env_var="DB_PASS",
    )
