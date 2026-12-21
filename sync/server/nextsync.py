#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///

# Part of Jari Komppa's zx spectrum next suite
# https://github.com/jarikomppa/specnext
# released under the unlicense, see http://unlicense.org

import argparse
from dataclasses import dataclass
import fnmatch
import ipaddress
import json
import logging
import os
from pathlib import Path
import socket
import stat
import tempfile
import time
from typing import BinaryIO

PORT = 2048
VERSION = b"NextSync3"
SAFE_PAYLOAD = 256
MAX_RESTARTS = 3
MAX_REPLAYS = 8
IGNOREFILE = Path("syncignore.txt")
SYNCPOINT = Path("syncpoint.dat")
SCRIPT = Path(__file__).resolve()
COMMANDS = (b"Sync1", b"Sync2", b"Sync3", b"Next", b"Neex", b"Get", b"Gee",
            b"Retry", b"Restart", b"Bye")
INITIALS = {cmd[0] for cmd in COMMANDS}
END = bytes(5)
log = logging.getLogger("nextsync")


def signature(info):
    # Compare against the actual source version, never the end of the session.
    return [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino]


@dataclass
class LegacyCheckpoint:
    data: bytes
    mtime_ns: int
    targets: dict | None = None  # JSON preserved as the first line by v1.2

    def unchanged(self, sources):
        # Match the original server's filename + mtime rule. Never open
        # paths from the list. Only trust names in the current scan.
        lines = self.data.decode("utf-8-sig").splitlines()
        names = {name.replace("\\", "/") for name in lines}
        return {s.path.as_posix(): s.version for s in sources
                if s.path.as_posix() in names and s.version[1] <= self.mtime_ns}

    def backup(self):
        # A previous backup might belong to another run of the old server.
        with tempfile.NamedTemporaryFile(dir=".", prefix=".syncpoint-", suffix=".legacy",
                                         delete=False) as stream:
            stream.write(self.data)
            stream.flush()
            os.fsync(stream.fileno())
        os.utime(stream.name, ns=(self.mtime_ns, self.mtime_ns))
        return Path(stream.name).name


def load_checkpoint():
    try:
        with SYNCPOINT.open("rb") as stream:
            data = stream.read()
            modified = os.fstat(stream.fileno()).st_mtime_ns
    except FileNotFoundError:
        return {}
    text = data.decode("utf-8-sig").lstrip()
    if not text.startswith(("{", "[")) and "\0" not in text:
        return LegacyCheckpoint(data, modified)
    try:
        doc, end = json.JSONDecoder().raw_decode(text)
    except (ValueError, RecursionError) as exc:
        raise OSError(f"Cannot read {SYNCPOINT}, check or restore it: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("targets"), dict):
        raise OSError(f"Invalid checkpoint structure in {SYNCPOINT}")
    if doc.get("version") != 1:
        raise OSError(f"Unsupported checkpoint version in {SYNCPOINT}")
    tail = text[end:]
    if tail.strip():
        # The old server reads the one-line JSON as a filename, then writes
        # that line back followed by its own list. These extra names have
        # no device or success information. Keep only the JSON history.
        lines = tail.splitlines()
        if ("\n" in text[:end] or not tail.startswith(("\n", "\r\n"))
                or not tail.endswith("\n") or any(
                    not line or line.startswith(("{", "[", "/", "\\"))
                    or any(ch in line for ch in '\0":') for line in lines[1:])):
            raise OSError(f"Unexpected data after JSON in {SYNCPOINT}")
        return LegacyCheckpoint(data, modified, doc["targets"])
    return doc["targets"]


def save_checkpoint(targets):
    # A failed write must leave the previous checkpoint intact.
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=".",
                                         prefix=".syncpoint-", delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            json.dump({"version": 1, "targets": targets}, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(SYNCPOINT)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass
class Source:
    path: Path
    name: bytes
    version: list[int]

    @property
    def size(self):
        return self.version[0]


def scan_files(drive):
    try:
        patterns = IGNOREFILE.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        patterns = []
    patterns = [p.replace("\\", "/").rstrip("/") for p in patterns if p]

    def excluded(path):
        return (path.name.startswith(".") or path.is_symlink()
                or path in (SYNCPOINT, IGNOREFILE)
                or any(fnmatch.fnmatch(path.as_posix(), p) for p in patterns))

    files = []
    failures = 0
    script_info = SCRIPT.stat()

    def scan_error(exc):
        nonlocal failures
        failures += 1
        log.warning("Skipping unreadable path: %s", exc)

    for folder, dirs, names in os.walk(".", onerror=scan_error):
        root = Path(folder)
        # Prune ignored directories before descending into them.
        dirs[:] = sorted(d for d in dirs if not excluded(root / d))
        for filename in sorted(names):
            path = root / filename
            if excluded(path):
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or os.path.samestat(info, script_info):
                    continue
                relative = path.as_posix()
                if "\\" in relative:
                    raise ValueError("ambiguous path separator")
                name = (drive + relative).encode("utf-8")
                if len(name) > 255:
                    raise ValueError("target name exceeds 255 bytes")
                if info.st_size >= 2**32:
                    raise ValueError("file is too large for NextSync3")
                files.append(Source(path, name, signature(info)))
            except (OSError, ValueError) as exc:
                failures += 1
                log.warning("Skipping %s: %s", path, exc)
    return files, failures


def commands(conn):
    """Split the TCP byte stream into complete NextSync requests."""
    pending = b""
    while True:
        try:
            chunk = conn.recv(1024)
        except TimeoutError:
            if pending == b"Sync":
                yield pending  # Legacy command, also a prefix of Sync3.
            raise
        if not chunk:
            if pending == b"Sync":
                yield pending
            return
        pending += chunk
        while pending:
            command = next((c for c in COMMANDS if pending.startswith(c)), None)
            if command is not None:
                pending = pending[len(command):]
                yield command
            elif any(c.startswith(pending) for c in COMMANDS):
                break
            else:
                # The protocol has no separator. Discard a malformed request
                # up to the next possible command, without decoding UART noise.
                end = 1
                while end < len(pending) and pending[end] not in INITIALS:
                    end += 1
                pending = pending[end:]
                yield b"?"


def frame(payload, number=0):
    xor = total = 0
    for byte in payload:
        xor ^= byte
        total += xor
    return ((len(payload) + 5).to_bytes(2, "big") + payload
            + bytes((xor, total & 255, number & 255)))


@dataclass
class Transfer:
    source: Source
    stream: BinaryIO
    number: int = 0
    eof: bool = False
    retries: int = 0
    restarts: int = 0

    def unchanged(self):
        return (signature(os.fstat(self.stream.fileno())) == self.source.version
                and signature(self.source.path.lstat()) == self.source.version)

    def get(self, limit):
        remaining = self.source.size - self.stream.tell()
        size = min(limit, remaining)
        data = self.stream.read(size)
        if len(data) != size or (not size and not self.unchanged()):
            raise OSError(f"Source changed during transfer: {self.source.path}")
        self.eof = not data
        packet = frame(data, self.number)
        self.number += 1
        return packet

    def restart(self):
        self.restarts += 1
        self.stream.seek(0)
        self.number = 0
        self.eof = False


class Session:
    def __init__(self, conn, host, options):
        self.conn = conn
        self.options = options
        self.target = f"{host} {options.drive}"
        self.started = self.finished = False
        self.active = None
        self.last = None
        self.limit = options.payload
        self.replays = 0
        self.max_wait = self.max_prepare = self.max_send = 0.0
        self.sent_at = None
        self.failures = self.completed = self.payload = 0
        self.packets = self.wire_bytes = self.retries = self.restarts = 0

    def prepare(self):
        history = load_checkpoint()
        sources, self.failures = scan_files(self.options.drive)
        if isinstance(history, LegacyCheckpoint) and history.targets is None:
            # Only the first target inherits the old, unscoped list.
            self.targets = {}
            previous = history.unchanged(sources)
        else:
            self.targets = history.targets if isinstance(history, LegacyCheckpoint) else history
            previous = self.targets.get(self.target, {})
            if not isinstance(previous, dict):
                raise OSError(f"Invalid history for {self.target} in {SYNCPOINT}")
        pending = []
        self.known = {}
        for source in sources:
            key = source.path.as_posix()
            if not self.options.always and previous.get(key) == source.version:
                self.known[key] = source.version
            else:
                pending.append(source)

        # Drop deleted files and invalidate old entries before the client can
        # truncate them, even if a forced re-transfer is interrupted.
        self.targets[self.target] = self.known
        if isinstance(history, LegacyCheckpoint):
            backup = history.backup()
            save_checkpoint(self.targets)
            if history.targets is None:
                log.info("Imported %d unchanged files for %s from %s (backup %s)",
                         len(self.known), self.target, SYNCPOINT, backup)
            else:
                log.info("Recovered JSON history from %s (mixed-format backup %s)",
                         SYNCPOINT, backup)
        elif previous != self.known:
            save_checkpoint(self.targets)
        log.info("%d pending files, %d bytes for %s", len(pending),
                 sum(s.size for s in pending), self.target)
        self.pending = iter(pending)
        self.started = True

    def finish_file(self):
        transfer = self.active
        self.active = None
        source = transfer.source
        with transfer.stream:
            try:
                complete = transfer.eof and transfer.unchanged()
            except OSError:
                complete = False
        if complete:
            self.known[source.path.as_posix()] = source.version
            # Next confirms this file. A later disconnect must not undo it.
            save_checkpoint(self.targets)
            self.completed += 1
            self.payload += source.size
            log.info("Checkpointed %s", source.path)
        else:
            self.failures += 1
            if transfer.eof:
                log.warning("Source changed, will retry: %s", source.path)
            else:
                log.warning("No end-of-file request for %s after %d data packets, will retry",
                            source.path, transfer.number)

    def next_file(self):
        if self.finished:
            return frame(END)
        if not self.started:
            self.prepare()
        if self.active:
            # The Next also sends Next when opening the destination failed.
            # Only Next after the empty Get response indicates completion.
            self.finish_file()
        for source in self.pending:
            try:
                transfer = Transfer(source, source.path.open("rb"))
            except OSError as exc:
                self.failures += 1
                log.warning("Skipping %s: %s", source.path, exc)
                continue
            self.active = transfer
            if not transfer.unchanged():
                transfer.stream.close()
                self.active = None
                self.failures += 1
                log.warning("Source changed before transfer, will retry: %s", source.path)
                continue
            log.info("Sending %s (%d bytes)", source.path, source.size)
            header = source.size.to_bytes(4, "big") + bytes([len(source.name)])
            return frame(header + source.name)

        self.finished = True
        return frame(END)

    def send(self, packet):
        start = time.monotonic()
        self.max_prepare = max(self.max_prepare, start - self.request_at)
        try:
            self.conn.sendall(packet)
        finally:
            self.max_send = max(self.max_send, time.monotonic() - start)
        self.sent_at = time.monotonic()
        self.wire_bytes += len(packet)
        self.packets += 1
        log.debug("Sent packet %d, %d bytes", packet[-1], len(packet))

    def recover(self, cmd):
        transfer = self.active
        if cmd == b"Restart":
            if transfer.restarts >= MAX_RESTARTS:
                raise ConnectionError("Too many restarts of the same file")
            self.restarts += 1
        else:
            self.replays += 1
            if self.replays > MAX_REPLAYS:
                raise ConnectionError("Too many retries of the same packet")
            self.retries += 1
            if transfer:
                transfer.retries += 1

        if transfer:
            log.warning("%s for %s at byte %d of %d, packet %d",
                        cmd.decode(), transfer.source.path, transfer.stream.tell(),
                        transfer.source.size, self.last[-1])
            if self.limit > SAFE_PAYLOAD and (cmd == b"Restart" or transfer.retries >= 2):
                # The ESP may be overrunning the UART. Change only future Get
                # replies. Retry must reproduce the cached frame byte for byte.
                self.limit = SAFE_PAYLOAD
                log.warning("Using %d-byte payloads for the rest of this connection", self.limit)
        if cmd == b"Restart":
            transfer.restart()
            return frame(b"Back")
        return self.last

    def run(self):
        self.conn.settimeout(self.options.timeout)
        connected = False
        start = time.monotonic()
        try:
            for cmd in commands(self.conn):
                self.request_at = time.monotonic()
                if self.sent_at is not None:
                    gap = self.request_at - self.sent_at
                    self.sent_at = None
                    self.max_wait = max(self.max_wait, gap)
                    if gap >= 1 and self.active:
                        log.warning("%.2fs waiting for %r at byte %d of %s", gap, cmd,
                                    self.active.stream.tell(), self.active.source.path)
                log.debug("Request %r", cmd)
                if cmd == b"Bye":
                    self.send(frame(b"Later"))
                    break
                if cmd in (b"Sync", b"Sync1", b"Sync2"):
                    self.send(frame(b"Nextsync 0.8 or later needed"))
                    continue
                if cmd == b"Sync3" and not self.started:
                    connected = True
                    packet = frame(VERSION)
                elif cmd == b"Retry" and self.last is not None:
                    packet = self.recover(cmd)
                elif connected and cmd in (b"Next", b"Neex"):
                    packet = self.next_file()
                elif self.active and cmd in (b"Get", b"Gee"):
                    packet = self.active.get(self.limit)
                elif self.active and cmd == b"Restart":
                    packet = self.recover(cmd)
                else:
                    self.send(frame(b"Error"))
                    continue
                if cmd != b"Retry":
                    self.replays = 0
                self.send(packet)
                self.last = packet
        finally:
            if self.sent_at is not None and not self.finished:
                # Include the final silence on a reset or receive timeout.
                self.max_wait = max(self.max_wait, time.monotonic() - self.sent_at)
            if self.active:
                log.warning("Interrupted transfer: %s at byte %d of %d (payload limit %d)",
                            self.active.source.path, self.active.stream.tell(),
                            self.active.source.size, self.limit)
                self.active.stream.close()
            if self.started and not self.finished:
                log.warning("Session incomplete, %d files checkpointed this session", self.completed)
            log.info("%d completed (%d file bytes), %d skipped, %d packets "
                     "(%d wire bytes), %d retries, %d restarts in %.2fs. "
                     "Max wait for request %.3fs, prepare %.3fs, send %.3fs",
                     self.completed, self.payload, self.failures, self.packets,
                     self.wire_bytes, self.retries, self.restarts, time.monotonic() - start,
                     self.max_wait, self.max_prepare, self.max_send)
        return self.finished and not self.failures


def serve(listener, options):
    while True:
        try:
            conn, (host, port) = listener.accept()
        except ConnectionAbortedError:
            continue
        with conn:
            if options.allow and host != options.allow:
                log.warning("Refusing connection from %s", host)
                continue
            log.info("Connected by %s:%d", host, port)
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                success = Session(conn, host, options).run()
            except TimeoutError:
                log.warning("Connection timed out after %g seconds", options.timeout)
                success = False
            except (OSError, UnicodeError) as exc:
                log.warning("Session aborted: %s", exc)
                success = False
        if options.once:
            return 0 if success else 1


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Serve the current directory to a ZX Spectrum Next.")
    parser.add_argument("-a", dest="always", action="store_true", help="send all eligible files")
    parser.add_argument("-o", dest="once", action="store_true", help="serve one connection, then exit")
    parser.add_argument("-v", dest="verbose", action="store_true", help="log each packet")
    parser.set_defaults(drive="/", payload=1024)
    for letter in "cde":
        parser.add_argument("-" + letter, dest="drive", action="store_const", const=letter + ":/",
                            help=f"send to drive {letter.upper()}")
    parser.add_argument("-s", dest="payload", action="store_const", const=SAFE_PAYLOAD,
                        help="use 256-byte payloads from the start")
    parser.add_argument("-u", dest="payload", action="store_const", const=1455, help="unsafe 1455-byte packets")
    parser.add_argument("--timeout", type=float, default=30,
                        help="socket timeout in seconds (default 30, maximum 86400)")
    parser.add_argument("--bind", default="0.0.0.0", help="local address to listen on")
    parser.add_argument("--allow", type=ipaddress.IPv4Address, help="accept only this client IPv4 address")
    options = parser.parse_args(argv)
    if not 0 < options.timeout <= 86400:
        parser.error("--timeout must be positive and at most 86400 seconds")
    if options.allow:
        options.allow = str(options.allow)
    return options


def show_root(options):
    log.info("NextSync server 1.3, protocol %s, per-file checkpoints, sync root %s",
             VERSION.decode(), Path.cwd())
    if options.bind == "0.0.0.0":
        try:
            hostname, _, addresses = socket.gethostbyname_ex(socket.gethostname())
            log.info("Host %s (%s)", hostname, ", ".join(addresses))
        except (OSError, UnicodeError) as exc:
            log.warning("Could not look up local addresses: %s", exc)
    if not IGNOREFILE.is_file():
        log.warning("No %s, check the sync root before connecting", IGNOREFILE)
    load_checkpoint()  # Reject damaged JSON before accepting a transfer.
    files, _ = scan_files(options.drive)
    size = sum(source.size for source in files)
    log.log(logging.WARNING if len(files) >= 100 or size >= 1_000_000 else logging.INFO,
            "%d eligible files, %d bytes before checking client history", len(files), size)


def main():
    options = parse_args()
    logging.basicConfig(level=logging.DEBUG if options.verbose else logging.INFO,
                        format="%(asctime)s | %(levelname)s | %(message)s")
    try:
        show_root(options)
        with socket.create_server((options.bind, PORT)) as listener:
            log.info("Listening on %s:%d", options.bind, PORT)
            return serve(listener, options)
    except KeyboardInterrupt:
        return 130
    except (OSError, UnicodeError) as exc:
        log.error("Server error: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
