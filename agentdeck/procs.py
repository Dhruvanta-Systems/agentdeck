"""Per-process CPU and RSS for running `claude` processes, from /proc (Linux only)."""
import os
import time

CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def _read(path):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def parse_stat(text):
    """Return (utime+stime in clock ticks) from /proc/<pid>/stat; comm may contain spaces/parens."""
    rest = text[text.rindex(")") + 2:].split()
    return int(rest[11]) + int(rest[12])


class ProcSampler:
    def __init__(self, proc_root="/proc", clock=time.monotonic):
        self.root, self.clock = proc_root, clock
        self._prev = {}

    def supported(self):
        return os.path.isdir(self.root)

    def sample(self):
        if not self.supported():
            return []
        now, out, cur = self.clock(), [], {}
        for name in os.listdir(self.root):
            if not name.isdigit():
                continue
            base = os.path.join(self.root, name)
            try:
                if _read(os.path.join(base, "comm")).strip() != "claude":
                    continue
                ticks = parse_stat(_read(os.path.join(base, "stat")))
                rss = int(_read(os.path.join(base, "statm")).split()[1]) * PAGE
                try:
                    cwd = os.readlink(os.path.join(base, "cwd"))
                except OSError:
                    cwd = None
            except (OSError, ValueError, IndexError):
                continue
            cpu = None
            prev = self._prev.get(name)
            if prev and now > prev[0]:
                cpu = round(100.0 * (ticks - prev[1]) / CLK_TCK / (now - prev[0]), 1)
            cur[name] = (now, ticks)
            out.append({"pid": int(name), "cwd": cwd, "rssBytes": rss, "cpuPercent": cpu})
        self._prev = cur
        out.sort(key=lambda p: p["pid"])
        return out
