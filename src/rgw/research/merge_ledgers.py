#!/usr/bin/env python3
"""Merge per-stream citation ledgers into one parent ledger.

Usage:
  merge_ledgers.py OUT_LEDGER OUT_IDMAP NS=path/to/stream.ledger.json [NS=...]

Sources use the same conservative URL identity as registration (trailing slash
and fragment removed; distinct hosts stay distinct). Evidence quotes are unioned.
Parent ids are assigned in input order. OUT_IDMAP maps '<NS><child id>' (e.g.
'A15') to the parent id, so stream findings can be re-cited in a synthesis.
Stdlib only; the output loads with sources.py --ledger OUT_LEDGER.
"""
import json
import sys
from pathlib import Path
if __package__:
    from .sources import normalize_url
else:
    from sources import normalize_url


def norm(u):
    return normalize_url(u)


def main(argv):
    if len(argv) < 4 or any("=" not in a for a in argv[3:]):
        sys.exit(__doc__)
    out_ledger, out_map, pairs = argv[1], argv[2], [a.split("=", 1) for a in argv[3:]]
    parent, by_url, idmap, version = [], {}, {}, None
    for ns, path in pairs:
        data = json.loads(Path(path).read_text())
        version = version or data.get("version")
        for s in data["sources"]:
            key = norm(s["url"])
            if key not in by_url:
                entry = dict(s, id=len(parent) + 1, quotes=list(s.get("quotes", [])))
                parent.append(entry)
                by_url[key] = entry
            else:
                entry = by_url[key]
                # Any snippet-only sighting keeps the marker until some stream read the body.
                if s.get("snippet_only") and not entry.get("retrieved_body"):
                    entry["snippet_only"] = True
                if s.get("retrieved_body"):
                    entry.pop("snippet_only", None)
                # Keep the first body capture; never mix artifact/hash from different captures.
                if s.get("retrieved_body") and not entry.get("retrieved_body"):
                    entry["retrieved_body"] = True
                    for field in ("artifact_path", "content_hash"):
                        entry.pop(field, None)
                        if field in s:
                            entry[field] = s[field]
                have = {q["text"] for q in by_url[key]["quotes"]}
                by_url[key]["quotes"] += [q for q in s.get("quotes", []) if q["text"] not in have]
            idmap[f"{ns}{s['id']}"] = by_url[key]["id"]
    Path(out_ledger).write_text(json.dumps({"version": version or 1, "sources": parent}, indent=1))
    Path(out_map).write_text(json.dumps(idmap, indent=1))
    print(f"{len(idmap)} child refs -> {len(parent)} unique sources")


if __name__ == "__main__":
    main(sys.argv)
