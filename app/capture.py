"""Serial protocol and packet-level recording shared by the dashboard and CLI."""

import csv
import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import serial
from serial.tools import list_ports


BAUD = 460800
VERSION = 1
CSI_BYTES = 128
WIRE_PREFIX = b"WISPY "
MAX_LINE = 2048
ACTIVITIES = {
    "empty": "Empty room",
    "walking": "Walking",
    "standing": "Standing",
    "sitting": "Sitting",
    "hand_movement": "Hand movement",
    "sudden_fall": "Sudden fall",
    "unlabeled": "Unlabeled / transition",
}
FIELDS = [
    "pc_time", "session_id", "receiver_id", "interval_id", "label", "rssi", "channel",
    "local_timestamp", "csi_data", "host_elapsed_s", "device_us", "packet_seq", "tx_mac",
    "first_word_invalid", "subject_id", "room_id", "source",
]
MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", re.IGNORECASE)
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,40}")


@dataclass(frozen=True)
class Packet:
    receiver: str
    peer: str
    seq: int
    device_us: int
    timestamp: int
    rssi: int
    channel: int
    first_word_invalid: bool
    iq: tuple[int, ...]


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def ports():
    return [
        {"port": port.device, "description": port.description, "usb": port.vid is not None,
         "identity": f"{port.vid}:{port.pid}:{port.serial_number or port.location or port.device}"}
        for port in sorted(list_ports.comports())
    ]


def open_serial(port):
    connection = serial.Serial(baudrate=BAUD, timeout=0.25, port=None)
    connection.dtr = False
    connection.rts = False
    connection.port = port
    connection.open()
    return connection


def serial_lines(connection, stop):
    buffer = bytearray()
    discard = False
    while not stop.is_set():
        if not connection.is_open:
            raise ConnectionError("Serial port closed")
        chunk = connection.read(min(connection.in_waiting or 1, 4096))
        for part_index, part in enumerate(chunk.split(b"\n")):
            if part_index:
                if buffer and not discard:
                    yield bytes(buffer).rstrip(b"\r")
                buffer.clear()
                discard = False
            if not discard:
                if len(buffer) + len(part) > MAX_LINE:
                    buffer.clear()
                    discard = True
                else:
                    buffer.extend(part)


def decode(line):
    """Return a verified packet or handshake, or None for unrelated boot logs."""
    if not line.startswith(WIRE_PREFIX):
        return None
    try:
        payload = json.loads(line[len(WIRE_PREFIX):])
    except (UnicodeError, ValueError, RecursionError) as error:
        raise ValueError("Invalid firmware JSON") from error
    if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != VERSION:
        raise ValueError("Unsupported WiSpy serial protocol version")

    def integer(field, minimum, maximum):
        value = payload.get(field)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"Invalid {field} in serial message")
        return value

    def address(field):
        value = payload.get(field)
        if not isinstance(value, str) or not MAC.fullmatch(value):
            raise ValueError(f"Invalid {field} address in serial message")
        return value.lower()

    if payload.get("type") == "hello":
        role = payload.get("role")
        if role not in ("receiver", "transmitter") or type(payload.get("linked")) is not bool:
            raise ValueError("Invalid firmware handshake")
        return {"role": role, "mac": address("mac"), "linked": payload["linked"],
                "channel": integer("channel", 1, 14), "version": VERSION}
    iq = payload.get("iq")
    if (payload.get("type") != "csi" or not isinstance(iq, list) or len(iq) != CSI_BYTES
            or any(type(value) is not int or not -128 <= value <= 127 for value in iq)
            or type(payload.get("first_word_invalid")) is not bool):
        raise ValueError("Invalid CSI packet")
    return Packet(
        address("receiver"), address("peer"), integer("seq", 0, 2**32 - 1),
        integer("device_us", 0, 2**64 - 1), integer("timestamp", 0, 2**32 - 1),
        integer("rssi", -128, 0), integer("channel", 1, 14),
        payload["first_word_invalid"], tuple(iq),
    )


class Recorder:
    """One capture. The caller synchronizes label, packet and close operations."""

    def __init__(self, directory, *, subject, room, notes="", label="unlabeled", source="esp32"):
        if not isinstance(subject, str) or not IDENTIFIER.fullmatch(subject):
            raise ValueError("Enter a participant code of 1–40 letters, digits, dashes or underscores.")
        if not isinstance(room, str) or not IDENTIFIER.fullmatch(room):
            raise ValueError("Enter a room code of 1–40 letters, digits, dashes or underscores.")
        if not isinstance(notes, str) or len(notes) > 500:
            raise ValueError("Use at most 500 characters for the session notes.")
        if not isinstance(label, str) or label not in ACTIVITIES:
            raise ValueError("Choose a valid activity.")
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.session = datetime.now(timezone.utc).strftime("session_%Y%m%d_%H%M%S_") + uuid4().hex[:8]
        self.path = directory / f"{self.session}.csv"
        self.partial = self.path.with_suffix(".csv.part")
        self.subject, self.room, self.notes, self.source = subject, room, notes, source
        self.started = timestamp()
        self.clock = time.monotonic()
        self.counts = {label: 0 for label in ACTIVITIES}
        self.intervals = []
        self.link = None
        self.stream = self.partial.open("x", encoding="utf-8", newline="")
        self.writer = csv.DictWriter(self.stream, fieldnames=FIELDS)
        self.writer.writeheader()
        self.mark(label)

    def mark(self, label):
        if not isinstance(label, str) or label not in ACTIVITIES:
            raise ValueError("Choose a valid activity.")
        self.label = label
        self.intervals.append({"interval_id": len(self.intervals), "label": label,
                               "elapsed_s": round(time.monotonic() - self.clock, 6),
                               "pc_time": timestamp()})
        self.stream.flush()

    def write(self, packet):
        link = (packet.receiver, packet.peer, packet.channel)
        if self.link is not None and self.link != link:
            raise ValueError("The radio link changed during capture. Start a new session for the new link.")
        self.link = link
        self.writer.writerow({
            "pc_time": timestamp(), "session_id": self.session, "receiver_id": packet.receiver,
            "interval_id": len(self.intervals) - 1, "label": self.label, "rssi": packet.rssi,
            "channel": packet.channel, "local_timestamp": packet.timestamp,
            "csi_data": json.dumps(packet.iq, separators=(",", ":")),
            "host_elapsed_s": f"{time.monotonic() - self.clock:.6f}", "device_us": packet.device_us,
            "packet_seq": packet.seq, "tx_mac": packet.peer, "first_word_invalid": int(packet.first_word_invalid),
            "subject_id": self.subject, "room_id": self.room, "source": self.source,
        })
        self.counts[self.label] += 1
        if sum(self.counts.values()) % 50 == 0:
            self.stream.flush()

    def status(self):
        return {"session": self.session, "subject": self.subject, "room": self.room,
                "label": self.label, "packets": sum(self.counts.values()), "labels": dict(self.counts),
                "elapsed_s": math.floor(time.monotonic() - self.clock)}

    def close(self, reason):
        self.stream.close()
        manifest = {**self.status(), "schema_version": VERSION, "started_utc": self.started,
                    "ended_utc": timestamp(), "reason": reason, "intervals": self.intervals,
                    "source": self.source, "notes": self.notes, "link": self.link}
        manifest_path = self.path.with_suffix(".json")
        temp = manifest_path.with_suffix(".json.part")
        temp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        self.partial.replace(self.path)
        temp.replace(manifest_path)
        return manifest
