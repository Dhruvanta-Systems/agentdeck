import os
import tempfile
import unittest

from agentdeck import routing as R, store as S, writes as W

AGENT = ("---\nname: planner\n# a comment that must survive\ndescription: Plans work\ntools: Read, Grep\n"
         "model: sonnet\nextra: keep-me\n---\n\nYou plan.\n")


def keys(text):
    return S.parse_frontmatter(text)


class FrontmatterFenceTests(unittest.TestCase):
    FOLDED = "---\nname: x\ndescription: >\n  first\n  ---\n  second\nmodel: m\n---\nbody\n"

    def test_an_indented_fence_does_not_close_the_frontmatter(self):
        out = W.apply_changes(self.FOLDED, {"model": "opus"})
        self.assertEqual(out, self.FOLDED.replace("model: m", "model: opus"))      # the real model line, after the fake fence
        self.assertEqual(S.parse_frontmatter(self.FOLDED)["model"], "m")           # and the reader agrees
        self.assertEqual(S.parse_frontmatter(self.FOLDED)["description"], "first --- second")

    def test_only_dashes_at_the_start_of_a_line_close_it(self):
        for fake in ("----", "---x", " ---", "--- x", "\t---"):
            text = "---\nname: x\n%s\nmodel: m\n---\nbody\n" % fake
            out = W.apply_changes(text, {"model": "opus"})
            self.assertIn("model: opus", out, fake)
            self.assertEqual(out.count("model:"), 1, fake)

    def test_trailing_blanks_after_a_fence_are_fine_and_an_indented_opening_fence_is_not_frontmatter(self):
        self.assertIn("model: o", W.apply_changes("---  \nname: x\nmodel: m\n---\t\nbody\n", {"model": "o"}))
        with self.assertRaises(W.EditError):
            W.apply_changes(" ---\nname: x\n---\nbody\n", {"model": "o"})

    def test_other_line_separators_are_not_line_ends(self):
        text = "---\nname: x\ndescription: a\u2028---\nmodel: m\n---\nbody\n"
        out = W.apply_changes(text, {"model": "opus"})
        self.assertEqual(out, text.replace("model: m", "model: opus"))      # the existing key was edited, none was added
        self.assertEqual(out.count("model:"), 1)
        self.assertEqual(S.parse_frontmatter(text)["model"], "m")

    def test_duplicate_keys_are_refused_everywhere(self):
        dup = "---\nname: x\nmodel: a\ndescription: d\nmodel: b\n---\nbody\n"
        for fn in (lambda: W.apply_changes(dup, {"description": "new"}), lambda: W.rename_in_frontmatter(dup, "y")):
            with self.assertRaises(W.EditError) as c:
                fn()
            self.assertEqual(c.exception.status, 400)
            self.assertIn("model", c.exception.message)
        lines, close = W._split(dup)
        self.assertIn("model", W.frontmatter_problem(lines, close))

    def test_indented_or_commented_lookalikes_are_not_duplicates(self):
        text = "---\nname: x\ndescription: >\n  model: not a key\n  name: nor this\nmodel: m\n# model: comment\nModel: other case\n---\nbody\n"
        lines, close = W._split(text)
        self.assertIsNone(W.frontmatter_problem(lines, close))
        self.assertIn("model: o", W.apply_changes(text, {"model": "o"}))

    def test_keys_after_the_closing_fence_do_not_count(self):
        text = "---\nname: x\nmodel: m\n---\nmodel: this is body text\n"
        lines, close = W._split(text)
        self.assertIsNone(W.frontmatter_problem(lines, close))


class FrontmatterEditTests(unittest.TestCase):
    def test_only_the_changed_key_is_rewritten(self):
        out = W.apply_changes(AGENT, {"model": "opus"})
        self.assertEqual(out, AGENT.replace("model: sonnet", "model: opus"))   # every other byte identical

    def test_unchanged_values_leave_the_file_byte_identical(self):
        same = {"description": "Plans work", "model": "sonnet", "tools": ["Read", "Grep"], "body": "\nYou plan.\n"}
        self.assertEqual(W.apply_changes(AGENT, same), AGENT)

    def test_folded_description_is_not_rewritten_when_unchanged(self):
        folded = "---\nname: x\ndescription: >\n  folded text\n  continues\nmodel: m\n---\nbody\n"
        self.assertEqual(W.apply_changes(folded, {"description": "folded text continues"}), folded)
        out = W.apply_changes(folded, {"description": "short"})
        self.assertEqual(out, "---\nname: x\ndescription: short\nmodel: m\n---\nbody\n")  # the whole folded block was replaced

    def test_missing_key_is_added_before_the_closing_marker(self):
        text = "---\nname: x\n---\nbody\n"
        self.assertEqual(W.apply_changes(text, {"model": "opus"}), "---\nname: x\nmodel: opus\n---\nbody\n")

    def test_list_style_tools_become_one_line_and_neighbours_survive(self):
        text = "---\nname: x\ntools:\n  - Read\n  - Bash\ndescription: d\n---\nbody\n"
        out = W.apply_changes(text, {"tools": ["Read", "Edit"]})
        self.assertEqual(out, "---\nname: x\ntools: Read, Edit\ndescription: d\n---\nbody\n")

    def test_body_replaced_frontmatter_untouched(self):
        out = W.apply_changes(AGENT, {"body": "New body\nline two"})
        self.assertTrue(out.startswith(AGENT[: AGENT.index("---\n\nYou plan")+4]))
        self.assertTrue(out.endswith("New body\nline two\n"))
        self.assertEqual(keys(out), keys(AGENT))

    def test_crlf_files_keep_their_line_endings(self):
        crlf = AGENT.replace("\n", "\r\n")
        out = W.apply_changes(crlf, {"model": "opus", "body": "a\nb"})
        self.assertNotIn("\n", out.replace("\r\n", ""))     # no bare LF appeared
        self.assertIn("model: opus\r\n", out)
        self.assertTrue(out.endswith("a\r\nb\r\n"))

    def test_values_that_yaml_could_misread_are_quoted_and_round_trip(self):
        for v in ("Plans: carefully", 'say "hi"', "back\\slash", "- leading dash", "#hash", "yes", "true", "123", "a #b", "  pad", "ends:",
                  "[list]", "@mention", "`tick`", "it's"):
            out = W.apply_changes("---\nname: x\n---\n", {"description": v})
            self.assertEqual(keys(out)["description"], " ".join(v.split()), v)

    def test_risky_values_are_written_quoted_and_round_trip_exactly(self):
        # (value, the exact line that must be written). A reader that is lenient about unquoted text would
        # round-trip these anyway, so the QUOTING itself is asserted, written out by hand.
        cases = [("a: b", 'description: "a: b"'), ("#x", 'description: "#x"'), ("- y", 'description: "- y"'),
                 ("[z]", 'description: "[z]"'), ("yes", 'description: "yes"'), ("@at", 'description: "@at"'),
                 ("`tick", 'description: "`tick"'), ("word #c", 'description: "word #c"'), ("ends:", 'description: "ends:"'),
                 ("42", 'description: "42"'), ('say: "hi"', 'description: "say: \\"hi\\""'),
                 ("back\\slash: x", 'description: "back\\\\slash: x"')]
        for value, line in cases:
            out = W.apply_changes("---\nname: x\n---\n", {"description": value})
            self.assertIn("\n" + line + "\n", out, value)                 # quoted, character for character
            self.assertEqual(keys(out)["description"], value, value)        # and it reads back as exactly the same text

    def test_plain_values_stay_plain(self):
        self.assertEqual(W.yaml_scalar("Reviews code"), "Reviews code")
        self.assertEqual(W.yaml_scalar("claude-opus-5-5"), "claude-opus-5-5")

    def test_bad_changes_are_refused(self):
        bad = [{}, {"name": "x"}, {"description": 5}, {"description": "x" * (W.MAX_DESC + 1)}, {"model": "bad model"},
               {"model": "x\ny"}, {"tools": "Read"}, {"tools": ["bad tool"]}, {"tools": ["ok"] * (W.MAX_TOOLS + 1)},
               {"tools": [5]}, {"body": 5}, {"body": "x\x00y"}, {"body": "x" * (W.MAX_BODY + 1)}, "nope", None]
        for ch in bad:
            with self.assertRaises(W.EditError, msg=repr(ch)[:40]) as c:
                W.apply_changes(AGENT, ch)
            self.assertEqual(c.exception.status, 400)

    def test_file_without_frontmatter_is_refused(self):
        with self.assertRaises(W.EditError):
            W.apply_changes("just text\n", {"model": "x"})

    def test_newlines_in_description_are_collapsed_not_injected(self):
        out = W.apply_changes(AGENT, {"description": "one\ntwo: three\nmodel: evil"})
        self.assertEqual(keys(out)["model"], "sonnet")           # no second key smuggled in
        self.assertEqual(out.count("\nmodel:"), 1)

    def test_tool_names_are_deduplicated(self):
        out = W.apply_changes(AGENT, {"tools": ["A", "B", "A"]})
        self.assertIn("tools: A, B\n", out)

    def test_parser_unescapes_what_the_writer_escapes(self):
        self.assertEqual(keys('---\nname: x\ndescription: "a \\"q\\" b\\\\c"\n---\n')["description"], 'a "q" b\\c')
        self.assertEqual(keys("---\nname: x\ndescription: 'it''s'\n---\n")["description"], "it's")


class RoutingEditTests(unittest.TestCase):
    KEY = b"k" * 16
    TABLE = "# R\n\n| Work | Agent |\n|---|---|\n| Plan | `planner` |\n| Review | `reviewer` |\n\nafter\n"

    def test_row_added_to_the_agent_table(self):
        out = W.routing_add(self.TABLE, "Triage bugs", "triager")
        self.assertEqual(out, self.TABLE.replace("| Review | `reviewer` |\n", "| Review | `reviewer` |\n| Triage bugs | `triager` |\n"))

    def test_agent_column_first(self):
        t = "| Agent | Work |\n|---|---|\n| `a` | x |\n"
        self.assertIn("| `b` | Do it |", W.routing_add(t, "Do it", "b"))

    def test_extra_columns_stay_empty(self):
        t = "| Work | Notes | Agent |\n|---|---|---|\n| w | n | `a` |\n"
        self.assertIn("| Do it |  | `b` |", W.routing_add(t, "Do it", "b"))

    def test_no_table_appends_a_new_one(self):
        out = W.routing_add("# Notes\nsome text", "Do it", "b")
        self.assertTrue(out.startswith("# Notes\nsome text\n"))
        self.assertTrue(out.endswith("| Work | Agent |\n|---|---|\n| Do it | `b` |\n"))
        self.assertEqual([(r["work"], r["agents"]) for r in R.parse(out, "f")], [("Do it", ["b"])])

    def test_added_row_is_read_back_as_a_route(self):
        out = W.routing_add(self.TABLE, "Triage bugs", "triager")
        self.assertIn(("Triage bugs", ["triager"]), [(r["work"], r["agents"]) for r in R.parse(out, "f")])

    def test_bad_row_text_refused(self):
        for work, agent in (("a\\b", "x"), ("\\", "x"), ("ends with one\\", "x"), ("a\\|b", "x"), ("a|b", "x"), ("a`b", "x"), ("a\nb", "x"), ("", "x"), ("w" * 201, "x"), ("w", "bad name"),
                            ("w", "../x"), ("w", ""), ("w", "a" * 80), (5, "x"), ("w", None), ("w\x07", "x")):
            with self.assertRaises(W.EditError, msg=repr((work, agent))[:30]):
                W.routing_add(self.TABLE, work, agent)

    def test_remove_by_keyed_hash(self):
        line = "| Plan | `planner` |"
        out = W.routing_remove(self.TABLE, 5, R.line_hash(self.KEY, line), self.KEY)
        self.assertEqual(out, self.TABLE.replace(line + "\n", ""))

    def test_remove_refuses_a_changed_or_moved_line(self):
        h = R.line_hash(self.KEY, "| Plan | `planner` |")
        edited = self.TABLE.replace("Plan", "Plan!")
        with self.assertRaises(W.EditError) as c:
            W.routing_remove(edited, 5, h, self.KEY)
        self.assertEqual(c.exception.status, 409)
        with self.assertRaises(W.EditError):
            W.routing_remove(self.TABLE, 6, h, self.KEY)            # another line
        with self.assertRaises(W.EditError):
            W.routing_remove(self.TABLE, 99, h, self.KEY)           # no such line
        with self.assertRaises(W.EditError):
            W.routing_remove(self.TABLE, 5, h, b"z" * 16)           # a hash made with another key

    def test_remove_refuses_lines_that_are_not_routes(self):
        for n, line in ((1, "# R"), (3, "| Work | Agent |"), (4, "|---|---|"), (8, "after")):
            with self.assertRaises(W.EditError, msg=line):
                W.routing_remove(self.TABLE, n, R.line_hash(self.KEY, line), self.KEY)

    def test_remove_argument_types(self):
        for line, h in ((True, "x"), ("5", "x"), (5, 5), (5, None)):
            with self.assertRaises(W.EditError):
                W.routing_remove(self.TABLE, line, h, self.KEY)


class LayoutValidationTests(unittest.TestCase):
    def test_good(self):
        v = W.validate_layout({"pins": {"a": {"x": 1, "y": 2.54}}, "hidden": ["b", "b", "a"], "groups": {"a": "review"}})
        self.assertEqual(v["layout"], {"pins": {"a": {"x": 1.0, "y": 2.5}}, "hidden": ["a", "b"]})
        self.assertEqual(v["groups"], {"a": "review"})

    def test_groups_only_or_pins_only(self):
        self.assertIsNone(W.validate_layout({"groups": {"a": "plugin"}})["layout"])
        self.assertIsNone(W.validate_layout({"pins": {}, "hidden": []})["groups"])

    def test_bad(self):
        nan = float("nan")
        bad = [{}, {"pins": {"a": {"x": 1}}, "hidden": []}, {"pins": {"a": {"x": 1, "y": 2, "z": 3}}, "hidden": []},
               {"pins": {"a": {"x": True, "y": 2}}, "hidden": []}, {"pins": {"a": {"x": nan, "y": 2}}, "hidden": []},
               {"pins": {"a": {"x": 1e9, "y": 2}}, "hidden": []}, {"pins": {"../x": {"x": 1, "y": 2}}, "hidden": []},
               {"pins": {}, "hidden": ["bad name"]}, {"pins": {}, "hidden": "a"}, {"pins": [], "hidden": []},
               {"pins": {"a%d" % i: {"x": 1, "y": 1} for i in range(501)}, "hidden": []},
               {"groups": {"a": "nonsense"}}, {"groups": {"bad name": "main"}}, {"groups": []}]
        for op in bad:
            with self.assertRaises(W.EditError, msg=repr(op)[:50]):
                W.validate_layout(op)


class GitNoticeTests(unittest.TestCase):
    def test_notice_from_the_presence_of_a_repository_only(self):
        from unittest import mock
        with mock.patch("agentdeck.writes.os.path.exists", return_value=False):   # no .git anywhere above
            self.assertEqual(W.git_notice("/somewhere/x.md"), {"inRepo": False})
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "repo", ".git"))
            f = os.path.join(d, "repo", "agents", "a.md")
            os.makedirs(os.path.dirname(f))
            with open(f, "w") as fh:
                fh.write("x")
            idx = os.path.join(d, "repo", ".git", "index")
            with open(idx, "w") as fh:
                fh.write("i")
            os.utime(idx, (2000, 2000))
            os.utime(f, (1000, 1000))
            n = W.git_notice(f)
            self.assertEqual((n["inRepo"], n["repo"], n["mayHaveUncommitted"]), (True, "repo", False))
            os.utime(f, (3000, 3000))      # newer than the index: possibly modified since the last commit
            self.assertTrue(W.git_notice(f)["mayHaveUncommitted"])

    def test_git_is_never_run(self):
        import inspect
        src = inspect.getsource(W)
        self.assertNotIn("subprocess", src)
        self.assertNotIn("os.system", src)


class HashTests(unittest.TestCase):
    def test_hash(self):
        self.assertEqual(W.sha(None), "absent")
        self.assertEqual(W.sha(b""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
        self.assertNotEqual(W.sha(b"a"), W.sha(b"b"))

    def test_project_scope_is_the_store_scope(self):
        self.assertEqual(W.scope_id_for_cwd("/x/y"), S._scope_for("/x/y"))
        self.assertRegex(S._scope_for("/x/y"), r"^project:[0-9a-f]{16}$")
        self.assertNotEqual(S._scope_for("/x/y"), S._scope_for("/x/z"))


if __name__ == "__main__":
    unittest.main()
