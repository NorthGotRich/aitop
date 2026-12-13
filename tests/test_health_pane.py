import unittest

from agenthealth import Record
from agenttop.render import Canvas
from agenttop.ui import Painter, State
from test_usage import fake_monitor


class HealthPaneTest(unittest.TestCase):
    def test_agents_view(self):
        mon = fake_monitor()
        mon.sensors.health = (
            Record(
                "hidden-id", "claude", "conductor", "context break", "cache 91% → 14%"
            ),
            Record("another-id", "codex", "agenttop", "steady", ""),
        )
        for width in (80, 120):
            cv = Canvas(width, 36)
            Painter(mon, State(view="agents"), cv).draw()
            screen = cv.text()
            self.assertIn("Session health", screen)
            self.assertRegex(
                screen, r"claude +conductor +context break +cache 91% → 14%"
            )
            self.assertRegex(screen, r"codex +agenttop +steady")
            self.assertNotIn("hidden-id", screen)

    def test_inspector(self):
        import curses
        from types import SimpleNamespace
        from agenthealth import Journal
        from agenthealth.model import Turn
        from agenttop.ui import handle_key

        mon = fake_monitor()
        rows = []
        for sid in ("alpha", "beta"):
            j = Journal("claude", sid)
            j.turns = [Turn(90, 10) for _ in range(12)]
            rows.append(j.report(1))
        mon.sensors.classifier = SimpleNamespace(reports=rows)
        state = State(view="agents")
        handle_key(state, "H")
        for key, sid in ((None, "alpha"), (curses.KEY_RIGHT, "beta")):
            if key:
                handle_key(state, key)
            cv = Canvas(120, 36)
            Painter(mon, state, cv).draw()
            self.assertIn(sid, cv.text())
            self.assertIn("context.cache_share", cv.text())
            self.assertIn("Baseline", cv.text())
        handle_key(state, "j")
        self.assertEqual(state.health_offset, 1)
        handle_key(state, 27)
        self.assertFalse(state.inspecting)
