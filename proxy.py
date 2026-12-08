import asyncio
import json
import time
from collections import deque

from aiohttp import web, ClientSession, ClientTimeout


PLAYER = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>数字人直播控制台</title>
<script src="https://cdn.jsdelivr.net/npm/flv.js@1.6.2/dist/flv.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.13/dist/hls.min.js"></script>
<style>
:root{
  --bg:#0b0e14; --panel:#111725; --card:#151d2c; --card2:#1a2334;
  --line:#232d40; --txt:#e8eef7; --dim:#8794a8; --dim2:#5f6b80;
  --accent:#ff2d55; --accent2:#ff5c7a; --ok:#22c55e; --warn:#f59e0b; --blue:#3b82f6;
  --radius:14px;
}
*{box-sizing:border-box}
html,body{height:100%}
body{
  margin:0;background:radial-gradient(1200px 600px at 20% -10%,#16203300,#0b0e14 60%),var(--bg);
  color:var(--txt);
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Segoe UI",sans-serif;
  font-size:14px;-webkit-font-smoothing:antialiased;
}
h1,h2{margin:0;font-weight:600}
button{font-family:inherit}

/* ---------- 顶栏 ---------- */
.topbar{
  height:64px;display:flex;align-items:center;justify-content:space-between;
  padding:0 20px;border-bottom:1px solid var(--line);background:rgba(11,14,20,.85);
  backdrop-filter:blur(12px);position:sticky;top:0;z-index:10;
}
.brand{display:flex;align-items:center;gap:10px}
.live-dot{
  width:9px;height:9px;border-radius:50%;background:var(--accent);
  box-shadow:0 0 0 0 rgba(255,45,85,.7);animation:pulse 2s infinite;
}
@keyframes pulse{
  0%{box-shadow:0 0 0 0 rgba(255,45,85,.6)}
  70%{box-shadow:0 0 0 9px rgba(255,45,85,0)}
  100%{box-shadow:0 0 0 0 rgba(255,45,85,0)}
}
.brand h1{font-size:15px;letter-spacing:.2px}
.badge{
  font-size:11px;padding:3px 8px;border-radius:6px;background:#1c2536;color:var(--dim);
  border:1px solid var(--line);font-weight:500;
}
.badge.on{color:#7ee2a8;border-color:#1e4030;background:#12241c}
.stats{display:flex;gap:22px}
.stat{display:flex;flex-direction:column;gap:3px;align-items:flex-end}
.stat label{font-size:10.5px;color:var(--dim2);letter-spacing:.5px}
.stat b{font-size:14px;font-variant-numeric:tabular-nums;font-weight:600}
.stat b.good{color:var(--ok)}
.stat b.warn{color:var(--warn)}

/* ---------- 主区 ---------- */
main{
  display:grid;grid-template-columns:minmax(0,1fr) 392px;gap:16px;
  padding:16px;height:calc(100vh - 64px);
}
.stage{display:flex;flex-direction:column;gap:12px;min-width:0;min-height:0}
.video-wrap{
  position:relative;flex:1;min-height:0;background:#000;border:1px solid var(--line);
  border-radius:var(--radius);overflow:hidden;display:flex;align-items:center;justify-content:center;
}
video{max-width:100%;max-height:100%;object-fit:contain;display:block}
.lat-chip{
  position:absolute;left:12px;top:12px;padding:5px 10px;border-radius:8px;
  background:rgba(10,14,20,.72);backdrop-filter:blur(8px);border:1px solid rgba(255,255,255,.08);
  font-size:11.5px;color:#cfd8e6;font-variant-numeric:tabular-nums;display:flex;align-items:center;gap:6px;
}
.lat-chip .dot{width:6px;height:6px;border-radius:50%;background:var(--ok)}
.lat-chip.warn .dot{background:var(--warn)}
.lat-chip.bad .dot{background:var(--accent)}

/* 单条发送 */
.quick{
  display:flex;gap:10px;background:var(--card);border:1px solid var(--line);
  padding:10px;border-radius:var(--radius);
}
.quick input{
  flex:1;background:#0d1421;border:1px solid var(--line);color:var(--txt);
  padding:11px 14px;border-radius:10px;font-size:13.5px;outline:none;transition:.15s;
}
.quick input:focus{border-color:#3a4a66;box-shadow:0 0 0 3px rgba(59,130,246,.12)}
.quick input::placeholder{color:var(--dim2)}

.btn{
  display:inline-flex;align-items:center;gap:6px;justify-content:center;
  padding:10px 14px;border-radius:10px;border:1px solid var(--line);
  background:var(--card2);color:var(--txt);font-size:13px;font-weight:500;
  cursor:pointer;transition:.15s;white-space:nowrap;
}
.btn:hover{border-color:#3a4a66;background:#1f2940}
.btn:disabled{opacity:.38;cursor:not-allowed}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
.btn.primary:hover{background:var(--accent2);border-color:var(--accent2)}
.btn.primary:disabled{background:#4a2331;border-color:#4a2331;color:#c9a0aa}
.btn.ghost{background:transparent;color:var(--dim)}
.btn svg{width:16px;height:16px;flex:0 0 16px}

/* ---------- 右侧面板 ---------- */
.panel{display:flex;flex-direction:column;gap:14px;min-height:0}
.card{
  background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  padding:15px;display:flex;flex-direction:column;gap:12px;min-height:0;
}
.card-head{display:flex;align-items:center;justify-content:space-between}
.card-head h2{font-size:13.5px;letter-spacing:.3px}
.muted{font-size:11.5px;color:var(--dim2);font-variant-numeric:tabular-nums}

textarea#script{
  width:100%;height:168px;resize:vertical;background:#0d1421;border:1px solid var(--line);
  color:var(--txt);border-radius:10px;padding:12px;font-size:13px;line-height:1.75;
  font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace;outline:none;transition:.15s;
}
textarea#script:focus{border-color:#3a4a66;box-shadow:0 0 0 3px rgba(59,130,246,.12)}
textarea#script::placeholder{color:var(--dim2);line-height:1.7}

.opts{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:center;font-size:12.5px;color:var(--dim)}
.opts label{display:flex;align-items:center;gap:6px}
.opts input[type=number]{
  width:62px;background:#0d1421;border:1px solid var(--line);color:var(--txt);
  padding:6px 8px;border-radius:7px;font-size:12.5px;outline:none;text-align:center;
  font-variant-numeric:tabular-nums;
}
.opts input[type=number]:focus{border-color:#3a4a66}
.opts .chk{cursor:pointer;user-select:none}
.opts input[type=checkbox]{accent-color:var(--accent);width:14px;height:14px;cursor:pointer}

.actions{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.actions .btn{padding:9px 10px;font-size:12.5px}

.progress{height:5px;border-radius:99px;background:#0d1421;overflow:hidden;border:1px solid var(--line)}
.progress .bar{height:100%;width:0;background:linear-gradient(90deg,var(--accent),var(--accent2));transition:width .25s ease}
.nowplaying{
  font-size:12px;color:var(--dim);background:#0d1421;border:1px solid var(--line);
  border-radius:9px;padding:9px 11px;min-height:36px;display:flex;align-items:center;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
}
.nowplaying b{color:var(--txt);font-weight:500;margin-left:6px;overflow:hidden;text-overflow:ellipsis}

.log-card{flex:1;min-height:0}
ul.log{list-style:none;margin:0;padding:0;overflow-y:auto;flex:1;display:flex;flex-direction:column;gap:6px}
ul.log li{
  display:flex;gap:9px;font-size:12px;line-height:1.5;padding:7px 9px;border-radius:8px;
  background:#0f1725;border-left:2px solid var(--accent);animation:slideIn .25s ease;
}
ul.log li .t{color:var(--dim2);font-variant-numeric:tabular-nums;flex:0 0 auto;font-size:11px;padding-top:1px}
ul.log li .c{color:#cfd8e6;word-break:break-all}
ul.log li.err{border-left-color:var(--warn)}
ul.log li.err .c{color:#f0c087}
@keyframes slideIn{from{opacity:0;transform:translateY(-4px)}to{opacity:1;transform:none}}
ul.log::-webkit-scrollbar{width:5px}
ul.log::-webkit-scrollbar-thumb{background:#2a3548;border-radius:99px}

.hint{font-size:11px;color:var(--dim2);line-height:1.6;margin:0}
kbd{background:#1c2536;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font-size:10.5px;font-family:inherit}

@media (max-width:980px){
  main{grid-template-columns:1fr;height:auto;padding:12px}
  .video-wrap{aspect-ratio:9/16;max-height:70vh}
  .panel{min-height:auto}
  .log-card{max-height:320px}
  .stats{gap:14px}
  .stat:nth-child(2){display:none}
}
</style>
</head>
<body>

<header class="topbar">
  <div class="brand">
    <span class="live-dot"></span>
    <h1>数字人直播控制台</h1>
    <span class="badge" id="chan">连接中</span>
  </div>
  <div class="stats">
    <div class="stat"><label>播放延迟</label><b id="lat">--</b></div>
    <div class="stat"><label>观看端</label><b id="cli">--</b></div>
    <div class="stat"><label>直播状态</label><b id="st">连接中</b></div>
  </div>
</header>

<main>
  <section class="stage">
    <div class="video-wrap">
      <video id="v" autoplay muted playsinline></video>
      <div class="lat-chip" id="latChip"><span class="dot"></span><span id="latText">连接中…</span></div>
    </div>
    <form class="quick" onsubmit="return quickSend(event)">
      <input id="quickInput" autocomplete="off" placeholder="输入一条弹幕，回车发送（数字人会开口回答）">
      <button type="submit" class="btn primary">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/></svg>
        发送
      </button>
    </form>
  </section>

  <aside class="panel">
    <div class="card">
      <div class="card-head">
        <h2>弹幕编排</h2>
        <span class="muted" id="lineCount">0 条</span>
      </div>
      <textarea id="script" spellcheck="false" placeholder="每行一条，按顺序自动发送&#10;&#10;可用 || 单独指定该条间隔（秒）：&#10;欢迎来到直播间&#10;这款手机多少钱？ || 4&#10;今天下单立减五百，还送原装耳机"></textarea>
      <div class="opts">
        <label>间隔 <input id="gap" type="number" value="2.5" min="0.3" step="0.1"> 秒</label>
        <label>抖动 ±<input id="jitter" type="number" value="0.8" min="0" step="0.1"> 秒</label>
        <label class="chk"><input id="interrupt" type="checkbox" checked> 打断当前话术</label>
      </div>
      <div class="actions">
        <button class="btn primary" id="btnStart" onclick="startQueue()">
          <svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>
          开始
        </button>
        <button class="btn" id="btnPause" onclick="togglePause()" disabled>
          <svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 4h4v16H6zM14 4h4v16h-4z"/></svg>
          暂停
        </button>
        <button class="btn" id="btnStop" onclick="stopQueue()" disabled>
          <svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
          停止
        </button>
        <button class="btn ghost" onclick="clearAll()">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6"/><path d="M10 11v5M14 11v5"/></svg>
          清空
        </button>
      </div>
      <div class="progress"><div class="bar" id="bar"></div></div>
      <div class="nowplaying"><span id="nowLabel">待开始</span><b id="nowText"></b></div>
      <p class="hint">快捷键 <kbd>Enter</kbd> 单条发送 · 编排内容自动保存在本浏览器</p>
    </div>

    <div class="card log-card">
      <div class="card-head">
        <h2>发送记录</h2>
        <span class="muted" id="logCount">0</span>
      </div>
      <ul class="log" id="log"></ul>
    </div>
  </aside>
</main>

<script>
/* ================= 播放器 ================= */
const v = document.getElementById('v');
let player = null, hls = null, mode = '';

if (window.flvjs && flvjs.isSupported()) {
  player = flvjs.createPlayer(
    { type: 'flv', url: '/flv/live/stream', isLive: true },
    { enableStashBuffer: false, stashInitialSize: 128, lazyLoad: false, enableWorker: false }
  );
  player.attachMediaElement(v);
  player.load();
  v.play().catch(()=>{});
  window.__flvPlayer = player;
  mode = 'HTTP-FLV';
  player.on(flvjs.Events.ERROR, () => { if (!hls) startHls(); });
} else {
  startHls();
}

function startHls() {
  if (hls) return;
  hls = new Hls({ lowLatencyMode: true, backBufferLength: 5, liveSyncDurationCount: 1, maxLiveSyncPlaybackRate: 2 });
  hls.loadSource('/live/h264/index.m3u8');
  hls.attachMedia(v);
  hls.on(Hls.Events.MANIFEST_PARSED, () => v.play().catch(()=>{}));
  window.__hls = hls;
  mode = 'HLS 备用';
  setChan();
}

function setChan() {
  const el = document.getElementById('chan');
  el.textContent = mode || '连接中';
  el.className = 'badge' + (mode ? ' on' : '');
}
setChan();

/* 延迟 = 最新帧年龄 + 播放器前方缓冲 */
async function pollStatus() {
  try {
    const s = await (await fetch('/flv/status')).json();
    const latEl = document.getElementById('lat');
    const stEl = document.getElementById('st');
    const cliEl = document.getElementById('cli');
    const chip = document.getElementById('latChip');
    const chipTxt = document.getElementById('latText');

    cliEl.textContent = s.clients != null ? s.clients + ' 路' : '--';

    let lat = null;
    if (hls && !player) {
      lat = hls.latency;
    } else if (s.latest_video_recv_time) {
      const age = s.now - s.latest_video_recv_time;
      const ahead = v.buffered.length ? Math.max(0, v.buffered.end(v.buffered.length - 1) - v.currentTime) : 0;
      lat = age + ahead;
    }

    if (lat != null && isFinite(lat)) {
      latEl.textContent = lat.toFixed(2) + 's';
      latEl.className = lat < 2 ? 'good' : 'warn';
      chip.classList.toggle('warn', lat >= 2 && lat < 4);
      chip.classList.toggle('bad', lat >= 4);
      chipTxt.textContent = '延迟 ' + lat.toFixed(2) + 's';
    }
    const live = s.clients != null || s.latest_video_recv_time;
    stEl.textContent = live ? '直播中' : '等待信号';
    stEl.className = live ? 'good' : 'warn';
  } catch (e) {}
}
setInterval(pollStatus, 700);
pollStatus();

/* ================= 弹幕发送 ================= */
const $ = id => document.getElementById(id);

async function postHuman(text) {
  const body = {
    sessionid: '0',
    text: text,
    type: 'echo',
    interrupt: $('interrupt').checked
  };
  const r = await fetch('/human', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json().catch(() => ({}));
}

function quickSend(e) {
  e.preventDefault();
  const inp = $('quickInput');
  const text = inp.value.trim();
  if (!text) return false;
  postHuman(text).then(() => {
    addLog(text, false);
    inp.value = '';
  }).catch(err => addLog(text + '（失败：' + err.message + '）', true));
  return false;
}

function addLog(text, isErr) {
  const ul = $('log');
  const li = document.createElement('li');
  if (isErr) li.className = 'err';
  const now = new Date();
  const t = [now.getHours(), now.getMinutes(), now.getSeconds()]
    .map(n => String(n).padStart(2, '0')).join(':');
  li.innerHTML = '<span class="t"></span><span class="c"></span>';
  li.querySelector('.t').textContent = t;
  li.querySelector('.c').textContent = text;
  ul.insertBefore(li, ul.firstChild);
  while (ul.children.length > 200) ul.removeChild(ul.lastChild);
  $('logCount').textContent = ul.children.length;
}

/* ---------- 编排队列 ---------- */
let items = [], cursor = 0, running = false, paused = false, timer = null, total = 0;

function parseScript() {
  return $('script').value.split('\n')
    .map(s => s.trim())
    .filter(Boolean)
    .map(s => {
      const m = s.match(/^(.*?)\s*\|\|\s*([\d.]+)\s*$/);
      if (m && m[1].trim()) return { text: m[1].trim(), gap: parseFloat(m[2]) };
      return { text: s, gap: null };
    });
}

function updateLineCount() {
  const n = parseScript().length;
  $('lineCount').textContent = n + ' 条';
  saveScript();
}
$('script').addEventListener('input', updateLineCount);

function setButtons() {
  $('btnStart').disabled = running && !paused;
  $('btnPause').disabled = !running;
  $('btnStop').disabled = !running;
  $('btnPause').innerHTML = paused
    ? '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg> 继续'
    : '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 4h4v16H6zM14 4h4v16h-4z"/></svg> 暂停';
}

function updateProgress() {
  const pct = total ? Math.round(cursor / total * 100) : 0;
  $('bar').style.width = pct + '%';
}

function setNow(label, text) {
  $('nowLabel').textContent = label;
  $('nowText').textContent = text || '';
}

function startQueue() {
  if (running && paused) { paused = false; setButtons(); tick(); return; }
  items = parseScript();
  if (!items.length) { setNow('没有内容', '请先在左侧输入每行一条弹幕'); return; }
  cursor = 0; total = items.length; running = true; paused = false;
  setButtons(); updateProgress();
  setNow('准备发送', '');
  tick();
}

function togglePause() {
  if (!running) return;
  paused = !paused;
  if (paused) { clearTimeout(timer); setNow('已暂停', '点击「继续」恢复'); }
  else { setNow('运行中', ''); }
  setButtons();
  if (!paused) tick();
}

function stopQueue() {
  running = false; paused = false;
  clearTimeout(timer); timer = null;
  setButtons();
  setNow('已停止', cursor + ' / ' + total + ' 条已发送');
  cursor = 0;
  $('bar').style.width = '0%';
}

async function tick() {
  if (!running || paused) return;
  if (cursor >= items.length) {
    running = false; paused = false;
    setButtons();
    setNow('已全部完成', total + ' 条');
    return;
  }
  const it = items[cursor];
  const baseGap = it.gap != null ? it.gap : (parseFloat($('gap').value) || 2.5);
  const jit = Math.max(0, parseFloat($('jitter').value) || 0);

  setNow('发送中 ' + (cursor + 1) + '/' + total, it.text);
  try {
    await postHuman(it.text);
    addLog(it.text, false);
  } catch (err) {
    addLog(it.text + '（失败：' + err.message + '）', true);
  }
  cursor++;
  updateProgress();
  if (!running || paused) return;

  // 模拟真人节奏：基础间隔 + 随机抖动
  const wait = Math.max(0.3, baseGap + (Math.random() * 2 - 1) * jit);
  setNow('下一条 ' + wait.toFixed(1) + 's 后', cursor < total ? items[cursor].text : '（最后一条已发完）');
  timer = setTimeout(tick, wait * 1000);
}

function clearAll() {
  if (running) stopQueue();
  $('script').value = '';
  updateLineCount();
  $('log').innerHTML = '';
  $('logCount').textContent = '0';
  setNow('待开始', '');
  $('bar').style.width = '0%';
  saveScript();
}

/* 本地保存编排内容 */
function saveScript() {
  try { localStorage.setItem('lt_script', $('script').value); } catch (e) {}
}
(function restore() {
  try {
    const s = localStorage.getItem('lt_script');
    if (s) $('script').value = s;
  } catch (e) {}
  updateLineCount();
})();

/* 页面关闭前提醒 */
window.addEventListener('beforeunload', e => {
  if (running) { e.preventDefault(); e.returnValue = ''; }
});
</script>
</body>
</html>
'''


class FLVParser:
    """按 FLV tag 边界切分，保留头部和最近一个关键帧后的连续数据。"""

    def __init__(self):
        self.buf = bytearray()
        self.header = bytearray()
        self.header_done = False
        self.started = False
        self.recent = deque()
        self.recent_bytes = 0
        self.max_recent_bytes = 384 * 1024
        self.latest_video_pts = 0
        self.latest_video_recv_time = time.time()

    def feed(self, data):
        self.buf.extend(data)
        out = []
        while True:
            if not self.started:
                if len(self.buf) < 9:
                    break
                if self.buf[:3] != b"FLV":
                    self.buf.clear()
                    break
                data_offset = int.from_bytes(self.buf[5:9], "big")
                # DataOffset 指向首个 Tag 前的 PreviousTagSize(4B)，需一起跳过
                first_tag = data_offset + 4
                if len(self.buf) < first_tag:
                    break
                self.header.extend(self.buf[:first_tag])
                del self.buf[:first_tag]
                self.started = True

            if len(self.buf) < 11:
                break
            data_size = int.from_bytes(self.buf[1:4], "big")
            tag_size = 11 + data_size + 4
            if len(self.buf) < tag_size:
                break
            tag = bytes(self.buf[:tag_size])
            del self.buf[:tag_size]
            tag_type = tag[0]

            if not self.header_done:
                # AVC/AAC sequence header 必须常驻头部，否则解码器缺 SPS/PPS
                is_seq = (
                    len(tag) > 12 and tag[12] == 0 and tag_type in (8, 9)
                )
                if tag_type not in (8, 9) or is_seq:
                    self.header.extend(tag)
                    continue
                self.header_done = True

            # 视频关键帧：从这里重新开始最近缓冲，保证新客户端可独立解码
            if tag_type == 9:
                ts = (tag[7] << 24) | int.from_bytes(tag[4:7], "big")
                self.latest_video_pts = ts
                self.latest_video_recv_time = time.time()
                if len(tag) > 11 and (tag[11] & 0xF0) == 0x10:
                    self.recent.clear()
                    self.recent_bytes = 0

            out.append(tag)
            self.recent.append(tag)
            self.recent_bytes += len(tag)
            while self.recent_bytes > self.max_recent_bytes and self.recent:
                self.recent_bytes -= len(self.recent.popleft())
        return out

    def initial(self):
        return bytes(self.header) + b"".join(self.recent)


class FLVBroadcaster:
    """从 LiveTalking RTSP 流转出 FLV，并向多个浏览器客户端广播。"""

    def __init__(self):
        self.clients = set()
        self.parser = FLVParser()
        self.stream_started_at = None
        self.task = None

    async def start(self):
        self.task = asyncio.create_task(self._run())

    async def _drain_stderr(self, proc):
        while True:
            line = await proc.stderr.readline()
            if not line:
                break

    async def _run(self):
        cmd = [
            "/usr/bin/ffmpeg", "-loglevel", "warning",
            "-rtsp_transport", "tcp", "-fflags", "nobuffer", "-flags", "low_delay",
            "-i", "rtsp://127.0.0.1:8556/live/stream",
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-b:v", "2500k", "-r", "25", "-g", "25", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
            "-f", "flv", "pipe:1",
        ]
        while True:
            try:
                self.parser = FLVParser()
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                self.stream_started_at = time.time()
                asyncio.create_task(self._drain_stderr(proc))
                while True:
                    data = await proc.stdout.read(64 * 1024)
                    if not data:
                        break
                    tags = self.parser.feed(data)
                    if not tags:
                        continue
                    payload = b"".join(tags)
                    for q in list(self.clients):
                        try:
                            q.put_nowait(payload)
                        except asyncio.QueueFull:
                            pass
                await proc.wait()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(0.5)

    async def subscribe(self):
        q = asyncio.Queue(maxsize=240)
        initial = self.parser.initial()
        if initial:
            q.put_nowait(initial)
        self.clients.add(q)
        return q

    async def unsubscribe(self, q):
        self.clients.discard(q)


broadcaster = FLVBroadcaster()


async def player(req):
    return web.Response(text=PLAYER, content_type="text/html")


async def stream(req):
    """HLS 备用通道：原样透传路径。"""
    url = "http://127.0.0.1:8891" + req.rel_url.path_qs
    async with ClientSession(timeout=ClientTimeout(total=None)) as s:
        async with s.get(url) as r:
            body = await r.read()
            return web.Response(
                body=body,
                content_type=r.headers.get("Content-Type", "application/octet-stream"),
            )


async def flv(req):
    q = await broadcaster.subscribe()
    resp = web.StreamResponse(headers={
        "Content-Type": "video/x-flv",
        "Cache-Control": "no-cache",
    })
    await resp.prepare(req)
    try:
        while True:
            data = await q.get()
            await resp.write(data)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        await broadcaster.unsubscribe(q)
    return resp


async def flv_status(req):
    return web.json_response({
        "stream_started_at": broadcaster.stream_started_at,
        "now": time.time(),
        "clients": len(broadcaster.clients),
        "latest_video_pts": broadcaster.parser.latest_video_pts,
        "latest_video_recv_time": broadcaster.parser.latest_video_recv_time,
    })


async def human(req):
    data = await req.json()
    async with ClientSession() as s:
        async with s.post("http://127.0.0.1:8010/human", json=data) as r:
            return web.Response(text=await r.text())


async def on_startup(app):
    await broadcaster.start()


app = web.Application()
app.router.add_get("/", player)
app.router.add_get("/live/{path:.*}", stream)
app.router.add_get("/flv/status", flv_status)
app.router.add_get("/flv/{path:.*}", flv)
app.router.add_post("/human", human)
app.on_startup.append(on_startup)
web.run_app(app, port=8186)
