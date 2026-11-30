"""The T3 Code backend: a terminal harness's command line becomes a T3 thread (provider, model,
effort, first instruction), each worktree becomes a T3 project, status means what herdr's words
mean, and fleet remembers the projects it made so it can list their threads."""
import json, os, stat, subprocess, sys, tempfile, unittest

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
        self.t3 = fleet_mux.T3(state=os.path.join(self.dir, "t3.json"))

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

    def test_agents_lists_fleets_projects_with_its_names_and_groups(self):
        self.spawn()
        rows = {r["pane_id"]: r for r in self.run_t3(self.t3.agents)}
        self.assertEqual(set(rows), {"mcp:1", "mcp:2"})  # settled threads are put away
        self.assertEqual((rows["mcp:1"]["label"], rows["mcp:1"]["workspace_id"], rows["mcp:1"]["agent"]),
                         ("fix", "api-wt-fix", "claude"))
        self.assertEqual((rows["mcp:2"]["agent"], rows["mcp:2"]["agent_status"]), ("codex", "blocked"))

    def test_read_is_the_latest_messages(self):
        self.assertEqual(self.run_t3(lambda: self.t3.read("mcp:1")), "user: hi\n\nassistant: ok\n")

    def test_close_forgets_the_thread(self):
        self.spawn()
        self.t3.close("mcp:1")
        with open(os.path.join(self.dir, "t3.json")) as f:
            state = json.load(f)
        self.assertEqual((state["threads"], state["projects"]), ({}, [self.work]))

    def test_a_missing_t3_is_down_not_empty(self):
        self.env["PATH"] = SYSTEM_PATH
        self.t3._save(lambda d: d["projects"].append(self.work))
        with self.assertRaises(fleet_mux.MuxDown):
            self.run_t3(self.t3.agents)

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
