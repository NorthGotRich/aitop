import json
import unittest

from aitop import limits as LM
from aitop.ui import State, _change, _interval_step

NOW = 1_800_000_000.0


def responder(routes):
    """Fake https_get: host+path -> (status, body dict); records the headers each call sent."""
    calls = []

    def get(host, path, headers):
        calls.append((host, path, headers))
        status, body = routes[host + path]
        return status, {}, json.dumps(body).encode()
    return get, calls


class ProviderParseTest(unittest.TestCase):
    def test_claude_windows_and_dollar_limits(self):
        get, calls = responder({"api.anthropic.com/api/oauth/usage": (200, {
            "five_hour": {"utilization": 31.0, "resets_at": "2027-01-15T09:50:00+00:00"},
            "seven_day": {"utilization": 96.0, "resets_at": "2027-01-15T07:00:00Z"},
            "seven_day_opus": None,
            "extra_usage": {"utilization": None, "used_dollars": 5.0, "limit_dollars": 20.0}})})
        windows, _, _ = LM.Claude().fetch("tok", get)
        self.assertEqual([(w.label, w.used_pct) for w in windows],
                         [("5-hour", 31.0), ("7-day", 96.0), ("extra usage", 25.0)])
        self.assertEqual(windows[0].length_s, 18000)
        self.assertEqual(calls[0][2]["Authorization"], "Bearer tok")

    def test_codex_windows_credits_and_account_header(self):
        get, calls = responder({"chatgpt.com/backend-api/wham/usage": (200, {
            "plan_type": "plus",
            "rate_limit": {"limit_reached": False,
                           "primary_window": {"used_percent": 43, "limit_window_seconds": 18000, "reset_at": NOW + 60},
                           "secondary_window": {"used_percent": 13, "limit_window_seconds": 604800}},
            "credits": {"has_credits": True, "balance": "12"}})})
        windows, plan, notes = LM.Codex().fetch("tok acct-1", get)
        self.assertEqual([(w.label, w.used_pct) for w in windows], [("5-hour", 43.0), ("7-day", 13.0)])
        self.assertEqual((plan, notes), ("plus", ("credits 12",)))
        self.assertEqual(calls[0][2]["ChatGPT-Account-Id"], "acct-1")

    def test_cursor_cycle_pools(self):
        get, _ = responder({"cursor.com/api/usage-summary": (200, {
            "billingCycleStart": "2027-01-01T00:00:00Z", "billingCycleEnd": "2027-01-31T00:00:00Z",
            "membershipType": "pro",
            "individualUsage": {"plan": {"totalPercentUsed": 60.6, "autoPercentUsed": 58.6, "apiPercentUsed": 100,
                                         "used": 1200, "limit": 2000},
                                "onDemand": {"enabled": True, "used": 150, "limit": None}}})})
        windows, plan, notes = LM.Cursor().fetch("cookie", get)
        self.assertEqual([w.label for w in windows], ["cycle total", "cycle Auto", "cycle API"])
        self.assertEqual(windows[0].length_s, 30 * 86400)
        self.assertEqual(plan, "pro")
        self.assertEqual(notes, ("pool $12.00 of $20.00", "on-demand $1.50"))

    def test_copilot_quota_snapshots_skip_unlimited(self):
        get, _ = responder({"api.github.com/copilot_internal/user": (200, {
            "copilot_plan": "individual", "quota_reset_date_utc": "2027-02-01T00:00:00Z",
            "quota_snapshots": {"chat": {"percent_remaining": 75.0, "remaining": 150, "entitlement": 200},
                                "premium_interactions": {"unlimited": True, "percent_remaining": 100}}})})
        windows, plan, _ = LM.Copilot().fetch("gh", get)
        self.assertEqual([(w.label, w.used_pct, w.detail) for w in windows], [("month chat", 25.0, "50 of 200")])
        self.assertEqual(plan, "individual")

    def test_custom_provider_paths(self):
        spec = {"name": "acme", "url": "https://api.acme.dev/v1/usage?x=1", "header": "X-Key", "prefix": "",
                "windows": [{"label": "daily", "used": "data.used", "limit": "data.limit", "resets_at": "data.reset"},
                            {"label": "pct", "used_pct": "items.0.p"}]}
        get, calls = responder({"api.acme.dev/v1/usage?x=1": (200, {
            "data": {"used": 30, "limit": 120, "reset": NOW + 10}, "items": [{"p": 7}]})})
        windows, _, _ = LM.Custom(spec).fetch("k", get)
        self.assertEqual([(w.label, w.used_pct) for w in windows], [("daily", 25.0), ("pct", 7.0)])
        self.assertEqual(calls[0][2]["X-Key"], "k")
        with self.assertRaises(LM.LoginError):
            LM.Custom({**spec, "url": "http://insecure.example/x"}).fetch("k", get)


class ProjectionTest(unittest.TestCase):
    def test_linear_pace_and_young_window(self):
        w = LM.Window("5-hour", 40.0, NOW + 2.5 * 3600, 5 * 3600)
        self.assertAlmostEqual(w.projected(NOW), 80.0)  # half the window gone, 40% used
        self.assertIsNone(LM.Window("5-hour", 5.0, NOW + 4.9 * 3600, 5 * 3600).projected(NOW))


class ServiceTest(unittest.TestCase):
    def service(self, routes, keychain=None):
        get, calls = responder(routes)
        clock = [NOW]
        svc = LM.LimitsService(providers=[LM.OpenRouter()], get=get, clock=lambda: clock[0],
                               keychain=keychain or (lambda name: "sk-or-x"))
        return svc, calls, clock

    def test_live_then_stale_keeps_numbers_and_backs_off(self):
        routes = {"openrouter.ai/api/v1/key": (200, {"data": {"usage": 5.0, "limit": 20.0}})}
        svc, calls, clock = self.service(routes)
        svc.configure({"openrouter": "token"}, 15)
        slot = svc.slots["openrouter"]
        svc.step(slot)
        r = svc.snapshot()["openrouter"]
        self.assertEqual((r.status, r.windows[0].used_pct), ("live", 25.0))
        self.assertEqual(slot.next_at, NOW + 15)
        routes["openrouter.ai/api/v1/key"] = (503, {})
        clock[0] += 15
        svc.step(slot)
        r = svc.snapshot()["openrouter"]
        self.assertEqual((r.status, r.windows[0].used_pct, r.fetched_at), ("stale", 25.0, NOW))
        self.assertGreater(slot.next_at, clock[0] + 15)

    def test_rejected_login_is_an_error_not_stale(self):
        svc, _, _ = self.service({"openrouter.ai/api/v1/key": (401, {})})
        svc.configure({"openrouter": "token"}, 15)
        svc.step(svc.slots["openrouter"])
        r = svc.snapshot()["openrouter"]
        self.assertEqual(r.status, "error")
        self.assertIn("401", r.error)

    def test_missing_token_and_nudge_floor(self):
        svc, calls, clock = self.service({}, keychain=lambda name: None)
        svc.configure({"openrouter": "token"}, 60)
        slot = svc.slots["openrouter"]
        svc.step(slot)
        self.assertEqual(svc.snapshot()["openrouter"].status, "error")
        self.assertEqual(calls, [])
        slot.fails, slot.next_at, slot.last_try = 0, NOW + 60, NOW
        svc.nudge("openrouter")
        self.assertEqual(slot.next_at, NOW + LM.MIN_GAP)

    def test_claude_is_never_polled_faster_than_once_a_minute(self):
        get, _ = responder({"api.anthropic.com/api/oauth/usage": (200, {"five_hour": {"utilization": 10}})})
        svc = LM.LimitsService(providers=[LM.Claude()], get=get, clock=lambda: NOW, keychain=lambda name: "tok")
        svc.configure({"claude": "token"}, 5)
        slot = svc.slots["claude"]
        svc.step(slot)
        self.assertEqual(slot.next_at, NOW + 60)
        slot.next_at = NOW + 300
        svc.nudge("claude")
        self.assertEqual(slot.next_at, NOW + 60)


class OptionsTest(unittest.TestCase):
    def test_account_modes_cycle_and_refresh_steps(self):
        st = State(providers=[("claude", "Claude", True), ("openrouter", "OpenRouter", False)])
        _change(st, "acct:claude", 1)
        self.assertEqual(st.accounts, {"claude": "app"})
        _change(st, "acct:claude", 1)
        _change(st, "acct:openrouter", 1)
        self.assertEqual(st.accounts, {"claude": "token", "openrouter": "token"})
        _change(st, "acct:claude", 1)
        self.assertEqual(st.accounts, {"openrouter": "token"})
        _change(st, "limits_refresh", -1)
        self.assertEqual(st.limits_refresh, 10)
        for _ in range(5):
            _change(st, "limits_refresh", -1)
        self.assertEqual(st.limits_refresh, 5)

    def test_r_requests_refresh_of_every_connected_provider(self):
        from types import SimpleNamespace

        from aitop.ui import Monitor, handle_key

        st = State(accounts={"claude": "app", "codex": "token"})
        handle_key(st, "r")
        self.assertTrue(st.refresh_now)
        polled = []
        mon = SimpleNamespace(limits=SimpleNamespace(poll_now=polled.append, configure=lambda *a: None),
                              limits_applied=None)
        Monitor.apply_accounts(mon, st)
        self.assertEqual(sorted(polled), ["claude", "codex"])
        self.assertEqual(st.poll_request, "")

    def test_interval_steps_reach_50ms(self):
        self.assertEqual([_interval_step(v, -1) for v in (1000, 500, 100, 50)], [900, 450, 50, 50])
        self.assertEqual([_interval_step(v, 1) for v in (450, 1900, 2000, 10000)], [500, 2000, 2500, 10000])


if __name__ == "__main__":
    unittest.main()
