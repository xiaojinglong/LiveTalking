"""默认测试直播页面与单店 HLS 预览转码管理。

用途：编排端 POST /v1/shops start 未传 is_true_live=1 时，数字人画面不推给 Shopee，
而是推到本模块提供的默认测试直播页面，便于无凭据联调与画面验收。

链路：
  LiveTalking 8010 (WHIP) → MediaMTX rtsp://127.0.0.1:8556/live/{shop_id}
    → 本模块 ffmpeg 转 H264/AAC → MediaMTX rtsp://127.0.0.1:8556/live/preview_{shop_id}
    → MediaMTX HLS http://127.0.0.1:8891/live/preview_{shop_id}/index.m3u8
    → 网关代理 /preview/hls/{shop_id}/... → 浏览器 /preview/{shop_id}

预览是只读旁路：不持有 Shopee 凭据、不写业务数据、不影响 true_live 推流链路。
"""

from __future__ import annotations

import html
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

logger = logging.getLogger("test_live_preview")

RTSP_HOST = os.environ.get("LIVE_PREVIEW_RTSP_HOST", "127.0.0.1:8556")
HLS_HOST = os.environ.get("LIVE_PREVIEW_HLS_HOST", "127.0.0.1:8891")
VIDEO_BITRATE = os.environ.get("LIVE_PREVIEW_VIDEO_BITRATE", "4000k")
VIDEO_MAXRATE = os.environ.get("LIVE_PREVIEW_VIDEO_MAXRATE", "4500k")
VIDEO_BUFSIZE = os.environ.get("LIVE_PREVIEW_VIDEO_BUFSIZE", "8000k")
VIDEO_PRESET = os.environ.get("LIVE_PREVIEW_VIDEO_PRESET", "veryfast")

HLS_JS_PATH = Path(__file__).resolve().parent.parent / "tools" / "hls.min.js"

PREVIEW_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>测试直播 · __SHOP_ID__</title>
<script src="/preview/hls.min.js"></script>
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;background:#0d0e12;color:#eef0f5;
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
  display:flex;flex-direction:column;align-items:center;padding:20px 16px}
.head{width:100%;max-width:720px;display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:14px}
.title{font-size:16px;font-weight:600;letter-spacing:.3px}
.badge{display:inline-flex;align-items:center;gap:6px;height:26px;padding:0 10px;border-radius:7px;
  background:rgba(245,165,36,.13);border:1px solid rgba(245,165,36,.38);color:#f5b952;font-size:12px;font-weight:600}
.badge i{width:6px;height:6px;border-radius:50%;background:#f5b952}
.stage{width:100%;max-width:720px;background:#14161c;border:1px solid rgba(255,255,255,.08);
  border-radius:14px;overflow:hidden;box-shadow:0 18px 50px -22px rgba(0,0,0,.9)}
.bar{height:38px;padding:0 14px;display:flex;align-items:center;justify-content:space-between;
  background:#191b22;border-bottom:1px solid rgba(255,255,255,.06);font-size:12px;color:#9aa0af}
.bar b{color:#d8dce6;font-weight:600}
.screen{position:relative;background:#050608;display:flex;align-items:center;justify-content:center;min-height:420px}
video{width:100%;max-height:78vh;display:block;background:#000}
.state{position:absolute;left:12px;top:12px;padding:5px 10px;border-radius:8px;
  background:rgba(8,9,12,.78);font-size:12px;color:#cfd4e0}
.state.ok{color:#2ecc8f}.state.bad{color:#f5b952}
.foot{width:100%;max-width:720px;margin-top:12px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.hint{font-size:12px;color:#848b9c;line-height:1.7}
.btn{height:34px;padding:0 14px;border-radius:9px;border:1px solid rgba(255,255,255,.14);
  background:#1b1d25;color:#e6e9f0;font-size:12.5px;cursor:pointer}
.btn:hover{background:#262933}
code{background:#191b22;border:1px solid rgba(255,255,255,.08);border-radius:5px;padding:1px 6px;color:#cfd4e0}
</style>
</head>
<body>
<div class="head">
  <div class="title">数字人测试直播 · <code>__SHOP_ID__</code></div>
  <span class="badge"><i></i>测试直播 · 未推 Shopee</span>
</div>
<div class="stage">
  <div class="bar"><span>测试预览画面</span><span id="res">未连接</span></div>
  <div class="screen">
    <video id="v" autoplay muted playsinline controls></video>
    <div class="state" id="state">等待推流信号…</div>
  </div>
</div>
<div class="foot">
  <div class="hint">只有请求带 <code>is_true_live=1</code> 且下发 <code>stream_config</code> 时才会推向 Shopee。<br>
  话术与商品由编排端通过 <code>POST /v1/command</code> 下发，本页只负责预览。</div>
  <button class="btn" id="sound" onclick="toggleSound()">开启声音</button>
</div>
<script>
const SHOP_ID = __SHOP_JSON__;
const v = document.getElementById('v');
const state = document.getElementById('state');
let hls = null, wantSound = false, retry = 0, retryTimer = null;
const SRC = '/preview/hls/' + encodeURIComponent(SHOP_ID) + '/index.m3u8';

function toggleSound(){
  wantSound = !wantSound;
  v.muted = !wantSound;
  if (wantSound) v.volume = 1;
  document.getElementById('sound').textContent = wantSound ? '声音已开' : '开启声音';
  if (wantSound && v.paused) v.play().catch(()=>{});
}
function setState(txt, cls){
  state.textContent = txt;
  state.className = 'state' + (cls ? ' ' + cls : '');
}
function play(){
  if (!window.Hls){ setState('播放器脚本加载失败', 'bad'); return; }
  try { if (hls) hls.destroy(); } catch(e){}
  hls = new window.Hls({lowLatencyMode:true, backBufferLength:8,
    liveSyncDurationCount:1, maxLiveSyncPlaybackRate:2});
  hls.loadSource(SRC);
  hls.attachMedia(v);
  hls.on(window.Hls.Events.MANIFEST_PARSED, ()=>{
    retry = 0;
    setState('测试中 · 已连接', 'ok');
    v.muted = !wantSound;
    v.play().catch(()=>{});
  });
  hls.on(window.Hls.Events.LEVEL_LOADED, ()=>{
    document.getElementById('res').textContent = (v.videoWidth ? v.videoWidth + ' × ' + v.videoHeight + ' · ' : '') + 'HLS 预览';
  });
  hls.on(window.Hls.Events.ERROR, (evt, data)=>{
    if (!data || !data.fatal) return;
    setState('信号未就绪，自动重连中…', 'bad');
    clearTimeout(retryTimer);
    retryTimer = setTimeout(play, Math.min(8000, 1000 * ++retry));
  });
}
play();
</script>
</body>
</html>
"""


class _Worker:
    def __init__(self, shop_id: str):
        self.shop_id = shop_id
        self._stop = threading.Event()
        self.proc: subprocess.Popen | None = None
        self.thread = threading.Thread(target=self._run, name=f"preview-{shop_id}", daemon=True)

    def start(self):
        if not self.thread.is_alive():
            self._stop.clear()
            self.thread.start()

    def stop(self):
        self._stop.set()
        proc = self.proc
        self.proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=6)

    def _cmd(self):
        ffmpeg = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
        return [
            ffmpeg, "-hide_banner", "-loglevel", "warning",
            "-rtsp_transport", "tcp",
            "-i", f"rtsp://{RTSP_HOST}/live/{self.shop_id}",
            "-c:v", "libx264", "-preset", VIDEO_PRESET, "-tune", "zerolatency",
            "-pix_fmt", "yuv420p", "-g", "25", "-keyint_min", "25",
            "-b:v", VIDEO_BITRATE, "-maxrate", VIDEO_MAXRATE, "-bufsize", VIDEO_BUFSIZE,
            "-c:a", "aac", "-b:a", "96k",
            "-f", "rtsp", "-rtsp_transport", "tcp",
            f"rtsp://{RTSP_HOST}/live/preview_{self.shop_id}",
        ]

    def _run(self):
        backoff = 1.0
        while not self._stop.is_set():
            t0 = time.time()
            try:
                self.proc = subprocess.Popen(
                    self._cmd(), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                logger.info("[%s] 测试直播预览转码已启动 pid=%d", self.shop_id, self.proc.pid)
                self.proc.wait()
            except OSError as exc:
                logger.warning("[%s] 预览转码启动失败: %s", self.shop_id, exc)
            finally:
                self.proc = None
            if self._stop.is_set():
                break
            backoff = 1.0 if time.time() - t0 >= 10 else min(backoff * 1.5, 10.0)
            self._stop.wait(backoff)


class TestPreviewManager:
    """按 shop_id 懒启停 HLS 预览转码，默认测试模式的推流落点。"""

    def __init__(self):
        self._workers: dict[str, _Worker] = {}
        self._lock = threading.Lock()

    def ensure(self, shop_id: str) -> bool:
        with self._lock:
            w = self._workers.get(shop_id)
            if w is None:
                w = _Worker(shop_id)
                self._workers[shop_id] = w
            w.start()
            return True

    def stop(self, shop_id: str) -> None:
        with self._lock:
            w = self._workers.pop(shop_id, None)
        if w is not None:
            w.stop()
            logger.info("[%s] 测试直播预览转码已停止", shop_id)

    def stop_all(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for w in workers:
            w.stop()

    def status(self) -> dict:
        with self._lock:
            return {sid: {"running": bool(w.proc and w.proc.poll() is None)}
                    for sid, w in self._workers.items()}


def hls_url(shop_id: str) -> str:
    return f"http://{HLS_HOST}/live/preview_{shop_id}/index.m3u8"


def render_preview_page(shop_id: str) -> str:
    return (PREVIEW_HTML
            .replace("__SHOP_ID__", html.escape(shop_id))
            .replace("__SHOP_JSON__", json.dumps(shop_id)))


_manager = TestPreviewManager()


def manager() -> TestPreviewManager:
    return _manager
