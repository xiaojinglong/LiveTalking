"""模拟编排端：按正式对接协议跑通 start / command / events / stream_config / stop。

用法：
  python tools/mock_orchestrator.py --token <TOKEN> [--shop shop_probe]
  python tools/mock_orchestrator.py --token <TOKEN> --session-file /path/to/session.json

不会修改任何执行端配置文件；测试用的渲染会话在结束时自动 stop。
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.environ.get("LIVE_GATEWAY_BASE", "http://127.0.0.1:8020")
DEFAULT_AVATAR = "wav2lip_host_calm2_20261215"
ACTION_PACK = {"avatar": "wav2lip_host_action33_20261215",
               "bounds": [124, 182, 400, 516], "lower_start": 446, "step": 1}


def call(path: str, body: dict | None = None, token: str = ""):
    headers = {"X-Gateway-Token": token}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def start_callback_server(token: str, port: int = 8099):
    received = []

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            if self.headers.get("X-Orchestrator-Token") != token:
                self.send_response(403); self.end_headers(); return
            n = int(self.headers.get("Content-Length", "0"))
            ev = json.loads(self.rfile.read(n))
            received.append(ev)
            print("  [webhook]", ev.get("event"), ev.get("request_id") or "",
                  ev.get("status") or "", flush=True)
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, received


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--token", default=os.environ.get("LIVE_GATEWAY_TOKEN", ""))
    p.add_argument("--shop", default="shop_probe")
    p.add_argument("--avatar", default=DEFAULT_AVATAR)
    p.add_argument("--voice", default="en-US-JennyNeural")
    p.add_argument("--session-file", default="")
    p.add_argument("--callback-port", type=int, default=8099)
    args = p.parse_args()
    if not args.token:
        raise SystemExit("必须提供 --token")

    srv, received = start_callback_server(args.token, args.callback_port)
    cb_url = f"http://127.0.0.1:{args.callback_port}/callback"
    print("1) health:", call("/health", token=args.token), flush=True)

    start_body = {
        "action": "start", "shop_id": args.shop,
        "avatar": args.avatar, "refaudio": args.voice, "action_pack": ACTION_PACK,
        "run_id": "probe_run_1", "callback_url": cb_url,
        "callback_token": args.token,
    }
    if args.session_file:
        cred = json.load(open(args.session_file, encoding="utf-8"))
        resp = cred.get("response", {})
        start_body["stream_config"] = {
            "session_id": resp["session_id"], "allow_status": [0],
            "domain_id": 23, "allow_production": True, "credential": cred,
        }
    print("2) start:", call("/v1/shops", start_body, args.token), flush=True)
    time.sleep(3)

    sku = "SKU-02"
    print("3) action lift:", call("/v1/command", {
        "shop_id": args.shop, "cmd": "action", "action": "lift", "sku_id": sku,
        "request_id": "r1-a1", "run_id": "probe_run_1",
    }, args.token), flush=True)
    print("4) speak:", call("/v1/command", {
        "shop_id": args.shop, "cmd": "speak", "text": "Let me show you this power bank.",
        "sku_id": sku, "request_id": "r1-s1", "run_id": "probe_run_1",
    }, args.token), flush=True)
    print("5) duplicate speak:", call("/v1/command", {
        "shop_id": args.shop, "cmd": "speak", "text": "Let me show you this power bank.",
        "sku_id": sku, "request_id": "r1-s1", "run_id": "probe_run_1",
    }, args.token), flush=True)
    print("6) wrong sku action (应返回 409):", end=" ", flush=True)
    try:
        call("/v1/command", {
            "shop_id": args.shop, "cmd": "action", "action": "lift", "sku_id": "SKU-99",
            "request_id": "r1-a2", "run_id": "probe_run_1",
        }, args.token)
    except urllib.error.HTTPError as e:
        print(e.code, e.read().decode(errors="replace"), flush=True)

    print("7) 等待事件 12s…", flush=True)
    time.sleep(12)
    print("   收到事件数:", len(received), flush=True)
    print("8) list:", call("/v1/shops", {"action": "list"}, args.token), flush=True)
    print("9) stop:", call("/v1/shops", {"action": "stop", "shop_id": args.shop}, args.token), flush=True)
    srv.shutdown()


if __name__ == "__main__":
    main()
