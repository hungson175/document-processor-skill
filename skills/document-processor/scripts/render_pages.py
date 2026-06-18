#!/usr/bin/env python
"""Render a document's pages to PNG for the faithfulness judge (self-contained).

Uses the SAME pipeline the ingester used (soffice -> PDF -> pypdfium2) so the
judge grades the exact pixels the VLM saw. For pptx it also writes a
visible_map.json (soffice renders only VISIBLE slides, so render page k maps to
markdown slide visible_slides[k-1] — needed to align hidden-slide decks).

Output layout (consumed by prepare_judge.py):
    <out_dir>/pngs/slide_NNN.png
    <out_dir>/visible_map.json      (pptx only)

Usage:
    python render_pages.py <src-file> <out_dir>
Env: DOC_RENDER_SCALE controls DPI (default 2.0 — judging is fine at 2.0).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from docproc_env import bootstrap

bootstrap()

from convert_pptx import pdf_to_pngs, pptx_to_pdf  # noqa: E402

SCALE = float(os.environ.get("DOC_RENDER_SCALE", "2.0"))


def write_visible_map(src: Path, out_dir: Path) -> None:
    if src.suffix.lower() != ".pptx":
        return
    from pptx import Presentation
    prs = Presentation(str(src))
    visible, total = [], 0
    for i, slide in enumerate(prs.slides, start=1):
        total += 1
        show = slide._element.get("show")
        if show is None or str(show).lower() not in {"0", "false"}:
            visible.append(i)
    (out_dir / "visible_map.json").write_text(
        json.dumps({"stem": src.stem, "total_slides": total, "visible_slides": visible},
                   ensure_ascii=False, indent=2), encoding="utf-8")


def render(src: Path, out_dir: Path) -> Path:
    src = Path(src).resolve()
    pngs_dir = out_dir / "pngs"
    pngs_dir.mkdir(parents=True, exist_ok=True)
    if not list(pngs_dir.glob("slide_*.png")):
        with tempfile.TemporaryDirectory(prefix="render-pages-") as tmp:
            tmpdir = Path(tmp)
            pdf = src if src.suffix.lower() == ".pdf" else pptx_to_pdf(src, tmpdir)
            for png in pdf_to_pngs(pdf, tmpdir / "pngs", scale=SCALE):
                (pngs_dir / png.name).write_bytes(png.read_bytes())
    write_visible_map(src, out_dir)
    n = len(list(pngs_dir.glob("slide_*.png")))
    print(f"[render] {src.stem}: {n} PNGs -> {pngs_dir}", flush=True)
    return pngs_dir


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 1
    render(Path(argv[0]), Path(argv[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
