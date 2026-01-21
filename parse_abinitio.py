#!/usr/bin/env python3
"""
abinitio_parse_inventory.py (v2)

Goal
----
Handle *three separate input directories*:
  - MP directory (graphs)
  - XFR directory (transforms)
  - DML directory (schemas)

Each directory can contain many files. We don't assume we know relationships.
We:
  1) Parse all DML and XFR files (usually plain text)
  2) Parse all MP files (best-effort; works if MP is text or a GDE-exported text form)
  3) Build relationships by resolving MP references to XFR/DML by:
        - exact path match (relative/absolute normalization)
        - basename match (file name)
        - repo:// refs are recorded but not resolved (unless you export them as files)
  4) Output:
        - inventory.json (full parse + relationships + unresolved refs)
        - inventory.csv (summary)
        - relationships.csv (mp -> xfr/dml links + resolution status)

Usage
-----
python abinitio_parse_inventory.py \
  --mp_dir  /path/to/mp \
  --xfr_dir /path/to/xfr \
  --dml_dir /path/to/dml \
  --out     ./ab_inventory_out

Notes
-----
- If your .mp files are not text (common), you'll see a note asking you to export graphs
  to a text form from GDE; relationships will be limited.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# -----------------------------
# Text detection / IO
# -----------------------------

TEXT_PROBE_BYTES = 8192

def looks_text_file(p: Path) -> bool:
    try:
        data = p.open("rb").read(TEXT_PROBE_BYTES)
    except Exception:
        return False
    if b"\x00" in data:
        return False
    nontext = sum(1 for b in data if b < 9 or (13 < b < 32) or b > 126)
    return nontext / max(1, len(data)) < 0.15

def read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return p.read_text(encoding="latin-1", errors="replace")

def norm_ref_token(s: str) -> str:
    return s.strip().strip('"').strip("'").strip()

def safe_relpath(p: Path, root: Path) -> str:
    try:
        return str(p.resolve().relative_to(root.resolve()))
    except Exception:
        return str(p)


# -----------------------------
# DML parsing (heuristic)
# -----------------------------

DML_FIELD_RE = re.compile(
    r"""
    ^\s*
    (?P<type>
        (?:nullable\s+)?(?:u?int(?:8|16|32|64)?|int(?:8|16|32|64)?|float|double|bool|boolean|
        string|ustring|decimal|numeric|date|time|datetime|timestamp|raw|byte|char|varchar|
        record|vector|array)
        (?:\s*\([^)]*\))?
    )
    \s+
    (?P<name>[A-Za-z_][A-Za-z0-9_]*)
    \s*
    (?:\[[^\]]+\]\s*)?
    ;
    """,
    re.IGNORECASE | re.VERBOSE | re.MULTILINE,
    )

DML_RECORD_NAME_RE = re.compile(
    r"^\s*record\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\{",
    re.IGNORECASE | re.MULTILINE
)

def parse_dml(text: str) -> Dict:
    record_name = None
    m = DML_RECORD_NAME_RE.search(text)
    if m:
        record_name = m.group("name")

    fields = []
    for fm in DML_FIELD_RE.finditer(text):
        fields.append({
            "name": fm.group("name"),
            "type": re.sub(r"\s+", " ", fm.group("type").strip()),
        })

    return {
        "record_name": record_name,
        "field_count": len(fields),
        "fields": fields,
    }


# -----------------------------
# XFR parsing (heuristic)
# -----------------------------

XFR_ASSIGN_RE = re.compile(
    r"^\s*(?P<lhs>[A-Za-z_][A-Za-z0-9_:\.]*?)\s*=\s*(?P<rhs>.+?)\s*;\s*$",
    re.MULTILINE
)
XFR_IF_RE = re.compile(r"^\s*if\s*\((?P<cond>.+?)\)\s*\{", re.IGNORECASE | re.MULTILINE)
XFR_ELSEIF_RE = re.compile(r"^\s*else\s+if\s*\((?P<cond>.+?)\)\s*\{", re.IGNORECASE | re.MULTILINE)
XFR_ELSE_RE = re.compile(r"^\s*else\s*\{", re.IGNORECASE | re.MULTILINE)

# Optional: find referenced .dml tokens inside XFR text (not always present, but helps)
XFR_REF_DML_RE = re.compile(r'(?P<ref>(?:repo://[^\s"\']+)|(?:[A-Za-z0-9_./\\-]+?\.dml))', re.IGNORECASE)

def parse_xfr(text: str) -> Dict:
    assigns = []
    for am in XFR_ASSIGN_RE.finditer(text):
        assigns.append({
            "lhs": am.group("lhs").strip(),
            "rhs": am.group("rhs").strip(),
        })

    conds = []
    for im in XFR_IF_RE.finditer(text):
        conds.append({"type": "if", "cond": im.group("cond").strip()})
    for em in XFR_ELSEIF_RE.finditer(text):
        conds.append({"type": "elseif", "cond": em.group("cond").strip()})
    if XFR_ELSE_RE.search(text):
        conds.append({"type": "else", "cond": None})

    dml_refs = sorted(set(norm_ref_token(m.group("ref")) for m in XFR_REF_DML_RE.finditer(text)))

    return {
        "assignment_count": len(assigns),
        "assignments": assigns[:500],
        "has_conditionals": bool(conds),
        "conditionals": conds[:200],
        "dml_refs": dml_refs,
    }


# -----------------------------
# MP parsing (best-effort)
# -----------------------------

MP_REF_RE = re.compile(
    r'(?P<ref>(?:repo://[^\s"\']+)|(?:[A-Za-z0-9_./\\-]+?\.(?:dml|xfr)))',
    re.IGNORECASE
)
MP_COMPONENT_HINT_RE = re.compile(
    r'^\s*(?:component|operator|op)\s*[:=]\s*(?P<name>[A-Za-z0-9_.-]+)\s*$',
    re.IGNORECASE | re.MULTILINE
)

def parse_mp(text: str) -> Dict:
    refs = sorted(set(norm_ref_token(m.group("ref")) for m in MP_REF_RE.finditer(text)))
    comps = [m.group("name") for m in MP_COMPONENT_HINT_RE.finditer(text)]

    dml_refs = [r for r in refs if r.lower().endswith(".dml") or (r.lower().startswith("repo://") and "dml" in r.lower())]
    xfr_refs = [r for r in refs if r.lower().endswith(".xfr") or (r.lower().startswith("repo://") and "xfr" in r.lower())]

    return {
        "reference_count": len(refs),
        "refs": refs,
        "dml_refs": dml_refs,
        "xfr_refs": xfr_refs,
        "component_hints": comps[:200],
    }


# -----------------------------
# Models
# -----------------------------

@dataclass
class Artifact:
    path: str                 # absolute path
    relpath: str              # path relative to its input dir
    kind: str                 # mp | xfr | dml
    is_text: bool
    parse_ok: bool
    parse: Dict
    size_bytes: int

@dataclass
class Link:
    mp_path: str
    ref_type: str             # dml | xfr
    ref_raw: str              # as seen in MP
    resolved_kind: Optional[str]
    resolved_path: Optional[str]
    resolved_via: Optional[str]  # exact | rel | basename | none
    status: str               # resolved | unresolved | repo_ref


# -----------------------------
# Indexing and reference resolution
# -----------------------------

def build_resolution_index(artifacts: List[Artifact], base_dir: Path) -> Dict[str, Artifact]:
    """
    Create multiple keys for each artifact:
      - absolute path
      - normalized absolute path
      - relative path from base_dir
      - basename
    """
    idx: Dict[str, Artifact] = {}

    for a in artifacts:
        p = Path(a.path)

        # absolute
        idx[str(p)] = a
        idx[str(p.resolve())] = a

        # rel to base_dir
        try:
            rel = str(p.resolve().relative_to(base_dir.resolve()))
            idx[rel] = a
        except Exception:
            pass

        # basename
        idx[p.name] = a

        # also store POSIX style variants
        idx[str(p).replace("\\", "/")] = a
        idx[str(p.resolve()).replace("\\", "/")] = a

    return idx


def normalize_ref_for_matching(ref: str) -> List[str]:
    """
    Given a reference from MP like:
      ../dml/customer.dml
      dml/customer.dml
      customer.dml
    produce candidate keys to match against the index.
    """
    r = norm_ref_token(ref).replace("\\", "/")
    cands = [r]

    # strip leading ./ and common prefixes
    cands.append(r.lstrip("./"))

    # if contains ../ segments, keep basename too
    cands.append(Path(r).name)

    # also remove leading folders like dml/ or xfr/ to improve matches
    parts = r.split("/")
    if len(parts) >= 2 and parts[0].lower() in ("dml", "xfr", "graphs", "mp"):
        cands.append("/".join(parts[1:]))
        cands.append(Path("/".join(parts[1:])).name)

    # unique
    seen = set()
    out = []
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def resolve_ref(ref: str, kind: str, idx: Dict[str, Artifact]) -> Tuple[Optional[Artifact], Optional[str]]:
    """
    Resolve a reference token against index.
    Returns: (artifact, resolved_via)
    """
    ref = norm_ref_token(ref)
    if ref.lower().startswith("repo://"):
        return None, "repo"

    for cand in normalize_ref_for_matching(ref):
        if cand in idx:
            via = "basename" if cand == Path(cand).name else "path"
            return idx[cand], via

    return None, None


# -----------------------------
# Scanning
# -----------------------------

def scan_dir(dir_path: Path, kind: str) -> List[Artifact]:
    artifacts: List[Artifact] = []
    if not dir_path.exists():
        return artifacts

    for p in dir_path.rglob("*"):
        if not p.is_file():
            continue
        if p.suffix.lower() != f".{kind}":
            continue

        is_text = looks_text_file(p)
        parse_ok = False
        parsed: Dict = {}

        try:
            if not is_text and kind == "mp":
                parsed = {
                    "note": "MP does not look like text. Export graph to a text form from GDE to parse references reliably."
                }
                parse_ok = False
            else:
                text = read_text(p) if is_text else ""
                if kind == "dml":
                    parsed = parse_dml(text)
                elif kind == "xfr":
                    parsed = parse_xfr(text)
                else:
                    parsed = parse_mp(text)
                parse_ok = True
        except Exception as e:
            parsed = {"error": str(e)}
            parse_ok = False

        artifacts.append(
            Artifact(
                path=str(p.resolve()),
                relpath=safe_relpath(p, dir_path),
                kind=kind,
                is_text=is_text,
                parse_ok=parse_ok,
                parse=parsed,
                size_bytes=p.stat().st_size,
            )
        )

    return artifacts


def build_links(mp_artifacts: List[Artifact], xfr_artifacts: List[Artifact], dml_artifacts: List[Artifact],
                mp_dir: Path, xfr_dir: Path, dml_dir: Path) -> List[Link]:

    # Build a combined index for resolution (so basename matches can work cross-dir)
    all_for_index = xfr_artifacts + dml_artifacts
    idx_xd = build_resolution_index(all_for_index, base_dir=Path("/"))  # accept any rel-like key
    # Also include relative-to their specific dirs, which helps with "dml/foo.dml"
    idx_xd.update(build_resolution_index(xfr_artifacts, base_dir=xfr_dir))
    idx_xd.update(build_resolution_index(dml_artifacts, base_dir=dml_dir))

    links: List[Link] = []

    for mp in mp_artifacts:
        mp_parse = mp.parse or {}
        for ref in mp_parse.get("dml_refs", []) or []:
            art, via = resolve_ref(ref, "dml", idx_xd)
            if via == "repo":
                links.append(Link(mp_path=mp.path, ref_type="dml", ref_raw=ref,
                                  resolved_kind=None, resolved_path=None, resolved_via="repo",
                                  status="repo_ref"))
            elif art:
                links.append(Link(mp_path=mp.path, ref_type="dml", ref_raw=ref,
                                  resolved_kind=art.kind, resolved_path=art.path, resolved_via=via,
                                  status="resolved"))
            else:
                links.append(Link(mp_path=mp.path, ref_type="dml", ref_raw=ref,
                                  resolved_kind=None, resolved_path=None, resolved_via=None,
                                  status="unresolved"))

        for ref in mp_parse.get("xfr_refs", []) or []:
            art, via = resolve_ref(ref, "xfr", idx_xd)
            if via == "repo":
                links.append(Link(mp_path=mp.path, ref_type="xfr", ref_raw=ref,
                                  resolved_kind=None, resolved_path=None, resolved_via="repo",
                                  status="repo_ref"))
            elif art:
                links.append(Link(mp_path=mp.path, ref_type="xfr", ref_raw=ref,
                                  resolved_kind=art.kind, resolved_path=art.path, resolved_via=via,
                                  status="resolved"))
            else:
                links.append(Link(mp_path=mp.path, ref_type="xfr", ref_raw=ref,
                                  resolved_kind=None, resolved_path=None, resolved_via=None,
                                  status="unresolved"))

    return links


# -----------------------------
# Output
# -----------------------------

def write_outputs(
        mp_artifacts: List[Artifact],
        xfr_artifacts: List[Artifact],
        dml_artifacts: List[Artifact],
        links: List[Link],
        out_dir: Path,
        mp_dir: Path,
        xfr_dir: Path,
        dml_dir: Path,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

    all_artifacts = mp_artifacts + xfr_artifacts + dml_artifacts
    counts = {
        "mp": len(mp_artifacts),
        "xfr": len(xfr_artifacts),
        "dml": len(dml_artifacts),
        "total": len(all_artifacts),
    }

    # relationship stats
    rel_stats = {
        "resolved": sum(1 for l in links if l.status == "resolved"),
        "unresolved": sum(1 for l in links if l.status == "unresolved"),
        "repo_ref": sum(1 for l in links if l.status == "repo_ref"),
    }

    payload = {
        "summary": {
            "counts": counts,
            "relationship_stats": rel_stats,
            "input_dirs": {
                "mp_dir": str(mp_dir.resolve()),
                "xfr_dir": str(xfr_dir.resolve()),
                "dml_dir": str(dml_dir.resolve()),
            }
        },
        "artifacts": [asdict(a) for a in all_artifacts],
        "relationships": [asdict(l) for l in links],
    }

    (out_dir / "inventory.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # inventory.csv
    with (out_dir / "inventory.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["kind", "path", "relpath", "is_text", "parse_ok", "size_bytes",
                    "field_count", "assignment_count", "reference_count"])
        for a in all_artifacts:
            field_count = a.parse.get("field_count") if a.kind == "dml" else ""
            assignment_count = a.parse.get("assignment_count") if a.kind == "xfr" else ""
            reference_count = a.parse.get("reference_count") if a.kind == "mp" else ""
            w.writerow([a.kind, a.path, a.relpath, a.is_text, a.parse_ok, a.size_bytes,
                        field_count, assignment_count, reference_count])

    # relationships.csv
    with (out_dir / "relationships.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["mp_path", "ref_type", "ref_raw", "status", "resolved_path", "resolved_via"])
        for l in links:
            w.writerow([l.mp_path, l.ref_type, l.ref_raw, l.status, l.resolved_path or "", l.resolved_via or ""])

    # convenience: unresolved report
    unresolved = [l for l in links if l.status == "unresolved"]
    (out_dir / "unresolved_refs.txt").write_text(
        "\n".join(f"{l.mp_path}\t{l.ref_type}\t{l.ref_raw}" for l in unresolved),
        encoding="utf-8"
    )


# -----------------------------
# Main
# -----------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mp_dir", required=True, help="Directory containing .mp files (graphs).")
    ap.add_argument("--xfr_dir", required=True, help="Directory containing .xfr files (transforms).")
    ap.add_argument("--dml_dir", required=True, help="Directory containing .dml files (schemas).")
    ap.add_argument("--out", required=True, help="Output directory for inventory.json/csv and relationships.")
    args = ap.parse_args()

    mp_dir = Path(args.mp_dir).expanduser().resolve()
    xfr_dir = Path(args.xfr_dir).expanduser().resolve()
    dml_dir = Path(args.dml_dir).expanduser().resolve()
    out_dir = Path(args.out).expanduser().resolve()

    mp_artifacts = scan_dir(mp_dir, "mp")
    xfr_artifacts = scan_dir(xfr_dir, "xfr")
    dml_artifacts = scan_dir(dml_dir, "dml")

    links = build_links(mp_artifacts, xfr_artifacts, dml_artifacts, mp_dir, xfr_dir, dml_dir)

    write_outputs(mp_artifacts, xfr_artifacts, dml_artifacts, links, out_dir, mp_dir, xfr_dir, dml_dir)

    print(f"Scanned MP : {mp_dir} ({len(mp_artifacts)} files)")
    print(f"Scanned XFR: {xfr_dir} ({len(xfr_artifacts)} files)")
    print(f"Scanned DML: {dml_dir} ({len(dml_artifacts)} files)")
    print(f"Relationships: resolved={sum(1 for l in links if l.status=='resolved')}, "
          f"unresolved={sum(1 for l in links if l.status=='unresolved')}, "
          f"repo_ref={sum(1 for l in links if l.status=='repo_ref')}")
    print(f"Outputs: {out_dir / 'inventory.json'}")
    print(f"         {out_dir / 'inventory.csv'}")
    print(f"         {out_dir / 'relationships.csv'}")
    print(f"         {out_dir / 'unresolved_refs.txt'}")


if __name__ == "__main__":
    main()
