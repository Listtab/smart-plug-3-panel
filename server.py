"""在线面板 Web 服务：托管 index.html，并提供只读接口 /api/live 代理读取云端数据。

仅读取云端 plug_live 表中 default 设备的实时状态；不提供任何写入接口。
"""
import json
import os
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "3000"))

# 云服务配置（publicConfig 中的公开值，随前端发布）
CLOUD_ENDPOINT = "https://smart-plug-panel.app.workbuddy.host"
CLOUD_KEY = "wbpk_oeLW65R9XQGIDPunjHw6ob_fdfFPZLYVNNgxCyxk5BJVECgdjGRfxWn"
DEVICE_ID = "default"
LIVE_URL = (
    f"{CLOUD_ENDPOINT}/.cloud/database/rest/plug_live"
    f"?select=device_id,updated_at,watt,is_on,today_kwh,total_kwh,peak60,history&device_id=eq.{DEVICE_ID}"
)


def fetch_live():
    req = urllib.request.Request(LIVE_URL, headers={
        "x-wb-webapp-access-key": CLOUD_KEY,
        "Accept": "application/json",
        "User-Agent": "SmartPlugCloudSite",
    })
    with urllib.request.urlopen(req, timeout=10) as r:
        rows = json.loads(r.read().decode("utf-8"))
    if isinstance(rows, list) and rows:
        return {"ok": True, "data": rows[0]}
    return {"ok": True, "data": None}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain", {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        })

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/live":
            try:
                payload = json.dumps(fetch_live(), ensure_ascii=False).encode("utf-8")
                self._send(200, payload, "application/json; charset=utf-8",
                           {"Access-Control-Allow-Origin": "*"})
            except Exception as e:
                payload = json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"},
                                     ensure_ascii=False).encode("utf-8")
                self._send(502, payload, "application/json; charset=utf-8",
                           {"Access-Control-Allow-Origin": "*"})
        elif path in ("/", "/index.html"):
            with open(os.path.join(BASE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._send(404, b"not found", "text/plain")


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"listening on 0.0.0.0:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
