import unittest

from agenthealth import Record
from agenttop.render import Canvas
from agenttop.ui import Painter, State
from test_usage import fake_monitor


class HealthPaneTest(unittest.TestCase):
    def test_agents_view(self):
        mon = fake_monitor()
        mon.sensors.health = (
            Record("hidden-id", "claude", "conductor", "context break", "cache 91% → 14%"),
            Record("another-id", "codex", "agenttop", "steady", ""),
        )
        for width in (80, 120):
            cv = Canvas(width, 36)
            Painter(mon, State(view="agents"), cv).draw()
            screen = cv.text()
            self.assertIn("Session health", screen)
            self.assertRegex(screen, r"claude +conductor +context break +cache 91% → 14%")
            self.assertRegex(screen, r"codex +agenttop +steady")
            self.assertNotIn("hidden-id", screen)
