import io
import json
import os
import time
from typing import Any, Dict, List, Optional
from uuid import uuid4

import duckdb
import pandas as pd
import pyarrow as pa
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
import httpx
import plotly.express as px
import zipfile
import tempfile
import shutil

# Load .env early
load_dotenv()


# =========================
# Config and Settings
# =========================
class Settings(BaseModel):
    LLM_MODEL: str = Field(default_factory=lambda: os.getenv("LLM_MODEL", "unset"))
    FAST_MODEL: str = Field(default_factory=lambda: os.getenv("FAST_MODEL", "unset"))
    MAX_CONTENT_SIZE_BYTES: int = int(os.getenv("MAX_CONTENT_SIZE_BYTES", "200000"))

    # Accept either SCW_ENDPOINT or SCW_BASE_URL
    SCW_ENDPOINT: str = Field(
        default_factory=lambda: os.getenv("SCW_ENDPOINT", os.getenv("SCW_BASE_URL", "https://api.scaleway.ai/v1"))
    )
    # Accept tokens from multiple envs (SCW_API_KEY preferred, fallback to SCW_SECRET_KEY/SCW_ACCESS_KEY)
    SCW_API_KEY: Optional[str] = Field(default_factory=lambda: os.getenv("SCW_API_KEY"))
    SCW_ACCESS_KEY: Optional[str] = Field(default_factory=lambda: os.getenv("SCW_ACCESS_KEY"))
    SCW_SECRET_KEY: Optional[str] = Field(default_factory=lambda: os.getenv("SCW_SECRET_KEY"))
    SCW_DEFAULT_PROJECT_ID: Optional[str] = Field(default_factory=lambda: os.getenv("SCW_DEFAULT_PROJECT_ID"))
    SCW_DEFAULT_ORGANIZATION_ID: Optional[str] = Field(default_factory=lambda: os.getenv("SCW_DEFAULT_ORGANIZATION_ID"))

    LOG_LEVEL: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    # Sandbox (Task 12)
    SANDBOX_ENABLED: bool = Field(default_factory=lambda: os.getenv("SANDBOX_ENABLED", "true").lower() != "false")
    SANDBOX_CPU_SECS: int = Field(default_factory=lambda: int(os.getenv("SANDBOX_CPU_SECS", "2")))
    SANDBOX_MEM_MB: int = Field(default_factory=lambda: int(os.getenv("SANDBOX_MEM_MB", "256")))
    # Planner toggle (LLM-as-compression-planner)
    COMPRESSION_PLANNER_ENABLED: bool = Field(default_factory=lambda: os.getenv("COMPRESSION_PLANNER_ENABLED", "true").lower() != "false")
    # Dynamic Requirements Planner (atlas → plan JSON → materialize)
    REQUIREMENTS_PLANNER_ENABLED: bool = Field(default_factory=lambda: os.getenv("REQUIREMENTS_PLANNER_ENABLED", "true").lower() != "false")
    HEURISTIC_FALLBACK_ENABLED: bool = Field(default_factory=lambda: os.getenv("HEURISTIC_FALLBACK_ENABLED", "false").lower() == "true")

    def as_health(self) -> Dict[str, Any]:
        return {
            "model": self.LLM_MODEL,
            "fast_model": self.FAST_MODEL,
            "max_content_size_bytes": self.MAX_CONTENT_SIZE_BYTES,
            "scw_endpoint": self.SCW_ENDPOINT,
        }


settings = Settings()


# =========================
# DTOs
# =========================
class ColumnProfile(BaseModel):
    name: str
    dtype: str
    unit: Optional[str] = None
    cardinality: Optional[int] = None
    min: Optional[float] = None
    max: Optional[float] = None
    null_pct: Optional[float] = None
    example_values: List[str] = []


class SheetProfile(BaseModel):
    sheet: str
    row_count: int
    columns: List[ColumnProfile]
    byte_size: int


class ProfileResponse(BaseModel):
    workbookId: str
    sheets: List[SheetProfile]
    buddy_info: Dict[str, Any]


class UploadResponse(BaseModel):
    workbookId: str
    profileSummary: Dict[str, Any]


class DebugLog(BaseModel):
    seq: int
    ts: str
    workbookId: str
    stage: str
    event: str
    level: str
    details: Dict[str, Any] = {}
    metrics: Dict[str, Any] = {}
    payload_bytes: Optional[int] = None
    mode: Optional[str] = None
    confidences: Optional[Dict[str, float]] = None


# Chat DTOs (Phase 3 routing demo)
class ChatRequest(BaseModel):
    message: str
    modeOverride: Optional[str] = None  # "DirectTable", "LLM_full", "LLM_compression", "DirectChart"


class Provenance(BaseModel):
    sheets: List[str]
    columns: List[str]
    joins: List[str] = []
    confidences: Dict[str, float] = {}


class ChatResponse(BaseModel):
    answerMarkdown: str
    provenance: Provenance
    artifacts: Optional[List[Dict[str, Any]]] = None
    decisions: Dict[str, Any] = {}


# ========== Task 8: ScriptSpec (Direct Python table) ==========
class ScriptSpec(BaseModel):
    name: str
    purpose: str
    mode: str  # "table" | "chart"
    inputs: Dict[str, Any]  # {worksheets:[...], columns:[...], filters:[], joins:[]}
    operations: Dict[str, Any]  # {sort:{by,dir}, limit:int}
    output: Dict[str, Any]  # {schema:[{name,type}], expected_rows:[min,max]}
    size_estimate_bytes: int = 0
    validation: Dict[str, Any] = {}
    visualization: Optional[Dict[str, Any]] = None  # {type,x,y,sort,top_k,title}


# =========================
# Debug Ring Buffer
# =========================
class DebugStore:
    def __init__(self) -> None:
        self._logs: Dict[str, List[Dict[str, Any]]] = {}
        self._seq: Dict[str, int] = {}
        # Aggregated metrics (Task 14)
        self._route_counts: Dict[str, int] = {}
        self._stage_event_counts: Dict[str, Dict[str, int]] = {}
        self._latency_sums: Dict[str, Dict[str, float]] = {}  # "stage.event" -> {"sum": float, "count": int}
        self._llm_errors: int = 0
        self._started_at: float = time.time()

    def init(self, workbookId: str) -> None:
        if workbookId not in self._logs:
            self._logs[workbookId] = []
            self._seq[workbookId] = 0

    def clear(self, workbookId: str) -> None:
        self._logs[workbookId] = []
        self._seq[workbookId] = 0

    def log(
        self,
        workbookId: str,
        stage: str,
        event: str,
        level: str = "INFO",
        details: Optional[Dict[str, Any]] = None,
        metrics: Optional[Dict[str, Any]] = None,
        payload_bytes: Optional[int] = None,
        mode: Optional[str] = None,
        confidences: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        self.init(workbookId)
        seq = self._seq[workbookId] + 1
        self._seq[workbookId] = seq
        rec: Dict[str, Any] = {
            "seq": seq,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            "workbookId": workbookId,
            "stage": stage,
            "event": event,
            "level": level,
            "details": details or {},
            "metrics": metrics or {},
        }
        if payload_bytes is not None:
            rec["payload_bytes"] = payload_bytes
        if mode is not None:
            rec["mode"] = mode
        if confidences is not None:
            rec["confidences"] = confidences
        self._logs[workbookId].append(rec)
        # Update aggregates (best-effort; do not break logging)
        try:
            if rec.get("mode"):
                mode_key = str(rec["mode"])
                self._route_counts[mode_key] = self._route_counts.get(mode_key, 0) + 1
            st = rec.get("stage"); ev = rec.get("event")
            if st and ev:
                se = self._stage_event_counts.setdefault(str(st), {})
                se[str(ev)] = se.get(str(ev), 0) + 1
            lat = rec.get("metrics", {}).get("latency_ms")
            if isinstance(lat, (int, float)) and st and ev:
                key = f"{st}.{ev}"
                agg = self._latency_sums.setdefault(key, {"sum": 0.0, "count": 0})
                agg["sum"] += float(lat)
                agg["count"] += 1
            if st == "llm_call" and ev and str(ev).endswith("_error"):
                self._llm_errors += 1
        except Exception:
            pass
        return rec

    def get_since(self, workbookId: str, since: Optional[int]) -> List[Dict[str, Any]]:
        if workbookId not in self._logs:
            return []
        if since is None:
            return self._logs[workbookId]
        return [r for r in self._logs[workbookId] if r.get("seq", 0) > since]


debug_store = DebugStore()


# =========================
# Session Registry
# =========================
class SessionData:
    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn
        self.profiles: List[SheetProfile] = []
        self.buddy_info: Dict[str, Any] = {}
        self.sheet_tables: Dict[str, str] = {}  # sheet_name -> table_name
        # Paths (e.g., extracted parquet zip dirs) to cleanup on session destroy
        self.temp_paths: List[str] = []


class SessionRegistry:
    def __init__(self) -> None:
        self._sessions: Dict[str, SessionData] = {}

    def create(self) -> str:
        wid = uuid4().hex
        # In-memory DuckDB
        conn = duckdb.connect(database=":memory:")
        self._sessions[wid] = SessionData(conn)
        debug_store.init(wid)
        return wid

    def get(self, wid: str) -> SessionData:
        if wid not in self._sessions:
            raise KeyError("Workbook session not found")
        return self._sessions[wid]

    def destroy(self, wid: str) -> None:
        if wid in self._sessions:
            sess = self._sessions[wid]
            try:
                # Best-effort cleanup of temp dirs/files associated with this session
                try:
                    for p in getattr(sess, "temp_paths", []) or []:
                        try:
                            shutil.rmtree(p, ignore_errors=True)
                        except Exception:
                            pass
                except Exception:
                    pass
                sess.conn.close()
            finally:
                del self._sessions[wid]


sessions = SessionRegistry()


# =========================
# FastAPI Setup
# =========================
app = FastAPI(title="4PLAN Dashboard AI Chat - Phase 1 (Foundations)")

# Allow local dev usage
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health() -> Dict[str, Any]:
    # Startup log
    debug_store.log(
        workbookId="global",
        stage="startup",
        event="health_check",
        details={"status": "ok"},
        metrics={"time_ms": 0},
    )
    return settings.as_health()


# =========================
# Helpers
# =========================
# Task 12: Minimal Python sandbox (subprocess with resource limits and no network)
def _sandbox_run(action: str, payload: Dict[str, Any], cpu_secs: Optional[int] = None, mem_mb: Optional[int] = None, timeout: Optional[int] = None) -> Dict[str, Any]:
    """
    Runs small shaping/validation steps in a restricted subprocess:
    - Disables socket/network
    - Sets RLIMIT_CPU and RLIMIT_AS
    - Restricts __import__ to a small allowlist
    Note: Heavy data access is done via DuckDB SQL in the main process. Sandbox is for light, safe Python shaping/validation only.
    """
    import multiprocessing as mp
    import queue

    cpu_secs = cpu_secs or settings.SANDBOX_CPU_SECS
    mem_mb = mem_mb or settings.SANDBOX_MEM_MB
    timeout = timeout or (cpu_secs + 1)

    def _worker(q: "mp.Queue", act: str, pl: Dict[str, Any], cpu: int, mb: int):
        try:
            import os as _os
            import sys as _sys
            # Disable network
            try:
                import socket as _socket  # type: ignore
                class _NoNet:
                    def __getattr__(self, name): raise RuntimeError("network disabled")
                _socket.socket = _NoNet()  # type: ignore
                _socket.create_connection = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("network disabled"))  # type: ignore
            except Exception:
                pass
            # Resource limits (Unix)
            try:
                import resource as _res  # type: ignore
                _res.setrlimit(_res.RLIMIT_CPU, (cpu, cpu))
                _res.setrlimit(_res.RLIMIT_AS, (mb * 1024 * 1024, mb * 1024 * 1024))
            except Exception:
                pass
            # Import whitelist
            import builtins as _builtins  # type: ignore
            _allowed = {"math", "json", "statistics", "itertools"}
            _orig_import = _builtins.__import__  # type: ignore
            def _guarded_import(name, *args, **kwargs):
                root = str(name).split(".")[0]
                if root not in _allowed:
                    raise ImportError(f"import of '{root}' not allowed in sandbox")
                return _orig_import(name, *args, **kwargs)
            _builtins.__import__ = _guarded_import  # type: ignore

            # Do minimal actions
            if act == "format_table":
                cols = pl.get("columns") or []
                rows = pl.get("rows") or []
                # ensure rows are serializable and not too large
                rows2 = []
                max_rows = int(pl.get("max_rows", 100))
                for r in rows[:max_rows]:
                    rows2.append([None if (isinstance(v, float) and (v != v)) else v for v in r])  # NaN -> None
                out = {"columns": cols, "rows": rows2}
                q.put({"ok": True, "result": out})
                return
            elif act == "validate_compression":
                comp = pl.get("compressed") or []
                # simple shape checks
                ok = isinstance(comp, list) and all(isinstance(x, dict) for x in comp)
                q.put({"ok": ok, "count": len(comp)})
                return
            else:
                q.put({"ok": False, "error": f"unknown action {act}"})
                return
        except Exception as e:
            q.put({"ok": False, "error": str(e)})

    if not settings.SANDBOX_ENABLED:
        return {"ok": True, "bypassed": True}

    q: "mp.Queue" = mp.Queue()
    p = mp.Process(target=_worker, args=(q, action, payload, cpu_secs, mem_mb), daemon=True)
    p.start()
    try:
        res = q.get(True, timeout)
    except queue.Empty:
        try:
            p.terminate()
        except Exception:
            pass
        raise TimeoutError("sandbox timeout")
    finally:
        try:
            if p.is_alive():
                p.terminate()
            p.join(timeout=1.0)
        except Exception:
            pass
    if not res.get("ok"):
        raise RuntimeError(res.get("error", "sandbox error"))
    return res.get("result", res)
def _estimate_byte_size(df: pd.DataFrame) -> int:
    # Approximate: deep memory footprint + a small overhead for strings
    try:
        mem = int(df.memory_usage(deep=True).sum())
        # crude overhead to account for column names and dtype metadata
        overhead = len(df.columns) * 128
        return mem + overhead
    except Exception:
        try:
            return len(df.to_csv(index=False).encode("utf-8"))
        except Exception:
            return 0


def _profile_sheet(sheet_name: str, df: pd.DataFrame) -> SheetProfile:
    cols: List[ColumnProfile] = []
    for c in df.columns:
        s = df[c]
        dtype = str(s.dtype)
        card = int(s.nunique(dropna=True))
        null_frac = float(s.isna().mean()) if len(s) > 0 else 0.0
        ex_vals = [str(x) for x in s.dropna().head(3).tolist()]

        min_v = None
        max_v = None
        # numeric min/max
        if pd.api.types.is_numeric_dtype(s):
            try:
                min_v = float(s.min()) if s.notna().any() else None
                max_v = float(s.max()) if s.notna().any() else None
            except Exception:
                min_v = None
                max_v = None

        cols.append(
            ColumnProfile(
                name=str(c),
                dtype=dtype,
                unit=None,
                cardinality=card,
                min=min_v,
                max=max_v,
                null_pct=null_frac,
                example_values=ex_vals,
            )
        )
    prof = SheetProfile(
        sheet=sheet_name,
        row_count=int(len(df)),
        columns=cols,
        byte_size=_estimate_byte_size(df),
    )
    return prof


def _parse_buddy_info(sheets: Dict[str, pd.DataFrame]) -> Dict[str, Any]:
    # Case-insensitive match for BUDDY_INFO
    match_key = None
    for k in sheets.keys():
        if str(k).strip().upper() == "BUDDY_INFO":
            match_key = k
            break
    if match_key is None:
        return {}

    df = sheets[match_key]
    # Expect columns: WORKSHEET, INFORMATION (case-insensitive)
    wk_col = None
    info_col = None
    for c in df.columns:
        name = str(c).strip().upper()
        if name == "WORKSHEET":
            wk_col = c
        if name == "INFORMATION":
            info_col = c
    if wk_col is None or info_col is None:
        # Return raw contents keyed by first column
        return {"raw": df.to_dict(orient="records")}

    out: Dict[str, Any] = {}
    for _, row in df.iterrows():
        wk = str(row[wk_col]) if not pd.isna(row[wk_col]) else ""
        info = row[info_col]
        if pd.isna(info):
            out[wk] = ""
        else:
            out[wk] = str(info)
    return out


def _register_sheet(conn: duckdb.DuckDBPyConnection, wid: str, sheet_name: str, df: pd.DataFrame) -> str:
    table = f"{wid}__{sheet_name}".replace(" ", "_")
    # Register pandas DataFrame directly to avoid Arrow type conversion issues on localized numbers
    conn.register(table, df)
    return table


# ========== Phase 3 helpers: intent, relevance, size, direct-table execution ==========
def _detect_intent(message: str) -> str:
    m = (message or "").lower()
    # Lightweight heuristic; no curated language lists
    if "chart" in m or "diagram" in m or "plot" in m:
        return "chart"
    if "top" in m or "%" in m or "list" in m:
        return "table"
    return "narrative"


def _select_relevant_sheets(sess: "SessionData", message: str, top_k: int = 1) -> List[str]:
    msg = (message or "").lower()
    msg_tokens = set(t for t in msg.replace(",", " ").replace(".", " ").split() if t)
    scores: List[tuple[int, str]] = []
    # Score by sheet name presence, buddy_info mention, and column-name overlap (data-driven)
    for prof in sess.profiles:
        sname = prof.sheet
        sc = 0
        snl = sname.lower()
        # sheet name tokens in message
        if snl in msg or any(tok for tok in snl.split() if tok and tok in msg_tokens):
            sc += 3
        # column names in message (data-driven; no curated lists)
        try:
            for c in prof.columns:
                cn = str(c.name).lower()
                # boost if the exact column label appears in the message (e.g., "mitarbeiter", "abweichung")
                if cn in msg_tokens or cn in msg:
                    sc += 2
                    # small cap to avoid runaway scores
                    if sc >= 8:
                        break
        except Exception:
            pass
        # buddy_info overlap
        bi = sess.buddy_info.get(sname)
        if isinstance(bi, str) and len(bi) > 0:
            bil = bi.lower()
            if any(tok for tok in snl.split() if tok and tok in bil):
                sc += 1
            if any(tok for tok in msg_tokens if tok and tok in bil):
                sc += 1
        # Fallback to non-zero score by size if nothing matched
        if sc == 0:
            sc += max(0, min(1, prof.byte_size // (10**9)))  # typically 0
        scores.append((sc, sname))
    scores.sort(key=lambda t: (-t[0], t[1]))
    sel = [s for sc, s in scores if sc > 0]
    return sel[:top_k] if sel else ([sess.profiles[0].sheet] if sess.profiles else [])


def _sum_bytes_for_sheets(sess: "SessionData", sheets: List[str]) -> int:
    by_name = {p.sheet: p.byte_size for p in sess.profiles}
    return sum(by_name.get(s, 0) for s in sheets)


def _duckdb_columns(sess: "SessionData", table: str) -> List[str]:
    try:
        rows = sess.conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        # DuckDB table_info: cid, name, type, notnull, dflt_value, pk
        return [r[1] for r in rows]
    except Exception:
        return []


def _direct_table_artifact(sess: "SessionData", sheet: str, top_k: int = 5) -> Dict[str, Any]:
    table = sess.sheet_tables.get(sheet)
    if not table:
        return {"type": "table", "columns": [], "rows": []}
    # Generic, language-agnostic preview of the first rows
    sql = f'SELECT * FROM "{table}" LIMIT {int(min(top_k*2, 20))}'
    res = sess.conn.execute(sql)
    rows = res.fetchall()
    cols_any = [d[0] for d in res.description] if res.description else []
    return {"type": "table", "columns": cols_any, "rows": rows}


def _profile_by_sheet(sess: "SessionData", sheet: str) -> Optional[SheetProfile]:
    for p in sess.profiles:
        if p.sheet == sheet:
            return p
    return None


def _is_numeric_dtype_str(dt: str) -> bool:
    s = (dt or "").lower()
    return ("int" in s) or ("float" in s) or ("double" in s) or ("decimal" in s) or ("number" in s)


def _pick_numeric_column(prof: SheetProfile, prefer_pct: bool = False) -> Optional[str]:
    # try Abw. % first when asked for pct style content
    if prefer_pct:
        for c in prof.columns:
            if "%" in c.name and _is_numeric_dtype_str(c.dtype):
                return c.name
    # otherwise first numeric
    for c in prof.columns:
        if _is_numeric_dtype_str(c.dtype):
            return c.name
    return None


def _pick_categorical_column(prof: SheetProfile) -> Optional[str]:
    # Choose a non-numeric column with moderate cardinality if possible, else first non-numeric
    row_cnt = prof.row_count if prof and isinstance(prof.row_count, int) else 0
    max_card = max(3, min(50, row_cnt))
    for c in prof.columns:
        if not _is_numeric_dtype_str(c.dtype):
            try:
                if c.cardinality is not None and 2 <= int(c.cardinality) <= max_card:
                    return c.name
            except Exception:
                pass
    for c in prof.columns:
        if not _is_numeric_dtype_str(c.dtype):
            return c.name
    return None


def _render_topk_sql(table: str, x_col: str, y_col: str, k: int, ascending: bool = True) -> str:
    order = "ASC" if ascending else "DESC"
    # identifier quoting via double quotes; minimal guard
    return f'SELECT "{x_col}" AS "{x_col}", "{y_col}" AS "{y_col}" FROM "{table}" WHERE "{y_col}" IS NOT NULL ORDER BY "{y_col}" {order} LIMIT {int(k)}'


def _build_direct_table_spec(sess: "SessionData", sheet: str, matched_cols_map: Dict[str, List[str]], top_k: int = 5) -> Optional[ScriptSpec]:
    prof = _profile_by_sheet(sess, sheet)
    if not prof:
        return None
    matched = matched_cols_map.get(sheet, []) if matched_cols_map else []
    # y: first matched numeric else first numeric
    y_col = None
    for m in matched:
        if any(c.name == m and _is_numeric_dtype_str(c.dtype) for c in prof.columns):
            y_col = m
            break
    if not y_col:
        y_col = _pick_numeric_column(prof, prefer_pct=False)
    # x: first matched non-numeric with moderate cardinality else first non-numeric
    x_col = None
    for m in matched:
        if any(c.name == m and not _is_numeric_dtype_str(c.dtype) for c in prof.columns):
            # check moderate cardinality preference
            try:
                cprof = next((c for c in prof.columns if c.name == m), None)
                if cprof and cprof.cardinality is not None and 2 <= int(cprof.cardinality) <= max(3, min(50, prof.row_count or 0)):
                    x_col = m
                    break
            except Exception:
                x_col = m
                break
    if not x_col:
        x_col = _pick_categorical_column(prof) or (prof.columns[0].name if prof.columns else None)
    if not x_col or not y_col:
        return None

    return ScriptSpec(
        name="topk_direct_table",
        purpose=f"List top {top_k} rows for {y_col} with smallest values (ascending).",
        mode="table",
        inputs={"worksheets": [sheet], "columns": [x_col, y_col], "filters": [], "joins": []},
        operations={"sort": {"by": y_col, "dir": "asc"}, "limit": top_k},
        output={"schema": [{"name": x_col, "type": "any"}, {"name": y_col, "type": "number"}], "expected_rows": [1, top_k]},
        size_estimate_bytes=2048,
        validation={"not_null": [y_col]}
    )


def _build_direct_chart_spec(sess: "SessionData", sheet: str, matched_cols_map: Dict[str, List[str]], top_k: int = 10) -> Optional[ScriptSpec]:
    prof = _profile_by_sheet(sess, sheet)
    if not prof:
        return None
    matched = matched_cols_map.get(sheet, []) if matched_cols_map else []
    # y: first matched numeric else first numeric
    y_col = None
    for m in matched:
        if any(c.name == m and _is_numeric_dtype_str(c.dtype) for c in prof.columns):
            y_col = m
            break
    if not y_col:
        y_col = _pick_numeric_column(prof, prefer_pct=False)
    # x: first matched non-numeric else first non-numeric
    x_col = None
    for m in matched:
        if any(c.name == m and not _is_numeric_dtype_str(c.dtype) for c in prof.columns):
            x_col = m
            break
    if not x_col:
        x_col = _pick_categorical_column(prof) or (prof.columns[0].name if prof.columns else None)
    if not x_col or not y_col:
        return None
    return ScriptSpec(
        name="chart_topk",
        purpose=f"Bar chart of top {top_k} by ascending {y_col}.",
        mode="chart",
        inputs={"worksheets": [sheet], "columns": [x_col, y_col], "filters": [], "joins": []},
        operations={"sort": {"by": y_col, "dir": "asc"}, "limit": top_k},
        output={"schema": [{"name": x_col, "type": "any"}, {"name": y_col, "type": "number"}], "expected_rows": [1, top_k]},
        size_estimate_bytes=4096,
        validation={"not_null": [y_col]},
        visualization={"type": "bar", "x": x_col, "y": y_col, "sort": "ascending", "top_k": top_k, "title": f"{y_col} nach {x_col}"}
    )

def _pick_metric_candidate(prof: SheetProfile) -> Optional[str]:
    # Prefer percentage-like numeric columns, else any numeric
    for c in prof.columns:
        if "%" in c.name and _is_numeric_dtype_str(c.dtype):
            return c.name
    for c in prof.columns:
        if _is_numeric_dtype_str(c.dtype):
            return c.name
    return None


def _build_compression_spec(sess: "SessionData", sheet: str, matched_cols_map: Dict[str, List[str]], top_k: int = 10) -> Optional[ScriptSpec]:
    prof = _profile_by_sheet(sess, sheet)
    if not prof:
        return None
    matched = matched_cols_map.get(sheet, []) if matched_cols_map else []
    # y: metric column (prefer matched or percentage-like)
    y_col = None
    for m in matched:
        if any(c.name == m and _is_numeric_dtype_str(c.dtype) for c in prof.columns):
            y_col = m
            break
    if not y_col:
        y_col = _pick_metric_candidate(prof)
    # x: prefer matched non-numeric column if provided
    x_col = None
    if matched:
        for m in matched:
            if any(c.name == m and not _is_numeric_dtype_str(c.dtype) for c in prof.columns):
                x_col = m
                break
    if not x_col:
        x_col = _pick_categorical_column(prof) or (prof.columns[0].name if prof.columns else None)
    if not x_col or not y_col:
        return None
    return ScriptSpec(
        name="compression_topk_and_stats",
        purpose=f"Compute lightweight aggregates and top-k rows for {y_col} (ascending) for compression under budget.",
        mode="compression",
        inputs={"worksheets": [sheet], "columns": [x_col, y_col], "filters": [], "joins": []},
        operations={"topk": {"by": y_col, "dir": "asc", "limit": top_k}, "stats": {"y": y_col}},
        output={"schema": [{"name": x_col, "type": "any"}, {"name": y_col, "type": "number"}], "expected_rows": [1, top_k]},
        size_estimate_bytes=4096,
        validation={"not_null": [y_col]},
    )


def _execute_compression(sess: "SessionData", sheet: str, spec: ScriptSpec) -> Dict[str, Any]:
    table = sess.sheet_tables.get(sheet)
    x_col, y_col = spec.inputs["columns"][0], spec.inputs["columns"][1]
    out: Dict[str, Any] = {"sheet": sheet, "x": x_col, "y": y_col, "stats": {}, "topk": []}
    if not table:
        return out
    # Top-k rows by ascending metric (outliers often at extremes)
    topk_limit = int(spec.operations.get("topk", {}).get("limit", 10))
    sql_topk = _render_topk_sql(table, x_col, y_col, topk_limit, ascending=True)
    res_topk = sess.conn.execute(sql_topk)
    rows = res_topk.fetchall()
    out["topk"] = rows
    # Aggregate stats (count/avg/min/max)
    stats_sql = f'SELECT COUNT(*) as cnt, AVG("{y_col}") as avg, MIN("{y_col}") as min, MAX("{y_col}") as max FROM "{table}" WHERE "{y_col}" IS NOT NULL'
    stats = sess.conn.execute(stats_sql).fetchone()
    out["stats"] = {"count": int(stats[0]), "avg": float(stats[1]) if stats[1] is not None else None, "min": float(stats[2]) if stats[2] is not None else None, "max": float(stats[3]) if stats[3] is not None else None}
    return out


def _execute_group_sum(sess: "SessionData", sheet: str, x_col: str, y_col: str, top_k: int = 10) -> Dict[str, Any]:
    """
    Compute SUM(y_col) per x_col descending (top_k).
    """
    out: Dict[str, Any] = {"sheet": sheet, "kind": "group_sum", "x": x_col, "y": y_col, "data": []}
    table = sess.sheet_tables.get(sheet)
    if not table:
        return out
    sql = f'SELECT "{x_col}" AS "{x_col}", SUM("{y_col}") AS sum_{y_col} FROM "{table}" WHERE "{y_col}" IS NOT NULL GROUP BY "{x_col}" ORDER BY sum_{y_col} DESC LIMIT {int(top_k)}'
    rows = sess.conn.execute(sql).fetchall()
    out["data"] = rows
    return out


def _build_compression_menu(sess: "SessionData", sheets: List[str], matched_cols_map: Dict[str, List[str]], limit_bytes: int) -> List[Dict[str, Any]]:
    """
    Build a menu of candidate compression chunks per sheet with byte estimates but without materializing heavy data.
    Candidates (first iteration): schema_stats, head_k10, extremes_low_k5, extremes_high_k5
    """
    menu: List[Dict[str, Any]] = []
    for s in sheets:
        spec = _build_compression_spec(sess, s, matched_cols_map, top_k=10)
        # spec may be None if no good numeric column is found
        x_col = None
        y_col = None
        reason = None
        if spec:
            x_col = spec.inputs["columns"][0]
            y_col = spec.inputs["columns"][1]
            # Try to infer a trivial reason for y selection
            if "%" in str(y_col):
                reason = "matched_pct_or_percent_like"
            else:
                reason = "matched_numeric_or_first_numeric"
        # Rough byte estimates (kept small to be safe)
        est_schema = 300
        est_head10 = 600
        est_ext5 = 600
        # schema_stats
        menu.append({
            "id": f"{s}:schema_stats",
            "sheet": s,
            "kind": "schema_stats",
            "x": x_col, "y": y_col,
            "bytes_estimate": est_schema,
            "reason": reason or "profile_context"
        })
        # head_k10
        menu.append({
            "id": f"{s}:head_k10",
            "sheet": s,
            "kind": "head",
            "x": None, "y": None,
            "bytes_estimate": est_head10,
            "reason": "grounding_rows"
        })
        # extremes_low_k5
        menu.append({
            "id": f"{s}:ext_low_k5",
            "sheet": s,
            "kind": "extremes_low",
            "x": x_col, "y": y_col,
            "bytes_estimate": est_ext5,
            "reason": "find_low_outliers"
        })
        # extremes_high_k5
        menu.append({
            "id": f"{s}:ext_high_k5",
            "sheet": s,
            "kind": "extremes_high",
            "x": x_col, "y": y_col,
            "bytes_estimate": est_ext5,
            "reason": "find_high_outliers"
        })
    return menu


def _build_workbook_atlas(sess: "SessionData", limit_bytes: int) -> Dict[str, Any]:
    """
    Build a small 'atlas' of the entire workbook:
    - For each sheet: name, row_count, columns (name,dtype), buddy_info snippet, tiny head sample (<= 3 rows, first 3 columns)
    Kept under limit_bytes using compact serialization.
    """
    soft = int(limit_bytes * 0.9)
    atlas = {"sheets": []}
    for prof in sess.profiles:
        sname = prof.sheet
        buddy = sess.buddy_info.get(sname, "")
        if isinstance(buddy, str) and len(buddy) > 160:
            buddy = buddy[:160] + "…"
        # small head sample (3 rows, 3 columns)
        table = sess.sheet_tables.get(sname)
        head_rows: List[Dict[str, Any]] = []
        try:
            if table:
                df = sess.conn.execute(f'SELECT * FROM "{table}" LIMIT 3').df()
                if df.shape[1] > 3:
                    df = df.iloc[:, :3]
                head_rows = json.loads(df.to_json(orient="records", force_ascii=False))
        except Exception:
            head_rows = []
        entry = {
            "name": sname,
            "row_count": prof.row_count,
            "columns": [{"name": c.name, "dtype": c.dtype} for c in prof.columns[:20]],
            "buddy_info": buddy,
            "head": head_rows,
        }
        candidate = {"sheets": atlas["sheets"] + [entry]}
        if len(_serialize_json_compact(candidate)) <= soft or len(atlas["sheets"]) == 0:
            atlas["sheets"].append(entry)
        else:
            break
    atlas["_bytes"] = len(_serialize_json_compact(atlas))
    return atlas


async def _request_requirements_plan(atlas: Dict[str, Any], question: str, soft_limit: int) -> Dict[str, Any]:
    """
    Ask FAST model for a requirements plan:
    Output JSON schema:
    {
      "tasks":[
        {"id":"t1","type":"aggregate|join_aggregate","tables":["A","B?"],"joins":[{"left_table":"A","right_table":"B","on":[{"left_col":"id","right_col":"id"}],"how":"inner"}],
         "columns":{"groupby":["g1"],"measures":[{"name":"m","op":"sum|avg|min|max"}],"derive":[{"name":"alias","expr":"sum(m1)/NULLIF(sum(m2),0)"}]},
         "filters":[{"col":"...","op":"==|>|<|in","value":...}],
         "sort":{"by":"alias_or_col","dir":"asc|desc"},"limit":10,
         "output":{"columns":["..."],"shape_hint":"long|wide"},
         "rationale":"..."}
      ],
      "preview_requests":[{"table":"A","columns":["c1","c2"],"sample":10}],
      "disambiguation":[],
      "assumptions":[],
      "budget":{"bytes_soft":soft_limit}
    }
    """
    system = (
        "You are a data analyst. You will receive a small 'workbook atlas' listing all sheets (names, columns, small heads). "
        "Plan computations needed to answer the user's question. Output STRICT JSON only, following the provided schema. "
        "Keep the total materialized result size under the given soft byte limit. Prefer small aggregates over raw rows."
    )
    user = json.dumps({"question": question, "soft_limit": soft_limit, "atlas": atlas}, ensure_ascii=False)
    res = await _call_fast(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
            {"role": "user", "content": "Return JSON only: {\"tasks\":[...],\"preview_requests\":[...],\"disambiguation\":[],\"assumptions\":[],\"budget\":{\"bytes_soft\":N}}"}
        ],
        max_tokens=500,
        extra={"response_format": {"type": "json_object"}, "temperature": 0}
    )
    content = res.get("choices", [{}])[0].get("message", {}).get("content", "")
    try:
        parsed = json.loads(content)
        if not isinstance(parsed.get("tasks", []), list):
            raise ValueError("missing tasks[]")
        # normalize defaults
        parsed.setdefault("preview_requests", [])
        parsed.setdefault("disambiguation", [])
        parsed.setdefault("assumptions", [])
        return parsed
    except Exception as e:
        raise RuntimeError(f"Requirements plan invalid JSON: {str(e)}")


def _col_exists_in_table(sess: "SessionData", table: str, col: str) -> bool:
    try:
        cols = set(_duckdb_columns(sess, table))
        return col in cols
    except Exception:
        return False


def _materialize_requirements_plan(sess: "SessionData", plan: Dict[str, Any], limit_bytes: int, workbookId: Optional[str] = None) -> Dict[str, Any]:
    """
    Execute a limited set of planned tasks safely using DuckDB.
    Supported 'type': aggregate, join_aggregate (two tables), with groupby + measures (sum/avg/min/max), optional limit/sort.
    Returns a 'compressed' payload similar to other paths, with a first table artifact if available.
    """
    soft = int(limit_bytes * 0.9)
    items: List[Dict[str, Any]] = []
    first_art = None
    used_cols: List[str] = []
    for task in plan.get("tasks", [])[:6]:  # cap number of tasks
        try:
            ttype = (task.get("type") or "").lower()
            tables = [str(t) for t in (task.get("tables") or [])][:2]
            if not tables:
                if workbookId:
                    debug_store.log(workbookId, "execute", "requirements_task_skipped", details={"reason": "no_tables", "task": task})
                continue
            # Resolve table names
            tnames = [sess.sheet_tables.get(t) for t in tables]
            if any(not tn for tn in tnames):
                if workbookId:
                    debug_store.log(workbookId, "execute", "requirements_task_skipped", details={"reason": "table_not_registered", "tables": tables})
                continue
            # Build FROM / JOIN
            from_sql = f'FROM "{tnames[0]}" a'
            if ttype == "join_aggregate" and len(tnames) == 2:
                join = (task.get("joins") or [{}])[0]
                on_list = join.get("on") or []
                conds = []
                for on in on_list:
                    lc = on.get("left_col"); rc = on.get("right_col")
                    if not lc or not rc:
                        continue
                    conds.append(f'a."{lc}" = b."{rc}"')
                if not conds:
                    if workbookId:
                        debug_store.log(workbookId, "execute", "requirements_task_skipped", details={"reason": "no_join_conditions", "task": task})
                    continue
                from_sql += f' INNER JOIN "{tnames[1]}" b ON ' + " AND ".join(conds)
            # Groupby and measures
            cols_spec = task.get("columns") or {}
            groupby = [str(g) for g in (cols_spec.get("groupby") or [])][:3]
            measures = cols_spec.get("measures") or []
            select_exprs: List[str] = []
            for g in groupby:
                alias = "a" if _col_exists_in_table(sess, str(tnames[0]), g) else ("b" if len(tnames) == 2 and _col_exists_in_table(sess, str(tnames[1]), g) else "a")
                select_exprs.append(f'{alias}."{g}" AS "{g}"')
            for m in measures[:4]:
                mname = m.get("name"); op = (m.get("op") or "sum").lower()
                if not mname or op not in ("sum", "avg", "min", "max", "count"):
                    continue
                alias = op + "_" + mname
                if op == "count":
                    select_exprs.append(f'COUNT(*) AS "{alias}"')
                else:
                    alias_sel = "a" if _col_exists_in_table(sess, str(tnames[0]), mname) else ("b" if len(tnames) == 2 and _col_exists_in_table(sess, str(tnames[1]), mname) else "a")
                    select_exprs.append(f'{op}({alias_sel}."{mname}") AS "{alias}"')
            # Derive limited pattern: sum(x)/NULLIF(sum(y),0)
            for d in (cols_spec.get("derive") or [])[:2]:
                nm = d.get("name"); expr = (d.get("expr") or "")
                if nm and "sum(" in expr.lower():
                    safe_expr = expr.replace('"', '')
                    select_exprs.append(f'{safe_expr} AS "{nm}"')
            if not select_exprs:
                if workbookId:
                    debug_store.log(workbookId, "execute", "requirements_task_skipped", details={"reason": "no_select_exprs", "task": task})
                continue
            select_sql = "SELECT " + ", ".join(select_exprs) + " " + from_sql
            if groupby:
                select_sql += " GROUP BY " + ", ".join([f'"{g}"' for g in groupby])
            # Sort/limit
            sort = task.get("sort") or {}
            by = sort.get("by"); sdir = (sort.get("dir") or "desc").upper()
            if by:
                select_sql += f' ORDER BY "{by}" {("DESC" if sdir not in ("ASC","DESC") else sdir)}'
            limit = int(task.get("limit", 10))
            limit = max(3, min(limit, 50))
            select_sql += f" LIMIT {limit}"
            if workbookId:
                debug_store.log(workbookId, "execute", "requirements_task_sql", details={"sql": select_sql[:400], "task_id": task.get("id")})
            # Execute
            df = sess.conn.execute(select_sql).df()
            # Build item
            entry = {
                "kind": "plan_result",
                "task_id": task.get("id"),
                "tables": tables,
                "columns": list(df.columns),
                "rows": json.loads(df.to_json(orient="values", force_ascii=False)),
            }
            candidate_payload = {"compressed": items + [entry]}
            if len(_serialize_json_compact(candidate_payload)) <= soft or not items:
                items.append(entry)
                if workbookId:
                    debug_store.log(workbookId, "execute", "requirements_task_done", metrics={"row_count": int(df.shape[0]), "col_count": int(df.shape[1])}, details={"task_id": task.get("id")})
                if first_art is None and len(df.columns) >= 2 and df.shape[0] > 0:
                    rows = df.iloc[:, :2].head(5).values.tolist()
                    first_art = {"type": "table", "columns": [str(df.columns[0]), str(df.columns[1])], "rows": rows}
                    used_cols = [str(df.columns[0]), str(df.columns[1])]
            else:
                break
        except Exception as e:
            if workbookId:
                debug_store.log(workbookId, "execute", "requirements_task_error", level="ERROR", details={"error": str(e), "task": task})
            continue
    payload = {"compressed": items}
    payload["_bytes"] = len(_serialize_json_compact(payload))
    if first_art is not None:
        payload["_first_artifact"] = first_art
        payload["_used_columns_first"] = used_cols
    if not items and workbookId:
        debug_store.log(workbookId, "execute", "requirements_no_items", level="ERROR", details={"reason": "no_tasks_materialized"})
    return payload


async def _request_compression_plan(menu: List[Dict[str, Any]], question: str, soft_limit: int) -> Dict[str, Any]:
    """
    Ask FAST_MODEL to choose a subset of menu items under the soft_limit.
    Returns a dict with at least { "selection": [ { "id": "...", "reason": "..." }, ... ] }
    """
    system = (
        "You are a data analyst planning which small data snippets to compute under a byte budget to answer a question. "
        "You are given a list of candidate items (menu). Each item has an id, kind, sheet, optional x/y columns, and a bytes_estimate. "
        "Select a subset that best helps answer the question while keeping the total bytes_estimate under the soft_limit. "
        "Return STRICT JSON with keys: selection (array of {id, reason}), and notes (string)."
    )
    user = json.dumps({
        "question": question,
        "soft_limit": soft_limit,
        "menu": [
            {k: c.get(k) for k in ("id", "sheet", "kind", "x", "y", "bytes_estimate", "reason")}
            for c in menu
        ]
    }, ensure_ascii=False)
    # First attempt: enforce JSON with response_format if supported
    res = await _call_fast(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
            {"role": "user", "content": "Return JSON only. Example: {\"selection\":[{\"id\":\"S:ext_low_k5\",\"reason\":\"...\"}],\"notes\":\"...\"}"}
        ],
        max_tokens=300,
        extra={"response_format": {"type": "json_object"}}
    )
    content = ""
    try:
        content = res["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        if not isinstance(parsed.get("selection", []), list):
            raise ValueError("invalid selection")
        return parsed
    except Exception:
        # Retry once with a stricter instruction and without relying on content field format quirks
        res2 = await _call_fast(
            messages=[
                {"role": "system", "content": system + " IMPORTANT: Output STRICT JSON only. No prose, no code fences."},
                {"role": "user", "content": user},
                {"role": "user", "content": "If unsure, return {\"selection\":[],\"notes\":\"\"}. Output JSON ONLY."}
            ],
            max_tokens=220,
            extra={"response_format": {"type": "json_object"}, "temperature": 0}
        )
        content2 = ""
        try:
            content2 = res2["choices"][0]["message"]["content"]
            parsed2 = json.loads(content2)
            if not isinstance(parsed2.get("selection", []), list):
                raise ValueError("invalid selection (retry)")
            return parsed2
        except Exception as e2:
            # Surface snippet to logs in caller
            raise RuntimeError(f"Compression planner invalid JSON: {str(e2)}")


def _validate_compression_plan(menu: List[Dict[str, Any]], plan: Dict[str, Any], soft_limit: int) -> List[str]:
    """
    Validate the plan against the menu and budget. Clamp to budget if necessary using a simple greedy strategy.
    """
    by_id = {c["id"]: c for c in menu}
    sel_ids = []
    total = 0
    # First, take items in the LLM order if valid and under budget
    for item in (plan.get("selection") or []):
        cid = str(item.get("id"))
        cand = by_id.get(cid)
        if not cand:
            continue
        est = int(cand.get("bytes_estimate") or 0)
        if total + est <= soft_limit:
            sel_ids.append(cid)
            total += est
    if sel_ids:
        return sel_ids
    # If none, pick the cheapest valid items until budget filled
    sorted_cands = sorted(by_id.values(), key=lambda c: int(c.get("bytes_estimate") or 0))
    for cand in sorted_cands:
        est = int(cand.get("bytes_estimate") or 0)
        if total + est <= soft_limit:
            sel_ids.append(cand["id"])
            total += est
        if total >= soft_limit:
            break
    return sel_ids


def _materialize_compression_from_selection(sess: "SessionData", selected_ids: List[str], matched_cols_map: Dict[str, List[str]]) -> Dict[str, Any]:
    """
    For each selected id (sheet:kind form), materialize a tiny result.
    Returns a payload like _build_compression_payload produces:
    { "compressed": [...], "_bytes": N, "_first_artifact": (optional table), "_used_columns_first": [...] }
    """
    out_items: List[Dict[str, Any]] = []
    first_art = None
    used_cols: List[str] = []
    for cid in selected_ids:
        try:
            # Parse id: "<sheet>:<kind>"
            if ":" not in cid:
                continue
            sheet, kind = cid.split(":", 1)
            table = sessions.get  # type: ignore  # we will fetch sess.sheet_tables below
            # Build columns (x,y) from spec
            spec = _build_compression_spec(sess, sheet, matched_cols_map, top_k=10)
            x_col = spec.inputs["columns"][0] if spec else None
            y_col = spec.inputs["columns"][1] if spec else None
            table_name = sess.sheet_tables.get(sheet)
            if not table_name:
                continue
            if kind == "schema_stats":
                prof = _profile_by_sheet(sess, sheet)
                cols_meta = [{"name": c.name, "dtype": c.dtype} for c in (prof.columns if prof else [])]
                entry = {"sheet": sheet, "kind": "schema_stats", "data": {"row_count": prof.row_count if prof else 0, "columns": cols_meta}}
            elif kind == "head_k10" or kind == "head":
                df = sess.conn.execute(f'SELECT * FROM "{table_name}" LIMIT 10').df()
                entry = {"sheet": sheet, "kind": "head", "data": json.loads(df.to_json(orient="records", force_ascii=False))}
                # Optional simple artifact: first two columns table
                if first_art is None and len(df.columns) >= 2:
                    rows = df.iloc[:, :2].head(5).values.tolist()
                    first_art = {"type": "table", "columns": [str(df.columns[0]), str(df.columns[1])], "rows": rows}
                    used_cols = [str(df.columns[0]), str(df.columns[1])]
            elif kind == "extremes_low_k5" or kind == "ext_low_k5":
                if x_col and y_col:
                    sql = _render_topk_sql(table_name, x_col, y_col, 5, ascending=True)
                    rows = sess.conn.execute(sql).fetchall()
                    entry = {"sheet": sheet, "kind": "extremes_low", "x": x_col, "y": y_col, "data": rows}
                    if first_art is None and rows:
                        first_art = {"type": "table", "columns": [x_col, y_col], "rows": rows}
                        used_cols = [x_col, y_col]
                else:
                    entry = {"sheet": sheet, "kind": "extremes_low", "data": []}
            elif kind == "extremes_high_k5" or kind == "ext_high_k5":
                if x_col and y_col:
                    # descending for high
                    sql = _render_topk_sql(table_name, x_col, y_col, 5, ascending=False)
                    rows = sess.conn.execute(sql).fetchall()
                    entry = {"sheet": sheet, "kind": "extremes_high", "x": x_col, "y": y_col, "data": rows}
                    if first_art is None and rows:
                        first_art = {"type": "table", "columns": [x_col, y_col], "rows": rows}
                        used_cols = [x_col, y_col]
                else:
                    entry = {"sheet": sheet, "kind": "extremes_high", "data": []}
            else:
                # Unknown kind (ignore gracefully)
                entry = {"sheet": sheet, "kind": kind, "data": []}
            out_items.append(entry)
        except Exception:
            # Skip bad items, continue with others
            continue
    payload = {"compressed": out_items}
    payload_bytes = len(_serialize_json_compact(payload))
    payload["_bytes"] = payload_bytes
    if first_art is not None:
        payload["_first_artifact"] = first_art
        payload["_used_columns_first"] = used_cols
    return payload


def _build_compression_payload(sess: "SessionData", sheets: List[str], matched_cols_map: Dict[str, List[str]], limit_bytes: int, message: str = "") -> Dict[str, Any]:
    # Build a compact JSON payload with per-sheet stats and top-k exemplars
    soft = int(limit_bytes * 0.9)
    payload: Dict[str, Any] = {"compressed": []}
    included = 0
    first_table_artifact: Optional[Dict[str, Any]] = None
    used_columns_first: List[str] = []
    # If the question mentions a sum, try to compute SUM(y) per x for explicitly mentioned columns on the first sheet.
    try:
        if sheets:
            sheet0 = sheets[0]
            prof0 = _profile_by_sheet(sess, sheet0)
            explicit = matched_cols_map.get(sheet0) or []
            x_col_exp: Optional[str] = None
            y_col_exp: Optional[str] = None
            if prof0 and explicit:
                for nm in explicit:
                    if x_col_exp is None and any(c.name == nm and not _is_numeric_dtype_str(c.dtype) for c in prof0.columns):
                        x_col_exp = nm
                    if y_col_exp is None and any(c.name == nm and _is_numeric_dtype_str(c.dtype) for c in prof0.columns):
                        y_col_exp = nm
            if x_col_exp and y_col_exp:
                group_item = _execute_group_sum(sess, sheet0, x_col_exp, y_col_exp, top_k=10)
                candidate_payload = {"compressed": payload["compressed"] + [group_item]}
                if len(_serialize_json_compact(candidate_payload)) <= soft:
                    payload["compressed"].append(group_item)
                    included += 1
                    rows = group_item.get("data") or []
                    if rows and first_table_artifact is None:
                        first_table_artifact = {"type": "table", "columns": [x_col_exp, f"sum_{y_col_exp}"], "rows": rows}
                        used_columns_first = [x_col_exp, f"sum_{y_col_exp}"]
    except Exception:
        # non-fatal
        pass
    for s in sheets:
        spec = _build_compression_spec(sess, s, matched_cols_map, top_k=10)
        if not spec:
            continue
        # Try with decreasing k to fit budget if needed
        k = int(spec.operations["topk"]["limit"])
        while k >= 3:
            spec.operations["topk"]["limit"] = k
            comp = _execute_compression(sess, s, spec)
            candidate = {"sheet": s, "y": spec.inputs["columns"][1], "x": spec.inputs["columns"][0], "stats": comp["stats"], "topk": comp["topk"]}
            candidate_payload = {"compressed": payload["compressed"] + [candidate]}
            candidate_bytes = len(_serialize_json_compact(candidate_payload))
            if candidate_bytes <= soft or included == 0:
                payload["compressed"].append(candidate)
                included += 1
                # Prepare a simple table artifact for the first included sheet
                if first_table_artifact is None and comp["topk"]:
                    first_table_artifact = {"type": "table", "columns": [spec.inputs["columns"][0], spec.inputs["columns"][1]], "rows": comp["topk"]}
                    used_columns_first = [spec.inputs["columns"][0], spec.inputs["columns"][1]]
                break
            k = max(3, k // 2)
        # Stop early if payload is significantly filled
        if len(_serialize_json_compact(payload)) >= soft:
            break
    payload["_bytes"] = len(_serialize_json_compact(payload))
    payload["_first_artifact"] = first_table_artifact
    payload["_used_columns_first"] = used_columns_first
    return payload


def _explicit_columns_from_message(message: str, columns: List[str]) -> List[str]:
    """
    Return column names that are explicitly mentioned in the user's message (case-insensitive),
    preserving order of appearance in the message.
    - Normalizes both message and column labels by lowercasing and replacing non-alphanumerics with underscores.
    - Matches by exact normalized token or normalized substring presence.
    - Returns original column names in the order they appear in the raw message when possible, else by normalized index.
    """
    try:
        import re
    except Exception:
        re = None  # type: ignore

    def _norm(s: str) -> str:
        t = (s or "").strip().lower()
        if re:
            t = re.sub(r"[^a-z0-9]+", "_", t)
            t = re.sub(r"_+", "_", t).strip("_")
        else:
            # fallback: lightweight normalization
            for ch in [",", ".", ":", ";", "-", "/", "\\", "(", ")", "[", "]", "{", "}", "'", '"']:
                t = t.replace(ch, " ")
            t = "_".join([p for p in t.split() if p])
        return t

    raw_msg = message or ""
    msg = raw_msg.lower()
    norm_msg = _norm(raw_msg)
    norm_tokens = set(norm_msg.split("_"))

    # Build normalized map for columns
    col_map: List[tuple[str, str]] = [(col, _norm(str(col))) for col in columns]

    hits: List[tuple[int, str]] = []
    for orig, norm in col_map:
        # prefer exact token match of normalized label
        idx = -1
        if norm in norm_tokens:
            # try to find the original label position in the raw (lowercased) message for ordering
            idx = msg.find(str(orig).lower())
            if idx < 0:
                # fallback: find normalized position
                idx = norm_msg.find(norm)
        elif norm and norm in norm_msg:
            idx = norm_msg.find(norm)
        if idx >= 0:
            hits.append((idx, orig))

    hits.sort(key=lambda t: t[0])
    return [name for _, name in hits]


def _get_sheet_columns(sess: "SessionData", sheet: str) -> List[str]:
    for prof in sess.profiles:
        if prof.sheet == sheet:
            return [c.name for c in prof.columns]
    return []


def _heuristic_match(sess: "SessionData", message: str, top_k: int = 1) -> List[Dict[str, Any]]:
    # Use existing sheet selection heuristic and simple column cues (no curated lists)
    sheets = _select_relevant_sheets(sess, message, top_k=top_k)
    contains_pct = "%" in (message or "")
    candidates: List[Dict[str, Any]] = []
    for s in sheets:
        cols = _get_sheet_columns(sess, s)
        picked = []
        if contains_pct:
            picked = [c for c in cols if "%" in c][:2]
        if not picked:
            picked = cols[:2]
        candidates.append({"sheet": s, "columns": picked, "score": 0.7})
    return candidates


async def _call_fast(messages: List[Dict[str, str]], max_tokens: int = 512, timeout: int = 12, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    token = settings.SCW_SECRET_KEY or settings.SCW_ACCESS_KEY or settings.SCW_API_KEY
    if not token or not settings.SCW_ENDPOINT or not settings.FAST_MODEL:
        raise RuntimeError("LLM FAST model not configured")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    # Optional Scaleway scoping headers (project/organization only)
    if settings.SCW_DEFAULT_PROJECT_ID:
        headers["X-Project-Id"] = settings.SCW_DEFAULT_PROJECT_ID
    if settings.SCW_DEFAULT_ORGANIZATION_ID:
        headers["X-Organization-Id"] = settings.SCW_DEFAULT_ORGANIZATION_ID
    payload: Dict[str, Any] = {"model": settings.FAST_MODEL, "messages": messages, "max_tokens": max_tokens, "temperature": 0}
    if extra:
        payload.update(extra)
    url = settings.SCW_ENDPOINT.rstrip("/") + "/chat/completions"
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(url, json=payload, headers=headers)
        r.raise_for_status()
        return r.json()


async def _llm_match(sess: "SessionData", message: str) -> Dict[str, Any]:
    # Build compact metadata: sheet names, top columns, buddy info (short)
    sheets_meta: List[Dict[str, Any]] = []
    for prof in sess.profiles:
        cols = [c.name for c in prof.columns][:200]
        bi = sess.buddy_info.get(prof.sheet)
        if isinstance(bi, str) and len(bi) > 300:
            bi = bi[:300] + "…"
        sheets_meta.append({"name": prof.sheet, "columns": cols, "buddy_info": bi or ""})
    system = (
        "You identify which worksheet(s) and columns are relevant to answer the user's question. "
        "Use only the provided sheet and column metadata. Output STRICT JSON only. No prose. No code fences."
    )
    user = json.dumps({
        "question": message,
        "sheets": sheets_meta
    }, ensure_ascii=False)
    # First attempt: enforce JSON via response_format
    res = await _call_fast(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
            {"role": "user", "content": "Return JSON: {\"sheets\":[{\"name\":\"...\",\"score\":0-1,\"columns\":[\"col\",...]}, ...]} (max 3)."}
        ],
        max_tokens=384,
        extra={"response_format": {"type": "json_object"}, "temperature": 0}
    )
    content = res.get("choices", [{}])[0].get("message", {}).get("content", "")
    # Helper to strip common code fences if model ignored response_format
    def _strip_fences(txt: str) -> str:
        t = txt.strip()
        if t.startswith("```"):
            t = t.split("```", 1)[-1]
        if t.startswith("json"):
            t = t[len("json"):].lstrip()
        if t.endswith("```"):
            t = t[: -3]
        return t.strip()
    try:
        parsed = json.loads(content)
    except Exception:
        # Retry: strip fences and try again
        try:
            parsed = json.loads(_strip_fences(content if isinstance(content, str) else ""))
        except Exception as e1:
            # Final retry: re-ask with an even stricter instruction
            res2 = await _call_fast(
                messages=[
                    {"role": "system", "content": "Output STRICT JSON only. No preface. No code fences. " + system},
                    {"role": "user", "content": user},
                    {"role": "user", "content": "Return: {\"sheets\":[{\"name\":\"...\",\"score\":0-1,\"columns\":[\"col\",...]}, ...]} (max 3). JSON ONLY."}
                ],
                max_tokens=320,
                extra={"response_format": {"type": "json_object"}, "temperature": 0}
            )
            content2 = res2.get("choices", [{}])[0].get("message", {}).get("content", "")
            try:
                parsed = json.loads(content2)
            except Exception as e2:
                raise RuntimeError(f"LLM match parse error: {str(e2)}")
    # normalize
    sheets = parsed.get("sheets", [])
    norm = []
    for s in sheets:
        norm.append({
            "name": s.get("name", ""),
            "score": float(s.get("score", 0.0)),
            "columns": list(s.get("columns", []))[:10]
        })
    return {"sheets": norm}


async def _llm_pick_sheets(sess: "SessionData", message: str, top_k: int = 1) -> List[str]:
    """
    Ask the FAST model to pick the most relevant sheet names based on sheet metadata.
    Returns a list of sheet names (length up to top_k). JSON enforced; no curated language lists.
    """
    sheets_meta = [{"name": p.sheet, "columns": [c.name for c in p.columns][:50], "buddy_info": (sess.buddy_info.get(p.sheet) or "")[:160]} for p in sess.profiles]
    system = (
        "You select which sheet(s) are relevant for answering the user's question. "
        "Use only the provided metadata. Output STRICT JSON only: {\"sheets\":[\"name1\",\"name2\",...]} with up to top_k items."
    )
    user = json.dumps({"question": message, "sheets": sheets_meta, "top_k": top_k}, ensure_ascii=False)
    res = await _call_fast(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
            {"role": "user", "content": "JSON ONLY. Example: {\"sheets\":[\"Main\"]}"}
        ],
        max_tokens=120,
        extra={"response_format": {"type": "json_object"}, "temperature": 0}
    )
    try:
        parsed = json.loads(res.get("choices", [{}])[0].get("message", {}).get("content", "{}"))
        sheets = [str(s) for s in parsed.get("sheets", []) if isinstance(s, str)]
        # keep only sheets that exist
        allowed = set(p.sheet for p in sess.profiles)
        return [s for s in sheets if s in allowed][:top_k]
    except Exception:
        return []


async def _llm_pick_columns_for_sheet(sess: "SessionData", sheet: str, message: str, max_cols: int = 3) -> List[str]:
    """
    Ask the FAST model to pick the most relevant columns for a given sheet.
    Returns a list of column names (up to max_cols). JSON enforced.
    """
    prof = _profile_by_sheet(sess, sheet)
    if not prof:
        return []
    cols = [c.name for c in prof.columns]
    system = (
        "You select which column(s) from a single sheet are relevant to answer the user's question. "
        "Use only the provided column names and types. Output STRICT JSON only: {\"columns\":[\"col1\",\"col2\",...]}, up to max_cols."
    )
    user = json.dumps({
        "question": message,
        "sheet": sheet,
        "columns": [{"name": c.name, "dtype": c.dtype, "cardinality": c.cardinality} for c in prof.columns],
        "max_cols": max_cols
    }, ensure_ascii=False)
    res = await _call_fast(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
            {"role": "user", "content": "JSON ONLY. Example: {\"columns\":[\"A\",\"B\"]}"}
        ],
        max_tokens=150,
        extra={"response_format": {"type": "json_object"}, "temperature": 0}
    )
    try:
        parsed = json.loads(res.get("choices", [{}])[0].get("message", {}).get("content", "{}"))
        chosen = [str(c) for c in parsed.get("columns", []) if isinstance(c, str)]
        # keep only existing
        allowed = set(cols)
        return [c for c in chosen if c in allowed][:max_cols]
    except Exception:
        return []


# =========================
# LLM (full) preparation helpers (Task 10)
# =========================
def _serialize_json_compact(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _bytes_len(x: Any) -> int:
    try:
        if isinstance(x, (bytes, bytearray)):
            return len(x)
        return len(str(x).encode("utf-8"))
    except Exception:
        return 0


def _sheet_head(sess: "SessionData", sheet: str, max_rows: int = 30) -> List[Dict[str, Any]]:
    table = sess.sheet_tables.get(sheet)
    if not table:
        return []
    try:
        df = sess.conn.execute(f'SELECT * FROM "{table}" LIMIT {int(max_rows)}').df()
        # Convert to plain JSON-friendly types
        return json.loads(df.to_json(orient="records", force_ascii=False))
    except Exception:
        return []


def _collect_llm_payload(sess: "SessionData", sheets: List[str], limit_bytes: int) -> Dict[str, Any]:
    # Build per-sheet summaries and add small head samples until under ~90% of limit
    soft = int(limit_bytes * 0.9)
    payload: Dict[str, Any] = {"sheets": []}
    size = _bytes_len(_serialize_json_compact(payload))
    for s in sheets:
        prof = _profile_by_sheet(sess, s)
        if not prof:
            continue
        summary = {
            "sheet": s,
            "row_count": prof.row_count,
            "columns": [{"name": c.name, "dtype": c.dtype} for c in prof.columns],
            "buddy_info": sess.buddy_info.get(s, "")
        }
        head_rows = _sheet_head(sess, s, max_rows=20)
        entry = {"summary": summary, "head": head_rows}
        candidate_payload = {"sheets": payload["sheets"] + [entry]}
        candidate_bytes = _bytes_len(_serialize_json_compact(candidate_payload))
        if candidate_bytes <= soft or len(payload["sheets"]) == 0:
            payload["sheets"].append(entry)
            size = candidate_bytes
        else:
            # Try summary-only (no head) if head would exceed budget
            entry_shallow = {"summary": summary, "head": []}
            candidate_payload2 = {"sheets": payload["sheets"] + [entry_shallow]}
            candidate_bytes2 = _bytes_len(_serialize_json_compact(candidate_payload2))
            if candidate_bytes2 <= soft:
                payload["sheets"].append(entry_shallow)
                size = candidate_bytes2
            # else: skip this sheet
    return payload


async def _call_llm(messages: List[Dict[str, str]], max_tokens: int = 800, timeout: int = 30, override_model: Optional[str] = None) -> Dict[str, Any]:
    token = settings.SCW_SECRET_KEY or settings.SCW_ACCESS_KEY or settings.SCW_API_KEY
    if not token or not settings.SCW_ENDPOINT or not settings.LLM_MODEL:
        raise RuntimeError("LLM model not configured")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    # Optional Scaleway scoping headers (project/organization only)
    if settings.SCW_DEFAULT_PROJECT_ID:
        headers["X-Project-Id"] = settings.SCW_DEFAULT_PROJECT_ID
    if settings.SCW_DEFAULT_ORGANIZATION_ID:
        headers["X-Organization-Id"] = settings.SCW_DEFAULT_ORGANIZATION_ID
    model_name = override_model or settings.LLM_MODEL
    payload = {"model": model_name, "messages": messages, "max_tokens": max_tokens, "temperature": 0.3}
    url = settings.SCW_ENDPOINT.rstrip("/") + "/chat/completions"
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(url, json=payload, headers=headers)
        r.raise_for_status()
        return r.json()

# =========================
# Upload and Profile Endpoints
# =========================
@app.post("/upload_sample", response_model=UploadResponse)
async def upload_sample() -> UploadResponse:
    # Convenience endpoint to load the bundled sample workbook without using the file picker
    filename = "Excel/Forecast_zu_Plan_Entgelt.xlsx"
    try:
        content = open(filename, "rb").read()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Sample file not found: {e}")

    t0 = time.time()
    wid = sessions.create()
    debug_store.log(wid, "ingestion", "upload_sample_received", details={"filename": os.path.basename(filename)})

    # Read all sheets
    try:
        sheets: Dict[str, pd.DataFrame] = pd.read_excel(io.BytesIO(content), sheet_name=None, engine="openpyxl")
    except Exception as e:
        debug_store.log(wid, "ingestion", "parse_error", level="ERROR", details={"error": str(e)})
        sessions.destroy(wid)
        raise HTTPException(status_code=400, detail=f"Failed to parse Excel: {e}")

    debug_store.log(wid, "ingestion", "sheets_discovered", details={"sheets": list(sheets.keys())})
    sess = sessions.get(wid)

    # Register sheets in DuckDB and profile
    for sname, df in sheets.items():
        df.columns = [str(c) for c in df.columns]
        try:
            debug_store.log(wid, "ingestion", "rows_counted", details={"sheet": sname, "rows": int(len(df))})
        except Exception:
            debug_store.log(wid, "ingestion", "rows_counted", details={"sheet": sname})

        table = _register_sheet(sess.conn, wid, sname, df)
        sess.sheet_tables[sname] = table
        debug_store.log(wid, "ingestion", "table_registered", details={"sheet": sname, "table": table})

    profiles: List[SheetProfile] = []
    for sname, df in sheets.items():
        prof = _profile_sheet(sname, df)
        profiles.append(prof)
        debug_store.log(
            wid,
            "profiling",
            "sheet_profiled",
            details={"sheet": sname, "row_count": prof.row_count, "byte_size": prof.byte_size},
        )
    sess.profiles = profiles
    sess.buddy_info = _parse_buddy_info(sheets)
    debug_store.log(wid, "profiling", "profile_complete", details={"sheets": len(profiles), "has_buddy_info": bool(sess.buddy_info)})

    elapsed_ms = int((time.time() - t0) * 1000)
    debug_store.log(wid, "ingestion", "upload_done", metrics={"latency_ms": elapsed_ms})

    return UploadResponse(
        workbookId=wid,
        profileSummary={
            "sheetCount": len(sheets),
            "sheets": list(sheets.keys()),
            "hasBuddyInfo": bool(sess.buddy_info),
            "ingestionMs": elapsed_ms,
        },
    )
@app.post("/upload", response_model=UploadResponse)
async def upload(file: UploadFile = File(...)) -> UploadResponse:
    if not file.filename.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Only .xlsx supported in Phase 1")

    t0 = time.time()
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")

    wid = sessions.create()
    debug_store.log(wid, "ingestion", "upload_received", details={"filename": file.filename})

    # Read all sheets
    try:
        sheets: Dict[str, pd.DataFrame] = pd.read_excel(io.BytesIO(content), sheet_name=None, engine="openpyxl")
    except Exception as e:
        debug_store.log(wid, "ingestion", "parse_error", level="ERROR", details={"error": str(e)})
        sessions.destroy(wid)
        raise HTTPException(status_code=400, detail=f"Failed to parse Excel: {e}")

    debug_store.log(wid, "ingestion", "sheets_discovered", details={"sheets": list(sheets.keys())})

    sess = sessions.get(wid)

    # Register sheets in DuckDB and profile
    for sname, df in sheets.items():
        # Ensure column names are strings
        df.columns = [str(c) for c in df.columns]
        # Log row count early (ingestion)
        try:
            debug_store.log(wid, "ingestion", "rows_counted", details={"sheet": sname, "rows": int(len(df))})
        except Exception:
            debug_store.log(wid, "ingestion", "rows_counted", details={"sheet": sname})

        # Register
        table = _register_sheet(sess.conn, wid, sname, df)
        sess.sheet_tables[sname] = table
        debug_store.log(wid, "ingestion", "table_registered", details={"sheet": sname, "table": table})

    # Profiling
    profiles: List[SheetProfile] = []
    for sname, df in sheets.items():
        prof = _profile_sheet(sname, df)
        profiles.append(prof)
        debug_store.log(
            wid,
            "profiling",
            "sheet_profiled",
            details={"sheet": sname, "row_count": prof.row_count, "byte_size": prof.byte_size},
        )

    sess.profiles = profiles
    # BUDDY_INFO
    sess.buddy_info = _parse_buddy_info(sheets)
    debug_store.log(
        wid,
        "profiling",
        "profile_complete",
        details={"sheets": len(profiles), "has_buddy_info": bool(sess.buddy_info)},
    )

    elapsed_ms = int((time.time() - t0) * 1000)
    debug_store.log(wid, "ingestion", "upload_done", metrics={"latency_ms": elapsed_ms})

    return UploadResponse(
        workbookId=wid,
        profileSummary={
            "sheetCount": len(sheets),
            "sheets": list(sheets.keys()),
            "hasBuddyInfo": bool(sess.buddy_info),
            "ingestionMs": elapsed_ms,
        },
    )


@app.post("/upload_parquet_zip", response_model=UploadResponse)
async def upload_parquet_zip(file: UploadFile = File(...)) -> UploadResponse:
    """
    Accepts a ZIP container with:
      - manifest.json:
        {
          "format": "4plan.workbook.parquet.v1",
          "workbook": "source.xlsx",
          "sheets": [ { "name": "SheetA", "file": "sheets/SheetA.parquet" }, ... ],
          "metadata": { "buddy_info": { "worksheets": { "SheetA": "..." } } }
        }
      - sheets/<name>.parquet (ZSTD or similar compression)
    Registers each sheet as a DuckDB view over the Parquet file for the session, profiles sheets,
    and returns the same response structure as /upload.
    """
    if not file.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Expected a .zip container with manifest.json and Parquet files")

    t0 = time.time()
    wid = sessions.create()
    debug_store.log(wid, "ingestion", "parquet_zip_received", details={"filename": file.filename})

    # Create a unique temp dir for this workbook; keep it until session destroy
    tmpdir = tempfile.mkdtemp(prefix=f"parquet_{wid}_")
    try:
        content = await file.read()
        if not content:
            raise HTTPException(status_code=400, detail="Empty zip file")

        zippath = os.path.join(tmpdir, "workbook.parquet.zip")
        with open(zippath, "wb") as f:
            f.write(content)

        try:
            with zipfile.ZipFile(zippath, "r") as zf:
                zf.extractall(tmpdir)
            debug_store.log(wid, "ingestion", "parquet_zip_extracted", details={"tmpdir": tmpdir})
        except Exception as e:
            debug_store.log(wid, "ingestion", "zip_extract_error", level="ERROR", details={"error": str(e)})
            raise HTTPException(status_code=400, detail=f"Failed to extract zip: {e}")

        manifest_path = os.path.join(tmpdir, "manifest.json")
        if not os.path.exists(manifest_path):
            raise HTTPException(status_code=400, detail="manifest.json missing in zip")
        try:
            manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
        except Exception as e:
            debug_store.log(wid, "ingestion", "manifest_parse_error", level="ERROR", details={"error": str(e)})
            raise HTTPException(status_code=400, detail=f"Failed to parse manifest.json: {e}")

        fmt = str(manifest.get("format") or "")
        if not fmt.startswith("4plan.workbook.parquet."):
            raise HTTPException(status_code=400, detail="Unsupported manifest format (expected 4plan.workbook.parquet.*)")

        sheets = manifest.get("sheets") or []
        if not isinstance(sheets, list) or not sheets:
            raise HTTPException(status_code=400, detail="Manifest has no sheets[]")

        sess = sessions.get(wid)
        # Keep temp dir on session for cleanup later
        try:
            sess.temp_paths.append(tmpdir)
        except Exception:
            pass

        # Register Parquet-backed views
        for s in sheets:
            try:
                sname = str(s.get("name"))
                relfile = str(s.get("file"))
            except Exception:
                continue
            if not sname or not relfile:
                continue
            abspath = os.path.join(tmpdir, relfile)
            if not os.path.exists(abspath):
                debug_store.log(wid, "ingestion", "parquet_missing", level="ERROR", details={"sheet": sname, "path": relfile})
                continue
            # Build a namespaced view name
            table = f"{wid}__{sname}".replace(" ", "_")
            path_sql = abspath.replace("'", "''")
            try:
                # Create a view over the Parquet file (deferred scan by DuckDB)
                sess.conn.execute(f'CREATE OR REPLACE VIEW "{table}" AS SELECT * FROM read_parquet(\'{path_sql}\')')
                sess.sheet_tables[sname] = table
                debug_store.log(wid, "ingestion", "parquet_view_created", details={"sheet": sname, "table": table})
            except Exception as e:
                debug_store.log(wid, "ingestion", "parquet_view_error", level="ERROR", details={"sheet": sname, "error": str(e)})

        # Build profiles using pandas dataframes (simple v1; can be optimized later)
        profiles: List[SheetProfile] = []
        for sname in list(sess.sheet_tables.keys()):
            table = sess.sheet_tables.get(sname)
            if not table:
                continue
            try:
                # Load into pandas to reuse existing profiler
                df = sess.conn.execute(f'SELECT * FROM "{table}"').df()
                prof = _profile_sheet(sname, df)
                profiles.append(prof)
                debug_store.log(
                    wid,
                    "profiling",
                    "sheet_profiled",
                    details={"sheet": sname, "row_count": prof.row_count, "byte_size": prof.byte_size},
                )
            except Exception as e:
                debug_store.log(wid, "profiling", "profile_error", level="ERROR", details={"sheet": sname, "error": str(e)})

        sess.profiles = profiles
        # BUDDY_INFO from manifest metadata (optional)
        try:
            meta = manifest.get("metadata") or {}
            buddy = meta.get("buddy_info") or {}
            # Expected shape is {"worksheets": {sheet: info}}
            sess.buddy_info = buddy.get("worksheets") if isinstance(buddy, dict) else {}
        except Exception:
            sess.buddy_info = {}

        elapsed_ms = int((time.time() - t0) * 1000)
        debug_store.log(wid, "ingestion", "upload_done", metrics={"latency_ms": elapsed_ms})

        return UploadResponse(
            workbookId=wid,
            profileSummary={
                "sheetCount": len(sess.sheet_tables),
                "sheets": list(sess.sheet_tables.keys()),
                "hasBuddyInfo": bool(sess.buddy_info),
                "ingestionMs": elapsed_ms,
            },
        )
    except HTTPException:
        # Let FastAPI handle HTTPExceptions
        raise
    except Exception as e:
        # Cleanup dangling session on error
        try:
            sessions.destroy(wid)
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=f"Failed to ingest parquet zip: {e}")

@app.get("/profile/{workbookId}", response_model=ProfileResponse)
async def get_profile(workbookId: str) -> ProfileResponse:
    try:
        sess = sessions.get(workbookId)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown workbookId")

    debug_store.log(workbookId, "profiling", "profile_requested")
    return ProfileResponse(workbookId=workbookId, sheets=sess.profiles, buddy_info=sess.buddy_info)


# =========================
# Chat (Phase 3: routing + size budget)
# =========================
@app.post("/chat/{workbookId}", response_model=ChatResponse)
async def chat(workbookId: str, req: ChatRequest) -> ChatResponse:
    try:
        sess = sessions.get(workbookId)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown workbookId")

    message = req.message or ""
    debug_store.log(workbookId, "parse", "received_query", details={"message": message})
    intent = _detect_intent(message)
    debug_store.log(workbookId, "routing", "intent_detected", details={"intent": intent})

    # Task 6: LLM-based column/sheet matching with heuristic fallback
    matched_sheets: List[str] = []
    matched_cols_map: Dict[str, List[str]] = {}
    match_strategy = "heuristic"
    try:
        res = await _llm_match(sess, message)
        if res and res.get("sheets"):
            matched_sheets = [s["name"] for s in res["sheets"]][:3]
            matched_cols_map = {s["name"]: s.get("columns", []) for s in res["sheets"]}
            match_strategy = "llm"
            debug_store.log(workbookId, "matching", "llm_match", details=res)
            # If user explicitly mentioned columns, prefer those for matched sheets
            try:
                for s in matched_sheets:
                    prof = _profile_by_sheet(sess, s)
                    if prof:
                        cols_all = [c.name for c in prof.columns]
                        explicit = _explicit_columns_from_message(message, cols_all)
                        if explicit:
                            matched_cols_map[s] = explicit
                            debug_store.log(workbookId, "matching", "explicit_columns_sheet", details={"sheet": s, "explicit": explicit})
                if any(matched_cols_map.get(s) for s in matched_sheets):
                    debug_store.log(workbookId, "matching", "explicit_columns", details={"matched_cols_map": matched_cols_map})
            except Exception as _e:
                debug_store.log(workbookId, "matching", "explicit_columns_error", level="ERROR", details={"error": str(_e)})
    except Exception as e:
        debug_store.log(workbookId, "matching", "llm_error", level="ERROR", details={"error": str(e)})

    # Preference step: if the user's message explicitly mentions column names that co-exist on a sheet,
    # prefer that sheet and those columns (data-driven, case-insensitive; no curated lists).
    try:
        # Gather explicit mentions across all sheets
        best_sheet = None
        best_cols: List[str] = []
        for prof in sess.profiles:
            cols_all = [c.name for c in prof.columns]
            explicit = _explicit_columns_from_message(message, cols_all)
            if len(explicit) >= 2:
                # Prefer one non-numeric (group key) and one numeric (measure) if available
                has_non_num = any(any(c.name == nm and not _is_numeric_dtype_str(c.dtype) for c in prof.columns) for nm in explicit)
                has_num = any(any(c.name == nm and _is_numeric_dtype_str(c.dtype) for c in prof.columns) for nm in explicit)
                if has_non_num and has_num:
                    best_sheet = prof.sheet
                    best_cols = explicit
                    break
        if best_sheet:
            matched_sheets = [best_sheet]
            matched_cols_map[best_sheet] = best_cols
            match_strategy = "llm" if match_strategy == "llm" else "heuristic"
            debug_store.log(workbookId, "matching", "explicit_columns_prefer_sheet", details={"sheet": best_sheet, "columns": best_cols})
    except Exception as _e:
        debug_store.log(workbookId, "matching", "explicit_prefer_error", level="ERROR", details={"error": str(_e)})

    if not matched_sheets:
        # Ask LLM to pick relevant sheet(s) and columns (language-agnostic; no heuristics)
        try:
            sheets_ai = await _llm_pick_sheets(sess, message, top_k=3)
            if sheets_ai:
                matched_sheets = sheets_ai
                debug_store.log(workbookId, "matching", "llm_pick_sheets", details={"sheets": matched_sheets})
                for s in matched_sheets:
                    cols_ai = await _llm_pick_columns_for_sheet(sess, s, message, max_cols=3)
                    if cols_ai:
                        matched_cols_map[s] = cols_ai
                        debug_store.log(workbookId, "matching", "llm_pick_columns", details={"sheet": s, "columns": cols_ai})
        except Exception as _e:
            debug_store.log(workbookId, "matching", "llm_pick_error", level="ERROR", details={"error": str(_e)})
        # Optional heuristic fallback (opt-in only)
        if not matched_sheets and settings.HEURISTIC_FALLBACK_ENABLED:
            cand = _heuristic_match(sess, message, top_k=3)
            matched_sheets = [c["sheet"] for c in cand]
            matched_cols_map = {c["sheet"]: c.get("columns", []) for c in cand}
            debug_store.log(workbookId, "matching", "heuristic_match", details={"candidates": cand})
            try:
                for s in matched_sheets:
                    prof = _profile_by_sheet(sess, s)
                    if prof:
                        cols_all = [c.name for c in prof.columns]
                        explicit = _explicit_columns_from_message(message, cols_all)
                        if explicit:
                            matched_cols_map[s] = explicit
                            debug_store.log(workbookId, "matching", "explicit_columns_sheet", details={"sheet": s, "explicit": explicit})
                if any(matched_cols_map.get(s) for s in matched_sheets):
                    debug_store.log(workbookId, "matching", "explicit_columns", details={"matched_cols_map": matched_cols_map})
            except Exception as _e:
                debug_store.log(workbookId, "matching", "explicit_columns_error", level="ERROR", details={"error": str(_e)})

    relevant = matched_sheets or _select_relevant_sheets(sess, message, top_k=1)
    bytes_sum = _sum_bytes_for_sheets(sess, relevant)
    debug_store.log(workbookId, "routing", "relevant_sheets_selected", details={"sheets": relevant}, metrics={"size_bytes": bytes_sum})

    # Determine mode
    mode = None
    if req.modeOverride:
        mode = req.modeOverride
        reason = "override"
    else:
        if intent in ("table", "chart"):
            mode = "DirectTable" if intent == "table" else "DirectChart"
            reason = "intent_direct"
        else:
            limit = settings.MAX_CONTENT_SIZE_BYTES
            if bytes_sum <= limit:
                mode = "LLM_full"
                reason = "under_budget"
            else:
                mode = "LLM_compression"
                reason = "over_budget"

    debug_store.log(
        workbookId,
        "routing",
        "mode_selected",
        details={"reason": reason, "intent": intent, "selected": mode, "sheets": relevant},
        metrics={"size_bytes": bytes_sum, "limit": settings.MAX_CONTENT_SIZE_BYTES},
        mode=mode,
    )

    artifacts: Optional[List[Dict[str, Any]]] = None
    answer_md = ""
    used_columns: List[str] = []

    if mode == "DirectTable":
        # Task 8: ScriptSpec -> codegen -> execute for a simple top-k table
        sheet = relevant[0] if relevant else (sess.profiles[0].sheet if sess.profiles else "")
        spec = _build_direct_table_spec(sess, sheet, matched_cols_map, top_k=5)
        if spec:
            debug_store.log(workbookId, "spec", "direct_table_spec", details=spec.model_dump())
            table = sess.sheet_tables.get(sheet)
            if table:
                sql = _render_topk_sql(table, spec.inputs["columns"][0], spec.inputs["columns"][1], spec.operations["limit"], ascending=True)
                # Avoid logging full SQL if very long
                debug_store.log(workbookId, "codegen", "sql_generated", details={"sql": sql[:400], "sheet": sheet})
                t0_exec = time.time()
                rows = sess.conn.execute(sql).fetchall()
                elapsed_ms = int((time.time() - t0_exec) * 1000)
                # Task 12: run minimal shaping in sandbox (no network, resource-limited)
                try:
                    sb = _sandbox_run("format_table", {"columns": [spec.inputs["columns"][0], spec.inputs["columns"][1]], "rows": rows, "max_rows": 200})
                    artifacts = [{"type": "table", "columns": sb["columns"], "rows": sb["rows"]}]
                except Exception as _sb_e:
                    # fallback without sandbox
                    artifacts = [{"type": "table", "columns": [spec.inputs["columns"][0], spec.inputs["columns"][1]], "rows": rows}]
                used_columns = [spec.inputs["columns"][0], spec.inputs["columns"][1]]
                debug_store.log(
                    workbookId,
                    "execute",
                    "direct_table_done",
                    details={"sheet": sheet},
                    metrics={"row_count": len(rows), "latency_ms": elapsed_ms},
                    mode=mode,
                )
                # Markdown preview
                cols = used_columns
                header = "| " + " | ".join(cols) + " |"
                sep = "| " + " | ".join(["---"] * len(cols)) + " |"
                rows_md = "\n".join("| " + " | ".join(str(c) for c in row) + " |" for row in rows)
                answer_md = f"Direct Python table preview (first rows) from sheet: {sheet}\n\n{header}\n{sep}\n{rows_md}"
                debug_store.log(
                    workbookId,
                    "execute",
                    "direct_table_done",
                    details={"sheet": sheet},
                    metrics={"row_count": len(rows), "latency_ms": elapsed_ms},
                    mode=mode,
                )
                # Markdown preview
                cols = used_columns
                header = "| " + " | ".join(cols) + " |"
                sep = "| " + " | ".join(["---"] * len(cols)) + " |"
                rows_md = "\n".join("| " + " | ".join(str(c) for c in row) + " |" for row in rows)
                answer_md = f"Direct Python table preview (first rows) from sheet: {sheet}\n\n{header}\n{sep}\n{rows_md}"
            else:
                # Fallback if table handle missing
                art = _direct_table_artifact(sess, sheet, top_k=5)
                artifacts = [art]
                used_columns = art.get("columns", [])
                debug_store.log(
                    workbookId,
                    "execute",
                    "direct_table_done",
                    details={"sheet": sheet, "fallback": True, "reason": "no_table_handle"},
                    metrics={"row_count": len(art.get("rows", []))},
                    mode=mode,
                )
                if art.get("columns") and art.get("rows") is not None:
                    cols = art["columns"]
                    header = "| " + " | ".join(cols) + " |"
                    sep = "| " + " | ".join(["---"] * len(cols)) + " |"
                    rows_md = "\n".join("| " + " | ".join(str(c) for c in row) + " |" for row in art["rows"])
                    answer_md = f"Direct Python table preview (first rows) from sheet: {sheet}\n\n{header}\n{sep}\n{rows_md}"
                else:
                    answer_md = f"Direct Python table could not be generated for sheet: {sheet}"
        else:
            # Fallback to generic artifact if we couldn't build a spec
            art = _direct_table_artifact(sess, sheet, top_k=5)
            artifacts = [art]
            used_columns = art.get("columns", [])
            debug_store.log(
                workbookId,
                "execute",
                "direct_table_done",
                details={"sheet": sheet, "fallback": True},
                metrics={"row_count": len(art.get("rows", []))},
                mode=mode,
            )
            if art.get("columns") and art.get("rows") is not None:
                cols = art["columns"]
                header = "| " + " | ".join(cols) + " |"
                sep = "| " + " | ".join(["---"] * len(cols)) + " |"
                rows_md = "\n".join("| " + " | ".join(str(c) for c in row) + " |" for row in art["rows"])
                answer_md = f"Direct Python table preview (first rows) from sheet: {sheet}\n\n{header}\n{sep}\n{rows_md}"
            else:
                answer_md = f"Direct Python table could not be generated for sheet: {sheet}"
    elif mode == "DirectChart":
        # Task 9: VisualizationSpec -> codegen -> chart artifact (HTML)
        sheet = relevant[0] if relevant else (sess.profiles[0].sheet if sess.profiles else "")
        spec = _build_direct_chart_spec(sess, sheet, matched_cols_map, top_k=10)
        if spec:
            debug_store.log(workbookId, "spec", "chart_spec", details=spec.model_dump())
            table = sess.sheet_tables.get(sheet)
            if table:
                x_col, y_col = spec.inputs["columns"][0], spec.inputs["columns"][1]
                sql = _render_topk_sql(table, x_col, y_col, spec.operations["limit"], ascending=True)
                debug_store.log(workbookId, "codegen", "sql_generated", details={"sql": sql[:400], "sheet": sheet})
                t0_exec = time.time()
                df = sess.conn.execute(sql).df()
                elapsed_ms = int((time.time() - t0_exec) * 1000)
                # Basic bar chart
                title = spec.visualization.get("title") if spec.visualization else None
                fig = px.bar(df, x=x_col, y=y_col, title=title or f"{y_col} nach {x_col}", template="plotly_white")
                html = fig.to_html(include_plotlyjs="cdn", full_html=False)
                artifacts = [{"type": "chart", "format": "html", "html": html, "columns": [x_col, y_col]}]
                used_columns = [x_col, y_col]
                debug_store.log(
                    workbookId, "execute", "chart_done",
                    details={"sheet": sheet, "viz_type": "bar"},
                    metrics={"row_count": int(df.shape[0]), "latency_ms": elapsed_ms},
                    mode=mode,
                )
                answer_md = f"Bar chart of {y_col} by {x_col} (top {spec.operations['limit']}, ascending)."
            else:
                answer_md = "Chart path failed: table handle missing."
        else:
            answer_md = "Chart path could not build a spec for the selected sheet."
    elif mode == "LLM_full":
        # Task 10: Prepare compact context and call LLM for narrative (fallback on error)
        try:
            payload = _collect_llm_payload(sess, relevant, settings.MAX_CONTENT_SIZE_BYTES)
            payload_bytes = _bytes_len(_serialize_json_compact(payload))
            debug_store.log(workbookId, "prepare_llm", "payload_ready", metrics={"payload_bytes": payload_bytes, "limit": settings.MAX_CONTENT_SIZE_BYTES})
            system = (
                "You are a data analyst. Auto-detect the user's language and respond in that language. "
                "Use ONLY the provided context payload from Excel sheets to produce a concise narrative summary, "
                "mentioning key risks/outliers and citing the sheet and column names you used. "
                "Do not fabricate data. If something is unclear, state your assumptions briefly."
            )
            user_msg = {"question": message, "context": payload}
            t0 = time.time()
            narrative_model_used = settings.LLM_MODEL
            try:
                res = await _call_llm(
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": json.dumps(user_msg, ensure_ascii=False)},
                    ],
                    max_tokens=700,
                )
            except httpx.HTTPStatusError as he:
                if getattr(he, "response", None) is not None and he.response.status_code == 403 and settings.FAST_MODEL and settings.FAST_MODEL != "unset":
                    debug_store.log(workbookId, "llm_call", "llm_full_retry_fast_model", details={"from": settings.LLM_MODEL, "to": settings.FAST_MODEL})
                    narrative_model_used = settings.FAST_MODEL
                    res = await _call_llm(
                        messages=[
                            {"role": "system", "content": system},
                            {"role": "user", "content": json.dumps(user_msg, ensure_ascii=False)},
                        ],
                        max_tokens=700,
                        override_model=settings.FAST_MODEL,
                    )
                else:
                    raise
            latency_ms = int((time.time() - t0) * 1000)
            content = res.get("choices", [{}])[0].get("message", {}).get("content", "")
            debug_store.log(workbookId, "llm_call", "llm_full_done", metrics={"latency_ms": latency_ms, "payload_bytes": payload_bytes})
            answer_md = content or f"Narrative generated. payload_bytes={payload_bytes}"
        except Exception as e:
            # Robust fallback: simple programmatic narrative using profiles only
            debug_store.log(workbookId, "llm_call", "llm_full_error", level="ERROR", details={"error": str(e)})
            used = ", ".join(relevant) if relevant else "—"
            answer_md = (
                f"Narrative (fallback without LLM). Selected sheets: {used}. "
                f"Budget allowed size {bytes_sum} ≤ {settings.MAX_CONTENT_SIZE_BYTES}. "
                f"Provide more specific question for a detailed summary."
            )
    else:
        # Task 11: LLM with Python compression (prepare compact aggregates/outliers first)
        comp: Dict[str, Any] = {}
        try:
            # Planner-enabled path: ask LLM to choose compression items, else fallback to deterministic packer
            if settings.REQUIREMENTS_PLANNER_ENABLED:
                try:
                    atlas = _build_workbook_atlas(sess, int(settings.MAX_CONTENT_SIZE_BYTES * 0.2))
                    debug_store.log(workbookId, "planner", "atlas_built", metrics={"payload_bytes": atlas.get("_bytes", 0)})
                    rplan = await _request_requirements_plan(atlas, message, int(settings.MAX_CONTENT_SIZE_BYTES * 0.9))
                    debug_store.log(workbookId, "llm_call", "requirements_plan", details={"tasks": len(rplan.get("tasks", [])), "assumptions": rplan.get("assumptions", [])})
                    comp = _materialize_requirements_plan(sess, rplan, settings.MAX_CONTENT_SIZE_BYTES, workbookId)
                    if not comp.get("compressed"):
                        debug_store.log(workbookId, "execute", "requirements_empty", level="ERROR", details={"reason": "no_items_from_plan"})
                        comp = _build_compression_payload(sess, relevant, matched_cols_map, settings.MAX_CONTENT_SIZE_BYTES, message)
                except Exception as pe:
                    debug_store.log(workbookId, "llm_call", "requirements_plan_error", level="ERROR", details={"error": str(pe)})
                    # fallback to compression menu planner or deterministic packer
                    try:
                        if settings.COMPRESSION_PLANNER_ENABLED:
                            menu = _build_compression_menu(sess, relevant, matched_cols_map, settings.MAX_CONTENT_SIZE_BYTES)
                            debug_store.log(workbookId, "prepare_llm", "compression_menu_built", details={"count": len(menu)})
                            plan = await _request_compression_plan(menu, message, int(settings.MAX_CONTENT_SIZE_BYTES * 0.9))
                            debug_store.log(workbookId, "llm_call", "compression_plan", details={"selection": plan.get("selection", []), "notes": plan.get("notes")})
                            selected_ids = _validate_compression_plan(menu, plan, int(settings.MAX_CONTENT_SIZE_BYTES * 0.9))
                            comp = _materialize_compression_from_selection(sess, selected_ids, matched_cols_map)
                        else:
                            comp = _build_compression_payload(sess, relevant, matched_cols_map, settings.MAX_CONTENT_SIZE_BYTES, message)
                    except Exception as pe2:
                        debug_store.log(workbookId, "llm_call", "compression_plan_error", level="ERROR", details={"error": str(pe2)})
                        comp = _build_compression_payload(sess, relevant, matched_cols_map, settings.MAX_CONTENT_SIZE_BYTES, message)
            elif settings.COMPRESSION_PLANNER_ENABLED:
                try:
                    menu = _build_compression_menu(sess, relevant, matched_cols_map, settings.MAX_CONTENT_SIZE_BYTES)
                    debug_store.log(workbookId, "prepare_llm", "compression_menu_built", details={"count": len(menu)})
                    plan = await _request_compression_plan(menu, message, int(settings.MAX_CONTENT_SIZE_BYTES * 0.9))
                    debug_store.log(workbookId, "llm_call", "compression_plan", details={"selection": plan.get("selection", []), "notes": plan.get("notes")})
                    selected_ids = _validate_compression_plan(menu, plan, int(settings.MAX_CONTENT_SIZE_BYTES * 0.9))
                    comp = _materialize_compression_from_selection(sess, selected_ids, matched_cols_map)
                except Exception as pe:
                    debug_store.log(workbookId, "llm_call", "compression_plan_error", level="ERROR", details={"error": str(pe)})
                    comp = _build_compression_payload(sess, relevant, matched_cols_map, settings.MAX_CONTENT_SIZE_BYTES, message)
            else:
                comp = _build_compression_payload(sess, relevant, matched_cols_map, settings.MAX_CONTENT_SIZE_BYTES, message)
            # Task 12: validate compressed payload in sandbox
            try:
                _ = _sandbox_run("validate_compression", {"compressed": comp.get("compressed", [])})
            except Exception as _sb_e:
                debug_store.log(workbookId, "execute", "sandbox_warning", level="ERROR", details={"error": str(_sb_e)})
            compression_bytes = int(comp.get("_bytes", 0))
            debug_store.log(workbookId, "prepare_llm", "compression_payload_ready", metrics={"payload_bytes": compression_bytes, "limit": settings.MAX_CONTENT_SIZE_BYTES})
            # Optionally surface a small artifact for the first included sheet
            first_art = comp.get("_first_artifact")
            if first_art:
                artifacts = [first_art]
                used_columns = comp.get("_used_columns_first", [])
            system = (
                "You are a data analyst. Auto-detect the user's language and respond in that language. "
                "Use ONLY the provided compressed aggregates/outliers to produce a concise narrative summary, "
                "mentioning key risks/outliers and citing the sheet and column names you used. "
                "Do not fabricate data. If something is unclear, state your assumptions briefly."
            )
            user_msg = {"question": message, "compressed": {"sheets": comp.get("compressed", [])}}
            t0 = time.time()
            narrative_model_used = settings.LLM_MODEL
            try:
                res = await _call_llm(
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": json.dumps(user_msg, ensure_ascii=False)},
                    ],
                    max_tokens=700,
                )
            except httpx.HTTPStatusError as he:
                if getattr(he, "response", None) is not None and he.response.status_code == 403 and settings.FAST_MODEL and settings.FAST_MODEL != "unset":
                    debug_store.log(workbookId, "llm_call", "llm_compress_retry_fast_model", details={"from": settings.LLM_MODEL, "to": settings.FAST_MODEL})
                    narrative_model_used = settings.FAST_MODEL
                    res = await _call_llm(
                        messages=[
                            {"role": "system", "content": system},
                            {"role": "user", "content": json.dumps(user_msg, ensure_ascii=False)},
                        ],
                        max_tokens=700,
                        override_model=settings.FAST_MODEL,
                    )
                else:
                    raise
            latency_ms = int((time.time() - t0) * 1000)
            content = res.get("choices", [{}])[0].get("message", {}).get("content", "")
            debug_store.log(workbookId, "llm_call", "llm_compress_done", metrics={"latency_ms": latency_ms, "payload_bytes": compression_bytes})
            answer_md = content or f"Narrative (compressed) generated. payload_bytes={compression_bytes}"
        except Exception as e:
            # Fallback: summarize compression results locally
            debug_store.log(workbookId, "llm_call", "llm_compress_error", level="ERROR", details={"error": str(e)})
            parts = []
            for entry in comp.get("compressed", []):
                s = entry.get("sheet")
                y = entry.get("y")
                st = entry.get("stats", {})
                parts.append(f"- {s}: {y} avg={st.get('avg')} min={st.get('min')} max={st.get('max')}")
            bullets = "\n".join(parts) if parts else "no compression results"
            answer_md = f"Compressed summary (fallback):\n{bullets}"

    prov_columns = used_columns or (matched_cols_map.get(relevant[0], []) if (relevant and matched_cols_map) else [])
    prov = Provenance(sheets=relevant, columns=prov_columns, joins=[])
    decisions = {
        "intent": intent,
        "mode": mode,
        "size_bytes": bytes_sum,
        "limit": settings.MAX_CONTENT_SIZE_BYTES,
        "relevant_sheets": relevant,
        "question": message,
        "match_strategy": match_strategy,
        "matches": matched_cols_map,
        "compression_bytes": locals().get("compression_bytes"),
        "model_used": locals().get("narrative_model_used"),
    }
    return ChatResponse(answerMarkdown=answer_md, provenance=prov, artifacts=artifacts, decisions=decisions)


# =========================
# Runtime Config Endpoints (editable budget)
# =========================
class SetConfigReq(BaseModel):
    max_content_size_bytes: Optional[int] = None
    scw_api_key: Optional[str] = None
    scw_endpoint: Optional[str] = None
    llm_model: Optional[str] = None
    fast_model: Optional[str] = None
    compression_planner_enabled: Optional[bool] = None
    requirements_planner_enabled: Optional[bool] = None

@app.get("/config")
def get_config() -> Dict[str, Any]:
    return {
        "max_content_size_bytes": settings.MAX_CONTENT_SIZE_BYTES,
        "llm_model": settings.LLM_MODEL,
        "fast_model": settings.FAST_MODEL,
        "has_scw_api_key": bool(settings.SCW_API_KEY),
        "scw_endpoint": settings.SCW_ENDPOINT,
        "compression_planner_enabled": settings.COMPRESSION_PLANNER_ENABLED,
        "requirements_planner_enabled": settings.REQUIREMENTS_PLANNER_ENABLED,
        "token_source": (
            "secret_key" if bool(settings.SCW_SECRET_KEY)
            else ("access_key" if bool(settings.SCW_ACCESS_KEY)
            else ("api_key" if bool(settings.SCW_API_KEY) else "none"))
        ),
    }

@app.post("/config")
def set_config(req: SetConfigReq) -> Dict[str, Any]:
    changed: Dict[str, Any] = {}
    # Budget
    if req.max_content_size_bytes is not None:
        try:
            v = int(req.max_content_size_bytes)
        except Exception:
            raise HTTPException(status_code=400, detail="max_content_size_bytes must be an integer")
        if v < 512:
            raise HTTPException(status_code=400, detail="max_content_size_bytes must be >= 512")
        old = settings.MAX_CONTENT_SIZE_BYTES
        settings.MAX_CONTENT_SIZE_BYTES = v
        changed["max_content_size_bytes"] = {"from": old, "to": v}
    # SCW API key (allow clearing when empty string provided)
    if req.scw_api_key is not None:
        settings.SCW_API_KEY = req.scw_api_key
        changed["scw_api_key"] = "set" if req.scw_api_key else "cleared"
    # Models / Endpoint
    if req.llm_model:
        old = settings.LLM_MODEL
        settings.LLM_MODEL = req.llm_model
        changed["llm_model"] = {"from": old, "to": settings.LLM_MODEL}
    if req.fast_model:
        old = settings.FAST_MODEL
        settings.FAST_MODEL = req.fast_model
        changed["fast_model"] = {"from": old, "to": settings.FAST_MODEL}
    if req.scw_endpoint:
        old = settings.SCW_ENDPOINT
        settings.SCW_ENDPOINT = req.scw_endpoint
        changed["scw_endpoint"] = {"from": old, "to": settings.SCW_ENDPOINT}
    if req.compression_planner_enabled is not None:
        old = settings.COMPRESSION_PLANNER_ENABLED
        settings.COMPRESSION_PLANNER_ENABLED = bool(req.compression_planner_enabled)
        changed["compression_planner_enabled"] = {"from": old, "to": settings.COMPRESSION_PLANNER_ENABLED}
    if req.requirements_planner_enabled is not None:
        old = settings.REQUIREMENTS_PLANNER_ENABLED
        settings.REQUIREMENTS_PLANNER_ENABLED = bool(req.requirements_planner_enabled)
        changed["requirements_planner_enabled"] = {"from": old, "to": settings.REQUIREMENTS_PLANNER_ENABLED}
    if not changed:
        raise HTTPException(status_code=400, detail="No valid fields provided")
    debug_store.log("global", "config", "updated", details=changed)
    return {"ok": True, **get_config()}

# =========================
# Metrics Endpoints (Task 14)
# =========================
@app.get("/metrics")
def metrics() -> Dict[str, Any]:
    up_s = int(time.time() - debug_store._started_at)
    lat = {}
    for k, v in debug_store._latency_sums.items():
        cnt = int(v.get("count", 0))
        avg = (float(v.get("sum", 0.0)) / cnt) if cnt else 0.0
        lat[k] = {"avg_ms": avg, "count": cnt}
    return {
        "uptime_seconds": up_s,
        "route_counts": debug_store._route_counts,
        "stage_event_counts": debug_store._stage_event_counts,
        "latencies": lat,
        "llm_errors": debug_store._llm_errors,
    }

@app.post("/metrics/reset")
def metrics_reset() -> Dict[str, Any]:
    debug_store._route_counts = {}
    debug_store._stage_event_counts = {}
    debug_store._latency_sums = {}
    debug_store._llm_errors = 0
    debug_store._started_at = time.time()
    return {"ok": True}

# =========================
# Debug Endpoints
# =========================
@app.get("/debug/{workbookId}")
async def get_logs(workbookId: str, since: Optional[int] = Query(default=None), stage: Optional[str] = Query(default=None)) -> List[Dict[str, Any]]:
    logs = debug_store.get_since(workbookId, since)
    if stage:
        logs = [r for r in logs if r.get("stage") == stage]
    return logs


@app.delete("/debug/{workbookId}")
async def clear_logs(workbookId: str) -> Dict[str, Any]:
    debug_store.clear(workbookId)
    return {"ok": True}


# =========================
# Minimal Test UI
# =========================
@app.get("/ui", response_class=HTMLResponse)
def ui() -> HTMLResponse:
    html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>4PLAN Dashboard Buddy - Phase 1 UI</title>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <style>
    body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; margin: 20px; }
    h1 { font-size: 1.4rem; margin-bottom: 0.25rem; }
    .row { display: flex; gap: 16px; flex-wrap: wrap; }
    .card { border: 1px solid #ddd; border-radius: 8px; padding: 12px; flex: 1 1 360px; min-width: 320px; }
    pre, code, textarea { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
    textarea { width: 100%; height: 180px; }
    table { border-collapse: collapse; width: 100%; font-size: 0.9rem; }
    th, td { border: 1px solid #eee; padding: 6px 8px; text-align: left; }
    .badge { display: inline-block; background: #eef; color: #224; border: 1px solid #99c; border-radius: 4px; padding: 1px 6px; margin-left: 6px; font-size: 0.8rem; }
    .muted { color: #666; font-size: 0.9rem; }
    button { padding: 6px 12px; }
    #status { margin-left: 8px; }
    /* Budget meter */
    .budget { margin-top: 8px; }
    .budgetbar { position: relative; height: 10px; background: #f2f2f2; border: 1px solid #ddd; border-radius: 6px; overflow: hidden; }
    .budgetfill { position: absolute; left: 0; top: 0; bottom: 0; width: 0%; background: linear-gradient(90deg, #7bc96f, #1f78b4); }
    .budgettext { margin-top: 4px; font-size: 0.85rem; }
  </style>
</head>
<body>
  <h1>4PLAN Dashboard Buddy – Phase 1</h1>
  <div class="muted">Upload an Excel workbook, view profile and debug logs. This is a minimal test UI for backend verification.</div>

  <div class="row" style="margin-top:12px;">
    <div class="card">
      <h3>Upload</h3>
      <input id="file" type="file"/>
      <div id="dropzone" style="margin-top:8px;border:2px dashed #bbb;border-radius:8px;padding:10px;color:#555;text-align:center;">
        Drag & drop .xlsx or .parquet.zip here
      </div>
      <div style="margin-top:8px;">
        <button id="btnUpload">Upload</button>
        <button id="btnSample" style="margin-left:6px;">Use sample (XHR)</button>
        <form method="post" action="/upload_sample" style="display:inline;margin-left:6px;">
          <button type="submit">Use sample (form)</button>
        </form>
        <button id="btnPing" style="margin-left:6px;">Ping health</button>
        <button id="btnLlmStatus" style="margin-left:6px;">Test LLM</button>
        <span id="status" class="muted"></span>
      </div>
      <div style="margin-top:8px;">
        <label class="muted">Budget limit (bytes):</label>
        <input id="budgetInput" type="number" min="512" step="100" style="width:160px;"/>
        <button id="btnApplyBudget">Apply</button>
      </div>
      <div style="margin-top:8px;">
        <label class="muted">SCW API key:</label>
        <input id="scwKey" type="password" style="width:280px;" placeholder="paste key (in-memory only)"/>
        <button id="btnApplyKey">Apply</button>
      </div>
      <div style="margin-top:8px;">
        <label class="muted">SCW endpoint:</label>
        <input id="scwEndpoint" type="text" style="width:380px;" placeholder="e.g. https://api.scaleway.ai/v1 or https://api.scaleway.ai/<project_id>/v1"/>
        <button id="btnApplyEp">Apply</button>
      </div>
      <div style="margin-top:8px;">
        <div>workbookId: <code id="wid">–</code></div>
        <div>Summary:</div>
        <pre id="summary" style="white-space: pre-wrap;"></pre>
      </div>
    </div>

    <div class="card">
      <h3>Profile <span class="badge">GET /profile/{workbookId}</span></h3>
      <div id="profile"></div>
    </div>

    <div class="card">
      <h3>Chat (Phase 3 routing) <span class="badge">POST /chat/{workbookId}</span></h3>
      <div>
        <input id="message" type="text" placeholder="Ask a question about your workbook (any language), e.g. Sum of VALUE by CATEGORY" style="width:100%;"/>
        <div style="margin-top:8px;">
          <button id="btnChat">Send</button>
          <label class="muted" style="margin-left:8px;">Mode override:</label>
          <select id="mode">
            <option value="">auto</option>
            <option value="DirectTable">DirectTable</option>
            <option value="LLM_full">LLM_full</option>
            <option value="LLM_compression">LLM_compression</option>
            <option value="DirectChart">DirectChart</option>
          </select>
        </div>
      </div>
      <div style="margin-top:8px;">
        <div><b>Question</b></div>
        <pre id="question" style="white-space: pre-wrap;"></pre>
      </div>
      <div style="margin-top:8px;">
        <div><b>Answer (markdown preview)</b></div>
        <pre id="answer" style="white-space: pre-wrap;"></pre>
      </div>
      <div style="margin-top:8px;">
        <div><b>Artifact</b></div>
        <div id="artifact"></div>
      </div>
      <div style="margin-top:8px;">
        <div><b>Route</b> <span id="routeMode" class="badge">-</span></div>
        <div class="budget">
          <div class="budgetbar"><div id="budgetFill" class="budgetfill"></div></div>
          <div id="budgetText" class="budgettext muted"></div>
        </div>
      </div>
      <div style="margin-top:8px;">
        <div><b>Decisions</b></div>
        <pre id="decisions" style="white-space: pre-wrap;"></pre>
      </div>
    </div>

    <div class="card">
      <h3>Debug Logs <span class="badge">GET /debug/{workbookId}</span></h3>
      <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:8px;">
        <label class="muted">Stage:</label>
        <select id="stage">
          <option value="">all</option>
          <option value="startup">startup</option>
          <option value="ingestion">ingestion</option>
          <option value="profiling">profiling</option>
          <option value="routing">routing</option>
          <option value="execute">execute</option>
        </select>
        <label class="muted"><input type="checkbox" id="autoScroll" checked /> auto-scroll</label>
        <button id="btnCopy" title="Copy visible logs">Copy</button>
        <button id="btnDownload" title="Download visible logs">Download</button>
        <button id="btnClear" title="Clear log view">Clear</button>
        <button id="btnClearServer" title="Clear server ring buffer (dev only)">Clear Server</button>
      </div>
      <textarea id="logs" readonly></textarea>
    </div>

    <div class="card">
      <h3>Metrics <span class="badge">GET /metrics</span></h3>
      <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:8px;">
        <button id="btnMetrics">Refresh</button>
        <button id="btnMetricsCopy" title="Copy metrics JSON">Copy</button>
      </div>
      <pre id="metrics" style="white-space: pre-wrap;"></pre>
    </div>
  </div>

  <script>
    const el = (id) => document.getElementById(id);
    const fileInput = el('file');
    const btnUpload = el('btnUpload');
    const btnClear = el('btnClear');
    const btnSample = el('btnSample');
    const statusEl = el('status');
    const widEl = el('wid');
    const summaryEl = el('summary');
    const logsEl = el('logs');
    const profileEl = el('profile');
    const messageEl = el('message');
    const btnChat = el('btnChat');
    const modeEl = el('mode');
    const answerEl = el('answer');
    const artifactEl = el('artifact');
    const decisionsEl = el('decisions');
    const questionEl = el('question');
    const stageEl = el('stage');
    const routeModeEl = el('routeMode');
    const budgetFillEl = el('budgetFill');
    const budgetTextEl = el('budgetText');
    const autoScrollEl = el('autoScroll');
    const btnCopy = el('btnCopy');
    const btnDownload = el('btnDownload');
    const btnClearServer = el('btnClearServer');
    const btnPing = el('btnPing');
    const btnLlmStatus = el('btnLlmStatus');
    const budgetInput = el('budgetInput');
    const btnApplyBudget = el('btnApplyBudget');
    const scwKeyEl = el('scwKey');
    const btnApplyKey = el('btnApplyKey');
    const scwEndpointEl = el('scwEndpoint');
    const btnApplyEp = el('btnApplyEp');
    const btnMetrics = el('btnMetrics');
    const btnMetricsCopy = el('btnMetricsCopy');
    const metricsEl = el('metrics');

    // JS diagnostics to help when "nothing happens"
    try {
      appendLog('CLIENT: UI loaded (JS ready)');
      setStatus('Ready');
    } catch (e) {
      // If appendLog not available yet, fallback
      console.log('CLIENT: UI loaded (JS ready)');
    }

    window.addEventListener('error', (e) => {
      try { appendLog(`JS ERROR: ${e.message || e}`); } catch {}
    });

    fileInput.addEventListener('change', () => {
      try {
        const f = fileInput.files && fileInput.files[0];
        if (f) {
          appendLog(`CLIENT: File selected -> name="${f.name}", size=${f.size} bytes, type="${f.type || 'unknown'}"`);
        } else {
          appendLog('CLIENT: File selection cleared');
        }
      } catch (e) {
        appendLog(`JS ERROR (file change): ${e.message}`);
      }
    });

    let currentWid = null;
    let since = null;
    let pollTimer = null;
    let logsCache = [];

    function renderLogs() {
      const stage = stageEl.value;
      const lines = [];
      for (const rec of logsCache) {
        if (!stage || rec.stage === stage) {
          lines.push(JSON.stringify(rec));
        }
      }
      logsEl.value = lines.join("\\n");
      if (autoScrollEl.checked) {
        logsEl.scrollTop = logsEl.scrollHeight;
      }
    }

    function setStatus(txt) { statusEl.textContent = txt; }
    function appendLog(line) {
      logsEl.value += line + "\\n";
      logsEl.scrollTop = logsEl.scrollHeight;
    }

    async function fetchProfile(wid) {
      profileEl.innerHTML = '<span class="muted">Loading…</span>';
      try {
        const r = await fetch(`/profile/${wid}`);
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const data = await r.json();
        // Render a simple table of sheets and columns
        const rows = [];
        rows.push('<table><thead><tr><th>Sheet</th><th>Rows</th><th>Byte Size</th><th>Columns</th></tr></thead><tbody>');
        for (const s of data.sheets) {
          const cols = s.columns.map(c => c.name + ' <span class="muted">(' + c.dtype + ')</span>').join(', ');
          rows.push(`<tr><td>${s.sheet}</td><td>${s.row_count}</td><td>${s.byte_size}</td><td>${cols}</td></tr>`);
        }
        rows.push('</tbody></table>');
        // Buddy info
        if (data.buddy_info && Object.keys(data.buddy_info).length > 0) {
          rows.push('<h4>BUDDY_INFO</h4><ul>');
          for (const [k,v] of Object.entries(data.buddy_info)) {
            rows.push(`<li><b>${k}</b>: <span class="muted">${String(v).replace(/</g,'<')}</span></li>`);
          }
          rows.push('</ul>');
        }
        profileEl.innerHTML = rows.join('');
      } catch (e) {
        profileEl.innerHTML = `<span style="color:#a00;">Failed: ${e.message}</span>`;
      }
    }

    async function pollLogs() {
      if (!currentWid) return;
      try {
        const params = new URLSearchParams();
        if (since) params.set('since', String(since));
        if (stageEl.value) params.set('stage', stageEl.value);
        const qs = params.toString();
        const r = await fetch(`/debug/${currentWid}${qs ? '?' + qs : ''}`);
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const arr = await r.json();
        if (Array.isArray(arr)) {
          for (const rec of arr) {
            // Update since with latest seq
            if (typeof rec.seq === 'number') {
              since = rec.seq;
            }
            logsCache.push(rec);
          }
          renderLogs();
        }
      } catch (e) {
        appendLog(`LOG ERROR: ${e.message}`);
      }
    }

    async function doUpload(f) {
      if (!f) { setStatus('Choose a .xlsx or .parquet.zip file first'); appendLog('CLIENT: No file'); return; }
      const name = (f.name || '').toLowerCase();
      const isZip = /\.parquet\.zip$/.test(name) || /\.zip$/.test(name);
      const endpoint = isZip ? '/upload_parquet_zip' : '/upload';
      appendLog(`CLIENT: Upload start; file="${f.name}", size=${f.size} bytes, endpoint=${endpoint}`);
      setStatus('Uploading…');
      btnUpload.disabled = true;
      try {
        const fd = new FormData();
        fd.append('file', f);
        const r = await fetch(endpoint, { method: 'POST', body: fd });
        appendLog(`CLIENT: ${endpoint} status ${r.status}`);
        if (!r.ok) {
          const txt = await r.text().catch(() => '');
          throw new Error(`HTTP ${r.status}${txt ? `: ${txt.slice(0,200)}` : ''}`);
        }
        const data = await r.json();
        currentWid = data.workbookId;
        widEl.textContent = currentWid;
        summaryEl.textContent = JSON.stringify(data.profileSummary, null, 2);
        setStatus(`Uploaded (workbookId: ${currentWid})`);
        appendLog(`CLIENT: Upload OK, workbookId=${currentWid}`);

        // reset log polling
        since = null;
        logsEl.value = '';
        logsCache = [];
        if (pollTimer) clearInterval(pollTimer);
        await pollLogs();
        pollTimer = setInterval(pollLogs, 1200);

        fetchProfile(currentWid);
      } catch (e) {
        setStatus('Upload failed');
        appendLog(`UPLOAD ERROR: ${e.message}`);
      } finally {
        btnUpload.disabled = false;
      }
    }

    btnUpload.addEventListener('click', async () => {
      const f = fileInput.files && fileInput.files[0];
      await doUpload(f);
    });

    // Drag & drop support (works around macOS file dialog filtering)
    const dropEl = document.getElementById('dropzone');
    if (dropEl) {
      ['dragenter','dragover'].forEach(ev => dropEl.addEventListener(ev, e => { e.preventDefault(); e.stopPropagation(); dropEl.style.background='#f8f8ff'; }));
      ['dragleave','dragend','drop'].forEach(ev => dropEl.addEventListener(ev, e => { e.preventDefault(); e.stopPropagation(); dropEl.style.background=''; }));
      dropEl.addEventListener('drop', async (e) => {
        try {
          const files = e.dataTransfer && e.dataTransfer.files;
          if (!files || files.length === 0) { appendLog('CLIENT: Drop with no files'); return; }
          const f = files[0];
          appendLog(`CLIENT: Dropped file -> name="${f.name}", size=${f.size} bytes, type="${f.type || 'unknown'}"`);
          await doUpload(f);
        } catch (err) {
          appendLog(`DROP ERROR: ${err?.message || err}`);
        }
      });
    }

    btnSample.addEventListener('click', async () => {
      if (btnSample.disabled) return;
      appendLog('CLIENT: Sample upload clicked');
      setStatus('Uploading sample…');
      btnSample.disabled = true;
      try {
        const r = await fetch('/upload_sample', { method: 'POST' });
        appendLog(`CLIENT: /upload_sample response status ${r.status}`);
        if (!r.ok) {
          const txt = await r.text().catch(() => '');
          throw new Error(`HTTP ${r.status}${txt ? `: ${txt.slice(0,200)}` : ''}`);
        }
        const data = await r.json();
        currentWid = data.workbookId;
        widEl.textContent = currentWid;
        summaryEl.textContent = JSON.stringify(data.profileSummary, null, 2);
        setStatus(`Uploaded (workbookId: ${currentWid})`);
        // reset log polling
        since = null;
        logsEl.value = '';
        logsCache = [];
        if (pollTimer) clearInterval(pollTimer);
        await pollLogs();
        pollTimer = setInterval(pollLogs, 1200);
        // fetch profile
        fetchProfile(currentWid);
      } catch (e) {
        setStatus('Upload failed');
        appendLog(`UPLOAD SAMPLE ERROR: ${e.message}`);
      } finally {
        btnSample.disabled = false;
      }
    });
    btnApplyBudget.addEventListener('click', async () => {
      try {
        const val = Number(budgetInput?.value ?? 0);
        if (!Number.isFinite(val) || val < 512) {
          appendLog('CLIENT: Invalid budget value (must be >= 512)');
          return;
        }
        const r = await fetch('/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ max_content_size_bytes: val })
        });
        const txt = await r.text();
        if (!r.ok) {
          appendLog('CLIENT: Budget update failed: ' + txt);
          return;
        }
        appendLog('CLIENT: Budget updated -> ' + txt);
        // also refresh /health to reflect
        try {
          const h = await (await fetch('/health')).json();
          if (budgetInput) budgetInput.value = h.max_content_size_bytes;
          appendLog('HEALTH ' + JSON.stringify(h));
        } catch {}
      } catch (e) {
        appendLog('CLIENT: Budget update error: ' + (e?.message || e));
      }
    });

    btnApplyKey.addEventListener('click', async () => {
      try {
        const key = (scwKeyEl?.value || '').trim();
        if (!key) { appendLog('CLIENT: Enter a SCW API key first'); return; }
        const r = await fetch('/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ scw_api_key: key })
        });
        const txt = await r.text();
        if (!r.ok) { appendLog('CLIENT: Auth update failed: ' + txt); return; }
        const masked = key.length <= 6 ? '***' : key.slice(0,3) + '***' + key.slice(-3);
        appendLog('CLIENT: SCW key set (masked) ' + masked);
        // probe LLM immediately
        try {
          const probe = await (await fetch('/llm_status')).json();
          appendLog('LLM_STATUS ' + JSON.stringify(probe));
        } catch {}
      } catch (e) {
        appendLog('CLIENT: Auth update error: ' + (e?.message || e));
      }
    });
    btnApplyEp.addEventListener('click', async () => {
      try {
        const ep = (scwEndpointEl?.value || '').trim();
        if (!ep) { appendLog('CLIENT: Enter an endpoint first'); return; }
        const r = await fetch('/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ scw_endpoint: ep })
        });
        const txt = await r.text();
        if (!r.ok) { appendLog('CLIENT: Endpoint update failed: ' + txt); return; }
        appendLog('CLIENT: SCW endpoint set -> ' + ep);
        // probe
        try {
          const probe = await (await fetch('/llm_status')).json();
          appendLog('LLM_STATUS ' + JSON.stringify(probe));
        } catch {}
      } catch (e) {
        appendLog('CLIENT: Endpoint update error: ' + (e?.message || e));
      }
    });
    btnMetrics.addEventListener('click', async () => {
      try {
        const r = await fetch('/metrics');
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const data = await r.json();
        metricsEl.textContent = JSON.stringify(data, null, 2);
        appendLog('METRICS refreshed');
      } catch (e) {
        appendLog(`METRICS ERROR: ${e.message}`);
      }
    });
    btnMetricsCopy.addEventListener('click', async () => {
      try { await navigator.clipboard.writeText(metricsEl.textContent || ''); appendLog('Copied metrics JSON'); } catch {}
    });
    btnClear.addEventListener('click', () => { logsEl.value = ''; logsCache = []; since = null; });
    btnClearServer.addEventListener('click', async () => {
      if (!currentWid) { appendLog('SERVER CLEAR ERROR: upload a workbook first'); return; }
      try {
        await fetch(`/debug/${currentWid}`, { method: 'DELETE' });
        logsCache = [];
        since = null;
        renderLogs();
      } catch (e) { appendLog(`SERVER CLEAR ERROR: ${e.message}`); }
    });
    stageEl.addEventListener('change', renderLogs);
    btnCopy.addEventListener('click', async () => {
      try { await navigator.clipboard.writeText(logsEl.value); appendLog('Copied logs to clipboard'); } catch {}
    });
    btnDownload.addEventListener('click', () => {
      const blob = new Blob([logsEl.value], { type: 'application/json;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `logs_${currentWid || 'no_session'}.jsonl`;
      a.click();
      URL.revokeObjectURL(url);
    });
    btnPing.addEventListener('click', async () => {
      try {
        const r = await fetch('/health');
        const t = await r.text();
        appendLog('CLIENT: Ping health -> ' + t);
      } catch (e) {
        appendLog('CLIENT: Ping failed: ' + e.message);
      }
    });
    btnLlmStatus.addEventListener('click', async () => {
      try {
        const r = await fetch('/llm_status');
        const t = await r.text();
        appendLog('LLM_STATUS ' + t);
      } catch (e) {
        appendLog('LLM_STATUS ERROR: ' + (e?.message || e));
      }
    });

    btnChat.addEventListener('click', async () => {
      if (!currentWid) { appendLog('CHAT ERROR: upload a workbook first'); return; }
      const msg = (messageEl.value || '').trim();
      if (!msg) { appendLog('CHAT ERROR: enter a message'); return; }
      try {
        // show the asked question
        if (questionEl) questionEl.textContent = msg;
        const body = { message: msg };
        if (modeEl.value) body.modeOverride = modeEl.value;
        const r = await fetch(`/chat/${currentWid}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const data = await r.json();
        answerEl.textContent = data.answerMarkdown || '';
        decisionsEl.textContent = JSON.stringify(data.decisions, null, 2) + '\\nProvenance: ' + JSON.stringify(data.provenance, null, 2);
        // Route + budget meter
        try {
          const mode = data?.decisions?.mode ?? '-';
          const size = Number(data?.decisions?.size_bytes ?? 0);
          const limit = Number(data?.decisions?.limit ?? 1);
          const pct = Math.max(0, Math.min(100, Math.round((size / (limit || 1)) * 100)));
          if (routeModeEl) routeModeEl.textContent = mode;
          if (budgetFillEl) budgetFillEl.style.width = pct + '%';
          if (budgetTextEl) budgetTextEl.textContent = `${size} / ${limit} bytes (${pct}%)`;
        } catch {}
        // Render first table artifact if present
        artifactEl.innerHTML = '';
        if (Array.isArray(data.artifacts) && data.artifacts.length > 0) {
          const art = data.artifacts[0];
          if (art.type === 'table') {
            const cols = art.columns || [];
            const rows = art.rows || [];
            let html = '<table><thead><tr>' + cols.map(c=>`<th>${c}</th>`).join('') + '</tr></thead><tbody>';
            for (const row of rows) {
              html += '<tr>' + row.map(cell => `<td>${String(cell)}</td>`).join('') + '</tr>';
            }
            html += '</tbody></table>';
            artifactEl.innerHTML = html;
          } else if (art.type === 'chart' && art.format === 'html' && art.html) {
            artifactEl.innerHTML = art.html;
          }
        }
      } catch (e) {
        appendLog(`CHAT ERROR: ${e.message}`);
      }
    });

    // Optional: show health on load
    (async () => {
      try {
        const r = await fetch('/health');
        if (r.ok) {
          const h = await r.json();
          appendLog('HEALTH ' + JSON.stringify(h));
          if (budgetInput) budgetInput.value = h.max_content_size_bytes;
        }
      } catch {}
    })();
  </script>
</body>
</html>"""
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})
 
# =========================
# LLM Status Diagnostics
# =========================
@app.get("/llm_status")
async def llm_status(model: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    token = settings.SCW_SECRET_KEY or settings.SCW_ACCESS_KEY or settings.SCW_API_KEY
    if not token:
        return {"configured": False, "message": "No SCW token in env (SCW_API_KEY/SCW_SECRET_KEY/SCW_ACCESS_KEY)."}
    use_llm = (model or "").lower() == "llm"
    chosen = (settings.LLM_MODEL if use_llm else settings.FAST_MODEL)
    if not chosen or chosen == "unset":
        chosen = "mistral-small-3.2-24b-instruct-2506"
    url = settings.SCW_ENDPOINT.rstrip("/") + "/chat/completions"
    payload = {"model": chosen, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 5, "temperature": 0}
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if settings.SCW_DEFAULT_PROJECT_ID:
        headers["X-Project-Id"] = settings.SCW_DEFAULT_PROJECT_ID
    if settings.SCW_DEFAULT_ORGANIZATION_ID:
        headers["X-Organization-Id"] = settings.SCW_DEFAULT_ORGANIZATION_ID
    results: List[Dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.post(url, json=payload, headers=headers)
            body = None
            try:
                if not r.is_success:
                    body = (r.text or "")[:200]
            except Exception:
                body = None
            results.append({"headers": ["Authorization", *([h for h in ["X-Project-Id","X-Organization-Id"] if h in headers])], "status": r.status_code, "ok": r.is_success, "body": body})
    except Exception as e:
        results.append({"error": str(e)})
    return {"configured": True, "endpoint": url, "model": chosen, "results": results}

# =========================
# Debug Endpoints
# =========================
if __name__ == "__main__":
    # Local run: uvicorn app.main:app --reload
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
