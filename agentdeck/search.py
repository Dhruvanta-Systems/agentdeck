"""Bounded substring search across sessions, agents and boards."""
import os

from . import boards as B
from . import transcripts as T
from .redact import redact

MAX_RESULTS = 60


CONTEXT = 512  # redact this much either side of a hit BEFORE cutting the snippet


def _snippet(text, low, i, n):
    """Snippet around the hit at text[i:i+n]. Redaction runs on a wider window first, so a secret
    that straddles the snippet edge is masked whole instead of leaking a partial prefix.

    The hit is looked up again in the redacted window: of all matches the one nearest the original
    position is used, and a match touching a cut edge of the window (where the text before or
    after it was removed, so it may be half of something else) is refused."""
    lo = max(0, i - CONTEXT)
    hi = i + n + CONTEXT
    red = redact(text[lo:hi])
    cut_end = hi < len(text)
    want = i - lo
    best = None
    pos = red.lower().find(low)
    while pos >= 0:
        edge = (lo > 0 and pos == 0) or (cut_end and pos + len(low) >= len(red))
        if not edge and (best is None or abs(pos - want) < abs(best - want)):
            best = pos
        pos = red.lower().find(low, pos + 1)
    j = best if best is not None else min(len(red), want)  # the hit was (part of) a masked secret
    return " ".join(red[max(0, j - 60): j + n + 100].split())


def search(store, query):
    q = (query or "").strip()
    if len(q) < 2 or len(q) > 200:
        return []
    low = q.lower()
    res = []
    for a in store.catalogue():
        hay = " ".join([a["name"], a["description"], a["model"]]).lower()
        if low in hay:
            res.append({"kind": "agent", "title": a["name"], "snippet": a["description"][:200], "ref": a["name"]})
    for b in B.list_boards(store.cfg):
        full = B.read_board(store.cfg, B.list_boards(store.cfg).index(b))
        if full and low in full["text"].lower():
            i = full["text"].lower().index(low)
            res.append({"kind": "board", "title": b["title"], "snippet": _snippet(full["text"], low, i, len(q)),
                        "ref": full["id"]})
    files = store._session_files()[: store.cfg["search_max_files"]]
    cap = store.cfg["search_max_bytes_per_file"]
    for _m, proj, sid, path in files:
        if len(res) >= MAX_RESULTS:
            break
        s = T.summarize_file(path)
        label = (s and (s["title"] or s["cwd"])) or sid
        hit = None
        read = 0
        for d, nbytes in T.read_jsonl_sized(path):
            read += nbytes  # raw bytes of every line, tool results and bad lines included
            if read > cap:
                break
            msg = d.get("message") if d and isinstance(d.get("message"), dict) else None
            if msg:
                txt = T.text_of(msg.get("content"))
                j = txt.lower().find(low)
                if j >= 0:
                    hit = _snippet(txt, low, j, len(q))
                    break
        if hit is None and s and low in (s["cwd"] or "").lower():
            hit = s["cwd"]
        if hit is not None:
            res.append({"kind": "session", "title": label, "snippet": hit, "ref": sid})
    return res[:MAX_RESULTS]
