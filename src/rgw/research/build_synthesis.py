#!/usr/bin/env python3
"""Build a cited synthesis from a stream-token draft and verify it.

Usage (Hermes Python 3.10+):
  python build_synthesis.py <research_dir> [--tokens SYNTHESIS.tokens.md] [--out SYNTHESIS.md]

Expects in <research_dir>: master.ledger.json and master-idmap.json from
merge_ledgers.py, and a draft citing stream tokens such as {A16}{D5}.
Steps:
  1. Assert every token exists in the id map.
  2. Convert each contiguous token run to parent ids, deduplicated within the run.
  3. Put each cited sentence on its own source line (outside tables), because
     verify splits sentences only on [.!?] + whitespace, so "a.[1] B.[2][3]"
     on one line counts as one over-cited sentence.
  4. Write a cited-only ledger (original ids and quotes) to cited.ledger.json.
  5. render --replace-in, then verify --strict --evidence. Exit code = verify's.
Edit the tokens file and rerun; never hand-edit the generated output.
"""
import argparse, glob, json, os, re, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = r"\{([A-Z]\d+)\}"
RUN = r"(?<!\{)(?:\{[A-Z]\d+\})+(?!\})"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--tokens", default="SYNTHESIS.tokens.md")
    ap.add_argument("--out", default="SYNTHESIS.md")
    a = ap.parse_args()
    d = a.dir
    j = lambda p: os.path.join(d, p)
    text = open(j(a.tokens)).read()
    idmap = json.load(open(j("master-idmap.json")))
    missing = sorted({t for t in re.findall(TOKEN, text) if t not in idmap})
    if missing:
        sys.exit(f"unknown tokens: {missing}")

    def conv(mo):
        ids = []
        for t in re.findall(TOKEN, mo.group(0)):
            if idmap[t] not in ids:
                ids.append(idmap[t])
        return "".join(f"[{i}]" for i in ids)

    out = re.sub(RUN, conv, text)
    lines = []
    for ln in out.split("\n"):
        if ln.lstrip().startswith("|"):
            lines.append(ln)
            continue
        ind = "  " if re.match(r"\s*(- |\d+\. )", ln) else ""
        lines.append(re.sub(r"((?:\[\d+\])+)[ ]+(?=[A-Z\"0-9$*])",
                            lambda m: m.group(1) + "\n" + ind, ln))
    out = "\n".join(lines).split("\n## Sources")[0].rstrip() + "\n\n## Sources\n"
    open(j(a.out), "w").write(out)

    led = json.load(open(j("master.ledger.json")))
    cited = {int(x) for x in re.findall(r"\[(\d+)\]", out)}
    led2 = dict(led)
    led2["sources"] = [s for s in led["sources"] if s["id"] in cited]
    json.dump(led2, open(j("cited.ledger.json"), "w"), indent=1)

    S = os.path.join(HERE, "sources.py")
    py = sys.executable
    subprocess.run([py, S, "--ledger", j("cited.ledger.json"), "render", "--replace-in", j(a.out)],
                   check=True, capture_output=True)
    r = subprocess.run([py, S, "--ledger", j("cited.ledger.json"), "verify", j(a.out),
                        "--strict", "--evidence"], capture_output=True, text=True)
    print(r.stdout + r.stderr)
    print(f"cited sources: {len(cited)} of {len(led['sources'])} in master")
    sys.exit(r.returncode)


if __name__ == "__main__":
    main()
