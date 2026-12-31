"""默认测试直播页面与单店 HLS 预览转码管理。

用途：编排端 POST /v1/shops start 未传 is_true_live=1 时，数字人画面不推给 Shopee，
而是推到本模块提供的默认测试直播页面，便于无凭据联调与画面验收。

链路（低延迟 FLV，复用已调优的零前瞻转码 + 浏览器追帧，端到端 <2s）：
  LiveTalking 8010 (WHIP) → MediaMTX rtsp://127.0.0.1:8556/live/{shop_id}
    → hls_bridge ffmpeg (H264/AAC) → rtsp://127.0.0.1:8556/live/view_{shop_id}
    → 8188 FLVBroadcaster (ultrafast/zerolatency/no-lookahead/flush_packets) → /flv/live/stream
    → 网关代理 /preview/flv/{shop_id} → 浏览器 flv.js /preview/{shop_id}

HLS 链路（/preview/hls/...）保留为兼容代理，但默认不再额外起 ffmpeg 转码，以节省 CPU。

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
FLV_JS_PATH = Path(__file__).resolve().parent.parent / "tools" / "flv.min.js"

PREVIEW_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>测试直播 · __SHOP_ID__</title>
<script src="/preview/flv.min.js"></script>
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
.audiostate{position:absolute;right:12px;top:12px;padding:5px 10px;border-radius:8px;
  background:rgba(8,9,12,.78);font-size:12px;color:#f5b952;border:1px solid rgba(245,165,36,.35)}
.audiostate.on{color:#2ecc8f;border-color:rgba(46,204,143,.35)}
.veil{position:absolute;left:50%;bottom:24px;transform:translateX(-50%);z-index:5;
  padding:11px 22px;border-radius:999px;border:1px solid rgba(46,204,143,.7);
  background:rgba(14,26,22,.92);color:#eafff5;font-size:14px;font-weight:600;
  box-shadow:0 8px 28px rgba(0,0,0,.55);cursor:pointer;white-space:nowrap}
.veil:hover{background:rgba(25,68,52,.96)}
.veil.hidden{display:none}
.foot{width:100%;max-width:720px;margin-top:12px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.hint{font-size:12px;color:#848b9c;line-height:1.7}
.btn{height:34px;padding:0 14px;border-radius:9px;border:1px solid rgba(255,255,255,.14);
  background:#1b1d25;color:#e6e9f0;font-size:12.5px;cursor:pointer}
.btn:hover{background:#262933}
code{background:#191b22;border:1px solid rgba(255,255,255,.08);border-radius:5px;padding:1px 6px;color:#cfd4e0}
.panel{width:100%;max-width:720px;margin-top:12px;background:#14161c;border:1px solid rgba(255,255,255,.08);
  border-radius:14px;overflow:hidden}
.panel .bar{background:#191b22}
.subtitle{padding:16px 18px;min-height:76px;display:flex;flex-direction:column;justify-content:center;gap:6px;
  border-bottom:1px solid rgba(255,255,255,.06)}
.subtitle .tag{font-size:11px;color:#8b93a5;letter-spacing:.5px}
.subtitle .txt{font-size:16px;line-height:1.55;color:#f2f5fb;font-weight:500}
.subtitle.speaking .tag{color:#2ecc8f}
.subtitle.speaking .txt{color:#fff}
.log{max-height:168px;overflow:auto;padding:10px 18px 14px;display:flex;flex-direction:column;gap:8px}
.line{display:flex;gap:10px;font-size:12.5px;line-height:1.5;color:#b9c0cf;border-bottom:1px dashed rgba(255,255,255,.06);padding-bottom:7px}
.line .t{flex:0 0 auto;color:#6f7788;font-variant-numeric:tabular-nums}
.line .s{flex:1;word-break:break-word}
.line.cur{color:#eef3ff}
.composer{padding:12px 18px 14px;display:flex;flex-direction:column;gap:9px;background:#171920;border-top:1px solid rgba(255,255,255,.06)}
.row{display:flex;gap:8px;align-items:center}
input[type=text]{flex:1;height:36px;padding:0 12px;border-radius:9px;border:1px solid rgba(255,255,255,.14);
  background:#101218;color:#eef0f5;font-size:13px;outline:none}
input[type=text]:focus{border-color:rgba(46,204,143,.55)}
.btn.primary{background:#1e7d5a;border-color:#2ecc8f;color:#fff;font-weight:600}
.btn.primary:hover{background:#24996d}
.btn.primary:disabled{opacity:.45;cursor:not-allowed}
.opt{display:flex;align-items:center;gap:14px;font-size:12px;color:#9aa0af;flex-wrap:wrap}
.opt label{display:inline-flex;align-items:center;gap:6px;cursor:pointer}
.status-tip{font-size:12px;color:#f5b952}
</style>
</head>
<body>
<div class="head">
  <div class="title">数字人测试直播 · <code>__SHOP_ID__</code></div>
  <span class="badge"><i></i>测试直播 · 未推 Shopee</span>
</div>
<div class="stage">
  <div class="bar"><span>测试预览画面 · <b id="lat">延迟 --</b></span><span id="res">未连接</span></div>
  <div class="screen" id="screen">
    <video id="v" autoplay muted playsinline controls></video>
    <div class="state" id="state">等待推流信号…</div>
    <div class="audiostate" id="audiostate">静音 · 点击开启声音</div>
    <button class="veil" id="veil" type="button" onclick="unmute()">点击开启主播声音</button>
  </div>
</div>
<div class="foot">
  <div class="hint">只有请求带 <code>is_true_live=1</code> 且下发 <code>stream_config</code> 时才会推向 Shopee。<br>
  话术与商品由编排端通过 <code>POST /v1/command</code> 下发，本页实时显示并同步播报。</div>
  <button class="btn" id="sound" onclick="toggleSound()">开启声音</button>
</div>
<div class="panel">
  <div class="bar"><span>实时话术 · 主播口播</span><span id="evstate">等待话术事件</span></div>
  <div class="subtitle" id="subtitle">
    <div class="tag" id="subtag">等待编排端下发 speak…</div>
    <div class="txt" id="subtxt">开启声音后可听到主播实时口播</div>
  </div>
  <div class="log" id="log"></div>
  <div class="composer" id="composer">
    <div class="row">
      <input type="text" id="msg" maxlength="500" placeholder="输入一句话让主播说出来（仅测试模式生效）"
             onkeydown="if(event.key==='Enter')sendManual()">
      <button class="btn primary" id="send" onclick="sendManual()">让主播说出来</button>
    </div>
    <div class="opt">
      <label><input type="checkbox" id="auto" checked> 自动演示话术（编排端 25 秒无话术时兜底，避免抢麦）</label>
      <span class="status-tip" id="tip"></span>
    </div>
  </div>
</div>
<script>
const SHOP_ID = __SHOP_JSON__;
const v = document.getElementById('v');
const state = document.getElementById('state');
let flv = null, wantSound = false, retry = 0, retryTimer = null;
const SRC = '/preview/flv/' + encodeURIComponent(SHOP_ID);
const veil = document.getElementById('veil');
const audiostate = document.getElementById('audiostate');

function paintSound(){
  v.muted = !wantSound;
  if (wantSound) v.volume = 1;
  document.getElementById('sound').textContent = wantSound ? '声音已开（点击静音）' : '开启声音';
  audiostate.textContent = wantSound ? '声音已开' : '静音 · 点击开启声音';
  audiostate.className = 'audiostate' + (wantSound ? ' on' : '');
  veil.className = 'veil' + (wantSound ? ' hidden' : '');
}
function unmute(){
  wantSound = true;
  paintSound();
  if (v.paused) v.play().catch(()=>{});
}
function toggleSound(){
  wantSound = !wantSound;
  paintSound();
  if (wantSound && v.paused) v.play().catch(()=>{});
}
// 浏览器要求用户手势才能播放有声媒体：点画面任意位置即解锁，不必先找到小按钮
document.getElementById('screen').addEventListener('pointerdown', ()=>{ if (!wantSound) unmute(); });
function setState(txt, cls){
  state.textContent = txt;
  state.className = 'state' + (cls ? ' ' + cls : '');
}
function play(){
  if (!window.flvjs){ setState('播放器脚本加载失败', 'bad'); return; }
  try { if (flv) flv.destroy(); } catch(e){}
  try {
    flv = window.flvjs.createPlayer(
      { type:'flv', url:SRC, isLive:true, hasAudio:true, hasVideo:true },
      { enableStashBuffer:false, stashInitialSize:128, lazyLoad:false, enableWorker:false,
        fixAudioTimestampGap:true, autoCleanupSourceBuffer:true,
        liveBufferLatencyChasing:true, liveBufferLatencyMaxLatency:0.35, liveBufferLatencyMinRemain:0.1 }
    );
    flv.attachMediaElement(v);
    flv.load();
    flv.play().catch(()=>{});
    retry = 0;
    setState('测试中 · 已连接', 'ok');
    paintSound();
    document.getElementById('res').textContent = 'HTTP-FLV · 低延迟';
  } catch(e){
    setState('播放器初始化失败，自动重连中…', 'bad');
    clearTimeout(retryTimer);
    retryTimer = setTimeout(play, Math.min(8000, 1000 * ++retry));
  }
  if (flv) flv.on(window.flvjs.Events.ERROR, async ()=>{
    let msg = '信号未就绪，自动重连中…';
    try {
      const probe = await fetch(SRC, {method: 'HEAD'});
      if (probe.status === 409) msg = '编排端已停止本场测试直播，等待重新 start（自动重连中）';
    } catch(e){}
    setState(msg, 'bad');
    clearTimeout(retryTimer);
    retryTimer = setTimeout(play, Math.min(8000, 1000 * ++retry));
  });
}
/* 追帧 + 延迟分解：MSE 缓冲超过 0.35s 就跳到 end-0.1s，稳态留 2-3 帧防抖 */
let flvStatus = {now:0, latest_video_recv_time:0};
async function pollLatency(){
  try {
    const r = await fetch('/preview/flv/status/' + encodeURIComponent(SHOP_ID));
    if (r.ok) flvStatus = await r.json();
  } catch(e){}
  if (v.paused || !v.buffered.length || document.hidden) return;
  const end = v.buffered.end(v.buffered.length - 1);
  const ahead = Math.max(0, end - v.currentTime);
  if (ahead > 0.35){ try { v.currentTime = end - 0.1; } catch(e){} }
  const age = flvStatus.now && flvStatus.latest_video_recv_time
    ? Math.max(0, flvStatus.now - flvStatus.latest_video_recv_time) : 0;
  if (age > 0 && v.currentTime > 0){
    const lat = age + ahead;
    const el = document.getElementById('lat');
    el.textContent = '延迟 ' + lat.toFixed(2) + 's';
    el.style.color = lat < 2 ? '#2ecc8f' : (lat < 4 ? '#f5b952' : '#ff6b6b');
    el.title = '播放缓冲 ' + ahead.toFixed(2) + 's + 流延迟 ' + age.toFixed(2) + 's';
  }
}
setInterval(pollLatency, 250);
const DEMO_LINES = [
  "Hi everyone, welcome to our live demo. Today we are showing this 20,000 milliamp hour power bank.",
  "It supports 22.5 watt fast charging, so you can power up your phone quickly while you are on the go.",
  "With 20,000 milliamp hours, it gives about two full charges for most smartphones and is airline approved.",
  "The slim body fits easily into your bag, and the matte finish feels comfortable in your hand.",
  "Regular price is 158 yuan, but in this live session it is only 79 yuan. Tap the cart to check it out."
];
const sub = document.getElementById('subtitle');
const subtag = document.getElementById('subtag');
const subtxt = document.getElementById('subtxt');
const logbox = document.getElementById('log');
const evstate = document.getElementById('evstate');
const tip = document.getElementById('tip');
let lastOrchTs = Date.now(), lastDemoEndTs = Date.now(), speaking = false, demoIdx = 0, evSource = null;
const DEMO_COOLDOWN_MS = 8000;

function tsStr(ts){
  return new Date((ts || Math.floor(Date.now()/1000)) * 1000).toTimeString().slice(0,8);
}
function showSub(tag, text, active){
  subtag.textContent = tag;
  subtxt.textContent = text;
  sub.className = 'subtitle' + (active ? ' speaking' : '');
}
function addLine(text, cur){
  const row = document.createElement('div');
  row.className = 'line' + (cur ? ' cur' : '');
  const t = document.createElement('span'); t.className = 't'; t.textContent = tsStr();
  const s = document.createElement('span'); s.className = 's'; s.textContent = text;
  row.appendChild(t); row.appendChild(s);
  logbox.insertBefore(row, logbox.firstChild);
  while (logbox.children.length > 30) logbox.removeChild(logbox.lastChild);
}
function handleEvent(d){
  if (!d || d.shop_id !== SHOP_ID) return;
  if (d.event === 'heartbeat'){
    evstate.textContent = d.is_true_live ? '真播模式 · 页面只读' : '测试模式 · 事件已连接';
    if (d.is_true_live) document.getElementById('composer').style.display = 'none';
    return;
  }
  if (d.event === 'status' && d.status && d.text){
    const rid = String(d.request_id || '');
    const isDemo = rid.indexOf('preview-demo-') === 0;
    if (!isDemo) lastOrchTs = Date.now();
    if (d.status === 'start'){
      speaking = true;
      showSub('正在播报 · ' + tsStr(d.ts), d.text, true);
      addLine(d.text, true);
    } else if (d.status === 'end'){
      speaking = false;
      showSub('刚播完 · ' + tsStr(d.ts), d.text, false);
      if (isDemo){
        demoIdx = (demoIdx + 1) % DEMO_LINES.length;
        lastDemoEndTs = Date.now();
      }
    }
  }
}
function connectEvents(){
  evSource = new EventSource('/preview/events/' + encodeURIComponent(SHOP_ID));
  evSource.onopen = ()=>{ evstate.textContent = '事件已连接'; };
  evSource.onmessage = e => { try { handleEvent(JSON.parse(e.data)); } catch(_){} };
  evSource.onerror = ()=>{ evstate.textContent = '事件重连中…'; };
}
async function sendSpeak(text, rid){
  try {
    const r = await fetch('/preview/speak/' + encodeURIComponent(SHOP_ID), {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text: text, request_id: rid})
    });
    const j = await r.json().catch(()=>({code:-1, msg:'响应解析失败'}));
    if (j.code !== 0){ tip.textContent = j.msg || '发送失败'; return false; }
    tip.textContent = '';
    return true;
  } catch(err){ tip.textContent = '网络错误：' + err.message; return false; }
}
async function sendManual(){
  const inp = document.getElementById('msg');
  const text = inp.value.trim();
  if (!text) return;
  if (!wantSound) unmute();
  document.getElementById('send').disabled = true;
  const okSend = await sendSpeak(text, 'preview-manual-' + Date.now());
  if (okSend) inp.value = '';
  document.getElementById('send').disabled = false;
}
setInterval(()=>{
  if (!document.getElementById('auto').checked || speaking || document.hidden) return;
  if (Date.now() - lastOrchTs < 25000) return;
  if (Date.now() - lastDemoEndTs < DEMO_COOLDOWN_MS) return;
  const rid = 'preview-demo-' + Date.now();
  sendSpeak(DEMO_LINES[demoIdx], rid).then(ok=>{
    if (ok){
      speaking = true;
      // 超时兜底：只有 end 事件确实没来时才解锁，避免误清正在播报的状态
      const startedAt = lastDemoEndTs;
      setTimeout(()=>{ if (speaking && lastDemoEndTs === startedAt) speaking = false; }, 25000);
    }
  });
}, 3500);
paintSound();
connectEvents();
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
    """测试模式预览登记；实际低延迟 FLV 由上游广播器提供，不再额外起 ffmpeg 转码。"""

    def __init__(self):
        self._shops: set[str] = set()
        self._workers: dict[str, _Worker] = {}  # 兼容旧 HLS worker 管理
        self._lock = threading.Lock()

    def ensure(self, shop_id: str) -> bool:
        with self._lock:
            self._shops.add(shop_id)
        return True

    def stop(self, shop_id: str) -> None:
        with self._lock:
            self._shops.discard(shop_id)
            w = self._workers.pop(shop_id, None)
        if w is not None:
            w.stop()
            logger.info("[%s] 测试直播预览转码已停止", shop_id)

    def stop_all(self) -> None:
        with self._lock:
            self._shops.clear()
            workers = list(self._workers.values())
            self._workers.clear()
        for w in workers:
            w.stop()

    def status(self) -> dict:
        with self._lock:
            return {sid: {"mode": "flv_proxy", "running": True} for sid in self._shops}


def hls_url(shop_id: str) -> str:
    return f"http://{HLS_HOST}/live/preview_{shop_id}/index.m3u8"


def render_preview_page(shop_id: str) -> str:
    return (PREVIEW_HTML
            .replace("__SHOP_ID__", html.escape(shop_id))
            .replace("__SHOP_JSON__", json.dumps(shop_id)))


_manager = TestPreviewManager()


def manager() -> TestPreviewManager:
    return _manager
