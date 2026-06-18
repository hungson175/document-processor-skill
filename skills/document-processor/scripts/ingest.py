#!/usr/bin/env python
"""document-processor ingestion driver (self-contained).

VLM-first, structure-first ingestion of business documents into faithful
markdown. Routes by extension to the vendored, Opus-4.8-validated converters:

  * .pptx          -> convert_pptx_v2.convert  (structure-first: text/table slides
                       native; chart/visual slides -> Qwen3-VL)
  * .pdf           -> convert_pdf.convert       (pdftotext native; low-text pages -> VLM)
  * .xlsx / .docx  -> convert_pptx_v2.convert_office_via_render (render every page -> VLM)

Per-file routing/cost is appended to <out>/_ingest_log.jsonl.

Usage:
    python ingest.py --in <file-or-dir> --out <out-dir>
Env knobs:
    OPENROUTER_API_KEY   required (also read from ~/dev/.env or ./.env)
    DOC_VLM_MODEL        medium (default) | flagship | small  — escalate to
                         flagship for dense cluster/diagram-heavy docs (see SKILL.md)
    DOC_VLM_SCALE        render DPI multiplier for VLM pages (default 2.0)
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from docproc_env import bootstrap

bootstrap()

import convert_pdf  # noqa: E402
import convert_pptx_v2  # noqa: E402

IN_SCOPE = {".pptx", ".pdf", ".xlsx", ".docx"}


def discover(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    return sorted(
        p for p in target.rglob("*")
        if p.is_file() and p.suffix.lower() in IN_SCOPE
        and not p.name.startswith("~$") and not p.name.startswith(".")
    )


def convert_one(f: Path, out_dir: Path) -> dict:
    fmt = f.suffix.lower().lstrip(".")
    model = convert_pptx_v2.DEFAULT_MODEL  # honors DOC_VLM_MODEL for every format
    if fmt == "pptx":
        return convert_pptx_v2.convert(f, model=model, out_dir=out_dir)
    if fmt == "pdf":
        return convert_pdf.convert(f, model=model, out_dir=out_dir)
    if fmt in ("xlsx", "docx"):
        return convert_pptx_v2.convert_office_via_render(f, model=model, out_dir=out_dir)
    raise ValueError(f"unsupported format: {fmt}")


def main() -> int:
    ap = argparse.ArgumentParser(description="document-processor VLM-first ingestion")
    ap.add_argument("--in", dest="inp", required=True, type=Path, help="input file or directory")
    ap.add_argument("--out", dest="out", required=True, type=Path, help="output directory")
    args = ap.parse_args()

    files = discover(args.inp)
    args.out.mkdir(parents=True, exist_ok=True)
    log = args.out / "_ingest_log.jsonl"
    print(f"[ingest] {len(files)} file(s) in scope -> {args.out}", flush=True)

    for i, f in enumerate(files, 1):
        target = args.out / f"{f.stem}.md"
        if target.exists() and target.stat().st_size > 200:
            print(f"[ingest] ({i}/{len(files)}) skip exists: {f.stem}.md", flush=True)
            continue
        print(f"[ingest] ({i}/{len(files)}) {f.suffix.lstrip('.')}: {f.name}", flush=True)
        t0 = time.time()
        try:
            info = convert_one(f, args.out)
        except Exception as exc:  # noqa: BLE001
            info = {"file": f.name, "format": f.suffix.lstrip("."), "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}"}
            print(f"[ingest]   FAILED: {type(exc).__name__}: {exc}", flush=True)
        info["wall_s"] = round(time.time() - t0, 1)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(info, ensure_ascii=False) + "\n")
    print("[ingest] done", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
