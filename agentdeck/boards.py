"""Boards: any markdown/text files the user lists in config. Addressed by index, never by path."""
import glob
import os

ALLOWED_EXT = (".md", ".markdown", ".txt")
MAX_BYTES = 1000000


def list_boards(cfg):
    boards = []
    for b in cfg["boards"]:
        pattern = os.path.expanduser(b["path"])
        files = [f for f in sorted(glob.glob(pattern))
                 if os.path.isfile(f) and f.lower().endswith(ALLOWED_EXT)]
        for f in files:
            title = b.get("title") or os.path.basename(f)
            if len(files) > 1:
                title = "%s / %s" % (b.get("title") or "boards", os.path.basename(f))
            boards.append({"title": title, "path": f})
    return boards


def board_summaries(cfg):
    return [{"id": i, "title": b["title"]} for i, b in enumerate(list_boards(cfg))]


def read_board(cfg, index):
    boards = list_boards(cfg)
    if not isinstance(index, int) or not 0 <= index < len(boards):
        return None
    b = boards[index]
    try:
        with open(b["path"], "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(MAX_BYTES)
        mtime = os.stat(b["path"]).st_mtime
    except OSError:
        return None
    return {"id": index, "title": b["title"], "text": text, "mtime": mtime}
