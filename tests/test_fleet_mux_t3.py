"""The T3 Code backend: a terminal harness's command line becomes a T3 thread (provider, model,
effort, first instruction), each worktree becomes a T3 project, status means what herdr's words
mean, and fleet remembers the projects it made so it can list their threads."""
import json, os, stat, subprocess, sys, tempfile, unittest
from unittest import mock

BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin")
sys.path.insert(0, BIN)
import fleet_mux  # noqa: E402
from system_path import SYSTEM_PATH  # noqa: E402


class Launch(unittest.TestCase):
    def test_claude_flags_become_model_effort_and_message(self):
        self.assertEqual(fleet_mux.t3_launch("claude", ["claude", "--dangerously-skip-permissions", "--model", "opus",
                                                         "--effort=high", "fix the login test"]),
                         ("claudeAgent", "opus", {"effort": "high"}, "fix the login test"))

    def test_codex_effort_rides_on_config(self):
        self.assertEqual(fleet_mux.t3_launch("codex", ["codex", "-m", "gpt-6-astra", "-c",
                                                        'model_reasoning_effort="xhigh"', "do it"]),
                         ("codex", "gpt-6-astra", {"reasoningEffort": "xhigh"}, "do it"))

    def test_a_system_prompt_value_is_not_the_message(self):
        _, _, _, message = fleet_mux.t3_launch("claude", ["claude", "--append-system-prompt", "setup note"])
        self.assertIsNone(message)

    def test_only_agent_harnesses_run_there(self):
        with self.assertRaises(fleet_mux.MuxDown):
            fleet_mux.t3_launch(None, ["zsh"])

    def test_a_nickname_finds_the_advertised_model(self):
        err = "Model opus is not advertised by provider claudeAgent. Advertised models: claude-fable-5-2, claude-opus-5-5."
        self.assertEqual(fleet_mux.t3_advertised(err, "opus"), "claude-opus-5-5")
        self.assertEqual(fleet_mux.t3_advertised(err, "gpt"), "claude-fable-5-2")
        self.assertIsNone(fleet_mux.t3_advertised("Provider instance is disabled", "opus"))

    def test_status_words(self):
        self.assertEqual(fleet_mux.t3_status({"status": "completed"}), "idle")
        self.assertEqual(fleet_mux.t3_status({"status": "running"}), "working")
        self.assertEqual(fleet_mux.t3_status({"status": "running", "pendingRequestCount": 1}), "blocked")
        self.assertEqual(fleet_mux.t3_status({"status": "failed"}), "blocked")
        self.assertEqual(fleet_mux.t3_status({}), "unknown")

    def test_the_thread_is_the_innermost_here(self):
        self.assertEqual(fleet_mux.here({"T3CODE_THREAD_ID": "mcp:1", "HERDR_PANE_ID": "w1:p2"}), "mcp:1")


def make_t3_db(home, projects=(), threads=(), runs=(), requests=()):
    """A T3 database with just the tables fleet reads. projects: (id, root, title);
    threads: payload dicts (id, projectId, ...); runs: (thread, ordinal, status);
    requests: (thread, resolved_at)."""
    import sqlite3
    os.makedirs(os.path.join(home, "userdata"), exist_ok=True)
    con = sqlite3.connect(os.path.join(home, "userdata", "statev2.sqlite"))
    con.executescript("""
      create table projection_projects (project_id, title, workspace_root, deleted_at);
      create table orchestration_v2_projection_threads (thread_id, project_id, created_at, archived_at,
        deleted_at, payload_json);
      create table orchestration_v2_projection_runs (thread_id, ordinal, status);
      create table orchestration_v2_projection_runtime_requests (thread_id, resolved_at);""")
    con.executemany("insert into projection_projects values (?, ?, ?, null)", [(i, t, r) for i, r, t in projects])
    for n, t in enumerate(threads):
        con.execute("insert into orchestration_v2_projection_threads values (?, ?, ?, ?, null, ?)",
                    (t["id"], t.get("projectId"), n, t.get("archivedAt"), json.dumps(t)))
    con.executemany("insert into orchestration_v2_projection_runs values (?, ?, ?)", runs)
    con.executemany("insert into orchestration_v2_projection_runtime_requests values (?, ?)", requests)
    con.commit()
    con.close()


FAKE_T3 = r"""#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE"]
open(os.path.join(d, "argv.log"), "a").write(json.dumps(sys.argv[1:]) + "\n")
a = sys.argv[1:]
projects = os.path.join(d, "projects")
known = open(projects).read().split() if os.path.exists(projects) else []
if a[:2] == ["thread", "list"]:
    path = a[a.index("--project") + 1]
    if path not in known:
        sys.stderr.write("No T3 Code project matches '%s'.\n" % path); sys.exit(1)
    print(json.dumps([{"threadId": "mcp:1", "status": "completed", "title": "fix", "providerInstanceId": "claudeAgent"},
                      {"threadId": "mcp:2", "status": "running", "title": "app-made", "providerInstanceId": "codex"},
                      {"threadId": "mcp:3", "status": "completed", "settled": True}]))
elif a[:2] == ["project", "add"]:
    open(projects, "a").write(a[2] + "\n")
elif a[:2] == ["thread", "start"]:
    model = a[a.index("--model") + 1]
    if model == "opus":
        sys.stderr.write("Model opus is not advertised by provider claudeAgent. Advertised models: claude-opus-5-5.\n"); sys.exit(1)
    print(json.dumps({"threadId": "mcp:1"}))
elif a[:2] == ["thread", "show"]:
    if "--messages" in a:
        print(json.dumps({"thread": {}, "messages": [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "ok"}]}))
    else:
        print(json.dumps({"thread": {"threadId": a[2], "status": "running", "pendingRequestCount": 1}}))
"""


class Backend(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        path = os.path.join(self.dir, "t3")
        with open(path, "w") as f:
            f.write(FAKE_T3)
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        self.work = os.path.realpath(tempfile.mkdtemp())
        self.env = {"FAKE": self.dir, "PATH": f"{self.dir}:{SYSTEM_PATH}"}
        self.home = os.path.join(self.dir, "t3home")
        make_t3_db(self.home, projects=[("p1", "/src/api", "api")], threads=[
            {"id": "mcp:1", "projectId": "p1", "title": "fix", "providerInstanceId": "claudeAgent",
             "branch": "t3/fix", "worktreePath": "/wt/api-fix", "pullRequests": [{"number": 7}]},
            {"id": "mcp:2", "projectId": "p1", "title": "Made in the app", "providerInstanceId": "codex"},
            {"id": "mcp:3", "projectId": "p1", "title": "put away", "settledAt": "2026-11-30"},
            {"id": "mcp:4", "projectId": "p1", "title": "helper", "lineage": {"relationshipToParent": "subagent"}},
            {"id": "mcp:5", "projectId": "p1", "title": "archived", "archivedAt": "2026-11-30"}],
            runs=[("mcp:1", 1, "running"), ("mcp:1", 2, "completed"), ("mcp:2", 1, "running")],
            requests=[("mcp:2", None)])
        self.t3 = fleet_mux.T3(state=os.path.join(self.dir, "t3.json"), home=self.home)

    def calls(self):
        with open(os.path.join(self.dir, "argv.log")) as f:
            return [json.loads(line) for line in f]

    def run_t3(self, fn):
        old = dict(os.environ)
        os.environ.update(self.env)
        try:
            return fn()
        finally:
            os.environ.clear()
            os.environ.update(old)

    def spawn(self):
        return self.run_t3(lambda: self.t3.spawn(["claude", "--dangerously-skip-permissions", "--model", "opus", "fix it"],
                                                  self.work, name="fix", group="api-wt-fix", kind="claude"))

    def test_spawn_makes_the_worktree_a_project_and_resolves_the_nickname(self):
        self.assertEqual(self.spawn(), "mcp:1")
        calls = self.calls()
        self.assertIn(["project", "add", self.work], calls)
        start = [c for c in calls if c[:2] == ["thread", "start"]]
        self.assertEqual(start[-1][2:4], [self.work, "fix it"])
        self.assertIn("claude-opus-5-5", start[-1])
        self.assertEqual(start[-1][start[-1].index("--title") + 1], "fix")

    def test_spawn_in_a_new_worktree_waits_for_it_and_sets_it_up(self):
        root = os.path.join(self.dir, "t3home", "worktrees")
        booted = []
        with mock.patch.dict(os.environ, {"T3CODE_HOME": os.path.join(self.dir, "t3home")}), \
                mock.patch.object(fleet_mux, "t3_worktrees_root", lambda: "/wt"), \
                mock.patch.object(fleet_mux, "t3_bootstrap", booted.append):
            ref = self.run_t3(lambda: self.t3.spawn(["claude", "--model", "opus", "fix it"], self.work, name="fix",
                                                    kind="claude", worktree="origin/main", branch="api__fix"))
        start = [c for c in self.calls() if c[:2] == ["thread", "start"]][-1]
        self.assertEqual(start[start.index("--worktree"):start.index("--worktree") + 4],
                         ["--worktree", "origin/main", "--branch", "api__fix"])
        self.assertEqual((ref, booted), ("mcp:1", ["/wt/api-fix"]))  # the fixture's mcp:1 runs in /wt/api-fix
        self.assertEqual(self.t3.worktree("mcp:2"), "/src/api")  # no worktree of its own: its project's folder

    def test_agents_are_every_live_thread_in_t3(self):
        self.spawn()
        rows = {r["pane_id"]: r for r in self.run_t3(self.t3.agents)}
        self.assertEqual(set(rows), {"mcp:1", "mcp:2"})  # not settled, subagent or archived ones
        one = rows["mcp:1"]
        self.assertEqual((one["label"], one["workspace_id"], one["agent"], one["agent_status"]),
                         ("fix", "api-wt-fix", "claude", "idle"))  # fleet's name and group; latest run ended
        self.assertEqual((one["cwd"], one["branch"], one["repo"], one["open_prs"]), ("/wt/api-fix", "t3/fix", "api", 1))
        two = rows["mcp:2"]  # started in the app: T3's title, the project folder, waiting on a person
        self.assertEqual((two["label"], two["cwd"], two["agent"], two["agent_status"]),
                         ("Made in the app", "/src/api", "codex", "blocked"))

    def test_a_thread_is_found_by_its_title(self):
        self.assertEqual(self.t3.ref("made in the app"), "mcp:2")
        with self.assertRaises(fleet_mux.MuxDown):
            self.t3.ref("nothing")

    def test_no_database_is_down(self):
        with self.assertRaises(fleet_mux.MuxDown):
            fleet_mux.T3(state=os.path.join(self.dir, "t3.json"), home=os.path.join(self.dir, "none")).agents()

    def test_read_is_the_latest_messages(self):
        self.assertEqual(self.run_t3(lambda: self.t3.read("mcp:1")), "user: hi\n\nassistant: ok\n")

    def test_close_forgets_the_thread(self):
        self.spawn()
        self.t3.close("mcp:1")
        with open(os.path.join(self.dir, "t3.json")) as f:
            state = json.load(f)
        self.assertEqual((state["threads"], state["projects"]), ({}, [self.work]))


    def test_the_cli_picks_t3(self):
        p = subprocess.run([sys.executable, os.path.join(BIN, "fleet_mux.py"), "backend"], capture_output=True,
                           text=True, env=dict(os.environ, FLEET_MUX="t3"), timeout=30)
        self.assertEqual(p.stdout.strip(), "t3")



class Events(unittest.TestCase):
    """The watcher wakes on T3 by polling: a changed status, or a thread coming or going."""

    def test_changes_wake_the_watcher(self):
        import fleet_serve
        snaps = iter([{"mcp:1": "working"}, {"mcp:1": "working"}, {"mcp:1": "idle", "mcp:2": "working"}, {"mcp:2": "working"}])
        woke = []
        ev = fleet_serve.T3Events(None, lambda ref, st: woke.append((ref, st)), poll=lambda: next(snaps))
        for _ in range(4):
            ev.step()
        self.assertTrue(ev.connected)
        self.assertEqual(sorted(woke[:2]), [("mcp:1", "idle"), ("mcp:2", None)])
        self.assertEqual(woke[2:], [("mcp:1", None)])

    def test_the_backend_picks_it(self):
        import fleet_serve
        os.environ["FLEET_MUX"] = "t3"
        try:
            self.assertIs(fleet_serve.events_for_backend(), fleet_serve.T3Events)
        finally:
            del os.environ["FLEET_MUX"]


if __name__ == "__main__":
    unittest.main()
