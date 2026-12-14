"""Record ESP32 CSI to CSV from the command line."""

import argparse
import queue
import threading
from pathlib import Path

from capture import ACTIVITIES, Packet, Recorder, decode, open_serial, ports, serial_lines


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list-ports", action="store_true")
    parser.add_argument("--port", help="Receiver serial port, such as COM5")
    parser.add_argument("--subject", help="Pseudonymous participant code")
    parser.add_argument("--room", help="Room or layout code")
    parser.add_argument("--label", choices=ACTIVITIES, default="unlabeled")
    parser.add_argument("--notes", default="")
    parser.add_argument("--seconds", type=float, help="Timed recording. Omit for interactive labeling.")
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "workspace" / "captures")
    args = parser.parse_args()
    if args.list_ports:
        for device in ports():
            print(f"{device['port']:<16} {device['description']}")
        return
    if not (args.port and args.subject and args.room):
        parser.error("Specify --port, --subject and --room, or use --list-ports.")
    if args.seconds is not None and not (0 < args.seconds < float("inf")):
        parser.error("--seconds must be a finite positive number.")

    stop, ready = threading.Event(), threading.Event()
    lock = threading.Lock()
    failure = []
    recorder = None
    receiver = None
    last_device_us = None
    connection = open_serial(args.port)

    def read():
        nonlocal receiver, last_device_us
        try:
            for line in serial_lines(connection, stop):
                try:
                    message = decode(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and message["role"] == "transmitter":
                    raise ValueError("This port is running transmitter firmware. Connect the receiver instead.")
                if not isinstance(message, Packet):
                    continue
                with lock:
                    if receiver == message.receiver and last_device_us is not None and message.device_us < last_device_us:
                        raise ValueError("The receiver restarted during the session.")
                    receiver, last_device_us = message.receiver, message.device_us
                    ready.set()
                    if recorder is not None:
                        recorder.write(message)
        except Exception as error:
            if not stop.is_set():
                failure.append(str(error))
                print(f"Capture stopped: {error}")
        finally:
            stop.set()
            ready.set()

    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    reason = "completed"
    try:
        if not ready.wait(15) or stop.is_set():
            raise ValueError(failure[0] if failure else "No CSI packets arrived. Check the paired transmitter and receiver.")
        with lock:
            recorder = Recorder(args.out, subject=args.subject, room=args.room, notes=args.notes, label=args.label)
        print(f"Recording {recorder.session}")
        if args.seconds is not None:
            stop.wait(args.seconds)
        else:
            print("Enter an activity code to mark the next trial. Enter stop to finish.")
            print(", ".join(ACTIVITIES))
            commands = queue.Queue()

            def read_commands():
                while not stop.is_set():
                    try:
                        label = input("activity> ").strip().lower()
                    except EOFError:
                        label = "stop"
                    commands.put(label)
                    if label == "stop":
                        break

            threading.Thread(target=read_commands, daemon=True).start()
            while not stop.is_set():
                try:
                    label = commands.get(timeout=0.25)
                except queue.Empty:
                    continue
                if label == "stop":
                    break
                with lock:
                    if label in ACTIVITIES and not stop.is_set():
                        recorder.mark(label)
                    elif label:
                        print("Unknown activity. Use one of the listed codes.")
        if failure:
            reason = failure[0]
    except (KeyboardInterrupt, EOFError):
        reason = "stopped by operator"
    finally:
        stop.set()
        worker.join(2)
        connection.close()
        with lock:
            if recorder is not None:
                manifest = recorder.close(reason)
                print(f"Saved {manifest['packets']} packets to {recorder.path}")
    if failure:
        raise ValueError(failure[0])


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error
