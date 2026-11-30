"""[mux] also: the main backend plus the ones you're moving off, as one."""
import os, sys, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin"))
import fleet_mux  # noqa: E402
import fleet_serve  # noqa: E402

CLEAN = {k: v for k, v in os.environ.items()
         if k not in ("FLEET_MUX", "FLEET_MUX_ALSO", "T3CODE_THREAD_ID", "HC_TERMINAL_ID", "HERDR_PANE_ID")}


def env(**kv):
    return mock.patch.dict(os.environ, dict(CLEAN, **kv), clear=True)


class Choosing(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(fleet_mux, "_configured", return_value=("t3", ["herdr"]))
        p.start()
        self.addCleanup(p.stop)

    def test_main_first_then_also(self):
        with env():
            self.assertEqual(fleet_mux.backends(), ["t3", "herdr"])

    def test_an_agent_still_in_herdr_keeps_herdr_as_its_main(self):
        with env(HERDR_PANE_ID="w1:t1:p1"):
            self.assertEqual(fleet_mux.backends(), ["herdr", "t3"])
        with env(HERDR_PANE_ID="w1:t1:p1", T3CODE_THREAD_ID="th1"):  # innermost wins
            self.assertEqual(fleet_mux.backends(), ["t3", "herdr"])

    def test_a_pane_of_a_backend_not_in_also_changes_nothing(self):
        with env(HC_TERMINAL_ID="t7"):
            self.assertEqual(fleet_mux.backends(), ["t3", "herdr"])

    def test_fleet_mux_means_only_that_backend(self):
        with env(FLEET_MUX="herdr"):
            self.assertEqual(fleet_mux.backends(), ["herdr"])
            self.assertIsInstance(fleet_mux.mux(), fleet_mux.Herdr)
        with env(FLEET_MUX="t3", FLEET_MUX_ALSO="core,t3"):
            self.assertEqual(fleet_mux.backends(), ["t3", "core"])

    def test_unknown_also_is_an_error(self):
        with env(FLEET_MUX_ALSO="tmux"), self.assertRaises(fleet_mux.MuxDown):
            fleet_mux.also()


class Fake:
    def __init__(self, name, refs, down=False):
        self.name, self.refs, self.down, self.sent = name, refs, down, []

    def agents(self):
        if self.down:
            raise fleet_mux.MuxDown(f"{self.name} down")
        return [{"pane_id": r} for r in self.refs]

    def get(self, ref):
        if self.down or ref not in self.refs:
            raise fleet_mux.MuxDown("no such")
        return {"pane_id": ref}

    def send(self, ref, text):
        self.sent.append((ref, text))

    def spawn(self, argv, cwd, **k):
        return f"{self.name}:new"


class Together(unittest.TestCase):
    def several(self, t3, herdr):
        fakes = {"t3": t3, "herdr": herdr}
        with mock.patch.object(fleet_mux, "T3", lambda: fakes["t3"]), \
                mock.patch.object(fleet_mux, "Herdr", lambda: fakes["herdr"]):
            return fleet_mux.Several(["t3", "herdr"])

    def test_agents_from_all_and_a_down_extra_adds_none(self):
        self.assertEqual([a["pane_id"] for a in self.several(Fake("t3", ["th1"]), Fake("herdr", ["p1"])).agents()],
                         ["th1", "p1"])
        self.assertEqual([a["pane_id"] for a in self.several(Fake("t3", ["th1"]), Fake("herdr", [], down=True)).agents()],
                         ["th1"])
        with self.assertRaises(fleet_mux.MuxDown):  # the main one down is never "no agents"
            self.several(Fake("t3", [], down=True), Fake("herdr", ["p1"])).agents()

    def test_a_verb_goes_to_the_backend_that_knows_the_ref(self):
        t3, herdr = Fake("t3", ["th1"]), Fake("herdr", ["p1"])
        s = self.several(t3, herdr)
        s.send("p1", "hi")
        s.send("th1", "yo")
        s.send("nobody", "?")  # unknown: the main one says so
        self.assertEqual((t3.sent, herdr.sent), ([("th1", "yo"), ("nobody", "?")], [("p1", "hi")]))
        self.assertEqual(s.spawn(["claude"], "/r"), "t3:new")
        self.assertEqual(s.name, "t3")


class Watching(unittest.TestCase):
    def test_one_subscriber_per_backend(self):
        ev = fleet_serve.AllEvents(lambda *a: None, names=["t3", "herdr"])
        self.assertEqual([type(s) for s in ev.subs], [fleet_serve.T3Events, fleet_serve.HerdrEvents])
        ev.subs[0].connected, ev.subs[1].events, ev.subs[0].events = True, 2, 3
        self.assertEqual((ev.connected, ev.events), (True, 5))


if __name__ == "__main__":
    unittest.main()
