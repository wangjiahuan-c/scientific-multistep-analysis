#!/usr/bin/env python3
"""Shared utilities for the Scientific Multistep Data Analysis Skill.

Zero third-party hard dependencies: runs with Python 3.9+ stdlib alone,
and enhances output when numpy/pandas/scipy/matplotlib are available.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import importlib.util
import json
import math
import os
import platform
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA_VERSION = "sci-multistep-skill/1.0.0"

MISSING_TOKENS = {
    "",
    "na",
    "n/a",
    "nan",
    "null",
    "none",
    "nil",
    "missing",
    "?",
    "-",
    "--",
    ".",
    "#n/a",
    "#na",
    "inf",
    "-inf",
}

ENCODINGS_TO_TRY = ("utf-8-sig", "utf-8", "gb18030", "cp1252", "latin-1")


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def sanitize_identifier(name: str) -> str:
    """Convert an arbitrary column or table name to a clean snake_case identifier."""
    s = str(name).strip()
    s = re.sub(r"[\s/\-().\[\]{}%:,;]+", "_", s)
    s = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_").lower()
    if not s:
        s = "col"
    if s[0].isdigit():
        s = f"c_{s}"
    return s


def sanitize_for_json(obj: Any, warnings: Optional[List[str]] = None, path: str = "$") -> Any:
    """Recursively convert numpy/pandas/Path/non-finite floats into strict RFC 8259 JSON values."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            if warnings is not None:
                warnings.append(f"Non-finite float ({obj}) converted to null at {path}")
            return None
        return obj
    if isinstance(obj, str):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (dt.datetime, dt.date)):
        return obj.isoformat()
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")

    # Handle numpy/pandas scalar & container types without requiring hard import
    type_mod = type(obj).__module__
    type_name = type(obj).__name__
    if type_mod.startswith("numpy") or type_mod.startswith("pandas"):
        if hasattr(obj, "item") and callable(obj.item):
            try:
                return sanitize_for_json(obj.item(), warnings, path)
            except Exception:
                pass
        if hasattr(obj, "tolist") and callable(obj.tolist):
            try:
                return sanitize_for_json(obj.tolist(), warnings, path)
            except Exception:
                pass
        if type_name in ("NAType", "NaTType"):
            return None

    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            out[key_str] = sanitize_for_json(v, warnings, f"{path}.{key_str}")
        return out
    if isinstance(obj, (list, tuple, set)):
        return [sanitize_for_json(v, warnings, f"{path}[{i}]") for i, v in enumerate(obj)]
    return str(obj)


def write_json(path: Path, data: Any, *, indent: int = 2) -> List[str]:
    """Write strict JSON (allow_nan=False) with deterministic sorted keys."""
    ensure_dir(path.parent)
    warnings: List[str] = []
    clean = sanitize_for_json(data, warnings)
    text = json.dumps(clean, ensure_ascii=False, indent=indent, sort_keys=True, allow_nan=False)
    path.write_text(text + "\n", encoding="utf-8")
    return warnings


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def detect_encoding_and_read_text(path: Path, max_bytes: Optional[int] = None) -> Tuple[str, str, List[str]]:
    """Read a text file trying common encodings; returns (text, chosen_encoding, notes)."""
    raw = path.read_bytes() if max_bytes is None else path.read_bytes()[:max_bytes]
    notes: List[str] = []
    for enc in ENCODINGS_TO_TRY:
        try:
            text = raw.decode(enc)
            if enc != "utf-8":
                notes.append(f"Decoded using fallback encoding '{enc}'")
            return text, enc, notes
        except UnicodeDecodeError:
            continue
    notes.append("All standard encodings failed; decoded with utf-8 replacement characters")
    return raw.decode("utf-8", errors="replace"), "utf-8-replace", notes


def sniff_delimiter(sample_text: str, ext: str = ".csv") -> str:
    if ext.lower() == ".tsv":
        return "\t"
    lines = [ln for ln in sample_text.splitlines() if ln.strip()][:20]
    if not lines:
        return ","
    sample = "\n".join(lines)
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
        return dialect.delimiter
    except Exception:
        counts = {d: sum(ln.count(d) for ln in lines) for d in (",", "\t", ";", "|")}
        best = max(counts, key=counts.get)
        return best if counts[best] > 0 else ","


def looks_numeric_token(val: Any) -> bool:
    if val is None:
        return False
    s = str(val).strip()
    if s.lower() in MISSING_TOKENS:
        return False
    try:
        x = float(s.replace(",", ""))
        return math.isfinite(x)
    except ValueError:
        return False


def is_missing_token(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return True
    s = str(val).strip().lower()
    return s in MISSING_TOKENS


def collect_environment_info() -> Dict[str, Any]:
    pkgs = ["numpy", "pandas", "scipy", "matplotlib", "statsmodels", "sklearn", "openpyxl", "pyarrow", "yaml", "pypdf"]
    versions: Dict[str, Optional[str]] = {}
    for pkg in pkgs:
        if importlib.util.find_spec(pkg) is None:
            versions[pkg] = None
        else:
            try:
                mod = __import__(pkg)
                versions[pkg] = getattr(mod, "__version__", "installed")
            except Exception as exc:
                versions[pkg] = f"import_error:{type(exc).__name__}"
    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": utc_now_iso(),
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "sqlite3_version": sqlite3.sqlite_version,
        "packages": versions,
    }


def extract_contract_fields(case_data: Any) -> Dict[str, Any]:
    """Extract required output_contract fields regardless of whether case.json uses
    a dict of field specs, JSON Schema, or list of required field names."""
    result: Dict[str, Any] = {
        "case_id": None,
        "required_fields": [],
        "field_specs": {},
        "raw_contract_present": False,
        "raw_contract": None,
    }
    if not isinstance(case_data, dict):
        return result

    result["case_id"] = (
        case_data.get("case_id")
        or case_data.get("id")
        or case_data.get("caseId")
        or (case_data.get("case", {}).get("id") if isinstance(case_data.get("case"), dict) else None)
    )

    contract = None
    for key in ("output_contract", "output_schema", "expected_output", "result_contract", "contract"):
        if key in case_data and case_data[key] is not None:
            contract = case_data[key]
            break

    if contract is None:
        return result

    result["raw_contract_present"] = True
    result["raw_contract"] = contract

    required: List[str] = []
    specs: Dict[str, Any] = {}

    if isinstance(contract, list):
        for item in contract:
            if isinstance(item, str):
                required.append(item)
                specs[item] = {"type": "any"}
            elif isinstance(item, dict) and "name" in item:
                name = str(item["name"])
                if item.get("required", True):
                    required.append(name)
                specs[name] = item
    elif isinstance(contract, dict):
        if "properties" in contract and isinstance(contract["properties"], dict):
            props = contract["properties"]
            req_list = contract.get("required", list(props.keys()))
            for k, v in props.items():
                specs[str(k)] = v
            if isinstance(req_list, list):
                required = [str(x) for x in req_list]
        elif "required_fields" in contract and isinstance(contract["required_fields"], list):
            for item in contract["required_fields"]:
                if isinstance(item, str):
                    required.append(item)
                    specs[item] = {"type": "any"}
                elif isinstance(item, dict) and "name" in item:
                    name = str(item["name"])
                    required.append(name)
                    specs[name] = item
            if isinstance(contract.get("fields"), dict):
                specs.update(contract["fields"])
        else:
            # Flat mapping of field_name -> description or spec
            meta_keys = {"schema_version", "format", "path", "filename", "notes", "description"}
            for k, v in contract.items():
                if k in meta_keys and len(contract) > 1:
                    continue
                required.append(str(k))
                specs[str(k)] = v

    if "case_id" not in required:
        required.insert(0, "case_id")

    # Deduplicate preserving order
    seen = set()
    deduped = []
    for f in required:
        if f not in seen:
            seen.add(f)
            deduped.append(f)

    result["required_fields"] = deduped
    result["field_specs"] = specs
    return result


def make_anomaly(
    *,
    category: str,
    severity: str,
    source: str,
    message: str,
    affected_rows: Optional[Sequence[Any]] = None,
    column: Optional[str] = None,
    action_taken: str = "flagged_only",
    needs_human_review: bool = False,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Create a standardized anomaly record so no data issue is ever hidden."""
    rec: Dict[str, Any] = {
        "category": category,
        "severity": severity,
        "source": source,
        "column": column,
        "message": message,
        "affected_count": len(affected_rows) if affected_rows is not None else None,
        "sample_affected_rows": list(affected_rows[:15]) if affected_rows is not None else [],
        "action_taken": action_taken,
        "needs_human_review": needs_human_review,
        "details": details or {},
    }
    return rec


def load_tabular_dataframe(path: Path, delimiter: Optional[str] = None) -> Tuple[Any, Dict[str, Any]]:
    """Load CSV/TSV/JSON/Excel into a pandas DataFrame with full provenance metadata."""
    import pandas as pd

    ext = path.suffix.lower()
    meta: Dict[str, Any] = {
        "source_path": str(path),
        "file_size_bytes": path.stat().st_size,
        "sha256": sha256_file(path),
        "extension": ext,
        "encoding": None,
        "delimiter": None,
        "notes": [],
    }

    if meta["file_size_bytes"] == 0:
        meta["notes"].append("Empty file (0 bytes)")
        return pd.DataFrame(), meta

    if ext in (".csv", ".tsv", ".txt", ".data"):
        sample_text, enc, enc_notes = detect_encoding_and_read_text(path, max_bytes=131072)
        meta["encoding"] = enc
        meta["notes"].extend(enc_notes)
        delim = delimiter or sniff_delimiter(sample_text, ext)
        meta["delimiter"] = delim
        read_enc = "utf-8" if enc == "utf-8-replace" else enc
        read_kwargs: Dict[str, Any] = {
            "sep": delim,
            "encoding": read_enc,
            "keep_default_na": False,
            "dtype": str,
        }
        if enc == "utf-8-replace":
            read_kwargs["encoding_errors"] = "replace"
        try:
            df = pd.read_csv(path, **read_kwargs)
        except pd.errors.EmptyDataError:
            meta["notes"].append("No parseable rows in file")
            return pd.DataFrame(), meta
        # Check if first row looks completely numeric (possible headerless CSV)
        if len(df.columns) > 0 and all(looks_numeric_token(c) for c in df.columns):
            meta["notes"].append(
                "WARNING: All parsed column headers look numeric; file may lack a header row. Verify against data dictionary!"
            )
            meta["possible_headerless"] = True
        else:
            meta["possible_headerless"] = False
        return df, meta

    if ext in (".json", ".jsonl"):
        text, enc, enc_notes = detect_encoding_and_read_text(path)
        meta["encoding"] = enc
        meta["notes"].extend(enc_notes)
        if ext == ".jsonl":
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
            df = pd.DataFrame(rows)
        else:
            obj = json.loads(text)
            if isinstance(obj, list):
                df = pd.DataFrame(obj)
            elif isinstance(obj, dict):
                # Prefer list-valued records key if present
                list_keys = [k for k, v in obj.items() if isinstance(v, list) and v and isinstance(v[0], dict)]
                if list_keys:
                    df = pd.DataFrame(obj[list_keys[0]])
                    meta["notes"].append(f"Extracted tabular records from JSON key '{list_keys[0]}'")
                else:
                    df = pd.DataFrame([obj])
            else:
                df = pd.DataFrame()
        return df, meta

    if ext in (".xlsx", ".xls"):
        df = pd.read_excel(path, dtype=str, keep_default_na=False)
        meta["encoding"] = "binary-excel"
        return df, meta

    if ext == ".parquet":
        df = pd.read_parquet(path)
        meta["encoding"] = "binary-parquet"
        return df, meta

    raise ValueError(f"Unsupported tabular file extension: {ext} ({path})")
