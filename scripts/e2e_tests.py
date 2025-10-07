#!/usr/bin/env python3
"""
End-to-end acceptance tests for 4PLAN Dashboard Buddy (Task 13) - Language agnostic

This script exercises the backend using the bundled sample workbook:
- Verifies health
- Uploads sample and retrieves a workbookId
- Dynamically inspects profile to choose a sheet and columns (no hard-coded names)
- Tests DirectTable route (mode override) using dynamically chosen numeric and categorical columns
- Tests DirectChart route (mode override) using the same columns
- Tests LLM_compression by lowering MAX_CONTENT_SIZE_BYTES
- Tests LLM_full by raising MAX_CONTENT_SIZE_BYTES
- Prints a summary of PASS/FAIL per scenario with key metrics

Requirements:
- Server running locally on http://127.0.0.1:8001 (FastAPI)
- Python venv with httpx installed (already part of requirements.txt)
- Sample file: Excel/Forecast_zu_Plan_Entgelt.xlsx
"""

import json
import sys
from typing import Any, Dict, List, Optional, Tuple
import httpx
import time

BASE = "http://127.0.0.1:8001"
TIMEOUT = 30.0

def pr(title: str, obj: Any) -> None:
    print(f"\n=== {title} ===")
    if isinstance(obj, (dict, list)):
        print(json.dumps(obj, indent=2, ensure_ascii=False))
    else:
        print(str(obj))

def get_json(client: httpx.Client, path: str) -> Dict[str, Any]:
    r = client.get(BASE + path, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()

def post_json(client: httpx.Client, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
    r = client.post(BASE + path, json=body, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()

def upload_sample(client: httpx.Client) -> str:
    data = post_json(client, "/upload_sample", {})
    return data["workbookId"]

def get_logs(client: httpx.Client, wid: str) -> List[Dict[str, Any]]:
    r = client.get(f"{BASE}/debug/{wid}", timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()

def get_profile(client: httpx.Client, wid: str) -> Dict[str, Any]:
    return get_json(client, f"/profile/{wid}")

def is_numeric_dtype_str(dt: str) -> bool:
    s = (dt or "").lower()
    return ("int" in s) or ("float" in s) or ("double" in s) or ("decimal" in s) or ("number" in s)

def pick_sheet_and_columns(profile: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
    """
    Returns (sheet_name, categorical_col, numeric_col) using only dtype/cardinality metadata.
    - categorical: non-numeric with moderate cardinality (2..min(50,row_count)), else first non-numeric
    - numeric: first numeric
    """
    sheets: List[Dict[str, Any]] = profile.get("sheets", [])
    for s in sheets:
        row_cnt = int(s.get("row_count") or 0)
        max_card = max(3, min(50, row_cnt))
        cols = s.get("columns", [])
        cat: Optional[str] = None
        num: Optional[str] = None
        # numeric first
        for c in cols:
            if is_numeric_dtype_str(str(c.get("dtype"))):
                num = str(c.get("name"))
                break
        # categorical with moderate cardinality
        for c in cols:
            if not is_numeric_dtype_str(str(c.get("dtype"))):
                try:
                    card = c.get("cardinality")
                    if card is not None and 2 <= int(card) <= max_card:
                        cat = str(c.get("name"))
                        break
                except Exception:
                    pass
        # fallback categorical: first non-numeric
        if cat is None:
            for c in cols:
                if not is_numeric_dtype_str(str(c.get("dtype"))):
                    cat = str(c.get("name"))
                    break
        if cat and num:
            return (str(s.get("sheet")), cat, num)
    return None

def check_direct_table(resp: Dict[str, Any]) -> bool:
    try:
        mode = resp["decisions"]["mode"]
        art = resp.get("artifacts", [{}])[0]
        cols = art.get("columns", []) or []
        rows = art.get("rows", []) or []
        return mode == "DirectTable" and isinstance(rows, list) and len(rows) > 0 and len(cols) >= 2
    except Exception:
        return False

def check_direct_chart(resp: Dict[str, Any]) -> bool:
    try:
        mode = resp["decisions"]["mode"]
        art = resp.get("artifacts", [{}])[0]
        return mode == "DirectChart" and art.get("type") == "chart" and bool(art.get("html"))
    except Exception:
        return False

def check_llm_compression(resp: Dict[str, Any]) -> bool:
    try:
        mode = resp["decisions"]["mode"]
        cb = resp["decisions"].get("compression_bytes")
        return mode == "LLM_compression" and isinstance(cb, int) and cb > 0
    except Exception:
        return False

def check_llm_full(resp: Dict[str, Any]) -> bool:
    try:
        mode = resp["decisions"]["mode"]
        ans = resp.get("answerMarkdown", "")
        return mode == "LLM_full" and isinstance(ans, str) and len(ans) > 0
    except Exception:
        return False

def main() -> int:
    results: List[tuple[str, bool, Dict[str, Any]]] = []
    with httpx.Client() as client:
        # Health
        health = get_json(client, "/health")
        pr("Health", health)

        # Upload sample
        wid = upload_sample(client)
        pr("workbookId", wid)

        prof = get_profile(client, wid)
        choice = pick_sheet_and_columns(prof)
        if not choice:
            pr("Profile", prof)
            print("Could not pick a sheet with both numeric and categorical columns.")
            return 1
        sheet, cat_col, num_col = choice
        pr("Chosen (sheet, categorical, numeric)", {"sheet": sheet, "categorical": cat_col, "numeric": num_col})

        # DirectTable scenario (mode override to avoid relying on language heuristics)
        q1 = {
            "message": f"list top 5 rows by ascending {num_col} grouped by {cat_col}",
            "modeOverride": "DirectTable"
        }
        resp1 = post_json(client, f"/chat/{wid}", q1)
        pr("DirectTable response (summary)", {
            "mode": resp1.get("decisions", {}).get("mode"),
            "cols": (resp1.get("artifacts", [{}])[0].get("columns", [])),
            "rows_count": len(resp1.get("artifacts", [{}])[0].get("rows", []) or []),
        })
        dt_ok = check_direct_table(resp1)
        results.append(("DirectTable", dt_ok, {"decisions": resp1.get("decisions", {})}))

        # DirectChart scenario (mode override)
        q2 = {
            "message": f"bar chart of {num_col} by {cat_col} (ascending)",
            "modeOverride": "DirectChart"
        }
        resp2 = post_json(client, f"/chat/{wid}", q2)
        pr("DirectChart response (summary)", {
            "mode": resp2.get("decisions", {}).get("mode"),
            "artifact": (resp2.get("artifacts", [{}])[0].get("type")),
            "hasHtml": bool(resp2.get("artifacts", [{}])[0].get("html")),
        })
        dc_ok = check_direct_chart(resp2)
        results.append(("DirectChart", dc_ok, {"decisions": resp2.get("decisions", {})}))

        # LLM_compression scenario (lower budget)
        post_json(client, "/config", {"max_content_size_bytes": 1000})
        wid_c = upload_sample(client)
        q3 = {"message": "Provide a concise summary with risks and outliers."}
        resp3 = post_json(client, f"/chat/{wid_c}", q3)
        pr("LLM_compression response (summary)", {
            "mode": resp3.get("decisions", {}).get("mode"),
            "compression_bytes": resp3.get("decisions", {}).get("compression_bytes"),
            "limit": resp3.get("decisions", {}).get("limit"),
        })
        lc_ok = check_llm_compression(resp3)
        # Logs for compression
        logs3 = get_logs(client, wid_c)
        comp_logs = [r for r in logs3 if (r.get("stage") == "prepare_llm" and r.get("event") == "compression_payload_ready")]
        pr("Compression logs", comp_logs[-3:] if comp_logs else [])
        results.append(("LLM_compression", lc_ok, {"decisions": resp3.get("decisions", {})}))

        # LLM_full scenario (raise budget)
        post_json(client, "/config", {"max_content_size_bytes": 50000})
        wid_f = upload_sample(client)
        q4 = {"message": "Provide a concise summary with risks and outliers."}
        resp4 = post_json(client, f"/chat/{wid_f}", q4)
        pr("LLM_full response (summary)", {
            "mode": resp4.get("decisions", {}).get("mode"),
            "size": resp4.get("decisions", {}).get("size_bytes"),
            "limit": resp4.get("decisions", {}).get("limit"),
            "answer_preview": (resp4.get("answerMarkdown", "")[:160] + "...") if resp4.get("answerMarkdown") else "",
        })
        lf_ok = check_llm_full(resp4)
        # Logs for LLM_full
        logs4 = get_logs(client, wid_f)
        llm_logs = [r for r in logs4 if (r.get("stage") == "llm_call" and (r.get("event") in ("llm_full_done", "llm_full_error")))]
        pr("LLM logs", llm_logs[-3:] if llm_logs else [])
        results.append(("LLM_full", lf_ok, {"decisions": resp4.get("decisions", {})}))

    # Summary
    print("\n======= SUMMARY =======")
    passed = 0
    for name, ok, meta in results:
        print(f"- {name}: {'PASS' if ok else 'FAIL'}")
        if not ok:
            print(f"  details: {json.dumps(meta, ensure_ascii=False)}")
        else:
            passed += 1
    total = len(results)
    print(f"\nResult: {passed}/{total} scenarios passed.")
    return 0 if passed == total else 1

if __name__ == "__main__":
    sys.exit(main())
