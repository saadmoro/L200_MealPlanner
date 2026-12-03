# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Process-wide ADK session, artifact, and memory services shared by every serving surface.

Registered under ``shared://`` so the ADK web routes, the A2A path, and the
reasoning_engine adapter share one instance: a session created on any surface
is visible to the others.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path
from urllib.parse import quote_plus

from google.adk.artifacts import GcsArtifactService, InMemoryArtifactService
from google.adk.cli.service_registry import get_service_registry
from google.adk.cli.utils.service_factory import create_session_service_from_options

from app.app_utils.secrets import resolve_db_password
from app.memory import SqliteMemoryService

SESSION_SERVICE_URI = "shared://session"
ARTIFACT_SERVICE_URI = "shared://artifact"
MEMORY_SERVICE_URI = "shared://memory"

_AGENT_DIR = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)


def _build_cloud_sql_uri() -> str | None:
    """Build an asyncpg PostgreSQL URI when Cloud Run injects Cloud SQL & Secret Manager vars."""
    instance_conn = os.environ.get("INSTANCE_CONNECTION_NAME")
    db_user = os.environ.get("DB_USER")
    db_name = os.environ.get("DB_NAME")
    if not (instance_conn and db_user and db_name):
        return None
    db_pass = resolve_db_password() or ""
    encoded_pass = quote_plus(db_pass)
    return (
        f"postgresql+asyncpg://{db_user}:{encoded_pass}@/{db_name}"
        f"?host=/cloudsql/{instance_conn}"
    )


@functools.cache
def get_session_service():
    """Process-wide session service: Cloud SQL in Cloud Run, Agent Engine in GCP, SQLite locally."""
    if os.environ.get("USE_IN_MEMORY_SESSION", "").lower() == "true":
        from google.adk.sessions.in_memory_session_service import InMemorySessionService

        return InMemorySessionService()

    if uri := os.environ.get("SESSION_SERVICE_URI"):
        return create_session_service_from_options(
            base_dir=_AGENT_DIR, session_service_uri=uri
        )

    if cloud_sql_uri := _build_cloud_sql_uri():
        return create_session_service_from_options(
            base_dir=_AGENT_DIR, session_service_uri=cloud_sql_uri
        )

    if agent_engine_id := os.environ.get("GOOGLE_CLOUD_AGENT_ENGINE_ID"):
        from google.adk.sessions.vertex_ai_session_service import VertexAiSessionService

        return VertexAiSessionService(
            project=os.environ.get("GOOGLE_CLOUD_PROJECT"),
            location=os.environ.get("GOOGLE_CLOUD_AGENT_ENGINE_LOCATION")
            or os.environ.get("GOOGLE_CLOUD_LOCATION"),
            agent_engine_id=agent_engine_id,
        )

    # Local prototype default: persistent SQLite sessions
    sessions_db = Path(_AGENT_DIR) / "data" / "adk_sessions.db"
    sessions_db.parent.mkdir(parents=True, exist_ok=True)
    return create_session_service_from_options(
        base_dir=_AGENT_DIR,
        session_service_uri=f"sqlite+aiosqlite:///{sessions_db}",
    )


@functools.cache
def get_artifact_service():
    """Process-wide artifact service: GCS when a bucket is set, else in-memory."""
    if bucket := os.environ.get("LOGS_BUCKET_NAME"):
        return GcsArtifactService(bucket_name=bucket)
    return InMemoryArtifactService()


@functools.cache
def get_memory_service():
    """Process-wide cross-session memory service: Vertex Memory Bank in GCP, SQLite locally."""
    if agent_engine_id := os.environ.get("GOOGLE_CLOUD_AGENT_ENGINE_ID"):
        from google.adk.memory import VertexAiMemoryBankService

        return VertexAiMemoryBankService(
            project=os.environ.get("GOOGLE_CLOUD_PROJECT"),
            location=os.environ.get("GOOGLE_CLOUD_AGENT_ENGINE_LOCATION")
            or os.environ.get("GOOGLE_CLOUD_LOCATION"),
            agent_engine_id=agent_engine_id,
        )
    return SqliteMemoryService()


_registry = get_service_registry()
_registry.register_session_service("shared", lambda uri, **kw: get_session_service())
_registry.register_artifact_service("shared", lambda uri, **kw: get_artifact_service())
_registry.register_memory_service("shared", lambda uri, **kw: get_memory_service())
