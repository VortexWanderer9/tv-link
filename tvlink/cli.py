import argparse
import json
import sys

from .device import Device, DeviceError
from .storage import Storage


def _positive_repeat(value):
    try:
        repeat = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("repeat must be an integer") from exc
    if not 1 <= repeat <= 20:
        raise argparse.ArgumentTypeError("repeat must be between 1 and 20")
    return repeat


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tvlink", description="Control a TV through an Arduino IR blaster.")
    ap.add_argument("--port", help="serial port, e.g. COM3 or /dev/ttyUSB0 (auto-detected by default)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ports", help="list serial ports")
    p = sub.add_parser("list", help="list profiles and buttons"); p.add_argument("--json", action="store_true", help="output machine-readable JSON")
    p = sub.add_parser("profile", help="switch active profile"); p.add_argument("name")
    p = sub.add_parser("send", help="send a button"); p.add_argument("button"); p.add_argument("-r", "--repeat", type=_positive_repeat, default=1)
    p.add_argument("--profile", help="use this profile without changing the active profile")
    p = sub.add_parser("remove", help="remove a button code"); p.add_argument("button")
    p.add_argument("--profile", help="remove it from this profile (default: active profile)")
    sub.add_parser("status", help="check the Arduino connection and active profile")
    p = sub.add_parser("learn", help="learn a button from your real remote"); p.add_argument("button")
    p.add_argument("--profile", help="save into this profile (created if new)")
    sub.add_parser("repl", help="type button names interactively")
    p = sub.add_parser("serve", help="start the local-only web remote"); p.add_argument("--host", default="127.0.0.1"); p.add_argument("--web-port", type=int, default=8765)
    a = ap.parse_args(argv)

    store = Storage()
    try:
        if a.cmd == "ports":
            from serial.tools import list_ports
            for x in list_ports.comports():
                print(f"{x.device}\t{x.description}")
        elif a.cmd == "list":
            if a.json:
                print(json.dumps({
                    "active": store.active,
                    "profiles": [
                        {"name": name, "buttons": store.buttons(name)}
                        for name in store.profiles()
                    ],
                }))
            else:
                for name in store.profiles():
                    print(f"{'*' if name == store.active else ' '} {name}: {', '.join(store.buttons(name))}")
        elif a.cmd == "profile":
            store.set_active(a.name); print(f"active profile: {a.name}")
        elif a.cmd == "send":
            code = store.get_code(a.button, a.profile)
            dev = Device(a.port).connect()
            try:
                for _ in range(a.repeat):
                    dev.send(code)
            finally:
                dev.close()
            print(f"sent {a.button} {code}")
        elif a.cmd == "remove":
            buttons = store.buttons(a.profile)
            if a.button not in buttons:
                raise KeyError(f"unknown button '{a.button}' in profile '{a.profile or store.active}'")
            store.delete_code(a.button, a.profile)
            print(f"removed {a.button} from profile '{a.profile or store.active}'")
        elif a.cmd == "status":
            dev = Device(a.port)
            try:
                dev.connect()
            finally:
                dev.close()
            print(f"Arduino: connected{f' on {dev.port}' if dev.port else ''}")
            print(f"Active profile: {store.active}")
        elif a.cmd == "learn":
            dev = Device(a.port).connect()
            try:
                print(f"Point your remote at the IR receiver and press the button for '{a.button}'...")
                code = dev.learn()
                store.put_code(a.button, code, a.profile)
            finally:
                dev.close()
            print(f"saved {a.button} = {code} in profile '{a.profile or store.active}'")
        elif a.cmd == "repl":
            dev = Device(a.port).connect()
            try:
                print(f"profile '{store.active}' - buttons: {', '.join(store.buttons())}  (q to quit)")
                for line in sys.stdin:
                    b = line.strip()
                    if b in ("q", "quit", "exit"):
                        break
                    if not b:
                        continue
                    try:
                        dev.send(store.get_code(b)); print("ok")
                    except (KeyError, DeviceError) as e:
                        print(f"error: {e}")
            finally:
                dev.close()
        elif a.cmd == "serve":
            from .web import make_server
            dev = Device(a.port).connect()
            srv = None
            try:
                srv = make_server(store, dev, a.host, a.web_port)
                print(f"Web remote: http://{a.host}:{srv.server_address[1]}  (Ctrl+C to stop)")
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                if srv is not None:
                    srv.server_close()
                dev.close()
    except (DeviceError, KeyError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
