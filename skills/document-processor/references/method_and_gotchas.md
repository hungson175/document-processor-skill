# Method, configuration, and gotchas

## Structure-first routing (per slide/page)
Decide native parser vs VLM; only genuinely-visual units hit the VLM. Keeps text verbatim + cheap and
gives charts/dashboards semantic extraction.

- **pptx** (`convert_pptx_v2.py` → `classify_slide_v2`): route to VLM if a native chart shape is
  present; or a picture covers ≥4% of slide area (`PIC_AREA_VLM`) or pictures total ≥6%
  (`TOT_AREA_VLM`) — this catches charts embedded as images, the most common real case; or grouped
  visual slides; or there are no usable native shapes. Otherwise table/text-only → native (HTML
  tables + verbatim text, no LLM). **Hidden slides** are mapped to rendered pages by visible-slide
  order; a hidden slide (no image) native-renders itself — the deck is never wholesale-dropped to
  native (that was a real bug; see validation.md).
- **pdf** (`convert_pdf.py`): `pdftotext -layout` per page; ≥80 native chars → native, else render →
  VLM. Emits a sibling `.routes.json`.
- **xlsx / docx** (`convert_pptx_v2.convert_office_via_render`): rendered page-by-page → VLM. xlsx in
  this corpus are merged-cell dashboards (68–193 merged ranges, embedded chart images per sheet) —
  treat like slides, never `pandas.to_markdown()`. ⚠ LibreOffice can explode one xlsx sheet into
  hundreds of print pages; set a print area / scale-to-page before scaling xlsx ingestion.

## Render pipeline
`soffice --headless --convert-to pdf` (per-thread `UserInstallation` profile) → `pypdfium2` page
render at `DOC_VLM_SCALE` (default 2.0) → PNG → base64 → VLM. PDFs skip soffice (pypdfium2 reads them).

## VLM config (OpenRouter)
- Model tiers (`DOC_VLM_MODEL`): `medium` = `qwen/qwen3-vl-32b-instruct` (default), `flagship` =
  `qwen/qwen3-vl-235b-a22b-instruct`, `small` = `qwen/qwen3-vl-8b-instruct`. `temperature=0`,
  `max_tokens=8192`.
- `base_url=https://openrouter.ai/api/v1`, key `OPENROUTER_API_KEY` (env or `~/dev/.env`).
- **ASCII-only** OpenRouter headers (`X-Title`, `HTTP-Referer`) — Unicode crashes httpx mid-run.
- **Global ~15 RPM token bucket** in `convert_pptx.py` — the OpenRouter RPM cap is ACCOUNT-wide;
  per-file × per-slide threads stack. Concurrency ceiling = 4 workers.
- `invoke_with_retry`: exponential backoff on transient 429/5xx; per-call 120s timeout; on failure a
  unit becomes `[UNCLEAR: …]` rather than killing the whole file.

## Extraction-prompt faithfulness contract (`prompts.py` + the v2 addendum)
- Text **EXACTLY as written** — no paraphrase. `[UNCLEAR: reason]` on doubt. `null` if blank/decorative.
- Tables → **HTML `<table>`** (rowspan/colspan), not markdown pipes.
- Charts → ` ```chart ` JSON (type, axes, legend, data[], a verification block with
  visible-vs-extracted counts). Stacked/racing-bar, pie, line addenda: count visible items first,
  extract only what you counted, sum-check, "final state only" for racing bars.
- Figures → `[Figure: 2–3 factual sentences]`. Background noise **tagged not dropped**
  (`<logo>`/`<watermark>`/`<page_number>`/`<branding>`).
- **v2 COUNT-FIRST + anti-fabrication addendum** (added from validation): count items before
  extracting; never guess a number; **never fabricate values not printed in the image** (no invented
  hex codes, image/placeholder URLs, coordinates); if fine print is too small to read, mark
  `[UNCLEAR: too small to read]` — do not guess.
- Per-unit markers: `<!-- slide N | route: native|vlm -->` / `<!-- page N | route: … -->`. Parse
  **prefix-only**; the suffix varies.

## Model escalation (the non-obvious learned lever)
The 32B medium model under-enumerates **dense same-shape cluster visuals** (honeycombs, packed icon
grids) — it dropped 2 of 14 hexagon labels at both 2× and 3× DPI. **Raising DPI does not fix
enumeration.** The 235B flagship captured all 14. So: for diagram-heavy docs, or when the verifier
flags a miscount/dropped element, re-run with `DOC_VLM_MODEL=flagship`. Charts/tables/text are
faithful on `medium` — reserve `flagship` for the dense-diagram case to control cost.

## Gotchas
- **macOS LibreOffice headless can hang forever with an empty log**, even after
  `xattr -dr com.apple.quarantine /Applications/LibreOffice.app` (+ `xattr -c`, `--norestore`): a
  Gatekeeper prompt headless can't dismiss. Fix: open LibreOffice.app in the GUI once to approve, then
  quit; OR render pptx/xlsx/docx on a Linux host. **PDFs need no soffice.** Probe soffice and degrade
  gracefully — never hard-fail.
- **Background runs block-buffer stdout** → use `PYTHONUNBUFFERED=1` / `print(flush=True)` to see
  progress; otherwise a healthy long run looks frozen.
- **Resumable:** `ingest.py` skips a target that already exists above a small byte floor.
- **xlsx are layout docs, not dataframes** — inspect `merged_cells`/`_images` before assuming tabular.

## Cost
Structure-first keeps ~50–85% of slides on the free native path. A 10-file real run (8 pptx + 2 pdf)
used ~231k input + 79k output tokens ≈ $0.06 on the 32B model; flagship escalation adds a few cents on
the affected slides. The Opus-4.8 verifier runs on the Claude subscription (no API cost).
