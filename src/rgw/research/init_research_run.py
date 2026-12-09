#!/usr/bin/env python3
"""Initialize a standardized deep-research-to-build run directory.

Creates:
  - BRIEF.md (own-codebase audit first, decision question, venture scope)
  - RESEARCH-PROMPT.md (parallel stream template, up to 3 streams)
  - CHECKPOINT.md (state / next step / authority)
  - PLAN.md (with mandatory Build Contract section)
  - streams/<A..C>/ with pre-reset per-stream ledger.json files
  - SYNTHESIS.tokens.md (starter template using {A1} stream tokens)
  - finalize.sh (deterministic merge_ledgers -> build_synthesis -> build_review_html)
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import stat
import shlex
import re
import sys

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
STREAM_NAMES = ["A", "B", "C"]


def _write_if_missing(path: pathlib.Path, content: str, *, force: bool = False) -> bool:
    if path.exists() and not force:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Initialize a deep-research-to-build run folder.")
    ap.add_argument("slug", help="Short kebab-case run slug (e.g. square-pos-sync)")
    ap.add_argument("--topic", default="", help="Research topic or decision question")
    ap.add_argument("--streams", type=int, default=3, choices=[1, 2, 3], help="Number of parallel research streams (1-3, default 3)")
    ap.add_argument("--venture", default="general", help="Venture/client scope (e.g. general, client_acme)")
    ap.add_argument("--out-dir", default="", help="Target directory (default: ~/projects/<slug>-YYYYMMDD)")
    ap.add_argument("--force", action="store_true", help="Overwrite existing template files")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", args.slug):
        ap.error("slug must be 1-80 lowercase letters, digits, or hyphens")

    today = datetime.date.today().strftime("%Y%m%d")
    today_iso = datetime.date.today().isoformat()
    out_dir = (
        pathlib.Path(args.out_dir).expanduser().resolve()
        if args.out_dir
        else (pathlib.Path.home() / "projects" / f"{args.slug}-{today}").resolve()
    )
    topic = args.topic.strip() or args.slug.replace("-", " ").title()
    streams = STREAM_NAMES[: args.streams]

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "evidence").mkdir(exist_ok=True)

    # 1. Pre-reset per-stream ledgers
    merge_args = []
    for ns in streams:
        sdir = out_dir / "streams" / ns
        sdir.mkdir(parents=True, exist_ok=True)
        ledger_file = sdir / "ledger.json"
        if not ledger_file.exists() or args.force:
            ledger_file.write_text(json.dumps({"version": 1, "sources": []}, indent=2) + "\n", encoding="utf-8")
        _write_if_missing(
            sdir / "NOTES.md",
            f"# Stream {ns} Notes — {topic}\n\n"
            f"Ledger: `streams/{ns}/ledger.json`\n"
            f"Usage: `rgw read <url> --ledger streams/{ns}/ledger.json` or `rgw call <source> ... --ledger streams/{ns}/ledger.json`\n\n"
            f"## Findings\n\n",
            force=args.force,
        )
        merge_args.append(f"{ns}=streams/{ns}/ledger.json")

    # 2. BRIEF.md
    _write_if_missing(
        out_dir / "BRIEF.md",
        f"# Research Brief — {topic}\n\n"
        f"Date: {today_iso}\n"
        f"Venture Scope: `{args.venture}`\n\n"
        f"## 1. Prior Work & Own-Codebase Audit First\n"
        f"- Run `rgw recall {shlex.quote(topic)}` before spending external search calls.\n"
        f"- Record verified local facts, existing scripts, and constraints below before fanning out.\n\n"
        f"## 2. Decision Question\n"
        f"{topic}\n\n"
        f"## 3. Non-Goals & Guardrails\n"
        f"- Read-only external research only.\n"
        f"- Keep client/venture boundaries intact.\n",
        force=args.force,
    )

    # 3. RESEARCH-PROMPT.md
    stream_blocks = "\n".join(
        f"### Stream {ns}\n- Ledger: `streams/{ns}/ledger.json`\n- Scope: <assign concrete lane + primary sources>\n- Quote rule: attach verbatim quotes via `rgw-citations --ledger streams/{ns}/ledger.json quote <id> --text ...` (checked against the source's saved capture; add `--from <saved output>` only for `rgw call` results)\n"
        for ns in streams
    )
    _write_if_missing(
        out_dir / "RESEARCH-PROMPT.md",
        f"# Research Prompt — {topic}\n\n"
        f"Date: {today_iso} | Max streams: {len(streams)} (parent owns synthesis and PLAN.md)\n\n"
        f"## Retrieval Rules\n"
        f"- Use `rgw read <url> --ledger <stream_ledger>` and `rgw call web.docs_scan|github.issues_prs|... --ledger <stream_ledger>`.\n"
        f"- Prefer `primary_spec`, `primary_filing`, and `scholarly` tiers over `secondary_web`.\n"
        f"- Never cite a search snippet (`retrieved_body=false`) as a read page.\n\n"
        f"## Streams\n\n{stream_blocks}",
        force=args.force,
    )

    # 4. CHECKPOINT.md
    _write_if_missing(
        out_dir / "CHECKPOINT.md",
        f"# Checkpoint — {args.slug}\n\n"
        f"- Updated: {today_iso}\n"
        f"- State: initialized ({len(streams)} stream ledgers ready)\n"
        f"- Next step: run `rgw recall`, audit own codebase, execute streams {', '.join(streams)}, then run `./finalize.sh`\n"
        f"- Authority: read-only research; stop for explicit go before publishing, spending, or changing live systems\n",
        force=args.force,
    )

    # 5. SYNTHESIS.tokens.md starter
    _write_if_missing(
        out_dir / "SYNTHESIS.tokens.md",
        f"# Research Synthesis — {topic}\n\n"
        f"Date: {today_iso}\n\n"
        f"## Key Findings\n\n"
        f"<!-- Cite stream sources as {{A1}}, {{B1}} etc., one cited sentence per line. -->\n\n"
        f"## Sources\n",
        force=args.force,
    )

    # 6. PLAN.md with mandatory Build Contract
    _write_if_missing(
        out_dir / "PLAN.md",
        f"# Implementation Plan — {topic}\n\n"
        f"Date: {today_iso}\n\n"
        f"## Architecture & Waves\n\n"
        f"- Wave 1: ...\n\n"
        f"## Build Contract\n\n"
        f"### Verified Facts\n"
        f"- ...\n\n"
        f"### Explicit Evidence Gaps\n"
        f"- ...\n\n"
        f"### Tradeoffs & Rejected Options\n"
        f"- ...\n\n"
        f"### Acceptance Tests & Cost Model\n"
        f"- Tests: ...\n"
        f"- Ongoing cost: $0 / ...\n"
        f"- Rollback: ...\n",
        force=args.force,
    )

    # 7. finalize.sh (deterministic merge -> synthesis -> HTML review)
    finalize_path = out_dir / "finalize.sh"
    merge_line = " ".join(merge_args)
    finalize_content = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "DIR=\"$(cd \"$(dirname \"$0\")\" && pwd)\"\n"
        f"SCRIPTS={shlex.quote(str(SCRIPTS_DIR))}\n"
        "PY=\"${PYTHON_BIN:-python3}\"\n"
        "cd \"$DIR\"\n\n"
        f"\"$PY\" \"$SCRIPTS/merge_ledgers.py\" master.ledger.json master-idmap.json {merge_line}\n"
        "\"$PY\" \"$SCRIPTS/build_synthesis.py\" \"$DIR\" --tokens SYNTHESIS.tokens.md --out SYNTHESIS.md\n"
        f"\"$PY\" \"$SCRIPTS/build_review_html.py\" --out review.html --title {shlex.quote(topic + ' — Research Review')} --meta \"{today_iso}\" --doc \"synthesis|Synthesis|SYNTHESIS.md|cited.ledger.json\" --doc \"plan|Plan|PLAN.md|master.ledger.json\"\n"
        "echo \"Verified: $DIR/SYNTHESIS.md and $DIR/review.html\"\n"
    )
    if _write_if_missing(finalize_path, finalize_content, force=args.force):
        finalize_path.chmod(finalize_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    print(
        json.dumps(
            {
                "ok": True,
                "dir": str(out_dir),
                "streams": streams,
                "finalize": str(finalize_path),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
