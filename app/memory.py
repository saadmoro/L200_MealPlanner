"""Cross-session memory service (SQLite-backed) with async background consolidation & PII redaction.

Adapted from core/python/cross-session-memory:
- Uses ADK's PreloadMemoryTool + after_agent_callback (add_session_to_memory).
- Scrubs PII via `redact_pii` before writing to SQLite so phone numbers/emails/secrets
  are never stored in long-term memory.
- Executes writes asynchronously via `asyncio.to_thread` and schedules post-turn
  memory consolidation via non-blocking `asyncio.create_task` so UI/chat turns never block.
- Swaps cleanly to VertexAiMemoryBankService when deployed with memory_service_uri=agentengine://...
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from pathlib import Path

from google.adk.agents.callback_context import CallbackContext
from google.adk.memory import BaseMemoryService
from google.adk.memory.base_memory_service import SearchMemoryResponse
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.sessions.session import Session
from google.genai import types

from app.db.database import get_connection, init_db
from app.logging_utils import get_structured_logger, log_structured
from app.security import redact_pii

_logger = get_structured_logger("meal_planner.memory")
_BACKGROUND_MEMORY_TASKS: set[asyncio.Task[None]] = set()


class SqliteMemoryService(BaseMemoryService):
    """Persistent local ADK BaseMemoryService backed by SQLite with PII redaction & async I/O."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._db_path = db_path
        init_db(db_path)

    def _write_entries_sync(
        self,
        app_name: str,
        user_id: str,
        session_id: str,
        entries: list[tuple[str, str, str, str, str, str]],
    ) -> None:
        with get_connection(self._db_path) as conn:
            conn.execute(
                "DELETE FROM user_memories WHERE app_name = ? AND user_id = ? AND session_id = ?",
                (app_name, user_id, session_id),
            )
            conn.executemany(
                """
                INSERT INTO user_memories (app_name, user_id, session_id, author, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                entries,
            )

    def _query_entries_sync(self, app_name: str, user_id: str) -> list[dict[str, str]]:
        with get_connection(self._db_path) as conn:
            rows = conn.execute(
                """
                SELECT author, content, created_at
                FROM user_memories
                WHERE app_name = ? AND user_id = ?
                ORDER BY id DESC
                LIMIT 100
                """,
                (app_name, user_id),
            ).fetchall()
        return [dict(r) for r in rows]

    async def add_session_to_memory(self, session: Session) -> None:
        """Scrub PII and asynchronously persist meaningful session utterances to SQLite."""
        now = datetime.now(UTC).isoformat()
        entries: list[tuple[str, str, str, str, str, str]] = []
        for ev in session.events:
            if not ev.content or not ev.content.parts:
                continue
            raw_text = " ".join(p.text.strip() for p in ev.content.parts if p.text).strip()
            if not raw_text or len(raw_text) < 4:
                continue
            scrubbed_text = redact_pii(raw_text)
            author = ev.author or (ev.content.role or "user")
            entries.append(
                (session.app_name, session.user_id, session.id, author, scrubbed_text, now)
            )

        if not entries:
            return

        await asyncio.to_thread(
            self._write_entries_sync,
            session.app_name,
            session.user_id,
            session.id,
            entries,
        )
        log_structured(
            _logger,
            logging.INFO,
            "memory_persisted",
            "Persisted PII-redacted session entries to cross-session memory.",
            user_id=session.user_id,
            session_id=session.id,
            entry_count=len(entries),
        )

    async def search_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        query: str,
    ) -> SearchMemoryResponse:
        """Asynchronously recall relevant prior session memories for user_id."""
        tokens = {
            t for t in re.findall(r"[a-z0-9_]+", query.lower()) if len(t) >= 3
        }
        rows = await asyncio.to_thread(self._query_entries_sync, app_name, user_id)

        scored: list[tuple[int, MemoryEntry]] = []
        for r in rows:
            content_l = r["content"].lower()
            overlap = sum(1 for tok in tokens if tok in content_l)
            is_user_fact = r["author"] == "user" and any(
                kw in content_l
                for kw in (
                    "celiac", "gluten", "allergy", "allergic", "blood pressure",
                    "sodium", "vegetarian", "vegan", "prefer", "like", "hate",
                    "dislike", "beginner", "advanced", "easy", "spicy", "eggplant",
                )
            )
            score = overlap + (2 if is_user_fact else 0)
            if score > 0 or not tokens:
                scored.append(
                    (
                        score,
                        MemoryEntry(
                            content=types.Content(
                                role="user" if r["author"] == "user" else "model",
                                parts=[types.Part.from_text(text=r["content"])],
                            ),
                            author=r["author"],
                            timestamp=r["created_at"],
                        ),
                    )
                )

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return SearchMemoryResponse(memories=[m for _, m in scored[:8]])


async def _persist_memory_in_background(callback_context: CallbackContext) -> None:
    """Background coroutine that sends session events to the configured MemoryService."""
    try:
        await callback_context.add_session_to_memory()
    except ValueError:
        log_structured(
            _logger,
            logging.DEBUG,
            "memory_service_unconfigured",
            "No memory service attached to runner; skipping background memory consolidation.",
        )
    except Exception as exc:
        log_structured(
            _logger,
            logging.WARNING,
            "memory_persist_failed",
            "Background memory consolidation failed.",
            error_type=type(exc).__name__,
            error=str(exc),
        )


async def generate_memories_callback(callback_context: CallbackContext) -> None:
    """After-agent callback that schedules non-blocking background memory consolidation."""
    task = asyncio.create_task(_persist_memory_in_background(callback_context))
    _BACKGROUND_MEMORY_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_MEMORY_TASKS.discard)
    return None


async def flush_background_memory_tasks() -> None:
    """Await all pending background memory consolidation tasks (useful in tests & shutdown)."""
    if _BACKGROUND_MEMORY_TASKS:
        await asyncio.gather(*list(_BACKGROUND_MEMORY_TASKS), return_exceptions=True)
