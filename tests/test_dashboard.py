import unittest
from collections import namedtuple
from datetime import datetime
from types import SimpleNamespace

from aitop import limits as LM, render as R
from aitop.ui import Painter, State
from aitop.usage import LimitRow, UsageModel
from test_usage import fake_monitor, row

NOW = datetime(2026, 6, 8, 12).timestamp()
Record = namedtuple("Record", "session_id provider project status cause")


class DashboardTest(unittest.TestCase):
    def test_limit_numbers_share_columns_across_providers(self):
        import re

        now = NOW
        mon = fake_monitor()
        W = LM.Window
        rd = {"claude": LM.Reading("claude", "live", (W("5-hour", 35, now + 11220, 18000), W("7-day", 15, now + 5 * 86400, 604800)),
                                   fetched_at=now, mode="app"),
              "cursor": LM.Reading("cursor", "live", (W("cycle Auto", 61, now + 4 * 86400, 30 * 86400),),
                                   fetched_at=now, mode="app")}
        mon.limits.snapshot = lambda: rd
        st = State(providers=[("claude", "Claude", True), ("cursor", "Cursor", True)])
        cv = R.Canvas(100, 14)
        Painter(mon, st, cv, now=now).limits_panel(0, 0, 100, 12)
        rows = [line for line in cv.text().splitlines() if re.search(r"\d+%", line)]
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({line.index("%") for line in rows}), 1)  # "used" column lines up
        self.assertEqual(len({line.rstrip("│ ").__len__() for line in rows}), 1)  # reset column lines up

    def test_folded_agents_expand_with_enter_and_header_says_what_it_measures(self):
        import curses

        from aitop.agents import Agent
        from aitop.ui import handle_key

        mon = fake_monitor(UsageModel().snapshot(NOW))
        mon.agents = [Agent("omp", "client", 1000 + i, NOW - 3600, "running", 1.0, float(20 - i), 1 << 20, 1 << 20,
                            0, 0) for i in range(12)]
        st = State(view="agents", focus="agents")
        cv = R.Canvas(90, 16)
        Painter(mon, st, cv, now=NOW).agents_box(0, 0, 90, 14)
        self.assertIn("idle 5m · today 0 tok", cv.text())  # 5-minute token burn, not a row of zeros
        self.assertIn(("fold", "agents"), st.rows["agents"])  # the summary line is selectable
        shown = sum(1 for i in st.rows["agents"] if i[0] == "agent")
        self.assertLess(shown, 12)
        st.sel["agents"] = ("fold", "agents")
        handle_key(st, curses.KEY_ENTER)
        cv = R.Canvas(90, 16)
        Painter(mon, st, cv, now=NOW).agents_box(0, 0, 90, 14)
        self.assertEqual(sum(1 for i in st.rows["agents"] if i[0] == "agent"), 12)  # every client reachable
        self.assertIn(("fold", "agents"), st.rows["agents"])  # now the "collapse agents" line
        handle_key(st, 10)
        self.assertNotIn("agents", st.expanded)

    def test_tab_moves_overview_focus_between_lists(self):
        from aitop.ui import handle_key

        mon = fake_monitor(UsageModel().snapshot(NOW))
        st = State(layout="balanced", hidden={"fans"})  # the fake monitor has no SMC fan history
        for want in ("procs", "agents", "procs"):
            Painter(mon, st, R.Canvas(150, 44), now=NOW).draw()
            self.assertEqual(st.focus, want)
            handle_key(st, "\t")

    def test_claude_session_and_weekly_survive_fuller_secondary_windows(self):
        mon = fake_monitor()
        for pct in (0, 31, 100):
            windows = (LM.Window('7-day Opus', 100), LM.Window('7-day', 100), LM.Window('5-hour', pct))
            mon.limits.snapshot = lambda: {'claude': LM.Reading('claude', 'live', windows, fetched_at=NOW)}
            cv = R.Canvas(28, 4)
            Painter(mon, State(), cv, NOW).limits_panel(0, 0, 28, 4)
            self.assertIn(f'5h {pct}% 7d 100%', cv.text())

    def test_small_overview_keeps_quotas_without_overwriting_provider_legend(self):
        model = UsageModel()
        model.set_rows([row(NOW - 60, 180000, rep=0.89), row(NOW - 120, 2000, bucket="codex")])
        mon = fake_monitor(model.snapshot(NOW))
        mon.limits.snapshot = lambda: {"claude": LM.Reading("claude", "live", (
            LM.Window("7-day", 98), LM.Window("5-hour", 12)))}
        cv = R.Canvas(80, 24)
        Painter(mon, State(), cv, NOW).draw()
        self.assertIn("■claude ■codex", cv.text())
        self.assertRegex(cv.text(), r"claude +5h 12% +7d 98%")

    def test_missing_session_not_shown_as_unused(self):
        mon = fake_monitor()
        mon.limits.snapshot = lambda: {'claude': LM.Reading('claude', 'live', (LM.Window('7-day', 83),))}
        for height, label in ((4, '5h —'), (8, 'not reported')):
            cv = R.Canvas(28, height)
            Painter(mon, State(), cv, NOW).limits_panel(0, 0, 28, height)
            self.assertIn(label, cv.text())
            self.assertIn('83%', cv.text())
            self.assertNotIn('0%', cv.text())

    def test_usage_keeps_plan_limits_distinct_from_local_block(self):
        model = UsageModel()
        model.set_rows([row(NOW - 60, rep=2)])
        limits = (LimitRow('claude', '7-day', 89, NOW + 36000, 128, 'local'),
                  LimitRow('claude', '5-hour', 14, NOW + 3600, 19, 'local'))
        mon = fake_monitor(model.snapshot(NOW, limits=limits))
        for width, height in ((80, 24), (110, 24), (120, 36), (160, 48)):
            cv = R.Canvas(width, height)
            Painter(mon, State(view='usage'), cv, NOW).draw()
            self.assertRegex(cv.text(), r'5(?:-hour|h)[^\n]*14%')
            self.assertRegex(cv.text(), r'7(?:-day|d)[^\n]*89%')

    def test_monochrome_has_no_reverse_strip_or_colored_providers(self):
        self.addCleanup(R.apply_theme, 'Default')
        R.apply_theme('Monochrome')
        for state in (State(), State(editing=True, filter='a' * 100)):
            cv = R.Canvas(80, 24)
            Painter(fake_monitor(), state, cv).commands()
            self.assertIn('Esc clear' if state.editing else '? help  q quit', cv.text())
            self.assertTrue(all(bg == -1 and R.basic_color(fg) == 7 for fg, _, bg in cv.st[-1]))
        self.assertEqual(R.PROVIDERS["claude"], 209)  # provider colors are the only accents
        self.assertTrue(all(232 <= c <= 255 for c in (R.MAIN, R.TITLE, R.HOTKEY, R.GREEN, R.AMBER, R.RED)))

    def test_monochrome_is_legible_on_dark_terminals(self):
        def lum(i):
            v = (8 + 10 * (i - 232)) / 255 if i >= 232 else None
            return (v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)

        def contrast(fg, bg_lum):
            a, b = lum(fg), bg_lum
            return (max(a, b) + 0.05) / (min(a, b) + 0.05)

        ghostty = 0.0254  # relative luminance of a typical dark terminal background (#282c34)
        theme = R.THEMES["Monochrome"]
        for bg in (lum(theme["BG"]), ghostty, lum(theme["SELECT_BG"])):
            for role in ("MAIN", "DIM", "TITLE", "HOTKEY", "CYAN", "GREEN", "AMBER", "RED"):
                self.assertGreaterEqual(contrast(theme[role], bg), 4.5, role)
        for bg in (lum(theme["BG"]), ghostty):
            for c in (theme["BORDER"], theme["FAINT"], *{c for ramp in theme["gradients"].values() for c in ramp}):
                self.assertGreaterEqual(contrast(c, bg), 3.0, c)

    def test_pace_and_partial_rate_survive_compact_width(self):
        model = UsageModel()
        model.set_rows([row(NOW - 60, 98000, rep=0.89), row(NOW - 120, 2000, bucket='codex')])
        for w, h in ((28, 6), (32, 7), (56, 10), (80, 14), (142, 14)):
            cv = R.Canvas(w + 2, h)
            Painter(fake_monitor(model.snapshot(NOW)), State(), cv, NOW).burn_box(0, 0, w, h)
            self.assertIn('20.0k', cv.text())
            self.assertIn('$10.68*/h', cv.text())
            self.assertRegex(cv.text(), '[\u2801-\u28ff]')
            self.assertTrue(all(line[w - 1:] == ['│', ' ', ' '] for line in cv.ch[1:-1]))
            if w >= 80:
                self.assertIn('98%', cv.text())
                self.assertIn(' 2%', cv.text())

    def test_narrow_health_does_not_spill_into_neighbor(self):
        mon = fake_monitor()
        mon.sensors.health = (Record('hidden', 'claude', 'project' * 10, 'context break', 'long cause'),)
        cv = R.Canvas(60, 3)
        Painter(mon, State(), cv).health_box(0, 0, 28, 3)
        self.assertIn('context break', cv.text())
        self.assertEqual(''.join(cv.ch[1][27:]).rstrip(), '│')

    def test_minimum_panels_keep_both_directions_and_small_memory_changes(self):
        mon = fake_monitor()
        history = dict(time=[1, 2, 3], cpu=[10, 20, 30], mem=[80, 80.4, 80.8], swap=[30, 30.5, 31],
                       net_rx=[20, 0, 1000000], net_tx=[1000, 0, 0], disk_r=[0, 20000, 0], disk_w=[500, 0, 0])
        mon.sys = SimpleNamespace(history=history, cpu_total=30, mem_used=808, mem_total=1000, mem_pressure=None,
                                  mem_free_level=None, swap_used=31, swap_total=100, disk_used=100, disk_total=200,
                                  net_ifaces=('en0',), net_rx_total=2000000, net_tx_total=2000, net_rx=1000000,
                                  net_tx=0, disk_read=0, disk_write=0, mem_app=None, mem_wired=None,
                                  mem_compressed=None, mem_cached=None, procs=())
        cv = R.Canvas(56, 8)
        painter = Painter(mon, State(), cv)
        painter.mem_box(0, 0, 28, 7)
        painter.net_box(0, 28, 28, 8)
        for y in (2, 4):
            self.assertGreater(len(set(cv.ch[y][13:27])), 1)
        for y in (1, 3, 4, 6):
            self.assertRegex(''.join(cv.ch[y][29:55]), '[\u2801-\u28ff]')
        self.assertIn("20K", "".join(cv.ch[5][29:55]))  # read peak remains after the disk goes idle

    def test_memory_pane_adds_composition_activity_and_top_consumers_as_rows_allow(self):
        from aitop.system import Proc

        G = 1 << 30
        mon = fake_monitor()
        history = dict(time=[1, 2, 3], cpu=[10, 20, 30], mem=[70, 75, 80], swap=[10, 12, 15])
        procs = tuple(Proc(i, 1, 0.0, f"proc{i}", 1.0, i * G // 4, "running", 1, 501) for i in range(1, 9))
        mon.sys = SimpleNamespace(history=history, cpu_total=30, mem_used=13 * G, mem_total=16 * G,
                                  mem_pressure="warning", mem_free_level=23, swap_used=G, swap_total=4 * G,
                                  disk_used=100, disk_total=200, mem_app=5 * G, mem_wired=3 * G,
                                  mem_compressed=4 * G, mem_cached=2 * G, swap_in=1 << 20, swap_out=0,
                                  compress=8 << 20, decompress=2 << 20, page_in=1 << 20, procs=procs)
        cv = R.Canvas(64, 21)
        Painter(mon, State(), cv).mem_box(0, 0, 64, 21)
        text = cv.text()
        self.assertIn("pressure warning · 23% free", text)
        self.assertRegex(text, r"app 5\.0G +wired 3\.0G +comp 4\.0G +cache 2\.0G")
        bar = next(line for line in text.splitlines() if "█" in line)
        self.assertEqual(bar.count("█"), round(14 / 16 * 62))  # used categories fill their share of the width
        self.assertRegex(text, r"compr 8\.0M/s .*decompr 2\.0M/s")
        self.assertRegex(text, r"in 1\.0M/s +out 0B/s")
        self.assertIn("proc8", text)
        self.assertNotIn("proc3", text)  # five largest only
        self.assertTrue(all(row[63] == "│" for row in cv.ch[1:-1]))

        cv = R.Canvas(28, 9)  # narrow: categories pair up instead of overflowing
        Painter(mon, State(), cv).mem_box(0, 0, 28, 9)
        self.assertRegex(cv.text(), r"app 5\.0G +comp 4\.0G")
        self.assertRegex(cv.text(), r"wired 3\.0G +cache 2\.0G")
        self.assertTrue(all(row[27] == "│" for row in cv.ch[1:-1]))
