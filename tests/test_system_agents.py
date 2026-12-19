import unittest
from types import SimpleNamespace

from aitop.agents import AgentDetector, classify
from aitop.system import Proc, ProcTracker, counter_rates, sort_procs


def row(pid, create, user, system=0.0, ppid=1, name="p", rss=100, status="running", uid=501):
    return {"pid": pid, "ppid": ppid, "name": name, "create_time": create,
            "cpu_times": SimpleNamespace(user=user, system=system) if user is not None else None,
            "memory_info": SimpleNamespace(rss=rss) if rss is not None else None,
            "status": status, "num_threads": 1, "uids": SimpleNamespace(real=uid)}


class ProcTrackerTest(unittest.TestCase):
    def test_cpu_is_share_of_one_core(self):
        t = ProcTracker()
        t.update([row(10, 1.0, 1.0, 0.5)], now=100.0)
        (p,) = t.update([row(10, 1.0, 2.0, 1.0)], now=101.0)  # +1.5 cpu seconds in 1 s
        self.assertAlmostEqual(p.cpu, 150.0)

    def test_pid_reuse_has_no_spike(self):
        t = ProcTracker()
        t.update([row(10, 1.0, 500.0)], now=100.0)
        (p,) = t.update([row(10, 2.0, 0.2)], now=101.0)  # same pid, new identity
        self.assertIsNone(p.cpu)

    def test_denied_fields_and_exit(self):
        t = ProcTracker()
        t.update([row(10, 1.0, None, rss=None), row(11, 1.0, 1.0)], now=100.0)
        procs = t.update([row(10, 1.0, None, rss=None)], now=101.0)  # 11 exited
        self.assertEqual([(p.pid, p.cpu, p.rss) for p in procs], [(10, None, None)])
        self.assertNotIn((11, 1.0), t.prev)

    def test_zombies_skipped(self):
        t = ProcTracker()
        self.assertEqual(t.update([row(10, 1.0, 1.0, status="zombie")], now=1.0), [])

    def test_counter_reset_and_new_device_dropped(self):
        prev = {"en0": (1000, 500), "en1": (10, 10)}
        cur = {"en0": (3000, 1500), "en1": (5, 20), "en2": (99, 99)}
        self.assertEqual(counter_rates(prev, cur, 2.0), {"en0": (1000.0, 500.0)})
        self.assertEqual(counter_rates(prev, cur, 0.0), {})

    def test_sort_order(self):
        mk = lambda pid, cpu, rss: Proc(pid, 1, 0.0, "x", cpu, rss, "running", 1, 501)
        procs = [mk(3, 5.0, 10), mk(1, 5.0, 10), mk(2, 5.0, 99), mk(4, None, 1000)]
        self.assertEqual([p.pid for p in sort_procs(procs)], [2, 1, 3, 4])
        self.assertEqual([p.pid for p in sort_procs(procs, "rss")], [4, 2, 1, 3])


class CpuUsageTest(unittest.TestCase):
    def test_host_usage_comes_from_moving_cores_and_stale_core_keeps_last_value(self):
        from collections import namedtuple

        from aitop.system import cpu_usage
        T = namedtuple("T", "user nice system idle")
        prev = [T(10, 0, 5, 85), T(20, 0, 0, 80)]
        cur = [T(16, 0, 7, 87), T(20, 0, 0, 80)]  # core 0: 8 of 10 ticks busy; core 1 counters did not move
        cores, total = cpu_usage(prev, cur, [0.0, 42.0], None)
        self.assertAlmostEqual(cores[0], 80.0)
        self.assertEqual(cores[1], 42.0)  # not a false 0%
        busy, user, system = total
        self.assertAlmostEqual(busy, 80.0)
        self.assertAlmostEqual(user, 60.0)
        self.assertAlmostEqual(system, 20.0)
        self.assertEqual(cpu_usage(prev, prev, [5.0, 6.0], (1.0, 2.0, 3.0)), ((5.0, 6.0), (1.0, 2.0, 3.0)))


class ProcessCadenceTest(unittest.TestCase):
    def test_fast_system_samples_reuse_process_data_until_due_or_forced(self):
        from aitop.system import SystemSampler

        times = iter((100.0, 100.25, 100.5, 100.75))
        scans = iter(([row(10, 1, 1.0)], [row(10, 1, 1.25)], [row(11, 2, 0.0)]))
        sampler = SystemSampler(clock=lambda: next(times), scan=lambda: next(scans))
        sampler.sample()
        intermediate = sampler.sample()
        due = sampler.sample()
        forced = sampler.sample(force_processes=True)
        self.assertEqual(intermediate.t, 100.25)
        self.assertEqual(intermediate.proc_sampled_at, 100.0)
        self.assertIsNone(intermediate.procs[0].cpu)
        self.assertEqual((due.proc_sampled_at, due.procs[0].cpu), (100.5, 50.0))
        self.assertEqual([p.pid for p in forced.procs], [11])
        self.assertEqual(forced.proc_sampled_at, 100.75)


class MemoryBreakdownTest(unittest.TestCase):
    def test_swap_rate_counts_swap_not_file_pageins_and_matches_activity_monitor(self):
        from unittest import mock

        from aitop import system

        stats = [system.VMStatistics64(internal=500, purgeable=20, external=300, compressor=40, pageins=1000,
                                       swapins=10, swapouts=4, compressions=100, decompressions=50),
                 system.VMStatistics64(internal=500, purgeable=20, external=300, compressor=40, pageins=3000,
                                       swapins=12, swapouts=4, compressions=160, decompressions=50)]
        clock = iter((100.0, 102.0))
        with mock.patch.object(system, "vm_statistics", side_effect=stats):
            sampler = system.SystemSampler(clock=lambda: next(clock), scan=lambda: ())
            first, second = sampler.sample(), sampler.sample()
        page = system.PAGE
        self.assertIsNone(first.swap_in)
        self.assertEqual((second.mem_app, second.mem_cached, second.mem_compressed),
                         (480 * page, 320 * page, 40 * page))
        self.assertEqual((second.swap_in, second.swap_out), (page, 0.0))  # 2 swapins over 2 s, not 2000 pageins
        self.assertEqual((second.page_in, second.compress, second.decompress), (1000 * page, 30 * page, 0.0))


class ClassifyTest(unittest.TestCase):
    def test_known_clients(self):
        cases = [
            (("/Users/u/.local/share/claude/versions/2.1.3", ["claude"]), ("Claude Code", "client")),
            (("/opt/homebrew/bin/node", ["node", "/opt/homebrew/lib/node_modules/@openai/codex/bin/codex.js"]), ("Codex", "client")),
            (("/x/codex", ["/x/codex", "app-server", "--listen"]), ("Codex app server", "service")),
            (("/Users/u/.grok/downloads/agent-host-1/agent", ["grok"]), ("Grok", "client")),
            (("/Users/u/.grok/downloads/agent-host-1/agent", ["cursor-agent"]), ("Cursor Agent", "client")),
            (("/Users/u/.grok/downloads/agent-host-1/agent", ["agent"]), ("Agent host", "client")),
            (("/Users/u/.local/bin/omp.123.bak", ["omp"]), ("omp", "client")),
            (("/Users/u/.local/bin/omp", ["omp", "__omp_worker_daemon"]), ("omp worker", "service")),
            (("/Users/u/.bun/bin/bun", ["bun", "/p/antler-harness/packages/coding-agent/src/cli.ts"]), ("Antler", "client")),
            (("/usr/local/bin/ollama", ["ollama", "run", "llama3"]), ("Ollama", "client")),
            (("/usr/local/bin/ollama", ["ollama", "serve"]), ("ollama serve", "service")),
        ]
        for (exe, argv), want in cases:
            k = classify(exe, argv)
            self.assertEqual((k.tool, k.role), want, argv)

    def test_prompt_text_never_matches(self):
        self.assertIsNone(classify("/usr/bin/python3", ["python3", "tool.py", "ask codex and claude"]))
        self.assertIsNone(classify("/usr/bin/vim", ["vim", "codex-notes.md"]))
        self.assertIsNone(classify("/bin/zsh", ["zsh", "-c", "omp run"]))


class DetectorTest(unittest.TestCase):
    def setUp(self):
        self.ev = {
            100: ("/Users/u/.local/bin/omp", ["omp"]),
            101: ("/usr/bin/python3", ["python3", "decomp.py", "please run codex"]),
            102: ("/opt/ida/idat", ["idat"]),
            103: ("/opt/ida/idat", ["idat"]),
            104: ("/Users/u/.local/share/claude/versions/2", ["claude"]),  # independent subagent
            105: ("/bin/rg", ["rg"]),
            106: ("/Users/u/.local/bin/omp", ["omp", "__omp_worker_js_eval_process"]),  # helper of 100
            200: ("/opt/homebrew/bin/node", ["node", "/n/@openai/codex/bin/codex.js"]),
            201: ("/n/codex-darwin-arm64/bin/codex", ["codex"]),
            202: ("/bin/zsh", ["zsh"]),
            300: ("/usr/bin/denied", None),
        }

    def evidence(self, pid, create):
        e = self.ev.get(pid)
        return None if e is None or e[1] is None else e

    def procs(self):
        mk = lambda pid, ppid, cpu, uid=501: Proc(pid, ppid, 1.0, f"p{pid}", cpu, 1000, "running", 1, uid)
        return [mk(1, 0, 0.0, 0), mk(100, 1, 2.0), mk(101, 100, 1.0), mk(102, 101, 40.0), mk(103, 101, 30.0),
                mk(104, 100, 5.0), mk(105, 104, 7.0), mk(106, 100, 3.0), mk(200, 1, 1.0), mk(201, 200, 4.0),
                mk(202, 201, 0.5), mk(300, 1, 9.0), mk(400, 1, 50.0, uid=0)]

    def test_tree_attribution(self):
        d = AgentDetector(uid=501, evidence=self.evidence)
        agents = {a.pid: a for a in d.update(self.procs())}
        self.assertEqual(set(agents), {100, 104, 200})
        omp = agents[100]
        self.assertEqual(omp.self_cpu, 2.0)
        self.assertAlmostEqual(omp.tree_cpu, 2.0 + 1.0 + 40.0 + 30.0 + 3.0)  # subagent tree excluded
        self.assertEqual(omp.children, 4)
        self.assertAlmostEqual(agents[104].tree_cpu, 12.0)
        codex = agents[200]
        self.assertEqual((codex.tool, codex.wrapped, codex.children), ("Codex", 1, 1))
        self.assertAlmostEqual(codex.tree_cpu, 5.5)
        total = sum(a.tree_cpu for a in agents.values())
        self.assertAlmostEqual(total, 76.0 + 12.0 + 5.5)  # every process counted once
        self.assertEqual(d.owner[102], "omp")

    def test_identity_cached_and_exit_forgotten(self):
        calls = []

        def ev(pid, create):
            calls.append(pid)
            return self.evidence(pid, create)
        d = AgentDetector(uid=501, evidence=ev)
        procs = self.procs()
        d.update(procs)
        n = len(calls)
        d.update(procs)
        self.assertEqual(len(calls), n)
        self.assertNotIn(400, calls)  # other users are never inspected
        d.update([p for p in procs if p.pid != 104])
        self.assertNotIn((104, 1.0), d.kinds)


if __name__ == "__main__":
    unittest.main()
