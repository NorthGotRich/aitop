import unittest
from collections import namedtuple
from types import SimpleNamespace

from aitop.render import Canvas
from aitop.ui import Painter, State
from test_usage import fake_monitor

Record = namedtuple("Record", "session_id provider project status cause")


class HealthPaneTest(unittest.TestCase):
    def test_agents_view(self):
        mon = fake_monitor()
        mon.sensors.health = (
            Record(
                "hidden-id", "claude", "conductor", "context break", "cache 91% → 14%"
            ),
            Record("another-id", "codex", "aitop", "steady", ""),
        )
        for width in (80, 120):
            cv = Canvas(width, 36)
            Painter(mon, State(view="agents"), cv).draw()
            screen = cv.text()
            self.assertIn("Session health", screen)
            self.assertRegex(
                screen, r"claude +conductor +context break +cache 91% → 14%"
            )
            self.assertRegex(screen, r"codex +aitop +steady")
            self.assertNotIn("hidden-id", screen)

    def test_many_sessions_sort_urgent_first_and_fold_the_rest(self):
        mon = fake_monitor()
        mon.sensors.health = tuple(Record(f"s{i}", "claude", f"proj{i}", "steady", "") for i in range(12)) + (
            Record("x", "codex", "late", "blocked", "plan limit 30s ago"),
            Record("y", "claude", "loopy", "looping", "same tool call ×4"),
        )
        cv = Canvas(120, 10)
        Painter(mon, State(), cv).health_box(0, 0, 120, 8)
        lines = cv.text().splitlines()
        self.assertIn("1 blocked · 1 looping · 12 steady", lines[0])
        self.assertIn("blocked", lines[1])  # most urgent first, regardless of input order
        self.assertIn("looping", lines[2])
        self.assertIn("+9 more · 9 steady", lines[6])  # nothing silently cut off

    def test_loop_evidence_explains_flags_and_uncertain_retries(self):
        from aitop.health import inspector

        for status, verdict, flagged, reason in (
            ("looping", "oscillating", True, "2 after a repeated or reverted fix"),
            ("steady", "uncertain", False, "2 after an unrecorded change"),
            ("degrading", "distinct", False, "2 after a new fix"),
        ):
            with self.subTest(verdict=verdict):
                report = SimpleNamespace(
                    record=Record("s1", "claude", "aitop", status, ""),
                    models=(), turns=5, status_turns=0, metrics={},
                    loop=SimpleNamespace(verdict=verdict, reason=reason, flagged=flagged),
                )
                cv = Canvas(100, 16)
                inspector(cv, State(), (report,))
                screen = cv.text().splitlines()
                self.assertIn(status, screen[3])
                self.assertIn(f"Loop evidence ({verdict}): {reason}", screen[4])
                self.assertIn("Metric", screen[5])

    def test_inspector(self):
        import curses
        try:
            from agenthealth import Journal
        except ModuleNotFoundError as e:
            if e.name != "agenthealth":
                raise
            self.skipTest("optional agenthealth integration package is not installed")
        from agenthealth.model import Turn
        from aitop.ui import handle_key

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
