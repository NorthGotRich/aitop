import socket
import unittest
from collections import namedtuple
from types import SimpleNamespace
from unittest.mock import patch

from aitop import agents, mac, system


class PortabilityTest(unittest.TestCase):
    def test_cpu_counters_without_nice(self):
        ticks = namedtuple('Ticks', 'user system idle interrupt dpc')
        before = [ticks(5, 10, 20, 0, 0)]
        after = [ticks(9, 12, 23, 1, 0)]
        self.assertEqual(system.cpu_usage(before, after, [], None), ((70.0,), (70.0, 40.0, 20.0)))

    def test_windows_keeps_active_ethernet_but_excludes_loopback_and_link_local(self):
        def addr(family, address):
            return SimpleNamespace(family=family, address=address)

        interfaces = {
            'Ethernet': [addr(socket.AF_INET, '192.0.2.10')],
            'Wi-Fi': [addr(socket.AF_INET6, 'fe80::1234%8')],
            'Loopback': [addr(socket.AF_INET, '127.0.0.1')],
            'Down': [addr(socket.AF_INET, '192.0.2.20')],
        }
        with (patch.object(system.sys, 'platform', 'win32'),
              patch.object(system.psutil, 'net_if_addrs', return_value=interfaces),
              patch.object(system.psutil, 'net_if_stats', return_value={
                  name: SimpleNamespace(isup=name != 'Down') for name in interfaces
              })):
            self.assertEqual(system.active_links(), {'Ethernet'})

    def test_windows_agent_executables_and_launchers(self):
        with patch.object(agents.sys, 'platform', 'win32'):
            self.assertEqual(agents.classify(r'C:\Tools\CLAUDE.EXE', []).tool, 'Claude Code')
            agent = agents.classify(r'C:\Tools\bun.exe', [
                'bun', r'C:\repo\antler-harness\packages\coding-agent\src\cli.ts', '__omp_worker',
            ])
            self.assertEqual((agent.tool, agent.role), ('Antler', 'service'))

    def test_non_mac_hardware_is_unavailable_without_opening_iokit(self):
        with patch.object(mac.sys, 'platform', 'win32'):
            sample = mac.MacSensors().sample()
        self.assertEqual(sample.fans.status, 'unavailable')
        self.assertIn('requires macOS', sample.fans.reason)
        self.assertIsNone(sample.gpu)
        self.assertIsNone(sample.power)
