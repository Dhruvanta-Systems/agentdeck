import os
import subprocess
import sys
import unittest

from agentdeck import search as S
from agentdeck.redact import MASK, redact

# Invented secret shapes. Each is assembled from pieces at runtime so no whole token (or key
# block marker) appears in this source file for a secret scanner to flag.
B36 = "Ab1Cd2Ef3G" * 4
JWT = "eyJ" + "hbGciOiJIUzI1" + "." + "eyJ" + "zdWIiOiIxMjM0" + "." + "c2lnbmF0" + "dXJlMTIz"
PEM = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEabc\n-----END RSA " + "PRIVATE KEY-----"
PGP = "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----\nlQdGBFabc\n-----END PGP " + "PRIVATE KEY BLOCK-----"
# (secret text, a distinctive fragment that must not survive)
SECRETS = [
    ("gh" + "p_" + B36, "Ab1Cd2Ef3G"),
    ("github" + "_pat_" + "AbCdEf0123" * 3, "AbCdEf0123"),
    ("s" + "k-" + "abcdEFGH1234" * 3, "abcdEFGH1234"),
    ("AK" + "IA" + "ABCDEFGHIJKLMNOP", "ABCDEFGHIJKLMNOP"),
    ("xo" + "xb-" + "1234567890-abcdefghij", "1234567890-abcdefghij"),
    (JWT, "c2lnbmF0"),
    ("Authorization: Bearer " + "abcdefghij1234567890", "abcdefghij1234567890"),
    ("postgres://admin:" + "s3cretpass" + "@db.internal/app", "s3cretpass"),
    (PEM, "MIIEabc"),
    ("pass" + "word=hunter2xyz", "hunter2xyz"),
    ('API_' + 'KEY: "zzzz9999"', "zzzz9999"),
    ('{"client_' + 'secret": "abcd1234"}', "abcd1234"),
    # F2: GitHub app installation token = ghs_<appid>_<jwt>
    ("gh" + "s_" + "123456" + "_" + JWT, "c2lnbmF0"),
    ("gh" + "s_" + "123456" + "_" + "Ab1Cd2Ef3G" * 3, "Ab1Cd2Ef3G"),  # appid_<opaque>, no JWT inside
    ("x_" + JWT, "c2lnbmF0"),                      # a JWT right after an underscore
    # F3: Basic auth and curl -u
    ("Authorization: " + "Basic " + "dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),
    ("header Basic " + "dXNlcjpwYXNzd29yZA==" + " end", "dXNlcjpwYXNzd29yZA"),
    ("curl -u " + "admin:" + "s3cretpw" + " https://x.test", "s3cretpw"),  # gitleaks:allow (fake test value)
    ("curl --user " + "admin:" + "s3cretpw", "s3cretpw"),
    ("curl --user=" + "admin:" + "s3cretpw", "s3cretpw"),
    ("curl -u '" + "admin:" + "s3cretpw" + "' x", "s3cretpw"),
    # F5: more formats
    ("s" + "k_live_" + "AbCdEfGh12345678", "AbCdEfGh12345678"),
    ("r" + "k_live_" + "AbCdEfGh12345678", "AbCdEfGh12345678"),
    ("wh" + "sec_" + "AbCdEfGh12345678AbCd", "AbCdEfGh12345678"),
    ("rz" + "p_live_" + "AbCdEfGh123456", "AbCdEfGh123456"),
    ("gl" + "pat-" + "AbCdEfGh1234567890", "AbCdEfGh1234567890"),
    ("np" + "m_" + "AbCdEfGh1234567890AbCdEfGh1234", "AbCdEfGh1234567890"),
    ("xa" + "pp-" + "1-A0123456789-abcdef", "A0123456789"),
    ("ya" + "29." + "a0AfH6SMBabcdefghijklmnop", "a0AfH6SMBabcdefghij"),
    ("GOC" + "SPX-" + "AbCdEfGh1234567890-_Ab", "AbCdEfGh1234567890"),
    ("https://hooks." + "slack.com/services/" + "T0123456/B0123456/AbCdEfGh1234", "T0123456/B0123456"),
    (PGP, "lQdGBFabc"),
]
SAFE = [
    "run the tests and report",
    "author=bob reviewed the change",
    "token count was 40",  # the word token alone, no value separator
    "sk-short",
    "git push origin main",
    "basic usage is described below",
    "use -u to update the index",
    "Basic configuration steps",  # capitalised word followed by prose, not a credential
]


class RedactTests(unittest.TestCase):
    def test_secret_shapes_are_masked(self):
        for text, fragment in SECRETS:
            out = redact("before " + text + " after")
            self.assertIn(MASK, out, text[:12])
            self.assertNotIn(fragment, out, text[:12])
            self.assertTrue(out.startswith("before ") and out.endswith(" after"), out)  # context kept

    def test_ordinary_text_is_untouched(self):
        for text in SAFE:
            self.assertEqual(redact(text), text)

    def test_non_strings_pass_through(self):
        self.assertIsNone(redact(None))
        self.assertEqual(redact(""), "")
        self.assertEqual(redact(5), 5)


class RedactSpeedTests(unittest.TestCase):
    """A long run of key characters must not make redaction quadratic. Run in a child process
    so a regression shows up as a timeout failure instead of hanging the whole suite."""

    def run_child(self, expr, limit=20):
        code = ("import time;from agentdeck.redact import redact;from agentdeck import transcripts as T;"
                "t=time.time();%s;print(time.time()-t)" % expr)
        env = dict(os.environ, PYTHONPATH=os.getcwd())
        try:
            p = subprocess.run([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, universal_newlines=True, timeout=limit)
        except subprocess.TimeoutExpired:
            self.fail("took longer than %ss: %s" % (limit, expr))
        self.assertEqual(p.returncode, 0, p.stderr)
        return float(p.stdout.strip())

    def test_long_unbroken_runs_are_fast(self):
        for expr in ('redact("a" * 200000)', 'redact("password" * 25000)', 'redact("eyJ" * 70000)',
                     'redact("x-" * 100000)', 'redact("ghp_" + "a" * 200000)', 'redact("secret=" * 30000)'):
            self.assertLess(self.run_child(expr), 5, expr)

    def test_short_redacts_only_the_head(self):
        # the work is bounded by the length kept, not by the length of the input
        from unittest import mock
        from agentdeck import transcripts as T
        with mock.patch.object(T, "redact", side_effect=lambda x: x) as m:
            out = T._short("a" * 300000, 200)
        self.assertEqual(len(m.call_args[0][0]), 200 + 512)
        self.assertEqual(len(out), 200)

    def test_short_still_masks_a_secret_inside_the_kept_part(self):
        from agentdeck import transcripts as T
        out = T._short("x " + "gh" + "p_" + "Ab1Cd2Ef3G" * 4 + " " + "y" * 1000, 200)
        self.assertIn(MASK, out)
        self.assertNotIn("Ab1Cd2Ef3G", out)

    def test_short_marks_truncation_of_long_input(self):
        from agentdeck import transcripts as T
        self.assertTrue(T._short("word " * 5000, 50).endswith("…"))
        self.assertEqual(T._short("short text", 50), "short text")


class SnippetTests(unittest.TestCase):
    def test_secret_straddling_the_snippet_edge_is_masked_whole(self):
        secret = "gh" + "p_" + "Ab1Cd2Ef3G" * 4
        # the hit is at 10; the old cut ended at 10+8+100, i.e. a few characters into the secret
        text = "x" * 10 + "needle-z" + " " * 90 + secret + " tail"
        i = text.index("needle-z")
        snip = S._snippet(text, "needle-z", i, len("needle-z"))
        self.assertNotIn("ghp_", snip)
        self.assertNotIn("Ab1Cd2", snip)
        self.assertIn(MASK, snip)
        self.assertIn("needle-z", snip)

    def test_secret_straddling_the_left_edge_is_masked_whole(self):
        secret = "gh" + "p_" + "Ab1Cd2Ef3G" * 4
        text = secret + " " * 40 + "needle-z" + " end"
        i = text.index("needle-z")
        snip = S._snippet(text, "needle-z", i, 8)
        self.assertNotIn("Ab1Cd2", snip)

    def test_hit_inside_a_secret_does_not_leak_it(self):
        secret = "gh" + "p_" + "Ab1Cd2Ef3G" * 4
        text = "lead " + secret + " trail"
        i = text.index("Cd2Ef3")
        snip = S._snippet(text, "cd2ef3", i, 6)
        self.assertNotIn("Cd2Ef3", snip)
        self.assertIn("lead", snip)

    def test_plain_snippet_unchanged(self):
        text = "alpha beta needle-z gamma delta"
        self.assertEqual(S._snippet(text, "needle-z", text.index("needle-z"), 8), text)


class FollowUpTests(unittest.TestCase):
    def test_basic_credential_any_case_and_pure_letter_base64(self):
        for text, frag in (("BASIC " + "dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),   # has digits and padding
                           ("basic " + "dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),
                           ("Basic " + "emVkOmFwcGxl", "emVkOmFwcGxl")):               # letters only: zed:apple
            out = redact("x " + text + " y")
            self.assertNotIn(frag, out, text)
            self.assertTrue(out.startswith("x ") and out.endswith(" y"), out)

    def test_basic_prose_survives(self):
        for text in ("Basic configuration steps", "BASIC CONFIGURATION", "basic information systems", "the basic idea"):
            self.assertEqual(redact(text), text)


class ShortOrderTests(unittest.TestCase):
    def test_whitespace_is_collapsed_before_the_cut(self):
        from agentdeck import transcripts as T
        text = "a" + " " * 5000 + "gh" + "p_" + "Ab1Cd2Ef3G" * 4 + " tail"
        out = T._short(text, 200)
        self.assertIn(MASK, out)                 # the secret now sits inside the kept part, and is masked
        self.assertNotIn("Ab1Cd2", out)
        self.assertTrue(out.startswith("a " + MASK), out)


class SnippetFollowUpTests(unittest.TestCase):
    def test_nearest_match_to_the_original_hit_is_used(self):
        first = "needle-z FIRSTCONTEXT"
        text = first + " " + "f" * 300 + " " + "needle-z SECONDCONTEXT" + " " + "g" * 200
        i = text.index("needle-z", 10)
        snip = S._snippet(text, "needle-z", i, 8)
        self.assertIn("SECONDCONTEXT", snip)
        self.assertNotIn("FIRSTCONTEXT", snip)

    def test_a_match_on_the_cut_edge_is_refused(self):
        q = "abcd1234"
        secret = "gh" + "p_" + q * 5
        text = "p" * 100 + q + "q" * 499 + " " + secret + " tail"
        i = text.index(q, 608)
        self.assertEqual((i, i - 512), (612, 100))  # the window starts exactly on the first, unrelated, match
        snip = S._snippet(text, q, i, len(q))
        self.assertNotIn(q, snip)
        self.assertIn(MASK, snip)


if __name__ == "__main__":
    unittest.main()
