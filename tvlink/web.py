"""Loopback-only web remote."""
import ipaddress
import json
import logging
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .device import DeviceError

MAX_REQUEST_BYTES = 4096
logger = logging.getLogger(__name__)

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>TV Link</title>
<style nonce="__CSP_NONCE__">
body{font-family:system-ui,sans-serif;background:#111;color:#eee;max-width:360px;margin:24px auto;padding:0 16px}
h1{font-size:18px;margin:0 0 12px}select,button{font-size:16px;border-radius:10px;border:0;padding:14px;width:100%}
select{background:#222;color:#eee;margin-bottom:12px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
button{background:#2a2a2a;color:#eee;cursor:pointer}button:active{background:#3b82f6}
button.power{background:#b91c1c;grid-column:span 2}#s{margin-top:12px;font-size:13px;color:#9ca3af;min-height:18px}
</style></head><body><h1>TV Link</h1><select id="p" aria-label="TV profile"></select>
<div class="grid" id="g"></div><div id="s" aria-live="polite"></div>
<script nonce="__CSP_NONCE__">
const $=id=>document.getElementById(id);
async function api(path,options){
  const response=await fetch(path,options);
  const result=await response.json();
  if(!response.ok)throw new Error(result.error||`request failed (${response.status})`);
  return result;
}
async function load(){
  try{
    const state=await api('/api/state');
    $('p').replaceChildren(...state.profiles.map(name=>{
      const option=document.createElement('option');
      option.value=name;option.textContent=name;option.selected=name===state.active;
      return option;
    }));
    $('g').replaceChildren(...state.buttons.map(name=>{
      const button=document.createElement('button');
      button.type='button';button.dataset.b=name;
      button.className=name==='power'?'power':'';
      button.textContent=name.replaceAll('_',' ');
      return button;
    }));
    $('s').textContent='';
  }catch(error){$('s').textContent='Error: '+error.message;}
}
$('g').onclick=async event=>{
  const button=event.target.closest('button[data-b]');
  if(!button)return;
  try{
    await api('/api/send',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({button:button.dataset.b})});
    $('s').textContent='sent '+button.dataset.b;
  }catch(error){$('s').textContent='Error: '+error.message;}
};
$('p').onchange=async()=>{
  try{
    await api('/api/profile',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({profile:$('p').value})});
    await load();
  }catch(error){$('s').textContent='Error: '+error.message;}
};
load();
</script></body></html>"""


def _is_loopback(host):
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def make_server(storage, device, host="127.0.0.1", port=8765):
    if not _is_loopback(host):
        raise ValueError("The web remote can only bind to localhost. Use an SSH tunnel for remote access.")

    class H(BaseHTTPRequestHandler):
        server_version = "TVLink"
        sys_version = ""

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, format, *args):
            logger.info("%s - %s", self.address_string(), format % args)

        def _json(self, code, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _security_headers(self, nonce=None):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            policy = "default-src 'none'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
            if nonce:
                policy += f"; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'"
            self.send_header("Content-Security-Policy", policy)

        def _valid_local_origin(self):
            raw_host = self.headers.get("Host", "")
            try:
                request_url = urlsplit("//" + raw_host)
                request_host = request_url.hostname
                request_port = request_url.port or 80
            except ValueError:
                return False
            if not request_host or request_url.username or request_url.password:
                return False
            if not _is_loopback(request_host) or request_port != self.server.server_address[1]:
                return False

            origin = self.headers.get("Origin")
            if origin is None:
                return True
            try:
                origin_url = urlsplit(origin)
                origin_host = origin_url.hostname
                origin_port = origin_url.port or (443 if origin_url.scheme == "https" else 80)
            except ValueError:
                return False
            return (
                origin_url.scheme == "http"
                and origin_host == request_host
                and origin_port == request_port
                and not origin_url.username
                and not origin_url.password
            )

        def _read_json(self):
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("Transfer-encoded request bodies are not supported.")
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                raise ValueError("Content-Type must be application/json.")
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError as exc:
                raise ValueError("A valid Content-Length header is required.") from exc
            if length <= 0:
                raise ValueError("Request body must not be empty.")
            if length > MAX_REQUEST_BYTES:
                raise OverflowError("Request body is too large.")
            request = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("Request body must be a JSON object.")
            return request

        def do_GET(self):
            if not self._valid_local_origin():
                return self._json(403, {"error": "forbidden"})
            if self.path == "/":
                nonce = secrets.token_urlsafe(16)
                body = PAGE.replace("__CSP_NONCE__", nonce).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self._security_headers(nonce)
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/state":
                self._json(200, {"active": storage.active, "profiles": storage.profiles(),
                                 "buttons": storage.buttons()})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if not self._valid_local_origin():
                return self._json(403, {"error": "forbidden"})
            if self.path not in ("/api/send", "/api/profile"):
                return self._json(404, {"error": "not found"})
            try:
                request = self._read_json()
                if self.path == "/api/send":
                    if set(request) != {"button"} or not isinstance(request["button"], str):
                        raise ValueError("Expected a JSON object with one string field: button.")
                elif set(request) != {"profile"} or not isinstance(request["profile"], str):
                    raise ValueError("Expected a JSON object with one string field: profile.")
                with threading_lock:
                    if self.path == "/api/send":
                        device.send(storage.get_code(request["button"]))
                    else:
                        storage.set_active(request["profile"])
            except OverflowError as exc:
                return self._json(413, {"error": str(exc)})
            except (ValueError, KeyError, DeviceError, RecursionError) as exc:
                return self._json(400, {"error": str(exc)})
            except OSError:
                logger.exception("TV Link web request failed")
                return self._json(500, {"error": "request failed"})
            self._json(200, {"ok": True})

    threading_lock = threading.Lock()
    return ThreadingHTTPServer((host, port), H)
