"""Canonical prompts for doc → markdown conversion.

Source: docs/research/PPTX-to-Markdown-Prompting-2026-04.md §2
Synthesized from olmOCR + Zerox + Charts-of-Thought research.
"""

SLIDE_EXTRACTION_PROMPT = """You are extracting content from a research slide/page for a RAG knowledge base.

CRITICAL RULES:
1. Extract text EXACTLY as written — do NOT paraphrase, correct, or reword.
2. Do NOT hallucinate. If any element is unclear, output [UNCLEAR: brief reason].
3. If the slide/page is blank or purely decorative, output the single word: null
4. Wrap background noise in semantic tags (do not filter — tag it):
   - Logos: <logo>Name</logo>
   - Watermarks: <watermark>text</watermark>
   - Page numbers: <page_number>N</page_number>
   - Institutional branding: <branding>text</branding>
5. For equations: preserve LaTeX. Inline: \\( ... \\). Block: \\[ ... \\]. No Unicode math symbols.
6. For tables: output HTML <table> with <th>/<td> — NOT Markdown pipe tables. Use rowspan/colspan as needed.
7. For charts: output a JSON block wrapped in ```chart ... ``` using the schema below.
8. For figures/diagrams/photos: 2-3 sentence factual description prefixed with `[Figure: ...]`. Do NOT invent details.

CHART JSON SCHEMA (inside ```chart ... ``` block):
{
  "chart_type": "bar" | "line" | "pie" | "stacked_bar" | "scatter" | "racing_bar" | "other",
  "title": "exact title or null",
  "x_axis": {"label": "...", "unit": "...", "scale": "linear" | "log"},
  "y_axis": {"label": "...", "unit": "...", "scale": "linear" | "log"},
  "legend": [{"name": "...", "color": "..."}],
  "data": [
    {"category": "...", "value": 123.45, "series": "...", "confidence": "high|medium|low"}
  ],
  "notes": "axis breaks, unclear regions, or [UNCLEAR: reason]",
  "verification": {
    "visible_items_count": N,
    "extracted_items_count": N,
    "match": true
  }
}

OUTPUT STRUCTURE:
## Slide Title (if visible)
### Section headings
- bullet content
- nested bullets preserved

<table>...</table>   (for tables)

```chart
{ ... JSON ... }
```

[Figure: description]   (for images/diagrams/photos)

<logo>...</logo> <watermark>...</watermark>   (background noise, tagged not filtered)

Output ONLY the markdown body — no code fences around the whole response, no commentary. Do not hallucinate.
"""

# Chart addendums (append when the page is chart-heavy) — §3
STACKED_OR_RACING_BAR_ADDENDUM = """
CRITICAL: This page contains a stacked bar or racing bar chart. Known failure modes:
- Stacked: models invent intermediate segment values
- Racing: models invent animation frames that don't exist; describe FINAL STATE ONLY

BEFORE extracting:
1. Count visible bars/segments/frames in the image. State the count.
2. List legend items in order (bottom to top for stacked).
3. Extract values ONLY for items you counted.
4. Sum-check: for stacked bars, sum of segments must equal total bar height.
5. If sum mismatch → mark all segments in that bar as confidence: "low".
"""

PIE_CHART_ADDENDUM = """
CRITICAL: Pie chart — determine BEFORE extracting whether values are:
(a) percentages — segments must sum to ~100
(b) absolute counts — segments sum to total
(c) both (value + percentage labeled on each slice)

Output "value_type" field explicitly. If percentages don't sum to 99-101, mark warning.
"""

LINE_CHART_ADDENDUM = """
CRITICAL: Line chart —
- State if axes are linear or logarithmic (tick marks that double/halve = log)
- Extract ONLY points explicitly marked on the chart. Do NOT interpolate.
- Missing data → {"x": "...", "y": null, "note": "gap"} — do NOT fabricate.
"""