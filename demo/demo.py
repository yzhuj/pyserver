"""Run the PyServer signal monitor."""
import argparse
import errno
from itertools import count
import struct
import math
import sys
import threading
import time
from pathlib import Path
from PyServer import App

app = App(Path(__file__).parent / "web")
lock = threading.Lock()
settings = dict(shape="Sine", frequency=2, amplitude=3, running=True)


@app.api(queue="controls")
def configure(**changes):
    with lock:
        for key, value in changes.items():
            if key == "shape" and value in ("Sine", "Triangle", "Square"):
                continue
            if key == "running" and isinstance(value, bool):
                continue
            if key in ("frequency", "amplitude") and type(value) in (int, float):
                if 0.5 <= value <= (8 if key == "frequency" else 5):
                    continue
            raise ValueError("Invalid signal setting")
        settings.update(changes)
        app.publish("settings", settings)
        for key, value in changes.items():
            app.emit("activity", {"setting": key, "value": value})
        return settings.copy()


capture_ids = count(1)


@app.api(queue="recorder")
def capture():
    """Simulate a slow recording without holding the acquisition lock."""
    number = next(capture_ids)
    app.emit("capture", {"number": number, "phase": "started"})
    time.sleep(1)
    app.emit("capture", {"number": number, "phase": "finished"})
    return number


def acquire():
    phase = 0
    while True:
        with lock:
            if settings["running"]:
                samples = []
                for _ in range(20):
                    phase = (phase + settings["frequency"] / 200) % 1
                    wave = {"Sine": math.sin(2 * math.pi * phase),
                            "Triangle": 1 - 4 * abs(phase - 0.5),
                            "Square": 1 if phase < 0.5 else -1}
                    samples.append(round(settings["amplitude"] * wave[settings["shape"]], 3))
                app.publish("signal", struct.pack("<20f", *samples))
        time.sleep(0.1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ip", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    ports = parser.add_mutually_exclusive_group()
    ports.add_argument("port", nargs="?", type=int, help="Optional positional port")
    ports.add_argument("--port", dest="named_port", type=int,
                       help="Port (default: 8000, use 0 for a free port)")
    args = parser.parse_args()
    requested = args.named_port if args.named_port is not None else args.port
    port = 8000 if requested is None else requested
    configure()
    threading.Thread(target=acquire, daemon=True).start()
    try:
        app.run(port, ip=args.ip)
    except ValueError as exc:
        parser.error(str(exc))
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            sys.exit(f"Cannot listen on {args.ip} port {port}: {exc}")
        if requested is not None:
            sys.exit(f"Port {port} is in use. Use --port 0 for a free port.")
        print(f"Port {port} is in use. Starting on a free port instead.")
        app.run(0, ip=args.ip)
