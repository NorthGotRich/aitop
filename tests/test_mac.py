import struct
import unittest

from agenttop.mac import STRUCT_SIZE, FanState, MacSensors, fourcc


class FakeSMC:
    """Synthetic AppleSMC user client: {key: (type, bytes)}."""

    def __init__(self, keys, open_error=None, sizes=None):
        self.keys = keys
        self.open_error = open_error
        self.sizes = sizes or {}
        self.commands = []
        self.opens = 0

    def open(self):
        self.opens += 1
        return self.open_error

    def close_smc(self):
        pass

    def close(self):
        pass

    def call(self, req):
        out = bytearray(STRUCT_SIZE)
        cmd = req[42]
        self.commands.append(cmd)
        key = struct.pack(">I", struct.unpack_from("=I", req, 0)[0]).decode("latin-1")
        if key not in self.keys:
            out[40] = 0x84
            return 0, bytes(out)
        dtype, data = self.keys[key]
        if cmd == 9:
            struct.pack_into("=II", out, 28, self.sizes.get(key, len(data)), fourcc(dtype))
        elif cmd == 5:
            out[48:48 + len(data)] = data
        return 0, bytes(out)

    def gpu_util(self):
        return 12.0


class MacSensorTest(unittest.TestCase):
    def sensors(self, fake, t=[0.0]):
        return MacSensors(transport=fake, clock=lambda: t[0])

    def test_no_fans_only_from_confirmed_zero(self):
        s = self.sensors(FakeSMC({"FNum": ("ui8 ", b"\x00")}))
        self.assertEqual(s.fans(), FanState("no fans"))

    def test_zero_rpm_is_stopped_not_missing(self):
        s = self.sensors(FakeSMC({"FNum": ("ui8 ", b"\x01"), "F0Ac": ("flt ", struct.pack("<f", 0.0))}))
        self.assertEqual(s.fans(), FanState("ok", (0.0,)))

    def test_fpe2_decoding(self):
        s = self.sensors(FakeSMC({"FNum": ("ui8 ", b"\x01"), "F0Ac": ("fpe2", b"\x1f\x40")}))
        self.assertEqual(s.fans().rpms, (2000.0,))

    def test_missing_key_unavailable(self):
        s = self.sensors(FakeSMC({"FNum": ("ui8 ", b"\x01")}))
        st = s.fans()
        self.assertEqual((st.status, st.reason), ("unavailable", "missing key"))
        self.assertEqual(self.sensors(FakeSMC({})).fans().reason, "no FNum key")

    def test_invalid_size_rejected(self):
        s = self.sensors(FakeSMC({"FNum": ("ui8 ", b"\x01"), "F0Ac": ("flt ", b"\0\0\0\0")}, sizes={"F0Ac": 64}))
        st = s.fans()
        self.assertEqual(st.status, "unavailable")
        self.assertIn("bad size", st.reason)

    def test_negative_or_nan_rejected(self):
        s = self.sensors(FakeSMC({"FNum": ("ui8 ", b"\x01"), "F0Ac": ("flt ", struct.pack("<f", float("nan")))}))
        self.assertEqual(s.fans().reason, "invalid value")

    def test_denied_open_retries_after_60s(self):
        t = [0.0]
        fake = FakeSMC({}, open_error="open denied 0xe00002c1")
        s = MacSensors(transport=fake, clock=lambda: t[0])
        self.assertEqual(s.fans(), FanState("unavailable", reason="open denied 0xe00002c1"))
        t[0] = 30.0
        s.fans()
        self.assertEqual(fake.opens, 1)
        t[0] = 61.0
        s.fans()
        self.assertEqual(fake.opens, 2)

    def test_only_read_commands_sent(self):
        fake = FakeSMC({"FNum": ("ui8 ", b"\x02"), "F0Ac": ("flt ", struct.pack("<f", 1800.0)),
                        "F1Ac": ("flt ", struct.pack("<f", 1900.0)), "#KEY": ("ui32", b"\0\0\0\0")})
        s = self.sensors(fake)
        snap = s.sample()
        self.assertEqual(snap.fans.rpms, (1800.0, 1900.0))
        self.assertEqual(snap.gpu, 12.0)
        self.assertTrue(set(fake.commands) <= {5, 8, 9})


if __name__ == "__main__":
    unittest.main()
