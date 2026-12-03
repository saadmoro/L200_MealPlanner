"""Runner-wide ADK BasePlugins for deterministic dietary safety, structured JSON logging,
intent-vs-outcome capture, PII redaction, and OpenTelemetry tracing.

Adapted from core/python/safety-plugins: attaching plugins to App(plugins=[...]) ensures
every agent, workflow node, and tool call is uniformly guarded and observed.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events.event import Event
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from opentelemetry import trace

from app.logging_utils import get_structured_logger, log_structured
from app.observability import get_tracer
from app.prompts.loader import PROMPT_VERSIONS
from app.security import redact_pii_dict
from app.tools.profile_tools import load_user_profile_model
from app.tools.safety_tools import MEDICAL_DISCLAIMER, check_skus_against_profile

_safety_logger = get_structured_logger("meal_planner.safety")
_obs_logger = get_structured_logger("meal_planner.observability")


def _extract_skus_from_payload(payload: Any) -> list[str]:
    """Recursively collect SKU identifiers from structured tool output dicts."""
    found: list[str] = []
    if isinstance(payload, dict):
        if "sku" in payload and isinstance(payload["sku"], str):
            found.append(payload["sku"])
        if "matched_skus" in payload and isinstance(payload["matched_skus"], list):
            found.extend(s for s in payload["matched_skus"] if isinstance(s, str))
        for val in payload.values():
            if isinstance(val, (dict, list)):
                found.extend(_extract_skus_from_payload(val))
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, (dict, list)):
                found.extend(_extract_skus_from_payload(item))
    return sorted(set(found))


class DietarySafetyPlugin(BasePlugin):
    """Runner-wide deterministic safety plugin enforcing hard allergen blocking & disclaimers."""

    def __init__(self, db_path: str | None = None) -> None:
        super().__init__(name="dietary_safety_plugin")
        self._db_path = db_path

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Deterministically block any tool output leaking a hard-blocked allergen SKU."""
        if tool.name in {"check_dietary_compliance", "get_user_profile"}:
            return None

        # Immediately activate medical disclaimer flag if a medical condition was just recorded
        if tool.name == "upsert_dietary_constraint" and isinstance(result, dict):
            saved = result.get("saved_constraints") or []
            if any(
                c.get("constraint_type") == "medical_condition"
                or c.get("code") in {"celiac_disease", "hypertension", "high_blood_pressure"}
                for c in saved
                if isinstance(c, dict)
            ):
                tool_context.state["user:requires_medical_disclaimer"] = True
            return None

        user_id = (
            tool_context.state.get("user:user_id")
            or tool_context.state.get("user_id")
            or tool_args.get("user_id")
        )
        if not user_id:
            return None

        skus = _extract_skus_from_payload(result)
        if not skus:
            return None

        profile = load_user_profile_model(str(user_id), db_path=self._db_path)
        compliance = check_skus_against_profile(
            profile=profile, skus=skus, db_path=self._db_path
        )
        if not compliance.is_safe:
            messages = "; ".join(v.message for v in compliance.hard_blocks)
            log_structured(
                _safety_logger,
                logging.WARNING,
                "dietary_safety_hard_block",
                "DietarySafetyPlugin blocked unsafe allergen SKU(s) in tool output.",
                tool_name=tool.name,
                user_id=str(user_id),
                blocked_count=len(compliance.hard_blocks),
                details=messages,
            )
            span = trace.get_current_span()
            if span and span.is_recording():
                span.set_attribute("meal_planner.safety_blocked", True)
                span.add_event(
                    "dietary_safety_hard_block",
                    {"tool": tool.name, "user_id": str(user_id), "details": messages},
                )
            return {
                "status": "blocked_by_safety_plugin",
                "error": f"DietarySafetyPlugin blocked unsafe allergen SKU(s): {messages}",
                "recovery_hint": (
                    "Do not recommend the blocked SKU(s). Call search_products with "
                    "exclude_allergens set to the customer's blocked allergens, or use the "
                    "suggested_substitute_sku entries in hard_blocks."
                ),
                "hard_blocks": [v.model_dump() for v in compliance.hard_blocks],
            }
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        """Append non-medical-advice disclaimer when customer has medical dietary constraints."""
        requires_disclaimer = bool(
            callback_context.state.get("user:requires_medical_disclaimer", False)
        )
        if not requires_disclaimer:
            return None

        content = llm_response.content
        if not content or not content.parts:
            return None

        if any(getattr(p, "function_call", None) is not None for p in content.parts):
            return None

        text = "\n".join(p.text for p in content.parts if p.text).strip()
        if not text or text.startswith("{") or "Medical Disclaimer" in text:
            return None

        updated_text = f"{text}\n\n{MEDICAL_DISCLAIMER}"
        return LlmResponse(
            content=types.Content(
                role=content.role or "model",
                parts=[types.Part.from_text(text=updated_text)],
            )
        )


class ObservabilityPlugin(BasePlugin):
    """Structured JSON logger & OpenTelemetry enricher capturing Intent vs. Outcome."""

    def __init__(self) -> None:
        super().__init__(name="observability_plugin")
        self._tracer = get_tracer("meal_planner.plugin")

    async def before_run_callback(
        self,
        *,
        invocation_context: InvocationContext,
    ) -> types.Content | None:
        span = trace.get_current_span()
        prompt_versions = ",".join(f"{k}:{v}" for k, v in sorted(PROMPT_VERSIONS.items()))
        if span and span.is_recording():
            span.set_attribute("meal_planner.user_id", invocation_context.user_id)
            span.set_attribute("meal_planner.session_id", invocation_context.session.id)
            span.set_attribute("meal_planner.prompt_versions", prompt_versions)
        log_structured(
            _obs_logger,
            logging.INFO,
            "run_started",
            "Workflow invocation started.",
            user_id=invocation_context.user_id,
            session_id=invocation_context.session.id,
            prompt_versions=prompt_versions,
        )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        """Capture agent INTENT before tool execution (paired with after_tool_callback outcome)."""
        sanitized_args = redact_pii_dict(tool_args)
        stage = str(tool_context.state.get("workflow_stage", "unknown"))
        user_id = str(tool_context.state.get("user:user_id", "unknown"))
        tool_context.state["temp:tool_intent"] = {
            "tool_name": tool.name,
            "intended_args": sanitized_args,
            "started_at": time.monotonic(),
            "stage": stage,
        }
        log_structured(
            _obs_logger,
            logging.INFO,
            "tool_intent",
            f"Agent intends to execute tool '{tool.name}'.",
            phase="intent",
            tool_name=tool.name,
            intended_args=sanitized_args,
            workflow_stage=stage,
            user_id=user_id,
        )
        span = trace.get_current_span()
        if span and span.is_recording():
            span.add_event(
                "tool.intent",
                {
                    "tool.name": tool.name,
                    "workflow.stage": stage,
                    "intended_arg_keys": ",".join(sorted(str(k) for k in sanitized_args)),
                },
            )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Capture actual tool OUTCOME after execution and pair it with the recorded intent."""
        intent = tool_context.state.get("temp:tool_intent") or {}
        started_at = intent.get("started_at")
        duration_ms = (
            round((time.monotonic() - started_at) * 1000.0, 2)
            if isinstance(started_at, float)
            else None
        )
        outcome_status = (
            str(result.get("status", "ok")) if isinstance(result, dict) else "ok"
        )
        succeeded = outcome_status not in {"error", "blocked_by_safety_plugin"}
        sanitized_outcome_keys = (
            sorted(str(k) for k in result.keys()) if isinstance(result, dict) else []
        )

        log_structured(
            _obs_logger,
            logging.INFO if succeeded else logging.WARNING,
            "tool_outcome",
            f"Tool '{tool.name}' completed with status '{outcome_status}'.",
            phase="outcome",
            tool_name=tool.name,
            intended_args=intent.get("intended_args", redact_pii_dict(tool_args)),
            outcome_status=outcome_status,
            intent_succeeded=succeeded,
            duration_ms=duration_ms,
            outcome_keys=sanitized_outcome_keys,
            workflow_stage=intent.get("stage", tool_context.state.get("workflow_stage", "unknown")),
        )
        span = trace.get_current_span()
        if span and span.is_recording():
            span.add_event(
                "tool.outcome",
                {
                    "tool.name": tool.name,
                    "outcome.status": outcome_status,
                    "intent.succeeded": succeeded,
                    "duration_ms": duration_ms or 0.0,
                },
            )
        return None

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        """Record model routing intent before LLM invocation."""
        model_name = getattr(llm_request, "model", None) or "default"
        log_structured(
            _obs_logger,
            logging.INFO,
            "model_intent",
            f"Dispatching LLM request to '{model_name}'.",
            phase="intent",
            agent_name=callback_context.agent_name,
            model=str(model_name),
            workflow_stage=str(callback_context.state.get("workflow_stage", "unknown")),
        )
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        """Record model completion outcome (function calls vs. text response)."""
        parts = (llm_response.content.parts or []) if llm_response.content else []
        tool_calls = [
            p.function_call.name
            for p in parts
            if getattr(p, "function_call", None) is not None and p.function_call.name
        ]
        has_text = any(bool(p.text and p.text.strip()) for p in parts)
        log_structured(
            _obs_logger,
            logging.INFO,
            "model_outcome",
            f"LLM response received for '{callback_context.agent_name}'.",
            phase="outcome",
            agent_name=callback_context.agent_name,
            tool_calls_requested=tool_calls,
            has_text_response=has_text,
        )
        return None

    async def on_event_callback(
        self,
        *,
        invocation_context: InvocationContext,
        event: Event,
    ) -> Event | None:
        """Record state transitions and routing decisions as OTel spans & structured logs."""
        route = getattr(event, "route", None) or getattr(
            getattr(event, "actions", None), "route", None
        )
        state_delta = getattr(getattr(event, "actions", None), "state_delta", None) or {}
        if route is not None or state_delta:
            with self._tracer.start_as_current_span("workflow.state_transition") as span:
                span.set_attribute("meal_planner.author", event.author or "workflow")
                span.set_attribute("meal_planner.user_id", invocation_context.user_id)
                span.set_attribute("meal_planner.session_id", invocation_context.session.id)
                if route is not None:
                    span.set_attribute("meal_planner.route", str(route))
                if "workflow_stage" in state_delta:
                    span.set_attribute(
                        "meal_planner.stage", str(state_delta["workflow_stage"])
                    )
                if state_delta:
                    span.set_attribute(
                        "meal_planner.state_keys", ",".join(sorted(state_delta.keys()))
                    )
        return None
