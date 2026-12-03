"""Deploy provider: learned expectations instead of "nothing in a minute = deployed"."""
import os, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
import fleet_deploy as D  # noqa: E402

SHA = "m" * 40


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def run(name, status="completed", conclusion="success", minutes=10, event="push"):
    return {"name": name, "status": status, "conclusion": conclusion, "url": f"https://x/{name}", "event": event,
            "createdAt": ago(minutes)}


def history(*workflow_sets, event="push"):
    """Past pushes to the base, newest first, each running the given workflows."""
    out = []
    for i, names in enumerate(workflow_sets):
        out += [{"workflowName": n, "headSha": f"p{i}", "createdAt": ago(60 * (i + 1)), "event": event}
                for n in names]
    return out


class Actions(unittest.TestCase):
    def status(self, runs, base_history, merged_min=30):
        def fake(*args):
            if "--commit" in args:
                return runs
            if "--branch" in args:
                return base_history
            return None
        real, D.gh_json = D.gh_json, fake
        try:
            return D.Actions(tempfile.mkdtemp()).status("o", "r", SHA, ago(merged_min), "main")
        finally:
            D.gh_json = real

    ALWAYS_DEPLOY = history(*[["CI", "Deploy"]] * D.HISTORY_PUSHES)

    def test_expected_workflow_never_started_needs_a_human(self):
        state, detail = self.status([run("CI")], self.ALWAYS_DEPLOY)
        self.assertEqual(state, "needs-human")
        self.assertIn("Deploy", detail)

    def test_nothing_ran_but_something_always_does(self):
        self.assertEqual(self.status([], self.ALWAYS_DEPLOY)[0], "needs-human")

    def test_nothing_ran_and_nothing_ever_does(self):
        self.assertEqual(self.status([], history(*[[]] * D.HISTORY_PUSHES))[0], "deployed")

    def test_path_filtered_workflow_is_not_expected(self):
        # Deploy only ran on some pushes: not "always", so its absence is fine
        h = history(["CI", "Deploy"], ["CI"], ["CI", "Deploy"], ["CI"], ["CI"])
        self.assertEqual(self.status([run("CI")], h)[0], "deployed")

    def test_workflow_added_after_the_merge_is_not_expected(self):
        # every push in history ran Deploy, but all of them came after this (old) merge
        h = [dict(x, createdAt=ago(5)) for x in self.ALWAYS_DEPLOY]
        self.assertEqual(self.status([], h, merged_min=600)[0], "deployed")

    def test_short_history_expects_nothing(self):
        self.assertEqual(self.status([], history(["CI", "Deploy"]))[0], "deployed")

    def test_young_merge_waits(self):
        self.assertEqual(self.status([], self.ALWAYS_DEPLOY, merged_min=1)[0], "deploying")

    def test_young_merge_whose_expected_runs_all_passed_is_deployed(self):
        # a fast deploy is done when it's done, not START_MIN after the merge
        self.assertEqual(self.status([run("CI", minutes=0), run("Deploy", minutes=0)], self.ALWAYS_DEPLOY,
                                     merged_min=1), ("deployed", "CI, Deploy"))

    def test_young_merge_waits_while_an_expected_workflow_hasnt_started(self):
        self.assertEqual(self.status([run("CI", minutes=0)], self.ALWAYS_DEPLOY, merged_min=1)[0], "deploying")
        # and with no history to say what's expected, the window still waits
        self.assertEqual(self.status([run("CI", minutes=0)], history(["CI"]), merged_min=1)[0], "deploying")

    def test_chained_deploy_is_expected(self):
        # Deploy starts from CI by workflow_run: still expected, so a young merge waits for it
        h = history(*[["CI"]] * D.HISTORY_PUSHES) + history(*[["Deploy"]] * D.HISTORY_PUSHES, event="workflow_run")
        self.assertEqual(self.status([run("CI", minutes=0)], h, merged_min=1)[0], "deploying")
        self.assertEqual(self.status([run("CI"), run("Deploy", event="workflow_run")], h, merged_min=1)[0],
                         "deployed")
        prs = history(*[["Lint"]] * D.HISTORY_PUSHES, event="pull_request")  # not post-merge: ignored
        self.assertEqual(self.status([run("CI"), run("Deploy", event="workflow_run")], h + prs)[0], "deployed")

    def test_running_failed_gated_and_slow(self):
        self.assertEqual(self.status([run("Deploy", "in_progress", None, 5)], self.ALWAYS_DEPLOY)[0], "deploying")
        self.assertEqual(self.status([run("Deploy", conclusion="failure")], self.ALWAYS_DEPLOY)[0], "deploy-failed")
        self.assertEqual(self.status([run("Deploy", "waiting", None)], self.ALWAYS_DEPLOY)[0], "deploy-gated")
        slow = run("Deploy", "in_progress", None, D.TIMEOUT_MIN + 5)
        self.assertEqual(self.status([slow], self.ALWAYS_DEPLOY)[0], "needs-human")

    def test_all_ran_and_passed(self):
        self.assertEqual(self.status([run("CI"), run("Deploy")], self.ALWAYS_DEPLOY), ("deployed", "CI, Deploy"))

    def test_github_down_is_an_error_not_deployed(self):
        real, D.gh_json = D.gh_json, lambda *a: None
        try:
            with self.assertRaises(RuntimeError):
                D.Actions(tempfile.mkdtemp()).status("o", "r", SHA, ago(30), "main")
        finally:
            D.gh_json = real

    def test_provider_names(self):
        self.assertIsInstance(D.provider("none", "/tmp"), D.Off)
        with self.assertRaises(RuntimeError):
            D.provider("actoins", "/tmp")



def job(name, conclusion="success", skipped_steps=()):
    steps = [{"name": "Deploy", "conclusion": "skipped" if "Deploy" in skipped_steps else "success"},
             {"name": "Post checkout", "conclusion": "skipped"}]
    return {"name": name, "conclusion": conclusion, "steps": steps}


class Superseded(unittest.TestCase):
    """A newer push to main supersedes this merge's deploy: it's live once the newer run is."""
    def status(self, own, later=(), jobs=None):
        jobs = jobs or {}

        def fake(*args):
            if "view" in args:
                return {"jobs": jobs.get(args[args.index("view") + 1], [])}
            if "--commit" in args:
                return [own]
            if "--workflow" in args:
                return list(later)
            if "--branch" in args:
                return history(*[["Deploy"]] * D.HISTORY_PUSHES)
            return None
        real, D.gh_json = D.gh_json, fake
        try:
            return D.Actions(tempfile.mkdtemp()).status("o", "r", SHA, ago(30), "main")
        finally:
            D.gh_json = real

    def deploy(self, id, minutes, status="completed", conclusion="success"):
        return dict(run("Deploy", status, conclusion, minutes), databaseId=id, url=f"https://x/{id}")


    def test_skipped_production_job_waits_on_the_later_run(self):
        own = self.deploy(1, 30)
        jobs = {"1": [job("staging"), job("production", "skipped")], "2": [job("staging"), job("production")]}
        state, detail = self.status(own, [own, self.deploy(2, 20, "waiting", None)], jobs)
        self.assertEqual(state, "deploy-gated")
        self.assertIn("https://x/2", detail)
        self.assertEqual(self.status(own, [self.deploy(2, 20)], jobs)[0], "deployed")

    def test_skipped_deploy_step_counts_too(self):
        own = self.deploy(1, 30)
        jobs = {"1": [job("production", skipped_steps=("Deploy",))], "2": [job("production")]}
        self.assertEqual(self.status(own, [self.deploy(2, 20, "in_progress", None)], jobs)[0], "deploying")

    def test_cancelled_while_waiting_is_not_a_failure_once_a_later_run_deploys(self):
        own = self.deploy(1, 30, conclusion="cancelled")
        self.assertEqual(self.status(own, [self.deploy(2, 20)])[0], "deployed")
        self.assertEqual(self.status(own, [self.deploy(2, 20, conclusion="failure")])[0], "deploy-failed")
        self.assertEqual(self.status(own)[0], "deploy-failed")  # nothing later: it really didn't deploy

    def test_a_chain_of_superseded_runs_ends_at_the_one_that_ran(self):
        own = self.deploy(1, 30)
        jobs = {"1": [job("production", "skipped")], "2": [job("production", "skipped")], "3": [job("production")]}
        later = [self.deploy(3, 10, "waiting", None), self.deploy(2, 20)]
        self.assertIn("https://x/3", self.status(own, later, jobs)[1])

    def test_work_that_never_runs_is_still_deployed(self):
        own = self.deploy(1, 30)
        jobs = {"1": [job("notify-failure", "skipped")], "2": [job("notify-failure", "skipped")]}
        self.assertEqual(self.status(own, [self.deploy(2, 20)], jobs), ("deployed", "Deploy"))


if __name__ == "__main__":
    unittest.main()
