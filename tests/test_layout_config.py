import tempfile
import unittest
from pathlib import Path

from agenttop import config
from agenttop.layout import MIN_H, MIN_W, PRESETS, plan


def overlaps(a, b):
    _, ax, ay, aw, ah = a
    _, bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


class LayoutTest(unittest.TestCase):
    def test_every_preset_tiles_the_screen_without_overlap(self):
        for name in PRESETS:
            for w, h in ((200, 60), (120, 34), (104, 27)):
                boxes = plan(name, w, h, set(), 50, 10)
                self.assertTrue(boxes, (name, w, h))
                for i, a in enumerate(boxes):
                    _, x, y, bw, bh = a
                    self.assertGreaterEqual(x, 0)
                    self.assertLessEqual(x + bw, w)
                    self.assertLessEqual(y + bh, h)
                    self.assertGreaterEqual(bh, MIN_H[a[0]], (name, w, h, a))
                    self.assertGreaterEqual(bw, MIN_W, (name, w, h, a))
                    for b in boxes[i + 1:]:
                        self.assertFalse(overlaps(a, b), (name, w, h, a, b))
                self.assertEqual(sum(b[3] * b[4] for b in boxes), w * h, (name, w, h))

    def test_hidden_panels_give_space_back(self):
        full = {b[0]: b for b in plan("balanced", 160, 50, set())}
        hidden = {b[0]: b for b in plan("balanced", 160, 50, {"fans", "net"})}
        self.assertNotIn("fans", hidden)
        self.assertNotIn("net", hidden)
        self.assertGreater(hidden["agents"][4], full["agents"][4])  # agents takes the fan rows
        self.assertGreater(hidden["mem"][3], full["mem"][3])

    def test_cramped_terminal_drops_low_priority_panels_first(self):
        names = [b[0] for b in plan("balanced", 104, 22, set(), 50, 7)]
        self.assertIn("cpu", names)
        self.assertIn("proc", names)
        self.assertNotIn("fans", names)

    def test_split_moves_the_divider(self):
        narrow = {b[0]: b for b in plan("balanced", 160, 50, set(), 35)}
        wide = {b[0]: b for b in plan("balanced", 160, 50, set(), 65)}
        self.assertLess(narrow["proc"][3], wide["proc"][3])


class ThemeTest(unittest.TestCase):
    def test_every_theme_defines_valid_roles_and_ramps(self):
        from agenttop import render as R

        try:
            for name in R.THEMES:
                R.apply_theme(name)
                for role in R.ROLES:
                    value = getattr(R, role)
                    self.assertTrue(value == -1 or 0 <= value <= 255, (name, role, value))
                for key in R._BASE_GRADIENTS:
                    self.assertTrue(R.GRADIENTS[key] and all(0 <= c <= 255 for c in R.GRADIENTS[key]), (name, key))
                if R.THEMES[name].get("light"):
                    self.assertTrue(R.FORCE_BG and R.BG != -1, name)
                    self.assertNotEqual(R.MAIN, R.BG, name)
            self.assertGreaterEqual(len(R.THEMES), 16)
        finally:
            R.apply_theme("Default")


class ConfigTest(unittest.TestCase):
    def test_round_trip_and_type_checks(self):
        from agenttop.ui import State

        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "config.json"
            s = State(interval_ms=250, theme="Nord", theme_bg=True, hidden={"fans"}, layout="studio")
            config.save(s, f)
            loaded = State()
            config.load(loaded, f)
            self.assertEqual((loaded.interval_ms, loaded.theme, loaded.theme_bg, loaded.hidden, loaded.layout),
                             (250, "Nord", True, {"fans"}, "studio"))
            f.write_text('{"interval_ms": "fast", "theme_bg": 1, "hidden": [3]}')
            bad = State()
            config.load(bad, f)
            self.assertEqual((bad.interval_ms, bad.theme_bg, bad.hidden), (1000, False, set()))
            f.write_text("not json")
            config.load(State(), f)  # ignored, no exception

    def test_accounts_persist_and_hand_edited_keys_survive(self):
        import json

        from agenttop.ui import State

        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "config.json"
            custom = [{"name": "acme", "url": "https://api.acme.dev/u", "windows": []}]
            f.write_text(json.dumps({"custom_limits": custom, "accounts": {"claude": 1}}))
            s = State()
            config.load(s, f)
            self.assertEqual(s.accounts, {})  # malformed mapping ignored
            s.accounts = {"claude": "app", "openrouter": "token"}
            config.save(s, f)
            data = json.loads(f.read_text())
            self.assertEqual(data["custom_limits"], custom)
            self.assertNotIn("prompt_buf", data)  # token entry is never persisted
            loaded = State()
            config.load(loaded, f)
            self.assertEqual(loaded.accounts, {"claude": "app", "openrouter": "token"})


if __name__ == "__main__":
    unittest.main()
