"""Dhruvanta Systems branding: it must never reach the network on its own, and every outward link is a plain,
user-clicked, noopener link. These tests read the shipped files and the live static whitelist."""
import contextlib
import io
import os
import re
import tempfile
import types
import unittest
from unittest import mock

from agentdeck import server
from tests.test_server import ServerCase

STATIC_DIR = server.STATIC_DIR
ALLOWED_IMAGES = {"/dhruvanta-symbol.svg", "/dhruvanta-favicon.svg"}
HOSTS = ("www.dhruvantasystems.com", "parcho.dhruvantasystems.com", "retail.dhruvantasystems.com")


def read(name):
    with open(os.path.join(STATIC_DIR, name), encoding="utf-8") as fh:
        return fh.read()


class WhitelistTests(unittest.TestCase):
    def test_the_only_images_served_are_the_two_dhruvanta_files(self):
        images = {p for p, (_, ctype) in server.STATIC.items() if ctype.startswith("image/")}
        self.assertEqual(images, ALLOWED_IMAGES)
        self.assertEqual({p for p in server.STATIC if p.endswith((".svg", ".png", ".ico", ".jpg", ".gif", ".webp"))},
                         ALLOWED_IMAGES)

    def test_every_file_in_the_static_dir_is_either_whitelisted_or_not_shipped_at_all(self):
        served = {f for f, _ in server.STATIC.values()}
        for n in os.listdir(STATIC_DIR):
            self.assertIn(n, served, "%s is shipped in static/ but never served (or served by accident)" % n)

    def test_csp_allows_images_from_self_only(self):
        m = re.search(r"img-src ([^;]*)", server.CSP)
        self.assertEqual(m.group(1).strip(), "'self'")
        for bad in ("https:", "http:", "data:", "*", "blob:"):
            self.assertNotIn(bad, server.CSP)


class LiveServingTests(ServerCase):
    def test_the_symbol_and_icon_are_served_with_the_strict_csp(self):
        for path in ALLOWED_IMAGES:
            r, body = self.req("GET", path)
            self.assertEqual(r.status, 200, path)
            self.assertEqual(r.getheader("Content-Type"), "image/svg+xml", path)
            self.assertIn("img-src 'self'", r.getheader("Content-Security-Policy"))
            self.assertTrue(body.lstrip().startswith(b"<svg"), path)

    def test_other_brand_files_are_not_served(self):
        for path in ("/brand/dhruvanta-logo-horizontal-primary.svg", "/dhruvanta-logo-horizontal-primary.svg",
                     "/static/dhruvanta-symbol.svg", "/dhruvanta-symbol.svg/../server.py"):
            self.assertEqual(self.req("GET", path)[0].status, 404, path)


class SvgHygieneTests(unittest.TestCase):
    BAD = ("<script", "foreignobject", "href", "xlink", "<!--", "<metadata", "<title", "<desc", "sodipodi", "inkscape",
           "onload", "onclick", "javascript:", "@import", "url(http", "data:")

    def svgs(self):
        names = [n for n in os.listdir(STATIC_DIR) if n.endswith(".svg")]
        self.assertEqual(sorted(names), ["dhruvanta-favicon.svg", "dhruvanta-symbol.svg"])
        return names

    def test_no_script_foreign_object_link_or_metadata(self):
        for n in self.svgs():
            low = read(n).lower()
            for bad in self.BAD:
                self.assertNotIn(bad, low, "%s contains %s" % (n, bad))

    def test_the_only_url_is_the_svg_namespace(self):
        for n in self.svgs():
            urls = re.findall(r"(?:https?:)?//[^\s\"')<>]+", read(n))
            self.assertEqual(urls, ["http://www.w3.org/2000/svg"], n)


class BrandScriptTests(unittest.TestCase):
    def test_every_address_is_a_known_dhruvanta_host_with_utm_tags(self):
        src = read("brand.js")
        urls = re.findall(r"https?://[^\s\"']+", src)
        self.assertEqual(len(urls), 3, urls)
        for u in urls:
            self.assertRegex(u, r"^https://(%s)/$" % "|".join(re.escape(h) for h in HOSTS))
        self.assertIn('"?utm_source=agentdeck&utm_medium=app&utm_campaign="', src)
        for campaign in ("topbar", "footer", "about"):
            self.assertIn('"%s"' % campaign, src + read("app.js"), campaign)

    def test_every_external_anchor_opens_in_a_new_tab_without_opener_or_referrer(self):
        src = read("brand.js")
        creators = re.findall(r'createElement\("a"\)', src)
        self.assertEqual(len(creators), 1)                                    # one helper makes every outward link
        self.assertEqual(len(re.findall(r'\.target = "_blank";', src)), 2)    # helper + the top-bar link
        self.assertEqual(len(re.findall(r'\.rel = "noopener noreferrer";', src)), 2)
        self.assertEqual(len(re.findall(r"\.href = ", src)), 2)               # no other place sets an outward href

    def test_nothing_opens_or_navigates_to_the_outside_on_its_own(self):
        for n in os.listdir(STATIC_DIR):
            if n.endswith((".js", ".html")):
                src = read(n)
                for bad in ("window.open", "location.assign", "location.href", "location.replace", "http-equiv",
                            "<iframe", "<embed", "<object", "sendBeacon", "fetch(\"http", "XMLHttpRequest"):
                    self.assertNotIn(bad, src, "%s uses %s" % (n, bad))

    def test_no_stylesheet_or_page_loads_an_outside_url(self):
        css = read("style.css")
        for m in re.findall(r"url\(([^)]*)\)", css):
            self.assertTrue(m.strip("'\" ").startswith("/") and "//" not in m, m)
        html = read("index.html")
        for m in re.findall(r'(?:src|href)="([^"]*)"', html):
            self.assertFalse(re.match(r"^(?:[a-z]+:)?//", m), m)

    def test_the_page_markup_has_the_logo_and_no_outward_address(self):
        html = read("index.html")
        self.assertIn('src="/dhruvanta-symbol.svg"', html)
        self.assertIn("by Dhruvanta Systems", html)
        self.assertNotIn("https://", html)


class AboutAndFooterTests(unittest.TestCase):
    def test_the_about_panel_is_reachable_from_the_menu_and_the_palette(self):
        self.assertIn('id="aboutbtn"', read("index.html"))
        app = read("app.js")
        self.assertIn('getElementById("aboutbtn").addEventListener("click", openAbout)', app)
        self.assertIn('text: "About agentdeck and Dhruvanta Systems", go: openAbout', app)

    def test_the_about_copy_is_the_approved_copy(self):
        brand = read("brand.js")
        for text in ("Parcho", "Dhruvanta Retail", "Our shop platform, from Dhruvanta Systems.",
                     "Print from your phone. Collect at the counter.",
                     "The Dhruvanta Systems name and logos are trademarks of Dhruvanta Systems and are not licensed under the Apache License."):
            self.assertIn(text, brand)
        self.assertNotIn("Warangal", brand)
        self.assertNotRegex(brand, r"(?i)coming|online ordering")

    def test_the_footer_names_the_company_and_both_products(self):
        brand = read("brand.js")
        for text in ('createTextNode("Made by ")', 'extLink("company", "footer", "Dhruvanta Systems")',
                     'extLink("parcho", "footer", "Parcho")', 'extLink("retail", "footer", "Dhruvanta Retail")'):
            self.assertIn(text, brand)
        self.assertIn('id="madeby"', read("index.html"))

    def test_the_notice_carries_the_trademark_line(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "NOTICE"), encoding="utf-8") as fh:
            self.assertIn("Dhruvanta Systems name and logos are trademarks of Dhruvanta Systems and are not licensed "
                          "under the Apache License.", fh.read())


class StartupLineTests(unittest.TestCase):
    def run_main(self, encoding=None):
        from agentdeck import __main__ as cli

        class Fake(object):
            allow_unknown_peer = False

            def __init__(self):
                self.app = types.SimpleNamespace(port=4321, read_only=True, code="CODE" * 8)

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                pass

        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding=encoding or "utf-8")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "c.json")
            with open(p, "w") as fh:
                fh.write("{}")
            with mock.patch.object(cli, "make_server", lambda cfg, **kw: Fake()), contextlib.redirect_stdout(out):
                cli.main(["--config", p])
        out.flush()
        return raw.getvalue().decode(encoding or "utf-8")

    def test_the_terminal_names_the_company_and_its_site(self):
        text = self.run_main()
        self.assertIn("agentdeck by Dhruvanta Systems — https://www.dhruvantasystems.com\n", text)

    def test_a_console_without_the_dash_gets_a_hyphen_instead_of_a_crash(self):
        text = self.run_main("ascii")
        self.assertIn("agentdeck by Dhruvanta Systems - https://www.dhruvantasystems.com\n", text)


if __name__ == "__main__":
    unittest.main()
