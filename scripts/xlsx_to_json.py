#!/usr/bin/env python3
"""
Helper: Convert all .xlsx files in an input directory into JSON with worksheets and table-content.
- Default output orientation: split (one header + row arrays)
- Optional gzip compression for output files (.json.gz)
- Special handling for a worksheet named BUDDY_INFO (case-insensitive): treated as metadata, not data.

Default split orientation schema:
{
  "format": "4plan.workbook.v1",
  "workbook": "file.xlsx",
  "encoding": { "orientation": "split", "compressed": false },
  "metadata": { "buddy_info": { "worksheets": { "SheetA": "..." } } },
  "worksheets": [
    { "name": "SheetA", "columns": ["c1","c2",...], "data": [[r1c1,r1c2,...],[r2c1,r2c2,...], ...] }
  ]
}

Usage:
  python scripts/xlsx_to_json.py --input-dir Excel --output-dir Excel/json --indent 2 [--gzip]

Notes:
- No curated language lists are used; worksheet names and headers are taken verbatim from the files.
- BUDDY_INFO detection is case-insensitive; expected columns: WORKSHEET, INFORMATION (also case-insensitive).
- NaN/NaT values are converted to null in JSON.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import gzip
import datetime as _dt


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Convert .xlsx workbooks to JSON (worksheets + table-content).")
    p.add_argument("--input-dir", default="Excel", help="Directory containing .xlsx files (default: Excel)")
    p.add_argument("--output-dir", default="Excel/json", help="Directory to write JSON outputs (default: Excel/json)")
    p.add_argument("--indent", type=int, default=2, help="JSON indentation (default: 2; ignored for gzip for maximal compression)")
    # Orientation kept as a flag for future extension; only 'split' is supported now.
    p.add_argument("--orientation", default="split", choices=["split"], help="Output orientation (default: split)")
    p.add_argument("--gzip", action="store_true", help="Write gzip-compressed JSON (.json.gz) and set encoding.compressed=true")
    p.add_argument("--max-rows", type=int, default=None, help="Optional max rows per sheet to export (for sampling)")
    return p.parse_args()


def load_workbook(path: Path) -> Dict[str, pd.DataFrame]:
    # Use openpyxl engine explicitly for xlsx
    return pd.read_excel(path, sheet_name=None, engine="openpyxl")


def _safe_df(df: pd.DataFrame) -> pd.DataFrame:
    # Ensure column names are strings and NaN/NaT become None
    df = df.copy()
    df.columns = [str(c) for c in df.columns]
    return df.where(pd.notnull(df), None)


def _to_json_scalar(v: Any) -> Any:
    """
    Convert scalars to JSON-serializable forms:
    - pandas.Timestamp / datetime/date -> ISO 8601 string
    - numpy scalars -> Python scalars via .item()
    - None/NaN already handled earlier in _safe_df
    """
    try:
        # Handle pandas.Timestamp
        if isinstance(v, pd.Timestamp):
            return v.isoformat()
    except Exception:
        pass
    try:
        if isinstance(v, (_dt.datetime, _dt.date)):
            return v.isoformat()
    except Exception:
        pass
    try:
        # numpy scalar to Python scalar if available
        if hasattr(v, "item"):
            return v.item()
    except Exception:
        pass
    return v


def df_to_split(df: pd.DataFrame, max_rows: Optional[int] = None) -> Tuple[List[str], List[List[Any]]]:
    dfx = _safe_df(df)
    if max_rows is not None and max_rows > 0:
        dfx = dfx.head(max_rows)
    columns = list(dfx.columns)
    # Build rows with safe JSON scalars (handles Timestamps and numpy scalars)
    data: List[List[Any]] = []
    for r in dfx.itertuples(index=False, name=None):
        data.append([_to_json_scalar(v) for v in r])
    return columns, data


def df_to_records(df: pd.DataFrame, max_rows: Optional[int] = None) -> List[Dict[str, Any]]:
    # Used for BUDDY_INFO raw fallback
    dfx = _safe_df(df)
    if max_rows is not None and max_rows > 0:
        dfx = dfx.head(max_rows)
    try:
        return json.loads(dfx.to_json(orient="records", force_ascii=False))
    except Exception:
        # Very conservative fallback
        rows: List[Dict[str, Any]] = []
        cols = list(dfx.columns)
        for r in dfx.itertuples(index=False, name=None):
            safe_row = [_to_json_scalar(v) for v in r]
            rows.append({col: val for col, val in zip(cols, safe_row)})
        return rows


def extract_buddy_info(df: pd.DataFrame, max_rows: Optional[int] = None) -> Dict[str, Any]:
    """
    Extracts BUDDY_INFO metadata from a dataframe with expected columns WORKSHEET, INFORMATION (case-insensitive).
    If columns are missing, returns {"raw": [...records...]}.
    """
    meta: Dict[str, Any] = {}
    dfx = _safe_df(df)
    cols = {str(c).strip().upper(): c for c in dfx.columns}
    wk_col = cols.get("WORKSHEET")
    info_col = cols.get("INFORMATION")
    if wk_col is None or info_col is None:
        # Raw fallback
        meta["raw"] = df_to_records(dfx, max_rows=max_rows)
        return meta

    mapping: Dict[str, str] = {}
    # Iterate safely, coercing to str and allowing None
    for _, row in dfx.iterrows():
        wk = row[wk_col]
        info = row[info_col]
        wk_s = "" if wk is None else str(wk)
        info_s = "" if info is None else str(info)
        if not wk_s:
            continue
        mapping[wk_s] = info_s
    meta["worksheets"] = mapping
    return meta


def convert_workbook(xlsx_path: Path, max_rows: Optional[int], orientation: str, compressed: bool) -> Dict[str, Any]:
    if orientation != "split":
        raise ValueError(f"Unsupported orientation: {orientation}")
    wb_dict = load_workbook(xlsx_path)

    output: Dict[str, Any] = {
        "format": "4plan.workbook.v1",
        "workbook": xlsx_path.name,
        "encoding": {"orientation": orientation, "compressed": bool(compressed)},
        "metadata": {},
        "worksheets": [],
    }

    buddy_info_meta: Optional[Dict[str, Any]] = None

    for sheet_name, df in wb_dict.items():
        if str(sheet_name).strip().upper() == "BUDDY_INFO":
            try:
                buddy_info_meta = extract_buddy_info(df, max_rows=max_rows)
            except Exception as e:
                buddy_info_meta = {
                    "error": f"Failed to parse BUDDY_INFO: {e}",
                    "raw": df_to_records(df, max_rows=max_rows),
                }
            continue

        # Normal data sheet (split orientation)
        try:
            columns, data = df_to_split(df, max_rows=max_rows)
            output["worksheets"].append({
                "name": str(sheet_name),
                "columns": columns,
                "data": data
            })
        except Exception as e:
            output["worksheets"].append({
                "name": str(sheet_name),
                "error": f"Failed to convert sheet: {e}"
            })

    if buddy_info_meta is not None:
        output["metadata"]["buddy_info"] = buddy_info_meta

    return output


def _dump_json(obj: Any, path: Path, indent: int) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent)


def _dump_json_gz(obj: Any, path: Path) -> None:
    # Use compact separators for maximum compression
    payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(payload)


def main() -> int:
    args = parse_args()
    in_dir = Path(args.input_dir)
    # Try lowercase 'excel' if the specified dir isn't found (macOS may be case-insensitive, but be robust)
    if not in_dir.exists():
        alt = Path("excel")
        if alt.exists():
            in_dir = alt
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if not in_dir.exists():
        print(f"Input directory not found: {in_dir}", file=sys.stderr)
        return 1

    xlsx_files = sorted(p for p in in_dir.iterdir() if p.suffix.lower() == ".xlsx" and not p.name.startswith("~$"))
    if not xlsx_files:
        print(f"No .xlsx files found in {in_dir}", file=sys.stderr)
        return 1

    summary: List[Dict[str, Any]] = []
    for x in xlsx_files:
        try:
            data = convert_workbook(x, max_rows=args.max_rows, orientation=args.orientation, compressed=args.gzip)
            # Choose extension based on gzip flag
            out_path = out_dir / (x.stem + (".json.gz" if args.gzip else ".json"))
            if args.gzip:
                _dump_json_gz(data, out_path)
            else:
                _dump_json(data, out_path, indent=args.indent)
            summary.append({
                "file": x.name,
                "json": str(out_path),
                "sheets": len(data.get("worksheets", [])),
                "has_buddy_info": bool(data.get("metadata", {}).get("buddy_info")),
                "compressed": bool(args.gzip),
            })
            print(f"Converted: {x.name} -> {out_path}")
        except Exception as e:
            print(f"ERROR converting {x.name}: {e}", file=sys.stderr)
            summary.append({"file": x.name, "error": str(e)})

    # Print a summary JSON to stdout (non-fatal)
    try:
        print("\nSummary:")
        print(json.dumps(summary, ensure_ascii=False, indent=args.indent))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
