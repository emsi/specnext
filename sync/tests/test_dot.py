"""Run the built dot commands against the Python server in a Z80 emulator.

Run ./sync/build.sh first. These tests require a C compiler and libz80ex-dev.
The driver models a UART clock, ESP frames and esxDOS, not a radio or SD card.
"""

from contextlib import chdir
import logging
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

SYNC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYNC / "server"))
import nextsync as server


class DotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.driver = Path(temp, "z80_driver")
        subprocess.run(["cc", "-O2", "-Wall", str(SYNC / "tests/z80_driver.c"),
                        "-lz80ex", "-o", str(cls.driver)], check=True)

    def transfer(self, variant, fault="none", data=bytes(range(256)) * 96, flags=(), timing=0):
        dot = SYNC / "build/dot" / variant
        self.assertTrue(dot.exists(), "Build the dot commands with ./sync/build.sh first")
        self.assertLessEqual(dot.stat().st_size, 8192)
        with tempfile.TemporaryDirectory() as temp, chdir(temp):
            src = Path("test.nex")
            src.write_bytes(data)
            if fault == "open":
                Path("denied").touch()
            dst = Path(".output")
            options = server.parse_args(["--timeout", "5", *flags])
            host, client = socket.socketpair()
            with host, client, subprocess.Popen(
                [self.driver, dot, dst, fault, str(timing)], stdin=client, stdout=client,
                stderr=subprocess.PIPE
            ) as process:
                client.close()
                session = server.Session(host, "192.0.2.1", options)
                try:
                    ok = session.run()
                finally:
                    host.close()
                    try:
                        log = process.communicate(timeout=10)[1].decode(errors="replace")
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                        raise
            self.assertEqual(process.returncode, 0, log)
            self.assertIn("NextSync 1.3", log)
            self.assertEqual(server.SYNCPOINT.exists(), ok or fault == "open", log)
            if ok:
                self.assertEqual(dst.read_bytes(), data, log)
                self.assertIn("opens=1 ", log)
                self.assertIn("All done", log)
                self.assertEqual(session.restarts, 0)
            else:
                self.assertIn("Sync incomplete", log)
            return ok, session, log

    def test_tcp_setup_has_its_own_timeout(self):
        for variant in ("sync", "syncfast", "syncslow"):
            with self.subTest(variant=variant):
                ok, session, log = self.transfer(variant, "connect-delay")
                self.assertTrue(ok, log)
                self.assertIn("192.0.2.10", log)
                self.assertEqual(session.retries, 0)
        for fault in ("connect-error", "connect-fail", "connect-silence"):
            with self.subTest(fault=fault):
                ok, session, log = self.transfer("sync", fault)
                self.assertFalse(ok, log)
                self.assertEqual(session.packets, 0)
                elapsed = int(log.split("cycles=")[1].split()[0]) / 28_000_000
                if fault == "connect-silence":
                    self.assertIn("ESP connect timeout", log)
                    self.assertTrue(4 < elapsed < 7, log)
                else:
                    self.assertIn("ESP connect ERROR or FAIL", log)
                    self.assertLess(elapsed, 1, log)

    def test_video_clocks_and_uart_rates(self):
        clocks = [28000000, 28571429, 29464286, 30000000, 31000000, 32000000, 33000000, 27000000]
        for timing, clock in enumerate(clocks):
            rates = {"syncslow": 115200, "sync": 1152000,
                     "syncfast": 1500000 if timing in (4, 6, 7) else 2000000}
            for name, rate in rates.items():
                with self.subTest(variant=name, timing=timing):
                    ok, _, log = self.transfer(name, data=bytes(4096), flags=["-u"], timing=timing)
                    self.assertTrue(ok, log)
                    divisor = min(range(1, 512), key=lambda d: abs(clock / d - rate))
                    self.assertIn(f"baud={rate} divisor={divisor} ", log)
                    self.assertLess(abs(clock / divisor / rate - 1), 0.021)

    def test_fragmentation_and_recovery(self):
        for variant in ("sync", "syncfast", "syncslow"):
            for fault in ("split", "split-one", "busy", "drop", "sequence",
                          "checksum", "oversize", "bad-size", "truncated",
                          "bad-header", "lost-first", "lost-get", "lost-next", "early-eof"):
                with self.subTest(variant=variant, fault=fault):
                    ok, session, log = self.transfer(variant, fault)
                    self.assertTrue(ok, log)
                    if fault in ("split", "split-one", "busy"):
                        self.assertEqual(session.retries, 0)
                    else:
                        self.assertGreater(session.retries, 0)

    def test_denied_destination_does_not_block_next_file(self):
        for variant in ("sync", "syncfast", "syncslow"):
            with self.subTest(variant=variant):
                ok, session, log = self.transfer(variant, "open")
                self.assertFalse(ok, log)
                self.assertIn("Unable to open file", log)
                self.assertEqual(session.completed, 1)
                self.assertEqual(set(session.known), {"test.nex"})

    def test_uart_reports_transient_errors(self):
        for variant in ("sync", "syncfast", "syncslow"):
            with self.subTest(variant=variant):
                ok, _, log = self.transfer(variant, "uart")
                self.assertTrue(ok, log)
                self.assertIn("UART RX overflow", log)
                self.assertIn("UART framing error", log)

    def test_exhaustion_and_storage_errors(self):
        for variant in ("sync", "syncfast", "syncslow"):
            for fault in ("persistent", "silence", "short", "write", "close"):
                with self.subTest(variant=variant, fault=fault):
                    ok, session, log = self.transfer(variant, fault)
                    self.assertFalse(ok, log)
                    self.assertLessEqual(session.restarts, 1)
                    self.assertLessEqual(session.retries, 8)
                    if fault in ("short", "write", "close"):
                        self.assertIn("SD ", log)

    def test_missing_prompt_has_bounded_cost(self):
        # A v1.2 full-buffer scan on every empty poll took over 30 simulated
        # seconds with 128 bytes of stale input, exceeding the server timeout.
        for variant in ("sync", "syncfast", "syncslow"):
            for count in (32, 128, 256):
                with self.subTest(variant=variant, count=count):
                    ok, session, log = self.transfer(variant, f"noise{count}")
                    self.assertTrue(ok, log)
                    self.assertEqual(session.retries, 1)
                    self.assertLess(float(log.split("max_gap=")[-1]), 2.0)

    def test_packet_wrap_and_boundaries(self):
        for flags, limit in (([], 1024), (["-s"], 256), (["-u"], 1455)):
            data = bytes(range(256)) * limit + b"tail"
            with self.subTest(limit=limit):
                self.assertTrue(self.transfer("syncfast", data=data, flags=flags)[0])
        for data in (b"", b"Error", b"x" * 1024):
            with self.subTest(size=len(data)):
                self.assertTrue(self.transfer("sync", data=data)[0])


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    unittest.main()
