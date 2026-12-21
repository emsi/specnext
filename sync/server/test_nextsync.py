"""NextSync3 regression tests. All writes happen in temporary sync roots."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from itertools import accumulate
import json
import operator
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import nextsync as server
else:
    import nextsync as server


class Connection:
    """Supply deterministic TCP read boundaries and capture every response."""

    def __init__(self, *chunks):
        self.chunks = iter(chunks)
        self.sent = []

    def settimeout(self, seconds):
        self.timeout = seconds

    def setsockopt(self, level, option, value):
        self.option = level, option, value

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def recv(self, size):
        chunk = next(self.chunks, b"")
        if callable(chunk):
            return chunk()
        if isinstance(chunk, Exception):
            raise chunk
        return chunk

    def sendall(self, packet):
        self.sent.append(packet)


class ServerTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(folder))
        self.enterContext(patch.object(server.log, "warning"))
        self.file = Path("demo")
        self.file.write_bytes(b"abc")

    def exchange(self, *chunks, flags=(), host="192.0.2.1"):
        conn = Connection(*chunks)
        session = server.Session(conn, host, server.parse_args(flags))
        self.ok = session.run()
        self.session = session
        return conn.sent

    def sync(self, **kw):
        packets = self.exchange(b"Sync3NextGetGetNextBye", **kw)
        self.assertTrue(self.ok)
        self.assertEqual(packets[2][2:-3], self.file.read_bytes())
        self.assertEqual(packets[-2][2:-3], bytes(5))
        return packets[1][7:-3]

    def test_fragmented_coalesced_and_retried_commands(self):
        packets = self.exchange(b"S", b"ync", b"3Ne", b"exRetryG", b"eeRet",
                                b"ryRestartRetryGetGetRetryNextRetryBye")
        self.assertTrue(self.ok)
        self.assertEqual(packets[0][2:-3], b"NextSync3")
        self.assertEqual(packets[1][2:-3], b"\0\0\0\3\5/demo")
        for i in (1, 3, 5, 8, 10):
            self.assertEqual(packets[i], packets[i + 1])
        self.assertEqual(packets[5][2:-3], b"Back")
        self.assertEqual(packets[7], packets[3])
        self.assertEqual(packets[8][2:-3], b"")
        self.assertEqual(packets[10][2:-3], bytes(5))
        self.assertEqual(packets[12][2:-3], b"Later")
        self.assertEqual(self.session.wire_bytes, sum(map(len, packets)))
        self.assertEqual(self.session.payload, 3)

    def test_bad_input_and_no_handshake(self):
        packets = self.exchange(b"\xff", b"GetNextRestartSync4", b"Sync2", b"Bye")
        self.assertFalse(self.ok)
        self.assertEqual([p[2:-3] for p in packets],
                         [b"Error"] * 5 + [b"Nextsync 0.8 or later needed", b"Later"])
        self.assertFalse(server.SYNCPOINT.exists())

    def test_restart_reduces_payload_for_legacy_clients(self):
        self.file.write_bytes(bytes(range(256)) * 8)
        packets = self.exchange(b"Sync3NextGetRestart", b"Get" * 9 + b"NextBye")
        self.assertTrue(self.ok)
        self.assertEqual(len(packets[2]) - 5, 1024)
        self.assertEqual(len(packets[4]) - 5, 256)
        self.assertEqual(b"".join(p[2:-3] for p in packets[4:-2]), self.file.read_bytes())

    def test_repeated_retry_keeps_cached_bytes_and_reduces_next_get(self):
        self.file.write_bytes(b"x" * 2048)
        packets = self.exchange(b"Sync3NextGetRetryRetry" + b"Get" * 5 + b"NextBye")
        self.assertTrue(self.ok)
        self.assertEqual(packets[2:5], [packets[2]] * 3)
        self.assertEqual(len(packets[5]) - 5, 256)
        self.assertEqual(packets[5][-1], 1)

    def test_no_endless_restarts_or_replays(self):
        for loop in (b"GetRestart" * 4, b"Retry" * 9):
            with self.subTest(loop=loop), self.assertRaises(ConnectionError):
                self.exchange(b"Sync3Next" + loop)
            self.assertFalse(server.SYNCPOINT.exists())

    def test_no_completion_without_eof_then_next(self):
        for sequence in (b"NextBye", b"GetNextBye", b"GetGetBye",
                         b"GetGetRestartNextBye", b"GetGet", b""):
            with self.subTest(sequence=sequence):
                self.exchange(b"Sync3Next" + sequence)
                self.assertFalse(self.ok)
                self.assertEqual(self.session.payload, 0)
                self.assertFalse(server.SYNCPOINT.exists())
        self.sync()

    def test_skipped_file_stays_pending_but_later_success_does_not(self):
        Path("second").write_bytes(b"saved")
        self.exchange(b"Sync3NextNextGetGetNextBye")
        self.assertFalse(self.ok)
        self.assertEqual(self.session.completed, 1)
        self.assertEqual(self.sync(), b"/demo")
        self.assertEqual(self.exchange(b"Sync3NextBye")[1][2:-3], bytes(5))

    def test_completed_file_survives_interruption_during_next_file(self):
        server.SYNCPOINT.write_text("obsolete\n")
        Path("second").write_bytes(b"second")
        # The second Next confirms the first EOF. Lose the connection while
        # the second file is still in flight, before the end-of-list request.
        with self.assertRaises(ConnectionResetError):
            self.exchange(b"Sync3NextGetGetNextGet", ConnectionResetError())
        packets = self.exchange(b"Sync3NextGetGetNextBye")
        self.assertEqual(packets[1][7:-3], b"/second")
        self.assertTrue(self.ok)
        self.assertEqual(self.exchange(b"Sync3NextBye")[1][2:-3], bytes(5))

    def test_empty_file_still_requires_get(self):
        self.file.write_bytes(b"")
        self.exchange(b"Sync3NextNextBye")
        self.assertFalse(self.ok)
        self.exchange(b"Sync3NextGetNextBye")
        self.assertTrue(self.ok)
        self.assertEqual(self.session.completed, 1)

    def test_targets_and_forced_interruption(self):
        self.assertEqual(self.sync(flags=["-c"]), b"c:/demo")
        self.assertEqual(self.sync(flags=["-d"]), b"d:/demo")
        self.sync(host="192.0.2.2", flags=["-c"])
        self.exchange(b"Sync3NextGet", flags=["-c", "-a"])
        self.assertFalse(self.ok)
        self.sync(flags=["-c"])
        for opts in (dict(flags=["-d"]), dict(flags=["-c"], host="192.0.2.2")):
            self.assertEqual(self.exchange(b"Sync3NextBye", **opts)[1][2:-3], bytes(5))

    def test_legacy_history_survives_interruption_of_first_pending_file(self):
        Path("HOME").mkdir()
        Path("HOME/game.nex").write_bytes(b"old")
        legacy = b"demo\r\nHOME\\game.nex\r\nobsolete\r\n"
        server.SYNCPOINT.write_bytes(legacy)
        stamp = server.SYNCPOINT.stat().st_mtime_ns
        server.show_root(server.parse_args(["--bind", "127.0.0.1"]))
        self.assertEqual(server.SYNCPOINT.read_bytes(), legacy)
        self.file = Path("new")
        self.file.write_bytes(b"new")
        packets = self.exchange(b"Sync3NextGet")
        self.assertEqual(packets[1][7:-3], b"/new")
        self.assertFalse(self.ok)
        self.assertEqual(set(server.load_checkpoint()["192.0.2.1 /"]), {"demo", "HOME/game.nex"})
        self.assertEqual(self.sync(), b"/new")
        self.assertEqual(self.exchange(b"Sync3NextBye")[1][2:-3], bytes(5))
        backups = list(Path().glob(".syncpoint-*.legacy"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), legacy)
        self.assertEqual(backups[0].stat().st_mtime_ns, stamp)
        for opts in (dict(flags=["-d"]), dict(host="192.0.2.2")):
            self.assertTrue(self.exchange(b"Sync3Next", **opts)[1][7:-3].endswith(b"/demo"))

    def test_legacy_newer_file_and_forced_transfer_stay_pending(self):
        server.SYNCPOINT.write_text("demo\n")
        os.utime(server.SYNCPOINT, (1, 1))
        self.sync()
        server.SYNCPOINT.write_text("demo\n")
        self.exchange(b"Sync3NextGet", flags=["-a"])
        self.assertFalse(self.ok)
        self.sync()

    def test_broken_json_never_erases_history(self):
        for doc in (b'{"version":', b'[]', b'{"version":2,"targets":{}}',
                    b'{"version":1,"targets":{}}garbage',
                    b'{"version":1,"targets":{}}\n{"broken":\n',
                    b'{"version":1,"targets":{"192.0.2.1 /":[]}}'):
            server.SYNCPOINT.write_bytes(doc)
            with self.subTest(doc=doc), self.assertRaises(OSError):
                self.exchange(b"Sync3Next")
            self.assertEqual(server.SYNCPOINT.read_bytes(), doc)

    def test_old_server_appended_paths_after_json(self):
        self.sync()
        self.sync(host="192.0.2.2")
        for newline in (b"\n", b"\r\n"):
            with self.subTest(newline=newline):
                original = server.load_checkpoint()
                mixed = newline.join([server.SYNCPOINT.read_bytes(), b"demo", b"dot/syncfast", b""])
                server.SYNCPOINT.write_bytes(mixed)
                server.show_root(server.parse_args(["--bind", "127.0.0.1"]))
                self.assertEqual(server.SYNCPOINT.read_bytes(), mixed)
                Path("dot").mkdir(exist_ok=True)
                Path("dot/syncfast").write_bytes(b"untested")
                self.assertEqual(self.exchange(b"Sync3Next")[1][7:-3], b"/dot/syncfast")
                self.assertEqual(server.load_checkpoint(), original)
                self.assertIn(mixed, [p.read_bytes() for p in Path().glob(".syncpoint-*.legacy")])

    def test_legacy_and_deleted_paths(self):
        server.SYNCPOINT.write_text("demo\nobsolete\n")
        self.assertEqual(self.exchange(b"Sync3NextBye")[1][2:-3], bytes(5))
        self.assertTrue(self.ok)
        self.assertNotIn("obsolete", server.SYNCPOINT.read_text())
        self.file.unlink()
        self.exchange(b"Sync3NextBye")
        self.assertNotIn("demo", server.SYNCPOINT.read_text())
        self.file.write_bytes(b"replacement")
        os.utime(self.file, (1, 1))
        self.sync()

    def test_edit_of_skipped_file_during_session(self):
        self.sync()
        other = Path("other")
        other.write_bytes(b"other")

        def edit():
            self.file.write_bytes(b"new")
            os.utime(self.file, (1, 1))
            return b"GetGetNextBye"

        self.exchange(b"Sync3Next", edit)
        self.assertTrue(self.ok)
        self.assertEqual(self.sync(), b"/demo")

    def test_change_during_transfer_or_after_eof(self):
        def edit():
            self.file.write_bytes(b"edited")
            return b"GetNextBye"

        with self.assertRaises(OSError):
            self.exchange(b"Sync3NextGet", edit)
        self.assertFalse(server.SYNCPOINT.exists())

        def replace():
            Path("new").write_bytes(b"replacement")
            Path("new").replace(self.file)
            return b"NextBye"

        self.exchange(b"Sync3NextGetGet", replace)
        self.assertFalse(self.ok)
        self.sync()

    def test_checkpoint_replace_failure_preserves_previous_data(self):
        self.sync()
        before = server.SYNCPOINT.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.sync(host="192.0.2.2")
        self.assertEqual(server.SYNCPOINT.read_bytes(), before)
        self.assertFalse(list(Path().glob(".syncpoint-*")))
        self.assertEqual(len(json.loads(before)["targets"]), 1)

    def test_removed_queued_file_does_not_prevent_later_transfers(self):
        missing = Path("missing")
        missing.touch()
        Path("other").write_bytes(b"other")

        def remove():
            missing.unlink()
            return b"NextGetGetNextBye"

        self.exchange(b"Sync3NextGetGet", remove)
        self.assertFalse(self.ok)
        self.assertEqual(self.session.completed, 2)
        self.assertEqual(self.session.failures, 1)
        self.assertEqual(self.exchange(b"Sync3NextBye")[1][2:-3], bytes(5))

    def test_ignore_directories_and_metadata(self):
        for folder in ("specnext", "other", ".hidden", "backup"):
            path = Path(folder, "sub")
            path.mkdir(parents=True)
            (path / "file").touch()
        server.IGNOREFILE.write_bytes(b"specnext\r\nother/\r\nbackup/*\r\n*~\r\n")
        Path("junk~").touch()
        server.SYNCPOINT.touch()
        files, errors = server.scan_files("/")
        self.assertEqual(errors, 0)
        self.assertEqual([s.path for s in files], [self.file])

    def test_symlinks_are_excluded(self):
        try:
            Path("link").symlink_to(self.file)
            Path("loop").symlink_to(".", target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        self.assertEqual(self.sync(), b"/demo")

    def test_utf8_length_and_limits(self):
        self.file = self.file.rename("żółć.txt")
        encoded = "e:/żółć.txt".encode()
        packets = self.exchange(b"Sync3NextGetGetNextBye", flags=["-e"])
        self.assertEqual(packets[1][6], len(encoded))
        self.assertEqual(packets[1][7:-3], encoded)
        folder = Path("a" * 120)
        folder.mkdir()
        (folder / ("b" * 135)).touch()
        files, failures = server.scan_files("/")
        self.assertEqual(failures, 1)
        self.assertEqual([s.path for s in files], [self.file])

    def test_unrepresentable_file_size(self):
        info = Mock(wraps=self.file.stat(), st_size=2**32, st_mode=self.file.stat().st_mode)
        with patch.object(Path, "lstat", return_value=info):
            files, failures = server.scan_files("/")
        self.assertEqual((files, failures), ([], 1))

    def test_hostname_lookup_failure_is_nonfatal(self):
        with patch.object(socket, "gethostbyname_ex", side_effect=socket.gaierror()):
            server.show_root(server.parse_args([]))

    def test_packet_boundaries_checksum_and_rollover(self):
        data = bytes(range(256)) * 1500
        self.file.write_bytes(data)
        for flags, limit in (([], 1024), (["-s"], 256), (["-u"], 1455)):
            with self.subTest(limit=limit):
                count = (len(data) + limit - 1) // limit
                packets = self.exchange(b"Sync3Next", *([b"Get"] * (count + 1)),
                                        b"NextBye", flags=["-a", *flags])
                self.assertTrue(self.ok)
                self.assertEqual(b"".join(p[2:-3] for p in packets[2:-2]), data)
                for i, p in enumerate(packets[2:-2]):
                    self.assertEqual(len(p), int.from_bytes(p[:2], "big"))
                    self.assertEqual(p[2:-3], data[i * limit:(i + 1) * limit])
                    xors = list(accumulate(p[2:-3], operator.xor, initial=0))
                    self.assertEqual(p[-3:], bytes([xors[-1], sum(xors) % 256, i % 256]))

    def test_timeout_and_reset_do_not_stop_listener(self):
        stalled = Connection(b"Sync3NextGet", TimeoutError())
        reset = Connection(ConnectionResetError())
        healthy = Connection(b"Sync3NextGetGetNextBye")
        clients = iter([stalled, reset, healthy])
        options = server.parse_args(["--timeout", "2"])

        class Listener:
            def accept(self):
                conn = next(clients)
                options.once = conn is healthy
                return conn, ("127.0.0.1", 1)

        self.assertEqual(server.serve(Listener(), options), 0)
        self.assertEqual(stalled.timeout, 2)
        self.assertEqual(healthy.option, (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1))
        self.assertEqual(healthy.sent[2][2:-3], b"abc")

    def test_final_silence_counted_as_waiting_for_client(self):
        now = 0

        def timeout():
            nonlocal now
            now += 30
            raise TimeoutError

        session = server.Session(Connection(b"Sync3NextGet", timeout), "192.0.2.1",
                                 server.parse_args([]))
        with patch.object(server.time, "monotonic", lambda: now), self.assertRaises(TimeoutError):
            session.run()
        self.assertEqual((session.max_wait, session.max_prepare, session.max_send), (30, 0, 0))

    def test_address_filter_and_single_session_failure(self):
        refused = Connection(b"Sync3NextGetGetNextBye")
        skipped = Connection(b"Sync3NextNextBye")
        options = server.parse_args(["-o", "--allow", "192.0.2.1"])
        listener = Mock()
        listener.accept.side_effect = [(refused, ("192.0.2.2", 1)), (skipped, ("192.0.2.1", 1))]
        self.assertEqual(server.serve(listener, options), 1)
        self.assertFalse(refused.sent)
        self.assertEqual(skipped.sent[-1][2:-3], b"Later")
        self.assertFalse(server.SYNCPOINT.exists())

    def test_loopback_tcp(self):
        options = server.parse_args(["-o", "--allow", "127.0.0.1", "--timeout", "2"])
        with socket.create_server(("127.0.0.1", 0), backlog=1) as listener:
            listener.settimeout(3)
            with ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(server.serve, listener, options)
                with socket.create_connection(listener.getsockname(), timeout=3) as client:
                    client.sendall(b"Sync3NextGetGetNextBye")
                    with client.makefile("rb") as stream:
                        for expected in [b"NextSync3", b"\0\0\0\3\5/demo", b"abc", b"", bytes(5), b"Later"]:
                            size = int.from_bytes(stream.read(2), "big")
                            self.assertEqual(size, len(expected) + 5)
                            self.assertEqual(stream.read(size - 2)[:-3], expected)
                        self.assertEqual(stream.read(), b"")
                self.assertEqual(result.result(timeout=3), 0)


if __name__ == "__main__":
    unittest.main()
