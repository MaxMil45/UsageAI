"""The coach as one self-contained web page, with a box that grades a request as you type.

No network, no outside files. The page's checker uses the same patterns as `check`.
"""

from __future__ import annotations

import html
import json
from typing import Any

from . import check

_CSS = """
:root{color-scheme:light dark}
*{box-sizing:border-box}
body{margin:0;background:var(--background,light-dark(#fbfaf7,#121316));color:var(--foreground,light-dark(#1b1c1f,#eceae6));
  font:15px/1.5 var(--font-sans,system-ui,Segoe UI,sans-serif)}
main{max-width:760px;margin:0 auto;padding:8px 4px 32px}
h1{font-size:26px;margin:8px 0 2px;letter-spacing:-.01em}
h2{font-size:18px;margin:34px 0 10px}
p{margin:6px 0}
.dim{opacity:.68;font-size:13px}
.box{background:var(--card,light-dark(#fff,#1b1d22));border:1px solid var(--border,light-dark(#e4e1da,#2c2f36));
  border-radius:var(--radius,12px);padding:16px;margin:10px 0}
.row{display:flex;gap:16px;flex-wrap:wrap;align-items:center}
.row>*{flex:1 1 220px;min-width:0}
.ring{width:132px;height:132px;border-radius:50%;margin:0 auto;display:grid;place-items:center;
  background:conic-gradient(var(--ok) calc(var(--p)*1%),var(--track) 0)}
.ring b{width:104px;height:104px;border-radius:50%;display:grid;place-items:center;font-size:30px;
  background:var(--card,light-dark(#fff,#1b1d22))}
body{--ok:var(--success,#2e9e6b);--bad:var(--warning,#d9822b);--track:light-dark(#e9e6df,#2c2f36)}
.weeks{display:flex;gap:8px;align-items:flex-end;height:120px}
.weeks div{flex:1;text-align:center;font-size:12px}
.weeks i{display:block;background:var(--ok);border-radius:6px 6px 0 0;min-height:3px}
.weeks .few i{opacity:.35}
.bar{display:flex;height:26px;border-radius:8px;overflow:hidden;background:var(--track)}
.key{display:flex;flex-wrap:wrap;gap:6px 18px;margin-top:10px;font-size:13px}
.key span::before{content:"";display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;background:var(--c)}
.share{height:8px;border-radius:4px;background:var(--track);overflow:hidden;margin:4px 0}
.share i{display:block;height:100%;background:var(--bad)}
.stop{font-weight:600}
.say{border-left:3px solid var(--ok);padding:2px 0 2px 10px;margin:8px 0}
.tag{display:inline-block;border-radius:99px;padding:1px 10px;font-size:12px;border:1px solid var(--bad);color:var(--bad);margin-right:6px}
.tag.good{border-color:var(--ok);color:var(--ok)}
q{font-style:italic;overflow-wrap:anywhere}
textarea,input{width:100%;font:inherit;color:inherit;background:transparent;border-radius:8px;padding:10px;
  border:1px solid var(--border,light-dark(#d8d4cc,#3a3e47))}
textarea{min-height:90px;resize:vertical}
label{display:block;font-size:13px;margin:10px 0 4px;opacity:.8}
button{font:inherit;cursor:pointer;border-radius:8px;border:0;padding:8px 16px;background:var(--ok);color:#fff}
ul.checks{list-style:none;padding:0;margin:10px 0 0}
ul.checks li{margin:5px 0}
ul.checks li::before{content:"\\2713";color:var(--ok);font-weight:700;margin-right:8px}
ul.checks li.miss::before{content:"\\2717";color:var(--bad)}
pre{white-space:pre-wrap;overflow-wrap:anywhere;margin:8px 0;font:13px/1.5 var(--font-mono,ui-monospace,Consolas,monospace)}
"""

_JS = r"""
const P = __PATTERNS__;
const re = (name, extra='') => new RegExp(P[name].source, (P[name].i ? 'i' : '') + extra);
const all = (name, text) => [...text.matchAll(re(name, 'g'))].map(m => m[0].toLowerCase());
const isQuestion = t => {
  t = t.trim();
  if (!t.includes('?')) return false;
  const edit = s => re('edit').test(s), starts = re('question').test(t);
  if (/\?["']?$/.test(t)) {
    const lines = t.split('\n').map(s => s.trim()).filter(Boolean);
    if (starts && lines.filter(l => re('item').test(l)).length < 2) return true;
    if (lines.length <= 3 && !edit(t.split('?')[0])) return true;
  }
  const after = t.slice(t.indexOf('?') + 1).trim();
  return starts && after !== '' && !edit(after);
};
const hasTarget = t => {
  const c = t.replace(re('url', 'g'), ' ');
  if (['ext','special','winpath','named','camel','snake'].some(n => re(n).test(c))) return true;
  if (all('slash', c).some(s => !P.pairs.includes(s.replace(/^[.,;:()\[\]{}"']+|[.,;:()\[\]{}"']+$/g, '')))) return true;
  const low = c.toLowerCase();
  return P.projects.some(p => new RegExp('(?<![A-Za-z0-9_])' + p.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '(?![A-Za-z0-9_])').test(low));
};
const jobs = items => {
  const found = [];
  for (const raw of items) {
    const item = (raw || '').replace(/^[ \t\r\n\-;:,.]+|[ \t\r\n\-;:,.]+$/g, '');
    if (!item || re('support').test(item)) continue;
    const m = item.match(re('leading'));
    if (m) found.push([m[1].toLowerCase(), item.slice(m[0].length).trim().slice(0, 40).toLowerCase()]);
  }
  const verbs = new Set(found.map(f => f[0])), rest = new Set(found.map(f => f[1]).filter(Boolean));
  return found.length >= 2 && (verbs.size >= 2 || rest.size >= 2) ? found.length : 0;
};
const manyJobs = t => {
  const first = t.match(/(?:^|[\s:])1[.)]\s+/);
  const prefix = first ? t.slice(0, first.index).trim() : '';
  if (first && re('steps').test(t.slice(0, first.index + first[0].length))) return false;
  let listed = t.split('\n').map(l => l.match(re('item'))).filter(Boolean).map(m => m[1]);
  if (!listed.length && first && /\s2[.)]\s+/.test(t)) listed = t.slice(first.index).split(re('inline')).slice(1);
  if (listed.length) {
    const files = new Set(listed.flatMap(i => [...all('ext', i), ...all('slash', i).filter(s => !P.pairs.includes(s))]));
    if (prefix && re('edit').test(prefix) && files.size < 2) return false;
    if (jobs(listed)) return true;
  }
  return jobs(t.split(re('clause'))) >= 2;
};
function gaps(text) {
  text = text.replace(/\u2019/g, "'");
  const fence = /```[\s\S]*?(?:```|$)/g;
  const fenced = (text.match(fence) || []).some(b => b.length >= P.longChars);
  const long = fenced || text.length >= P.longChars || text.split('\n').length >= P.longLines;
  if (fenced) text = text.replace(fence, b => b.length >= 200 ? ' ' : b);  // grade the request, not the pasted code
  const q = isQuestion(text);
  const open = all('open', text).filter(w => !(q && (w === 'anything' || w === 'everything')));
  const vague = q ? [] : all('vague', text);
  const out = {};
  if (open.length) out.open_words = 'Open-ended: "' + [...new Set(open)].join('", "') + '". Name the exact change.';
  if (!q && re('edit').test(text) && !hasTarget(text)) out.no_file = 'No file, folder or project named.';
  if (!q && !re('finish').test(text) && (vague.length || open.length || re('broad').test(text) ||
      (text.trim().length >= P.smallChars && !re('smallHint').test(text))))
    out.no_finish = vague.length ? '"' + vague[0] + '" cannot be checked. Add "Done when ...".' : 'No finish line. Add "Done when ...".';
  if ((!long || fenced) && manyJobs(text)) out.multi_job = 'Several jobs. Give each large one its own chat.';
  if (long) out.long_paste = 'Long paste. Point to the file and lines instead.';
  return out;
}
const $ = id => document.getElementById(id);
const NAMES = {open_words:'Says exactly what to change', no_file:'Says where', no_finish:'Says when it is done',
  multi_job:'One job at a time', long_paste:'No long paste'};
function grade() {
  const text = $('draft').value.trim();
  const found = text ? gaps(text) : {};
  $('checks').replaceChildren(...(text ? Object.keys(NAMES) : []).map(k => {
    const li = document.createElement('li');
    li.textContent = found[k] || NAMES[k];
    if (found[k]) li.className = 'miss';
    return li;
  }));
  $('verdict').textContent = !text ? 'Type a request above.' :
    Object.keys(found).length ? (Object.keys(found).length === 1 ? '1 thing' : Object.keys(found).length + ' things') + ' to fix.' : 'Clear. Send it.';
}
function build() {
  const v = id => $(id).value.trim().replace(/[.\s]+$/, '');
  const lines = [];
  if (v('what')) lines.push((v('where') ? 'In ' + v('where') + ': ' : '') + v('what') + '.');
  if (v('done')) lines.push('Done when: ' + v('done') + '.');
  if (v('keep')) lines.push('Leave alone: ' + v('keep') + '.');
  if (lines.length) lines.push('If something is unclear, ask me before building.');
  $('built').textContent = lines.join('\n') || 'Fill in "What should change?" to build a request.';
}
$('draft').addEventListener('input', grade);
['where','what','done','keep'].forEach(id => $(id).addEventListener('input', build));
$('copy').addEventListener('click', () => navigator.clipboard.writeText($('built').textContent)
  .then(() => $('copy').textContent = 'Copied', () => $('copy').textContent = 'Select the text and copy it'));
grade(); build();
"""

# name used by the page -> pattern used by `check`
_PATTERNS = {
    "open": check._OPEN_PHRASE_RE, "vague": check._VAGUE_RESULT_RE, "finish": check._FINISH_RE,
    "edit": check._EDIT_VERB_RE, "broad": check._BROAD_VERB_RE, "smallHint": check._SMALL_HINT_RE,
    "url": check._URL_RE, "ext": check._FILE_EXT_RE, "special": check._SPECIAL_FILE_RE,
    "winpath": check._WIN_PATH_RE, "slash": check._SLASH_PATH_RE, "named": check._NAMED_TARGET_RE,
    "camel": check._CAMEL_RE, "snake": check._SNAKE_RE, "question": check._QUESTION_START_RE,
    "item": check._LIST_ITEM_RE, "clause": check._CLAUSE_SPLIT_RE, "leading": check._LEADING_VERB_RE,
    "support": check._SUPPORT_RE, "steps": check._STEPS_LEAD_RE, "inline": check._INLINE_NUM_SPLIT_RE,
}
SPLIT_PARTS = (
    ("reread", "Re-reading the chat so far", "var(--chart-1,#4f7cd6)"),
    ("save", "Saving new text to re-read later", "var(--chart-2,#9a6bd1)"),
    ("out", "Replies and thinking", "var(--chart-3,#2e9e6b)"),
    ("new", "Brand-new input", "var(--chart-4,#d9822b)"),
)


def checker_script(projects: list[str]) -> str:
    patterns: dict[str, Any] = {
        name: {"source": p.pattern, "i": bool(p.flags & check.re.IGNORECASE)} for name, p in _PATTERNS.items()
    }
    patterns.update(
        pairs=sorted(check._COMMON_SLASH_PAIRS), longChars=check.LONG_PASTE_CHARS,
        longLines=check.LONG_PASTE_LINES, smallChars=check.SMALL_REQUEST_CHARS,
        projects=sorted({p.lower() for p in projects if len(p) >= 3 and p.lower() not in check._NOISE_TARGETS}),
    )
    data = json.dumps(patterns).replace("<", "\\u003c")
    return _JS.replace("__PATTERNS__", data)


def _e(value: Any) -> str:
    return html.escape(str(value))


def _n(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def _score(result: dict[str, Any]) -> str:
    total = result["chats"]
    pct = round(100 * result["clear"] / total) if total else 0
    weeks = "".join(
        f"<div class='{'few' if w['chats'] < 5 else ''}'><span>{w['clear_pct']}%</span>"
        f"<i style='height:{w['clear_pct'] * 0.7:.0f}px'></i>{_e(w['label'])}<br><span class='dim'>{_n(w['chats'], 'chat')}</span></div>"
        for w in result["weeks"]
    )
    return (
        "<div class='box row'>"
        f"<div style='text-align:center'><div class='ring' style='--p:{pct}'><b>{pct}%</b></div>"
        f"<p><strong>Clear first requests</strong><br><span class='dim'>{result['clear']} of {total} "
        "had none of the five gaps</span></p></div>"
        f"<div><div class='weeks'>{weeks}</div><p class='dim' style='margin-top:26px'>Clear share by week. "
        "Faded weeks have fewer than 5 chats.</p></div></div>"
    )


def _split(result: dict[str, Any]) -> str:
    split = result["split"]
    total = sum(split.values())
    if not total:
        return ""
    bar, key = [], []
    for name, label, colour in SPLIT_PARTS:
        pct = 100 * split[name] / total
        bar.append(f"<i style='width:{pct:.2f}%;background:{colour}' title='{_e(label)}'></i>")
        shown = "under 1%" if pct < 1 else f"{pct:.0f}%"
        key.append(f"<span style='--c:{colour}'>{_e(label)} <b>{shown}</b></span>")
    return (
        "<h2>Where the tokens went</h2><div class='box'>"
        f"<div class='bar'>{''.join(bar)}</div><div class='key'>{''.join(key)}</div>"
        "<p class='dim'>Estimated cost share for the chats on this page. The longer a chat runs, the more each "
        "new step re-reads, so a new job is cheaper in a new chat.</p></div>"
    )


def _heaviest(result: dict[str, Any], examples: bool) -> str:
    if not result["heaviest"]:
        return ""
    rows = []
    for chat in result["heaviest"]:
        tags = "".join(f"<span class='tag'>{_e(t)}</span>" for t in chat["gaps"]) or "<span class='tag good'>clear request</span>"
        quote = f"<p><q>{_e(chat['text'])}</q></p>" if examples else ""
        rows.append(
            f"<div class='box'><strong>{chat['share_pct']:.0f}% of the total</strong> "
            f"<span class='dim'>{_e(chat['project'])} &middot; {chat['messages']} message{'' if chat['messages'] == 1 else 's'} from you</span>"
            f"<div class='share'><i style='width:{min(chat['share_pct'], 100):.1f}%'></i></div>{quote}{tags}</div>"
        )
    total = sum(c["share_pct"] for c in result["heaviest"])
    heading = (
        f"<h2>Your most expensive chat: {total:.0f}% of everything</h2>"
        if len(rows) == 1
        else f"<h2>Your {len(rows)} most expensive chats: {total:.0f}% of everything</h2>"
    )
    return (
        heading
        + "<p class='dim'>Expensive is not the same as wasted. Big jobs cost more.</p>" + "".join(rows)
    )


def _habits(result: dict[str, Any], examples: bool) -> str:
    cards = []
    for habit in result["habits"]:
        facts = f"{habit['chats']} of {_n(result['chats'], 'chat')}"
        if habit["ratio"] is not None and habit["ratio"] > 1.1:
            facts += f" &middot; typically used <strong>{habit['ratio']:.1f}x</strong> as much"
        elif habit["ratio"] is not None:
            facts += " &middot; did not cost more in your chats"
        quotes = "".join(f"<p class='dim'>You wrote: <q>{_e(t)}</q></p>" for t in habit["examples"]) if examples else ""
        cards.append(
            f"<div class='box'><p class='stop'>Stop: {_e(habit['stop'])}</p><p class='dim'>{facts}</p>"
            f"<p class='say'><strong>Say instead:</strong> {_e(habit['say'])}</p>{quotes}</div>"
        )
    if not cards:
        return ""
    return ("<h2>Stop saying this, say this</h2><p class='dim'>These compare different jobs, "
            "so they are clues and not proof.</p>" + "".join(cards))


def _good(result: dict[str, Any], examples: bool) -> str:
    if not examples:
        return ""
    if not result["good"]:
        return ("<h2>Your next win</h2><div class='box'>None of your first requests here named both a place and a "
                "finish line. Try it once with the builder below, then run the coach again.</div>")
    items = "".join(f"<div class='box'><q>{_e(t)}</q></div>" for t in result["good"])
    return ("<h2>Do more of this</h2><p class='dim'>Your own requests that named a place and a finish line, and needed no correction.</p>" + items)


def _try() -> str:
    fields = (
        ("where", "Where? (project, file or screen)", "BirdLog, the home screen"),
        ("what", "What should change?", "show the newest sightings first"),
        ("done", "Done when?", "today's sightings appear at the top"),
        ("keep", "Leave alone (optional)", "the export format"),
    )
    inputs = "".join(
        f"<label for='{i}'>{_e(label)}</label><input id='{i}' placeholder='{_e(hint)}'>" for i, label, hint in fields
    )
    return (
        "<h2>Test a request before you send it</h2><div class='box'>"
        "<label for='draft'>Your request</label><textarea id='draft' placeholder='make my app better'></textarea>"
        "<p><strong id='verdict'></strong></p><ul class='checks' id='checks'></ul></div>"
        f"<h2>Or build one</h2><div class='box'>{inputs}<pre id='built'></pre>"
        "<button id='copy' type='button'>Copy</button></div>"
        "<p class='dim'>Nothing you type here is saved or sent.</p>"
    )


def render_page(result: dict[str, Any], projects: list[str], examples: bool = True, sample: bool = False) -> str:
    note = ("<p class='box'><strong>Sample page.</strong> Every project, chat and number here is invented.</p>"
            if sample else "")
    if result["chats"]:
        source = "Sample chats" if sample else f"Last {result['days']} days of Claude Code"
        sub = (f"{source} &middot; {_n(result['chats'], 'chat')} you started &middot; "
               f"{_n(result['messages'], 'message')} you typed")
        body = _score(result) + _split(result) + _heaviest(result, examples) + _habits(result, examples) + _good(result, examples)
    else:
        sub = f"No chats that you started were found in the last {result['days']} days."
        body = ""
    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Your prompt coach</title><style>{_CSS}</style></head><body><main>"
        f"<h1>Your prompt coach</h1><p class='dim'>{sub}</p>{note}{body}{_try()}"
        f"</main><script>{checker_script(projects)}</script></body></html>"
    )
