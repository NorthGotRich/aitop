import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aitop.journals import JournalIndexer
from aitop.system import History
from aitop.usage import Row, UsageModel, UsageService, UsageSnapshot, load_tokenwatch

TW, TW_REASON = load_tokenwatch()
NOW = datetime.now(timezone.utc)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def claude_line(mid, ts, inp=10, out=5, model="claude-test", cr=0, cw=0, session="s1"):
    return json.dumps({"type": "assistant", "timestamp": iso(ts), "sessionId": session, "requestId": "r" + mid,
                       "message": {"id": mid, "model": model, "content": [{"type": "text", "text": "PRIVATE"}],
                                   "usage": {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cr,
                                             "cache_creation_input_tokens": cw}}})


def codex_lines(ts, counters, model="gpt-test", sid="sess-1"):
    out = [json.dumps({"type": "session_meta", "timestamp": iso(ts), "payload": {"id": sid, "cwd": "/private"}}),
           json.dumps({"type": "turn_context", "timestamp": iso(ts), "payload": {"model": model}})]
    for i, (inp, cached, outp) in enumerate(counters):
        out.append(json.dumps({"type": "event_msg", "timestamp": iso(ts + timedelta(seconds=i)), "payload": {
            "type": "token_count", "info": {"total_token_usage": {"input_tokens": inp, "cached_input_tokens": cached,
                                                                 "output_tokens": outp}}}}))
    return out


def omp_lines(ts):
    return [
        json.dumps({"type": "message", "timestamp": iso(ts), "message": {"role": "user", "content": "PRIVATE"}}),
        json.dumps({"type": "message", "timestamp": iso(ts), "message": {
            "role": "assistant", "provider": "anthropic", "model": "claude-x", "timestamp": iso(ts + timedelta(seconds=1)),
            "usage": {"input": 100, "output": 20, "cacheRead": 50, "cacheWrite": 5}}}),
        json.dumps({"type": "model_usage", "timestamp": iso(ts), "provider": "openai", "model": "gpt-5-mini",
                    "usage": {"input": 7, "output": 3}}),
    ]


def write(path, lines, newline=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + ("\n" if newline else ""))


def key(ev):
    return (ev.provider, ev.ts, ev.model, ev.tok.input, ev.tok.cache_read, ev.tok.cache_write, ev.tok.output)


def fake_monitor(usage=None):
    """Minimal object graph the Painter reads; no producers run."""
    return SimpleNamespace(
        sys=None, sensors=SimpleNamespace(latest=None), usage=SimpleNamespace(snapshot=usage or UsageSnapshot("indexing")),
        cloud=SimpleNamespace(snapshot=lambda: ()), agents=[], detector=SimpleNamespace(owner={}, root_of={}),
        fan_hist=History(), power_hist=History(), agent_hist={}, brand="M5", model="Mac17,2",
        limits=SimpleNamespace(snapshot=lambda: {}, providers=[]), offline=True)


@unittest.skipIf(TW is None, f"Tokenwatch unavailable: {TW_REASON}")
class JournalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.claude = self.tmp / "claude" / "projects"
        self.codex = self.tmp / "codex" / "sessions"
        self.omp = self.tmp / "omp"
        self.antler = self.tmp / "antler"
        self.t0 = NOW - timedelta(minutes=20)

    def indexer(self):
        ix = JournalIndexer(TW, [("claude", self.claude), ("codex", self.codex),
                                 ("omp", self.omp / "agent" / "sessions"), ("antler", self.antler)])
        return ix

    def events(self, ix, source=None):
        return [ev for src, ev in ix.events()[1] if source is None or src == source]

    def test_parity_with_tokenwatch(self):
        t = self.t0
        write(self.claude / "p" / "a.jsonl", [claude_line("m1", t), claude_line("m1", t + timedelta(seconds=2), out=9),
                                              claude_line("m2", t, model="<synthetic>"), claude_line("m3", t, inp=0, out=0),
                                              "{broken json \"usage\"", claude_line("m4", t + timedelta(seconds=5), cr=40, cw=3)])
        write(self.claude / "p" / "b.jsonl", [claude_line("m1", t + timedelta(minutes=1), out=99), claude_line("m5", t)])
        write(self.codex / "2026" / "rollout-a.jsonl", codex_lines(t, [(100, 40, 10), (180, 60, 30), (50, 0, 5), (90, 10, 9)]))
        write(self.omp / "agent" / "sessions" / "-p" / "x.jsonl", omp_lines(t))
        write(self.omp / "agent" / "sessions" / "-p" / "changes.jsonl", omp_lines(t))
        write(self.antler / "-q" / "y.jsonl", omp_lines(t + timedelta(seconds=30)))
        ix = self.indexer()
        ix.reconcile()
        self.assertEqual(sorted(map(key, self.events(ix, "claude"))), sorted(map(key, TW.load_claude(root=self.claude))))
        self.assertEqual(sorted(map(key, self.events(ix, "codex"))), sorted(map(key, TW.load_codex(root=self.codex))))
        self.assertEqual(sorted(map(key, self.events(ix, "omp"))), sorted(map(key, TW.load_omp(root=self.omp))))
        self.assertEqual(sorted(map(key, self.events(ix, "antler"))), sorted(map(key, TW.load_omp(root=self.antler))))
        self.assertEqual(ix.malformed(), 1)
        claude = {e.tok.output for e in self.events(ix, "claude")}
        self.assertIn(9, claude)  # revised usage kept, first file wins over replay (99)
        self.assertNotIn(99, claude)

    def test_append_partial_line_and_no_reread(self):
        p = self.claude / "p" / "a.jsonl"
        write(p, [claude_line("m1", self.t0)])
        ix = self.indexer()
        ix.reconcile()
        line = claude_line("m2", self.t0, inp=33)
        with p.open("a") as fh:
            fh.write(line[:40])
        ix.update_path(str(p))
        self.assertEqual(len(self.events(ix)), 1)
        with p.open("a") as fh:
            fh.write(line[40:] + "\n")
        ix.update_path(str(p))
        self.assertEqual(sorted(e.tok.input for e in self.events(ix)), [10, 33])
        self.assertEqual(ix.malformed(), 0)
        before = ix.bytes_read
        for _ in range(3):
            ix.update_path(str(p))
            ix.reconcile()
        self.assertEqual(ix.bytes_read, before)

    def test_rotation_truncate_and_rewrite_replace(self):
        p = self.claude / "p" / "a.jsonl"
        write(p, [claude_line("m1", self.t0), claude_line("m2", self.t0)])
        ix = self.indexer()
        ix.reconcile()
        p.rename(p.with_suffix(".old"))
        write(p, [claude_line("m9", self.t0, inp=1)])  # new inode under the same name
        ix.update_path(str(p))
        ix.update_path(str(p.with_suffix(".old")))  # not a journal suffix: ignored
        self.assertEqual(sorted(e.tok.input for e in self.events(ix)), [1])
        write(p, [claude_line("m7", self.t0, inp=7)])  # same inode, truncated + rewritten
        ix.update_path(str(p))
        self.assertEqual([e.tok.input for e in self.events(ix)], [7])
        content = p.read_text()
        p.write_text(content.replace('"input_tokens": 7', '"input_tokens": 8'))  # same size in-place rewrite
        os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 1_000_000))
        ix.update_path(str(p))
        self.assertEqual([e.tok.input for e in self.events(ix)], [8])
        p.unlink()
        ix.update_path(str(p))
        self.assertEqual(self.events(ix), [])

    def test_codex_rate_limits_match_tokenwatch(self):
        lines = codex_lines(self.t0, [(100, 0, 10), (200, 0, 20)])
        resets = int((NOW + timedelta(hours=3)).timestamp())
        for i, pct in enumerate((12.0, 34.5)):
            lines.append(json.dumps({"type": "event_msg", "timestamp": iso(self.t0 + timedelta(seconds=10 + i)),
                                     "payload": {"type": "token_count", "rate_limits": {
                                         "primary": {"used_percent": pct, "window_minutes": 300, "resets_at": resets},
                                         "plan_type": "plus"}}}))
        write(self.codex / "2026" / "rollout-l.jsonl", lines)
        ix = self.indexer()
        ix.reconcile()
        expected = {}
        TW.load_codex(root=self.codex, limits_out=expected)
        self.assertEqual(ix.codex_limits(), expected)
        self.assertEqual(ix.codex_limits()["codex"]["rl"]["primary"]["used_percent"], 34.5)  # newest wins

    def test_codex_counter_reset_and_compressed_duplicate(self):
        from compression import zstd

        plain = self.codex / "2026" / "rollout-z.jsonl"
        write(plain, codex_lines(self.t0, [(100, 40, 10), (20, 0, 2)]))
        zst = plain.with_name(plain.name + ".zst")
        zst.write_bytes(zstd.compress(plain.read_bytes()))
        ix = self.indexer()
        ix.reconcile()
        evs = self.events(ix, "codex")
        self.assertEqual([(e.tok.input, e.tok.cache_read, e.tok.output) for e in evs], [(60, 40, 10), (20, 0, 2)])
        self.assertEqual(sorted(map(key, evs)), sorted(map(key, TW.load_codex(root=self.codex))))
        plain.unlink()  # rollover to the compressed copy: replaced, never doubled
        ix.update_path(str(plain))
        self.assertEqual(sorted(map(key, self.events(ix, "codex"))), sorted(map(key, evs)))
        self.assertTrue(all(e.cwd is None for e in self.events(ix, "codex")))

    def test_old_counters_consumed_outside_window(self):
        old = NOW - timedelta(days=2)
        lines = codex_lines(old, [(1000, 0, 100)])
        lines.append(json.dumps({"type": "event_msg", "timestamp": iso(self.t0), "payload": {
            "type": "token_count", "info": {"total_token_usage": {"input_tokens": 1010, "output_tokens": 101}}}}))
        write(self.codex / "rollout-o.jsonl", lines)
        ix = self.indexer()
        ix.reconcile()
        self.assertEqual([(e.tok.input, e.tok.output) for e in self.events(ix)], [(10, 1)])

    def test_oversized_partial_skipped(self):
        p = self.claude / "p" / "big.jsonl"
        p.parent.mkdir(parents=True)
        with mock.patch("aitop.journals.MAX_PARTIAL", 100):
            p.write_text('{"usage": "' + "x" * 300)
            ix = self.indexer()
            ix.reconcile()
            with p.open("a") as fh:
                fh.write('"}\n' + claude_line("m1", self.t0) + "\n")
            ix.update_path(str(p))
        self.assertEqual(len(self.events(ix)), 1)
        self.assertEqual(ix.malformed(), 1)


def row(ts, total=1000, model="m", bucket="claude", est=None, rep=None, fresh=None, session="s"):
    return Row(ts, bucket, bucket, model, total, total if fresh is None else fresh, rep, est, session)


class ModelTest(unittest.TestCase):
    def test_windows_and_midnight(self):
        local = datetime(2026, 12, 12, 0, 2).astimezone()
        now = local.timestamp()
        m = UsageModel()
        m.set_rows([row(now - 60), row(now - 240 - 3600 * 0.5), row((local - timedelta(minutes=6)).timestamp())])
        s = m.snapshot(now)
        self.assertEqual(s.total.today.tokens, 1000)  # yesterday 23:57 excluded, 1 h window includes it
        self.assertEqual(s.total.h1.tokens, 3000)
        self.assertEqual(s.total.m5.tokens, 1000)

    def test_five_hour_block_boundaries_and_projection(self):
        from aitop.usage import current_block

        day = datetime(2026, 12, 12).astimezone()
        at = lambda h, m=0: (day + timedelta(hours=h, minutes=m)).timestamp()  # noqa: E731
        rows = [row(at(10, 20)), row(at(12)), row(at(15, 30))]
        b = current_block(rows, at(16))
        self.assertEqual((b.start, b.end, b.win.tokens), (at(15), at(20), 1000))  # 15:30 falls past 10:00+5h
        b = current_block(rows[:2], at(14))
        self.assertEqual((b.start, b.win.tokens), (at(10), 2000))
        tok, usd = b.projected(at(14))
        self.assertAlmostEqual(tok, 2000 + 2000 / (220 / 60) * 1)  # average rate since first event, 1 h left
        self.assertIsNone(usd)  # nothing priced
        self.assertIsNone(current_block(rows[:2], at(15)))  # block over, nothing newer

    @unittest.skipIf(TW is None, "Tokenwatch unavailable")
    def test_priced_example_and_partial(self):
        from aitop.usage import to_row

        prices = {"test-model": {"input": 2, "output": 10}}
        now = NOW.timestamp()
        ev = TW.Event("claude", NOW - timedelta(minutes=2), "test-model", TW.Tok(input=900, output=100), "s1")
        m = UsageModel()
        m.set_rows([to_row(TW, "claude", ev, prices)])
        s = m.snapshot(now)
        self.assertEqual(s.total.tpm, 200)
        self.assertAlmostEqual(s.total.m5.known_usd, 0.0028)
        self.assertAlmostEqual(s.total.usd_hr, 0.0336)
        self.assertEqual(s.total.m5.unpriced_share, 0)
        ev2 = TW.Event("claude", NOW - timedelta(minutes=1), "mystery", TW.Tok(input=1000), "s2")
        m.set_rows([to_row(TW, "claude", ev, prices), to_row(TW, "claude", ev2, prices)])
        s = m.snapshot(now)
        self.assertEqual(s.total.tpm, 400)
        self.assertAlmostEqual(s.total.m5.known_usd, 0.0028)  # unpriced never adds $0 as if known
        self.assertAlmostEqual(s.total.m5.unpriced_share, 0.5)

    def test_session_pace_partial_cost_and_anonymous_usage(self):
        # Use a local-noon base far from midnight and from the Windows epoch boundary.
        base = datetime(2026, 6, 8, 12).timestamp()
        model = UsageModel()
        model.set_rows([row(base + 600, rep=0.25), row(base + 900, est=0.10, fresh=200),
                        row(base + 920, model="new"), row(base + 990, session="")])
        snapshot = model.snapshot(base + 1000)
        session, = snapshot.sessions
        self.assertEqual(session.model, "new")
        self.assertEqual(session.m5.tokens / 5, 400)
        self.assertEqual(session.m5.fresh, 1200)
        self.assertEqual(session.m5.unpriced_share, 0.5)
        self.assertAlmostEqual(session.m5.known_usd * 12, 1.2)
        self.assertAlmostEqual(session.h1.known_usd, 0.35)
        self.assertEqual(session.today.tokens, 3000)
        late = model.snapshot(base + 920 + 3700)  # idle for over an hour, but still listed today
        self.assertEqual((late.sessions[0].h1.tokens, late.sessions[0].today.tokens), (0, 3000))
        self.assertEqual(sum(session.history), 3000)
        self.assertEqual(snapshot.total.h1.tokens, 4000)
        self.assertEqual(model.snapshot(base + 1300).sessions[0].m5.tokens, 0)

    def test_unpriced_only_shows_no_rate(self):
        m = UsageModel()
        now = NOW.timestamp()
        m.set_rows([row(now - 10)])
        s = m.snapshot(now)
        self.assertIsNone(s.total.usd_hr)


class LoaderTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, "getuid"), "requires POSIX file ownership")
    def test_missing_and_relative(self):
        self.assertEqual(load_tokenwatch(Path("/nonexistent/tokenwatch.py")), (None, "not found"))
        self.assertEqual(load_tokenwatch(Path("tokenwatch.py"))[1], "path must be absolute")

    @unittest.skipUnless(hasattr(os, "getuid"), "requires POSIX file ownership")
    def test_writable_by_others_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tokenwatch.py"
            p.write_text("x = 1\n")
            p.chmod(0o666)
            self.assertEqual(load_tokenwatch(p)[1], "writable by others")
            p.chmod(0o644)
            self.assertTrue(load_tokenwatch(p)[1].startswith("incompatible"))

    @unittest.skipIf(hasattr(os, "getuid"), "Windows-only loader behavior")
    def test_loader_refuses_plugins_without_posix_ownership(self):
        self.assertEqual(load_tokenwatch(), (None, "Tokenwatch requires POSIX file ownership checks"))

    def test_service_unavailable_message(self):
        s = UsageService(Path("/nonexistent/tokenwatch.py"))
        self.assertFalse(s.setup())
        self.assertEqual(s.snapshot.status, "unavailable")
        self.assertIn("--tokenwatch PATH", s.snapshot.reason)


class BundledUsageTest(unittest.TestCase):
    def test_clean_install_indexes_supported_journals_without_network_or_prices(self):
        now = NOW
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            env = {"CLAUDE_CONFIG_DIR": str(root / "claude"), "CODEX_HOME": str(root / "codex"),
                   "TOKENWATCH_OMP_HOME": str(root / "omp"), "AITOP_ANTLER_SESSIONS": str(root / "antler")}
            with mock.patch.dict(os.environ, env), mock.patch(
                "aitop.usage.DEFAULT_TOKENWATCH", root / "absent.py"
            ), mock.patch("socket.create_connection", side_effect=AssertionError("unexpected network")):
                s = UsageService(clock=now.timestamp)
                self.assertTrue(s.setup())
                s.indexer.indexing = False
                s.tick()
                self.assertIsNone(s.snapshot.last_event)
                self.assertEqual(s.snapshot.status, "ready")
                t = now - timedelta(minutes=2)
                write(root / "claude/projects/work/run.jsonl", [claude_line("a", t, inp=10, out=5)])
                write(root / "codex/sessions/run.jsonl", codex_lines(t, [(12, 3, 8)]))
                write(root / "omp/agent/sessions/run.jsonl", omp_lines(t))
                write(root / "antler/run.jsonl", omp_lines(t))
                s.indexer.reconcile()
                s.tick()
                self.assertEqual(s.snapshot.total.m5.tokens, 405)
                self.assertIsNone(s.snapshot.total.usd_hr)
                self.assertEqual({row.source for row in s.snapshot.sessions}, {"claude", "codex", "omp", "antler"})


@unittest.skipIf(TW is None, "Tokenwatch unavailable")
class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        env = {"CLAUDE_CONFIG_DIR": str(self.tmp / "claude"), "CODEX_HOME": str(self.tmp / "codex"),
               "TOKENWATCH_OMP_HOME": str(self.tmp / "omp"), "AITOP_ANTLER_SESSIONS": str(self.tmp / "antler"),
               "XDG_CACHE_HOME": str(self.tmp / "cache"), "XDG_CONFIG_HOME": str(self.tmp / "config")}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("TOKENWATCH_CURSOR_LIVE", None)

    def service(self, now):
        s = UsageService(clock=lambda: now)
        self.assertTrue(s.setup())
        return s

    def test_cursor_live_merge_and_sync_replacement(self):
        now = NOW
        cache = self.tmp / "cache" / "tokenwatch"
        cache.mkdir(parents=True)
        t1 = int((now - timedelta(minutes=10)).timestamp() * 1000)
        t2 = int((now - timedelta(minutes=3)).timestamp() * 1000)
        (cache / "cursor_events.json").write_text(json.dumps(
            {"version": 3, "synced_ms": t1, "rows": [[t1, "grok-x", 100, 0, 0, 10, 150, "conv1"]]}))
        live = [{"finished_ms": t1 + 20_000, "model": "grok-x", "session": "conv1", "input": 100, "output": 10},
                {"finished_ms": t2, "model": "grok-x", "session": "conv2", "input": 500, "output": 50}]
        (cache / "cursor_live.jsonl").write_text("\n".join(json.dumps(r) for r in live) + "\n")
        s = self.service(now.timestamp())
        s.tick()
        want = TW.merge_cursor_with_live(TW.cursor_load_events(cookie=None, sync=False, warn=False, live=False),
                                         TW.load_cursor_live_records(now), now)
        self.assertEqual(sorted(map(key, s.cursor_events)), sorted(map(key, want)))
        self.assertEqual(s.snapshot.buckets["cursor"].today.tokens, 660)
        self.assertEqual(s.snapshot.buckets["cursor"].today.reported_usd, 1.5)
        # dashboard sync catches up with the live-only turn: replaced, not added
        (cache / "cursor_events.json").write_text(json.dumps(
            {"version": 3, "synced_ms": t2, "rows": [[t1, "grok-x", 100, 0, 0, 10, 150, "conv1"],
                                                     [t2 + 5000, "grok-x", 500, 0, 0, 50, 200, "conv2"]]}))
        s.last_poll = 0
        s.tick()
        self.assertEqual(s.snapshot.buckets["cursor"].today.tokens, 660)
        self.assertEqual(s.snapshot.buckets["cursor"].today.reported_usd, 3.5)
        self.assertGreater(s.snapshot.cursor_age, -5)

    def test_missing_then_invalid_price_table(self):
        s = self.service(NOW.timestamp())
        write(Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "p" / "a.jsonl",
              [claude_line("m1", NOW - timedelta(minutes=1), inp=900, out=100, model="test-model")])
        s.indexer.reconcile()
        s.tick()
        self.assertEqual(s.snapshot.prices, "none")
        self.assertEqual(s.snapshot.total.tpm, 200)
        self.assertIsNone(s.snapshot.total.usd_hr)
        cfg = Path(os.environ["XDG_CONFIG_HOME"]) / "tokenwatch"
        cfg.mkdir(parents=True)
        (cfg / "prices.json").write_text(json.dumps({"test-model": {"input": 2, "output": 10}}))
        s.last_poll = 0
        s.tick()
        self.assertEqual(s.snapshot.prices, "loaded")
        self.assertAlmostEqual(s.snapshot.total.usd_hr, 0.0336)
        (cfg / "prices.json").write_text("{not json")
        s.last_poll = 0
        s.tick()
        self.assertEqual(s.snapshot.prices, "invalid")
        self.assertIsNone(s.snapshot.total.usd_hr)


if __name__ == "__main__":
    unittest.main()
