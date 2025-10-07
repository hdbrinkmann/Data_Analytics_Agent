4PLAN Dashboard AI Chat Analysis – Backend API and Architecture

Status
- Backend: working MVP in a single FastAPI module (app/main.py), aligned with Technical Spec v0.2
- Frontend: minimal in-app HTML test UI at GET /ui (for API verification only)

Overview
This service lets you:
- Upload a structured Excel workbook (.xlsx) or a Parquet workbook ZIP with manifest
- Profile worksheets and columns (row counts, types, basic stats, byte sizes)
- Ask natural-language questions about the data
- Get either:
  - Direct Python/DuckDB results (tables/charts), or
  - An LLM narrative (optionally over compacted data produced by Python)

Language policy (strict)
- No hardcoded word lists, stopwords, synonyms, or month-name maps.
- Language detection, term understanding, and disambiguation are done by the LLMs.
- The only allowed domain alias source is the workbook’s BUDDY_INFO sheet (if present).
- Unicode strings are preserved. Disambiguation/narratives are in the user’s language.

Key concepts
- Byte budget cap: MAX_CONTENT_SIZE_BYTES controls the strict cap for external data serialized into LLM prompts. The code uses ~90% soft headroom to avoid overruns.
- Deterministic routing: Coordinator logic chooses one of four answer modes based on intent and budget:
  1) LLM_full: narrative using small context directly (under budget)
  2) LLM_compression: Python computes compact aggregates/outliers first, then LLM composes narrative
  3) DirectTable: Python/SQL returns a table artifact
  4) DirectChart: Python/plotly returns a chart artifact

Quickstart

Requirements
- Python 3.11+
- pip install -r requirements.txt

Environment variables (.env recommended)
Required
- SCW_API_KEY or SCW_ACCESS_KEY/SCW_SECRET_KEY
- SCW_ENDPOINT (e.g., https://api.scaleway.ai/v1)
- LLM_MODEL (e.g., mistral-large-latest or provider-specific)
- FAST_MODEL (e.g., mistral-small-latest)
- MAX_CONTENT_SIZE_BYTES (e.g., 200000)

Optional
- LOG_LEVEL (default INFO)
- SANDBOX_ENABLED=true|false (default true), SANDBOX_CPU_SECS, SANDBOX_MEM_MB
- COMPRESSION_PLANNER_ENABLED=true|false (default true)
- REQUIREMENTS_PLANNER_ENABLED=true|false (default true)
- HEURISTIC_FALLBACK_ENABLED=true|false (default false)
- SCW_DEFAULT_PROJECT_ID / SCW_DEFAULT_ORGANIZATION_ID

Run the server
- Local run:
  - python -m uvicorn app.main:app --reload
- Built-in minimal test UI:
  - Open http://localhost:8000/ui

Repository layout (current)
- app/main.py: all FastAPI endpoints, session registry, routing and modes, Scaleway LLM calls, sandbox, and minimal test UI
- Excel/: sample Excel workbook(s)
- scripts/: utilities (e.g., parquet packaging)
- Specs/: Technical Spec and Analysis Plan
- requirements.txt

Data ingestion and sessions

Session model
- Each upload creates a new workbookId and in-memory DuckDB connection
- Each sheet is registered as a namespaced DuckDB table/view: {workbookId}__{SheetName} (spaces → underscores)
- Sessions hold:
  - Profiles (SheetProfile[]) with column stats and byte_size
  - buddy_info mapping from BUDDY_INFO sheet (if found)
  - Registered table/view names
  - Temp paths (e.g., for extracted parquet zip) for cleanup on destroy

Excel upload (.xlsx)
- Endpoint: POST /upload
- Parses all sheets via pandas/openpyxl, registers as DuckDB tables, profiles sheets
- BUDDY_INFO sheet is auto-detected case-insensitively and parsed into a {sheet: information} mapping

Parquet ZIP upload
- Endpoint: POST /upload_parquet_zip
- Accepts a ZIP with:
  - manifest.json: { "format":"4plan.workbook.parquet.v1", "sheets":[{ "name": "...", "file": "sheets/Name.parquet" }], "metadata": { "buddy_info": { "worksheets": { "SheetA": "..." }}}}
  - sheets/*.parquet
- Creates DuckDB views using read_parquet(...) without loading all data into memory, then profiles the sheets
- Returns the same contract as /upload

API reference

Health and diagnostics
- GET /health
  - Returns configured models and budget limits
- GET /llm_status?model=fast|llm
  - Probes Scaleway /chat/completions with Authorization-only headers and reports HTTP status
  - Helps validate credentials/endpoint without running a full chat

Runtime config (in-memory)
- GET /config
  - Returns: max_content_size_bytes, llm_model, fast_model, token_source, scw_endpoint, planner flags
- POST /config
  - Body (partial updates allowed):
    - { "max_content_size_bytes": 150000, "scw_api_key": "...", "llm_model": "...", "fast_model": "...", "scw_endpoint": "...", "compression_planner_enabled": true|false, "requirements_planner_enabled": true|false }
  - Changes are in-memory only (non-persistent)

Upload workbook
- POST /upload (multipart/form-data)
  - Field: file (.xlsx)
  - Response:
    - { "workbookId": "abc123", "profileSummary": { "sheetCount": n, "sheets": [...], "hasBuddyInfo": true|false, "ingestionMs": ms } }
- POST /upload_parquet_zip (multipart/form-data)
  - Field: file (.zip with manifest.json + sheets/*.parquet)
  - Response: same as /upload

Profile
- GET /profile/{workbookId}
  - Response:
    - { "workbookId": "...", "sheets": [ { "sheet": "Name", "row_count": N, "columns": [{ name, dtype, unit?, cardinality?, min?, max?, null_pct?, example_values:[] }], "byte_size": B }, ... ], "buddy_info": { "Sheet": "info", ... } }

Chat
- POST /chat/{workbookId}
  - Body:
    - { "message": "Your question, any language", "modeOverride": "DirectTable|DirectChart|LLM_full|LLM_compression" (optional) }
  - Response:
    - {
        "answerMarkdown": "...",
        "provenance": { "sheets": [...], "columns": [...], "joins": [], "confidences": {} },
        "artifacts": [ { "type":"table", "columns":[...], "rows":[...] } | { "type":"chart", "format":"html", "html":"..." } ]?,
        "decisions": {
          "intent":"narrative|table|chart",
          "mode":"DirectTable|DirectChart|LLM_full|LLM_compression",
          "size_bytes": <sum of selected sheet byte_size>,
          "limit": <MAX_CONTENT_SIZE_BYTES>,
          "relevant_sheets":[...],
          "question":"...",
          "match_strategy":"llm|heuristic",
          "matches": { "Sheet":[ "Column", ... ] },
          "compression_bytes": <bytes of compressed payload?>,
          "model_used": <actual model used for narrative if fallback occurred?>
        }
      }

Debug logs and metrics
- GET /debug/{workbookId}?since={seq}&stage={stage?}
  - Returns structured JSON log lines (ring buffer) for the session
- DELETE /debug/{workbookId}
  - Clears the session’s ring buffer (dev only)
- GET /metrics
  - Returns aggregated counters, per-stage avg latencies, route distribution
- POST /metrics/reset
  - Resets metrics (dev only)

Minimal test UI (not the primary use-case)
- GET /ui
  - Single-page HTML to:
    - Upload workbook, adjust runtime config (budget, SCW key, endpoint)
    - See profile
    - Ask questions and preview answer/artifacts
    - View logs/metrics
  - This UI exists solely for manual API testing and validation. The core use-case is API-first.

End-to-end flow (high level)

1) Upload and profile
- Client uploads a workbook via POST /upload or /upload_parquet_zip
- Server registers each sheet as a DuckDB table/view and computes:
  - Row counts, basic column statistics, and byte_size per sheet
  - buddy_info mapping from BUDDY_INFO worksheet (if present)
- Client can inspect GET /profile/{workbookId}

2) Ask a question
- Client sends POST /chat/{workbookId} with natural-language message
- Coordinator selects relevant sheets and columns and chooses an answer mode:
  - Intent detection: lightweight heuristic (table vs chart vs narrative)
  - Matching: LLM-first matching of sheets/columns using FAST_MODEL over provided metadata; optional explicit column mentions extracted from the message; optional heuristic fallback via flag (language-agnostic)
  - Size guard: sum of relevant sheet byte_size vs MAX_CONTENT_SIZE_BYTES
  - Mode selection: 
    - DirectTable/DirectChart for explicit tabular/chart requests
    - LLM_full if context fits under budget
    - LLM_compression if over budget (Python compaction first)

3) Execute selected path
- DirectTable:
  - Build a ScriptSpec (x=category, y=measure; top-k ascending)
  - Generate parameterized SQL and execute in DuckDB
  - Shape results in a small Python sandbox (no network, CPU/mem limits) and return as table artifact
- DirectChart:
  - ScriptSpec with VisualizationSpec
  - Execute SQL in DuckDB, render plotly bar chart, return as HTML artifact
- LLM_full:
  - Collect a compact per-sheet payload (summaries + small heads) under budget
  - Call LLM_MODEL with language auto-detection; fallback to FAST_MODEL on 403 if needed
- LLM_compression:
  - Option A: Requirements planner (FAST model) → limited aggregate/join tasks → execute in DuckDB → compressed payload
  - Option B: Compression menu planner (FAST model) → choose snippets under soft budget → materialize
  - Option C: Deterministic compression packer as fallback
  - Validate payload shape in sandbox; call LLM to compose narrative

4) Respond
- Always include provenance and decisions (intent, mode, budget details)
- Artifacts may include first table or chart for inspection

Security and sandbox
- Heavy computation is done with DuckDB SQL over per-session tables/views
- Minimal sandboxed Python for shaping/validation only:
  - No network (sockets disabled)
  - CPU/memory limits via RLIMIT
  - Very small import whitelist (no arbitrary imports)
- No external DB connections; no cross-session access
- Parquet ZIP extraction paths are recorded and cleaned up on session destroy

Agent and node design (as implemented)
- Coordinator (single endpoint controller) orchestrates the flow; in code, this is centralized in POST /chat/{workbookId} with helpers
- Nodes reflected in functions:
  - ParseUserQuery → _detect_intent, explicit column extraction
  - SelectWorksheetsAndColumns → _llm_match, _llm_pick_sheets/columns, explicit column hints, optional _heuristic_match
  - DecideToolPolicy (routing) → budget check and mode choice
  - PrepareDataForLLM → _collect_llm_payload or compaction builders/planners
  - PythonCompressionSpecAgent + PythonCodegenAgent → _build_*_spec helpers + SQL template rendering and plan materialization
  - ExecutePython (sandbox) → _sandbox_run for shaping and validation
  - ComposeAnswer → _call_llm with language auto-detection and narrative prompts
- Provenance and decisions are assembled last and returned with results/artifacts

Contracts and examples

DTOs (responses are Pydantic models)
- UploadResponse: { workbookId, profileSummary }
- ProfileResponse: { workbookId, sheets: SheetProfile[], buddy_info }
- ChatRequest: { message: string, modeOverride?: string }
- ChatResponse: { answerMarkdown, provenance, artifacts?, decisions }
- DebugLog record: { seq, ts, workbookId, stage, event, level, details, metrics, payload_bytes?, mode?, confidences? }

Example: Upload (xlsx)
curl -X POST http://localhost:8000/upload \
  -F "file=@Excel/Forecast_zu_Plan_Entgelt.xlsx"

Response
{
  "workbookId": "8f1a1df5...",
  "profileSummary": {
    "sheetCount": 5,
    "sheets": ["Abweichungsursachen", "Abweichung pro Bereich", "..."],
    "hasBuddyInfo": true,
    "ingestionMs": 842
  }
}

Example: Profile
curl http://localhost:8000/profile/8f1a1df5...

Response (truncated)
{
  "workbookId": "8f1a1df5...",
  "sheets": [
    {
      "sheet": "Abweichung pro Bereich",
      "row_count": 42,
      "columns": [
        { "name": "Bereich", "dtype": "object", "cardinality": 7, "example_values": ["A","B","C"], "null_pct": 0.0 },
        { "name": "Abw. %", "dtype": "float64", "min": -0.22, "max": 0.14, "null_pct": 0.02, "example_values": ["-0.1","0.02","..."] }
      ],
      "byte_size": 12345
    }
  ],
  "buddy_info": {
    "Abweichung pro Bereich": "Short description and alias hints …"
  }
}

Example: Chat (auto mode)
curl -X POST http://localhost:8000/chat/8f1a1df5... \
  -H "Content-Type: application/json" \
  -d '{ "message": "Top 5 Bereiche mit negativer Abweichung %" }'

Response (truncated)
{
  "answerMarkdown": "Direct Python table preview ...",
  "provenance": { "sheets": ["Abweichung pro Bereich"], "columns": ["Bereich","Abw. %"], "joins": [] },
  "artifacts": [
    { "type": "table", "columns": ["Bereich", "Abw. %"], "rows": [["X",-0.12],["Y",-0.10], ...] }
  ],
  "decisions": {
    "intent": "table",
    "mode": "DirectTable",
    "size_bytes": 18342,
    "limit": 200000,
    "relevant_sheets": ["Abweichung pro Bereich"],
    "match_strategy": "llm",
    "matches": { "Abweichung pro Bereich": ["Bereich","Abw. %"] }
  }
}

Example: LLM status probe
curl http://localhost:8000/llm_status
{"configured": true, "endpoint": "https://api.scaleway.ai/v1/chat/completions", "model": "mistral-...", "results":[{"status":200,"ok":true}]}

UI (for testing the API only)
- Load http://localhost:8000/ui
  - Upload .xlsx or .parquet.zip (drag & drop supported)
  - Apply budget and Scaleway config in memory via /config
  - Ping /health and /llm_status
  - Ask questions and preview results/artifacts
  - Inspect per-session logs (GET /debug/{workbookId}) and metrics

Scaleway configuration notes
- Auth precedence: SECRET_KEY > ACCESS_KEY > API_KEY
- Headers:
  - Authorization: Bearer <token>
  - Optional scoping: X-Project-Id, X-Organization-Id
- Runtime config supports updating the API key and endpoint in memory via POST /config

Budgeting and compaction
- MAX_CONTENT_SIZE_BYTES is a hard cap for serialized data injected into LLM prompts
- The service targets ~90% soft limit for safety
- If LLM_full exceeds budget, the coordinator switches to LLM_compression:
  - Computes top-k, schema stats, and aggregates under the soft limit
  - Validates compressed payload in sandbox
  - Calls the LLM to write a narrative over compacted context

Security checklist
- No network access in sandbox
- CPU/memory limits enforced for sandboxed shaping
- Parameterized/templated SQL (no direct user string concatenation in queries)
- Per-session in-memory DuckDB (optionally with temp views for Parquet ZIP); no external DB
- Best-effort cleanup of temp artifacts on session destroy

Limitations and roadmap
- Current code is a monolithic FastAPI module; the spec outlines a modular layout (routes/services/core). This README follows the spec’s contracts; paths not yet implemented at route-level (e.g., /artifact/{id}) are noted as future work.
- Matching and routing are minimal but LLM-first and language-agnostic, with optional heuristic fallback disabled by default.
- Charting supports a basic bar chart path; more visualization types can be added via VisualizationSpec.

Development tips
- To run with a sample: POST /upload_sample or click “Use sample” in /ui
- Inspect logs via GET /debug/{workbookId}?since=...
- If models/endpoint change, POST /config and re-check GET /llm_status

Compliance with .clinerules
- No hardcoded word lists or language-specific regexes are used for matching or selection logic.
- All semantic understanding and language generation are deferred to LLMs and workbook-provided BUDDY_INFO.
