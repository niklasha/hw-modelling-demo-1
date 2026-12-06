#!/usr/bin/env python3
"""Dashboard for the li-charger QEMU machine.

Runs one QEMU instance (through the test harness in tests/licharger) and
serves a local web UI on http://127.0.0.1:8765/ that shows the board model
live (power path, battery, LEDs, GPIO ports, serial console, charts) and
lets you turn its knobs (supply, faults, panel buttons and potentiometers,
battery state) and control the emulation (pause, reset, speed, restart).

Only the Python standard library is used.  The server binds to the
loopback interface by default and accepts requests only for a loopback
Host header, so other machines and web pages cannot drive the emulation.

    tools/dashboard/server.py [--port 8765] [--speed 1|max] [--cells N]

API (JSON):
    GET  /api/info                      features, configuration, metadata
    GET  /api/state                     latest snapshot
    GET  /api/stream                    server-sent events: state, serial,
                                        status
    GET  /api/history?since=<vtime>     sampled time series
    GET  /api/serial?since=<offset>     serial console output
    POST /api/serial    {"line": "."}   send a line to the firmware
    POST /api/set       {"path", "property", "value"}
    POST /api/control   {"action": "pause" | "resume" | "reset" |
                         "speed" (+ "speed": 1.0 | "max") |
                         "restart" (+ "eeprom", "config", "board")}
    GET  /api/batteries
    POST /api/batteries {"action": "insert" | "eject" | "set" | "add" |
                         "remove", "id", ...}
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import ipaddress
import json
import queue
import shutil
import signal
import sys
import tempfile
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from licharger import BOARD, LiChargerSim, NvmConfig, build_image  # noqa: E402
from licharger.eeprom import blank_image  # noqa: E402
from licharger.qmp import QMPError  # noqa: E402

STATIC = Path(__file__).resolve().parent / "static"
MCU = "/machine/mcu"

# Objects whose scalar properties are in every snapshot
WATCHED = (BOARD, f"{MCU}/gpiob", f"{MCU}/gpioc", f"{MCU}/gpiod",
           f"{MCU}/wdt")
# Properties left out of snapshots (bulky or static)
SKIPPED = {"led-history", "gate-history", "type", "realized", "hotplugged",
           "hotpluggable", "parent_bus", "port-name"}
SCALAR_TYPES = {"number", "bool", "str", "string", "double", "uint8",
                "uint16", "uint32", "uint64", "int8", "int16", "int32",
                "int64"}
# Board properties recorded in the history ring
HISTORY_KEYS = ("battery-voltage", "battery-current", "battery-soc",
                "battery-ocv", "gate-duty", "v1", "v2", "on-current",
                "supply-current", "adc0-voltage", "adc1-voltage")

SNAPSHOT_PERIOD = 0.1       # s wall, state to clients
TICK = 0.02                 # s wall, pacing resolution
PACE_SLACK = 0.01           # s virtual ahead of the wall clock before pausing
PACE_REBASE = 0.5           # s virtual behind: emulator too slow, catch up

# The battery built into the board model, as an abstract battery
BOARD_BATTERY = {
    "cells": "battery-cells",
    "capacity": "battery-capacity",
    "soc": "battery-soc",
    "ocv": "battery-ocv",
    "polarization": "battery-polarization",
    "r0": "battery-r0",
    "r1": "battery-r1",
    "c1": "battery-c1",
    "load-current": "battery-load-current",
    "ocv-offset": "battery-ocv-offset",
}


class ApiError(Exception):
    def __init__(self, message: str, status: int = HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.status = status


class Hub:
    """Fan-out of server-sent events to the connected clients."""

    def __init__(self):
        self._lock = threading.Lock()
        self._clients: list[queue.Queue] = []

    def subscribe(self) -> queue.Queue:
        q = queue.Queue(maxsize=200)
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def publish(self, event: str, data):
        msg = f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass            # a stalled client misses updates


def _scalar(props: list[dict]) -> dict:
    return {p["name"]: p["value"] for p in props
            if p["type"] in SCALAR_TYPES and "value" in p
            and p["name"] not in SKIPPED}


class Engine:
    """Owns the QEMU instance; all QMP traffic goes through self.lock."""

    def __init__(self, args):
        self.args = args
        self.lock = threading.RLock()
        self.hub = Hub()
        self.history: collections.deque = collections.deque(
            maxlen=args.history)
        self.workroot = Path(args.workdir) if args.workdir else \
            Path(tempfile.mkdtemp(prefix="lcdash-"))
        self.own_workroot = not args.workdir
        self.sim: LiChargerSim | None = None
        self.runs = 0
        self.config = NvmConfig(num_cells=args.cells)
        self.eeprom_mode = "config"
        self.board_args = {"battery-cells": args.cells} \
            if args.cells != 1 else {}
        self.speed: float | None = args.speed
        self.user_paused = False
        self.pacer_paused = False
        self.v0 = 0.0
        self.w0 = time.monotonic()
        self.rate_window: collections.deque = collections.deque(maxlen=100)
        self.latest: dict = {}
        self.last_vtime = 0.0
        self.launch_wall = time.monotonic()
        self.serial_offset = 0
        self.status = "starting"
        self.error = ""
        self.features: dict = {}
        self.descriptions: dict = {}
        self.prop_types: dict[str, dict[str, str]] = {}
        self.battery_objects: list[dict] = []
        self.battery_scan = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    # ------------------------------------------------------------------
    # lifecycle

    def start(self):
        self._launch()
        self._thread.start()

    def shutdown(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2)
        with self.lock:
            if self.sim:
                self.sim.stop()
                self.sim = None
        if self.own_workroot and not self.args.keep:
            shutil.rmtree(self.workroot, ignore_errors=True)

    def _eeprom_image(self, previous: bytes | None) -> bytes:
        if self.eeprom_mode == "blank":
            return blank_image()
        if self.eeprom_mode == "corrupt":
            return build_image(self.config, corrupt_crc=True)
        if self.eeprom_mode == "keep" and previous:
            return previous
        return build_image(self.config)

    def _launch(self, previous_eeprom: bytes | None = None):
        """Start a new QEMU instance with the current configuration."""
        self.runs += 1
        workdir = self.workroot / f"run{self.runs}"
        sim = LiChargerSim(workdir, eeprom=self._eeprom_image(previous_eeprom),
                           board=self.board_args, firmware=self.args.firmware,
                           qemu=self.args.qemu,
                           adc_noise_lsb=self.args.noise)
        try:
            sim.start()
        except BaseException:
            sim.stop()          # no half-started QEMU is left behind
            raise
        self.sim = sim
        self.serial_offset = 0
        self.history.clear()
        self.user_paused = False
        self.pacer_paused = False
        self.v0, self.w0 = 0.0, time.monotonic()
        self.launch_wall = self.w0
        self.last_vtime = 0.0
        self.rate_window.clear()
        self.status = "running"
        self.error = ""
        self._detect_features()

    def restart(self, eeprom: str | None, config: dict | None,
                board: dict | None):
        with self.lock:
            # Validate everything before the running instance is stopped
            if eeprom and eeprom not in ("config", "keep", "blank", "corrupt"):
                raise ApiError(f"unknown eeprom mode {eeprom!r}")
            new_config = self.config
            if config is not None:
                if not isinstance(config, dict):
                    raise ApiError("config must be an object")
                fields = {f.name for f in dataclasses.fields(NvmConfig)}
                unknown = set(config) - fields
                if unknown:
                    raise ApiError(f"unknown config fields {sorted(unknown)}")
                merged = dataclasses.asdict(self.config) | config
                merged["soc_lut"] = tuple(merged["soc_lut"])
                new_config = NvmConfig(**merged)
            if board is not None:
                if not isinstance(board, dict):
                    raise ApiError("board must be an object")
                for name in board:
                    if not isinstance(name, str) or name.startswith("/"):
                        raise ApiError(f"bad board property {name!r}")
            previous = None
            if self.sim:
                previous = self.sim.eeprom_image()
                self.sim.stop()
                self.sim = None
            if eeprom:
                self.eeprom_mode = eeprom
            self.config = new_config
            if board is not None:
                self.board_args = dict(board)
            try:
                self._launch(previous)
            except Exception as e:
                self.status = "stopped"
                self.error = str(e)
                raise ApiError(f"restart failed: {e}",
                               HTTPStatus.INTERNAL_SERVER_ERROR)
        self.hub.publish("status", self.run_status())

    # ------------------------------------------------------------------
    # QMP helpers (callers hold self.lock)

    def qmp(self, command: str, **arguments):
        if not self.sim or not self.sim.qmp:
            raise ApiError("QEMU is not running", HTTPStatus.CONFLICT)
        try:
            return self.sim.qmp.cmd(command, **arguments)
        except QMPError as e:
            raise ApiError(str(e))
        finally:
            # Pacing produces STOP/RESUME events nobody reads
            if self.sim and self.sim.qmp and len(self.sim.qmp.events) > 64:
                del self.sim.qmp.events[:-16]

    def _detect_features(self):
        commands = {c["name"] for c in self.qmp("query-commands")}
        types = [t["name"] for t in self.qmp("qom-list-types",
                                             implements="li-ion-battery",
                                             abstract=False)]
        board_props = {p["name"]: p["type"]
                       for p in self.qmp("qom-list", path=BOARD)}
        link = board_props.get("battery", "")
        self.features = {
            "qom_list_get": "qom-list-get" in commands,
            "battery_types": types,
            "battery_link": link.startswith("link<"),
            "battery_model": "qom" if types and link.startswith("link<")
                             else "board",
            "panel": "button0" in board_props,
            "thermal": bool(types),
            "safety": bool(types),
        }
        self.prop_types = {BOARD: board_props}
        self.descriptions = {
            p["name"]: p.get("description", "")
            for p in self.qmp("qom-list-properties",
                              typename="li-charger-board")}
        self.battery_scan = 0.0

    def _types(self, path: str) -> dict[str, str]:
        if path not in self.prop_types:
            self.prop_types[path] = {p["name"]: p["type"]
                                     for p in self.qmp("qom-list", path=path)}
        return self.prop_types[path]

    def _get_objects(self, paths: list[str]) -> dict[str, dict]:
        if self.features.get("qom_list_get"):
            result = self.qmp("qom-list-get", paths=paths)
            return {path: _scalar(obj["properties"])
                    for path, obj in zip(paths, result)}
        out = {}
        for path in paths:
            out[path] = {}
            for name, typ in self._types(path).items():
                if typ in SCALAR_TYPES and name not in SKIPPED:
                    try:
                        out[path][name] = self.qmp("qom-get", path=path,
                                                   property=name)
                    except ApiError:
                        pass
        return out

    def vtime(self) -> float:
        return self.qmp("qom-get", path=BOARD, property="time")

    # ------------------------------------------------------------------
    # batteries

    def _scan_batteries(self):
        """User-created battery objects under /objects (QOM model only)."""
        types = set(self.features.get("battery_types", ()))
        found = []
        if types:
            for child in self.qmp("qom-list", path="/objects"):
                typ = child["type"]
                if typ.startswith("child<") and typ[6:-1] in types:
                    found.append({"id": child["name"], "type": typ[6:-1],
                                  "path": f"/objects/{child['name']}"})
        self.battery_objects = found
        self.battery_scan = time.monotonic()

    def batteries(self, snapshot: dict | None = None) -> dict:
        """The abstract battery list (callers hold self.lock)."""
        snap = snapshot or self.latest.get("objects", {})
        board = snap.get(BOARD, {})
        if self.features.get("battery_model") == "qom":
            if time.monotonic() - self.battery_scan > 2:
                self._scan_batteries()
            link = self.qmp("qom-get", path=BOARD, property="battery")
            objs = self._get_objects([b["path"] for b in
                                      self.battery_objects]) \
                if self.battery_objects else {}
            items = [{
                "id": b["id"], "type": b["type"], "path": b["path"],
                "inserted": link == b["path"],
                "properties": objs.get(b["path"], {}),
            } for b in self.battery_objects]
            return {"model": "qom", "types": self.features["battery_types"],
                    "batteries": items}
        return {
            "model": "board",
            "types": [],
            "batteries": [{
                "id": "board", "type": "board-builtin", "path": BOARD,
                "inserted": board.get("battery-connected", False),
                "properties": {k: board.get(v)
                               for k, v in BOARD_BATTERY.items()},
            }],
        }

    def battery_action(self, req: dict) -> dict:
        action = req.get("action")
        bid = req.get("id", "board")
        with self.lock:
            model = self.features.get("battery_model")
            if model == "board":
                if bid != "board":
                    raise ApiError(f"no battery {bid!r}", HTTPStatus.NOT_FOUND)
                if action in ("insert", "eject"):
                    self.qmp("qom-set", path=BOARD,
                             property="battery-connected",
                             value=action == "insert")
                elif action == "set":
                    for key, value in (req.get("properties") or {}).items():
                        if key not in BOARD_BATTERY:
                            raise ApiError(f"unknown battery property {key!r}")
                        self.qmp("qom-set", path=BOARD,
                                 property=BOARD_BATTERY[key],
                                 value=float(value))
                else:
                    raise ApiError("this QEMU build only has the board's "
                                   "built-in battery; add/remove need the "
                                   "li-ion-battery models")
            else:
                self._qom_battery_action(action, bid, req)
            self._scan_batteries() if model == "qom" else None
            return self.batteries(self._snapshot_objects())

    def _qom_battery_action(self, action: str, bid: str, req: dict):
        if not isinstance(bid, str) or not bid.replace("-", "").replace(
                "_", "").isalnum():
            raise ApiError("battery ids are letters, digits, - and _")
        path = f"/objects/{bid}"
        if action == "add":
            typ = req.get("type")
            if typ not in self.features["battery_types"]:
                raise ApiError(f"unknown battery type {typ!r}")
            props = {k: v for k, v in (req.get("properties") or {}).items()
                     if isinstance(k, str) and k not in ("qom-type", "id")}
            self.qmp("object-add", **{"qom-type": typ, "id": bid, **props})
        elif action == "remove":
            if self.qmp("qom-get", path=BOARD, property="battery") == path:
                self.qmp("qom-set", path=BOARD, property="battery", value="")
            self.qmp("object-del", id=bid)
        elif action == "insert":
            self.qmp("qom-set", path=BOARD, property="battery", value=path)
        elif action == "eject":
            self.qmp("qom-set", path=BOARD, property="battery", value="")
        elif action == "set":
            for key, value in (req.get("properties") or {}).items():
                self.set_property(path, key, value)
        else:
            raise ApiError(f"unknown action {action!r}")
        self.prop_types.pop(path, None)

    # ------------------------------------------------------------------
    # properties and control

    def set_property(self, path: str, prop: str, value):
        if not isinstance(path, str) or not isinstance(prop, str) or \
                not path.startswith(("/machine/", "/objects/")) or \
                ".." in path:
            raise ApiError("only /machine/... and /objects/... paths",
                           HTTPStatus.FORBIDDEN)
        with self.lock:
            typ = self._types(path).get(prop)
            if typ is None:
                raise ApiError(f"{path} has no property {prop!r}",
                               HTTPStatus.NOT_FOUND)
            if typ not in SCALAR_TYPES:
                raise ApiError(f"{prop} ({typ}) cannot be set here",
                               HTTPStatus.FORBIDDEN)
            try:
                if typ == "bool":
                    if not isinstance(value, bool):
                        raise ValueError
                elif typ in ("number", "double"):
                    value = float(value)
                elif typ.startswith(("uint", "int")):
                    value = int(value)
                else:
                    value = str(value)
            except (TypeError, ValueError):
                raise ApiError(f"bad value for {prop} ({typ})")
            self.qmp("qom-set", path=path, property=prop, value=value)

    def control(self, req: dict):
        action = req.get("action")
        if action == "restart":
            self.restart(req.get("eeprom"), req.get("config"),
                         req.get("board"))
            return
        with self.lock:
            if action == "pause":
                if not self.user_paused:
                    if not self.pacer_paused:
                        self.qmp("stop")
                    self.user_paused = True
            elif action == "resume":
                if self.user_paused or self.pacer_paused:
                    self.qmp("cont")
                self.user_paused = self.pacer_paused = False
                self._rebase()
            elif action == "reset":
                self.qmp("system_reset")
            elif action == "speed":
                speed = req.get("speed")
                if speed in ("max", None):
                    self.speed = None
                else:
                    speed = float(speed)
                    if not 0.01 <= speed <= 1000:
                        raise ApiError("speed must be within [0.01, 1000]")
                    self.speed = speed
                self._rebase()
            else:
                raise ApiError(f"unknown action {action!r}")
        self.hub.publish("status", self.run_status())

    def _rebase(self):
        self.v0, self.w0 = self.vtime(), time.monotonic()
        self.rate_window.clear()

    def run_status(self) -> dict:
        if self.status == "running" and self.user_paused:
            state = "paused"
        else:
            state = self.status
        rate = None
        if len(self.rate_window) >= 2:
            (w1, v1), (w2, v2) = self.rate_window[0], self.rate_window[-1]
            if w2 > w1:
                rate = (v2 - v1) / (w2 - w1)
        return {"state": state, "speed": self.speed or "max", "rate": rate,
                "vtime": self.last_vtime,
                "wall": time.monotonic() - self.launch_wall,
                "error": self.error, "run": self.runs,
                "workdir": str(self.sim.workdir) if self.sim else None}

    def serial_send(self, line: str):
        if not isinstance(line, str) or len(line) > 200 or "\r" in line:
            raise ApiError("a line is at most 200 characters")
        with self.lock:
            if not self.sim:
                raise ApiError("QEMU is not running", HTTPStatus.CONFLICT)
            self.sim.send(line)

    def serial_since(self, offset: int) -> dict:
        with self.lock:
            text = self.sim.output if self.sim else ""
        return {"offset": len(text), "text": text[max(0, offset):]}

    def info(self) -> dict:
        with self.lock:
            return {
                "features": self.features,
                "config": dataclasses.asdict(self.config),
                "eeprom": self.eeprom_mode,
                "board": self.board_args,
                "descriptions": self.descriptions,
                "status": self.run_status(),
                "qemu": str(self.sim.qemu) if self.sim else None,
                "firmware": str(self.sim.firmware) if self.sim else None,
            }

    # ------------------------------------------------------------------
    # the polling and pacing loop

    def _snapshot_objects(self) -> dict:
        paths = list(WATCHED)
        battery_paths = [b["path"] for b in self.battery_objects]
        return self._get_objects(paths + battery_paths)

    def _pace(self, v: float, now: float):
        if self.user_paused:
            return
        if self.speed is None:
            if self.pacer_paused:
                self.qmp("cont")
                self.pacer_paused = False
            return
        target = self.v0 + self.speed * (now - self.w0)
        if v > target + PACE_SLACK:
            if not self.pacer_paused:
                self.qmp("stop")
                self.pacer_paused = True
        else:
            if self.pacer_paused:
                self.qmp("cont")
                self.pacer_paused = False
            if v < target - PACE_REBASE:
                self.v0, self.w0 = v, now   # cannot keep up: no backlog

    def _loop(self):
        last_snapshot = 0.0
        while not self._stop.is_set():
            events = []
            with self.lock:
                sim = self.sim
                if sim and self.status == "running":
                    if sim.proc.poll() is not None:
                        self.status = "stopped"
                        log = (sim.workdir / "qemu.stdout").read_text(
                            errors="replace")
                        self.error = f"QEMU exited: {log[-500:]}"
                        events.append(("status", self.run_status()))
                    else:
                        try:
                            now = time.monotonic()
                            v = self.vtime()
                            self.last_vtime = v
                            self._pace(v, now)
                            self.rate_window.append((now, v))
                            if now - last_snapshot >= SNAPSHOT_PERIOD:
                                last_snapshot = now
                                events += self._snapshot(v)
                        except (ApiError, OSError) as e:
                            self.status = "stopped"
                            self.error = str(e)
                            events.append(("status", self.run_status()))
            for event, data in events:
                self.hub.publish(event, data)
            time.sleep(TICK)

    def _snapshot(self, v: float) -> list:
        if self.features.get("battery_model") == "qom" and \
                time.monotonic() - self.battery_scan > 2:
            self._scan_batteries()
        objects = self._snapshot_objects()
        board = objects.get(BOARD, {})
        sample = {"time": board.get("time", v)}
        sample.update({k: board.get(k) for k in HISTORY_KEYS})
        batteries = self.batteries(objects)
        for b in batteries["batteries"]:
            if b["inserted"] and "temperature" in b["properties"]:
                sample["battery-temperature"] = b["properties"]["temperature"]
        if not self.history or sample["time"] != self.history[-1]["time"]:
            self.history.append(sample)
        self.latest = {"status": self.run_status(), "objects": objects,
                       "batteries": batteries}
        events = [("state", self.latest)]
        text = self.sim.output
        if len(text) > self.serial_offset:
            events.append(("serial", {"offset": self.serial_offset,
                                      "text": text[self.serial_offset:]}))
            self.serial_offset = len(text)
        return events


class Handler(BaseHTTPRequestHandler):
    server_version = "li-charger-dashboard"
    engine: Engine
    allowed_hosts: set[str] | None

    STATIC_FILES = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/index.html": ("index.html", "text/html; charset=utf-8"),
        "/app.js": ("app.js", "text/javascript; charset=utf-8"),
        "/style.css": ("style.css", "text/css; charset=utf-8"),
    }

    def log_message(self, fmt, *args):
        if self.server.verbose:
            super().log_message(fmt, *args)

    # -- helpers ---------------------------------------------------------

    def _headers(self, status: int, ctype: str, length: int | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _json(self, data, status: int = HTTPStatus.OK):
        body = json.dumps(data).encode()
        self._headers(status, "application/json", len(body))
        self.wfile.write(body)

    def _error(self, status: int, message: str):
        self._json({"error": message}, status)

    def _host_ok(self) -> bool:
        if self.allowed_hosts is None:
            return True
        return self.headers.get("Host", "") in self.allowed_hosts

    def _body(self) -> dict:
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip()
        if ctype != "application/json":
            # Browsers send cross-origin JSON only after a CORS preflight,
            # which this server never grants
            raise ApiError("Content-Type must be application/json",
                           HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        length = int(self.headers.get("Content-Length") or 0)
        if length > 65536:
            raise ApiError("request too large",
                           HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as e:
            raise ApiError(f"bad JSON: {e}")
        if not isinstance(data, dict):
            raise ApiError("expected a JSON object")
        return data

    # -- routes ----------------------------------------------------------

    def do_GET(self):
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "unexpected Host header")
        url = urlparse(self.path)
        query = parse_qs(url.query)
        eng = self.engine
        try:
            if url.path in self.STATIC_FILES:
                name, ctype = self.STATIC_FILES[url.path]
                body = (STATIC / name).read_bytes()
                self._headers(HTTPStatus.OK, ctype, len(body))
                self.wfile.write(body)
            elif url.path == "/api/info":
                self._json(eng.info())
            elif url.path == "/api/state":
                with eng.lock:
                    self._json(eng.latest)
            elif url.path == "/api/history":
                since = float(query.get("since", ["-1"])[0])
                with eng.lock:
                    samples = [s for s in eng.history if s["time"] > since]
                self._json({"keys": ["time", *HISTORY_KEYS],
                            "samples": samples})
            elif url.path == "/api/serial":
                self._json(eng.serial_since(int(query.get("since",
                                                          ["0"])[0])))
            elif url.path == "/api/batteries":
                with eng.lock:
                    self._json(eng.batteries())
            elif url.path == "/api/stream":
                self._stream()
            else:
                self._error(HTTPStatus.NOT_FOUND, "not found")
        except ApiError as e:
            self._error(e.status, str(e))
        except ValueError as e:
            self._error(HTTPStatus.BAD_REQUEST, str(e))

    def do_POST(self):
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "unexpected Host header")
        eng = self.engine
        try:
            req = self._body()
            path = urlparse(self.path).path
            if path == "/api/set":
                eng.set_property(req.get("path", BOARD), req.get("property"),
                                 req.get("value"))
                self._json({"ok": True})
            elif path == "/api/control":
                eng.control(req)
                self._json({"ok": True, "status": eng.run_status()})
            elif path == "/api/serial":
                eng.serial_send(req.get("line", ""))
                self._json({"ok": True})
            elif path == "/api/batteries":
                self._json(eng.battery_action(req))
            else:
                self._error(HTTPStatus.NOT_FOUND, "not found")
        except ApiError as e:
            self._error(e.status, str(e))
        except (TypeError, ValueError) as e:
            self._error(HTTPStatus.BAD_REQUEST, str(e))

    def _stream(self):
        eng = self.engine
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = eng.hub.subscribe()
        try:
            with eng.lock:
                hello = [("status", eng.run_status()),
                         ("serial", eng.serial_since(0) | {"offset": 0})]
                if eng.latest:
                    hello.append(("state", eng.latest))
            for event, data in hello:
                self.wfile.write(f"event: {event}\ndata: "
                                 f"{json.dumps(data)}\n\n".encode())
            self.wfile.flush()
            while not self.server.closing:
                try:
                    msg = q.get(timeout=5)
                except queue.Empty:
                    msg = b": keep-alive\n\n"
                self.wfile.write(msg)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            eng.hub.unsubscribe(q)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    closing = False
    verbose = False


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--host", default="127.0.0.1",
                    help="address to bind (default 127.0.0.1; anything else "
                         "exposes full control of the emulation)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--speed", default="1",
                    help="virtual seconds per wall second, or 'max'")
    ap.add_argument("--cells", type=int, default=1,
                    help="cells in series (EEPROM config and battery)")
    ap.add_argument("--noise", type=int, default=1,
                    help="ADC noise, LSB peak (avr-adc.noise-lsb)")
    ap.add_argument("--history", type=int, default=36000,
                    help="samples kept for the charts (10 per second)")
    ap.add_argument("--firmware", type=Path, default=None)
    ap.add_argument("--qemu", type=Path, default=None)
    ap.add_argument("--workdir", default=None,
                    help="directory for the QEMU runs (default: a temporary "
                         "directory with a short path, for the sockets)")
    ap.add_argument("--keep", action="store_true",
                    help="keep the temporary run directory on exit")
    ap.add_argument("--verbose", action="store_true",
                    help="log every HTTP request")
    args = ap.parse_args(argv)
    args.speed = None if args.speed == "max" else float(args.speed)

    # Stop QEMU on Ctrl-C, kill and hang-up alike (a background job's SIGINT
    # may arrive ignored), so no emulator outlives the server
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)

    engine = Engine(args)
    server = None
    try:
        engine.start()
        server = Server((args.host, args.port), Handler)
        _serve(server, engine, args)
    except KeyboardInterrupt:
        pass
    finally:
        if server:
            server.closing = True
            server.server_close()
        engine.shutdown()


def _serve(server: Server, engine: Engine, args):
    server.verbose = args.verbose
    Handler.engine = engine
    port = server.server_address[1]
    if _loopback(args.host):
        names = ("127.0.0.1", "localhost", "[::1]")
        Handler.allowed_hosts = {f"{n}:{port}" for n in names}
    else:
        Handler.allowed_hosts = None
        print(f"WARNING: listening on {args.host}: anyone who can reach this "
              f"port controls the emulation", file=sys.stderr)
    shown = args.host if ":" not in args.host else f"[{args.host}]"
    print(f"li-charger dashboard on http://{shown}:{port}/  "
          f"(QEMU run directory {engine.workroot})", flush=True)
    server.serve_forever(poll_interval=0.25)


if __name__ == "__main__":
    main()
