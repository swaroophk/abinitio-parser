#!/usr/bin/env python3
"""
abinitio_inventory_to_sparksql.py (v2 inventory compatible)

Generates a Spark SQL skeleton from inventory.json produced by:
  abinitio_parse_inventory.py (v2)

Key change vs v1:
- Uses inventory.json["relationships"] to find which XFR/DML belongs to an MP,
  instead of guessing based only on mp.parse refs.

Usage:
  python abinitio_inventory_to_sparksql.py \
    --inventory ./ab_inventory_out/inventory.json \
    --mp graphs/load_customer.mp \
    --source bronze.customer \
    --out_sql ./generated/load_customer.sql

Optional:
  --dml / --xfr to override relationship selection.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# -----------------------------
# Load + indexes
# -----------------------------

def load_inventory(path: Path) -> Dict:
    return json.loads(path.read_text(encoding="utf-8"))

def build_artifact_index(inv: Dict) -> Dict[str, Dict]:
    idx = {}
    base = {}
    for a in inv.get("artifacts", []):
        p = a.get("path", "")
        idx[p] = a
        base[Path(p).name] = a
    idx["_basename"] = base
    return idx

def get_artifact(art_idx: Dict[str, Dict], path_or_name: str) -> Optional[Dict]:
    if path_or_name in art_idx:
        return art_idx[path_or_name]
    b = art_idx.get("_basename", {})
    return b.get(Path(path_or_name).name)

def build_relationship_index(inv: Dict) -> Dict[str, Dict[str, List[Dict]]]:
    """
    rel_idx[mp_path]["xfr"] = [link, link, ...]
    rel_idx[mp_path]["dml"] = [...]
    only includes status == "resolved"
    """
    rel_idx: Dict[str, Dict[str, List[Dict]]] = {}
    for l in inv.get("relationships", []):
        if l.get("status") != "resolved":
            continue
        mp = l.get("mp_path")
        rt = l.get("ref_type")
        if not mp or rt not in ("xfr", "dml"):
            continue
        rel_idx.setdefault(mp, {}).setdefault(rt, []).append(l)
    return rel_idx


# -----------------------------
# Expression rewrite (heuristic)
# -----------------------------

IDENT_RE = re.compile(r"\b(in|out)\.([A-Za-z_][A-Za-z0-9_]*)\b")

def rewrite_expr_to_spark(expr: str) -> str:
    s = expr.strip()
    s = s.replace("&&", " AND ").replace("||", " OR ")
    s = s.replace("!=", "<>")
    s = s.replace("==", "=")
    s = IDENT_RE.sub(lambda m: m.group(2), s)

    # concat heuristic: a + " " + b -> concat(a,' ',b)
    if '"' in s and "+" in s:
        parts = [p.strip() for p in s.split("+")]
        if any(p.startswith('"') and p.endswith('"') for p in parts):
            conv = []
            for p in parts:
                if p.startswith('"') and p.endswith('"'):
                    conv.append("'" + p[1:-1].replace("'", "''") + "'")
                else:
                    conv.append(p)
            s = f"concat({', '.join(conv)})"

    # convert "..." -> '...'
    s = re.sub(r'"([^"\\]*(?:\\.[^"\\]*)*)"', lambda m: "'" + m.group(1).replace("'", "''") + "'", s)
    return s

def lhs_to_column(lhs: str) -> str:
    lhs = lhs.strip().replace("out::", "out.").replace("in::", "in.")
    m = re.match(r"^(?:out|in)\.([A-Za-z_][A-Za-z0-9_]*)$", lhs)
    if m:
        return m.group(1)
    return re.split(r"[.:]", lhs)[-1]


# -----------------------------
# CASE WHEN from simple if/else (best-effort)
# -----------------------------

def build_case_when(assignments: List[Dict], conditionals: List[Dict]) -> List[Tuple[str, str]]:
    if not conditionals:
        return []
    has_else = any(c.get("type") == "else" for c in conditionals)
    has_if = any(c.get("type") in ("if", "elseif") for c in conditionals)
    if not (has_if and has_else):
        return []

    conds = [c for c in conditionals if c.get("type") in ("if", "elseif")]

    # group RHS by column
    by_col: Dict[str, List[str]] = {}
    for a in assignments:
        col = lhs_to_column(a["lhs"])
        by_col.setdefault(col, []).append(a["rhs"])

    out = []
    for col, rhs_list in by_col.items():
        if len(rhs_list) < 2:
            continue

        when_thens = []
        for i, cond in enumerate(conds):
            if i >= len(rhs_list):
                break
            when_thens.append((cond["cond"], rhs_list[i]))

        else_rhs = rhs_list[len(when_thens)] if len(rhs_list) > len(when_thens) else None
        if not when_thens or else_rhs is None:
            continue

        whens = " ".join(
            f"WHEN {rewrite_expr_to_spark(c)} THEN {rewrite_expr_to_spark(r)}"
            for c, r in when_thens
        )
        case_sql = f"CASE {whens} ELSE {rewrite_expr_to_spark(else_rhs)} END"
        out.append((col, case_sql))

    return out


# -----------------------------
# DML -> Spark type (optional)
# -----------------------------

def spark_type_from_dml(dml_type: str) -> Optional[str]:
    t = dml_type.lower().strip()
    t = re.sub(r"\s+", " ", t).replace("nullable ", "")
    if t.startswith(("string", "ustring", "varchar", "char")):
        return "STRING"
    if t.startswith(("decimal", "numeric")):
        m = re.search(r"\(([^)]*)\)", t)
        if m:
            nums = re.findall(r"\d+", m.group(1))
            if len(nums) >= 2:
                return f"DECIMAL({nums[0]},{nums[1]})"
            if len(nums) == 1:
                return f"DECIMAL({nums[0]})"
        return "DECIMAL(38,18)"
    if t.startswith("int64"):
        return "BIGINT"
    if t.startswith(("int32", "int")):
        return "INT"
    if t.startswith("double"):
        return "DOUBLE"
    if t.startswith("float"):
        return "FLOAT"
    if t.startswith(("bool", "boolean")):
        return "BOOLEAN"
    if t.startswith("date"):
        return "DATE"
    if "timestamp" in t or "datetime" in t:
        return "TIMESTAMP"
    return None


# -----------------------------
# SQL generation
# -----------------------------

def generate_sql(mp_art: Dict, dml_art: Dict, xfr_art: Dict, source_table: str) -> str:
    dml_fields = dml_art.get("parse", {}).get("fields", []) or []
    xfr_assigns = xfr_art.get("parse", {}).get("assignments", []) or []
    xfr_conds = xfr_art.get("parse", {}).get("conditionals", []) or []

    base_cols = []
    base_names = []
    for f in dml_fields:
        name = f.get("name")
        if not name:
            continue
        base_names.append(name)
        st = spark_type_from_dml(f.get("type", ""))
        base_cols.append(f"CAST({name} AS {st}) AS {name}" if st else name)

    cases = build_case_when(xfr_assigns, xfr_conds)
    case_cols = {c[0] for c in cases}

    derived_cols = [f"{expr} AS {col}" for col, expr in cases]
    for a in xfr_assigns:
        col = lhs_to_column(a["lhs"])
        if col in case_cols:
            continue
        derived_cols.append(f"{rewrite_expr_to_spark(a['rhs'])} AS {col}")

    lines = []
    lines.append("-- Auto-generated Spark SQL (Databricks)")
    lines.append(f"-- MP : {mp_art.get('path')}")
    lines.append(f"-- DML: {dml_art.get('path')}")
    lines.append(f"-- XFR: {xfr_art.get('path')}")
    lines.append("")
    lines.append("WITH src AS (")
    lines.append("  SELECT")
    if base_cols:
        for i, c in enumerate(base_cols):
            lines.append(f"    {c}{',' if i < len(base_cols)-1 else ''}")
    else:
        lines.append("    *")
    lines.append(f"  FROM {source_table}")
    lines.append("),")
    lines.append("enriched AS (")
    lines.append("  SELECT")
    if base_names:
        for c in base_names:
            lines.append(f"    {c},")
    else:
        lines.append("    *,")
    if derived_cols:
        for i, c in enumerate(derived_cols):
            lines.append(f"    {c}{',' if i < len(derived_cols)-1 else ''}")
    else:
        lines.append("    -- (no derived columns found in XFR)")
    lines.append("  FROM src")
    lines.append(")")
    lines.append("SELECT * FROM enriched;")
    return "\n".join(lines)


def pick_first_resolved(rel_idx: Dict[str, Dict[str, List[Dict]]], mp_path: str, ref_type: str) -> Optional[str]:
    lst = rel_idx.get(mp_path, {}).get(ref_type, [])
    if not lst:
        return None
    return lst[0].get("resolved_path")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inventory", required=True, help="Path to inventory.json from abinitio_parse_inventory.py (v2).")
    ap.add_argument("--mp", required=True, help="MP file path as recorded in inventory.json, or basename.")
    ap.add_argument("--source", required=True, help="Source table/view in Databricks (e.g., bronze.customer).")
    ap.add_argument("--out_sql", required=True, help="Output SQL file path.")
    ap.add_argument("--dml", help="Override DML path/basename (optional).")
    ap.add_argument("--xfr", help="Override XFR path/basename (optional).")
    args = ap.parse_args()

    inv = load_inventory(Path(args.inventory))
    art_idx = build_artifact_index(inv)
    rel_idx = build_relationship_index(inv)

    mp_art = get_artifact(art_idx, args.mp)
    if not mp_art or mp_art.get("kind") != "mp":
        raise SystemExit(f"Could not find MP '{args.mp}' in inventory.json")

    mp_path = mp_art.get("path")

    dml_path = args.dml or pick_first_resolved(rel_idx, mp_path, "dml")
    xfr_path = args.xfr or pick_first_resolved(rel_idx, mp_path, "xfr")

    if not dml_path:
        raise SystemExit("No resolved DML relationship found for this MP. Provide --dml explicitly.")
    if not xfr_path:
        raise SystemExit("No resolved XFR relationship found for this MP. Provide --xfr explicitly.")

    dml_art = get_artifact(art_idx, dml_path)
    xfr_art = get_artifact(art_idx, xfr_path)

    if not dml_art:
        raise SystemExit(f"Could not find DML artifact '{dml_path}' in inventory.json")
    if not xfr_art:
        raise SystemExit(f"Could not find XFR artifact '{xfr_path}' in inventory.json")

    sql = generate_sql(mp_art, dml_art, xfr_art, args.source)

    out_path = Path(args.out_sql).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(sql, encoding="utf-8")

    print(f"Wrote SQL: {out_path}")
    print(f"Used MP : {mp_art.get('path')}")
    print(f"Used DML: {dml_art.get('path')}")
    print(f"Used XFR: {xfr_art.get('path')}")


if __name__ == "__main__":
    main()
