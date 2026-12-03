# L200 Meal Planner — Grocery Store Recipe Planner & Shopping List Agent

A production-structured **Google ADK 2.0** (`google.adk.workflow.Workflow`) agentic workflow for a hypothetical grocery store that helps customers plan healthy meals, compute exact nutritional facts, enforce hard dietary/allergen safety constraints, and build purchase-ready shopping lists grounded in store inventory.

Scaffolded and enhanced with **`agents-cli`** (`adk_python`, `--deployment-target cloud_run`, `--session-type cloud_sql`, `--cicd-runner github_actions`) and documented in [.agents-cli-spec.md](.agents-cli-spec.md) and [docs/design_document.md](docs/design_document.md) ([HTML with Mermaid diagrams](docs/design_document.html)).

## Architecture & AgentOps Highlights (5 Core Areas)

1. **Tool & Interface Design (`app/tools/`, `app/schemas.py`)**
   - Deterministic SQLite-backed tools with comprehensive Google-style docstrings, descriptive action names (`upsert_user_preference`, `check_dietary_compliance`, `build_shopping_list`, `confirm_and_save_meal_order`), strict Pydantic v2 I/O schemas (`RecipeDraft`, `NutritionSummary`, `ShoppingListResult`), and guided error returns (`recovery_hint`) so the LLM can self-correct without crashing.
2. **Context & Memory (`app/agent.py`, `app/memory.py`, `app/prompts/`, `app/app_utils/services.py`)**
   - Version-controlled system prompts (`app/prompts/*.v1.md`) defining clear persona, domain rules, and safety constraints.
   - Token-based **history compaction** via ADK `EventsCompactionConfig` (`token_threshold=24000`, `event_retention_size=6`, `LlmEventSummarizer`).
   - Persistent cross-session state via SQLite `DatabaseSessionService` locally and **Cloud SQL PostgreSQL** (`asyncpg`) on Cloud Run, plus structured user profiles (`users`, `user_dietary_constraints`, `user_preferences`).
   - Non-blocking **async background memory consolidation** (`asyncio.create_task` + `asyncio.to_thread`) backing `SqliteMemoryService` (`PreloadMemoryTool` + `generate_memories_callback`), cleanly swappable to Gemini platform Memory Bank.
3. **Orchestration & Logic (`app/workflow.py`, `app/plugins.py`)**
   - ADK 2.0 graph `Workflow` DAG combining scoped `LlmAgent`s (`meal_discovery_agent`, `recipe_author_agent`) with deterministic `FunctionNode`s and a bounded self-healing allergen retry loop.
   - **Strategic model routing** (`select_model_for_task`) separating latency-optimized discovery/summarization (`FAST_MODEL_NAME`) from complex multi-constraint dietary recipe authoring (`PLANNING_MODEL_NAME`).
   - Runner-wide `DietarySafetyPlugin(BasePlugin)` enforcing hard allergen blocking + non-medical-advice disclaimers.
   - Explicit **Human-in-the-Loop (HITL)** stops via `ResumabilityConfig(is_resumable=True)`, 3 gated workflow stages (Meal Selection, Serving Sizing, Shopping List Review/Deselection), and `FunctionTool(confirm_and_save_meal_order, require_confirmation=True)`.
4. **Observability & Tracing (`app/observability.py`, `app/logging_utils.py`, `app/security.py`, `app/plugins.py`)**
   - Structured JSON logging (`StructuredJsonFormatter`, Cloud Logging compatible) across all lifecycle hooks.
   - Explicit **Intent vs. Outcome capture** in `ObservabilityPlugin` (`before_tool_callback` intent paired with `after_tool_callback` outcome/status/duration, plus model intent/outcome).
   - Distributed **OpenTelemetry tracing** (`invoke_workflow`, `invoke_node`, `node.*`, `workflow.state_transition`, `generate_content`, `execute_tool`) exported to `logs/traces.jsonl`, optional local OTLP (`OTEL_EXPORTER_OTLP_ENDPOINT`), and Cloud Trace.
   - Active **PII redaction** (`app/security.py`, with optional Google Cloud DLP hook) scrubbing phone numbers, emails, SSNs, cards, and secrets from logs, traces, and cross-session memory prior to storage.
5. **Infrastructure & CI/CD (`deployment/terraform/`, `.github/workflows/`, `app/app_utils/secrets.py`, `tests/`)**
   - **Infrastructure as Code:** Full Terraform configurations for Cloud Run, Cloud SQL, Secret Manager, GCS completion logs, BigQuery telemetry, and Workload Identity Federation (`deployment/terraform/single-project/` and `deployment/terraform/cicd/`), scaffolded with `agents-cli scaffold enhance`.
   - **CI/CD Pipelines:** GitHub Actions workflows (`.github/workflows/pr_checks.yaml`, `staging.yaml`, `deploy-to-prod.yaml`).
   - **Secure Secret Management:** Zero hardcoded keys; Cloud Run injects `DB_PASS` from Google Cloud Secret Manager (`secret_key_ref`) and `app/app_utils/secrets.py` integrates `google-cloud-secret-manager` with local `.env` fallback.
   - **Automated Tests & Evals:** Deterministic pytest suite (`tests/unit/`), live integration & load tests (`tests/integration/`, `tests/load_test/`), and `agents-cli eval` golden datasets + LLM-as-judge/safety thresholds (`tests/eval/`).

## Project Structure

```text
.
├── .github/workflows/           # GitHub Actions CI/CD (pr_checks, staging, deploy-to-prod)
├── app/
│   ├── agent.py                 # ADK App + Workflow + EventsCompactionConfig + Plugins
│   ├── workflow.py              # ADK 2.0 graph Workflow DAG + Strategic Model Routing
│   ├── schemas.py               # Strict Pydantic v2 I/O & state schemas
│   ├── plugins.py               # DietarySafetyPlugin & ObservabilityPlugin (Intent vs. Outcome)
│   ├── memory.py                # Async SqliteMemoryService (PII-redacted) + background callback
│   ├── security.py              # Active PII & secret redaction (+ optional Cloud DLP hook)
│   ├── logging_utils.py         # Structured JSON logging (Cloud Logging compatible)
│   ├── observability.py         # PII-safe OpenTelemetry JSONL + OTLP HTTP exporter
│   ├── fast_api_app.py          # FastAPI + ADK Web + A2A server
│   ├── app_utils/               # Shared Cloud SQL/SQLite services, Secret Manager, A2A wiring
│   ├── db/                      # SQLite connection helper & migration runner
│   ├── prompts/                 # Version-controlled system prompts (*.v1.md)
│   └── tools/                   # Deterministic profile, catalog, nutrition, safety, shopping tools
├── data/
│   ├── migrations/001_init.sql  # Version-controlled SQLite DDL
│   └── seed.py                  # Idempotent seeder (76 SKUs + 1:1 nutrition + inventory + users)
├── deployment/terraform/        # Terraform IaC (single-project + CI/CD WIF/Cloud Run/Cloud SQL/SM)
├── docs/                        # 5-area ADK 2.0 design document (Markdown + HTML w/ Mermaid)
├── tests/
│   ├── unit/                    # Deterministic unit & AgentOps rubric verification tests
│   ├── integration/             # Live stream & FastAPI/A2A tests
│   ├── eval/                    # agents-cli eval datasets & config (response quality + safety)
│   └── load_test/               # Locust load test suite
├── agents-cli-manifest.yaml     # agents-cli project manifest
├── Dockerfile                   # Cloud Run container image
└── pyproject.toml               # uv-managed dependencies (google-adk >= 2.12)
```

## Quick Start

### 1. Install Dependencies (`uv`)
```bash
uv sync --dev --extra lint
```

### 2. Configure Local Credentials (`.env`)
Copy `.env.example` to `.env` (gitignored) and configure either:
- **Vertex AI / Gemini platform:** Set `GOOGLE_CLOUD_PROJECT=<your-gcp-project>`, `GOOGLE_CLOUD_LOCATION=global`, `GOOGLE_GENAI_USE_ENTERPRISE=true`, **or**
- **Google AI Studio:** Comment out the `GOOGLE_*` lines and set `GEMINI_API_KEY=<your-key>`.

Optional model routing overrides:
```bash
FAST_MODEL_NAME=gemini-3.8-flash
PLANNING_MODEL_NAME=gemini-3.8-flash   # or a Pro model for heavier recipe reasoning
```

### 3. Seed the Store SQLite Database
```bash
uv run python data/seed.py
```

### 4. Run Deterministic Unit Tests & Lint
```bash
uv run pytest tests/unit -v
uv run ruff check app data tests/unit
```

### 5. Run the Agent, Playground & Evaluations (`agents-cli`)
```bash
# Quick CLI smoke test
agents-cli run "Hello!"

# Interactive ADK Web UI
agents-cli playground

# Automated evaluation suite
agents-cli eval run --qps 1
```

### 6. Provision Cloud Infrastructure & Deploy (`agents-cli` + Terraform)
```bash
# Provision Cloud Run, Cloud SQL, Secret Manager, and telemetry via Terraform
agents-cli infra single-project --project <your-gcp-project> --region us-east1

# Deploy container to Cloud Run
agents-cli deploy
```
