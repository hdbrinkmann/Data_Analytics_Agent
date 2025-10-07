#!/usr/bin/env python3
"""
Helper: Convert .xlsx workbooks into a Parquet ZIP container for fast, compact uploads.

Container layout (ZIP):
- manifest.json
  {
    "format": "4plan.workbook.parquet.v1",
    "workbook": "source.xlsx",
    "sheets": [
      { "name": "SheetA", "file": "sheets/SheetA.parquet" },
      ...
    ],
    "metadata": {
      "buddy_info": { "worksheets": { "SheetName": "..." } }  # optional
    }
  }
- sheets/<SheetName>.parquet  (pyarrow parquet, compression=zstd by default)

Usage:
  python scripts/xlsx_to_parquet_zip.py --input Excel/Forecast_zu_Plan_Entgelt.xlsx --output Excel/export
  python scripts/xlsx_to_parquet_zip.py --input-dir Excel --output Excel/export
  python scripts/xlsx_to_parquet_zip.py --input Excel/Export.xlsx --output Excel/export --compression snappy

Notes:
- Language-agnostic: sheet and column names are taken verbatim from the workbook.
- BUDDY_INFO (case-insensitive) is treated as metadata and NOT included as a data sheet.
- Requires: pandas, pyarrow, openpyxl (to read .xlsx)
"""

import argparse
import io
import json
import os
import re
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Convert .xlsx to Parquet ZIP containers (manifest + per-sheet parquet).")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--input", help="Single .xlsx file to convert")
    g.add_argument("--input-dir", help="Directory containing .xlsx files")
    p.add_argument("--output", required=True, help="Output directory for .parquet.zip files")
    p.add_argument("--compression", default="zstd", choices=["zstd", "snappy", "gzip", "brotli", "lz4"], help="Parquet compression codec (default: zstd)")
    p.add_argument("--max-rows", type=int, default=None, help="Optional max rows per sheet (sampling/debug)")
    p.add_argument("--manifest-format", default="4plan.workbook.parquet.v1", help="Manifest format string")
    return p.parse_args()


def read_workbook(xlsx_path: Path) -> Dict[str, pd.DataFrame]:
    # Use openpyxl explicitly
    return pd.read_excel(xlsx_path, sheet_name=None, engine="openpyxl")


def is_buddy_info_sheet(name: str) -> bool:
    return str(name).strip().upper() == "BUDDY_INFO"


def extract_buddy_info(df: pd.DataFrame) -> Dict[str, Any]:
    """
    Extracts BUDDY_INFO metadata from a dataframe with expected columns WORKSHEET, INFORMATION (case-insensitive).
    If columns are missing, returns {"raw": [...records...]} for traceability.
    """
    dfx = df.copy()
    dfx.columns = [str(c) for c in dfx.columns]
    cols = {str(c).strip().upper(): c for c in dfx.columns}
    wk_col = cols.get("WORKSHEET")
    info_col = cols.get("INFORMATION")
    if wk_col is None or info_col is None:
        # Raw fallback
        try:
            raw = json.loads(dfx.to_json(orient="records", force_ascii=False))
        except Exception:
            raw = dfx.to_dict(orient="records")
        return {"raw": raw}
    mapping: Dict[str, str] = {}
    for _, row in dfx.iterrows():
        wk = row[wk_col]
        info = row[info_col]
        wk_s = "" if pd.isna(wk) else str(wk)
        info_s = "" if pd.isna(info) else str(info)
        if not wk_s:
            continue
        mapping[wk_s] = info_s
    return {"worksheets": mapping}


def sanitize_filename(s: str) -> str:
    # Keep readable names; avoid path separators and non-fs-safe chars
    out = re.sub(r"[\\/:*?\"<>|]+", "_", s)
    out = out.strip().replace(" ", "_")
    # Avoid empty
    return out or "Sheet"


def to_parquet(df: pd.DataFrame, path: Path, compression: str) -> None:
    # Ensure column names are strings
    df = df.copy()
    df.columns = [str(c) for c in df.columns]
    # Leave dtypes as-is; pyarrow will map nulls properly; timestamps remain typed
    df.to_parquet(path, engine="pyarrow", compression=compression, index=False)


def build_manifest(source_name: str, sheets: List[Tuple[str, str]], buddy_info: Optional[Dict[str, Any]], fmt: str) -> Dict[str, Any]:
    """
    sheets: list of (sheet_name, rel_parquet_path)
    buddy_info: optional dict {"worksheets": {...}} or {"raw": [...]}
    """
    m: Dict[str, Any] = {
        "format": fmt,
        "workbook": source_name,
        "sheets": [{"name": sname, "file": rel} for (sname, rel) in sheets],
        "metadata": {},
    }
    if buddy_info:
        m["metadata"]["buddy_info"] = buddy_info
    return m


def convert_one(xlsx_path: Path, out_dir: Path, compression: str, manifest_format: str, max_rows: Optional[int]) -> Path:
    # Directory layout
    out_dir.mkdir(parents=True, exist_ok=True)
    base = xlsx_path.stem
    zip_name = f"{base}.parquet.zip"
    zip_path = out_dir / zip_name

    wb = read_workbook(xlsx_path)

    # Prepare temp staging dir under output (next to final zip)
    staging = out_dir / f"_{base}_staging"
    sheets_dir = staging / "sheets"
    sheets_dir.mkdir(parents=True, exist_ok=True)

    buddy_info: Optional[Dict[str, Any]] = None
    manifest_sheets: List[Tuple[str, str]] = []

    for sheet_name, df in wb.items():
        if is_buddy_info_sheet(sheet_name):
            try:
                buddy_info = extract_buddy_info(df)
            except Exception as e:
                buddy_info = {"error": f"Failed to parse BUDDY_INFO: {e}"}
            continue

        try:
            dfx = df if max_rows is None or max_rows <= 0 else df.head(max_rows)
            safe_file = sanitize_filename(str(sheet_name)) + ".parquet"
            rel_path = f"sheets/{safe_file}"
            abs_path = sheets_dir / safe_file
            to_parquet(dfx, abs_path, compression=compression)
            manifest_sheets.append((str(sheet_name), rel_path))
        except Exception as e:
            # Write an empty parquet with error note in manifest? Instead, skip but note in manifest as missing.
            # For simplicity, skip sheet and record error under buddy_info raw log.
            if buddy_info is None:
                buddy_info = {}
            if isinstance(buddy_info, dict):
                errs = buddy_info.get("_errors", [])
                if not isinstance(errs, list):
                    errs = []
                errs.append({"sheet": str(sheet_name), "error": str(e)})
                buddy_info["_errors"] = errs

    # Write manifest.json
    manifest = build_manifest(xlsx_path.name, manifest_sheets, buddy_info, manifest_format)
    manifest_path = staging / "manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    # Create zip
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # Write manifest first
        zf.write(manifest_path, arcname="manifest.json")
        # Then sheets
        for _, rel in manifest_sheets:
            abs_path = staging / rel
            zf.write(abs_path, arcname=rel)

    # Cleanup staging
    try:
        for root, dirs, files in os.walk(staging, topdown=False):
            for name in files:
                try:
                    os.remove(os.path.join(root, name))
                except Exception:
                    pass
            for name in dirs:
                try:
                    os.rmdir(os.path.join(root, name))
                except Exception:
                    pass
        os.rmdir(staging)
    except Exception:
        pass

    return zip_path


def main() -> int:
    args = parse_args()
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    inputs: List[Path] = []
    if args.input:
        p = Path(args.input)
        if not p.exists():
            print(f"Input file not found: {p}", file=sys.stderr)
            return 1
        if p.suffix.lower() != ".xlsx":
            print(f"Unsupported file type (expect .xlsx): {p}", file=sys.stderr)
            return 1
        inputs.append(p)
    else:
        d = Path(args.input_dir)
        if not d.exists():
            print(f"Input dir not found: {d}", file=sys.stderr)
            return 1
        for x in sorted(d.iterdir()):
            if x.suffix.lower() == ".xlsx" and not x.name.startswith("~$"):
                inputs.append(x)

    if not inputs:
        print("No .xlsx inputs found", file=sys.stderr)
        return 1

    summary: List[Dict[str, Any]] = []
    for x in inputs:
        try:
            zp = convert_one(x, out_dir, compression=args.compression, manifest_format=args.manifest_format, max_rows=args.max_rows)
            info = {"file": x.name, "parquet_zip": str(zp)}
            print(f"Converted: {x.name} -> {zp}")
            summary.append(info)
        except Exception as e:
            print(f"ERROR converting {x.name}: {e}", file=sys.stderr)
            summary.append({"file": x.name, "error": str(e)})

    try:
        print("\nSummary:")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
