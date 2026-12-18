"""Read-only Apple SMC fan and IOAccelerator GPU telemetry through IOKit (ctypes).

The SMC user-client is undocumented. Only read commands (key info 9, read 5) are ever sent;
there is no write path in this module.
"""
from __future__ import annotations

import ctypes
import math
import struct
import sys
import time
from ctypes import POINTER, byref, c_char_p, c_int32, c_size_t, c_uint32, c_void_p
from dataclasses import dataclass, field

KERNEL_INDEX_SMC = 2
CMD_READ_KEYINFO = 9
CMD_READ_INDEX = 8
# Apple Silicon die sensors: Tp* performance-cluster, Te* efficiency-cluster, Tg* GPU. "cpu" spans both clusters.
TEMP_GROUPS = {"cpu": ("Tp", "Te"), "p": ("Tp",), "e": ("Te",), "gpu": ("Tg",)}
# SMC power rails (watts, flt): system total, DC input from the adapter, battery (as named by Stats/iStat).
POWER_KEYS = {"system": "PSTR", "adapter": "PDTR", "battery": "PPBR"}
GPU_KEYS = {  # IOAccelerator PerformanceStatistics; missing fields are simply absent
    "device": b"Device Utilization %", "renderer": b"Renderer Utilization %", "tiler": b"Tiler Utilization %",
    "used_mem": b"In use system memory", "alloc_mem": b"Alloc system memory",
}
CMD_READ_BYTES = 5
STRUCT_SIZE = 80
RETRY_SEC = 60.0
CF_STRING_UTF8 = 0x08000100
CF_NUMBER_SINT64 = 4
CF_NUMBER_FLOAT64 = 6


class SMCError(Exception):
    """A key could not be read; `reason` is short and user-facing."""

    def __init__(self, reason: str, missing: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.missing = missing


def fourcc(key: str) -> int:
    b = key.encode("ascii")
    if len(b) != 4:
        raise ValueError(key)
    return struct.unpack(">I", b)[0]


def type_name(code: int) -> str:
    return struct.pack(">I", code).decode("latin-1")


def decode(dtype: str, data: bytes) -> float:
    """Decode an SMC value. Raises SMCError for unsupported types or invalid readings."""
    if dtype == "flt " and len(data) == 4:
        v = struct.unpack("<f", data)[0]
    elif dtype == "fpe2" and len(data) == 2:
        v = struct.unpack(">H", data)[0] / 4.0
    elif dtype == "ui8 " and len(data) == 1:
        v = float(data[0])
    elif dtype == "ui16" and len(data) == 2:
        v = float(struct.unpack(">H", data)[0])
    elif dtype == "ui32" and len(data) == 4:
        v = float(struct.unpack(">I", data)[0])
    else:
        raise SMCError(f"type {dtype.strip() or '?'}")
    if not math.isfinite(v) or v < 0:
        raise SMCError("invalid value")
    return v


def build_request(key: int, cmd: int, size: int = 0) -> bytearray:
    buf = bytearray(STRUCT_SIZE)
    struct.pack_into("=I", buf, 0, key)
    struct.pack_into("=I", buf, 28, size)
    buf[42] = cmd
    return buf


class Transport:
    """Real IOKit transport. `call(request) -> (kern_return, response bytes)`."""

    def __init__(self):
        self.iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        self.task = c_uint32.in_dll(libc, "mach_task_self_").value
        io = self.iokit
        io.IOServiceMatching.argtypes = [c_char_p]
        io.IOServiceMatching.restype = c_void_p
        io.IOServiceGetMatchingService.argtypes = [c_uint32, c_void_p]
        io.IOServiceGetMatchingService.restype = c_uint32
        io.IOServiceGetMatchingServices.argtypes = [c_uint32, c_void_p, POINTER(c_uint32)]
        io.IOServiceGetMatchingServices.restype = c_int32
        io.IOIteratorNext.argtypes = [c_uint32]
        io.IOIteratorNext.restype = c_uint32
        io.IOServiceOpen.argtypes = [c_uint32, c_uint32, c_uint32, POINTER(c_uint32)]
        io.IOServiceOpen.restype = c_int32
        io.IOServiceClose.argtypes = [c_uint32]
        io.IOServiceClose.restype = c_int32
        io.IOObjectRelease.argtypes = [c_uint32]
        io.IOObjectRelease.restype = c_int32
        io.IOConnectCallStructMethod.argtypes = [c_uint32, c_uint32, c_void_p, c_size_t, c_void_p, POINTER(c_size_t)]
        io.IOConnectCallStructMethod.restype = c_int32
        io.IORegistryEntryCreateCFProperty.argtypes = [c_uint32, c_void_p, c_void_p, c_uint32]
        io.IORegistryEntryCreateCFProperty.restype = c_void_p
        cf = self.cf
        cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
        cf.CFStringCreateWithCString.restype = c_void_p
        cf.CFRelease.argtypes = [c_void_p]
        cf.CFRelease.restype = None
        cf.CFGetTypeID.argtypes = [c_void_p]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFDictionaryGetTypeID.argtypes = []
        cf.CFDictionaryGetTypeID.restype = ctypes.c_ulong
        cf.CFNumberGetTypeID.argtypes = []
        cf.CFNumberGetTypeID.restype = ctypes.c_ulong
        cf.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
        cf.CFDictionaryGetValue.restype = c_void_p
        cf.CFNumberGetValue.argtypes = [c_void_p, ctypes.c_int, c_void_p]
        cf.CFNumberGetValue.restype = ctypes.c_bool
        self.conn = 0
        self.accel = 0
        self._k_perf = cf.CFStringCreateWithCString(None, b"PerformanceStatistics", CF_STRING_UTF8)
        self._k_stats = {name: cf.CFStringCreateWithCString(None, key, CF_STRING_UTF8) for name, key in GPU_KEYS.items()}

    # SMC ---------------------------------------------------------------
    def open(self) -> str | None:
        """Open the AppleSMC user client; returns an error reason or None."""
        self.close_smc()
        svc = self.iokit.IOServiceGetMatchingService(0, self.iokit.IOServiceMatching(b"AppleSMC"))
        if not svc:
            return "no AppleSMC"
        conn = c_uint32(0)
        kr = self.iokit.IOServiceOpen(svc, self.task, 0, byref(conn))
        self.iokit.IOObjectRelease(svc)
        if kr != 0:
            return f"open denied 0x{kr & 0xFFFFFFFF:x}"
        self.conn = conn.value
        return None

    def call(self, request: bytes) -> tuple[int, bytes]:
        inp = (ctypes.c_ubyte * STRUCT_SIZE).from_buffer_copy(request)
        out = (ctypes.c_ubyte * STRUCT_SIZE)()
        size = c_size_t(STRUCT_SIZE)
        kr = self.iokit.IOConnectCallStructMethod(self.conn, KERNEL_INDEX_SMC, inp, STRUCT_SIZE, out, byref(size))
        if size.value != STRUCT_SIZE and kr == 0:
            return -1, b""
        return kr, bytes(out)

    def close_smc(self) -> None:
        if self.conn:
            self.iokit.IOServiceClose(self.conn)
            self.conn = 0

    # GPU ---------------------------------------------------------------
    def gpu_stats(self) -> dict[str, float]:
        """Numeric PerformanceStatistics fields that this accelerator reports."""
        if not self.accel:
            it = c_uint32(0)
            if self.iokit.IOServiceGetMatchingServices(0, self.iokit.IOServiceMatching(b"IOAccelerator"), byref(it)) != 0:
                return None
            self.accel = self.iokit.IOIteratorNext(it.value)
            while (extra := self.iokit.IOIteratorNext(it.value)):
                self.iokit.IOObjectRelease(extra)
            self.iokit.IOObjectRelease(it.value)
            if not self.accel:
                return {}
        cf = self.cf
        perf = self.iokit.IORegistryEntryCreateCFProperty(self.accel, self._k_perf, None, 0)
        if not perf:
            self.iokit.IOObjectRelease(self.accel)
            self.accel = 0
            return {}
        out: dict[str, float] = {}
        try:
            if cf.CFGetTypeID(perf) != cf.CFDictionaryGetTypeID():
                return {}
            for name, key in self._k_stats.items():
                num = cf.CFDictionaryGetValue(perf, key)  # borrowed reference
                if not num or cf.CFGetTypeID(num) != cf.CFNumberGetTypeID():
                    continue
                v = ctypes.c_double(0)
                if cf.CFNumberGetValue(num, CF_NUMBER_FLOAT64, byref(v)) and math.isfinite(v.value) and v.value >= 0:
                    if name.endswith("_mem") or v.value <= 100:
                        out[name] = v.value
            return out
        finally:
            cf.CFRelease(perf)

    def close(self) -> None:
        self.close_smc()
        if self.accel:
            self.iokit.IOObjectRelease(self.accel)
            self.accel = 0
        for ref in (self._k_perf, *self._k_stats.values()):
            if ref:
                self.cf.CFRelease(ref)
        self._k_perf, self._k_stats = None, {}


class SMC:
    """Key reader over a transport; caches key info per connection."""

    def __init__(self, transport):
        self.t = transport
        self.info: dict[int, tuple[int, str]] = {}

    def reset(self) -> None:
        self.info.clear()

    def _call(self, req: bytearray) -> bytes:
        kr, out = self.t.call(bytes(req))
        if kr != 0 or len(out) != STRUCT_SIZE:
            raise SMCError(f"kern 0x{kr & 0xFFFFFFFF:x}")
        return out

    def key_info(self, key: str) -> tuple[int, str]:
        k = fourcc(key)
        if k in self.info:
            return self.info[k]
        out = self._call(build_request(k, CMD_READ_KEYINFO))
        if out[40] != 0:
            raise SMCError("missing key", missing=True)
        size, dtype = struct.unpack_from("=II", out, 28)
        if not 1 <= size <= 32:
            raise SMCError(f"bad size {size}")
        info = (size, type_name(dtype))
        self.info[k] = info
        return info

    def key_at(self, index: int) -> str:
        req = build_request(0, CMD_READ_INDEX)
        struct.pack_into("=I", req, 44, index)
        out = self._call(req)
        if out[40] != 0:
            raise SMCError("no key at index")
        return type_name(struct.unpack_from("=I", out, 0)[0])

    def read(self, key: str) -> float:
        size, dtype = self.key_info(key)
        out = self._call(build_request(fourcc(key), CMD_READ_BYTES, size))
        if out[40] != 0:
            self.info.pop(fourcc(key), None)  # stale key: re-query info next time
            raise SMCError(f"read result {out[40]}", missing=out[40] == 0x84)
        return decode(dtype, out[48:48 + size])


@dataclass(frozen=True)
class FanState:
    status: str  # "ok" | "no fans" | "unavailable"
    rpms: tuple[float | None, ...] = ()
    reason: str = ""
    minimum: tuple[float | None, ...] = ()  # F{i}Mn, rated floor
    maximum: tuple[float | None, ...] = ()  # F{i}Mx, rated ceiling
    target: tuple[float | None, ...] = ()  # F{i}Tg, speed macOS is steering toward


@dataclass(frozen=True)
class Temps:
    cpu_avg: float | None = None
    cpu_max: float | None = None
    gpu_avg: float | None = None
    p_avg: float | None = None  # performance ("Super") cluster
    e_avg: float | None = None  # efficiency cluster
    gpu_max: float | None = None


@dataclass(frozen=True)
class SensorSnapshot:
    t: float
    fans: FanState
    gpu: float | None
    temps: Temps = Temps()
    power: float | None = None  # system total watts (SMC PSTR)
    gpu_detail: dict = field(default_factory=dict)  # renderer/tiler %, used/alloc memory bytes
    rails: dict = field(default_factory=dict)  # "adapter"/"battery" watts when the SMC reports them


class MacSensors:
    """2 s sampler of fan RPM and GPU utilization. Failures never raise."""

    def __init__(self, transport=None, clock=time.monotonic):
        self.clock = clock
        self._t = transport
        self._own = transport is None
        self.smc: SMC | None = None
        self.fan_count: int | None = None
        self.fan_limits: dict[int, tuple[float | None, float | None]] = {}
        self.temp_keys: dict[str, list[str]] | None = None
        self.last_fail = -math.inf
        self.fail_reason = ""

    def _transport(self):
        if self._t is None:
            try:
                self._t = Transport()
            except (OSError, AttributeError, ValueError) as e:
                self.fail_reason = f"IOKit: {type(e).__name__}"
                return None
        return self._t

    def _connect(self) -> bool:
        if self.smc is not None:
            return True
        now = self.clock()
        if now - self.last_fail < RETRY_SEC:
            return False
        t = self._transport()
        if t is None:
            self.last_fail = now
            return False
        err = t.open()
        if err:
            self.fail_reason, self.last_fail = err, now
            return False
        self.smc = SMC(t)
        return True

    def _drop(self, reason: str) -> None:
        self.fail_reason, self.last_fail = reason, self.clock()
        self.fan_count = None
        self.fan_limits = {}
        self.temp_keys = None
        self.smc = None
        if self._t is not None:
            self._t.close_smc()

    def fans(self) -> FanState:
        if not self._connect():
            return FanState("unavailable", reason=self.fail_reason or "SMC")
        assert self.smc is not None
        if self.fan_count is None:
            try:
                n = self.smc.read("FNum")
            except SMCError as e:
                if e.missing:
                    return FanState("unavailable", reason="no FNum key")
                self._drop(e.reason)
                return FanState("unavailable", reason=e.reason)
            self.fan_count = int(n)
        if self.fan_count == 0:
            return FanState("no fans")
        rpms: list[float | None] = []
        targets: list[float | None] = []
        errors: list[str] = []
        for i in range(min(self.fan_count, 8)):
            try:
                rpms.append(self.smc.read(f"F{i}Ac"))
            except SMCError as e:
                rpms.append(None)
                errors.append(e.reason)
            targets.append(self._optional(f"F{i}Tg"))
            if i not in self.fan_limits:  # rated limits do not change while connected
                self.fan_limits[i] = (self._optional(f"F{i}Mn"), self._optional(f"F{i}Mx"))
        if all(r is None for r in rpms):
            return FanState("unavailable", tuple(rpms), errors[0] if errors else "no reading")
        n = len(rpms)
        return FanState("ok", tuple(rpms), minimum=tuple(self.fan_limits[i][0] for i in range(n)),
                        maximum=tuple(self.fan_limits[i][1] for i in range(n)), target=tuple(targets))

    def _optional(self, key: str) -> float | None:
        assert self.smc is not None
        try:
            return self.smc.read(key)
        except SMCError:
            return None

    def _discover_temps(self) -> dict[str, list[str]]:
        """Enumerate SMC keys once per connection; keep `flt ` die sensors with plausible values."""
        assert self.smc is not None
        groups: dict[str, list[str]] = {g: [] for g in TEMP_GROUPS}
        try:
            n = int(self.smc.read("#KEY"))
        except SMCError:
            return groups
        for i in range(min(n, 10000)):
            try:
                key = self.smc.key_at(i)
            except SMCError:
                continue
            hits = [g for g, prefixes in TEMP_GROUPS.items() if key.startswith(prefixes)]
            if not hits:
                continue
            try:
                if self.smc.key_info(key)[1] == "flt " and 5 < self.smc.read(key) < 130:
                    for group in hits:
                        groups[group].append(key)
            except SMCError:
                continue
        return groups

    def temps(self) -> Temps:
        if self.smc is None:
            return Temps()
        if self.temp_keys is None:
            self.temp_keys = self._discover_temps()
        readings: dict[str, float] = {}  # each key is read once even when it belongs to two groups
        for keys in self.temp_keys.values():
            for key in keys:
                if key in readings:
                    continue
                try:
                    v = self.smc.read(key)
                except SMCError:
                    continue
                if 5 < v < 130:
                    readings[key] = v
        vals = {g: [readings[k] for k in keys if k in readings] for g, keys in self.temp_keys.items()}
        avg = lambda xs: sum(xs) / len(xs) if xs else None  # noqa: E731
        cpu, gpu = vals.get("cpu") or [], vals.get("gpu") or []
        return Temps(avg(cpu), max(cpu) if cpu else None, avg(gpu), avg(vals.get("p") or []),
                     avg(vals.get("e") or []), max(gpu) if gpu else None)

    def gpu(self) -> dict[str, float]:
        t = self._transport()
        if t is None or not hasattr(t, "gpu_stats"):
            return {}
        try:
            return t.gpu_stats()
        except (OSError, ValueError):
            return {}

    def power(self) -> dict[str, float]:
        """Watts per SMC rail that this Mac reports; missing rails are absent, never 0."""
        if self.smc is None:
            return {}
        out = {}
        for name, key in POWER_KEYS.items():
            try:
                w = self.smc.read(key)
            except SMCError:
                continue
            if w < 1000:
                out[name] = w
        return out

    def sample(self) -> SensorSnapshot:
        if sys.platform != "darwin" and self._own:
            return SensorSnapshot(self.clock(), FanState("unavailable", reason="Apple hardware telemetry requires macOS"), None)
        fans = self.fans()
        gpu = self.gpu()
        rails = self.power()
        return SensorSnapshot(self.clock(), fans, gpu.get("device"), self.temps(), rails.pop("system", None),
                              gpu, rails)

    def close(self) -> None:
        if self._t is not None and self._own:
            self._t.close()
        self._t = None
        self.smc = None
