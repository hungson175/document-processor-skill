# Validation evidence

This skill's method was validated **10/10** before shipping. Independent **Opus-4.8** sub-agents
(deliberately a different model family from the Qwen3-VL ingester) judged the produced markdown against
the rendered original page images — image as ground truth, chart/table/research numbers zero-tolerance
— over **multiple rounds** on **10 real business documents** (2 pdf + 8 pptx, spanning 2019–2026: brand
health, user-test, market overview, user research, name test, desk research, campaign tracking,
pre-test). Final: **all 10 PASS, zero number-errors on research data, zero hard fails.**

(The full per-file report is kept private, as it references confidential source filenames.)

## Bugs the judge caught — and why the skill is built the way it is
The first round (naive structure-first) passed only 4/10. Each failure was a real defect; each fix is
now a general feature of this skill:

1. **Hidden-slide guard nuked whole decks to native.** On any rendered-PNG vs slide-count mismatch the
   naive code fell back ALL slides to native, silently dropping every chart. Two decks with hidden
   slides lost 10 chart slides (pies, donut, bars). → The skill maps each visible slide to its PNG via
   visible-slide order instead (`render_pages.py` writes the map; `convert_pptx_v2.py` uses it).
2. **Small chart-pictures stayed native.** Charts embedded as ~4–6%-area images on text-heavy slides
   never crossed the routing threshold → dropped. → Lower thresholds (≥4% max / ≥6% total).
3. **VLM perception errors:** a word cloud rendered as a fabricated list; bar values misread. →
   Rigorous `SLIDE_EXTRACTION_PROMPT` + COUNT-FIRST addendum.
4. **Dense honeycomb under-enumeration:** the 32B dropped 2 of 14 framework labels at both 2× and 3×
   DPI (model-capacity limit). The 235B flagship captured all 14. → The `DOC_VLM_MODEL=flagship`
   escalation rule.
5. **Value fabrication:** invented hex codes / placeholder URLs on design slides. → Anti-fabrication
   rule (never emit values not printed in the image).
6. **Fine-print precision:** a third-party brand-palette thumbnail prints tiny hex/CMYK codes; the
   model transcribes them with minor imprecision. Verified (by zoom) the codes ARE printed → this is a
   *minor* (immaterial third-party fine print), not fabrication. → The judge zooms before ruling and
   distinguishes imprecise-transcription from fabrication.

Round-2 re-judging confirmed the fixes with **no regression** from the more-aggressive routing
(decks that already passed stayed clean; the extra VLM-routed text/screenshot slides added no
hallucinations).

## Known limitations (documented, not hidden)
- Dense same-shape cluster diagrams (honeycombs, packed icon grids) → escalate to `flagship`.
- Very small embedded fine print (e.g. a third-party palette's exact hex digits inside a montage
  thumbnail) → transcribed with minor imprecision or marked `[UNCLEAR: too small to read]`; not
  material for the document's actual research data.
- macOS headless LibreOffice hangs (Gatekeeper) → render non-PDF formats on a Linux host; PDFs are fine.

## Re-validate your own runs
Always run the built-in self-check (SKILL.md → "Verify faithfulness"): render → prepare_judge →
independent Opus-4.8 judge (`references/faithfulness_judge.md`) → `judge_summary.py --dir`. Don't trust
the VLM ingester blindly — the whole point of this skill is that it self-verifies with a different model.
