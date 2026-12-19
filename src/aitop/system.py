"""Host and process sampling with psutil; no subprocess per frame."""
from __future__ import annotations

import ctypes
import ipaddress
import os
import platform
import re
import socket
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import psutil

HISTORY = 300  # 5 min at 1 Hz: enough samples to fill a full-width braille graph
SPARK = 16
PROC_ATTRS = ["pid", "ppid", "name", "create_time", "cpu_times", "memory_info", "status", "num_threads"]
if hasattr(psutil.Process, "uids"):
    PROC_ATTRS.append("uids")
NET_SCOPE = re.compile(r"^en\d+$")  # physical/Wi-Fi links; utun/bridge/awdl tunnels would double count
DATA_VOLUME = "/System/Volumes/Data"  # APFS user data; "/" is the small sealed system snapshot


def active_links() -> set[str]:
    """Up interfaces with usable addresses; macOS counts its en* links only."""
    stats = psutil.net_if_stats()
    out = set()
    for name, addrs in psutil.net_if_addrs().items():
        if (sys.platform == "darwin" and not NET_SCOPE.match(name)) or name not in stats or not stats[name].isup:
            continue
        for a in addrs:
            if a.family not in (socket.AF_INET, socket.AF_INET6) or not a.address:
                continue
            address = ipaddress.ip_address(a.address)
            if not (address.is_loopback or address.is_link_local or address.is_unspecified):
                out.add(name)
                break
    return out


class History:
    """Fixed-length ring of floats (None = unknown)."""

    def __init__(self, n: int = HISTORY):
        self.data: deque[float | None] = deque([None] * n, maxlen=n)

    def push(self, v: float | None) -> None:
        self.data.append(v)

    def values(self) -> list[float | None]:
        return list(self.data)

    def last(self) -> float | None:
        return self.data[-1]


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    create: float
    name: str
    cpu: float | None  # percent of one core; None until two samples exist
    rss: int | None
    status: str
    threads: int | None
    uid: int | None
    spark: tuple[float, ...] = ()  # recent CPU% samples, oldest first


@dataclass(frozen=True)
class SystemSnapshot:
    t: float
    wall: float
    cpu_total: float | None
    per_core: tuple[float, ...]
    cpu_user: float | None
    cpu_sys: float | None
    load: tuple[float, float, float] | None
    mem_total: int
    mem_used: int
    mem_available: int
    mem_wired: int | None
    mem_compressed: int | None
    swap_total: int
    swap_used: int
    battery: tuple[float, bool, int | None] | None  # percent, plugged, secs left
    disk_used: int | None
    disk_total: int | None
    disk_read: float | None  # bytes/s
    disk_write: float | None
    net_rx: float | None
    net_tx: float | None
    net_ifaces: tuple[str, ...]
    net_rx_total: int
    net_tx_total: int
    procs: tuple[Proc, ...]
    proc_count: int
    thread_count: int
    boot: float
    history: dict = field(default_factory=dict, compare=False)  # name -> list[float|None]
    mem_pressure: str | None = None  # macOS system pressure state, not the percentage of RAM used
    swap_in: float | None = None  # swap traffic, bytes/s (macOS swapins/swapouts, not file pageins)
    swap_out: float | None = None
    mem_app: int | None = None  # anonymous pages minus purgeable, as Activity Monitor's "App Memory"
    mem_cached: int | None = None  # file-backed + purgeable pages the kernel can drop without paging
    mem_free_level: int | None = None  # macOS memorystatus free percentage behind the pressure state
    page_in: float | None = None  # file-backed pageins, bytes/s
    compress: float | None = None  # pages entering the compressor, bytes/s
    decompress: float | None = None  # pages leaving the compressor, bytes/s
    proc_sampled_at: float | None = None


_SYSCTL_BY_NAME = None
if sys.platform == "darwin":
    _SYSCTL_BY_NAME = ctypes.CDLL(None, use_errno=True).sysctlbyname
    _SYSCTL_BY_NAME.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                ctypes.c_void_p, ctypes.c_size_t]


class VMStatistics64(ctypes.Structure):
    """<mach/vm_statistics.h> vm_statistics64; counts are pages."""
    _fields_ = [*((n, ctypes.c_uint32) for n in ("free", "active", "inactive", "wire")),
                *((n, ctypes.c_uint64) for n in ("zero_fill", "reactivations", "pageins", "pageouts", "faults",
                                                  "cow_faults", "lookups", "hits", "purges")),
                ("purgeable", ctypes.c_uint32), ("speculative", ctypes.c_uint32),
                *((n, ctypes.c_uint64) for n in ("decompressions", "compressions", "swapins", "swapouts")),
                *((n, ctypes.c_uint32) for n in ("compressor", "throttled", "external", "internal")),
                ("uncompressed", ctypes.c_uint64)]


HOST_VM_INFO64 = 4
_HOST_STATISTICS64 = None
_HOST = 0
if sys.platform == "darwin":
    _libc = ctypes.CDLL(None)
    _libc.mach_host_self.restype = ctypes.c_uint32
    _HOST_STATISTICS64 = _libc.host_statistics64
    _HOST_STATISTICS64.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    _HOST = _libc.mach_host_self()  # one send right for the process; per-call lookups would leak references
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def vm_statistics() -> VMStatistics64 | None:
    """Mach VM page counters read in-process (what vm_stat and Activity Monitor use); None off macOS."""
    if _HOST_STATISTICS64 is None:
        return None
    out = VMStatistics64()
    count = ctypes.c_uint32(ctypes.sizeof(out) // 4)
    if _HOST_STATISTICS64(_HOST, HOST_VM_INFO64, ctypes.byref(out), ctypes.byref(count)) != 0:
        return None
    return out


def sysctl_int(name: str) -> int | None:
    """Numeric sysctl read in-process (cheap enough per frame); None when the key is missing."""
    if _SYSCTL_BY_NAME is None:
        return None
    buf = ctypes.c_uint64(0)
    size = ctypes.c_size_t(ctypes.sizeof(buf))
    if _SYSCTL_BY_NAME(name.encode(), ctypes.byref(buf), ctypes.byref(size), None, 0) != 0:
        return None
    return buf.value & ((1 << (8 * size.value)) - 1) if size.value < 8 else buf.value


def sysctl(name: str) -> str:
    """One-shot macOS sysctl read at startup (never per frame)."""
    if sys.platform != "darwin":
        return "—"
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True,
                             text=True, timeout=2, check=False).stdout.strip()
        return out or "—"
    except (OSError, subprocess.SubprocessError):
        return "—"


def cpu_brand() -> str:
    return sysctl("machdep.cpu.brand_string") if sys.platform == "darwin" else platform.machine()


def counter_rates(prev: dict, cur: dict, elapsed: float) -> dict:
    """Per-device byte rates. Devices that are new, missing or reset (counter went down) are dropped."""
    if elapsed <= 0:
        return {}
    out = {}
    for name, now in cur.items():
        before = prev.get(name)
        if before is None:
            continue
        rates = []
        for a, b in zip(before, now):
            if b < a:
                break
            rates.append((b - a) / elapsed)
        else:
            out[name] = tuple(rates)
    return out


class ProcTracker:
    """CPU% per process identity (pid, create_time) from cumulative cpu seconds."""

    def __init__(self):
        self.prev: dict[tuple[int, float], tuple[float, float]] = {}  # key -> (cpu seconds, t)
        self.sparks: dict[tuple[int, float], deque] = {}

    def update(self, rows, now: float) -> list[Proc]:
        seen: dict[tuple[int, float], tuple[float, float]] = {}
        sparks: dict[tuple[int, float], deque] = {}
        out: list[Proc] = []
        for info in rows:
            status = info.get("status") or "?"
            if status in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                continue
            pid, create = info.get("pid"), info.get("create_time")
            if pid is None or create is None:
                continue
            key = (pid, create)
            ct = info.get("cpu_times")
            cpu = None
            if ct is not None:
                secs = ct.user + ct.system
                seen[key] = (secs, now)
                before = self.prev.get(key)
                if before is not None and now > before[1] and secs >= before[0]:
                    cpu = 100.0 * (secs - before[0]) / (now - before[1])
            mi = info.get("memory_info")
            uids = info.get("uids")
            spark = self.sparks.get(key) or deque(maxlen=SPARK)
            if cpu is not None:
                spark.append(cpu)
            sparks[key] = spark
            out.append(Proc(pid, info.get("ppid") or 0, create, info.get("name") or "?", cpu,
                            mi.rss if mi is not None else None, status, info.get("num_threads"),
                            uids.real if uids is not None else None, tuple(spark)))
        self.prev = seen
        self.sparks = sparks
        return out


def scan_processes():
    """process_iter rows; fields that are denied come back None, exited processes are skipped."""
    for p in psutil.process_iter(PROC_ATTRS, ad_value=None):
        yield p.info


def cpu_usage(prev, cur, last_cores, last_total):
    """Per-core and host (busy, user, system) % from per-core tick counters.

    macOS refreshes the aggregate `cpu_times()` coarsely, so sub-second deltas of it often read as 0%.
    Per-core counters advance continuously; the host figures are their sum. A core whose counters did
    not move since the previous sample keeps its last value instead of reporting a false 0%."""
    cores = []
    busy = user = system = span = 0.0
    for i, (a, b) in enumerate(zip(prev, cur)):
        d_total = sum(b) - sum(a)
        if d_total <= 0:
            cores.append(last_cores[i] if i < len(last_cores) else 0.0)
            continue
        d_idle = b.idle - a.idle
        cores.append(max(0.0, min(100.0, 100.0 * (1 - d_idle / d_total))))
        span += d_total
        busy += d_total - d_idle
        user += b.user - a.user + getattr(b, "nice", 0) - getattr(a, "nice", 0)
        system += b.system - a.system
    if span <= 0:
        return tuple(cores), last_total
    return tuple(cores), (100 * busy / span, 100 * user / span, 100 * system / span)


class SystemSampler:
    def __init__(self, clock=time.monotonic, scan=scan_processes, process_interval=0.5):
        self.clock = clock
        self.scan = scan
        self.procs = ProcTracker()
        self.process_interval = process_interval
        self.proc_sampled_at: float | None = None
        self.process_rows: tuple[Proc, ...] = ()
        self.thread_count = 0
        self.last_t: float | None = None
        self.prev_disk: dict = {}
        self.prev_net: dict = {}
        self.hist = {k: History() for k in ("time", "cpu", "cpu_sys", "mem", "swap", "net_rx", "net_tx",
                                            "disk_r", "disk_w", "gpu")}
        self.prev_paging: dict = {}
        self.prev_times = psutil.cpu_times(percpu=True)
        self.core_hist: list[History] = []
        self.core_last: list[float] = []
        self.cpu_last: tuple[float, float, float] | None = None
        self.boot = psutil.boot_time()

    def sample(self, *, force_processes: bool = False) -> SystemSnapshot:
        now = self.clock()
        elapsed = now - self.last_t if self.last_t is not None else 0.0
        first = self.last_t is None
        self.last_t = now
        times = psutil.cpu_times(percpu=True)
        per_core, total = cpu_usage(self.prev_times, times, self.core_last, self.cpu_last)
        self.prev_times, self.core_last = times, list(per_core)
        if total is not None:
            self.cpu_last = total
        cpu_total, cpu_user, cpu_sys = (None, None, None) if first or total is None else total
        while len(self.core_hist) < len(per_core):
            self.core_hist.append(History())
        for h, v in zip(self.core_hist, per_core):
            h.push(None if first else v)
        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()
        try:
            du = psutil.disk_usage(DATA_VOLUME if os.path.isdir(DATA_VOLUME) else Path.home().anchor)
            disk_used, disk_total = du.used, du.total
        except OSError:
            disk_used = disk_total = None
        try:
            b = psutil.sensors_battery()
            battery = (b.percent, bool(b.power_plugged), b.secsleft if b.secsleft and b.secsleft > 0 else None) if b else None
        except (OSError, RuntimeError):
            battery = None
        disk_now = {k: (v.read_bytes, v.write_bytes) for k, v in (psutil.disk_io_counters(perdisk=True) or {}).items()}
        links = active_links()
        net_now = {k: (v.bytes_recv, v.bytes_sent) for k, v in psutil.net_io_counters(pernic=True).items()
                   if k in links}
        drates = counter_rates(self.prev_disk, disk_now, elapsed)
        nrates = counter_rates(self.prev_net, net_now, elapsed)
        self.prev_disk, self.prev_net = disk_now, net_now
        dr = sum(r[0] for r in drates.values()) if drates else None
        dw = sum(r[1] for r in drates.values()) if drates else None
        rx = sum(r[0] for r in nrates.values()) if nrates else None
        tx = sum(r[1] for r in nrates.values()) if nrates else None
        if (force_processes or self.proc_sampled_at is None
                or now - self.proc_sampled_at >= self.process_interval):
            self.process_rows = tuple(self.procs.update(self.scan(), now))
            self.thread_count = sum(p.threads or 0 for p in self.process_rows)
            self.proc_sampled_at = now
        used = vm.total - vm.available
        level = sysctl_int("kern.memorystatus_vm_pressure_level")
        pressure = {1: "normal", 2: "warning", 4: "critical"}.get(level)
        free_level = sysctl_int("kern.memorystatus_level")
        vms = vm_statistics()
        if vms is not None:
            # psutil's macOS sin/sout are all pageins/pageouts (mostly file reads); swap traffic is separate.
            app, cached, compressed = ((vms.internal - vms.purgeable) * PAGE, (vms.external + vms.purgeable) * PAGE,
                                       vms.compressor * PAGE)
            paging = (vms.swapins * PAGE, vms.swapouts * PAGE, vms.pageins * PAGE,
                      vms.compressions * PAGE, vms.decompressions * PAGE)
        else:
            app = compressed = None
            cached = getattr(vm, "cached", None)
            paging = (sw.sin, sw.sout)
        rates = counter_rates(self.prev_paging, {"vm": paging}, elapsed).get("vm", ())
        self.prev_paging = {"vm": paging}
        swap_in, swap_out, page_in, compress, decompress = rates + (None,) * (5 - len(rates))
        for k, v in (("time", now), ("cpu", cpu_total), ("cpu_sys", cpu_sys),
                     ("mem", 100.0 * used / vm.total if vm.total else None),
                     ("swap", 100.0 * sw.used / sw.total if sw.total else None), ("net_rx", rx), ("net_tx", tx),
                     ("disk_r", dr), ("disk_w", dw)):
            self.hist[k].push(v)
        history = {k: h.values() for k, h in self.hist.items()}
        history["cores"] = [h.values() for h in self.core_hist]
        return SystemSnapshot(
            t=now, wall=time.time(), cpu_total=cpu_total, per_core=per_core if not first else tuple(),
            cpu_user=cpu_user, cpu_sys=cpu_sys,
            load=os.getloadavg() if hasattr(os, "getloadavg") else None,
            mem_total=vm.total, mem_used=used, mem_available=vm.available,
            mem_wired=getattr(vm, "wired", None), mem_compressed=compressed,
            swap_total=sw.total, swap_used=sw.used, mem_pressure=pressure, swap_in=swap_in, swap_out=swap_out,
            mem_app=app, mem_cached=cached, mem_free_level=free_level,
            page_in=page_in, compress=compress, decompress=decompress,
            battery=battery, disk_used=disk_used, disk_total=disk_total,
            disk_read=dr, disk_write=dw, net_rx=rx, net_tx=tx, net_ifaces=tuple(sorted(net_now)),
            net_rx_total=sum(v[0] for v in net_now.values()), net_tx_total=sum(v[1] for v in net_now.values()),
            procs=self.process_rows, proc_count=len(self.process_rows), thread_count=self.thread_count,
            proc_sampled_at=self.proc_sampled_at,
            boot=self.boot, history=history,
        )

    def push_gpu(self, v: float | None) -> None:
        self.hist["gpu"].push(v)


def sort_procs(procs, key: str = "cpu"):
    if key == "rss":
        return sorted(procs, key=lambda p: (-(p.rss or 0), -(p.cpu or 0.0), p.pid))
    return sorted(procs, key=lambda p: (-(p.cpu or 0.0), -(p.rss or 0), p.pid))
