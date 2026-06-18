"""PDF → Markdown via structure-first parsing + selective Qwen3-VL fallback.

Pipeline:
  1. `pdftotext -layout` extracts each page natively.
  2. Pages with enough native text stay native.
  3. Low-text pages are rendered to PNG and sent to Qwen3-VL via OpenRouter.
  4. Output markdown is assembled page-by-page with route markers, and a
     sibling `.routes.json` artifact captures native vs VLM routing counts.

This is the productionized version of
`scripts/experiments/pdf_structure_first_experiment.py`.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from langchain_core.messages import HumanMessage

from common import (
    QWEN3_VL_MEDIUM,
    SAMPLES,
    b64_png,
    build_qwen_vl,
    input_root,
    invoke_with_retry,
    log_root,
    output_root,
)
from convert_pptx import pdf_to_pngs

PAGE_MARKER = "<!-- page {page_no} | route: {route} -->"
MIN_NATIVE_PAGE_CHARS = 80
PDF_VLM_TIMEOUT_S = 120.0
UNCLEAR_PREFIX = "[UNCLEAR: conversion failed after"


def pdf_page_count(pdf_path: Path) -> int:
    result = subprocess.run(
        ["pdfinfo", str(pdf_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    match = re.search(r"^Pages:\s+(\d+)$", result.stdout, flags=re.M)
    if not match:
        raise RuntimeError(f"could not determine page count for {pdf_path}")
    return int(match.group(1))


def extract_page_text(pdf_path: Path, page_no: int) -> str:
    result = subprocess.run(
        [
            "pdftotext",
            "-f",
            str(page_no),
            "-l",
            str(page_no),
            "-layout",
            "-nopgbrk",
            str(pdf_path),
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    text = result.stdout.replace("\f", "")
    lines = [line.rstrip() for line in text.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).strip()


def build_pdf_vlm_prompt() -> str:
    return "\n".join(
        [
            "Extract this rendered PDF page into faithful markdown.",
            "Keep visible headings, paragraphs, lists, and tables.",
            "Use HTML tables only when a real table is visible.",
            "Do not hallucinate.",
            "Output only markdown.",
        ]
    )


def describe_rendered_page(llm, png: Path) -> tuple[str, dict]:
    msg = HumanMessage(
        content=[
            {"type": "text", "text": build_pdf_vlm_prompt()},
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{b64_png(png)}"},
            },
        ]
    )
    resp = invoke_with_retry(llm, [msg])
    usage = getattr(resp, "usage_metadata", None) or {}
    return str(resp.content).strip(), usage


def ensure_page_assets(pdf_path: Path, asset_root: Path) -> Path:
    pages_dir = asset_root / f"{pdf_path.stem}.pages"
    png_dir = pages_dir / "pngs"
    if png_dir.exists() and any(png_dir.glob("slide_*.png")):
        return pages_dir
    pages_dir.mkdir(parents=True, exist_ok=True)
    (pages_dir / pdf_path.name).write_bytes(pdf_path.read_bytes())
    pdf_to_pngs(pdf_path, png_dir)
    return pages_dir


def _route_for_native_text(native_text: str) -> str:
    return "native" if len(native_text) >= MIN_NATIVE_PAGE_CHARS else "vlm"


def _page_failure_placeholder(exc: BaseException) -> str:
    return (
        f"{UNCLEAR_PREFIX} retries — "
        f"{type(exc).__name__}: {str(exc)[:200]}]"
    )


def convert(
    pdf_path: Path,
    model: str = QWEN3_VL_MEDIUM,
    out_dir: Path | None = None,
) -> dict:
    pdf_path = Path(pdf_path)
    target_dir = Path(out_dir) if out_dir is not None else output_root()
    target_dir.mkdir(parents=True, exist_ok=True)

    print(f"[pdf] {pdf_path.name}  model={model}")
    t0 = time.time()
    total_pages = pdf_page_count(pdf_path)
    native_text_by_page = {
        page_no: extract_page_text(pdf_path, page_no)
        for page_no in range(1, total_pages + 1)
    }

    llm = None
    failed_pages: list[int] = []
    routes: list[dict] = []
    parts: list[str] = []
    native_pages = 0
    vlm_pages = 0
    tot_in = 0
    tot_out = 0

    with tempfile.TemporaryDirectory(prefix="pdf-structure-first-") as tmp:
        pages_dir = ensure_page_assets(pdf_path, Path(tmp))
        pngs = sorted((pages_dir / "pngs").glob("slide_*.png"))
        if len(pngs) != total_pages:
            raise RuntimeError(
                f"expected {total_pages} rendered pages for {pdf_path.name}, got {len(pngs)}"
            )

        for page_no in range(1, total_pages + 1):
            native_text = native_text_by_page[page_no]
            route = _route_for_native_text(native_text)
            routes.append(
                {
                    "page": page_no,
                    "route": route,
                    "native_chars": len(native_text),
                }
            )

            if route == "native":
                body = native_text
                native_pages += 1
            else:
                if llm is None:
                    llm = build_qwen_vl(model=model, timeout=PDF_VLM_TIMEOUT_S)
                try:
                    body, usage = describe_rendered_page(llm, pngs[page_no - 1])
                except Exception as exc:  # noqa: BLE001
                    body = _page_failure_placeholder(exc)
                    usage = {}
                vlm_pages += 1
                tot_in += int(usage.get("input_tokens", 0) or 0)
                tot_out += int(usage.get("output_tokens", 0) or 0)

            if body.startswith(UNCLEAR_PREFIX):
                failed_pages.append(page_no)

            parts.append(f"{PAGE_MARKER.format(page_no=page_no, route=route)}\n\n{body}\n")

    if failed_pages and len(failed_pages) == len(parts):
        raise RuntimeError(
            f"convert_pdf: all {len(parts)} pages failed for {pdf_path.name}; no usable output"
        )

    full_md = "\n---\n\n".join(parts)
    out = target_dir / f"{pdf_path.stem}.md"
    out.write_text(full_md, encoding="utf-8")

    routes_out = target_dir / f"{pdf_path.stem}.routes.json"
    routes_payload = {
        "file": pdf_path.name,
        "model": model,
        "pages": total_pages,
        "native_pages": native_pages,
        "vlm_pages": vlm_pages,
        "failed_pages": failed_pages,
        "routes": routes,
    }
    routes_out.write_text(
        json.dumps(routes_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    status = "partial" if failed_pages else "ok"
    dt = round(time.time() - t0, 1)
    info = {
        "file": pdf_path.name,
        "model": model,
        "status": status,
        "failed_pages": failed_pages,
        "pages": total_pages,
        "native_pages": native_pages,
        "vlm_pages": vlm_pages,
        "input_tokens": tot_in,
        "output_tokens": tot_out,
        "seconds": dt,
        "chars": len(full_md),
        "output": str(out),
        "routes": str(routes_out),
    }
    print(
        f"  → {out}  "
        f"({total_pages} pages, native={native_pages}, vlm={vlm_pages}, "
        f"in={tot_in} out={tot_out}, {len(full_md):,} chars, {dt:.1f}s)"
    )
    return info


def _targets_for_main() -> list[tuple[Path, Path]]:
    in_root = input_root()
    out_root = output_root()
    if in_root == SAMPLES:
        return [(path, out_root) for path in sorted(in_root.glob("*.pdf"))]

    targets: list[tuple[Path, Path]] = []
    for path in sorted(in_root.rglob("*.pdf")):
        year = next(
            (parent.name for parent in path.parents if re.fullmatch(r"\d{4}", parent.name)),
            "unknown",
        )
        targets.append((path, out_root / year / "pdf"))
    return targets


def main() -> int:
    targets = _targets_for_main()
    if not targets:
        print(f"no .pdf found under {input_root()}", file=sys.stderr)
        return 1

    log: list[dict] = []
    for pdf_path, out_dir in targets:
        try:
            log.append(convert(pdf_path, out_dir=out_dir))
        except Exception as exc:  # noqa: BLE001
            print(f"  ! failed: {exc}")
            log.append({"file": pdf_path.name, "error": str(exc)})

    logs = log_root()
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "pdf_run_log.json").write_text(
        json.dumps(log, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
