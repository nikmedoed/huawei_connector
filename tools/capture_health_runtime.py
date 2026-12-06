"""Record Frida weight observations as JSONL in a separately prepared Android lab."""

import argparse
import json
import threading
from contextlib import suppress
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument("--device", help="Exact ID from frida-ls-devices")
    transport.add_argument("--remote", help="Local forwarded server, e.g. 127.0.0.1:27043")
    parser.add_argument("--pid", required=True, type=int, help="Running Huawei Health UI process PID")
    parser.add_argument("--output", required=True, type=Path, help="New local JSONL file")
    args = parser.parse_args()
    try:
        import frida
    except ImportError as error:
        raise SystemExit("Run with the Python environment of uv tool install frida-tools") from error

    script_path = Path(__file__).parent / "frida" / "capture_weight.js"
    # Frida 17 moved Java support out of the bare Script runtime.
    java_bridge = files("frida_tools").joinpath("bridges/java.js").read_text(encoding="utf-8")
    source = java_bridge + "\nglobalThis.Java = bridge;\n" + script_path.read_text(encoding="utf-8")
    device = (frida.get_device_manager().add_remote_device(args.remote) if args.remote
              else frida.get_device(args.device, timeout=5))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    stopped = threading.Event()
    # Exclusive creation prevents overwriting a previous capture.
    with args.output.open("x", encoding="utf-8") as output:
        session = device.attach(args.pid)
        try:
            script = session.create_script(source)

            def on_message(message, _data):
                payload = message.get("payload") if message.get("type") == "send" else {
                    "event": "frida_error", "details": message,
                }
                event = {"observed_at": datetime.now(UTC).isoformat(), "payload": payload}
                with lock:
                    output.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
                    output.flush()
                # Personal measurements stay in the local file, not the console.
                print(payload.get("event", "message"), flush=True)
                if message.get("type") == "error":
                    stopped.set()

            script.on("message", on_message)
            session.on("detached", lambda *_args: stopped.set())
            script.load()
            print("Attached. Open the weight history in the lab app; Ctrl+C stops capture.")
            with suppress(KeyboardInterrupt):
                stopped.wait()
        finally:
            with suppress(frida.InvalidOperationError):
                session.detach()


if __name__ == "__main__":
    main()
