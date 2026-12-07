"""Offline onboarding. Example evidence is explicitly synthetic, never fetched."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys


def doctor() -> dict:
    from rgw.adapters.search_providers import load_env_key
    from rgw.core.router import SOURCES
    checks = []
    try:
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE VIRTUAL TABLE probe USING fts5(text)')
        checks.append({'name': 'sqlite_fts5', 'status': 'ok', 'hint': 'Local recall is available.'})
    except sqlite3.Error:
        checks.append({'name': 'sqlite_fts5', 'status': 'fail', 'hint': 'Install Python with SQLite FTS5 support.'})
    configured = any(load_env_key(k) for k in ('EXA_API_KEY', 'SERPER_API_KEY', 'BRAVE_API_KEY', 'SEARXNG_URL')) or bool(os.getenv('RGW_SEARXNG_SSH_HOST'))
    checks.append({'name': 'web_search', 'status': 'ok' if configured else 'warn', 'hint': 'Configuration detected; connectivity not tested.' if configured else 'Set SEARXNG_URL or a search-provider key. Direct page reading and the example need no key.'})
    checks.append({'name': 'recall_policy', 'status': 'ok' if os.getenv('RGW_RECALL_POLICY') else 'warn', 'hint': 'Map project folders in RGW_RECALL_POLICY before recall; unmapped files are excluded by default.'})
    return {'ok': all(c['status'] != 'fail' for c in checks), 'checks': checks, 'sources': len(SOURCES), 'network_checked': False}


def quickstart(out: Path) -> dict:
    from rgw.research import init_research_run
    out = out.expanduser().resolve()
    if out.exists() and any(out.iterdir()):
        raise ValueError('Output directory is not empty. Choose a new --out directory.')
    with contextlib.redirect_stdout(io.StringIO()):
        init_research_run.main(['example', '--topic', 'Synthetic research example', '--streams', '1', '--out-dir', str(out)])
    scripts = Path(init_research_run.__file__).parent
    evidence = out / 'evidence' / 'synthetic.txt'
    evidence.write_text('Synthetic example: this imaginary service stores its cache in SQLite.\n', encoding='utf-8')
    ledger = out / 'streams' / 'A' / 'ledger.json'
    commands = [
        ['sources.py', '--ledger', str(ledger), 'add', evidence.as_uri(), '--title', 'Synthetic example (not external evidence)'],
        ['sources.py', '--ledger', str(ledger), 'quote', '1', '--text', evidence.read_text().strip(), '--from', str(evidence)],
    ]
    (out / 'SYNTHESIS.tokens.md').write_text('# Synthetic research example\n\nSynthetic example: this imaginary service stores its cache in SQLite.{A1}\n\n## Sources\n', encoding='utf-8')
    (out / 'PLAN.md').write_text('# Example plan\n\nThis is synthetic demonstration data, not a recommendation.\n\n## Build Contract\n\n### Verified Facts\nThe quote matches the bundled synthetic source; no external fact was verified.\n\n### Explicit Evidence Gaps\nReal requirements and production constraints have not been researched.\n\n### Tradeoffs & Rejected Options\nNo technology comparison has been performed.\n\n### Acceptance Tests & Cost Model\nThe citation checker must pass and the HTML review must exist. The demo uses no network or API credits. Rollback: remove only this generated example directory.\n', encoding='utf-8')
    commands += [
        ['merge_ledgers.py', str(out / 'master.ledger.json'), str(out / 'master-idmap.json'), f'A={ledger}'],
        ['build_synthesis.py', str(out)],
        ['build_review_html.py', '--out', str(out / 'review.html'), '--title', 'Synthetic research example', '--doc', f'synthesis|Synthesis|{out / "SYNTHESIS.md"}|{out / "cited.ledger.json"}', '--doc', f'plan|Plan|{out / "PLAN.md"}|{out / "cited.ledger.json"}'],
    ]
    for script, *args in commands:
        proc = subprocess.run([sys.executable, str(scripts / script), *args], capture_output=True, text=True, timeout=30)
        if proc.returncode:
            raise RuntimeError(f'{script} failed: {proc.stdout}\n{proc.stderr}')
    return {'ok': True, 'synthetic': True, 'network_used': False, 'review': str(out / 'review.html'), 'synthesis': str(out / 'SYNTHESIS.md'), 'next_steps': ['Open the review HTML in a browser.', 'Run rgw-init for your own question.', 'Use rgw read URL --ledger PATH to collect real evidence.']}
