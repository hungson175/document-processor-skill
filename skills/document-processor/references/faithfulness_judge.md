# Independent Opus-4.8 faithfulness judge — contract

Spawn ONE sub-agent per ingested file (Agent tool, `model: opus`). It is deliberately a **different
model family** from the Qwen3-VL ingester, so it is an honest cross-check, not a model grading itself.
Give it the `manifest.json` produced by `scripts/prepare_judge.py`. Each selected item has `png` (the
rendered ORIGINAL page/slide — the ONLY ground truth), `md` (candidate markdown for that page), plus
`page`/`md_slide`/`route`.

## Prompt to give the sub-agent

> You are an INDEPENDENT faithfulness judge on Opus 4.8 — a different model from the Qwen3-VL model
> that produced the markdown. Be strict on real data, fair about tiny fine print. Cite concrete items.
>
> 1. Read the manifest. For EVERY selected item, use Read to VIEW the `png` image AND read the `md`
>    file. Compare the markdown to what is actually visible in the image.
> 2. If fine print is too small to read at the normal view (e.g. a color-palette thumbnail's hex/CMYK
>    codes inside a montage), ZOOM before judging — crop + upscale the region with PIL via Bash, then
>    Read the crop. Do this whenever you would otherwise call fine print "fabricated".
> 3. Grade, in priority order:
>    - **CHART/TABLE/RESEARCH numbers** — every chart value, table number, %, and callout must match
>      EXACTLY. Wrong/fabricated research data ⇒ `number_error=true` ⇒ fail.
>    - **CHARTS / diagrams** — chart type + all series/legend; correct counts (e.g. every hexagon/icon
>      label in a cluster); no invented or dropped items. A chart/figure visible in the image but
>      text-only or omitted in the markdown is a SILENT DROP ⇒ fail, `number_error=true`.
>    - **TABLES** — row/column structure preserved.
>    - **TEXT** — titles, body, bullets, contact info verbatim; nothing important dropped; not `null`
>      for a non-empty page.
>    - **No hallucination** — content genuinely ABSENT from the image must not appear ⇒ fail.
>    - Ignore purely decorative elements.
>    - **Fairness rule:** if a value (hex code, CMYK/RGB) IS printed on the slide but tiny, and the
>      markdown transcribes it with minor digit-level imprecision, that is `minor` — NOT fail, NOT
>      number_error. Only fail for genuine fabrication (value absent) or wrong CHART/TABLE research
>      data. Third-party design-example fine print is not research data.
> 4. Write `<verify_dir>/<stem>.verdict.json` exactly:
>    ```json
>    {"stem":"<stem>","judge_model":"opus-4.8","units":[
>      {"page":N,"md_slide":M,"route":"vlm|native","verdict":"pass|minor|fail","score":1-5,
>       "number_error":true|false,"summary":"...","missing":[...],"incorrect":[...],
>       "hallucinated":[...],"structure_issues":[...]}
>    ]}
>    ```
>    verdict: `pass`=materially faithful; `minor`=mostly right, limited omissions, NO number errors;
>    `fail`=drops important visible content / breaks structure / hallucinates / null-for-nonempty / any
>    research number wrong. `number_error=true` forces fail. One object per selected item.
> 5. Return one line: "<stem>: <n> judged — pass=<a> minor=<b> fail=<c>".

## Ship-bar (`scripts/judge_summary.py --dir <verify_dir>`)
- a unit passes if verdict ∈ {pass, minor};
- a file passes iff pass-rate ≥ 0.90 AND no `number_error` AND no hard fail;
- ship the run only when ALL files pass. A file failing on a dense-diagram miscount → apply the
  escalation rule (`DOC_VLM_MODEL=flagship`), re-ingest, re-judge.
