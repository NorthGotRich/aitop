import json
import unittest
import urllib.parse

from agenttop.cloud import (BACKOFF_MAX, POLL, CloudMonitor, CloudSource, CursorProvider, GitHubProvider,
                            HTTPFailure, SourceStatus)

SECRET = "sk-SECRET-TOKEN-123"
PROMPT = "SENTINEL-PROMPT fix my \x1b[31mbug"


class FakeHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, host, path, headers):
        self.calls.append((host, path, headers))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        status, body, hdrs = r if len(r) == 3 else (*r, {})
        return status, hdrs, body if isinstance(body, bytes) else json.dumps(body).encode()


def cursor_item(i, status="ACTIVE"):
    return {"id": i, "status": status, "name": PROMPT, "createdAt": "2026-12-12T10:00:00Z",
            "updatedAt": "2026-12-12T10:05:00Z", "target": {"url": "https://example.invalid/pr/1"}}


def gh_task(i, state="in_progress"):
    return {"id": i, "state": state, "name": PROMPT, "created_at": "2026-12-12T10:00:00Z",
            "updated_at": "2026-12-12T10:05:00Z", "html_url": "https://example.invalid"}


class CursorTest(unittest.TestCase):
    def test_pagination_states_and_headers(self):
        http = FakeHTTP([
            (200, {"items": [cursor_item("a1"), cursor_item("a2", "IDLE")], "nextCursor": "c/1 2"}),
            (200, {"items": [cursor_item("a3", "ARCHIVED"), cursor_item("a4", "WEIRD")]}),
        ])
        jobs, truncated = CursorProvider(SECRET, http).fetch()
        self.assertFalse(truncated)
        self.assertEqual([(j.id, j.state) for j in jobs], [("a1", "running"), ("a2", "idle"), ("a4", "unknown")])
        host, path, headers = http.calls[1]
        self.assertEqual(host, "api.cursor.com")
        self.assertIn("cursor=" + urllib.parse.quote("c/1 2", safe=""), path)
        self.assertEqual(headers["Authorization"], f"Bearer {SECRET}")
        self.assertEqual(headers["User-Agent"], "agenttop")

    def test_repeated_cursor_truncates(self):
        http = FakeHTTP([(200, {"items": [], "nextCursor": "x"}), (200, {"items": [], "nextCursor": "x"})])
        self.assertEqual(CursorProvider(SECRET, http).fetch(), ([], True))

    def test_page_limit_truncates(self):
        http = FakeHTTP([(200, {"items": [cursor_item(f"i{n}")], "nextCursor": f"n{n}"}) for n in range(6)])
        jobs, truncated = CursorProvider(SECRET, http).fetch()
        self.assertTrue(truncated)
        self.assertEqual(len(http.calls), 5)


class GitHubTest(unittest.TestCase):
    def test_pages_until_short_page(self):
        http = FakeHTTP([
            (200, {"tasks": [gh_task(n) for n in range(100)], "total_active_count": 150}),
            (200, {"tasks": [gh_task(100, "waiting_for_user"), gh_task(101, "timed_out"), gh_task(102, "new?")]}),
        ])
        jobs, truncated = GitHubProvider(SECRET, http).fetch()
        self.assertFalse(truncated)
        self.assertEqual(len(jobs), 103)
        self.assertEqual([j.state for j in jobs[-3:]], ["needs input", "failed", "unknown"])
        _, path, headers = http.calls[1]
        self.assertIn("page=2", path)
        self.assertEqual(headers["X-GitHub-Api-Version"], "2026-03-10")
        self.assertEqual(headers["Accept"], "application/vnd.github+json")

    def test_total_active_count_stops(self):
        http = FakeHTTP([(200, {"tasks": [gh_task(n) for n in range(100)], "total_active_count": 100})])
        self.assertEqual(len(GitHubProvider(SECRET, http).fetch()[0]), 100)
        self.assertEqual(len(http.calls), 1)


class SourceTest(unittest.TestCase):
    def source(self, responses, cls=CursorProvider):
        self.http = FakeHTTP(responses)
        return CloudSource(cls(SECRET, self.http, wall=lambda: 1000.0), wall=lambda: 1000.0)

    def test_stale_then_recovery_and_empty_clears(self):
        s = self.source([
            (200, {"items": [cursor_item("a1")]}),
            HTTPFailure("transport"),
            (200, b"not json"),
            (200, {"items": [cursor_item("a1"), cursor_item("b2")]}),
            (200, {"items": []}),
        ])
        self.assertEqual(s.step(), POLL)
        self.assertEqual(s.step(), POLL)  # first failure
        self.assertEqual((s.status.status, [j.id for j in s.status.jobs]), ("stale", ["a1"]))
        self.assertEqual(s.step(), POLL * 2)  # decode error, backoff grows
        self.assertEqual(s.status.detail, "decode error")
        self.assertEqual(s.step(), POLL)
        self.assertEqual(s.status.status, "live")
        s.step()
        self.assertEqual(s.status.jobs, ())

    def test_schema_error_keeps_rows(self):
        s = self.source([(200, {"items": [cursor_item("a1")]}), (200, {"items": "nope"})])
        s.step()
        s.step()
        self.assertEqual((s.status.status, len(s.status.jobs)), ("stale", 1))

    def test_unauthorized_pauses(self):
        s = self.source([(401, {"message": "bad"})])
        self.assertIsNone(s.step())
        self.assertEqual((s.status.status, s.status.detail), ("paused", "unauthorized 401"))

    def test_rate_limit_respects_retry_after(self):
        s = self.source([(429, b"", {"retry-after": "900"}), (403, b"", {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1400"})],
                        GitHubProvider)
        self.assertEqual(s.step(), 900.0)
        self.assertEqual(s.step(), 400.0)  # rate-limit 403 is not an auth pause
        self.assertEqual(s.status.status, "stale")

    def test_backoff_capped(self):
        s = self.source([HTTPFailure("transport")] * 6)
        delays = [s.step() for _ in range(6)]
        self.assertEqual(delays[-1], BACKOFF_MAX)

    def test_same_ids_across_providers_distinct(self):
        a = self.source([(200, {"items": [cursor_item("42")]})])
        a.step()
        b = self.source([(200, {"tasks": [gh_task("42")]})], GitHubProvider)
        b.step()
        keys = {(j.provider, j.id) for j in a.status.jobs + b.status.jobs}
        self.assertEqual(len(keys), 2)

    def test_no_names_or_secrets_retained(self):
        s = self.source([(200, {"items": [cursor_item("a1")]})])
        s.step()
        blob = repr(s.status)
        for bad in (SECRET, "SENTINEL", "example.invalid", "\x1b"):
            self.assertNotIn(bad, blob)


class MonitorTest(unittest.TestCase):
    def test_offline_and_missing_keys_make_no_requests(self):
        http = FakeHTTP([])
        m = CloudMonitor(offline=True, environ={"AGENTTOP_CURSOR_API_KEY": SECRET}, get=http)
        m.start()
        m.close()
        self.assertEqual([s.status for s in m.snapshot()], ["offline", "offline"])
        m = CloudMonitor(environ={}, get=http)
        m.start()
        m.close()
        self.assertEqual([s.status for s in m.snapshot()], ["not configured", "not configured"])
        self.assertEqual(http.calls, [])

    def test_render_hides_prompts(self):
        from agenttop.render import Canvas
        from agenttop.ui import Painter, State
        from test_usage import fake_monitor

        mon = fake_monitor()
        http = FakeHTTP([(200, {"items": [cursor_item("job-\x1b]0;evil\x07x")]})])
        src = CloudSource(CursorProvider(SECRET, http), wall=lambda: 1000.0)
        src.step()
        mon.cloud.snapshot = lambda: (src.status, SourceStatus("github", "not configured"))
        cv = Canvas(120, 36)
        Painter(mon, State(view="agents"), cv, now=1100.0).draw()
        text = cv.text()
        self.assertIn("cursor", text)
        self.assertIn("job-]0;", text)
        for bad in (SECRET, "SENTINEL", "\x1b", "\x07"):
            self.assertNotIn(bad, text)


if __name__ == "__main__":
    unittest.main()
