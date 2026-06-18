"""Improved pptx -> markdown converter (v2).

Fixes found during faithfulness validation, where a naive structure-first
converter dropped charts on real-world decks:

  1. **Hidden-slide guard no longer nukes the whole deck.** A naive converter, on
     ANY rendered-PNG vs slide-count mismatch, fell back ALL slides to native —
     silently dropping every chart in decks that contain hidden slides (observed
     losing ~10 chart slides across two decks). v2 maps each VISIBLE slide to its
     PNG via visible-slide order; hidden slides (no image) just native-render.
  2. **More aggressive VLM routing.** A chart embedded as a small picture on a
     text-heavy slide (area ~4-6%) used to stay native and get dropped. v2 routes
     any slide with a picture >= 4% area (or >= 6% total picture area) to the VLM.
  3. **Rigorous extraction prompt.** VLM slides use the full SLIDE_EXTRACTION_PROMPT
     (charts -> JSON, tables -> HTML, verbatim text, [UNCLEAR]) + a COUNT-FIRST
     addendum that kills word-cloud / hexagon / bar-count hallucinations.

Everything else (shape analysis, native render, soffice+pypdfium2 raster, the
rate-limited + retrying describe_slide) is reused from the base converter.
"""
from __future__ import annotations

import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from pptx import Presentation

from common import QWEN3_VL_FLAGSHIP, QWEN3_VL_MEDIUM, QWEN3_VL_SMALL, build_qwen_vl
from convert_pptx import (
    RouteDecision,
    SLIDE_TIMEOUT_S,
    UNCLEAR_PREFIX,
    analyze_slide,
    describe_slide,
    pdf_to_pngs,
    pptx_to_pdf,
    render_native_slide,
)
from prompts import SLIDE_EXTRACTION_PROMPT

PIC_AREA_VLM = 0.04  # a single picture >= 4% of slide area -> VLM (catches small chart images)
TOT_AREA_VLM = 0.06  # multiple small pictures summing >= 6% -> VLM
# Render DPI for VLM slides. 2.0 is a good baseline; bump for dense
# diagrams (hexagon clusters, packed charts) where the VLM miscounts at 2.0.
VLM_RENDER_SCALE = float(os.environ.get("DOC_VLM_SCALE", "2.0"))

# Model tier. Default = 32B medium (fast/cheap, faithful on charts/tables/text).
# Escalate to the 235B flagship for dense cluster/honeycomb diagrams the medium
# model under-enumerates (validated 2026-06-01: 32B dropped 2/14 honeycomb
# labels at both 2x and 3x DPI; flagship captured all 14).
_MODEL_ALIASES = {
    "medium": QWEN3_VL_MEDIUM,
    "flagship": QWEN3_VL_FLAGSHIP,
    "small": QWEN3_VL_SMALL,
}
DEFAULT_MODEL = _MODEL_ALIASES.get(
    os.environ.get("DOC_VLM_MODEL", "medium").lower(),
    os.environ.get("DOC_VLM_MODEL", QWEN3_VL_MEDIUM),
)

COUNT_FIRST_ADDENDUM = """

BEFORE extracting any chart, diagram, word cloud, or multi-item visual:
1. COUNT the visible items (bars, stacked segments, pie slices, lines, nodes/hexagons, words, panels) and STATE the count.
2. Extract values ONLY for the items you counted. Do NOT invent bars, animation frames, words, or nodes that are not visible.
3. Transcribe EVERY numeric label visible in the image (bar values, %, callouts) EXACTLY. If a value is unreadable, write [UNCLEAR: reason] — never guess a number.
4. NEVER fabricate values that are not explicitly PRINTED in the image: no hex color codes for color swatches, no image/photo src or placeholder URLs, no coordinates or measurements. Describe a color by its name/appearance (e.g. "teal swatch"); if a hex code or URL is not printed on the slide, omit it — do not invent a plausible one.
5. If text/a code/a number is present but too small or blurry to read with confidence (e.g. fine print inside a thumbnail, embedded screenshot, or montage), mark it [UNCLEAR: too small to read] — do NOT guess what it says.
"""

VLM_PROMPT = SLIDE_EXTRACTION_PROMPT + COUNT_FIRST_ADDENDUM


def classify_slide_v2(f) -> RouteDecision:
    """More aggressive, faithfulness-first routing than the teacher."""
    if f.chart_count > 0:
        return RouteDecision("vlm", "native chart shape present", f)
    if f.text_count == 0 and f.table_count == 0 and f.picture_count == 0:
        return RouteDecision("vlm", "no usable native shapes", f)
    if f.table_count > 0 and f.picture_count == 0:
        return RouteDecision("native", "native tables, no pictures", f)
    if f.picture_count >= 1 and f.max_picture_area_ratio >= PIC_AREA_VLM:
        return RouteDecision("vlm", f"picture {f.max_picture_area_ratio:.2f} area (possible chart/figure)", f)
    if f.total_picture_area_ratio >= TOT_AREA_VLM:
        return RouteDecision("vlm", f"pictures total {f.total_picture_area_ratio:.2f} area", f)
    if f.group_count >= 2 and f.picture_count >= 3:
        return RouteDecision("vlm", "grouped visual slide", f)
    return RouteDecision("native", "text-first native slide", f)


def _is_hidden(slide) -> bool:
    show = slide._element.get("show")
    return show is not None and str(show).lower() in {"0", "false"}


def convert(pptx_path, model: str | None = None, *, out_dir=None, api_pool=None) -> dict:
    pptx_path = Path(pptx_path)
    model = model or DEFAULT_MODEL
    t0 = time.time()
    prs = Presentation(str(pptx_path))
    slides = list(prs.slides)
    decisions = [
        classify_slide_v2(analyze_slide(s, slide_width=prs.slide_width, slide_height=prs.slide_height))
        for s in slides
    ]
    # 0-based md indices that are VISIBLE, in order -> render page positions
    visible_idx = [i for i, s in enumerate(slides) if not _is_hidden(s)]
    md_to_png = {md_i: pos for pos, md_i in enumerate(visible_idx)}

    needs_raster = any(d.route == "vlm" and i in md_to_png for i, d in enumerate(decisions))
    pngs: list[Path] = []
    vlm_results: dict[int, str] = {}
    tot_in = tot_out = 0

    if needs_raster:
        with tempfile.TemporaryDirectory(prefix="pptx2md-v2-") as tmp:
            tmpdir = Path(tmp)
            pdf = pptx_to_pdf(pptx_path, tmpdir)
            pngs = pdf_to_pngs(pdf, tmpdir / "pngs", scale=VLM_RENDER_SCALE)
            llm = build_qwen_vl(model=model, timeout=SLIDE_TIMEOUT_S)
            jobs = [
                (i, md_to_png[i])
                for i, d in enumerate(decisions)
                if d.route == "vlm" and i in md_to_png and md_to_png[i] < len(pngs)
            ]
            with ThreadPoolExecutor(max_workers=4) as ex:
                futs = {
                    ex.submit(describe_slide, llm, pngs[pos], i + 1, len(slides), VLM_PROMPT): i
                    for i, pos in jobs
                }
                for fut in as_completed(futs):
                    idx, body, usage = fut.result()
                    vlm_results[idx] = body  # idx == i+1 (1-based slide number)
                    tot_in += int(usage.get("input_tokens", 0) or 0)
                    tot_out += int(usage.get("output_tokens", 0) or 0)

    parts: list[str] = []
    failed: list[int] = []
    native_count = vlm_count = 0
    for i, (slide, d) in enumerate(zip(slides, decisions)):
        slide_no = i + 1
        if d.route == "vlm" and i in md_to_png and slide_no in vlm_results:
            body = vlm_results[slide_no]
            route = "vlm"
            vlm_count += 1
        else:
            # native decisions AND hidden vlm slides (no image) render natively
            body = render_native_slide(slide)
            route = "native" if d.route == "native" else "vlm-hidden-native"
            native_count += 1
        if body.startswith(UNCLEAR_PREFIX):
            failed.append(slide_no)
        parts.append(f"<!-- slide {slide_no} | route: {route} -->\n\n{body}\n")

    if failed and len(failed) == len(parts):
        raise RuntimeError(f"convert_pptx_v2: all {len(parts)} slides failed for {pptx_path.name}")

    full = "\n---\n\n".join(parts)
    target_dir = Path(out_dir) if out_dir else Path.cwd()
    target_dir.mkdir(parents=True, exist_ok=True)
    out = target_dir / f"{pptx_path.stem}.md"
    out.write_text(full, encoding="utf-8")

    info = {
        "file": pptx_path.name,
        "model": model,
        "status": "partial" if failed else "ok",
        "failed_slides": failed,
        "slides": len(parts),
        "native_slides": native_count,
        "vlm_slides": vlm_count,
        "hidden_slides": len(slides) - len(visible_idx),
        "input_tokens": tot_in,
        "output_tokens": tot_out,
        "seconds": round(time.time() - t0, 1),
        "chars": len(full),
        "output": str(out),
    }
    print(
        f"[pptx-v2] {pptx_path.name}: {len(parts)} slides "
        f"native={native_count} vlm={vlm_count} hidden={info['hidden_slides']} "
        f"{info['seconds']}s",
        flush=True,
    )
    return info


def convert_office_via_render(src, model: str | None = None, *, out_dir=None, api_pool=None) -> dict:
    """xlsx / docx (or any soffice-convertible doc) -> markdown by rendering every
    page and sending each to the VLM with the rigorous prompt.

    These are treated as visual documents on purpose: xlsx in this corpus are
    merged-cell "dashboard" layouts (not dataframes), and rendering docx preserves
    layout. Uses the same VLM_PROMPT / model tier / DPI as the pptx VLM path.
    Note: pptx + pdf are the formally Opus-4.8-validated formats; xlsx/docx ride
    the identical, validated render+VLM primitives.
    """
    src = Path(src)
    model = model or DEFAULT_MODEL
    t0 = time.time()
    results: dict[int, tuple[str, dict]] = {}
    n = 0
    with tempfile.TemporaryDirectory(prefix="office2md-") as tmp:
        tmpdir = Path(tmp)
        pdf = pptx_to_pdf(src, tmpdir)  # soffice converts xlsx/docx too
        pngs = pdf_to_pngs(pdf, tmpdir / "pngs", scale=VLM_RENDER_SCALE)
        n = len(pngs)
        llm = build_qwen_vl(model=model, timeout=SLIDE_TIMEOUT_S)
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {
                ex.submit(describe_slide, llm, png, i + 1, n, VLM_PROMPT): i
                for i, png in enumerate(pngs)
            }
            for fut in as_completed(futs):
                idx, body, usage = fut.result()
                results[idx] = (body, usage)

    parts: list[str] = []
    failed: list[int] = []
    tot_in = tot_out = 0
    for i in range(1, n + 1):
        body, usage = results.get(i, (f"{UNCLEAR_PREFIX} retries — missing VLM result]", {}))
        tot_in += int(usage.get("input_tokens", 0) or 0)
        tot_out += int(usage.get("output_tokens", 0) or 0)
        if body.startswith(UNCLEAR_PREFIX):
            failed.append(i)
        parts.append(f"<!-- page {i} | route: vlm -->\n\n{body}\n")
    if failed and len(failed) == len(parts):
        raise RuntimeError(f"convert_office_via_render: all {n} pages failed for {src.name}")

    full = "\n---\n\n".join(parts)
    target_dir = Path(out_dir) if out_dir else Path.cwd()
    target_dir.mkdir(parents=True, exist_ok=True)
    out = target_dir / f"{src.stem}.md"
    out.write_text(full, encoding="utf-8")
    info = {
        "file": src.name, "model": model, "status": "partial" if failed else "ok",
        "failed_pages": failed, "pages": n, "vlm_slides": n, "native_slides": 0,
        "input_tokens": tot_in, "output_tokens": tot_out,
        "seconds": round(time.time() - t0, 1), "chars": len(full), "output": str(out),
    }
    print(f"[office-v2] {src.name}: {n} pages (all vlm) {info['seconds']}s", flush=True)
    return info
