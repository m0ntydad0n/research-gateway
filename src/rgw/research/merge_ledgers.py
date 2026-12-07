#!/usr/bin/env python3
"""Merge per-stream citation ledgers into one parent ledger.

Usage:
  merge_ledgers.py OUT_LEDGER OUT_IDMAP NS=path/to/stream.ledger.json [NS=...]

Sources are deduplicated by normalized URL (scheme/host lowercased, leading
'www.' and trailing '/' dropped, fragment removed). Evidence quotes are unioned.
Parent ids are assigned in input order. OUT_IDMAP maps '<NS><child id>' (e.g.
'A15') to the parent id, so stream findings can be re-cited in a synthesis.
Stdlib only; the output loads with sources.py --ledger OUT_LEDGER.
"""
import json
import sys
from urllib.parse import urlsplit, urlunsplit


def norm(u):
    p = urlsplit(u.strip())
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return urlunsplit((p.scheme.lower(), host, p.path.rstrip("/"), p.query, ""))


def main(argv):
    if len(argv) < 4 or any("=" not in a for a in argv[3:]):
        sys.exit(__doc__)
    out_ledger, out_map, pairs = argv[1], argv[2], [a.split("=", 1) for a in argv[3:]]
    parent, by_url, idmap, version = [], {}, {}, None
    for ns, path in pairs:
        data = json.load(open(path))
        version = version or data.get("version")
        for s in data["sources"]:
            key = norm(s["url"])
            if key not in by_url:
                entry = dict(s, id=len(parent) + 1, quotes=list(s.get("quotes", [])))
                parent.append(entry)
                by_url[key] = entry
            else:
                have = {q["text"] for q in by_url[key]["quotes"]}
                by_url[key]["quotes"] += [q for q in s.get("quotes", []) if q["text"] not in have]
            idmap[f"{ns}{s['id']}"] = by_url[key]["id"]
    json.dump({"version": version or 1, "sources": parent}, open(out_ledger, "w"), indent=1)
    json.dump(idmap, open(out_map, "w"), indent=1)
    print(f"{len(idmap)} child refs -> {len(parent)} unique sources")


if __name__ == "__main__":
    main(sys.argv)
