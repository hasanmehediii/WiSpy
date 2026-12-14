"""WiSpy local dashboard server."""

import argparse
import hashlib
import importlib.util
import json
import math
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from capture import ACTIVITIES, BAUD, CSI_BYTES, Packet, Recorder, decode, open_serial, ports, serial_lines


APP = Path(__file__).resolve().parent
STATIC = APP / "static"
FIRMWARE = APP / "firmware" / "release"
ROLES = ("transmitter", "receiver")
ASSETS = {"/": ("index.html", "text/html"), "/styles.css": ("styles.css", "text/css"),
          "/dashboard.js": ("dashboard.js", "text/javascript")}
CAPTURE_LINK = re.compile(r"/captures/(session_\d{8}_\d{6}_[a-f0-9]{8}\.(?:csv|json))")
MODEL_LINK = re.compile(r"/models/(run_\d{8}_\d{6}_[a-f0-9]{8})/(activity_(?:metrics\.json|predictions\.csv|model\.joblib))")


def flash_command(port, role):
    if importlib.util.find_spec("esptool") is None:
        raise ValueError("Install the dashboard requirements to make esptool available.")
    base = FIRMWARE / role
    manifest_path = base / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"The {role} image is missing. Build firmware using the instructions in app/README.md.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest["chip"] != "esp32" or manifest["role"] != role:
        raise ValueError("The firmware manifest does not match the selected role.")
    command = [sys.executable, "-m", "esptool", "--chip", "esp32", "--port", port, "--baud", "460800",
               "write-flash", "--flash-mode", manifest["flash_mode"], "--flash-freq", manifest["flash_freq"],
               "--flash-size", "detect"]
    for segment in manifest["segments"]:
        path = base / segment["file"]
        if path.parent != base or not path.is_file():
            raise ValueError("A firmware segment is missing.")
        with path.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        if sha != segment["sha256"]:
            raise ValueError(f"Firmware checksum failed for {path.name}.")
        command.extend((segment["offset"], str(path)))
    return command


def new_run():
    return datetime.now(timezone.utc).strftime("run_%Y%m%d_%H%M%S_") + uuid4().hex[:8]


class Dashboard:
    def __init__(self, workspace, demo=False):
        self.demo = demo
        self.workspace = workspace / "demo" if demo else workspace
        self.captures_dir = self.workspace / "captures"
        self.models_dir = self.workspace / "models"
        self.lock = threading.RLock()
        self.port = None
        self.watcher = None
        self.stop = None
        self.identity = None
        self.hello = None
        self.last_packet = None
        self.recording = None
        self.signal = deque(maxlen=320)
        self.total = 0
        self.bad = 0
        self.missing = 0
        self.last_at = None
        self.started = None
        self.events = deque(maxlen=35)
        self.assignments = {}
        self.flash = None
        self.training = None
        self.active_model = None
        self.predictor = None
        self.prediction = None
        self.model_result = None
        self.devices = []
        self.last_scan = 0
        self.note("Dashboard ready")

    def note(self, message):
        self.events.appendleft({"time": datetime.now().strftime("%H:%M:%S"), "message": message})

    def scan(self):
        now = time.monotonic()
        if now - self.last_scan >= 1:
            self.devices = ([{"port": "DEMO", "description": "Simulated ESP32 receiver", "identity": "demo", "usb": False}]
                            if self.demo else ports())
            self.last_scan = now
        return self.devices

    def get_device(self, port):
        target = next((device for device in self.scan() if device["port"] == port), None)
        if target is None:
            raise ValueError("The selected serial port is unavailable. Reconnect the device and try again.")
        return target

    def connect(self, port):
        if self.port or (self.watcher and self.watcher.is_alive()):
            raise ValueError("Disconnect the current serial monitor first.")
        target = self.get_device(port)
        if self.flash and self.flash["status"] == "running" and self.flash["port"] == port:
            raise ValueError("Wait for the firmware upload to finish before opening this port.")
        connection = None if self.demo else open_serial(port)
        self.port = port
        self.identity = target["identity"]
        self.stop = threading.Event()
        self.hello = self.last_packet = self.last_at = None
        self.started = time.monotonic()
        self.signal.clear()
        self.total = self.bad = self.missing = 0
        self.prediction = None
        if self.predictor:
            self.predictor.reset()
        self.watcher = threading.Thread(target=self.read, args=(connection, self.stop, port), daemon=True)
        self.watcher.start()
        self.note(f"Opened {port} at {BAUD} baud")

    def snapshots(self, stop):
        rng = random.Random(42)
        start = time.monotonic()
        seq = 0
        yield {"role": "receiver", "mac": "02:00:00:00:00:01", "linked": True, "channel": 6, "version": 1}
        while not stop.wait(0.04):
            seq += 1
            elapsed = time.monotonic() - start
            with self.lock:
                label = self.recording.label if self.recording else "walking"
            scale = {"standing": 1, "sitting": 2, "empty": 0.4, "walking": 9,
                     "hand_movement": 5, "sudden_fall": 17}.get(label, 2)
            signal = int(-52 + 4 * math.sin(elapsed * 1.7) + rng.gauss(0, 1.1) + scale / 3)
            iq = tuple(round(28 * math.sin(index / 13) + scale * math.sin(elapsed * 9 + index / 20)
                             + rng.gauss(0, 1)) for index in range(128))
            micros = int(elapsed * 1_000_000)
            yield Packet("02:00:00:00:00:01", "02:00:00:00:00:02", seq, micros,
                         micros % (2**32), signal, 6, False, iq)

    def from_serial(self, connection, stop):
        for line in serial_lines(connection, stop):
            try:
                message = decode(line)
            except ValueError:
                with self.lock:
                    self.bad += 1
                continue
            if message is not None:
                yield message

    def read(self, connection, stop, port):
        reason = "Disconnected"
        try:
            source = self.snapshots(stop) if self.demo else self.from_serial(connection, stop)
            for message in source:
                with self.lock:
                    if stop.is_set():
                        break
                    if isinstance(message, Packet):
                        self.on_packet(message)
                    else:
                        self.hello = message
        except Exception as error:
            reason = f"{port}: {error}"
        finally:
            if connection is not None:
                connection.close()
            with self.lock:
                try:
                    if self.recording:
                        self.finish_recording(reason)
                except OSError as error:
                    self.note(f"Could not finalize the capture: {error}")
                self.port = self.identity = self.hello = None
                self.note(reason)

    def on_packet(self, packet):
        now = time.monotonic()
        previous = self.last_packet
        if previous is not None:
            same_link = (previous.receiver, previous.peer, previous.channel) == (packet.receiver, packet.peer, packet.channel)
            rebooted = same_link and packet.device_us < previous.device_us
            if same_link and not rebooted:
                gap = (packet.seq - previous.seq) % (2**32)
                if 0 < gap < 2**31:
                    self.missing += gap - 1
            elif self.recording:
                self.finish_recording("Receiver restarted" if rebooted else "Radio link changed")
            if not same_link or rebooted:
                self.prediction = None
                if self.predictor:
                    self.predictor.reset()
        self.last_at, self.last_packet = now, packet
        self.total += 1
        self.signal.append((now, packet.rssi))
        if self.recording:
            self.recording.write(packet)
        if self.predictor:
            result = self.predictor.push(packet, now)
            if result:
                result["at"] = now
                self.prediction = result

    def start_recording(self, data):
        if self.recording:
            raise ValueError("Stop the current recording first.")
        if not self.port or not self.last_at or time.monotonic() - self.last_at > 3:
            raise ValueError("Connect a receiver and wait for live CSI packets before recording.")
        self.recording = Recorder(self.captures_dir, subject=data.get("subject"), room=data.get("room"),
                                  notes=data.get("notes", ""), source="simulated" if self.demo else "esp32")
        self.note(f"Recording {self.recording.session}")

    def finish_recording(self, reason="stopped by operator"):
        if not self.recording:
            raise ValueError("No capture is running.")
        recorder, self.recording = self.recording, None
        manifest = recorder.close(reason)
        self.note(f"Saved {manifest['packets']} packets · {reason}")
        return manifest

    def begin_flash(self, port, role):
        if self.demo:
            raise ValueError("Firmware uploads are available in hardware mode.")
        target = self.get_device(port)
        if role not in ROLES:
            raise ValueError("Choose transmitter or receiver firmware.")
        if self.port == port:
            raise ValueError("Disconnect this port in WiSpy before flashing it.")
        if self.flash and self.flash["status"] == "running":
            raise ValueError("A firmware upload is already running.")
        command = flash_command(port, role)
        self.flash = {"port": port, "role": role, "status": "running", "log": [], "error": None}
        self.note(f"Flashing {role} firmware to {port}")
        threading.Thread(target=self.flash_worker, args=(command, target), daemon=True).start()

    def flash_worker(self, command, target):
        try:
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8", errors="replace") as process:
                for line in process.stdout:
                    with self.lock:
                        self.flash["log"] = [*self.flash["log"][-79:], line.rstrip()]
                if process.wait() != 0:
                    raise ValueError("Upload failed. Check the flash log, the chip type, and any other programs using the port.")
            with self.lock:
                self.assignments[target["identity"]] = self.flash["role"]
                self.flash["status"] = "complete"
                self.note(f"Flashed {self.flash['role']} firmware to {self.flash['port']}")
        except Exception as error:
            with self.lock:
                self.flash["status"] = "failed"
                self.flash["error"] = str(error)
                self.note(str(error))

    def begin_training(self, data):
        if self.training and self.training["status"] == "running":
            raise ValueError("Training is already running.")
        if self.recording:
            raise ValueError("Stop the active capture before training.")
        paths = sorted(self.captures_dir.glob("*.csv"))
        if len(paths) < 2:
            raise ValueError("Save at least two independent labeled capture sessions before training.")
        group = data.get("group", "subject")
        if group not in ("subject", "session"):
            raise ValueError("Choose subject or session holdout.")
        holdout = data.get("holdout", "")
        if not isinstance(holdout, str) or len(holdout) > 80:
            raise ValueError("Enter a valid holdout group.")
        duration = data.get("window_seconds", 3)
        if type(duration) not in (int, float) or not 1 <= duration <= 10:
            raise ValueError("Choose a window duration from 1 to 10 seconds.")
        identifier = new_run()
        self.training = {"status": "running", "run": identifier, "error": None}
        self.note("Training activity classifier")
        threading.Thread(target=self.train_worker, args=(paths, identifier, group, holdout.strip(), duration), daemon=True).start()

    def train_worker(self, paths, identifier, group, holdout, duration):
        try:
            from train_activity import train

            result = train(paths, self.models_dir / identifier, group_by=group,
                           test_group=holdout or None, duration=duration, allow_demo=self.demo)
            with self.lock:
                self.training["status"] = "complete"
                self.model_result = {"run": identifier, **result}
                self.note(f"Evaluated {result['algorithm']} on {result['test_windows']} held-out windows")
        except Exception as error:
            with self.lock:
                self.training.update(status="failed", error=str(error))
                self.note(f"Training failed: {error}")

    def use_model(self, enabled):
        if not enabled:
            self.active_model = self.predictor = self.prediction = None
            return
        from train_activity import LivePredictor

        result = self.latest_model()
        if result is None:
            raise ValueError("Train an activity model first.")
        predictor = LivePredictor(self.models_dir / result["run"] / "activity_model.joblib")
        expected = "simulated" if self.demo else "esp32"
        if predictor.bundle["source"] != expected:
            raise ValueError("This model was trained on a different capture source.")
        if predictor.bundle["csi_bytes"] != CSI_BYTES:
            raise ValueError("This model uses a different CSI packet width. Train on captures from this firmware.")
        self.predictor = predictor
        self.active_model = result["run"]
        self.prediction = None
        self.note("Live activity prediction enabled")

    def latest_model(self):
        if self.model_result is None:
            candidates = sorted(self.models_dir.glob("run_*/activity_metrics.json"), reverse=True)
            if candidates:
                path = candidates[0]
                self.model_result = {"run": path.parent.name, **json.loads(path.read_text(encoding="utf-8"))}
        return self.model_result

    def recent_captures(self):
        captures = []
        for path in sorted(self.captures_dir.glob("session_*.json"), reverse=True)[:20]:
            if path.with_suffix(".csv").is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                captures.append({key: data[key] for key in ("session", "room", "subject", "packets", "labels", "started_utc")})
        return captures

    def state(self):
        now = time.monotonic()
        with self.lock:
            devices = [{**device, "role": self.assignments.get(device["identity"])} for device in self.scan()]
            rate = sum(now - point[0] < 3 for point in self.signal) / min(3, max(0.25, now - (self.started or now)))
            packet_age = now - self.last_at if self.last_at is not None else None
            recent = self.last_packet if self.port is not None and packet_age is not None and packet_age < 3 else None
            predictor = self.prediction
            if predictor and now - predictor["at"] > 8:
                predictor = None
            return {
                "demo": self.demo, "ports": devices, "port": self.port, "hello": self.hello,
                "firmware": {role: (FIRMWARE / role / "manifest.json").is_file() for role in ROLES},
                "flash": dict(self.flash) if self.flash else None, "labels": ACTIVITIES,
                "telemetry": {"rssi": recent.rssi if recent else None, "rate": round(rate, 1) if recent else 0,
                              "total": self.total, "missing": self.missing, "invalid": self.bad,
                              "channel": recent.channel if recent else None, "peer": recent.peer if recent else None,
                              "receiver": recent.receiver if recent else None,
                              "signal": [[round(t - now, 3), value] for t, value in self.signal if now - t <= 12]},
                "recording": self.recording.status() if self.recording else None,
                "captures": self.recent_captures(), "training": dict(self.training) if self.training else None,
                "activity_model": self.latest_model(), "active_model": self.active_model,
                "prediction": predictor, "events": list(self.events),
            }

    def shutdown(self):
        with self.lock:
            if self.stop:
                self.stop.set()
        if self.watcher:
            self.watcher.join(3)


class Handler(BaseHTTPRequestHandler):
    def headers_for(self, size, kind, status=200, name=None):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        if name:
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.end_headers()

    def send_bytes(self, data, kind, status=200):
        self.headers_for(len(data), kind, status)
        self.wfile.write(data)

    def response(self, value, status=200):
        self.send_bytes(json.dumps(value, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", status)

    def local(self):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        return host in hosts and (origin is None or origin == f"http://{host}")

    def do_GET(self):
        if not self.local():
            return self.response({"error": "Open WiSpy from its local address."}, 403)
        app = self.server.dashboard
        path = urlsplit(self.path).path
        try:
            if path == "/api/state":
                return self.response(app.state())
            if path in ASSETS:
                name, kind = ASSETS[path]
                return self.send_bytes((STATIC / name).read_bytes(), f"{kind}; charset=utf-8")
            capture = CAPTURE_LINK.fullmatch(path)
            model = MODEL_LINK.fullmatch(path)
            if capture:
                file = app.captures_dir / capture.group(1)
            elif model:
                file = app.models_dir / model.group(1) / model.group(2)
            else:
                return self.response({"error": "File unavailable."}, 404)
            kind = {".csv": "text/csv", ".json": "application/json"}.get(file.suffix, "application/octet-stream")
            with file.open("rb") as stream:
                self.headers_for(file.stat().st_size, kind, name=file.name)
                shutil.copyfileobj(stream, self.wfile)
            return
        except (BrokenPipeError, ConnectionResetError):
            return
        except FileNotFoundError:
            return self.response({"error": "File unavailable."}, 404)
        except (OSError, ValueError) as error:
            return self.response({"error": str(error)}, 500)

    def do_POST(self):
        if not self.local():
            return self.response({"error": "Open WiSpy from its local address."}, 403)
        if self.headers.get_content_type() != "application/json":
            return self.response({"error": "Expected an application/json request."}, 415)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                return self.response({"error": "Invalid request size."}, 400)
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object.")
            app = self.server.dashboard
            with app.lock:
                match urlsplit(self.path).path:
                    case "/api/connect":
                        app.connect(payload.get("port"))
                    case "/api/disconnect":
                        if app.port and app.stop:
                            app.stop.set()
                    case "/api/flash":
                        if payload.get("confirm") is not True:
                            raise ValueError("Confirm that the selected board can be reflashed.")
                        app.begin_flash(payload.get("port"), payload.get("role"))
                    case "/api/capture/start":
                        app.start_recording(payload)
                    case "/api/capture/label":
                        if not app.recording:
                            raise ValueError("Start a recording before marking an activity.")
                        label = payload.get("label")
                        app.recording.mark(label)
                        app.note(f"Marked {ACTIVITIES[label]}")
                    case "/api/capture/stop":
                        app.finish_recording()
                    case "/api/train":
                        app.begin_training(payload)
                    case "/api/model":
                        app.use_model(payload.get("enabled") is True)
                    case _:
                        return self.response({"error": "Unknown action."}, 404)
            return self.response({"ok": True})
        except (OSError, ValueError, ImportError, KeyError) as error:
            return self.response({"error": str(error)}, 400)

    def log_message(self, format, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Local HTTP port")
    parser.add_argument("--demo", action="store_true", help="Use isolated simulated data")
    parser.add_argument("--workspace", type=Path, default=APP / "workspace")
    args = parser.parse_args()
    dashboard = Dashboard(args.workspace.resolve(), demo=args.demo)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.dashboard = dashboard
        print(f"WiSpy {'demo' if args.demo else 'dashboard'} at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            dashboard.shutdown()


if __name__ == "__main__":
    main()
