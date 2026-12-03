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

"""Entrypoint exporting root_agent and ADK App for the Grocery Store Meal Planner."""

from google.adk.apps import App, ResumabilityConfig
from google.adk.apps.app import EventsCompactionConfig
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.models import Gemini

from app.observability import configure_local_otel
from app.plugins import DietarySafetyPlugin, ObservabilityPlugin
from app.workflow import build_meal_planner_workflow, select_model_for_task

# Preserve scaffolded default Gemini model; support strategic routing via env vars
MODEL = "gemini-3.8-flash"
FAST_MODEL = select_model_for_task("discovery", default_model=MODEL)
PLANNING_MODEL = select_model_for_task("recipe_planning", default_model=MODEL)
SUMMARIZER_MODEL = select_model_for_task("summarization", default_model=MODEL)

# Initialize PII-safe OpenTelemetry tracing (JSONL + optional OTLP HTTP)
configure_local_otel()

# Keep in sync with create_params.root_agent_name in agents-cli-manifest.yaml
root_agent = build_meal_planner_workflow(
    model_name=MODEL,
    root_agent_name="meal_planner",
    fast_model_name=FAST_MODEL,
    planning_model_name=PLANNING_MODEL,
)

# Token-based context compaction to prevent context bloat on multi-turn meal sessions
events_compaction_config = EventsCompactionConfig(
    token_threshold=24000,
    event_retention_size=6,
    summarizer=LlmEventSummarizer(llm=Gemini(model=SUMMARIZER_MODEL)),
)

app = App(
    root_agent=root_agent,
    name="app",
    resumability_config=ResumabilityConfig(is_resumable=True),
    events_compaction_config=events_compaction_config,
    plugins=[
        DietarySafetyPlugin(),
        ObservabilityPlugin(),
    ],
)
