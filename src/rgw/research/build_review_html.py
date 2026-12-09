#!/usr/bin/env python3
"""Build one self-contained HTML review page from cited markdown reports.

Usage:
  build_review_html.py --out review.html --title "Project research" \
      --doc "design|Synthesis|SYNTHESIS.md|cited.ledger.json" \
      --doc "s1|01 · Stream one|streams/01.md|streams/01.ledger.json" ...

Each --doc is key|sidebar title|markdown path|ledger path (key: lowercase,
no '-'). The markdown's '## Sources' block is dropped and rebuilt from the
ledger, so [n] must be ids in THAT ledger (each stream keeps its own numbering).

Page features: sidebar per document with h2/h3 TOC; hover a citation for title,
URL and first verbatim quote; click jumps to the source entry with all quotes;
'(judgment)' and '[unverified]' become badges; per-h2 review notes saved in
localStorage with Markdown export; print/PDF of all documents. Stdlib only, no
external assets. Exits 1 if any [n] is missing from its ledger.
"""
import argparse
import html
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

LIST_RE = re.compile(r"^(\s*)([-*]|\d+\.)\s+(.*)$")


def safe_href(value):
    value = html.unescape(str(value)).strip()
    if any(ord(c) < 32 for c in value):
        return "#"
    parsed = urlsplit(value)
    return html.escape(value, quote=True) if parsed.scheme.lower() in {"http", "https", "file"} or value.startswith("#") else "#"


def slug(s):
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:60] or "x"


class Inline:
    def __init__(self, doc, known_ids):
        self.doc, self.known, self.missing = doc, known_ids, set()

    def __call__(self, text):
        codes = []

        def keep(m):
            codes.append("<code>" + html.escape(m.group(1)) + "</code>")
            return f"\x00{len(codes) - 1}\x00"

        t = re.sub(r"`([^`]+)`", keep, text)
        t = html.escape(t, quote=False)
        t = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)",
                   lambda m: f'<a href="{safe_href(m.group(2))}" target="_blank" rel="noopener">{m.group(1)}</a>', t)

        def cite(m):
            n = int(m.group(1))
            if n not in self.known:
                self.missing.add(n)
                return m.group(0)
            return f'<a class="cite" href="#{self.doc}-src-{n}" data-doc="{self.doc}" data-id="{n}">{n}</a>'

        t = re.sub(r"\[(\d{1,3})\](?!\()", cite, t)
        t = t.replace("[unverified]", '<span class="unv">unverified</span>')
        t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
        t = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", t)
        t = t.replace("(judgment)", '<span class="judg">judgment</span>')
        return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], t)


def md_to_html(md, doc, inline):
    lines, out, toc, para, stack = md.split("\n"), [], [], [], []
    i, n = 0, len(lines)

    def flush_para():
        if para:
            out.append("<p>" + inline(" ".join(x.strip() for x in para)) + "</p>")
            para.clear()

    def close_lists():
        while stack:
            out.append(f"</li></{stack.pop()['tag']}>")

    def next_nonblank(j):
        while j < n and not lines[j].strip():
            j += 1
        return lines[j] if j < n else ""

    while i < n:
        line = lines[i]
        s = line.strip()
        if s.startswith("```"):
            flush_para(); close_lists()
            j, buf = i + 1, []
            while j < n and not lines[j].strip().startswith("```"):
                buf.append(lines[j]); j += 1
            out.append("<pre><code>" + html.escape("\n".join(buf)) + "</code></pre>")
            i = j + 1
            continue
        if not s:
            flush_para()
            if stack:
                nxt = next_nonblank(i + 1)
                if not (LIST_RE.match(nxt) or (nxt.startswith("  ") and nxt.strip())):
                    close_lists()
            i += 1
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if m and not line.startswith(" "):
            flush_para(); close_lists()
            lvl, text = len(m.group(1)), inline(m.group(2))
            hid = base = f"{doc}-{slug(m.group(2))}"
            k = 2
            while any(t[1] == hid for t in toc):
                hid = f"{base}-{k}"; k += 1
            if lvl == 1:
                out.append(f'<h1 id="{hid}">{text}</h1>')
            else:
                toc.append((lvl, hid, html.unescape(re.sub(r"<[^>]+>", "", text))))
                note = f'<button class="notebtn" data-key="{hid}">✎ note</button>' if lvl == 2 else ""
                out.append(f'<h{lvl} id="{hid}">{text}{note}</h{lvl}>')
                if lvl == 2:
                    out.append(f'<div class="notebox" id="note-{hid}" hidden><textarea data-key="{hid}" placeholder="Review note (saved in this browser)"></textarea></div>')
            i += 1
            continue
        if re.match(r"^-{3,}$", s) and not stack:
            flush_para(); out.append("<hr>"); i += 1
            continue
        if s.startswith("|") and not stack:
            flush_para()
            rows = []
            while i < n and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip()); i += 1

            def cells(r):
                r = r.strip()
                r = r[1:] if r.startswith("|") else r
                r = r[:-1] if r.endswith("|") else r
                return [c.strip() for c in r.split("|")]

            body = rows[2:] if len(rows) > 1 and re.match(r"^\|?\s*:?-{2,}", rows[1]) else rows[1:]
            t = ['<div class="tablewrap"><table><thead><tr>'] + [f"<th>{inline(c)}</th>" for c in cells(rows[0])]
            t.append("</tr></thead><tbody>")
            t += ["<tr>" + "".join(f"<td>{inline(c)}</td>" for c in cells(r)) + "</tr>" for r in body]
            out.append("".join(t) + "</tbody></table></div>")
            continue
        if s.startswith(">") and not stack:
            flush_para()
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(lines[i].strip()[1:].strip()); i += 1
            out.append("<blockquote>" + inline(" ".join(buf)) + "</blockquote>")
            continue
        lm = LIST_RE.match(line)
        if lm:
            flush_para()
            indent = len(lm.group(1).replace("\t", "    "))
            tag = "ol" if lm.group(2)[0].isdigit() else "ul"
            text = re.sub(r"^\[ \]\s*", "☐ ", lm.group(3))
            text = re.sub(r"^\[x\]\s*", "☑ ", text, flags=re.I)
            while stack and indent < stack[-1]["indent"]:
                out.append(f"</li></{stack.pop()['tag']}>")
            if stack and indent == stack[-1]["indent"]:
                if stack[-1]["tag"] != tag:
                    out.append(f"</li></{stack.pop()['tag']}>")
                else:
                    out.append("</li>")
            if not stack or indent > stack[-1]["indent"]:
                start = ""
                if tag == "ol" and int(lm.group(2)[:-1]) != 1:
                    start = f' start="{int(lm.group(2)[:-1])}"'
                out.append(f"<{tag}{start}>")
                stack.append({"indent": indent, "tag": tag})
            out.append("<li>" + inline(text))
            i += 1
            continue
        if stack:  # continuation of the current list item
            if s.startswith(">"):
                out.append('<span class="liquote">' + inline(s[1:].strip()) + "</span>")
            else:
                out.append(" " + inline(s))
            i += 1
            continue
        para.append(line)
        i += 1
    flush_para(); close_lists()
    return "\n".join(out), toc


def load_doc(key, title, md_path, ledger_path):
    md = Path(md_path).read_text()
    body = re.split(r"^## Sources\s*$", md, maxsplit=1, flags=re.M)[0]
    by_id = {s["id"]: s for s in json.loads(Path(ledger_path).read_text())["sources"]}
    inline = Inline(key, set(by_id))
    content, toc = md_to_html(body, key, inline)
    cited = sorted({int(x) for x in re.findall(r"\[(\d{1,3})\](?!\()", body) if int(x) in by_id})
    src, pop = [f'<h2 id="{key}-sources">Sources ({len(cited)} cited)</h2><ol class="sources">'], {}
    for sid in cited:
        s = by_id[sid]
        quotes = s.get("quotes", [])
        pop[sid] = {"t": s.get("title", ""), "u": s["url"], "q": quotes[0]["text"][:400] if quotes else ""}
        qh = "".join(f"<blockquote>{html.escape(q['text'])}</blockquote>" for q in quotes)
        src.append(f'<li id="{key}-src-{sid}" value="{sid}"><span class="sid">[{sid}]</span> '
                   f'<a href="{safe_href(s["url"])}" target="_blank" rel="noopener">{html.escape(s.get("title") or s["url"])}</a>'
                   f'<div class="url">{html.escape(s["url"])} · accessed {html.escape(s.get("accessed", "?"))}</div>'
                   f'<details><summary>{len(quotes)} verbatim evidence quote(s)</summary>{qh}</details></li>')
    src.append("</ol>")
    toc.append((2, f"{key}-sources", f"Sources ({len(cited)})"))
    return {"key": key, "title": title, "md": md_path, "html": content + "\n".join(src), "toc": toc,
            "pop": pop, "missing": sorted(inline.missing), "cited": len(cited), "words": len(body.split())}


CSS = r"""
:root{--bg:#fbfaf7;--fg:#1d1d1f;--mut:#6b6b70;--line:#e4e1da;--acc:#2a5bd7;--side:#f2efe8;--judg:#8a5a00;--judgbg:#fff3d6}
*{box-sizing:border-box}html{scroll-padding-top:16px}
body{margin:0;font:16px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Helvetica,Arial,sans-serif;color:var(--fg);background:var(--bg)}
#side{position:fixed;top:0;left:0;bottom:0;width:300px;overflow:auto;background:var(--side);border-right:1px solid var(--line);padding:18px 14px 40px;font-size:13.5px}
#side h1{font-size:15px;margin:0 0 4px}#side .meta{color:var(--mut);font-size:12px;margin-bottom:14px}
#side .doc{display:block;padding:7px 9px;border-radius:7px;color:var(--fg);text-decoration:none;font-weight:600;margin-top:4px}
#side .doc.active{background:#fff;box-shadow:0 0 0 1px var(--line)}
#side .toc{margin:2px 0 8px 8px;display:none}#side .doc.active+.toc{display:block}
#side .toc a{display:block;color:var(--mut);text-decoration:none;padding:2px 6px;border-left:2px solid transparent;line-height:1.35;margin:2px 0}
#side .toc a.h3{padding-left:18px;font-size:12.5px}#side .toc a:hover{color:var(--fg);border-left-color:var(--acc)}
#side .tools{margin-top:18px;border-top:1px solid var(--line);padding-top:12px}
#side button,.notebtn{font:inherit;font-size:12.5px;border:1px solid var(--line);background:#fff;border-radius:6px;padding:4px 9px;cursor:pointer}
#side button{display:block;width:100%;margin:5px 0;text-align:left}
#main{margin-left:300px;padding:28px 48px 120px;max-width:1040px;overflow-wrap:anywhere}
.dochead code{overflow-wrap:anywhere}#mobiletoc{display:none}
.tablewrap:focus-visible,a:focus-visible,button:focus-visible,summary:focus-visible,textarea:focus-visible{outline:3px solid #255ab0;outline-offset:3px}
section.docsec{display:none}section.docsec.active{display:block}
.dochead{border:1px solid var(--line);background:#fff;border-radius:10px;padding:12px 16px;margin:0 0 22px;font-size:13.5px;color:var(--mut)}.dochead b{color:var(--fg)}
h1{font-size:28px;line-height:1.25;margin:.2em 0 .6em}h2{font-size:22px;margin:2em 0 .5em;padding-top:.4em;border-top:1px solid var(--line)}
h3{font-size:18px;margin:1.6em 0 .4em}h4{font-size:16px}
p,li{max-width:78ch}li{margin:.25em 0}
code{font:13px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;background:#efece5;padding:1px 5px;border-radius:4px}
pre{background:#1f2328;color:#e6edf3;padding:14px 16px;border-radius:9px;overflow:auto;font-size:12.5px;line-height:1.45}pre code{background:none;color:inherit;padding:0}
.tablewrap{overflow:auto;margin:1em 0}table{border-collapse:collapse;font-size:14px;min-width:60%}
th,td{border:1px solid var(--line);padding:6px 9px;vertical-align:top;text-align:left}th{background:#f2efe8}tr:nth-child(even) td{background:#fdfcf9}
blockquote{margin:.6em 0;padding:6px 12px;border-left:3px solid #c9c3b6;color:#3d3d40;background:#f6f4ef;border-radius:0 6px 6px 0;font-size:14px}
.liquote{display:block;margin:.3em 0;padding:4px 10px;border-left:3px solid #c9c3b6;color:#3d3d40;font-size:14px}
a{color:var(--acc)}a.cite{font-size:11px;vertical-align:super;text-decoration:none;background:#e8eefc;border-radius:4px;padding:0 4px;margin:0 1px;font-weight:600}
a.cite:hover{background:var(--acc);color:#fff}
.judg{font-size:11px;background:var(--judgbg);color:var(--judg);border-radius:4px;padding:0 5px;font-weight:600}
.unv{font-size:11px;background:#fde2e2;color:#9a1c1c;border-radius:4px;padding:0 5px;font-weight:600}
hr{border:0;border-top:1px solid var(--line);margin:2em 0}hr+h2{border-top:0;margin-top:0}
ol.sources{padding-left:0;list-style:none}ol.sources li{margin:10px 0;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:#fff;max-width:none}
ol.sources li:target{box-shadow:0 0 0 2px var(--acc)}.sid{font-weight:700;color:var(--mut);margin-right:4px}
.url{font-size:12px;color:var(--mut);word-break:break-all}details summary{cursor:pointer;font-size:12.5px;color:var(--mut);margin-top:4px}
.notebtn{margin-left:10px;vertical-align:middle;color:var(--mut)}.notebtn.has{background:var(--judgbg);color:var(--judg);border-color:#efd9a6}
.notebox textarea{width:100%;min-height:90px;font:14px/1.45 inherit;padding:8px 10px;border:1px solid #efd9a6;background:#fffaf0;border-radius:8px}
#pop{position:fixed;z-index:9;max-width:min(440px,calc(100vw - 16px));background:#fff;border:1px solid var(--line);box-shadow:0 8px 28px rgba(0,0,0,.14);border-radius:9px;padding:10px 12px;font-size:13px;line-height:1.45;display:none}
#pop .t{font-weight:600;margin-bottom:3px}#pop .u{color:var(--mut);font-size:11.5px;word-break:break-all;margin-bottom:6px}#pop .q{border-left:3px solid #c9c3b6;padding-left:8px;color:#3d3d40}
.legend{font-size:12px;color:var(--mut);margin-top:10px;line-height:1.5}
@media(max-width:760px){#side{position:static;width:auto;bottom:auto;border-right:0;padding:18px 16px}#side .toc{display:none!important}#mobiletoc{display:block;margin:8px 0}#mobiletoc summary,#mobiletoc a{min-height:44px;display:flex;align-items:center}#mobiletoc summary{padding:10px 0;cursor:pointer;font-weight:600;color:var(--fg);font-size:14px}#mobiletoc a{padding:8px 0;color:var(--acc);text-decoration:none}#pop{left:8px!important;right:8px!important;width:auto!important}#main{margin-left:0;padding:18px 16px 80px;max-width:100%}#side .tools button,.notebtn{min-height:44px}#side .legend{font-size:13px}#main table{width:100%;min-width:0}#main table,#main tbody,#main tr,#main td{display:block}#main thead{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0,0,0,0)}#main tr{margin-bottom:16px;border:1px solid var(--line);border-radius:6px}#main td{border:0;border-bottom:1px solid var(--line);padding:10px}#main td:before{content:attr(data-label);display:block;font-weight:700;color:var(--mut);font-size:12px;margin-bottom:3px}#main td:last-child{border-bottom:0}#main pre{max-width:100%;overflow:auto}.dochead{font-size:12px}}
@media print{#side,#mobiletoc,.notebtn,.notebox,#pop{display:none!important}.tablewrap{overflow:visible}#main{margin:0;padding:0;max-width:none}section.docsec{display:block!important;page-break-before:always}}
"""

JS = r"""
const SRC = JSON.parse(document.getElementById('srcdata').textContent);
const STORE = document.body.dataset.store;
let notes = {}; try { notes = JSON.parse(localStorage.getItem(STORE) || '{}'); } catch(e) {}
const FIRST = document.querySelector('section.docsec').id.slice(4);
function show(doc, anchor){
  document.querySelectorAll('section.docsec').forEach(s => s.classList.toggle('active', s.id === 'doc-' + doc));
  document.querySelectorAll('#side .doc').forEach(a => a.classList.toggle('active', a.dataset.doc === doc));
  if (anchor) { const el = document.getElementById(anchor); if (el) { el.scrollIntoView(); return; } }
  window.scrollTo(0, 0);
}
function route(){
  const h = decodeURIComponent(location.hash.slice(1));
  if (!h) return show(FIRST);
  const doc = h.split('-')[0];
  if (document.getElementById('doc-' + doc)) show(doc, h === doc ? null : h); else show(FIRST);
}
window.addEventListener('hashchange', route);
document.querySelectorAll('#side .doc').forEach(a => a.addEventListener('click', e => { e.preventDefault(); location.hash = a.dataset.doc; }));
const pop = document.getElementById('pop');
document.addEventListener('mouseover', e => {
  const a = e.target.closest('a.cite'); if (!a) return;
  const s = (SRC[a.dataset.doc] || {})[a.dataset.id]; if (!s) return;
  pop.innerHTML = '';
  const t = document.createElement('div'); t.className = 't'; t.textContent = '[' + a.dataset.id + '] ' + s.t;
  const u = document.createElement('div'); u.className = 'u'; u.textContent = s.u;
  pop.append(t, u);
  if (s.q) { const q = document.createElement('div'); q.className = 'q'; q.textContent = '\u201c' + s.q + '\u201d'; pop.append(q); }
  const r = a.getBoundingClientRect(); pop.style.display = 'block';
  const w = pop.offsetWidth, h = pop.offsetHeight;
  pop.style.left = Math.max(8, Math.min(window.innerWidth - w - 8, r.left - 20)) + 'px';
  pop.style.top = (r.bottom + h + 12 < window.innerHeight ? r.bottom + 6 : r.top - h - 6) + 'px';
});
document.addEventListener('mouseout', e => { if (e.target.closest('a.cite')) pop.style.display = 'none'; });
function refreshNoteButtons(){
  let c = 0;
  document.querySelectorAll('.notebtn').forEach(b => { const has = !!(notes[b.dataset.key] || '').trim(); b.classList.toggle('has', has); b.textContent = has ? '\u270e note \u25cf' : '\u270e note'; if (has) c++; });
  document.getElementById('notecount').textContent = c ? c + ' section note(s) saved in this browser' : 'No notes yet';
}
document.querySelectorAll('.notebtn').forEach(b => b.addEventListener('click', () => {
  const box = document.getElementById('note-' + b.dataset.key); box.hidden = !box.hidden; if (!box.hidden) box.querySelector('textarea').focus();
}));
document.querySelectorAll('.notebox textarea').forEach(t => {
  t.value = notes[t.dataset.key] || ''; if (t.value.trim()) t.parentElement.hidden = false;
  t.addEventListener('input', () => { notes[t.dataset.key] = t.value; localStorage.setItem(STORE, JSON.stringify(notes)); refreshNoteButtons(); });
});
document.getElementById('exportnotes').addEventListener('click', () => {
  const lines = ['# Review notes \u2014 ' + document.title, '', 'Exported ' + new Date().toISOString(), ''];
  document.querySelectorAll('section.docsec').forEach(sec => {
    let wrote = false;
    sec.querySelectorAll('h2[id]').forEach(h => {
      const v = (notes[h.id] || '').trim(); if (!v) return;
      if (!wrote) { lines.push('## ' + sec.dataset.title, ''); wrote = true; }
      const head = h.cloneNode(true); head.querySelectorAll('button').forEach(b => b.remove());
      lines.push('### ' + head.textContent.trim(), '', v, '');
    });
  });
  const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob([lines.join('\n')], {type: 'text/markdown'}));
  a.download = 'review-notes.md'; a.click();
});
document.getElementById('printall').addEventListener('click', () => window.print());
(() => {
  const side = document.querySelector('#side');
  const rebuildMobileToc = () => {
    const old = document.getElementById('mobiletoc'); if (old) old.remove();
    const activeDoc = side ? side.querySelector('.doc.active') : null;
    const tocEl = activeDoc ? activeDoc.nextElementSibling : null;
    const links = tocEl && tocEl.classList.contains('toc') ? [...tocEl.querySelectorAll('a.h2')] : [];
    if (!side || !links.length) return;
    const details = document.createElement('details'); details.id = 'mobiletoc';
    const summary = document.createElement('summary'); summary.textContent = 'Jump to a section';
    const nav = document.createElement('nav'); nav.setAttribute('aria-label', 'Section navigation');
    details.append(summary, nav);
    links.forEach(a => { const copy = a.cloneNode(true); copy.removeAttribute('id'); nav.append(copy); });
    const tools = side.querySelector('.tools');
    if (tools) tools.before(details); else side.append(details);
    details.addEventListener('click', e => {
      const a = e.target.closest('a'); if (!a) return;
      const id = decodeURIComponent(a.hash.slice(1));
      details.open = false;
      requestAnimationFrame(() => document.getElementById(id)?.scrollIntoView());
    });
  };
  const origShow = show;
  show = function(doc, anchor) { origShow(doc, anchor); rebuildMobileToc(); };
  const wrappers = [...document.querySelectorAll('.tablewrap')];
  wrappers.forEach((w, i) => {
    const headings = [...document.querySelectorAll('h2,h3,h4')].filter(h => h.compareDocumentPosition(w) & Node.DOCUMENT_POSITION_FOLLOWING);
    const label = headings.length ? headings[headings.length - 1].textContent.trim() : 'Table ' + (i + 1);
    w.setAttribute('role', 'region'); w.setAttribute('aria-label', label);
    const table = w.querySelector('table'); if (!table) return;
    table.setAttribute('role', 'table'); table.setAttribute('aria-label', label);
    table.querySelectorAll('thead,tbody').forEach(g => g.setAttribute('role', 'rowgroup'));
    const headers = [...table.querySelectorAll('thead th')];
    headers.forEach((th, j) => { th.id = 'review-table-' + i + '-col-' + j; th.setAttribute('role', 'columnheader'); th.scope = 'col'; });
    table.querySelectorAll('tr').forEach(tr => tr.setAttribute('role', 'row'));
    table.querySelectorAll('tbody tr').forEach(tr => [...tr.cells].forEach((td, j) => {
      td.setAttribute('role', 'cell');
      if (td.colSpan === 1 && headers[j]) { td.dataset.label = headers[j].textContent.trim(); td.setAttribute('headers', headers[j].id); }
    }));
  });
  const setTabStops = () => wrappers.forEach(w => { if (w.scrollWidth > w.clientWidth + 1) w.tabIndex = 0; else w.removeAttribute('tabindex'); });
  setTabStops(); window.addEventListener('resize', setTabStops);
  document.querySelectorAll('.notebox textarea').forEach(t => {
    const h = document.getElementById(t.dataset.key || '');
    t.setAttribute('aria-label', 'Notes for ' + (h ? h.childNodes[0].textContent.trim() : 'this section'));
  });
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && pop) pop.style.display = 'none'; });
})();
refreshNoteButtons(); route();
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--meta", default="review copy")
    ap.add_argument("--doc", action="append", required=True, help="key|title|markdown|ledger")
    a = ap.parse_args()
    docs = [load_doc(*d.split("|", 3)) for d in a.doc]
    side = [f"<h1>{html.escape(a.title)}</h1>", f'<div class="meta">{html.escape(a.meta)}</div>']
    for d in docs:
        side.append(f'<a class="doc" href="#{d["key"]}" data-doc="{d["key"]}">{html.escape(d["title"])}</a><div class="toc">')
        side += [f'<a class="h{l}" href="#{h}">{html.escape(t)}</a>' for l, h, t in d["toc"] if l <= 3]
        side.append("</div>")
    side.append('<div class="tools"><div id="notecount" class="legend"></div>'
                '<button id="exportnotes">⬇ Export my notes (.md)</button><button id="printall">⎙ Print / save all as PDF</button>'
                '<div class="legend">Hover a citation for the source and verbatim quote; click to jump to the source list.<br>'
                '<span class="judg">judgment</span> = recommendation, not a sourced fact. Each document keeps its own source numbering.</div></div>')
    secs = [f'<section class="docsec" id="doc-{d["key"]}" data-title="{html.escape(d["title"])}">'
            f'<div class="dochead"><b>{html.escape(d["title"])}</b> · {d["words"]:,} words · {d["cited"]} cited sources · <code>{html.escape(d["md"])}</code></div>'
            f'{d["html"]}</section>' for d in docs]
    data = json.dumps({d["key"]: d["pop"] for d in docs}, ensure_ascii=False).replace("</", "<\\/")
    store = "review-notes-" + slug(a.title)
    page = ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            '<meta name=viewport content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex,nofollow">'
            f"<title>{html.escape(a.title)}</title><style>{CSS}</style></head><body data-store=\"{store}\">"
            f'<nav id="side">{"".join(side)}</nav><main id="main">{"".join(secs)}</main><div id="pop"></div>'
            f'<script type="application/json" id="srcdata">{data}</script><script>{JS}</script></body></html>')
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(page)
    print(f"wrote {a.out} ({len(page):,} bytes)")
    for d in docs:
        print(f"  {d['key']}: {d['words']:,} words, {d['cited']} sources")
    bad = [(d["key"], d["missing"]) for d in docs if d["missing"]]
    if bad:
        print("UNRESOLVED CITATION IDS:", bad)
        sys.exit(1)


if __name__ == "__main__":
    main()
