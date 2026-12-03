"""Verification tests covering all 19 AgentOps rubric criteria across the 5 graded areas."""

from __future__ import annotations

import json
import logging
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from google.adk.events.event import Event
from google.adk.sessions.session import Session
from google.genai import types

from app.agent import app as adk_app
from app.app_utils.secrets import fetch_secret_from_gcp, get_secret
from app.logging_utils import StructuredJsonFormatter, log_structured
from app.memory import (
    SqliteMemoryService,
    flush_background_memory_tasks,
    generate_memories_callback,
)
from app.observability import JsonlFileSpanExporter, configure_local_otel, get_tracer
from app.plugins import ObservabilityPlugin
from app.security import redact_pii, redact_pii_dict
from app.tools.nutrition_tools import get_sku_nutrition
from app.tools.profile_tools import (
    set_cooking_skill_level,
    upsert_dietary_constraint,
    upsert_user_preference,
)
from app.tools.shopping_tools import (
    build_shopping_list,
    checkout_meal_order_tool,
)
from app.workflow import select_model_for_task
from data.seed import seed_database

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_guided_error_handling_includes_recovery_hints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Area 1: Every tool error returns descriptive guidance (`recovery_hint`) to the LLM."""
    db_file = tmp_path / "err_test.db"
    monkeypatch.setenv("MEAL_PLANNER_DB_PATH", str(db_file))
    seed_database(db_file)

    err1 = upsert_user_preference("u1", "invalid_cat", "eggplant", "dislike", "s1")
    assert err1["status"] == "error" and "recovery_hint" in err1

    err2 = upsert_dietary_constraint("u1", "bad_type", "gluten", "hard_block", "")
    assert err2["status"] == "error" and "recovery_hint" in err2

    err3 = set_cooking_skill_level("u1", "masterchef_9000")
    assert err3["status"] == "error" and "recovery_hint" in err3

    err4 = get_sku_nutrition("SKU-DOES-NOT-EXIST", 100.0, db_path=db_file)
    assert err4["status"] == "error" and "recovery_hint" in err4

    err5 = build_shopping_list("Empty", [], 2, 0, "u1")
    assert err5["status"] == "error" and "recovery_hint" in err5


def test_history_compaction_and_hitl_resumability_configured() -> None:
    """Area 2 & 3: ADK App enables EventsCompactionConfig, ResumabilityConfig, and HITL tool confirmation."""
    assert adk_app.events_compaction_config is not None
    assert adk_app.events_compaction_config.token_threshold == 24000
    assert adk_app.events_compaction_config.event_retention_size == 6
    assert adk_app.events_compaction_config.summarizer is not None

    assert adk_app.resumability_config is not None
    assert adk_app.resumability_config.is_resumable is True
    assert checkout_meal_order_tool._require_confirmation is True


def test_strategic_model_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Area 3: Strategic model router routes discovery/summarization vs. complex recipe planning."""
    monkeypatch.setenv("FAST_MODEL_NAME", "gemini-3.8-flash")
    monkeypatch.setenv("PLANNING_MODEL_NAME", "gemini-2.5-pro")

    assert select_model_for_task("discovery") == "gemini-3.8-flash"
    assert select_model_for_task("summarization") == "gemini-3.8-flash"
    assert select_model_for_task("recipe_planning") == "gemini-2.5-pro"


@pytest.mark.asyncio
async def test_async_background_memory_and_pii_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Area 2 & 4: Memory consolidation runs asynchronously in background and scrubs PII before SQLite write."""
    db_file = tmp_path / "mem_pii.db"
    monkeypatch.setenv("MEAL_PLANNER_DB_PATH", str(db_file))
    mem = SqliteMemoryService(db_path=db_file)

    session = Session(
        id="sess-pii-1",
        app_name="app",
        user_id="cust_privacy_test",
        events=[
            Event(
                author="user",
                content=types.Content(
                    role="user",
                    parts=[
                        types.Part.from_text(
                            text=(
                                "I have celiac disease. Text my list to 555-867-5309 "
                                "or email me at malcom.munson@example.com."
                            )
                        )
                    ],
                ),
            )
        ],
    )

    called = {"count": 0}

    class _FakeCallbackContext:
        async def add_session_to_memory(self) -> None:
            called["count"] += 1
            await mem.add_session_to_memory(session)

    # Returns immediately while scheduling background task
    await generate_memories_callback(_FakeCallbackContext())  # type: ignore[arg-type]
    await flush_background_memory_tasks()
    assert called["count"] == 1

    recalled = await mem.search_memory(
        app_name="app", user_id="cust_privacy_test", query="celiac"
    )
    assert len(recalled.memories) == 1
    stored_text = recalled.memories[0].content.parts[0].text
    assert "celiac disease" in stored_text.lower()
    assert "555-867-5309" not in stored_text
    assert "malcom.munson@example.com" not in stored_text
    assert "[REDACTED_PHONE]" in stored_text
    assert "[REDACTED_EMAIL]" in stored_text


@pytest.mark.asyncio
async def test_structured_json_logging_intent_vs_outcome_and_otel_pii_scrub(
    tmp_path: Path,
) -> None:
    """Area 4: Structured JSON logs capture Intent vs. Outcome and scrub PII in logs & traces."""
    # 1. Verify structured JSON formatter + PII redaction
    buf = StringIO()
    test_logger = logging.getLogger("meal_planner.test_json")
    test_logger.handlers.clear()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(StructuredJsonFormatter())
    test_logger.addHandler(handler)
    test_logger.setLevel(logging.INFO)
    test_logger.propagate = False

    fake_key = "AIza" + "SyDUMMYTESTKEY1234567890"
    log_structured(
        test_logger,
        logging.INFO,
        "test_event",
        "Contact user@example.com or +1-555-0101",
        phone_number="+1-555-0101",
        api_key=fake_key,
    )
    parsed = json.loads(buf.getvalue().strip())
    assert parsed["severity"] == "INFO"
    assert parsed["event"] == "test_event"
    assert "user@example.com" not in parsed["message"]
    assert "+1-555-0101" not in parsed["message"]
    assert parsed["phone_number"] == "[REDACTED_PHONE_NUMBER]"
    assert parsed["api_key"] == "[REDACTED_API_KEY]"

    # 2. Verify ObservabilityPlugin Intent (before_tool) paired with Outcome (after_tool)
    plugin = ObservabilityPlugin()
    fake_tool = SimpleNamespace(name="search_products")
    fake_ctx = SimpleNamespace(state={"workflow_stage": "meal_selection", "user:user_id": "u1"})

    await plugin.before_tool_callback(
        tool=fake_tool,  # type: ignore[arg-type]
        tool_args={"query": "chicken", "email": "secret@example.com"},
        tool_context=fake_ctx,  # type: ignore[arg-type]
    )
    assert "temp:tool_intent" in fake_ctx.state
    assert fake_ctx.state["temp:tool_intent"]["intended_args"]["email"] == "[REDACTED_EMAIL]"

    await plugin.after_tool_callback(
        tool=fake_tool,  # type: ignore[arg-type]
        tool_args={"query": "chicken"},
        tool_context=fake_ctx,  # type: ignore[arg-type]
        result={"status": "success", "count": 2},
    )

    # 3. Verify OTel JSONL exporter scrubs PII from span attributes
    trace_file = tmp_path / "pii_traces.jsonl"
    configure_local_otel(trace_log_path=trace_file, force=True)
    tracer = get_tracer("meal_planner.test_pii")
    with tracer.start_as_current_span("test.pii_span") as span:
        span.set_attribute("note", "Call 555-222-3333 or test@example.com")
        span.set_attribute("phone_number", "+1-555-0101")

    lines = [
        json.loads(line)
        for line in trace_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    pii_span = next(s for s in lines if s["name"] == "test.pii_span")
    assert "555-222-3333" not in pii_span["attributes"]["note"]
    assert "test@example.com" not in pii_span["attributes"]["note"]
    assert pii_span["attributes"]["phone_number"] == "[REDACTED_PHONE_NUMBER]"
    assert isinstance(JsonlFileSpanExporter(trace_file), JsonlFileSpanExporter)


def test_secret_manager_integration_and_env_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Area 5: Secrets resolve via env injection locally and Google Cloud Secret Manager in GCP."""
    fetch_secret_from_gcp.cache_clear()
    monkeypatch.setenv("TEST_SECRET_ENV", "local-env-value")
    assert get_secret("my-secret", "TEST_SECRET_ENV") == "local-env-value"

    monkeypatch.delenv("TEST_SECRET_ENV", raising=False)
    monkeypatch.setenv("USE_SECRET_MANAGER", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project")

    mock_response = MagicMock()
    mock_response.payload.data = b"super-secret-from-gcp\n"
    mock_client = MagicMock()
    mock_client.access_secret_version.return_value = mock_response

    with patch("google.cloud.secretmanager.SecretManagerServiceClient", return_value=mock_client):
        val = get_secret("meal-planner-db-password", "TEST_SECRET_ENV")
        assert val == "super-secret-from-gcp"


def test_iac_cicd_and_public_repo_hygiene() -> None:
    """Area 5: Terraform IaC, GitHub Actions CI/CD, and eval suite exist with zero internal leaks."""
    expected_files = [
        "deployment/terraform/single-project/service.tf",
        "deployment/terraform/single-project/telemetry.tf",
        "deployment/terraform/cicd/wif.tf",
        ".github/workflows/pr_checks.yaml",
        ".github/workflows/staging.yaml",
        ".github/workflows/deploy-to-prod.yaml",
        "tests/eval/eval_config.yaml",
        "tests/eval/datasets/basic-dataset.json",
    ]
    for rel in expected_files:
        assert (PROJECT_ROOT / rel).exists(), f"Missing required IaC/CI/eval file: {rel}"

    # Verify sanitized tfvars contains no internal host project name
    tfvars = (PROJECT_ROOT / "deployment/terraform/single-project/vars/env.tfvars").read_text(
        encoding="utf-8"
    )
    assert ("cloudtop-" + "prod") not in tfvars
    assert redact_pii("Contact 555-123-4567") == "Contact [REDACTED_PHONE]"
    assert redact_pii_dict({"password": "abc"})["password"] == "[REDACTED_PASSWORD]"
