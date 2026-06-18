"""PPTX → Markdown via structure-first algorithm + selective Qwen3-VL fallback.

Pipeline (structure-first):
  1. python-pptx: parse shape tree, classify each slide
  2. Native slides (text/table-dominant): extract text in reading order,
     emit HTML tables — no LLM call
  3. VLM-routed slides (chart/picture-dominant): rasterize via LibreOffice +
     pypdfium2, then Qwen3-VL → markdown
  4. Merge output, write per-slide markers

LangSmith tracing is auto-enabled via LANGCHAIN_TRACING_V2=true (in common.py).
"""
from __future__ import annotations

import html
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import Executor, ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path

from langchain_core.messages import HumanMessage
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from common import OUTPUTS, QWEN3_VL_MEDIUM, SAMPLES, b64_png, build_qwen_vl, invoke_with_retry, log_root
from prompts import SLIDE_EXTRACTION_PROMPT

# ---------------------------------------------------------------------------
# Structure-first routing constants
# ---------------------------------------------------------------------------

MIN_TEXT_LEN = 2
_PAGE_NUM_ARTIFACT = "\u2039#\u203a"  # ‹#› — slide-number placeholder rendered by python-pptx


def _is_artifact_only(text: str) -> bool:
    """Return True if text consists solely of ‹#› page-number artifacts and whitespace."""
    return bool(text.strip()) and not text.strip().replace(_PAGE_NUM_ARTIFACT, "").strip()


# ---------------------------------------------------------------------------
# Data classes for shape analysis and routing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SlideFeatures:
    text_count: int
    table_count: int
    picture_count: int
    group_count: int
    total_picture_area_ratio: float
    max_picture_area_ratio: float
    chart_count: int = 0


@dataclass(frozen=True)
class RouteDecision:
    route: str  # "native" | "vlm"
    reason: str
    features: SlideFeatures


@dataclass(frozen=True)
class TextItem:
    text: str
    left: int
    top: int
    width: int
    height: int


@dataclass(frozen=True)
class TableShape:
    left: int
    top: int
    width: int
    height: int
    rows: list[list[str]]
    row_heights: list[int]

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def non_empty_cells(self) -> int:
        return sum(1 for row in self.rows for cell in row if cell.strip())


# ---------------------------------------------------------------------------
# Shape tree traversal
# ---------------------------------------------------------------------------

def _iter_shapes_recursive(shapes):
    for shape in shapes:
        yield shape
        if getattr(shape, "shape_type", None) == MSO_SHAPE_TYPE.GROUP:
            yield from _iter_shapes_recursive(shape.shapes)


# ---------------------------------------------------------------------------
# Slide analysis and routing
# ---------------------------------------------------------------------------

def analyze_slide(slide, *, slide_width: int, slide_height: int) -> SlideFeatures:
    text_count = 0
    table_count = 0
    picture_count = 0
    group_count = 0
    chart_count = 0
    total_picture_area = 0
    max_picture_area = 0
    slide_area = max(slide_width * slide_height, 1)

    for shape in _iter_shapes_recursive(slide.shapes):
        shape_type = getattr(shape, "shape_type", None)
        if shape_type == MSO_SHAPE_TYPE.GROUP:
            group_count += 1
        if shape_type == MSO_SHAPE_TYPE.CHART:
            chart_count += 1
            continue
        if getattr(shape, "has_table", False):
            table_count += 1
            continue
        if getattr(shape, "has_text_frame", False):
            text = shape.text.strip()
            if len(text) >= MIN_TEXT_LEN and not _is_artifact_only(text):
                text_count += 1
        if shape_type == MSO_SHAPE_TYPE.PICTURE:
            picture_count += 1
            area = int(getattr(shape, "width", 0) or 0) * int(getattr(shape, "height", 0) or 0)
            total_picture_area += area
            max_picture_area = max(max_picture_area, area)

    return SlideFeatures(
        text_count=text_count,
        table_count=table_count,
        picture_count=picture_count,
        group_count=group_count,
        total_picture_area_ratio=total_picture_area / slide_area,
        max_picture_area_ratio=max_picture_area / slide_area,
        chart_count=chart_count,
    )


def classify_slide(features: SlideFeatures) -> RouteDecision:
    if features.chart_count > 0:
        return RouteDecision("vlm", "chart shapes present — native parser cannot extract chart data", features)
    if (
        features.text_count == 0
        and features.table_count == 0
        and features.picture_count == 0
    ):
        return RouteDecision("vlm", "no usable native shapes", features)
    if features.table_count > 0 and features.picture_count == 0:
        return RouteDecision("native", "native tables available", features)
    if features.group_count >= 2 and features.picture_count >= 3:
        return RouteDecision("vlm", "grouped visual slide", features)
    if features.picture_count >= 2 and features.total_picture_area_ratio >= 0.15:
        return RouteDecision("vlm", "mixed slide with large picture regions", features)
    if features.picture_count >= 3 and features.total_picture_area_ratio >= 0.18:
        return RouteDecision("vlm", "chart-like slide with large pictures", features)
    if features.max_picture_area_ratio >= 0.12 and features.text_count <= 6:
        return RouteDecision("vlm", "visual-first slide", features)
    return RouteDecision("native", "text-first native slide", features)


# ---------------------------------------------------------------------------
# Native rendering helpers
# ---------------------------------------------------------------------------

def _normalize_text(text: str) -> str:
    lines = [line.strip() for line in text.replace("\x0b", "\n").splitlines()]
    return "\n".join(line for line in lines if line).strip()


def extract_text_items(slide) -> list[TextItem]:
    items: list[TextItem] = []
    seen: set[tuple[str, int, int]] = set()
    for shape in _iter_shapes_recursive(slide.shapes):
        if getattr(shape, "has_table", False):
            continue
        if not getattr(shape, "has_text_frame", False):
            continue
        text = _normalize_text(shape.text)
        if len(text) < MIN_TEXT_LEN:
            continue
        if _is_artifact_only(text):
            continue
        key = (text, int(getattr(shape, "left", 0) or 0), int(getattr(shape, "top", 0) or 0))
        if key in seen:
            continue
        seen.add(key)
        items.append(
            TextItem(
                text=text,
                left=int(getattr(shape, "left", 0) or 0),
                top=int(getattr(shape, "top", 0) or 0),
                width=int(getattr(shape, "width", 0) or 0),
                height=int(getattr(shape, "height", 0) or 0),
            )
        )
    return sorted(items, key=lambda item: (item.top, item.left, item.width))


def extract_table_shapes(slide) -> list[TableShape]:
    tables: list[TableShape] = []
    for shape in slide.shapes:
        if not getattr(shape, "has_table", False):
            continue
        rows = []
        row_heights = []
        for row in shape.table.rows:
            vals = [_normalize_text(cell.text) for cell in row.cells]
            rows.append(vals)
            row_heights.append(int(getattr(row, "height", 0) or 0))
        tables.append(
            TableShape(
                left=int(shape.left),
                top=int(shape.top),
                width=int(shape.width),
                height=int(shape.height),
                rows=rows,
                row_heights=row_heights,
            )
        )
    return sorted(tables, key=lambda item: (item.top, item.left))


def _render_cell(cell: str) -> str:
    """Render a table cell value — pass through pre-rendered HTML, escape plain text."""
    if "<table>" in cell.strip():
        return cell.strip()
    return html.escape(cell).replace(chr(10), "<br/>")


def _render_html_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    parts = ["<table>"]
    header = rows[0]
    parts.append("  <tr>")
    for cell in header:
        parts.append(f"    <th>{_render_cell(cell)}</th>")
    parts.append("  </tr>")
    for row in rows[1:]:
        parts.append("  <tr>")
        for cell in row:
            parts.append(f"    <td>{_render_cell(cell)}</td>")
        parts.append("  </tr>")
    parts.append("</table>")
    return "\n".join(parts)


def _is_header_only_table(table: TableShape) -> bool:
    if len(table.rows) != 1:
        return False
    return any(cell.strip() for cell in table.rows[0])


def merge_table_shapes(tables: list[TableShape]) -> list[str]:
    if not tables:
        return []
    if len(tables) == 1:
        return [_render_html_table(tables[0].rows)]

    main = max(tables, key=lambda t: (len(t.rows), t.non_empty_cells, t.area))
    child_tables = [t for t in tables if t is not main]

    row_heights = []
    top = main.top
    if main.row_heights and sum(main.row_heights) > 0:
        scale = main.height / max(sum(main.row_heights), 1)
        for rh in main.row_heights:
            rendered = max(int(rh * scale), 1)
            row_heights.append((top, top + rendered))
            top += rendered
    else:
        per_row = max(main.height // max(len(main.rows), 1), 1)
        for _ in main.rows:
            row_heights.append((top, top + per_row))
            top += per_row

    attached: dict[int, list[str]] = {}
    loose: list[str] = []

    for child in child_tables:
        if _is_header_only_table(child):
            continue
        row_index = None
        for idx, (row_top, row_bottom) in enumerate(row_heights):
            if row_top <= child.top <= row_bottom:
                row_index = idx
                break
        if row_index is None or row_index == 0:
            loose.append(_render_html_table(child.rows))
            continue
        attached.setdefault(row_index, []).append(_render_html_table(child.rows))

    merged_rows = [list(row) for row in main.rows]
    for row_index, child_html_list in attached.items():
        last_col = len(merged_rows[row_index]) - 1
        merged_rows[row_index][last_col] = "\n\n".join(
            [merged_rows[row_index][last_col]] + child_html_list
        ).strip()

    rendered = [_render_html_table(merged_rows)]
    rendered.extend(loose)
    return rendered


def render_native_slide(slide) -> str:
    """Render a native-routed slide to markdown without any LLM call."""
    text_items = extract_text_items(slide)
    tables = extract_table_shapes(slide)
    table_html = merge_table_shapes(tables)

    title_lines: list[str] = []
    body_lines: list[str] = []
    footer_lines: list[str] = []

    for index, item in enumerate(text_items):
        line = item.text
        if index == 0 and item.top < 700_000:
            title_lines.append(f"# {line}")
            continue
        if item.top > 4_700_000:
            footer_lines.append(line)
            continue
        body_lines.append(line)

    parts: list[str] = []
    if title_lines:
        parts.extend(title_lines)
    if body_lines:
        if parts:
            parts.append("")
        parts.extend(body_lines)
    if table_html:
        if parts:
            parts.append("")
        parts.extend(table_html)
    if footer_lines:
        if parts:
            parts.append("")
        parts.extend(footer_lines)
    return "\n".join(parts).strip()


# ---------------------------------------------------------------------------
# VLM prompt for routed slides
# ---------------------------------------------------------------------------

def build_whole_slide_prompt(reason: str) -> str:
    return "\n".join(
        [
            "Extract this PowerPoint slide into faithful markdown.",
            "",
            "Rules:",
            "1. Keep visible text exactly as shown.",
            "2. Do not output null unless the slide is truly blank or purely decorative with no visible text content.",
            "3. For charts, count visible panels first and extract each panel separately.",
            "4. For chart data, prefer visible headline or callout numbers when they conflict with ambiguous bar or line reading.",
            "5. For tables, keep one visible row as one output row. Use HTML <table>.",
            "6. For team/contact slides, preserve every visible person card, CTA, email, and contact line.",
            "7. Ignore decorative shapes unless they carry text or content.",
            "",
            "Preferred output structure:",
            "- slide title/headline first",
            "- body paragraphs and bullets",
            "- HTML tables for visible tables",
            "- chart blocks as markdown tables with short comments",
            "",
            f"Routing reason: {reason}",
            "",
            "Output only markdown.",
        ]
    )


# ---------------------------------------------------------------------------
# LibreOffice + pypdfium2 rasterization helpers
# ---------------------------------------------------------------------------

def _log_hidden_slide_warning(pptx_path: Path, n_pngs: int, n_slides: int) -> None:
    log_dir = log_root()
    log_dir.mkdir(parents=True, exist_ok=True)
    entry = json.dumps({"file": str(pptx_path), "png_count": n_pngs, "slide_count": n_slides})
    with open(log_dir / "hidden_slides_log.jsonl", "a", encoding="utf-8") as fh:
        fh.write(entry + "\n")


def find_soffice() -> str:
    for cand in [
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        shutil.which("soffice") or "",
        shutil.which("libreoffice") or "",
    ]:
        if cand and Path(cand).exists():
            return cand
    raise RuntimeError("LibreOffice (soffice) not found. brew install --cask libreoffice")


def pptx_to_pdf(pptx: Path, outdir: Path) -> Path:
    soffice = find_soffice()
    outdir.mkdir(parents=True, exist_ok=True)
    # Per-thread UserInstallation prevents concurrent soffice profile lock collisions.
    profile_dir = f"/tmp/soffice-{threading.get_ident()}"
    subprocess.run(
        [soffice, "--headless",
         f"-env:UserInstallation=file://{profile_dir}",
         "--convert-to", "pdf", "--outdir",
         str(outdir), str(pptx)],
        check=True,
        capture_output=True,
    )
    pdf = outdir / (pptx.stem + ".pdf")
    if not pdf.exists():
        raise RuntimeError(f"soffice did not produce {pdf}")
    return pdf


def pdf_to_pngs(pdf: Path, outdir: Path, scale: float = 2.0) -> list[Path]:
    import pypdfium2 as pdfium

    outdir.mkdir(parents=True, exist_ok=True)
    doc = pdfium.PdfDocument(str(pdf))
    pages: list[Path] = []
    for i in range(len(doc)):
        page = doc[i]
        pil = page.render(scale=scale).to_pil()
        dest = outdir / f"slide_{i + 1:03d}.png"
        pil.save(dest, "PNG")
        pages.append(dest)
    return pages


# ---------------------------------------------------------------------------
# VLM slide description
# ---------------------------------------------------------------------------

UNCLEAR_PREFIX = "[UNCLEAR: conversion failed after"

# Per-slide API timeout: each HTTP attempt for one slide must complete within
# this many seconds.  Retry once on timeout, then mark the slide partial.
# Matches the original corpus runner's UPTIME_LIMIT heuristic.
SLIDE_TIMEOUT_S: float = 120.0


class RateLimiter:
    """Token-bucket rate limiter, thread-safe. One token per acquire() call."""

    def __init__(self, rpm: int) -> None:
        self._min_interval = 60.0 / rpm
        self._last: float = 0.0
        self._lock = threading.Lock()

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self._min_interval - (now - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()


# Global limiter: 15 RPM cap across all file workers and slide threads.
# OpenRouter account cap is 20 RPM; 15 leaves a 5 RPM safety buffer.
_VLM_RATE_LIMITER = RateLimiter(rpm=15)


def describe_slide(
    llm,
    png: Path,
    idx: int,
    total: int,
    prompt: str | None = None,
) -> tuple[int, str, dict]:
    """Transcribe one slide image via Qwen3-VL.

    If prompt is None, falls back to SLIDE_EXTRACTION_PROMPT (backward compat).
    Returns (idx, markdown_body, usage_dict). On failure returns UNCLEAR placeholder
    instead of raising — keeps a single bad slide from killing the whole file.

    Uses max_attempts=2 (1 retry): combined with the SLIDE_TIMEOUT_S timeout on
    the LLM client, a worst-case stuck slide stalls for at most 2×SLIDE_TIMEOUT_S
    before being marked partial.
    """
    _VLM_RATE_LIMITER.acquire()
    actual_prompt = prompt if prompt is not None else SLIDE_EXTRACTION_PROMPT
    msg = HumanMessage(
        content=[
            {"type": "text", "text": actual_prompt},
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{b64_png(png)}"},
            },
        ]
    )
    t0 = time.time()
    try:
        resp = invoke_with_retry(llm, [msg], max_attempts=2)
    except Exception as exc:  # noqa: BLE001
        dt = time.time() - t0
        placeholder = (
            f"{UNCLEAR_PREFIX} retries — "
            f"{type(exc).__name__}: {str(exc)[:200]}]"
        )
        print(f"  slide {idx}/{total}: FAILED after {dt:.1f}s ({type(exc).__name__})")
        return idx, placeholder, {}
    dt = time.time() - t0
    usage = getattr(resp, "usage_metadata", None) or {}
    print(f"  slide {idx}/{total}: {dt:.1f}s  tokens={usage}")
    return idx, resp.content.strip(), usage


# ---------------------------------------------------------------------------
# Main converter
# ---------------------------------------------------------------------------

def convert(
    pptx_path: Path,
    model: str = QWEN3_VL_MEDIUM,
    *,
    out_dir: Path | None = None,
    api_pool: Executor | None = None,
) -> dict:
    """Convert a PPTX (or any soffice-compatible format) to markdown.

    For .pptx inputs: structure-first algorithm — python-pptx shape tree
    analysis decides per-slide routing; text/table-dominant slides are rendered
    natively (no LLM), chart/picture-dominant slides go to Qwen3-VL.

    For non-PPTX inputs (PDF, DOCX, etc.): VLM-only path — rasterize all
    pages via soffice + pypdfium2, send every page to Qwen3-VL. This
    preserves the original behavior so PDF/DOCX callers (convert_pdf,
    convert_docx) are unaffected.
    """
    print(f"\n[pptx] {pptx_path.name}  model={model}")
    t_total = time.time()

    is_pptx = pptx_path.suffix.lower() == ".pptx"

    # For PPTX: build per-slide route decisions from the shape tree.
    # For non-PPTX: decisions are deferred until we know the page count
    # (after rasterization); all pages will be VLM-routed.
    prs = None
    decisions: list[RouteDecision] = []
    if is_pptx:
        prs = Presentation(str(pptx_path))
        decisions = [
            classify_slide(
                analyze_slide(slide, slide_width=prs.slide_width, slide_height=prs.slide_height)
            )
            for slide in prs.slides
        ]

    needs_rasterize = not is_pptx or any(d.route == "vlm" for d in decisions)
    pngs: list[Path] = []
    vlm_results: dict[int, str] = {}
    tot_in = tot_out = 0
    hidden_slide_mismatch = False

    if needs_rasterize:
        with tempfile.TemporaryDirectory(prefix="pptx2md-") as tmp:
            tmpdir = Path(tmp)

            t0 = time.time()
            pdf = pptx_to_pdf(pptx_path, tmpdir)
            print(f"  soffice → {pdf.name}  ({time.time() - t0:.1f}s)")

            t0 = time.time()
            pngs = pdf_to_pngs(pdf, tmpdir / "pngs")
            print(f"  rendered {len(pngs)} slides  ({time.time() - t0:.1f}s)")

            # For non-PPTX: now we know the page count, build all-VLM decisions.
            if not is_pptx:
                _null_features = SlideFeatures(0, 0, 0, 0, 0.0, 0.0)
                decisions = [
                    RouteDecision("vlm", "non-pptx input", _null_features)
                    for _ in pngs
                ]

            # Hidden slide guard: soffice only renders visible slides; a PPTX with
            # hidden slides produces fewer PNGs than prs.slides, causing IndexError.
            if is_pptx and len(pngs) != len(decisions):
                n_pngs, n_slides = len(pngs), len(decisions)
                print(
                    f"  WARNING: hidden slides detected — {n_pngs} PNG(s) vs "
                    f"{n_slides} slide(s) in {pptx_path.name}. Falling back to native-only."
                )
                hidden_slide_mismatch = True
                _log_hidden_slide_warning(pptx_path, n_pngs, n_slides)
                decisions = [
                    RouteDecision(
                        "native",
                        f"hidden-slide fallback — {n_pngs} PNGs vs {n_slides} slides",
                        d.features,
                    )
                    for d in decisions
                ]

            vlm_slide_nos = [i + 1 for i, d in enumerate(decisions) if d.route == "vlm"]
            llm = build_qwen_vl(model=model, timeout=SLIDE_TIMEOUT_S)
            futures: dict = {}

            if api_pool is not None:
                for slide_no in vlm_slide_nos:
                    prompt = build_whole_slide_prompt(decisions[slide_no - 1].reason)
                    f = api_pool.submit(describe_slide, llm, pngs[slide_no - 1], slide_no, len(pngs), prompt)
                    futures[f] = slide_no
                for fut in as_completed(futures):
                    slide_no, body, usage = fut.result()
                    vlm_results[slide_no] = body
                    tot_in += int(usage.get("input_tokens", 0) or 0)
                    tot_out += int(usage.get("output_tokens", 0) or 0)
            else:
                with ThreadPoolExecutor(max_workers=4) as ex:
                    for slide_no in vlm_slide_nos:
                        prompt = build_whole_slide_prompt(decisions[slide_no - 1].reason)
                        f = ex.submit(describe_slide, llm, pngs[slide_no - 1], slide_no, len(pngs), prompt)
                        futures[f] = slide_no
                for fut in as_completed(futures):
                    slide_no, body, usage = fut.result()
                    vlm_results[slide_no] = body
                    tot_in += int(usage.get("input_tokens", 0) or 0)
                    tot_out += int(usage.get("output_tokens", 0) or 0)

    # Assemble output
    parts: list[str] = []
    failed_slides: list[int] = []
    native_count = 0
    vlm_count = 0
    slides_iter = list(prs.slides) if prs is not None else [None] * len(decisions)

    for slide_no, (slide, decision) in enumerate(zip(slides_iter, decisions), start=1):
        if decision.route == "native" and slide is not None:
            body = render_native_slide(slide)
            native_count += 1
        else:
            body = vlm_results.get(
                slide_no,
                f"{UNCLEAR_PREFIX} retries — RuntimeError: missing VLM result]",
            )
            vlm_count += 1

        if body.startswith(UNCLEAR_PREFIX):
            failed_slides.append(slide_no)

        parts.append(
            f"<!-- slide {slide_no} | route: {decision.route} -->\n\n{body}\n"
        )

    # All-failed guard: no usable output at all
    if failed_slides and len(failed_slides) == len(parts):
        raise RuntimeError(
            f"convert_pptx: all {len(parts)} slides failed for {pptx_path.name}; no usable output"
        )

    full_md = "\n---\n\n".join(parts)
    target_dir = Path(out_dir) if out_dir is not None else OUTPUTS
    target_dir.mkdir(parents=True, exist_ok=True)
    out = target_dir / f"{pptx_path.stem}.md"
    out.write_text(full_md, encoding="utf-8")

    try:
        display_path = out.relative_to(OUTPUTS.parent)
    except ValueError:
        display_path = out

    status = "partial" if failed_slides else "ok"
    info = {
        "file": pptx_path.name,
        "model": model,
        "status": status,
        "failed_slides": failed_slides,
        "slides": len(parts),
        "native_slides": native_count,
        "vlm_slides": vlm_count,
        "input_tokens": tot_in,
        "output_tokens": tot_out,
        "seconds": round(time.time() - t_total, 1),
        "chars": len(full_md),
        "output": str(display_path),
        "hidden_slide_warning": hidden_slide_mismatch,
    }
    print(
        f"  → {display_path}  "
        f"({info['slides']} slides, native={native_count}, vlm={vlm_count}, "
        f"{info['chars']:,} chars, in={tot_in} out={tot_out}, {info['seconds']}s)"
    )
    return info


def main() -> int:
    targets = sorted(SAMPLES.glob("*.pptx"))
    if not targets:
        print("no .pptx in data/samples/", file=sys.stderr)
        return 1
    log = []
    for p in targets:
        try:
            log.append(convert(p))
        except Exception as e:  # noqa: BLE001
            print(f"  ! failed: {e}")
            log.append({"file": p.name, "error": str(e)})
    (OUTPUTS / "pptx_run_log.json").write_text(json.dumps(log, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
