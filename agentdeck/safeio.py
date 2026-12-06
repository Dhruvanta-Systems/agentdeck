"""Reading files that a user (or a stray symlink) pointed us at, without ever hanging.

open() on a FIFO blocks until someone writes to it, and reading a device such as /dev/tty can
block forever; either would pin a server thread. So: open non-blocking, fstat the descriptor
we actually hold (no check-then-open gap), and read only regular files.
"""
import os
import stat


def read_text(path, limit):
    """Up to `limit` bytes of a REGULAR file, decoded leniently; None if it is not a regular
    file, cannot be opened, or cannot be read."""
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, got = [], 0
        while got < limit:
            b = os.read(fd, min(65536, limit - got))
            if not b:
                break
            chunks.append(b)
            got += len(b)
        return b"".join(chunks).decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)
