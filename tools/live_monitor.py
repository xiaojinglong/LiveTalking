"""本地只读直播监视墙：通过 SSH 拉取云端三路 RTSP，在浏览器实时显示 MJPEG。

用法：python tools/live_monitor.py [--port 18080] [--ssh gpu] [--shops shop_a,shop_b,shop_c]
不写任何凭据，不修改云端服务，仅只读拉流。
"""
import argparse
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

SHOPS = {
    "shop_a": ("Shop A · Aria · 完整脚本 + 拿放演示", "en-US-AriaNeural"),
    "shop_b": ("Shop B · Jenny · 短脚本 + 拿放演示", "en-US-JennyNeural"),
    "shop_c": ("Shop C · Guy · 空手快报", "en-US-GuyNeural"),
}


def jpeg_frames(cmd):
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    buf = b""
    try:
        while True:
            b = proc.stdout.read(1)
            if not b:
                break
            if not buf:
                if b == b"\xff":
                    buf = b"\xff"
                continue
            buf += b
            if len(buf) == 2 and buf != b"\xff\xd8":
                buf = b""
                continue
            if len(buf) > 2 and buf[-2:] == b"\xff\xd9":
                yield buf
                buf = b""
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            proc.kill()


def make_handler(ssh_alias, shops):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/" or path == "/index.html":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                cards = []
                for sid in shops:
                    desc, voice = SHOPS.get(sid, (sid, "-"))
                    cards.append(
                        '<section class="card"><div class="head">'
                        f'<span class="dot"></span><b>{sid}</b>'
                        f'<span class="meta">{desc}</span></div>'
                        f'<img src="/feed/{sid}.mjpg" alt="{sid}">'
                        f'<div class="foot">实时画面 · 云端 RTSP live/{sid} · 3 fps · {voice}</div>'
                        "</section>"
                    )
                html = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>直播监视墙</title><style>
*{box-sizing:border-box}body{margin:0;padding:20px;background:#f5f6f8;color:#1f2430;
font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
h1{font-size:20px;margin:0 0 6px}.sub{color:#667085;font-size:13px;margin-bottom:18px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:16px}
.card{background:#fff;border:1px solid #e4e7ec;border-radius:10px;overflow:hidden;box-shadow:0 1px 3px rgba(16,24,40,.05)}
.head{display:flex;align-items:center;gap:8px;padding:10px 12px;border-bottom:1px solid #eef0f4;font-size:14px;flex-wrap:wrap}
.dot{width:8px;height:8px;border-radius:50%;background:#12b76a;flex:none}
.meta{color:#667085;font-size:12px;margin-left:auto}
.card img{display:block;width:100%;height:auto;background:#111}
.foot{padding:8px 12px;color:#667085;font-size:12px;border-top:1px solid #eef0f4}
.tip{margin-top:16px;padding:12px 14px;background:#fff;border:1px solid #e4e7ec;border-radius:10px;font-size:13px;line-height:1.7}
code{background:#f2f4f7;padding:1px 5px;border-radius:4px}
</style></head><body>
<h1>直播实时监视墙</h1>
<div class="sub">三路并发渲染画面 · 只读拉流，不影响正在进行的 Shopee 推流</div>
<div class="grid">""" + "".join(cards) + """</div>
<div class="tip">
Shopee 观众端分享页：<a href="https://live.shopee.co.th/share?from=live&amp;session=29162169" target="_blank">session 29162169</a>
（需场次处于 Ongoing 才可见；当前为推流验证场次 status=0）。<br>
本页仅展示云端本地 RTSP 画面，用于核对动作、话术与三店隔离；关闭本页即停止拉流。
</div></body></html>"""
                data = html.encode("utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path.startswith("/feed/") and path.endswith(".mjpg"):
                sid = path[6:-5]
                if sid not in shops:
                    self.send_error(404)
                    return
                cmd = [
                    "ssh", ssh_alias,
                    f"ffmpeg -hide_banner -loglevel error -rtsp_transport tcp "
                    f"-i rtsp://127.0.0.1:8556/live/{sid} "
                    "-vf fps=3,scale=272:480 -f image2pipe -vcodec mjpeg -q:v 5 -",
                ]
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                boundary = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                try:
                    for frame in jpeg_frames(cmd):
                        self.wfile.write(boundary + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            self.send_error(404)

    return Handler


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=18080)
    p.add_argument("--ssh", default="gpu")
    p.add_argument("--shops", default="shop_a,shop_b,shop_c")
    args = p.parse_args()
    shops = [s.strip() for s in args.shops.split(",") if s.strip()]
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.ssh, shops))
    print(f"live monitor: http://127.0.0.1:{args.port}/  shops={shops}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
