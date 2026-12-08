import contextlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tvlink.cli import main
from tvlink.device import Device, DeviceError
from tvlink.storage import Storage
from tvlink.web import make_server


class FakeSerial:
    """Behaves like tv_link.ino."""

    def __init__(self):
        self.out, self.sent, self.silent = [], [], False

    def write(self, data):
        if self.silent:
            return
        line = data.decode().strip()
        if line == "PING":
            self.out.append(b"PONG\n")
        elif line.startswith("SEND"):
            self.sent.append(line)
            self.out.append(b"OK\n")
        elif line == "LEARN":
            self.out.append(b"CODE NEC 0x4 0x8\n")

    def readline(self):
        return self.out.pop(0) if self.out else b""

    def close(self):
        pass


class T(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.s = Storage(Path(self.temp.name) / "codes.json")
        self.f = FakeSerial()
        self.dev = Device(serial_obj=self.f).connect()

    def test_send(self):
        self.dev.send(self.s.get_code("power"))
        self.assertEqual(self.f.sent, ["SEND NEC 0x4 0x8 0"])

    def test_send_rejects_invalid_protocol_and_values(self):
        for code in (("INVALID\nPING", 1, 2), ("NEC", -1, 2), ("NEC", 1, True)):
            with self.subTest(code=code), self.assertRaises(DeviceError):
                self.dev.send(code)
        self.assertEqual(self.f.sent, [])

    def test_learn_persists(self):
        code = self.dev.learn()
        self.s.put_code("custom", code, "mytv")
        self.assertEqual(Storage(self.s.path).get_code("custom", "mytv"), ("NEC", 4, 8))

    def test_unknown_button(self):
        with self.assertRaises(KeyError):
            self.s.get_code("nope")

    def test_timeout(self):
        self.f.silent = True
        with self.assertRaises(DeviceError):
            self.dev._cmd("LEARN", 0.2)

    def test_storage_file_is_private(self):
        if os.name == "posix":
            os.chmod(self.s.path, 0o644)
            Storage(self.s.path)
            self.assertEqual(self.s.path.stat().st_mode & 0o777, 0o600)

    def test_cli_json_list_remove_and_profile_override(self):
        output = io.StringIO()
        with patch("tvlink.cli.Storage", return_value=self.s), contextlib.redirect_stdout(output):
            self.assertEqual(main(["list", "--json"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["active"], "lg")
        self.assertIn("power", result["profiles"][0]["buttons"])

        with patch("tvlink.cli.Storage", return_value=self.s), \
             patch("tvlink.cli.Device", return_value=self.dev), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["send", "power", "--profile", "samsung"]), 0)
            self.assertEqual(self.s.active, "lg")
            self.assertEqual(main(["remove", "power", "--profile", "samsung"]), 0)
        self.assertEqual(self.f.sent, ["SEND SAMSUNG 0x7 0x2 0"])
        with self.assertRaises(KeyError):
            self.s.get_code("power", "samsung")

    def test_cli_status_checks_and_closes_device(self):
        output = io.StringIO()
        with patch("tvlink.cli.Storage", return_value=self.s), \
             patch("tvlink.cli.Device", return_value=self.dev), \
             contextlib.redirect_stdout(output):
            self.assertEqual(main(["status"]), 0)
        self.assertIn("Arduino: connected", output.getvalue())
        self.assertIn("Active profile: lg", output.getvalue())
        self.assertIsNone(self.dev._ser)

    def test_cli_repeat_is_bounded(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["send", "power", "--repeat", "21"])

    def _start_server(self, host="127.0.0.1"):
        server = make_server(self.s, self.dev, host=host, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}", server

    def _request(self, url, data=None, headers=None, method=None):
        request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        return urllib.request.urlopen(request)

    def test_web(self):
        base, server = self._start_server()
        with self._request(base + "/api/state") as response:
            state = json.load(response)
            self.assertIn("power", state["buttons"])
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

        body = json.dumps({"button": "vol_up"}).encode()
        with self._request(
            base + "/api/send", body,
            {"Content-Type": "application/json", "Origin": base},
            "POST",
        ) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.f.sent[-1], "SEND NEC 0x4 0x2 0")

        with self._request(base + "/") as response:
            page = response.read().decode()
            policy = response.headers["Content-Security-Policy"]
            nonce = re.search(r'<script nonce="([^"]+)"', page).group(1)
            self.assertIn(f"script-src 'nonce-{nonce}'", policy)
            self.assertIn("textContent", page)
            self.assertNotIn(".innerHTML", page)

        with self.assertRaises(urllib.error.HTTPError) as error:
            self._request(
                base + "/api/state",
                headers={"Host": f"attacker.example:{server.server_address[1]}"},
            )
        self.assertEqual(error.exception.code, 403)

    def test_web_rejects_remote_bind(self):
        with self.assertRaisesRegex(ValueError, "localhost"):
            make_server(self.s, self.dev, host="0.0.0.0", port=0)

    def test_web_rejects_cross_origin_and_invalid_requests(self):
        base, server = self._start_server()
        port = server.server_address[1]
        body = json.dumps({"button": "power"}).encode()
        with self.assertRaises(urllib.error.HTTPError) as error:
            self._request(
                base + "/api/send", body,
                {"Content-Type": "application/json", "Origin": f"http://attacker.example:{port}"},
                "POST",
            )
        self.assertEqual(error.exception.code, 403)

        with self.assertRaises(urllib.error.HTTPError) as error:
            self._request(
                base + "/api/send", body,
                {"Content-Type": "text/plain"},
                "POST",
            )
        self.assertEqual(error.exception.code, 400)

        with self.assertRaises(urllib.error.HTTPError) as error:
            self._request(
                base + "/api/send", b"x" * 4097,
                {"Content-Type": "application/json"},
                "POST",
            )
        self.assertEqual(error.exception.code, 413)

        with self.assertRaises(urllib.error.HTTPError) as error:
            self._request(
                base + "/api/send", json.dumps({"button": "power", "extra": True}).encode(),
                {"Content-Type": "application/json"},
                "POST",
            )
        self.assertEqual(error.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
