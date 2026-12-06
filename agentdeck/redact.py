"""Secret redaction for any text taken from a transcript.

Transcripts can contain tokens, keys and passwords. Every string agentdeck keeps from a
transcript (summaries, errors, feed lines, titles) goes through redact() first, so nothing
secret is cached, served, logged or written anywhere. This is best effort: it removes the
common shapes below, it is not a guarantee against every secret.
"""
import base64
import binascii
import re

MASK = "[redacted]"
_PATTERNS = [
    # PEM / PGP private key blocks (also matches a truncated block that lost its footer)
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|$)", re.S),
    # well-known token prefixes
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"),  # Stripe
    re.compile(r"\bwhsec_[A-Za-z0-9]{16,}"),
    re.compile(r"\brzp_(?:live|test)_[A-Za-z0-9]{8,}"),  # Razorpay
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_.-]{20,}"),  # GitHub, incl. ghs_<appid>_<jwt>
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}"),  # GitLab
    re.compile(r"\bnpm_[A-Za-z0-9]{30,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bxapp-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bhooks\.slack\.com/services/[A-Za-z0-9/_-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{30,}"),
    re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}"),  # Google OAuth access token
    re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{20,}"),  # Google OAuth client secret
    # JSON web tokens. No \b before eyJ: it may follow "_" (ghs_<appid>_<jwt>). The lookbehind
    # keeps the scan linear on long runs of letters.
    re.compile(r"(?<![A-Za-z0-9-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    # Authorization: Basic/Digest/Negotiate/Token <credential>, and bare "Basic <base64>"
    re.compile(r"(?i)\bauthorization[\"']?\s*[:=]\s*[\"']?(?:basic|digest|negotiate|token)\s+[^\s\"']+"),
    # Authorization: Bearer <token>
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    # curl -u user:pass / --user user:pass / --user=user:pass
    re.compile(r"(?<!\S)(?:-u|--user)(?:\s+|=)[\"']?[^\s:\"']+:[^\s\"']+[\"']?"),
    # user:password@host in URLs
    re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"),
]
# key=value / key: value / "key": "value" where the key names a secret. Done without a
# backtracking regex: a pattern with unbounded runs on both sides of the keyword goes quadratic
# on long unbroken runs of key characters. Here the work is bounded per separator character.
_KEYWORD = re.compile(r"(?i)password|passwd|secret|token|api[_-]?key|apikey|access[_-]?key|"
                      r"private[_-]?key|credential|authorization")
_VALUE = re.compile(r"""[^\s"',;&]{4,}""")
_KEY_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
_MAX_KEY = 80  # longest key looked at, counted back from the separator
_MAX_GAP = 8  # whitespace tolerated around the separator


def _mask_key_values(text):
    out, pos = [], 0
    for m in re.finditer(r"[:=]", text):
        e = m.start()
        if e < pos:  # inside a value already masked
            continue
        j, gap = e, 0
        while j > 0 and text[j - 1].isspace() and gap < _MAX_GAP:
            j -= 1
            gap += 1
        if j > 0 and text[j - 1] in "\"'":
            j -= 1
        k = j
        while k > 0 and j - k < _MAX_KEY and text[k - 1] in _KEY_CHARS:
            k -= 1
        if k == j or not _KEYWORD.search(text, k, j):
            continue
        v, gap = e + 1, 0
        while v < len(text) and text[v].isspace() and gap < _MAX_GAP:
            v += 1
            gap += 1
        if v < len(text) and text[v] in "\"'":
            v += 1
        val = _VALUE.match(text, v)
        if not val:
            continue
        out.append(text[pos:v])
        out.append(MASK)
        pos = val.end()
    if not out:
        return text
    out.append(text[pos:])
    return "".join(out)


# Bare "Basic <base64>" (any case). Prose such as "Basic configuration steps" must survive, so a
# candidate is masked only if it looks like base64 (a digit, + / or =) or decodes to user:pass.
_BASIC = re.compile(r"(?i)\bbasic\s+([A-Za-z0-9+/]{8,}={0,2})")


def _looks_like_userpass(token):
    try:
        raw = base64.b64decode(token + "=" * (-len(token) % 4), validate=True)
        txt = raw.decode("ascii")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return False
    user, sep, pw = txt.partition(":")
    return bool(sep and user and pw and txt.isprintable())


def _basic(m):
    tok = m.group(1)
    if any(c in tok for c in "0123456789+/=") or (len(tok) >= 12 and _looks_like_userpass(tok)):
        return MASK
    return m.group(0)


def redact(text):
    """Return text with secret-looking substrings replaced by a mask. Non-strings pass through."""
    if not isinstance(text, str) or not text:
        return text
    for p in _PATTERNS:
        text = p.sub(MASK, text)
    text = _BASIC.sub(_basic, text)
    return _mask_key_values(text)
