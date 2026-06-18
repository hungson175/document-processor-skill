#!/usr/bin/env python
"""Prepare a faithfulness-judge packet for one ingested file (render-page-centric).

The rendered PNG is ground truth. soffice renders only VISIBLE slides, so render
page k maps to markdown slide ``visible_slides[k-1]`` (see scripts/visible_map.py).
This aligns each PNG to the right markdown unit, then selects a representative set:

  * files WITH VLM units  -> sample VLM-routed pages (charts/visuals, the
    hallucination-prone cases) + a couple of native controls.
  * files that are FULLY NATIVE (0 VLM units) -> sample a BROAD spread of pages,
    because structure-first's one real failure mode is a chart/visual slide
    misrouted to native and silently dropped; the judge must look at many pages
    to catch it.

Writes per-unit candidate markdown + a manifest.json the Opus-4.8 judge reads.

Usage:
    .venv/bin/python scripts/prepare_judge.py \
        --md "data/out/2022/pptx/<stem>.md" \
        --render "data/render/<stem>/pngs" \
        --out "outputs/faithfulness/<stem>" \
        --max-vlm 4 --max-native 2 --max-native-broad 12
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

UNIT_RE = re.compile(r"<!--\s*(slide|page)\s+(\d+)\s*(?:\|\s*route:\s*([\w-]+))?[^>]*-->")


def split_units(md_text: str) -> dict[int, dict]:
    matches = list(UNIT_RE.finditer(md_text))
    units: dict[int, dict] = {}
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(md_text)
        body = md_text[start:end].strip()
        body = re.sub(r"\n?-{3,}\s*$", "", body).strip()
        units[int(m.group(2))] = {
            "kind": m.group(1),
            "no": int(m.group(2)),
            "route": (m.group(3) or "unknown").lower(),
            "body": body or "null",
        }
    return units


def spread(seq: list, k: int) -> list:
    if k <= 0 or not seq:
        return []
    if len(seq) <= k:
        return list(seq)
    step = len(seq) / k
    return [seq[int(i * step)] for i in range(k)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", required=True, type=Path)
    ap.add_argument("--render", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--max-vlm", type=int, default=4)
    ap.add_argument("--max-native", type=int, default=2)
    ap.add_argument("--max-native-broad", type=int, default=12)
    args = ap.parse_args()

    units = split_units(args.md.read_text(encoding="utf-8"))
    pngs = sorted(args.render.glob("slide_*.png"))
    n_png = len(pngs)

    # render page k -> markdown slide number
    vmap_file = args.render.parent / "visible_map.json"
    if vmap_file.exists():
        visible = json.loads(vmap_file.read_text(encoding="utf-8"))["visible_slides"]
    else:
        visible = sorted(units)  # identity (PDF / no hidden slides)
    # guard: align lengths
    if len(visible) != n_png:
        visible = (visible + sorted(units))[:n_png] if n_png else visible

    pages = []  # {page, md_slide, route, png}
    for k in range(1, n_png + 1):
        md_no = visible[k - 1] if k - 1 < len(visible) else k
        u = units.get(md_no, {"route": "unknown", "body": "null"})
        pages.append({"page": k, "md_slide": md_no, "route": u["route"], "body": u["body"],
                      "png": pngs[k - 1]})

    vlm_pages = [p for p in pages if p["route"] == "vlm"]
    native_pages = [p for p in pages if p["route"] != "vlm"]
    fully_native = not vlm_pages

    if fully_native:
        chosen = spread(pages, args.max_native_broad)
        focus = "fully-native deck — hunt for chart/visual slides misrouted to native and dropped"
    else:
        chosen = spread(vlm_pages, args.max_vlm) + spread(native_pages, args.max_native)
        focus = "mixed deck — verify VLM chart/number fidelity; native controls"

    seen, ordered = set(), []
    for p in sorted(chosen, key=lambda p: p["page"]):
        if p["page"] not in seen:
            seen.add(p["page"])
            ordered.append(p)

    args.out.mkdir(parents=True, exist_ok=True)
    manifest_units = []
    for p in ordered:
        md_path = args.out / f"unit_p{p['page']:03d}.md"
        md_path.write_text(p["body"], encoding="utf-8")
        manifest_units.append({
            "page": p["page"],
            "md_slide": p["md_slide"],
            "route": p["route"],
            "png": str(p["png"].resolve()),
            "md": str(md_path.resolve()),
        })

    manifest = {
        "stem": args.md.stem,
        "md": str(args.md.resolve()),
        "rendered_pages": n_png,
        "md_units": len(units),
        "vlm_units": len(vlm_pages),
        "native_units": len(native_pages),
        "fully_native": fully_native,
        "focus": focus,
        "selected": manifest_units,
    }
    (args.out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"[judge-prep] {args.md.stem}: pages={n_png} md_units={len(units)} "
        f"vlm={len(vlm_pages)} fully_native={fully_native} -> selected {len(ordered)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
