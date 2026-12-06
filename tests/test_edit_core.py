import json
import os
import stat
import tempfile
import unittest
from unittest import mock

from agentdeck import writes as W
from agentdeck.config import DEFAULTS
from agentdeck.store import Store
from tests import fixtures as F

AGENT = "---\nname: alpha\ndescription: Alpha does things\ntools: Read\nmodel: sonnet\n---\n\nBody text.\n"
ROUTING = "# Routing\n\n| Work | Agent |\n|---|---|\n| Plan | `alpha` |\n| Review | `beta` |\n\nend\n"
HAS_FIFO = hasattr(os, "mkfifo")


def mkdir(p):
    os.makedirs(p, exist_ok=True)
    os.chmod(p, 0o755)
    return p


def write(p, text):
    mkdir(os.path.dirname(p))
    with open(p, "w") as fh:
        fh.write(text)
    return p


class EditorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.root = self.tmp.name
        os.chmod(r, 0o755)
        self.home = mkdir(os.path.join(r, "claude"))
        self.agents = mkdir(os.path.join(self.home, "agents"))
        write(os.path.join(self.agents, "alpha.md"), AGENT)
        write(os.path.join(self.agents, "beta.md"), AGENT.replace("alpha", "beta"))
        self.proj = mkdir(os.path.join(r, "proj"))
        mkdir(os.path.join(self.proj, ".claude", "agents"))
        write(os.path.join(self.proj, ".claude", "agents", "pa.md"), AGENT.replace("alpha", "pa"))
        self.session(self.proj, "s1")
        self.plugin = os.path.join(r, "plug")
        write(os.path.join(self.plugin, "agents", "lint.md"), "---\nname: lint\ndescription: Lints code\ntools: Bash\n---\nPlugin body.\n")
        write(os.path.join(self.home, "plugins", "installed_plugins.json"),
              json.dumps({"plugins": {"kit@m": [{"installPath": self.plugin}]}}))
        self.extra = mkdir(os.path.join(r, "extra"))
        write(os.path.join(self.extra, "ex.md"), AGENT.replace("alpha", "ex"))
        self.routing = write(os.path.join(r, "CLAUDE.md"), ROUTING)
        self.cfg_path = os.path.join(r, "cfg", "agentdeck.json")
        self.data = os.path.join(r, "data")
        self.cfg = dict(DEFAULTS, claude_home=self.home, routing_files=[self.routing], data_dir=self.data,
                        extra_agent_dirs=[self.extra])
        self.store = Store(self.cfg)
        self.now = [1900000000.0]
        self.ed = W.Editor(self.store, self.cfg, self.data, self.cfg_path, clock=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, cwd, sid):
        p = os.path.join(self.home, "projects", "-" + sid, sid + ".jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(json.dumps(F.user("hi", ts="2030-01-01T00:00:00.000Z", cwd=cwd)) + "\n")

    def target(self, name="alpha", scope="user"):
        return {"kind": "agent", "scope": scope, "name": name}

    def path(self, name="alpha"):
        return os.path.join(self.agents, name + ".md")

    def read(self, p):
        with open(p, "rb") as fh:
            return fh.read()

    def base(self, target):
        return self.ed.load(target)["hash"]

    def edit_op(self, changes, name="alpha"):
        t = self.target(name)
        return {"op": "edit", "target": t, "baseHash": self.base(t), "changes": changes}

    def go(self, op):
        return self.ed.apply(self.ed.preview(op)["review"])


class ResolveTests(EditorCase):
    def test_bad_names_refused(self):
        for name in ("../x", "a/b", "a b", ".hidden", "", "x" * 65, "a\x00b", 5, None, "kit:lint", "..", "a\\b", "~", "a/../b"):
            with self.assertRaises(W.EditError, msg=repr(name)) as c:
                self.ed.resolve(self.target(name))
            self.assertEqual(c.exception.status, 400)

    def test_odd_but_valid_names_stay_inside_the_agents_dir(self):
        for name in ("settings.json", "hooks", "a.b-c_d", "A1"):
            t = self.ed.resolve(self.target(name))
            self.assertEqual(os.path.dirname(t.path), self.agents)
            self.assertTrue(t.path.endswith(".md"))

    def test_bad_scopes_refused(self):
        for scope in ("", "global", "user/../x", "project:xyz", "plugin", "extra", "project:" + "0" * 16, None, 5):
            with self.assertRaises(W.EditError, msg=repr(scope)):
                self.ed.resolve(self.target("alpha", scope))

    def test_project_scope_resolves_to_that_projects_agents_dir(self):
        scope = W.scope_id_for_cwd(self.proj)
        t = self.ed.resolve(self.target("pa", scope))
        self.assertEqual(t.path, os.path.join(self.proj, ".claude", "agents", "pa.md"))

    def test_only_the_four_kinds_exist(self):
        for spec in ({"kind": "plugin"}, {"kind": "settings"}, {"kind": "hooks"}, {"kind": "file", "path": "/etc/passwd"}, {}, "x", None, 5):
            with self.assertRaises(W.EditError, msg=repr(spec)):
                self.ed.resolve(spec)
        self.assertEqual(self.ed.resolve({"kind": "config"}).path, self.cfg_path)
        self.assertEqual(self.ed.resolve({"kind": "routing", "index": 0}).path, self.routing)

    def test_a_client_supplied_path_is_ignored(self):
        t = self.ed.resolve({"kind": "agent", "scope": "user", "name": "alpha", "path": "/etc/passwd", "dir": "/etc"})
        self.assertEqual(t.path, self.path())
        t = self.ed.resolve({"kind": "routing", "index": 0, "path": "/etc/passwd"})
        self.assertEqual(t.path, self.routing)

    def test_routing_index_checked(self):
        for i in (-1, 1, 99, True, "0", None, 0.0):
            with self.assertRaises(W.EditError, msg=repr(i)):
                self.ed.resolve({"kind": "routing", "index": i})

    def test_only_user_and_project_agents_are_listed_as_editable(self):
        ed = {a["name"]: a for a in self.ed.listing()["agents"]}
        self.assertTrue(ed["alpha"]["editable"] and ed["pa"]["editable"])
        self.assertFalse(ed["kit:lint"]["editable"])      # plugin: copy it, never edit it
        self.assertFalse(ed["ex"]["editable"])            # extra dirs may be a plugin's: read-only too
        self.assertEqual(ed["alpha"]["file"], "alpha")


class PlaceGuardTests(EditorCase):
    def test_symlink_to_a_file_elsewhere_is_refused(self):
        outside = write(os.path.join(self.root, "outside.md"), AGENT)
        os.unlink(self.path("beta"))
        os.symlink(outside, self.path("beta"))
        with self.assertRaises(W.EditError) as c:
            self.ed.load(self.target("beta"))
        self.assertEqual(c.exception.status, 403)
        self.assertEqual(self.read(outside), AGENT.encode())

    def test_symlink_to_a_sibling_is_refused(self):
        os.unlink(self.path("beta"))
        os.symlink(self.path("alpha"), self.path("beta"))
        with self.assertRaises(W.EditError):
            self.ed.load(self.target("beta"))

    def test_writing_through_a_symlink_swapped_in_after_review_is_refused(self):
        outside = write(os.path.join(self.root, "outside.md"), AGENT)
        rv = self.ed.preview(self.edit_op({"model": "opus"}))["review"]
        os.unlink(self.path("alpha"))
        os.symlink(outside, self.path("alpha"))
        with self.assertRaises(W.EditError):
            self.ed.apply(rv)
        self.assertEqual(self.read(outside), AGENT.encode())

    def test_directory_writable_by_others_is_refused(self):
        for mode in (0o775, 0o757, 0o777):
            os.chmod(self.agents, mode)
            with self.assertRaises(W.EditError, msg=oct(mode)) as c:
                self.ed.load(self.target())
            self.assertEqual(c.exception.status, 403)
        os.chmod(self.agents, 0o755)
        self.assertTrue(self.ed.load(self.target())["exists"])

    def test_directory_owned_by_someone_else_is_refused(self):
        with mock.patch("agentdeck.writes.os.getuid", return_value=os.getuid() + 1):
            with self.assertRaises(W.EditError):
                self.ed.load(self.target())

    @unittest.skipUnless(HAS_FIFO, "needs os.mkfifo")
    def test_a_fifo_is_not_a_plain_file(self):
        os.mkfifo(self.path("pipe"))
        with self.assertRaises(W.EditError):
            self.ed.load(self.target("pipe"))

    def test_invalid_utf8_and_huge_files_are_refused(self):
        with open(self.path("beta"), "wb") as fh:
            fh.write(b"---\nname: b\n---\n\xff\xfe\n")
        with self.assertRaises(W.EditError) as c:
            self.ed.load(self.target("beta"))
        self.assertEqual(c.exception.status, 415)
        with open(self.path("beta"), "w") as fh:
            fh.write("x" * (W.MAX_FILE + 10))
        with self.assertRaises(W.EditError) as c:
            self.ed.load(self.target("beta"))
        self.assertEqual(c.exception.status, 413)

    def test_missing_file_loads_as_absent(self):
        d = self.ed.load(self.target("nope"))
        self.assertEqual((d["exists"], d["hash"]), (False, "absent"))

    def test_load_returns_parsed_fields(self):
        f = self.ed.load(self.target())["fields"]
        self.assertEqual((f["name"], f["description"], f["model"], f["tools"], f["body"]),
                         ("alpha", "Alpha does things", "sonnet", ["Read"], "\nBody text.\n"))


class ReviewApplyTests(EditorCase):
    def test_apply_writes_exactly_the_reviewed_bytes(self):
        pv = self.ed.preview(self.edit_op({"model": "opus", "body": "New body"}))
        self.assertEqual(self.read(self.path()), AGENT.encode())           # preview wrote nothing
        res = self.ed.apply(pv["review"])
        expected = W.apply_changes(AGENT, {"model": "opus", "body": "New body"}).encode()
        self.assertEqual(self.read(self.path()), expected)
        self.assertEqual(res["hash"], W.sha(expected))

    def test_preview_diff_and_counts(self):
        pv = self.ed.preview(self.edit_op({"model": "opus"}))
        self.assertIn("-model: sonnet", pv["diff"])
        self.assertIn("+model: opus", pv["diff"])
        self.assertEqual((pv["added"], pv["removed"], pv["noChange"]), (1, 1, False))

    def test_a_review_is_single_use_and_unknown_ids_are_refused(self):
        rv = self.ed.preview(self.edit_op({"model": "opus"}))["review"]
        self.ed.apply(rv)
        for bad in (rv, "nope", "", None, 5, ["x"]):
            with self.assertRaises(W.EditError, msg=repr(bad)) as c:
                self.ed.apply(bad)
            self.assertEqual(c.exception.status, 410)

    def test_reviews_expire(self):
        rv = self.ed.preview(self.edit_op({"model": "opus"}))["review"]
        self.now[0] += W.REVIEW_TTL + 1
        with self.assertRaises(W.EditError) as c:
            self.ed.apply(rv)
        self.assertEqual(c.exception.status, 410)
        self.assertEqual(self.read(self.path()), AGENT.encode())

    def test_pending_reviews_are_bounded_and_the_oldest_goes_first(self):
        first = self.ed.preview(self.edit_op({"model": "m0"}))["review"]
        for i in range(W.MAX_PENDING):
            self.now[0] += 1
            self.ed.preview(self.edit_op({"model": "m%d" % (i + 1)}))
        self.assertLessEqual(len(self.ed.reviews), W.MAX_PENDING)
        with self.assertRaises(W.EditError):
            self.ed.apply(first)

    def test_no_change_preview_applies_nothing_and_makes_no_backup(self):
        pv = self.ed.preview(self.edit_op({"model": "sonnet"}))
        self.assertTrue(pv["noChange"])
        res = self.ed.apply(pv["review"])
        self.assertTrue(res["unchanged"])
        self.assertFalse(os.path.exists(os.path.join(self.data, "backups")))

    def test_stale_base_hash_is_a_conflict_with_the_current_file(self):
        op = self.edit_op({"model": "opus"})
        with open(self.path(), "w") as fh:
            fh.write(AGENT + "changed elsewhere\n")
        with self.assertRaises(W.EditError) as c:
            self.ed.preview(op)
        e = c.exception
        self.assertEqual(e.status, 409)
        self.assertTrue(e.extra["reload"])
        self.assertEqual(e.extra["content"], AGENT + "changed elsewhere\n")
        self.assertEqual(e.extra["currentHash"], W.sha((AGENT + "changed elsewhere\n").encode()))

    def test_file_changed_between_review_and_save_is_refused_and_left_alone(self):
        rv = self.ed.preview(self.edit_op({"model": "opus"}))["review"]
        with open(self.path(), "w") as fh:
            fh.write("edited by someone else\n")
        with self.assertRaises(W.EditError) as c:
            self.ed.apply(rv)
        self.assertEqual(c.exception.status, 409)
        self.assertEqual(self.read(self.path()), b"edited by someone else\n")
        self.assertFalse(os.path.exists(os.path.join(self.data, "backups")))

    def test_base_hash_is_required(self):
        for h in (None, 5, [], {}):
            op = self.edit_op({"model": "opus"})
            op["baseHash"] = h
            with self.assertRaises(W.EditError, msg=repr(h)) as c:
                self.ed.preview(op)
            self.assertEqual(c.exception.status, 400)
        op = self.edit_op({"model": "opus"})
        del op["baseHash"]
        with self.assertRaises(W.EditError):
            self.ed.preview(op)

    def test_unknown_ops_and_shapes(self):
        for op in ({}, {"op": 5}, {"op": "format_disk"}, {"op": "_plan_edit"}, {"op": "apply"}, "x", None, []):
            with self.assertRaises(W.EditError, msg=repr(op)):
                self.ed.preview(op)

    def test_edit_refuses_non_agent_targets(self):
        for t in ({"kind": "config"}, {"kind": "routing", "index": 0}):
            with self.assertRaises(W.EditError):
                self.ed.preview({"op": "edit", "target": t, "baseHash": "absent", "changes": {"model": "x"}})

    def test_git_notice_is_in_the_preview(self):
        os.makedirs(os.path.join(self.root, ".git"))
        self.assertTrue(self.ed.preview(self.edit_op({"model": "opus"}))["git"]["inRepo"])


class CreateDuplicateTests(EditorCase):
    def test_create_from_template(self):
        op = {"op": "create", "template": "reviewer", "target": self.target("fresh")}
        self.go(op)
        text = self.read(self.path("fresh")).decode()
        self.assertTrue(text.startswith("---\nname: fresh\n"))
        self.assertEqual(self.ed.load(self.target("fresh"))["fields"]["name"], "fresh")
        self.assertEqual(os.stat(self.path("fresh")).st_mode & 0o777, 0o644)
        self.assertFalse(os.path.exists(os.path.join(self.data, "backups")))      # nothing was overwritten

    def test_create_never_overwrites(self):
        with self.assertRaises(W.EditError) as c:
            self.ed.preview({"op": "create", "template": "blank", "target": self.target("alpha")})
        self.assertEqual(c.exception.status, 409)
        self.assertEqual(self.read(self.path()), AGENT.encode())

    def test_create_refuses_a_file_that_appeared_after_review(self):
        rv = self.ed.preview({"op": "create", "template": "blank", "target": self.target("late")})["review"]
        write(self.path("late"), "someone was faster\n")
        with self.assertRaises(W.EditError) as c:
            self.ed.apply(rv)
        self.assertEqual(c.exception.status, 409)
        self.assertEqual(self.read(self.path("late")), b"someone was faster\n")

    def test_create_when_the_link_step_loses_a_race(self):
        rv = self.ed.preview({"op": "create", "template": "blank", "target": self.target("racy")})["review"]
        with mock.patch("agentdeck.writes.os.link", side_effect=FileExistsError):
            with self.assertRaises(W.EditError) as c:
                self.ed.apply(rv)
        self.assertEqual(c.exception.status, 409)
        self.assertFalse(os.path.exists(self.path("racy")))
        self.assertEqual([n for n in os.listdir(self.agents) if n.startswith(".agentdeck-tmp")], [])

    def test_template_and_description_validated(self):
        for tpl in ("nope", "../x", 5):
            with self.assertRaises(W.EditError, msg=repr(tpl)):
                self.ed.preview({"op": "create", "template": tpl, "target": self.target("t1")})
        with self.assertRaises(W.EditError):
            self.ed.preview({"op": "create", "template": "blank", "description": "x" * 2000, "target": self.target("t1")})

    def test_description_with_yaml_trouble_is_quoted(self):
        self.go({"op": "create", "template": "blank", "description": "Does: things # and more", "target": self.target("q1")})
        self.assertEqual(self.ed.load(self.target("q1"))["fields"]["description"], "Does: things # and more")

    def test_create_in_a_project_makes_its_agents_dir(self):
        p2 = mkdir(os.path.join(self.root, "proj2"))
        mkdir(os.path.join(p2, ".claude"))
        self.session(p2, "s2")
        scope = W.scope_id_for_cwd(p2)
        self.go({"op": "create", "template": "blank", "target": self.target("pn", scope)})
        self.assertTrue(os.path.isfile(os.path.join(p2, ".claude", "agents", "pn.md")))

    def test_create_never_makes_a_missing_claude_dir(self):
        p3 = mkdir(os.path.join(self.root, "proj3"))
        self.session(p3, "s3")
        with self.assertRaises(W.EditError):
            self.go({"op": "create", "template": "blank", "target": self.target("pn", W.scope_id_for_cwd(p3))})
        self.assertFalse(os.path.exists(os.path.join(p3, ".claude")))

    def test_duplicate_a_plugin_agent_becomes_a_user_agent(self):
        self.go({"op": "duplicate", "source": {"name": "kit:lint", "source": "plugin", "scope": None}, "newName": "mylint"})
        text = self.read(self.path("mylint")).decode()
        self.assertEqual(text, "---\nname: mylint\ndescription: Lints code\ntools: Bash\n---\nPlugin body.\n")
        self.assertTrue(os.path.isfile(os.path.join(self.plugin, "agents", "lint.md")))      # the plugin file is untouched
        self.assertEqual(self.read(os.path.join(self.plugin, "agents", "lint.md")).decode().count("name: lint"), 1)

    def test_duplicate_a_project_agent_and_a_builtin(self):
        scope = W.scope_id_for_cwd(self.proj)
        self.go({"op": "duplicate", "source": {"name": "pa", "source": "project", "scope": scope}, "newName": "pa2"})
        self.assertIn("name: pa2\n", self.read(self.path("pa2")).decode())
        self.go({"op": "duplicate", "source": {"name": "Explore", "source": "builtin", "scope": None}, "newName": "myexplore"})
        self.assertTrue(self.read(self.path("myexplore")).decode().startswith("---\nname: myexplore\n"))

    def test_duplicate_refusals(self):
        src = {"name": "kit:lint", "source": "plugin", "scope": None}
        with self.assertRaises(W.EditError) as c:
            self.ed.preview({"op": "duplicate", "source": src, "newName": "alpha"})
        self.assertEqual(c.exception.status, 409)
        for bad in ({"name": "nobody", "source": "user", "scope": "user"}, {"name": "kit:lint", "source": "user", "scope": None},
                    {"name": "kit:lint", "source": "plugin", "scope": "user"}):
            with self.assertRaises(W.EditError) as c:
                self.ed.preview({"op": "duplicate", "source": bad, "newName": "zz"})
            self.assertEqual(c.exception.status, 404)
        for bad in ("../x", "", None, "a b"):
            with self.assertRaises(W.EditError):
                self.ed.preview({"op": "duplicate", "source": src, "newName": bad})
        for src_bad in ("x", None, {"name": 5, "source": "user"}, {}):
            with self.assertRaises(W.EditError):
                self.ed.preview({"op": "duplicate", "source": src_bad, "newName": "zz"})


class BackupTrashTests(EditorCase):
    def test_backup_holds_the_old_bytes_with_private_permissions(self):
        res = self.go(self.edit_op({"model": "opus"}))
        bpath = os.path.join(self.data, "backups", res["backup"])
        self.assertEqual(self.read(bpath), AGENT.encode())
        for d in (self.data, os.path.join(self.data, "backups"), os.path.dirname(bpath)):
            self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700, d)
        self.assertEqual(stat.S_IMODE(os.stat(bpath).st_mode), 0o600)

    def test_two_saves_in_one_second_get_separate_backups(self):
        a = self.go(self.edit_op({"model": "m1"}))["backup"]
        b = self.go(self.edit_op({"model": "m2"}))["backup"]
        self.assertNotEqual(a, b)
        self.assertEqual(self.read(os.path.join(self.data, "backups", b)), W.apply_changes(AGENT, {"model": "m1"}).encode())

    def test_if_the_backup_cannot_be_made_nothing_changes(self):
        with open(self.data, "w") as fh:          # the data dir path is a plain file
            fh.write("in the way")
        with self.assertRaises(W.EditError) as c:
            self.go(self.edit_op({"model": "opus"}))
        self.assertEqual(c.exception.status, 500)
        self.assertEqual(self.read(self.path()), AGENT.encode())

    def test_delete_moves_to_trash_after_a_backup(self):
        res = self.go({"op": "delete", "target": self.target(), "baseHash": self.base(self.target())})
        self.assertFalse(os.path.exists(self.path()))
        self.assertTrue(res["trashed"])
        self.assertEqual(self.read(os.path.join(self.data, "backups", res["backup"])), AGENT.encode())
        item = self.ed.trash_list()[0]
        self.assertEqual((item["name"], item["scope"], item["taken"], item["size"]), ("alpha", "user", False, len(AGENT)))
        tdir = os.path.join(self.data, "trash", item["id"])
        self.assertEqual(self.read(os.path.join(tdir, "file")), AGENT.encode())
        self.assertEqual(stat.S_IMODE(os.stat(tdir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(tdir, "file")).st_mode), 0o600)

    def test_failed_backup_or_trash_leaves_the_file(self):
        op = {"op": "delete", "target": self.target(), "baseHash": self.base(self.target())}
        os.makedirs(self.data)
        with open(os.path.join(self.data, "trash"), "w") as fh:      # the trash path is a plain file
            fh.write("x")
        with self.assertRaises(W.EditError) as c:
            self.go(op)
        self.assertEqual(c.exception.status, 500)
        self.assertEqual(self.read(self.path()), AGENT.encode())

    def deleted(self, name="alpha"):
        self.go({"op": "delete", "target": self.target(name), "baseHash": self.base(self.target(name))})
        return self.ed.trash_list()[0]["id"]

    def test_restore_brings_the_same_bytes_back_and_empties_the_trash_entry(self):
        tid = self.deleted()
        self.go({"op": "restore", "trashId": tid})
        self.assertEqual(self.read(self.path()), AGENT.encode())
        self.assertEqual(self.ed.trash_list(), [])
        self.assertFalse(os.path.exists(os.path.join(self.data, "trash", tid)))

    def test_restore_is_refused_when_the_path_is_taken(self):
        tid = self.deleted()
        write(self.path(), "new file with the old name\n")
        self.assertTrue(self.ed.trash_list()[0]["taken"])
        with self.assertRaises(W.EditError) as c:
            self.ed.preview({"op": "restore", "trashId": tid})
        self.assertEqual(c.exception.status, 409)
        self.assertEqual(self.read(self.path()), b"new file with the old name\n")

    def test_restore_loses_a_race_cleanly(self):
        tid = self.deleted()
        rv = self.ed.preview({"op": "restore", "trashId": tid})["review"]
        write(self.path(), "arrived meanwhile\n")
        with self.assertRaises(W.EditError):
            self.ed.apply(rv)
        self.assertEqual(self.read(self.path()), b"arrived meanwhile\n")
        self.assertTrue(os.path.isdir(os.path.join(self.data, "trash", tid)))     # still restorable

    def test_trash_ids_are_validated(self):
        for tid in ("../x", "", "abc", "20260101T000000Z-zzzzzzzz", 5, None, "../../etc/passwd", "20260101T000000Z-abcdef12/../x"):
            with self.assertRaises(W.EditError, msg=repr(tid)) as c:
                self.ed.preview({"op": "restore", "trashId": tid})
            self.assertEqual(c.exception.status, 400)
        with self.assertRaises(W.EditError) as c:
            self.ed.preview({"op": "restore", "trashId": "20260101T000000Z-abcdef12"})
        self.assertEqual(c.exception.status, 404)

    def plant_trash(self, meta, data=b"x"):
        tid = "20260101T000000Z-abcdef12"
        d = os.path.join(self.data, "trash", tid)
        os.makedirs(d, 0o700)
        with open(os.path.join(d, "file"), "wb") as fh:
            fh.write(data)
        with open(os.path.join(d, "meta.json"), "w") as fh:
            fh.write(meta if isinstance(meta, str) else json.dumps(meta))
        return tid

    def test_a_tampered_trash_entry_cannot_aim_outside_the_agent_dirs(self):
        for meta in ({"kind": "agent", "scope": "user", "name": "../../etc/x"}, {"kind": "agent", "scope": "/etc", "name": "x"},
                     {"kind": "agent", "scope": "project:" + "1" * 16, "name": "x"}, {"kind": "agent", "scope": "user", "name": "a/b"},
                     {"kind": "routing", "scope": "routing:0", "name": "CLAUDE.md"}, {"kind": "agent", "scope": 5, "name": "x"},
                     {"kind": "agent", "scope": "user", "name": 5}, "not json", "[]"):
            tid = self.plant_trash(meta)
            with self.assertRaises(W.EditError, msg=str(meta)[:40]):
                self.ed.preview({"op": "restore", "trashId": tid})
            self.ed._trash_drop(tid)
        self.assertEqual(self.ed.trash_list(), [])

    def test_only_agent_files_can_be_deleted(self):
        for t in ({"kind": "config"}, {"kind": "routing", "index": 0}):
            with self.assertRaises(W.EditError):
                self.ed.preview({"op": "delete", "target": t, "baseHash": "absent"})

    def test_listing_shows_trash_and_backups(self):
        self.deleted()
        out = self.ed.listing()
        self.assertEqual(len(out["trash"]), 1)
        self.assertEqual(len(out["backups"]), 1)
        self.assertEqual([t["id"] for t in out["templates"]], ["blank", "reviewer", "orchestrator"])


class AtomicWriteTests(EditorCase):
    def test_temp_file_in_the_same_directory_fsync_and_rename(self):
        calls, syncs = [], []
        real_replace, real_fsync = os.replace, os.fsync
        with mock.patch("agentdeck.writes.os.replace", lambda a, b, **kw: (calls.append((a, b, kw)), real_replace(a, b, **kw))[1]), \
                mock.patch("agentdeck.writes.os.fsync", lambda fd: (syncs.append(fd), real_fsync(fd))[1]):
            self.go(self.edit_op({"model": "opus"}))
        self.assertEqual(len(calls), 1)
        src, dst, kw = calls[0]
        self.assertEqual((os.path.dirname(src), os.path.dirname(dst)), ("", ""))      # bare names, relative to one folder fd
        self.assertEqual(kw["src_dir_fd"], kw["dst_dir_fd"])                         # the same folder, for both ends
        self.assertTrue(src.startswith(".agentdeck-tmp-"))
        self.assertGreaterEqual(len(syncs), 3)              # the backup, the temp file, then the directory
        self.assertEqual([n for n in os.listdir(self.agents) if n.startswith(".agentdeck-tmp")], [])

    def test_failure_before_the_rename_leaves_the_original_and_no_temp_file(self):
        rv = self.ed.preview(self.edit_op({"model": "opus"}))["review"]
        with mock.patch("agentdeck.writes.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.ed.apply(rv)
        self.assertEqual(self.read(self.path()), AGENT.encode())
        self.assertEqual([n for n in os.listdir(self.agents) if n.startswith(".agentdeck-tmp")], [])

    def test_failure_while_writing_leaves_the_original_and_no_temp_file(self):
        rv = self.ed.preview(self.edit_op({"model": "opus"}))["review"]
        with mock.patch("agentdeck.writes.os.fchmod", side_effect=OSError("io error")):   # raised while the temp file is open
            with self.assertRaises(OSError):
                self.ed.apply(rv)
        self.assertEqual(self.read(self.path()), AGENT.encode())
        self.assertEqual([n for n in os.listdir(self.agents) if n.startswith(".agentdeck-tmp")], [])

    def test_file_mode_is_preserved(self):
        os.chmod(self.path(), 0o640)
        self.go(self.edit_op({"model": "opus"}))
        self.assertEqual(stat.S_IMODE(os.stat(self.path()).st_mode), 0o640)

    def test_content_is_never_written_in_place(self):
        ino = os.stat(self.path()).st_ino
        self.go(self.edit_op({"model": "opus"}))
        self.assertNotEqual(os.stat(self.path()).st_ino, ino)   # a new file was renamed over the old one


class DirFdTests(EditorCase):
    """Every read, write, rename and unlink goes through one folder descriptor, so swapping a parent
    folder for a link after the check cannot redirect a write."""

    def swap_agents_for_a_link(self):
        evil = mkdir(os.path.join(self.root, "evil"))
        moved = os.path.join(self.home, "agents.moved")
        os.rename(self.agents, moved)          # the folder the writer already holds a descriptor for
        os.symlink(evil, self.agents)          # the old path now leads somewhere else
        return evil, moved

    def test_a_parent_swapped_for_a_link_before_the_rename_cannot_redirect_the_write(self):
        rv = self.ed.preview(self.edit_op({"model": "opus"}))["review"]
        real = os.replace
        holder = {}

        def swap_then_replace(a, b, **kw):
            holder["evil"], holder["moved"] = self.swap_agents_for_a_link()
            return real(a, b, **kw)

        with mock.patch("agentdeck.writes.os.replace", swap_then_replace):
            self.ed.apply(rv)
        self.assertEqual(os.listdir(holder["evil"]), [])                                   # nothing landed there
        self.assertIn(b"model: opus", self.read(os.path.join(holder["moved"], "alpha.md")))   # it went to the real folder
        self.assertEqual([n for n in os.listdir(holder["moved"]) if n.startswith(".agentdeck-tmp")], [])

    def test_a_parent_swapped_after_the_read_cannot_redirect_the_delete(self):
        op = {"op": "delete", "target": self.target(), "baseHash": self.base(self.target())}
        rv = self.ed.preview(op)["review"]
        real = W.Editor._read_in
        holder = {}

        def swap_after_read(ed, dfd, t):
            out = real(ed, dfd, t)
            holder["evil"], holder["moved"] = self.swap_agents_for_a_link()
            write(os.path.join(holder["evil"], "alpha.md"), "innocent bystander\n")
            return out

        with mock.patch.object(W.Editor, "_read_in", swap_after_read):
            self.ed.apply(rv)
        self.assertEqual(self.read(os.path.join(holder["evil"], "alpha.md")), b"innocent bystander\n")   # not deleted
        self.assertFalse(os.path.exists(os.path.join(holder["moved"], "alpha.md")))                      # the real one was

    def test_open_dir_nofollow_refuses_links_anywhere_in_the_path(self):
        base = os.path.realpath(self.root)          # no links of its own in the path (macOS /var is one)
        real = mkdir(os.path.join(base, "real"))
        mkdir(os.path.join(real, "sub"))
        link = os.path.join(base, "link")
        os.symlink(real, link)
        fd = W.open_dir_nofollow(os.path.join(real, "sub"))
        try:
            self.assertEqual(os.fstat(fd).st_ino, os.stat(os.path.join(real, "sub")).st_ino)
        finally:
            os.close(fd)
        for bad in (link, os.path.join(link, "sub")):
            with self.assertRaises(OSError, msg=bad):
                W.open_dir_nofollow(bad)
        with self.assertRaises(FileNotFoundError):
            W.open_dir_nofollow(os.path.join(real, "missing"))
        with self.assertRaises(OSError):
            W.open_dir_nofollow("relative/path")

    def test_a_file_turned_into_a_link_between_read_and_write_is_refused(self):
        outside = write(os.path.join(self.root, "outside.md"), "outside\n")
        rv = self.ed.preview(self.edit_op({"model": "opus"}))["review"]
        real = W.Editor._read_in

        def read_then_link(ed, dfd, t):
            out = real(ed, dfd, t)
            os.unlink(self.path())
            os.symlink(outside, self.path())
            return out

        with mock.patch.object(W.Editor, "_read_in", read_then_link):
            with self.assertRaises(W.EditError) as c:
                self.ed.apply(rv)
        self.assertEqual(c.exception.status, 403)
        self.assertEqual(self.read(outside), b"outside\n")

    def test_the_folder_checks_run_on_the_descriptor(self):
        os.chmod(self.agents, 0o777)
        rv = None
        with self.assertRaises(W.EditError):
            rv = self.ed.preview(self.edit_op({"model": "opus"}))
        self.assertIsNone(rv)


class RoutingPathTests(EditorCase):
    def resolve_file(self, path):
        self.cfg["routing_files"] = [path]
        return self.ed.resolve({"kind": "routing", "index": 0})

    def test_only_plain_md_files_outside_plugins_and_hooks_are_accepted(self):
        for ok in ("CLAUDE.md", "notes.md", "CLAUDE.MD"):
            self.assertEqual(self.resolve_file(os.path.join(self.root, ok)).path, os.path.join(self.root, ok))
        sub = mkdir(os.path.join(self.root, "proj-notes"))
        self.assertTrue(self.resolve_file(os.path.join(sub, "CLAUDE.md")))

    def test_other_files_are_refused(self):
        for name in ("settings.json", "settings.local.json", "notes.txt", ".md", "noext", "CLAUDE.md.bak", "hooks.json", "x.markdown"):
            with self.assertRaises(W.EditError, msg=name) as c:
                self.resolve_file(os.path.join(self.root, name))
            self.assertEqual(c.exception.status, 403)

    def test_plugin_and_hook_paths_are_refused(self):
        for parts in (("claude", "plugins", "x", "CLAUDE.md"), ("hooks", "CLAUDE.md"), ("Plugins", "CLAUDE.md"),
                      ("a", "HOOKS", "b", "n.md"), ("plug", "CLAUDE.md"), ("plug", "agents", "lint.md"), ("claude", "hooks", "n.md")):
            with self.assertRaises(W.EditError, msg="/".join(parts)):
                self.resolve_file(os.path.join(self.root, *parts))

    def test_a_link_cannot_smuggle_a_forbidden_target_in_under_a_good_name(self):
        write(os.path.join(self.root, "settings.json"), "{}")
        os.symlink(os.path.join(self.root, "settings.json"), os.path.join(self.root, "LINK.md"))
        write(os.path.join(self.plugin, "agents", "p.md"), "x")
        os.symlink(os.path.join(self.plugin, "agents", "p.md"), os.path.join(self.root, "L2.md"))
        for name in ("LINK.md", "L2.md"):
            with self.assertRaises(W.EditError, msg=name):
                self.resolve_file(os.path.join(self.root, name))

    def test_listing_and_editing_a_refused_file_do_nothing(self):
        self.cfg["routing_files"] = [os.path.join(self.root, "settings.json")]
        write(self.cfg["routing_files"][0], '{"hooks": {}}')
        with self.assertRaises(W.EditError):
            self.ed.load({"kind": "routing", "index": 0})
        with self.assertRaises(W.EditError):
            self.ed.preview({"op": "routing_add", "target": {"kind": "routing", "index": 0}, "baseHash": "x", "work": "a", "agent": "b"})
        self.assertEqual(self.read(self.cfg["routing_files"][0]), b'{"hooks": {}}')


class RoutingAndLayoutApplyTests(EditorCase):
    def rt(self):
        return {"kind": "routing", "index": 0}

    def test_add_a_route(self):
        self.go({"op": "routing_add", "target": self.rt(), "baseHash": self.base(self.rt()), "work": "Triage", "agent": "alpha"})
        self.assertEqual(self.read(self.routing).decode(), ROUTING.replace("| Review | `beta` |\n", "| Review | `beta` |\n| Triage | `alpha` |\n"))

    def test_add_to_a_missing_routing_file_creates_it(self):
        self.cfg["routing_files"].append(os.path.join(self.root, "NEW.md"))
        t = {"kind": "routing", "index": 1}
        self.go({"op": "routing_add", "target": t, "baseHash": "absent", "work": "Do", "agent": "alpha"})
        self.assertIn("| Do | `alpha` |", self.read(os.path.join(self.root, "NEW.md")).decode())

    def test_remove_a_route_by_its_keyed_hash(self):
        from agentdeck import routing as R
        h = R.line_hash(self.ed.line_key, "| Plan | `alpha` |")
        self.go({"op": "routing_remove", "target": self.rt(), "baseHash": self.base(self.rt()), "line": 5, "hash": h})
        self.assertEqual(self.read(self.routing).decode(), ROUTING.replace("| Plan | `alpha` |\n", ""))

    def test_remove_refuses_a_line_that_changed(self):
        from agentdeck import routing as R
        h = R.line_hash(self.ed.line_key, "| Plan | `alpha` |")
        base = self.base(self.rt())
        write(self.routing, ROUTING.replace("Plan", "Plan2"))
        with self.assertRaises(W.EditError):
            self.ed.preview({"op": "routing_remove", "target": self.rt(), "baseHash": W.sha(self.read(self.routing)), "line": 5, "hash": h})
        with self.assertRaises(W.EditError) as c:
            self.ed.preview({"op": "routing_remove", "target": self.rt(), "baseHash": base, "line": 5, "hash": h})
        self.assertEqual(c.exception.status, 409)

    def test_routing_ops_refuse_agent_targets(self):
        with self.assertRaises(W.EditError):
            self.ed.preview({"op": "routing_add", "target": self.target(), "baseHash": "x", "work": "a", "agent": "b"})

    def layout(self, **kw):
        op = {"op": "layout", "baseHash": self.base({"kind": "config"})}
        op.update(kw)
        return self.go(op)

    def test_layout_creates_a_private_config_and_updates_the_running_server(self):
        self.layout(pins={"alpha": {"x": 5, "y": 6}}, hidden=["beta"], groups={"alpha": "review"})
        data = json.loads(self.read(self.cfg_path))
        self.assertEqual(data, {"graph_layout": {"pins": {"alpha": {"x": 5.0, "y": 6.0}}, "hidden": ["beta"]},
                                "agent_groups": {"alpha": "review"}})
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.cfg_path)).st_mode), 0o700)
        self.assertEqual(self.cfg["graph_layout"]["hidden"], ["beta"])
        self.assertEqual(self.cfg["agent_groups"], {"alpha": "review"})

    def test_layout_keeps_every_other_key_and_backs_up_the_old_file(self):
        os.makedirs(os.path.dirname(self.cfg_path))
        os.chmod(os.path.dirname(self.cfg_path), 0o700)
        old = {"port": 9001, "boards": [], "my_note": "keep"}
        write(self.cfg_path, json.dumps(old))
        res = self.layout(groups={"alpha": "bridge"})
        data = json.loads(self.read(self.cfg_path))
        self.assertEqual((data["port"], data["boards"], data["my_note"]), (9001, [], "keep"))
        self.assertEqual(json.loads(self.read(os.path.join(self.data, "backups", res["backup"]))), old)
        self.assertNotIn("graph_layout", data)               # groups only: the layout was not touched

    def test_layout_refuses_a_broken_existing_config(self):
        os.makedirs(os.path.dirname(self.cfg_path))
        os.chmod(os.path.dirname(self.cfg_path), 0o700)
        for text in ("not json", "[1, 2]", json.dumps({"port": "bad"})):
            write(self.cfg_path, text)
            with self.assertRaises(W.EditError, msg=text) as c:
                self.ed.preview({"op": "layout", "baseHash": W.sha(text.encode()), "groups": {"a": "review"}})
            self.assertEqual(c.exception.status, 400)
            self.assertEqual(self.read(self.cfg_path).decode(), text)

    def test_layout_conflict_when_the_config_changed(self):
        base = self.base({"kind": "config"})
        os.makedirs(os.path.dirname(self.cfg_path))
        os.chmod(os.path.dirname(self.cfg_path), 0o700)
        write(self.cfg_path, "{}")
        with self.assertRaises(W.EditError) as c:
            self.ed.preview({"op": "layout", "baseHash": base, "groups": {"a": "review"}})
        self.assertEqual(c.exception.status, 409)


if __name__ == "__main__":
    unittest.main()
