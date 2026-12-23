"""本地只读三路直播监视墙：HLS 播放云端三路带声音、25fps 的实时画面。

架构：云端 RTSP(VP8/Opus) -> tools/hls_bridge.py 转 H264/AAC -> MediaMTX HLS(8891)
      -> 本地 SSH 隧道(-L 18991:127.0.0.1:8891) -> 本页同源代理 /hls/ -> hls.js

用法：
  ssh -N -L 18991:127.0.0.1:8891 gpu        # 先建立隧道
  python tools/live_monitor.py --port 18080 # 再启动本页

不写任何凭据，不修改云端推流链路。
"""
import argparse
import json
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HLS_ORIGIN = "http://127.0.0.1:18991"
SHOPS = {
    "shop_a": "Shop A · Aria · 完整脚本 + 拿放演示",
    "shop_b": "Shop B · Jenny · 短脚本 + 拿放演示",
    "shop_c": "Shop C · Guy · 空手快报",
}


def make_handler(shops):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                cards = []
                for sid in shops:
                    desc = SHOPS.get(sid, sid)
                    cards.append(
                        '<section class="card"><div class="head">'
                        f'<span class="dot"></span><b>{sid}</b>'
                        f'<span class="meta">{desc}</span></div>'
                        f'<video id="v_{sid}" autoplay muted playsinline controls></video>'
                        f'<div class="foot">H264/AAC · 544×960 · 25fps · '
                        f'<span class="state" id="s_{sid}">连接中…</span></div>'
                        "</section>"
                    )
                html = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>直播监视墙</title>
<style>
*{box-sizing:border-box}body{margin:0;padding:18px 20px;background:#f5f6f8;color:#1f2430;
font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.top{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px}
h1{font-size:20px;margin:0}.sub{color:#667085;font-size:13px}
button{background:#1570ef;border:0;color:#fff;padding:8px 14px;border-radius:8px;font-size:13px;cursor:pointer}
button:hover{background:#175cd3}button.off{background:#475467}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px}
.card{background:#fff;border:1px solid #e4e7ec;border-radius:10px;overflow:hidden;box-shadow:0 1px 3px rgba(16,24,40,.05)}
.head{display:flex;align-items:center;gap:8px;padding:10px 12px;border-bottom:1px solid #eef0f4;font-size:14px;flex-wrap:wrap}
.dot{width:8px;height:8px;border-radius:50%;background:#12b76a;flex:none}
.meta{color:#667085;font-size:12px;margin-left:auto}
video{display:block;width:100%;height:auto;background:#111;aspect-ratio:544/960}
.foot{padding:8px 12px;color:#667085;font-size:12px;border-top:1px solid #eef0f4}
.tip{margin-top:16px;padding:12px 14px;background:#fff;border:1px solid #e4e7ec;border-radius:10px;font-size:13px;line-height:1.7}
code{background:#f2f4f7;padding:1px 5px;border-radius:4px}
</style></head><body>
<div class="top"><h1>直播实时监视墙</h1><span class="sub">三路并发 · 25fps · 带声音</span>
<button id="sound">开启三路声音</button></div>
<div class="grid">""" + "".join(cards) + """</div>
<div class="tip">
浏览器默认禁止自动出声：点上方「开启三路声音」即可听到对应店铺口播；每路播放器也可单独调音量。<br>
Shopee 观众端分享页：<a href="https://live.shopee.co.th/share?from=live&amp;session=29162169" target="_blank">session 29162169</a>
（当前为推流验证场次 status=0，观众端需开播状态才可见）。<br>
本页只读拉流，不写凭据、不影响正在进行的 Shopee 推流；关闭页面即停止观看。
</div>
<script src="/hls.min.js"></script>
<script>
var shops = """ + json.dumps(shops) + """;
var muted = true;
function mount(sid){
  var el = document.getElementById('v_' + sid);
  var st = document.getElementById('s_' + sid);
  var url = '/hls/live/view_' + sid + '/index.m3u8';
  function ok(){ st.textContent = '直播中'; st.style.color = '#067647'; }
  function err(e){ st.textContent = '连接中断，重试中'; st.style.color = '#b42318'; }
  if (Hls.isSupported()) {
    var hls = new Hls({lowLatencyMode:true, backBufferLength:10, maxBufferLength:3, liveSyncDurationCount:2});
    hls.loadSource(url); hls.attachMedia(el);
    hls.on(Hls.Events.MANIFEST_PARSED, function(){ ok(); el.play().catch(function(){}); });
    hls.on(Hls.Events.ERROR, function(_, d){ if(d.fatal){ err(d.details); hls.startLoad(); } });
  } else if (el.canPlayType('application/vnd.apple.mpegurl')) {
    el.src = url; el.addEventListener('loadedmetadata', function(){ ok(); el.play().catch(function(){}); });
    el.addEventListener('error', err);
  } else { err('浏览器不支持 HLS'); }
}
shops.forEach(mount);
document.getElementById('sound').onclick = function(){
  muted = !muted;
  shops.forEach(function(sid){ document.getElementById('v_' + sid).muted = muted; });
  this.textContent = muted ? '开启三路声音' : '静音三路';
  this.className = muted ? '' : 'off';
};
</script></body></html>"""
                data = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/hls.min.js":
                with open("tools/hls.min.js", "rb") as fh:
                    data = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(data)
                return

            if path.startswith("/hls/"):
                target = HLS_ORIGIN + path[4:]
                try:
                    with urllib.request.urlopen(target, timeout=10) as resp:
                        data = resp.read()
                        ctype = resp.headers.get("Content-Type", "application/octet-stream")
                except (urllib.error.URLError, TimeoutError, OSError) as e:
                    self.send_error(502, f"HLS upstream: {e}")
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_error(404)

    return Handler


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=18080)
    p.add_argument("--shops", default="shop_a,shop_b,shop_c")
    args = p.parse_args()
    shops = [s.strip() for s in args.shops.split(",") if s.strip()]
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(shops))
    print(f"live monitor (HLS): http://127.0.0.1:{args.port}/  shops={shops}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
