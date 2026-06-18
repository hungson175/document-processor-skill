#!/usr/bin/env python
"""Aggregate Opus-4.8 faithfulness verdicts and apply the ship bar.

Reads ``outputs/faithfulness/*.verdict.json`` (one per ingested file, written
from the independent Opus-4.8 judge sub-agent) and produces a SUMMARY with a
PASS/FAIL decision per file and overall.

Verdict JSON schema (per file):
    {
      "stem": "...",
      "judge_model": "opus-4.8",
      "units": [
        {"no": N, "route": "vlm|native",
         "verdict": "pass|minor|fail", "score": 1-5,
         "number_error": false,          # fabricated/incorrect chart|table number
         "summary": "...",
         "missing": [...], "incorrect": [...],
         "hallucinated": [...], "structure_issues": [...]}
      ]
    }

Ship bar (from docs/plan.md §c):
  * a unit PASSES if verdict in {pass, minor}
  * a file PASSES iff  pass_rate >= 0.90  AND  no unit has number_error=true
    AND no unit verdict == "fail"
  * overall ships only when ALL files pass (over >= 2 judge rounds).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PASS_RATE_BAR = 0.90


def file_decision(units: list[dict]) -> dict:
    n = len(units)
    passed = sum(1 for u in units if str(u.get("verdict", "fail")).lower() in {"pass", "minor"})
    def _id(u):
        return u.get("page", u.get("no", "?"))
    hard_fail = [_id(u) for u in units if str(u.get("verdict", "fail")).lower() == "fail"]
    num_err = [_id(u) for u in units if u.get("number_error")]
    pass_rate = passed / n if n else 0.0
    ok = (pass_rate >= PASS_RATE_BAR) and not num_err and not hard_fail
    return {
        "units": n,
        "passed": passed,
        "pass_rate": round(pass_rate, 3),
        "hard_fail_units": hard_fail,
        "number_error_units": num_err,
        "decision": "PASS" if ok else "FAIL",
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Aggregate Opus-4.8 faithfulness verdicts")
    ap.add_argument("--dir", type=Path, required=True,
                    help="directory containing *.verdict.json files")
    args = ap.parse_args()
    faith_dir = args.dir
    verdicts = sorted(faith_dir.glob("*.verdict.json"))
    if not verdicts:
        print(f"no verdict files in {faith_dir}", file=sys.stderr)
        return 1

    lines = ["# Faithfulness Summary (independent Opus-4.8 judge)", ""]
    all_pass = True
    rows = []
    for vf in verdicts:
        data = json.loads(vf.read_text(encoding="utf-8"))
        dec = file_decision(data.get("units", []))
        all_pass = all_pass and dec["decision"] == "PASS"
        rows.append((data.get("stem", vf.stem), dec))

    lines.append(f"- Files judged: `{len(rows)}`")
    lines.append(f"- Overall: **{'PASS — ready to build skill' if all_pass else 'FAIL — iterate'}**")
    lines.append("")
    lines.append("| File | units | pass | rate | hard-fail | number-err | decision |")
    lines.append("|---|---|---|---|---|---|---|")
    for stem, d in rows:
        lines.append(
            f"| {stem[:48]} | {d['units']} | {d['passed']} | {d['pass_rate']} | "
            f"{d['hard_fail_units'] or '-'} | {d['number_error_units'] or '-'} | "
            f"**{d['decision']}** |"
        )
    lines.append("")

    out = faith_dir / "SUMMARY.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"\n-> {out}")
    return 0 if all_pass else 2


if __name__ == "__main__":
    raise SystemExit(main())
