"""Active PII redaction pipeline for logs, traces, and cross-session memory storage.

Scrubs sensitive personal data (phone numbers, email addresses, SSNs, payment card
patterns, API keys/tokens, and sensitive dictionary fields) before persistence or
telemetry emission. Optionally delegates to Google Cloud DLP (Sensitive Data
Protection) when ENABLE_CLOUD_DLP=true and GOOGLE_CLOUD_PROJECT is configured.
"""

from __future__ import annotations

import os
import re
from typing import Any

# Ordered regex rules for deterministic local PII & secret scrubbing
_PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # API keys / bearer tokens
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:sk|pk|ghp|gho|glpat)-[0-9A-Za-z\-_]{16,}\b"), "[REDACTED_SECRET]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9\-\._~\+\/]+=*"), r"\1[REDACTED_TOKEN]"),
    # Email addresses
    (
        re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    # Social Security Numbers (US)
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED_SSN]"),
    # Payment card numbers (13-19 digits with optional spaces/dashes)
    (re.compile(r"\b(?:\d[ -]*?){13,19}\b"), "[REDACTED_CARD]"),
    # Phone numbers (US/international formats such as +1-555-0101, (555) 123-4567, 555-123-4567)
    (
        re.compile(
            r"(?<!\w)(?:\+?\d{1,3}[\s.\-]?)?(?:\(\d{3}\)|\d{3})[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\w)"
        ),
        "[REDACTED_PHONE]",
    ),
    # Shorter 7-digit North American test phone formats like +1-555-0101
    (
        re.compile(r"(?<!\w)\+\d{1,3}[\s.\-]\d{3}[\s.\-]\d{4}(?!\w)"),
        "[REDACTED_PHONE]",
    ),
]

SENSITIVE_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "phone",
        "phone_number",
        "email",
        "email_address",
        "password",
        "db_pass",
        "api_key",
        "gemini_api_key",
        "google_api_key",
        "secret",
        "token",
        "authorization",
        "ssn",
        "credit_card",
        "address",
        "street_address",
    }
)


def _redact_via_cloud_dlp(text: str) -> str | None:
    """Optional Google Cloud DLP (Sensitive Data Protection) hook for production GCP."""
    if os.environ.get("ENABLE_CLOUD_DLP", "").lower() != "true":
        return None
    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if not project_id:
        return None
    try:
        from google.cloud import dlp_v2  # type: ignore[import-not-found]

        client = dlp_v2.DlpServiceClient()
        parent = f"projects/{project_id}/locations/global"
        response = client.deidentify_content(
            request={
                "parent": parent,
                "deidentify_config": {
                    "info_type_transformations": {
                        "transformations": [
                            {
                                "primitive_transformation": {
                                    "replace_with_info_type_config": {}
                                }
                            }
                        ]
                    }
                },
                "inspect_config": {
                    "info_types": [
                        {"name": "PHONE_NUMBER"},
                        {"name": "EMAIL_ADDRESS"},
                        {"name": "US_SOCIAL_SECURITY_NUMBER"},
                        {"name": "CREDIT_CARD_NUMBER"},
                    ]
                },
                "item": {"value": text},
            }
        )
        return str(response.item.value)
    except Exception:
        # Fail closed to deterministic regex scrubbing below
        return None


def redact_pii(text: str) -> str:
    """Scrub PII and secrets from a string before logging, tracing, or memory storage."""
    if not text:
        return text
    scrubbed = _redact_via_cloud_dlp(text) or text
    for pattern, replacement in _PII_PATTERNS:
        scrubbed = pattern.sub(replacement, scrubbed)
    return scrubbed


def redact_pii_dict(payload: Any) -> Any:
    """Recursively redact PII and secret values inside nested dicts/lists/tuples."""
    if isinstance(payload, str):
        return redact_pii(payload)
    if isinstance(payload, dict):
        redacted: dict[str, Any] = {}
        for key, value in payload.items():
            key_l = str(key).strip().lower()
            if key_l in SENSITIVE_FIELD_NAMES and value is not None:
                redacted[key] = f"[REDACTED_{key_l.upper()}]"
            else:
                redacted[key] = redact_pii_dict(value)
        return redacted
    if isinstance(payload, list):
        return [redact_pii_dict(item) for item in payload]
    if isinstance(payload, tuple):
        return tuple(redact_pii_dict(item) for item in payload)
    return payload
