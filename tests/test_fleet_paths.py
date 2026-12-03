"""Worktree path and branch templates: defaults are the historical shapes; custom layouts work;
ownership checks never match spares or review checkouts."""
import io, os, re, shutil, subprocess, sys, tempfile, time, unittest
from contextlib import redirect_stderr
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))
import fleet_config  # noqa: E402
import fleet_paths as P  # noqa: E402


def use(**t):
    P._cache["t"] = dict(P.DEFAULTS, **t)


class Templates(unittest.TestCase):
    def tearDown(self):
        P._cache.clear()

    def test_defaults_are_the_old_shapes(self):
        use()
        self.assertEqual(P.worktree_path("/r/platform", "platform", "fix"), "/r/platform-wt-fix")
        self.assertEqual(P.pr_worktree_path("/r/platform", "platform", 12), "/r/platform-wt-pr-12")
        self.assertEqual(P.branch_name("platform", "fix"), "platform__fix")

    def test_custom_layouts(self):
        use(path="{repo_path}/.worktrees/{task}", branch="{user}/{task}")
        os.environ["FLEET_USER"] = "lau"
        try:
            self.assertEqual(P.worktree_path("/r/web", "web", "pay"), "/r/web/.worktrees/pay")
            self.assertEqual(P.branch_name("web", "pay"), "lau/pay")
            self.assertEqual(P.branch_task("lau/pay", "web"), "pay")
            self.assertIsNone(P.branch_task("someone/pay", "web"))
        finally:
            del os.environ["FLEET_USER"]

    def test_ownership(self):
        use()
        root = os.path.realpath(tempfile.mkdtemp())
        repo = os.path.join(root, "platform")
        self.assertEqual(P.task_of(repo + "-wt-fix", repo, "platform"), "fix")
        self.assertEqual(P.task_of(repo + "-wt-pr-7", repo, "platform"), "pr-7")
        for not_ours in (os.path.join(root, ".spares", "platform"), os.path.join(root, "review-wt", "platform-1-ab"),
                         repo, os.path.join(root, "web-wt-fix"), repo + "-wt-a/b"):
            self.assertFalse(P.dev_owned(not_ours, repo, "platform"), not_ours)
        self.assertEqual(P.branch_task("platform__fix", "platform"), "fix")
        self.assertIsNone(P.branch_task("web__fix", "platform"))
        self.assertIsNone(P.branch_task("main", "platform"))

    def test_external_layout_ownership(self):
        use(path="~/wt/{repo}/{task}")
        home = os.path.expanduser("~")
        self.assertEqual(P.worktree_path("/r/platform", "platform", "x"), f"{home}/wt/platform/x")
        self.assertTrue(P.dev_owned(f"{home}/wt/platform/x", "/r/platform", "platform"))
        self.assertFalse(P.dev_owned(f"{home}/wt/web/x", "/r/platform", "platform"))


class Linked(unittest.TestCase):
    def test_is_linked_worktree(self):
        root = tempfile.mkdtemp()
        repo, wt = os.path.join(root, "r"), os.path.join(root, "r-wt-x")
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t")
        run = lambda *a: subprocess.run(["git", *a], check=True, capture_output=True, env=env)
        run("init", "-q", "-b", "main", repo)
        run("-C", repo, "commit", "-q", "--allow-empty", "-m", "x")
        run("-C", repo, "worktree", "add", "-q", wt, "-b", "x")
        self.assertTrue(P.is_linked_worktree(wt))
        self.assertTrue(P.is_linked_worktree(os.path.join(wt)))
        self.assertFalse(P.is_linked_worktree(repo))
        self.assertFalse(P.is_linked_worktree(root))


class WarmCaches(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t")
        self.run_git = lambda *a: subprocess.run(["git", *a], check=True, capture_output=True, env=env)
        self.repo = os.path.join(self.root, "r")
        self.run_git("init", "-q", "-b", "main", self.repo)
        self.run_git("-C", self.repo, "commit", "-q", "--allow-empty", "-m", "x")
        cfg = os.path.join(self.root, "config.toml")
        real = fleet_config.PATH
        fleet_config.PATH = cfg
        fleet_config._cache.clear()
        self.addCleanup(lambda: (setattr(fleet_config, "PATH", real), fleet_config._cache.clear()))
        self.configure('[dev]\nwarm_caches = [".cache/tc"]\n')

    def configure(self, text):
        with open(fleet_config.PATH, "w") as f:
            f.write(text)
        fleet_config._cache.clear()

    def worktree(self, name, cache=None, age=0):
        wt = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(wt), exist_ok=True)
        self.run_git("-C", self.repo, "worktree", "add", "-q", wt, "-b", name)
        if cache is not None:
            os.makedirs(os.path.join(wt, ".cache", "tc"))
            info = os.path.join(wt, ".cache", "tc", "b.tsbuildinfo")
            with open(info, "w") as f:
                f.write(cache)
            os.utime(info, (time.time() - age, time.time() - age))
        return wt

    def read(self, wt):
        with open(os.path.join(wt, ".cache", "tc", "b.tsbuildinfo")) as f:
            return f.read()

    def test_copies_from_the_sibling_that_wrote_it_last(self):
        self.worktree("old", "old", age=100)
        newest = self.worktree("new", "new", age=10)
        fresh = self.worktree("fresh")
        self.assertEqual(P.warm_caches(fresh), [f".cache/tc from {newest}"])
        self.assertEqual(self.read(fresh), "new")

    def test_leaves_an_existing_cache_alone(self):
        self.worktree("new", "new")
        mine = self.worktree("mine", "mine", age=100)
        self.assertEqual(P.warm_caches(mine), [])
        self.assertEqual(self.read(mine), "mine")

    def test_entries_outside_the_repo_are_refused_with_a_warning(self):
        # Siblings at different depths, so "../escape" from one is a real dir and from the other
        # would be a new one beside it: without the guard this copies a/escape to b/escape.
        self.configure('[dev]\nwarm_caches = ["../escape"]\n')
        newer = self.worktree(os.path.join("a", "new"))
        os.makedirs(os.path.join(newer, "..", "escape"))
        with open(os.path.join(newer, "..", "escape", "x"), "w") as f:
            f.write("x")
        fresh = self.worktree(os.path.join("b", "fresh"))
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(P.warm_caches(fresh), [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "b", "escape")))
        self.assertIn("ignoring [dev] warm_caches entry '../escape'", err.getvalue())

    def test_replace_recopies_only_when_a_sibling_wrote_since(self):
        spare = self.worktree("spare")
        self.worktree("new", "first", age=100)
        self.assertEqual(len(P.warm_caches(spare, replace=True)), 1)
        self.assertEqual(P.warm_caches(spare, replace=True), [])  # nothing newer: keep it
        newer = self.worktree("newer", "second", age=10)
        self.assertEqual(P.warm_caches(spare, replace=True), [f".cache/tc from {newer}"])
        self.assertEqual(self.read(spare), "second")

    def test_nothing_configured_or_nothing_to_copy(self):
        fresh = self.worktree("fresh")
        self.assertEqual(P.warm_caches(fresh), [])
        self.configure("")
        self.worktree("new", "new")
        self.assertEqual(P.warm_caches(fresh), [])
        self.assertFalse(os.path.exists(os.path.join(fresh, ".cache")))


class InstallCommand(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        real = fleet_config.PATH
        fleet_config.PATH = os.path.join(self.root, "config.toml")
        fleet_config._cache.clear()
        self.addCleanup(lambda: (setattr(fleet_config, "PATH", real), fleet_config._cache.clear()))

    def files(self, *names, package=None):
        for n in names:
            open(os.path.join(self.root, n), "w").close()
        if package is not None:
            with open(os.path.join(self.root, "package.json"), "w") as f:
                f.write(package)

    def test_the_first_lockfile_in_config_order(self):
        self.files("yarn.lock", "package-lock.json")
        self.assertEqual(P.setup_command(self.root), "yarn install")

    def test_package_manager_beats_a_stray_lockfile(self):
        self.files("yarn.lock", "package-lock.json", package='{"packageManager": "npm@11.7.0"}')
        self.assertEqual(P.setup_command(self.root), "npm ci")

    def test_a_package_manager_without_its_lockfile_or_a_bad_package_json_falls_back(self):
        self.files("yarn.lock", package='{"packageManager": "pnpm@9"}')
        self.assertEqual(P.setup_command(self.root), "yarn install")
        self.files(package="[not json")
        self.assertEqual(P.setup_command(self.root), "yarn install")
        self.files(package="[]")
        self.assertEqual(P.setup_command(self.root), "yarn install")

    def test_after_steps_run_when_their_file_exists(self):
        with open(fleet_config.PATH, "w") as f:
            f.write('[setup]\nafter = [["sst.config.ts", "node_modules/.bin/sst install"]]\n')
        fleet_config._cache.clear()
        self.files("bun.lock")
        self.assertEqual(P.setup_command(self.root), "bun install")
        self.files("sst.config.ts")
        self.assertEqual(P.setup_command(self.root), "bun install && node_modules/.bin/sst install")

    def test_projects_one_folder_down_each_get_set_up(self):
        for d in ("credits", "payouts", "docs", "node_modules"):
            os.makedirs(os.path.join(self.root, d))
        for d in ("credits", "payouts", "node_modules"):
            open(os.path.join(self.root, d, "bun.lock"), "w").close()
        cmd = P.setup_command(self.root)
        self.assertEqual(cmd, "rc=0; (cd credits && bun install) || rc=1; (cd payouts && bun install) || rc=1; exit $rc")
        self.files("bun.lock")  # a root lockfile: the root is the project
        self.assertEqual(P.setup_command(self.root), "bun install")

    def test_one_failed_project_fails_the_setup_but_the_rest_still_run(self):
        for d, ok in (("a", "false"), ("b", "touch done")):
            os.makedirs(os.path.join(self.root, d))
            open(os.path.join(self.root, d, "yarn.lock"), "w").close()
        with open(fleet_config.PATH, "w") as f:
            f.write('[setup]\ninstalls = [["yarn.lock", "test $(basename $PWD) = b"]]\n')
        fleet_config._cache.clear()
        p = subprocess.run(P.setup_command(self.root), shell=True, cwd=self.root)
        self.assertEqual(p.returncode, 1)

    def test_the_pinned_bun_runs_through_mise_when_path_has_another(self):
        self.files("bun.lock", package='{"packageManager": "bun@1.4.4"}')
        with mock.patch.object(P.shutil, "which", return_value="/bin/mise"), \
                mock.patch.object(P, "path_bun_version", return_value="1.3.12"):
            self.assertEqual(P.setup_command(self.root), "mise exec bun@1.4.4 -- bun install")
        with mock.patch.object(P.shutil, "which", return_value="/bin/mise"), \
                mock.patch.object(P, "path_bun_version", return_value="1.4.4"):
            self.assertEqual(P.setup_command(self.root), "bun install")
        with mock.patch.object(P.shutil, "which", return_value=None):
            self.assertEqual(P.setup_command(self.root), "bun install")  # no mise: PATH's bun

    def test_a_custom_install_command_still_honours_package_manager(self):
        with open(fleet_config.PATH, "w") as f:
            f.write('[setup]\ninstalls = [["yarn.lock", "yarn install"], ["package-lock.json", "env CI=1 npm ci"]]\n')
        fleet_config._cache.clear()
        self.files("yarn.lock", "package-lock.json", package='{"packageManager": "npm@11"}')
        self.assertEqual(P.pick_lockfile(self.root), ("package-lock.json", "env CI=1 npm ci"))

    def test_no_lockfile_no_command(self):
        self.files("sst.config.ts")
        self.assertIsNone(P.setup_command(self.root))


class NoHooks(unittest.TestCase):
    def test_every_new_worktree_is_made_with_hooks_off(self):
        """dev's tests run a failing hook; every other tool is held to it here: a call that makes or
        switches a worktree turns hooks off (fleet_paths.NO_HOOKS says why). A call may wrap after
        `worktree`, so each line is read with the next."""
        bin_dir = os.path.join(os.path.dirname(__file__), "..", "bin")
        makes = re.compile(r'worktree"?,?\s+"?add|"checkout", "-q", "-B"')
        seen = 0
        for name in sorted(os.listdir(bin_dir)):
            path = os.path.join(bin_dir, name)
            if not os.path.isfile(path):
                continue
            with open(path, errors="replace") as f:
                lines = [line for line in f if not line.lstrip().startswith("#")]
            for n, (line, nxt) in enumerate(zip(lines, lines[1:] + [""]), 1):
                if makes.search(line.rstrip() + " " + nxt.strip()) and "def " not in line:
                    seen += 1
                    with self.subTest(f"{name}: {line.strip()}"):
                        self.assertRegex(line + nxt, r"NO_HOOKS|core\.hooksPath=/dev/null")
        self.assertGreaterEqual(seen, 6)  # dev x2, fleet-new x2, orch x2, ship: the scan finds them

if __name__ == "__main__":
    unittest.main()
