"""Drive the li-charger firmware on the QEMU ``li-charger`` machine.

A :class:`LiChargerSim` owns one QEMU process:

* the firmware ELF runs on the emulated ATmega328P,
* the CLI is reachable through the emulated USART (``send`` / ``expect``),
* the simulated board (supply, power stage, battery) is configured and
  observed through QMP (``get`` / ``set`` on ``/machine/charger``),
* the EEPROM is backed by ``<workdir>/eeprom.bin``.

QEMU runs with ``-icount`` so virtual time is a deterministic function of
the executed instructions and advances faster than real time.  All timeouts
in this module are in *virtual* seconds unless stated otherwise.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

from .eeprom import EEPROM_SIZE, build_image
from .qmp import QMP, QMPError

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_QEMU = ROOT / "third_party" / "qemu" / "build" / "qemu-system-avr"
DEFAULT_FIRMWARE = ROOT / "build" / "firmware" / "li-charger.elf"

BOARD = "/machine/charger"
WDT = "/machine/mcu/wdt"
EEPROM = "/machine/mcu/eeprom"

# Slowest emulation speed we tolerate before declaring a hang (virtual
# seconds per wall second), used to derive wall-clock safety timeouts.
MIN_SPEED = 0.25


class SimError(AssertionError):
    pass


def qemu_binary() -> Path:
    return Path(os.environ.get("LICHARGER_QEMU", DEFAULT_QEMU))


def firmware_elf() -> Path:
    return Path(os.environ.get("LICHARGER_FIRMWARE", DEFAULT_FIRMWARE))


class LiChargerSim:
    def __init__(self, workdir: Path, *, eeprom: bytes | None = None,
                 board: dict | None = None, adc_noise_lsb: int = 1,
                 adc_offset_uv: int = 0, icount_shift: int = 6, firmware: Path | None = None,
                 qemu: Path | None = None, extra_args: list[str] = ()):
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.eeprom_path = self.workdir / "eeprom.bin"
        self.eeprom_path.write_bytes(build_image() if eeprom is None
                                     else eeprom)
        assert self.eeprom_path.stat().st_size == EEPROM_SIZE
        self.board_config = dict(board or {})
        self.adc_noise_lsb = adc_noise_lsb
        # The ADC's offset error, input-referred (avr_adc.c "offset-uv")
        self.adc_offset_uv = adc_offset_uv
        self.icount_shift = icount_shift
        self.firmware = Path(firmware or firmware_elf())
        self.qemu = Path(qemu or qemu_binary())
        self.extra_args = list(extra_args)

        self.proc: subprocess.Popen | None = None
        self.qmp: QMP | None = None
        self._serial: socket.socket | None = None
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._raw = bytearray()
        self.cursor = 0

    # ------------------------------------------------------------------
    # lifecycle

    def start(self) -> "LiChargerSim":
        for path in (self.qemu, self.firmware):
            if not path.exists():
                raise FileNotFoundError(f"{path} missing; run 'make' first")
        qmp_sock = self.workdir / "qmp.sock"
        ser_sock = self.workdir / "serial.sock"
        for sock in (qmp_sock, ser_sock):
            sock.unlink(missing_ok=True)

        args = [
            str(self.qemu),
            "-M", "li-charger",
            "-bios", str(self.firmware),
            "-display", "none",
            "-monitor", "none",
            "-chardev", f"socket,id=ser0,path={ser_sock},server=on,wait=off",
            "-serial", "chardev:ser0",
            "-qmp", f"unix:{qmp_sock},server=on,wait=off",
            "-drive", f"if=none,id=eeprom,format=raw,file={self.eeprom_path}",
            "-global", "avr-eeprom.drive=eeprom",
            "-global", f"avr-adc.noise-lsb={self.adc_noise_lsb}",
            "-global", f"avr-adc.offset-uv={self.adc_offset_uv}",
            "-icount", f"shift={self.icount_shift},sleep=off",
            # Fail on guest errors, on registers without a model (the
            # whole I/O space is backed by an "unimplemented device") and
            # on accesses outside any mapped memory (stray pointers).
            "-d", "guest_errors,unimp,invalid_mem",
            "-D", str(self.workdir / "qemu.log"),
            "-S",
            *self.extra_args,
        ]
        (self.workdir / "cmdline").write_text(" ".join(args) + "\n")
        self.proc = subprocess.Popen(
            args, stdin=subprocess.DEVNULL,
            stdout=open(self.workdir / "qemu.stdout", "wb"),
            stderr=subprocess.STDOUT)
        try:
            self.qmp = QMP(str(qmp_sock))
            self._serial = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._serial.connect(str(ser_sock))
            self._reader = threading.Thread(target=self._read_serial,
                                            daemon=True)
            self._reader.start()
            for prop, value in self.board_config.items():
                self.set(prop, value)
            self.qmp.cmd("cont")
        except Exception:
            self.stop()
            raise
        return self

    def stop(self):
        if self.qmp:
            try:
                self.qmp.cmd("quit")
            except (QMPError, OSError):
                pass
            self.qmp.close()
            self.qmp = None
        if self.proc:
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self._serial:
            try:
                self._serial.close()
            except OSError:
                pass
            self._serial = None
        if self._reader:
            self._reader.join(timeout=2)
        (self.workdir / "serial.log").write_text(self.output)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    def _read_serial(self):
        while True:
            try:
                data = self._serial.recv(4096)
            except OSError:
                return
            if not data:
                return
            with self._lock:
                self._raw += data

    def _check_alive(self):
        if self.proc is None or self.proc.poll() is not None:
            log = (self.workdir / "qemu.stdout").read_text(errors="replace")
            raise SimError(f"QEMU exited: {log[-2000:]}")

    # ------------------------------------------------------------------
    # board access

    def get(self, prop: str, path: str = BOARD):
        return self.qmp.cmd("qom-get", path=path, property=prop)

    def set(self, prop: str, value, path: str = BOARD):
        self.qmp.cmd("qom-set", path=path, property=prop, value=value)

    def inject(self, **props) -> float:
        """Change board properties atomically with respect to the guest.

        The VM is paused while the properties change, so the returned
        virtual time is exactly when the change took effect.  Property
        names use '_' for '-' (battery_connected=False).
        """
        self.qmp.cmd("stop")
        try:
            t = self.vtime()
            for prop, value in props.items():
                self.set(prop.replace("_", "-"), value)
        finally:
            self.qmp.cmd("cont")
        return t

    def reset(self):
        """Reset the MCU (reset button); the battery keeps its state."""
        self.qmp.cmd("system_reset")

    def vtime(self) -> float:
        """Virtual time in seconds."""
        return self.get("time")

    def snapshot(self) -> dict:
        props = ("time", "gate-duty", "battery-soc", "battery-ocv",
                 "battery-voltage", "battery-current", "on-current", "v1",
                 "v2", "charge", "max-cell-voltage", "max-current")
        return {p: self.get(p) for p in props}

    def wdt_resets(self) -> int:
        return self.get("reset-count", path=WDT)

    def led_history(self) -> list[tuple[float, bool]]:
        return [(t, bool(v)) for t, v in self._history("led-history")]

    def gate_history(self) -> list[tuple[float, float]]:
        return self._history("gate-history")

    def _history(self, prop: str) -> list[tuple[float, float]]:
        out = []
        for item in self.get(prop).split():
            t, v = item.split(":")
            out.append((int(t) * 1e-9, float(v)))
        return out

    def gate_on_intervals(self, since: float = 0.0,
                          until: float | None = None) -> list[tuple]:
        """Intervals [(start, end, peak duty)] during which the MOSFET was
        driven, overlapping [since, until]; end is None if still on."""
        until = self.vtime() if until is None else until
        intervals, start, peak = [], None, 0.0
        for t, duty in self.gate_history():
            if duty > 0 and start is None:
                start, peak = t, duty
            elif duty > 0:
                peak = max(peak, duty)
            elif start is not None:
                intervals.append((start, t, peak))
                start = None
        if start is not None:
            intervals.append((start, None, peak))
        return [(s, e, p) for s, e, p in intervals
                if s <= until and (e is None or e >= since)]

    def gate_off_after(self, t: float, min_off: float = 0.0) -> float | None:
        """Virtual time at which the MOSFET was switched off at or after
        @t: @t itself if it was already off, None if still driven.  With
        @min_off, only an off-time of at least @min_off s counts, up to
        now if the gate is still off (vcharge's current-sense probe turns
        the gate off for one 10 ms cycle while it charges)."""
        hist = self.gate_history()
        before = [duty for ts, duty in hist if ts < t]
        off = t if not before or before[-1] == 0 else None
        for ts, duty in hist:
            if ts < t:
                continue
            if duty == 0:
                if off is None:
                    off = ts
            elif off is not None:
                if ts - off >= min_off:
                    return off
                off = None
        if off is not None and self.vtime() - off < min_off:
            return None
        return off

    def led_segments(self, since: float) -> list[tuple[bool, float]]:
        """Complete LED on/off segments after @since as [(level, ms)]."""
        hist = [(t, v) for t, v in self.led_history() if t >= since]
        return [(level, (t1 - t0) * 1e3)
                for (t0, level), (t1, _) in zip(hist, hist[1:])]

    def assert_blink(self, on_ms: float, off_ms: float, since: float,
                     tol_ms: float = 10.0, min_cycles: int = 2):
        """Check that the LED blinks with the given on/off times."""
        segs = self.led_segments(since)
        on = [ms for level, ms in segs if level]
        off = [ms for level, ms in segs if not level]
        what = f"LED blink {on_ms:g}/{off_ms:g} ms, got {segs}"
        if len(on) < min_cycles or len(off) < min_cycles:
            raise SimError(f"too few LED cycles for {what}")
        for ms in on:
            if abs(ms - on_ms) > tol_ms:
                raise SimError(f"on time {ms:.1f} ms, expected {what}")
        for ms in off:
            if abs(ms - off_ms) > tol_ms:
                raise SimError(f"off time {ms:.1f} ms, expected {what}")

    def eeprom_image(self) -> bytes:
        return self.eeprom_path.read_bytes()

    def sample(self, props: tuple[str, ...], duration: float,
               interval: float = 0.25, stop=None) -> list[dict]:
        """Record board properties every @interval virtual seconds for
        @duration, or until stop(sample) is true."""
        samples = []
        end = self.vtime() + duration
        while True:
            s = {p: self.get(p) for p in ("time", *props)}
            samples.append(s)
            if s["time"] >= end or (stop and stop(s)):
                return samples
            self.run_for(min(interval, end - s["time"]))

    # ------------------------------------------------------------------
    # time

    def _wall_budget(self, virtual: float) -> float:
        return virtual / MIN_SPEED + 30

    def run_for(self, seconds: float):
        """Let the simulation run for @seconds of virtual time."""
        self.run_until(lambda: False, seconds, quiet=True)

    def run_until(self, predicate, timeout: float, poll: float = 0.02,
                  quiet: bool = False, what: str = "condition"):
        """Run until predicate() is true; at most @timeout virtual seconds."""
        deadline = self.vtime() + timeout
        wall_deadline = time.monotonic() + self._wall_budget(timeout)
        while True:
            if predicate():
                return True
            self._check_alive()
            now = self.vtime()
            if now >= deadline:
                if quiet:
                    return False
                raise SimError(f"timed out after {timeout}s (virtual) "
                               f"waiting for {what}; state "
                               f"{self.snapshot()}\n--- serial ---\n"
                               f"{self.output[-1500:]}")
            if time.monotonic() > wall_deadline:
                raise SimError(f"emulation too slow waiting for {what}")
            time.sleep(poll)

    # ------------------------------------------------------------------
    # serial console

    @property
    def output(self) -> str:
        with self._lock:
            return self._raw.decode("utf-8", errors="replace")

    def send(self, line: str):
        self._serial.sendall(line.encode() + b"\r")

    def expect(self, pattern: str, timeout: float = 10.0,
               flags: int = re.MULTILINE) -> re.Match:
        """Wait for @pattern in the output after the cursor; advance it."""
        regex = re.compile(pattern, flags)
        match = None

        def found():
            nonlocal match
            match = regex.search(self.output, self.cursor)
            return match is not None

        self.run_until(found, timeout, what=f"/{pattern}/ on the console")
        self.cursor = match.end()
        return match

    def seen(self, pattern: str, since: int = 0) -> bool:
        return re.search(pattern, self.output[since:], re.MULTILINE) is not None

    def command(self, line: str, expect: str | None = None,
                timeout: float = 5.0) -> re.Match | None:
        self.cursor = len(self.output)
        self.send(line)
        if expect:
            return self.expect(expect, timeout)
        return None

    def status(self, timeout: float = 5.0) -> dict:
        """Run the '.' command and parse the status block."""
        m = self.command(".", r"state  = (?s:.*?)V2_raw = \d+\n", timeout)
        status = {}
        for line in m.group(0).splitlines():
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            num = re.fullmatch(r"(\d+)(mV|mA|mAh|min)?", value)
            status[key] = int(num.group(1)) if num else value
        return status
