# 4PLAN Dashboard AI Chat Analysis – Comprehensive Plan

Version: 0.2  
Owner: 4PLAN
Status: Draft

1) Executive Summary

Objective
Build an Angular web application with a Python backend (LangChain + LangGraph) that allows users to upload a well-structured Excel workbook and ask natural-language questions about the data. The system should:
- Understand worksheet structures and column semantics (with help from BUDDY_INFO).
- Robustly match user terms to worksheets/columns even if users don’t use exact names.
- LLM-driven answer planning with four modes selected by the CoordinatorAgent:
  a) LLM with full data (under MAX_CONTENT_SIZE_BYTES),
  b) LLM with Python for compression or calculation of specific data (spec-and-codegen pipeline),
  c) Direct Python output (table),
  d) Direct Python output (chart).
- Two-stage execution: first select the mode using question intent, per-sheet relevance, and size/budget signals; then, if “LLM with Python compression” is chosen, a PythonCompressionSpecAgent drafts ScriptSpecs and a separate PythonCodegenAgent generates the scripts before context assembly.

Scope Highlights
- Follow-up questions supported, preserving context and provenance.
- Strict external context budget: MAX_CONTENT_SIZE_BYTES (from .env) hard cap for serialized data injected into prompts; model context window is 252k tokens.
- Inference provider: Scaleway; models configured via .env (LLM_MODEL, FAST_MODEL).
- Deterministic, auditable routing: LLM (full) vs LLM (with Python compression) vs Direct Python (table) vs Direct Python (chart); decisions use intent, per-sheet relevance, and size; for compression the ScriptSpec→Codegen pipeline is explicit and logged.
- No Excel layout variability is expected (no merged headers, multi-row headers, hidden columns/rows); file generation is controlled upstream.

2) Assumptions and Constraints

Assumptions
- Excel is consistently structured: each worksheet contains exactly one tabular data region with a proper header row.
- A dedicated worksheet BUDDY_INFO provides per-worksheet descriptions and hints:
  - Columns: WORKSHEET, INFORMATION; can include synonyms/aliases and unit cues.
- No merged/multi-row headers; no hidden columns/rows; stable header names.
- Users may reference columns and worksheets using non-exact terms (synonyms, abbreviations, domain language).
- Data sizes can be large; thus, the external context (data) part of the LLM prompt content must remain under MAX_CONTENT_SIZE_BYTES (from .env).

Constraints
- External context budget: hard limit defined by MAX_CONTENT_SIZE_BYTES (from .env) for serialized data injected into prompts from Excel/Python results (use ~90% soft headroom)
- Model context window: 252k tokens
- Inference provider: Scaleway; primary LLM and FAST_MODEL configured via .env (e.g., SCW_API_KEY, SCW_ENDPOINT, LLM_MODEL, FAST_MODEL)
- Security: Python execution must be sandboxed with resource limits and no network access.
- Privacy: No external data egress unless explicitly enabled.
- Matching policy (v0.2): No curated word-lists/stopwords/synonym tables/month-name maps; the LLM is solely responsible for selecting relevant worksheets/columns. BUDDY_INFO (in the workbook) is the only allowed alias source.
- Optional fallback (v0.2): A data-driven heuristic fallback may be enabled via HEURISTIC_FALLBACK_ENABLED (default false); it must remain language-agnostic and never use curated word lists.
- Diagnostics (v0.2): Runtime configuration is adjustable via /config (GET/POST), and model reachability can be probed via /llm_status?model=fast|llm.

3) User Stories

- As an analyst, I upload an Excel workbook and ask:
  - “Give me a summary of the data and point out relevant risks and outliers.”
  - “What is the staff cost per FTE in actuals and plan per employee group?”
  - “What is the planned salary increase of Mr. Miller next year?”
- As a user, I ask follow-up questions referencing previous results.
- As a user, I want the system to understand my terms even if I don’t type exact column names.
- As a user, I want tables returned directly when appropriate and narrative explanations otherwise.
- As a user, I want the answer to cite which worksheets and columns were used.

4) Functional Requirements

Ingestion and Profiling
- Upload Excel (xlsx)
- Upload Parquet workbook ZIP (manifest.json + sheets/*.parquet) via POST /upload_parquet_zip
- Parse all worksheets and read headers and a uniform random sample of rows for type inference and profiling.
- Parse BUDDY_INFO to build hints and aliases (synonyms, units, KPI names).
- Create per-sheet/column profiles: dtype, units, cardinality, min/max, missing %, example values, and serialized byte size per worksheet/table for budget decisions.

Semantic Understanding and Matching
- Maintain a semantic catalog containing:
  - Canonical names, aliases (from BUDDY_INFO and heuristics), embeddings, fuzzy keys.
  - Column type and unit cues (currency, percentage, date).
- At query-time, use an LLM-based matcher (FAST_MODEL from .env) to translate user mentions (entities, metrics, filters) into actual worksheet/column names for Python generation; optionally combine with heuristic signals; record a confidence value.
- If multiple possible matches with similar scores, prompt the user for a quick disambiguation.

Worksheet Selection and Joinability
- Precompute potential joins across sheets:
  - Key detection (unique keys, foreign-key coverage).
  - Value overlap sketches (e.g., Jaccard/minhash) to discover joinable pairs.
- Select minimal set of worksheets/columns that satisfy the query.

Deterministic Routing and Size Guard
- CoordinatorAgent computes per-table sizes and the summed size of relevant worksheets, then makes the routing decision (LLM vs Direct Python).
- Intent classification: narrative summary vs KPI/aggregation vs explicit table request.
- Answer mode selection and execution:
  - Choose one of four modes: LLM (full), LLM (with Python compression), Direct Python (table), Direct Python (chart).
  - If LLM (full): include relevant data directly (subject to MAX_CONTENT_SIZE_BYTES).
  - If LLM (with Python compression): PythonCompressionSpecAgent drafts ScriptSpecs; PythonCodegenAgent implements them; execute, then include compact outputs in the LLM context.
  - If Direct Python (table/chart): execute computations; for chart, produce a VisualizationSpec (type, x, y, color, sort, top_k) before execution; optionally add a short LLM narrative referencing the artifact.
- Enforce MAX_CONTENT_SIZE_BYTES external context cap (from .env) by calculating payload bytes; prefer aggregates/top-k over raw rows.

Response Composition and Provenance
- Always include:
  - Data provenance (worksheets, columns, filters, joins).
  - Confidence scores for semantic matches (or disambiguation results).
  - Decisions enrichment (v0.2): decisions.model_used to indicate the actual model used for narrative/compression.
- Follow-up support:
  - Persist state (selected sheets/columns/filters/results) to enable drill-down.

5) Non-Functional Requirements

- Accuracy:
  - Numeric answers computed via Python/SQL should be 100% correct on the test suite.
  - Column/worksheet top-1 matching ≥ 95%, top-3 ≥ 99% on a labeled validation set.
- Performance:
  - Ingestion/profiling ≤ 3s for typical workbooks.
  - Most queries answered in ≤ 5–8s.
- Security:
  - Sandboxed Python execution with time, memory, and import whitelists; no network.
- Observability:
  - Structured logs for decisions, byte budgets, execution outcomes, and errors.
- Stability (v0.2):
  - Run the API server with ≥ 2 workers so /health remains responsive under load.
  - Sandbox subprocesses are daemonized and must be force-terminated on timeout to avoid orphaned CPU usage.

6) Data Ingestion and Profiling Design

Parsing
- Libraries: openpyxl for xlsx; pyxlsb can be added if needed.
- Determine row count and sample uniformly (e.g., 100–300 rows per sheet) to avoid bias from head rows.

Type Inference and Profiling
- Use pandas dtype + custom validators for:
  - Dates, currency, percentages, categorical detection (e.g., low cardinality string columns).
  - FTE normalization (treat as numeric ratio).
- Compute per-column stats: min, max, mean, null %, distinct ratio, quantiles.
- Persist to a profile store (JSON or SQLite/DuckDB meta tables).

BUDDY_INFO Utilization
- Extract per-worksheet INFORMATION; parse for:
  - Synonyms/aliases for key columns/metrics.
  - Units (currency/percent), grain (row-level entity like employee, transaction).
  - Domain-specific notes (e.g., plan vs actual definitions).

Storage for Fast Computation
- Per-session embedded engine (DuckDB in-memory):
  - Load/convert each worksheet to Arrow and register as a table in a per-session, in-memory DuckDB connection (scoped by workbookId or a unique namespace).
  - No cross-session persistence; each upload creates an isolated catalog; teardown removes all tables and closes the connection.
- Dual execution backends:
  - DuckDB SQL for heavy joins/group-bys/ranks/top-k with predicate/projection pushdown.
  - Pandas for small transforms/presentation shaping.
- Single source of truth:
  - Both backends read from the same per-session registry of tables created from the uploaded Excel file(s). No external or shared DB is used.

7) Semantic Matching System

Catalog Content

Policy update (v0.2): Matching is LLM-first and language-agnostic. Do not use curated synonym lists, stopwords, or lemmatization/stemming tables. Only BUDDY_INFO within the workbook may provide alias hints; any other normalization is limited to non-semantic tokenization (e.g., case/splitting) and data types/units.

- For each worksheet/column:
  - Canonical name, dtype, units, profile stats.
  - Alias set derived from:
    - BUDDY_INFO hints and domain lexicon (e.g., “Personnel Expense” ↔ “Staff Cost”).
    - Heuristics: lemmatization, stemming, common abbreviations (FTE, HC).
    - Case/wordpiece/snake/camel splits.
  - Embeddings for:
    - Column and alias strings.
    - BUDDY_INFO text snippets.

Signals for Matching (computed per user mention x column)
- Lexical: exact token match, contains, n-gram overlap.
- Fuzzy: normalized Levenshtein/Jaro-Winkler.
- Embedding: cosine similarity between mention and column/alias/BUDDY_INFO.
- Type compatibility: numeric/date/text alignment with intent.
- Unit compatibility: currency for “cost”, pct for “increase”, date for “next year”.
- Value evidence: filter tokens exist in sampled values (e.g., “Mr. Miller” is found in a person-name column).

Calibration and Thresholds
- Lightweight classifier (logistic regression or calibrated GBM) to map features → probability of correct match.
- Thresholding:
  - p ≥ 0.8: accept automatically.
  - 0.5 ≤ p < 0.8: prompt a short disambiguation (top 2–3 options).
  - p < 0.5: reject.

Entities and Time
- Person/entity resolution using fuzzy/embedding matching on categorical/text columns.
- Temporal expressions mapping (e.g., “next year”, “last quarter”) via a calendar helper.

8) Worksheet Selection and Join Graph

- Precompute join graph at ingest:
  - Identify potential keys via uniqueness and coverage.
  - Compute sample-based overlap to infer joinability between columns across sheets.
- Query-time:
  - Prefer single-sheet solutions.
  - Otherwise choose minimal join path satisfying required columns.
  - Record joins in provenance.

9) Decision Policy: Python vs LLM vs Direct Output

Intent Classification
- Summary/risk/outliers → LLM narrative using compacted context.
- KPI/aggregation/filter/join/ranking → Python/SQL.
- “Show/list/top N” table request → Direct Python output (tabular, optional plot).

Size Guard
- The agent first selects the answer mode (LLM narrative vs Direct Python) using intent, per-sheet relevance, and size/budget signals.
- For LLM: measure serialized bytes of the external context; if the sum of relevant worksheet sizes is ≤ MAX_CONTENT_SIZE_BYTES (from .env), include directly; if larger, run Python to filter/aggregate/compress under MAX_CONTENT_SIZE_BYTES and include the compact results; if compaction is insufficient to answer reliably, switch to Direct Python output and optionally use LLM only for a short narrative referencing the artifact.
- If > MAX_CONTENT_SIZE_BYTES (from .env):
  - First reduce by compaction: aggregates, top-k outliers, column summaries.
  - If still too large or narrative not critical, return Direct Python output and short explanation without sending the heavy data to the LLM.

10) Context Budgeting and Data Compaction

- Data representations prioritized by utility:
  1) Aggregates (group-bys, totals, variances).
  2) Top-k outliers/exemplars.
  3) Column and worksheet summaries (from BUDDY_INFO and profiles).
- Byte-budget manager:
  - Rank content chunks by relevance score × information gain.
  - Add until ~90% of MAX_CONTENT_SIZE_BYTES soft limit; keep ~10% headroom.

Pseudocode: Byte Budget Manager
```
chunks = rank_by_utility(relevant_aggregates, outliers, summaries)
payload, size = [], 0
soft_limit = int(MAX_CONTENT_SIZE_BYTES * 0.9)
for ch in chunks:
    b = bytes_len(serialize(ch))
    if size + b > soft_limit:
        continue
    payload.append(ch); size += b
if size == 0:
    return route_to_direct_python_output()
return payload
```

11) Agent Graph (LangGraph) Design

Coordinator agent
- A single CoordinatorAgent orchestrates sheet selection and routing: it determines which worksheets are required for the question, evaluates whether the LLM path is allowed under MAX_CONTENT_SIZE_BYTES, and decides between LLM narrative vs Direct Python output. This keeps the demo simple and auditable while still using LangGraph nodes internally.

Nodes
1) ParseUserQuery
   - Extract intent, metrics, entities, filters, time windows.
2) SelectWorksheetsAndColumns
   - LLM-based column matching using FAST_MODEL (from .env) to translate user mentions to actual worksheet/column names for Python generation; optionally combine with heuristics; record confidences.
3) DecideToolPolicy
   - Select answer mode: choose LLM narrative vs Direct Python based on intent, per-sheet relevance, and size/budget signals.
   - If LLM chosen: measure context bytes; if needed, run Python to produce compact aggregates under MAX_CONTENT_SIZE_BYTES; if compaction is insufficient, fall back to Direct Python output and optionally use LLM just for narrative over the Python artifact.
   - If Direct Python chosen: execute the computation and render table/plot.
4) PrepareDataForLLM
   - Compute aggregates/outliers/summaries; run byte-budget manager.
5) PythonCompressionSpecAgent and PythonCodegenAgent
   - For modes requiring Python compression or Direct Python, first produce ScriptSpecs (inputs: worksheets/columns/filters/joins; operations: group-bys/aggregations/outliers; expected output shape; size estimate; validation checks).
   - A separate PythonCodegenAgent turns each ScriptSpec into code using the constrained utility layer:
     - Backend selection per ScriptSpec: either parameterized SQL targeting the per-session, in-memory DuckDB connection, or pure pandas operations.
     - SQL, when used, is executed only against the per-session embedded DuckDB (no external database). Queries are parameterized/templates derived from ScriptSpecs to avoid injection and ensure auditability.
     - For chart mode, include a VisualizationSpec (type, x, y, color, sort, top_k).
6) ExecutePython (Sandbox)
   - Enforce time/memory limits, whitelisted imports, no network.
   - Return DataFrames/tables/plots + metadata.
7) ComposeAnswer
   - Draft natural language using results or compacted context; attach provenance.
8) FollowUpState
   - Persist selections, filters, joins, and results for follow-ups.

Control Flow
- Success path: Parse → Select → Decide → (Prepare for LLM or Generate/Execute Python) → Compose → Persist.
- Recovery:
  - If low confidence → Ask disambiguation question.
  - If code execution error → Retry with safer template or clarify assumptions.

12) Backend Architecture

- Framework: FastAPI.
- LLM provider: Scaleway; models and credentials configured via .env (LLM_MODEL, FAST_MODEL, SCW_API_KEY, SCW_ENDPOINT).
- Core packages: pandas, duckdb, pyarrow, openpyxl, langchain, langgraph, numpy, pydantic, sentence-transformers (or provider embeddings), scikit-learn (for calibration).
- Services/Modules:
  - ingestion_service: Excel parsing, profiling, BUDDY_INFO extraction, DuckDB loading.
  - catalog_service: semantic catalog, embeddings, alias management.
  - join_service: key detection and join graph construction.
  - routing_service: intent classification and decision policy.
  - python_exec_service: sandboxed execution (subprocess with seccomp-like restrictions where possible).
  - llm_service: prompt assembly, byte-budgeting, generation.
  - state_store: session and follow-up memory; cache by workbook hash.

Execution backends and session isolation
- Data loading:
  - Excel is parsed to pandas DataFrames and/or Arrow Tables, then registered into a per-session, in-memory DuckDB connection as tables (namespaced by workbookId).
- Backends:
  - pandas path: convenient for lightweight transforms and final shaping.
  - DuckDB SQL path: efficient for joins/aggregations/window functions; generated via parameterized templates from ScriptSpecs.
- Isolation and concurrency:
  - Each workbookId corresponds to its own in-memory DuckDB connection and table registry. No cross-session visibility.
  - Optionally, for very large data, use a temporary on-disk DuckDB file under a unique session path; removed on session teardown.
  - The Python executor receives only the session handle/namespace; network access is disabled; no external DB connections are allowed.
- Source of truth:
  - The per-session registry (tables from the uploaded Excel file) is the only data source. Both pandas and DuckDB read from it.

Environment configuration (.env)
- SCW_API_KEY: Scaleway API key
- SCW_ENDPOINT: endpoint URL
- LLM_MODEL: default model for narrative answers
- FAST_MODEL: lighter model used for column matching and quick classifications
- MAX_CONTENT_SIZE_BYTES: hard cap for external context injected into prompts
- Optional: LOG_LEVEL, SANDBOX_LIMITS, FEATURE_FLAGS

Script specification (ScriptSpec)
- Purpose: a stable, auditable contract for computations generated by the LLM before any code is produced.
- Required fields:
  - name, purpose, mode (compression|table|chart)
  - inputs: worksheets, columns, filters, joins
  - operations: group-bys, aggregations, window/rank, outlier detection thresholds
  - output: schema (columns with types/units), expected row count bounds/top_k, sort order
  - size_estimate_bytes: predicted serialized size for MAX_CONTENT_SIZE_BYTES budgeting
  - validation: invariants (e.g., no divide-by-zero; non-negative amounts); sample assertions
  - visualization (if chart): type, x, y, color/series, sort, top_k, formatting hints
- Process:
  1) PythonCompressionSpecAgent drafts ScriptSpecs (LLM).
  2) PythonCodegenAgent generates code from ScriptSpecs.
  3) Sandbox executes; results validated against the spec before use.

API Endpoints (updated v0.2)
- GET /config and POST /config for in-memory runtime updates (budget, models, endpoint, credentials).
- GET /llm_status?model=fast|llm to probe provider reachability with Authorization-only headers.

- POST /upload: upload Excel; return profile summary and catalog overview.
- POST /upload_parquet_zip: upload Parquet workbook ZIP (manifest.json + sheets/*.parquet); returns same contract as /upload.
- GET /profile/{workbookId}: view profiling stats and inferred schema.
- POST /chat/{workbookId}: send a question; returns answer + provenance + any tabular artifacts.
- GET /artifact/{id}: stream tables/plots if needed.

13) Python Execution Sandbox

- Strategy:
  - Separate process with disabled networking, constrained CPU/memory, strict timeouts.
  - Whitelisted libraries: pandas, numpy, duckdb, pyarrow, matplotlib/plotly (optional).
  - Provide a small utility API:
    - load_table(sheet), select(cols), groupby(…), agg(…), join(…), topk(…), compute_variance(…)
  - Reject unsafe imports and file operations.
- Logging:
  - Capture stdout/stderr; store execution metadata.

14) Frontend (Angular) Architecture and UX

Components
- FileUpload: uploads workbook; shows profiling progress.
- DataProfilePreview: lists worksheets/columns, inferred types, units.
- ChatPane: prompt input; shows messages with provenance badges.
- ResultView: renders markdown/table/plot; shows “Computation: Python/SQL” or “Model: LLM”.
- WorksheetInspector: view per-sheet stats, joins, and alias information.
- DisambiguationChips: one-click options when confidence is moderate.
- AgentTracePanel: shows which agents ran (e.g., SelectWorksheetsAndColumns, DecideToolPolicy), the selected route (LLM vs Python), and size/budget calculations (MAX_CONTENT_SIZE_BYTES).
- DebugConsole: terminal-like panel showing structured logs and raw debug output; supports filters and auto-scroll.

Flows
- Upload → See profile preview with sheet/column summaries and alias hints.
- Ask question → System resolves mappings and routes:
  - If disambiguation needed, chips appear inline.
  - If LLM selected, a “context budget” meter shows how much of MAX_CONTENT_SIZE_BYTES (from .env) is used.
- Results include citations: sheets, columns, joins, filters, and confidence scores.
- Debug tab: terminal-like stream of logs per session; supports filter by stage (ingestion, matching, routing, spec, codegen, execute, compose); download logs as JSON.
- Follow-ups can reference prior results (“drill down on Group A”).

15) Excel Contract and BUDDY_INFO Schema

Workbook Requirements
- Each worksheet: one table with header row at row 1.
- Stable keys recommended (e.g., employee_id, period).
- Units and grain (entity per row) should be consistent per sheet.

BUDDY_INFO Worksheet
- Columns:
  - WORKSHEET: exact sheet name.
  - INFORMATION: short description; recommended format includes:
    - Purpose (e.g., employee master, transactions, plan).
    - Grain (e.g., one row per employee/month).
    - Key columns: employee_id, employee_name, employee_group, cost, fte, plan_salary, actual_salary, etc.
    - Synonyms/aliases: “staff cost” ↔ “personnel expense”; “emp grp” ↔ “employee_group”.
    - Units: currency symbols, % indicators.
- Example Row (markdown):
  - WORKSHEET: EMP_ACTUALS
  - INFORMATION:
    - Purpose: Actual staff costs and FTE by employee and month.
    - Grain: 1 row per employee-month.
    - Keys: employee_id, period
    - Important columns and aliases:
      - staff_cost: [“personnel expense”, “salary cost”, “cost €”]
      - fte: [“full-time equivalent”, “headcount ratio”]
      - employee_group: [“emp grp”, “group”]
    - Units: staff_cost (€), fte (ratio), salary_increase (%)

16) KPI and Metric Layer (Examples)

- staff_cost_per_fte = sum(staff_cost) / sum(fte) at groupable grains (e.g., by employee_group).
- planned_salary_increase = (plan_salary_next_year - actual_salary_current) / actual_salary_current.
- variance = actual - plan; variance_pct = variance / plan.

Store canonical formula definitions with required columns and expected types/units; fall back to disambiguation if columns are missing.

17) Evaluation and Test Plan

Datasets
- Primary example workbook: Excel/Forecast_zu_Plan_Entgelt.xlsx
  - Sheets: Abweichungsursachen, Abweichung pro Bereich, Abw. pro Monat und YTD, Abweichung pro Mitarbeiter, BUDDY_INFO
  - Header highlights (from file):
    - Abweichungsursachen: MEASURE, SALARY_CY (Sum), SALARY_PCY (Sum), AbsoluteVariation, PercentOfTarget, PercentVariation
    - Abweichung pro Bereich: Bereich, Plan, FC, Abw., Abw. %
    - Abw. pro Monat und YTD: Column1, Januar, Februar, März, April, Mai, Juni, Juli, August, September, Oktober, November, Dezember
    - Abweichung pro Mitarbeiter: Mitarbeiter, Abw.-Ursache, Entgelt (Plan LJ), Entgelt (lfd. Jahr), Abweichung, Abweichung %
- Additional workbooks to be added later with varying naming conventions and column sets.
- Labeled mappings of user queries to expected columns and joins.

Metrics and Targets
- Column/worksheet matching:
  - Top-1 ≥ 95%, Top-3 ≥ 99%.
- Query routing correctness:
  - ≥ 95% (correct tool path + columns selected).
- Numeric correctness:
  - 100% for Python/SQL answers on test queries.
- Latency:
  - Profiling ≤ 3s; per-query ≤ 5–8s typical.

Tests (updated v0.2)
- Test policy: Avoid hard-coded word lists and language-specific expectations. Use language-agnostic prompts and validate behavior (mode selection, provenance, byte budgets, artifacts) rather than specific localized column/worksheet names, unless they are present in the uploaded workbook and/or BUDDY_INFO.

Tests
- Unit tests for ingestion, profiling, type inference, join detection.
- Matching calibration tests (hold-out labeled set).
- Size budgeting tests (payload calculation and pruning).
- E2E tests with sample workbooks and scripted queries.
- Workbook-specific test suite: Excel/Forecast_zu_Plan_Entgelt.xlsx
  1) Sheet discovery and headers
     - Expect exact sheet names and first-row headers as listed in “Datasets”.
     - Acceptance: names/headers detected; byte sizes computed per sheet; stored in profile.
  2) Column matching via FAST_MODEL (LLM-based)
     - Synonym resolution:
       - “Forecast” ↔ FC or SALARY_CY; “Plan” ↔ Plan or SALARY_PCY
       - “Abweichung” ↔ Abw.; “Abweichung %” ↔ Abw. % or PercentVariation
       - “Bereich” ↔ Organisationsbereich; “Mitarbeiter” ↔ employee; “Abw.-Ursache” ↔ cause
     - Acceptance: Top-1 mapping correct for at least 95% of labeled queries; confidences logged.
  3) German months and localization
     - Parse “Juni”, “März”, etc., mapping to time dimension when querying “Abw. pro Monat und YTD”.
     - Acceptance: Correct column selection for month names with umlauts; robust tokenization.
  4) Two-stage routing decisions (CoordinatorAgent)
     - Narrative summary (DE): “Gib mir eine Zusammenfassung mit Risiken/ Ausreißern.”
       - Answer mode: LLM
       - Context: compact aggregates/outliers from Abweichungsursachen + Abweichung pro Bereich
       - Acceptance: LLM narrative with provenance; external context under MAX_CONTENT_SIZE_BYTES.
     - “Top 5 Bereiche mit negativer Abweichung %”
       - Answer mode: Direct Python
       - Sheet: Abweichung pro Bereich; sort by Abw. % ascending; top 5
       - Acceptance: Correct ranking/table; optional short narrative referencing artifact.
     - “Welche Mitarbeiter haben die größte negative Abweichung?”
       - Answer mode: Direct Python
       - Sheet: Abweichung pro Mitarbeiter; sort by Abweichung ascending; top N
       - Acceptance: Correct rows and ordering; provenance shown.
     - “YTD Abweichung im Juni”
       - Answer mode: Direct Python
       - Sheet: Abw. pro Monat und YTD; pick row label for Abweichung/Abw. and column “Juni”
       - Acceptance: Correct cell(s) returned; if multiple candidate row labels, trigger disambiguation.
  5) Size-budget behavior (MAX_CONTENT_SIZE_BYTES)
     - Case A (under budget): Sum of relevant sheets ≤ MAX_CONTENT_SIZE_BYTES → LLM allowed; include directly.
     - Case B (over budget, compactable): Sum > MAX → run Python to aggregate/filter under budget → LLM narrative over compact results.
     - Case C (over budget, not compactable): Fall back to Direct Python output; optional short LLM narrative without injecting large data.
     - Acceptance: Decision path matches the above; byte-budget logs reflect ~90% soft limit usage.
  6) Provenance and AgentTracePanel
     - Show selected sheets/columns, routing decision, size calculations, and confidence scores.
     - Acceptance: UI panel populated; logs contain structured entries.
  7) Byte-budget manager behavior
     - Verify chunk ranking and headroom logic with a synthetic set of aggregates/outliers.
     - Acceptance: Payload size ≤ soft_limit; headroom remains ~10%.
  8) Disambiguation flow
     - Ambiguous entity (e.g., two “Miller” employees).
     - Acceptance: Top-3 candidates displayed; user selection updates the execution plan; provenance records the choice.
  9) KPI and formula checks
     - Abweichung (Abw.) = FC − Plan; Abw. % = Abw. / Plan (guard for divide-by-zero)
     - PercentVariation (Abweichungsursachen) = (SALARY_CY − SALARY_PCY) / SALARY_PCY
     - Acceptance: Numeric outputs match recomputed values from raw columns.
  10) Localization and tokens
     - Handle umlauts and abbreviations: “März”, “LJ” (letztes Jahr), “lfd. Jahr” (laufendes Jahr)
     - Acceptance: Matching and parsing robust; no misclassification due to diacritics.
  11) ScriptSpec and Codegen pipeline
     - For “Top 5 Bereiche mit negativer Abweichung %” (Direct Python table) and “Zusammenfassung mit Risiken” (LLM with Python compression), assert a ScriptSpec is produced with inputs/filters/group-bys/outliers and size estimates; verify PythonCodegenAgent builds code conforming to the spec.
     - Acceptance: Spec logged and versioned; code passes sandbox validation; results match spec constraints; compact outputs sized ≤ MAX_CONTENT_SIZE_BYTES when used for LLM.

18) Implementation Roadmap

Phase 1: Foundations (Week 1–2)
- FastAPI skeleton; file upload; basic Excel parsing.
- Profiling and BUDDY_INFO extraction; store profiles and catalogs.
- DuckDB integration; load tables; basic SQL execution.

Phase 2: Semantic Matching (Week 3–4)
- Alias generation from BUDDY_INFO and heuristics; embeddings and fuzzy matching.
- Multi-signal scorer with thresholds; disambiguation UI path.
- Join graph construction at ingest.

Phase 3: Routing and Size Budgeting (Week 5–6)
- Intent classification; deterministic policy to Python vs LLM vs Direct.
- Byte-budget manager; compaction logic; provenance construction.

Phase 4: Python Sandbox + Utility API (Week 7–8)
- Constrained execution environment (timeouts, memory, no network).
- Safe utility functions for common operations; error handling and retries.

Phase 5: Angular UI (Week 7–9)
- Upload → profile preview → chat flow.
- ResultView with provenance, computation badges, context budget meter.
- Disambiguation chips when confidence is moderate.

Phase 6: Hardening and QA (Week 10–11)
- Add test suite and benchmarks per Section 17.
- Observability/logging; performance tuning; polish UX.

Deliverables per Phase
- Phase-specific demo endpoints and minimal UI acceptance checks.

19) Risks and Mitigations

- Ambiguous naming leading to incorrect matches:
  - Mitigation: calibrated scorer + disambiguation; expand domain lexicon; leverage BUDDY_INFO synonyms.
- Very large datasets causing slow joins:
  - Mitigation: DuckDB, projection/predicate pushdown, early aggregation.
- LLM variability/hallucination:
  - Mitigation: Use LLM only for narrative; rely on Python for numbers; include provenance and confidence.
- Sandbox escape/security:
  - Mitigation: subproc isolation, strict import whitelist, time/memory caps, no network.
- Incomplete BUDDY_INFO:
  - Mitigation: sensible heuristics; prompt user for minor metadata when needed.
- Session isolation/leakage:
  - Mitigation: per-session, in-memory DuckDB connection and namespaced table registry keyed by workbookId; no persistence beyond session; strict teardown/cleanup; sandboxed Python with no network access; parameterized SQL templates only.

20) Open Questions (Resolved)

- KPI catalogue: No initial KPIs finalized, as Excel structure is variable. KPIs must be generated in context of actual data and query.
- Currency normalization: Multi-currency scenarios excluded initially.
- Time dimension: Date formats vary; identify date fields in Excel accordingly.
- Access control/PII: No restrictions on sensitive columns.
- Plotting: Charts should be possible (using plotly or similar); include in scope.

21) Observability and Telemetry

- Log decisions: selected columns, join paths, confidence scores, routing choice, byte budgets.
- Metrics: query latency, rate of disambiguation prompts, cache hit rates, error rates.
- Tracing: per-request graph spans for LangGraph nodes.

22) Caching Strategy

- Hash workbook content to cache profiles, embeddings, join graphs.
- Cache frequent aggregates per session to accelerate follow-ups.
- Cache LLM summaries where safe (dependent on input content hash).

23) Example Prompts and Behaviors

- “Give me a summary with risks/outliers”:
  - Route: LLM with compacted context (sheet summaries, aggregates, top outliers).
  - Output: narrative + references.
- “Staff cost per FTE by employee group”:
  - Route: Python/SQL aggregation.
  - Output: table + short explanation + provenance.
- “Planned salary increase of Mr. Miller next year”:
  - Route: entity resolution on person names; Python to compute increase; disambiguate if multiple “Miller”.
  - Output: number/table + provenance.
- “Abw. % nach Bereich als Balkendiagramm”:
  - Route: Direct Python chart.
  - VisualizationSpec: type=bar, x=Bereich, y=Abw. %, sort=ascending, top_k=10.
  - Output: chart artifact + provenance; optional short narrative.

24) Sample API Sketches

FastAPI (sketch)
```
POST /upload
  -> workbookId, profileSummary (creates per-session data registry and an in-memory DuckDB connection scoped to workbookId)

GET /profile/{workbookId}
  -> { sheets: [...], columns: [...], types, units, stats }

POST /chat/{workbookId}
  body: { message, threadId? }
  -> { answerMarkdown, provenance, artifacts?, decisions } (executes within the workbookId session: reads from the session’s registry and runs pandas/DuckDB per the chosen mode)
```

25) Matching Scorer Feature Set (Illustrative)

- features = [
  lexical_exact, lexical_contains, ngram_overlap,
  fuzzy_norm,
  embed_col_cos, embed_alias_cos, embed_buddyinfo_cos,
  type_ok, unit_ok,
  value_evidence (e.g., contains “Miller”),
  sheet_buddyinfo_relevance
]
- Calibrate to probability p; use thresholds as in Section 7.

26) Appendix: Example BUDDY_INFO Content (Markdown)

Worksheet: EMP_ACTUALS
- Purpose: Actual staff costs and FTE by employee and month.
- Grain: 1 row per employee-month.
- Keys: employee_id, period
- Columns and aliases:
  - staff_cost: [“personnel expense”, “salary cost”, “cost €”] (unit: €)
  - fte: [“full-time equivalent”, “headcount ratio”]
  - employee_group: [“emp grp”, “group”]
- Notes: Period format YYYY-MM; amounts in EUR.

Worksheet: EMP_PLAN
- Purpose: Planned salaries and FTE by employee and month.
- Grain: 1 row per employee-month.
- Keys: employee_id, period
- Columns and aliases:
  - plan_salary: [“planned salary”, “budgeted salary”] (unit: €)
  - fte_plan: [“planned fte”] (unit: ratio)
- Notes: Period format YYYY-MM; amounts in EUR.

27) Acceptance Criteria (MVP)

- Upload + profiling + BUDDY_INFO parsing works (≤ 3s typical).
- Matching top-1 ≥ 90% on internal pilot; plan to reach ≥ 95% with calibration.
- Routing enforces MAX_CONTENT_SIZE_BYTES external context cap; returns Direct Python output when necessary.
- Numeric computations for specified KPIs are correct and reproducible.
- UI shows provenance and disambiguation when needed; follow-ups supported.

28) Future Work

- JSON ingestion with a defined schema (sheets as arrays of objects + metadata).
- Charts/plots generation for KPI trends and outliers.
- Active learning loop to improve the matcher from user feedback.


29) Implementation Tasks: Simple, testable milestones

Task 1: Backend bootstrap and environment
- Backend: FastAPI project scaffolding; load .env (SCW_API_KEY, SCW_ENDPOINT, LLM_MODEL, FAST_MODEL, MAX_CONTENT_SIZE_BYTES).
- Logging: Structured logger utility (json records: ts, workbookId, stage, event, metrics).
- Tests/Acceptance:
  - .env loaded; health endpoint returns model names from env.
  - DebugConsole receives a “startup” log.

Task 2: Upload and per-session data registry
- Backend: POST /upload accepts xlsx; creates workbookId; parses sheets → Arrow/pandas; registers tables in per-session in-memory DuckDB; starts ring-buffer logs for session.
- Logs: stage=ingestion, events=sheets_discovered, rows_counted, table_registered.
- Tests/Acceptance:
  - Upload Excel/Forecast_zu_Plan_Entgelt.xlsx returns workbookId.
  - GET /profile/{workbookId} shows sheets and first-row headers; DebugConsole shows ingestion logs.

Task 3: Profiling and BUDDY_INFO
- Backend: compute per-sheet profiling (dtypes, cardinality, min/max, null %, sample values, byte size); parse BUDDY_INFO.
- API: GET /profile/{workbookId} returns profiles and BUDDY_INFO.
- Logs: stage=profiling, events=profile_complete, bytes_per_sheet.
- Tests/Acceptance:
  - Profile includes byte sizes and BUDDY_INFO mapping; logs include sizes and column stats.

Task 4: Frontend Upload + ProfilePreview + DebugConsole
- Frontend: Angular components for FileUpload, DataProfilePreview, DebugConsole (terminal-like), tabs for Chat/Debug.
- Debug: poll GET /debug/{workbookId}?since=…; auto-scroll; filter by stage.
- Tests/Acceptance:
  - After upload, profile is shown; DebugConsole displays ingestion/profiling logs.

Task 5: Chat skeleton and echo
- Backend: POST /chat/{workbookId} stub; returns echo with provenance skeleton.
- Frontend: ChatPane renders messages; attaches session workbookId.
- Logs: stage=parse, event=received_query.
- Tests/Acceptance:
  - User message displayed; backend logs received_query.

Task 6: LLM-based column matching (FAST_MODEL)
- Backend: SelectWorksheetsAndColumns node uses FAST_MODEL to produce column mappings with confidences; combine with heuristics.
- Logs: stage=matching, events=candidate_columns, confidences; record top-3.
- Tests/Acceptance:
  - Queries like “Top 5 Bereiche mit negativer Abweichung %” map to Abweichung pro Bereich → Abw. % with high confidence.

Task 7: DecideToolPolicy skeleton
- Backend: compute summed size of relevant worksheets; decide among modes: LLM(full), LLM(compression), Direct(table), Direct(chart).
- Logs: stage=routing, events=mode_selected, size_bytes, reason.
- Tests/Acceptance:
  - Narrative query selects LLM; ranking query selects Direct(table); DebugConsole shows decision rationale.

Task 8: Direct Python (table) path
- Backend: implement ScriptSpec → codegen → execute for a simple top-k table (e.g., top 5 negative Abw. %).
- Frontend: ResultView renders table; provenance and artifacts visible.
- Logs: stage=spec, codegen, execute; record row count and timing.
- Tests/Acceptance:
  - Correct table and ordering; logs reflect ScriptSpec and execution metrics.

Task 9: Direct Python (chart) path
- Backend: VisualizationSpec (type, x, y, sort, top_k); codegen produces chart artifact (e.g., plotly fig to PNG/HTML).
- Frontend: render chart; downloadable artifact.
- Logs: stage=spec, codegen, execute; chart metadata recorded.
- Tests/Acceptance:
  - “Abw. % nach Bereich als Balkendiagramm” produces a bar chart with correct axes and sorting.

Task 10: LLM (full) path
- Backend: PrepareDataForLLM computes compact context (small datasets directly if ≤ MAX_CONTENT_SIZE_BYTES).
- LLM: call Scaleway LLM_MODEL; compose narrative; attach provenance.
- Logs: stage=prepare_llm, payload_bytes; stage=llm_call, tokens, latency.
- Tests/Acceptance:
  - Narrative returned; payload under budget; DebugConsole shows payload size and model used.

Task 11: LLM (with Python compression)
- Backend: PythonCompressionSpecAgent drafts ScriptSpecs (aggregates/outliers); PythonCodegenAgent generates code; execute; include compact outputs under MAX_CONTENT_SIZE_BYTES; call LLM.
- Logs: stage=spec, codegen, execute, prepare_llm, llm_call; include size estimates and validation checks.
- Tests/Acceptance:
  - “Zusammenfassung mit Risiken/Ausreißern” uses compressed aggregates/outliers and returns narrative; budget respected.

Task 12: Sandbox and safety
- Backend: subprocess sandbox; import whitelist; time/memory limits; no network; parameterized SQL only.
- Logs: stage=execute, events=sandbox_limits, violations.
- Tests/Acceptance:
  - Inject malicious code in spec → rejected; timeouts enforced; no network access.

Task 13: End-to-end scenarios with example workbook
- Scripted test queries covering modes: LLM(full), LLM(compression), Direct(table), Direct(chart).
- Acceptance: outputs match specs; routing matches rules; logs are comprehensive and filterable.

Task 14: Observability and debug UX polish
- Backend: counters for latency, error rates, routing distribution; export /metrics (optional).
- Frontend: DebugConsole filters, copy-to-clipboard, download logs.
- Tests/Acceptance:
  - Logs downloadable; filters work; counters visible (optional metrics tab).

Debugging interfaces (backend)
- GET /debug/{workbookId}?since=cursor → JSON log array
- DELETE /debug/{workbookId} → clear buffer (dev only)
- Log schema: { ts, workbookId, stage, event, level, details, metrics, payload_bytes?, mode?, confidences? }

Notes
- Start with Direct(table) path (Task 8) for quick value, then add LLM(full) (Task 10), LLM(compression) (Task 11), and chart (Task 9).
- Keep ScriptSpec small and auditable; enforce validation before using outputs.

End of document.
