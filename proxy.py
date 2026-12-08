import asyncio
import json
import time
from collections import deque

from aiohttp import web, ClientSession, ClientTimeout


PLAYER = '''<!DOCTYPE html><html><head><meta charset="utf-8"><title>数字人直播间</title>
<script src="https://cdn.jsdelivr.net/npm/flv.js@1.6.2/dist/flv.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.13/dist/hls.min.js"></script>
<style>body{margin:0;background:#141414;color:#eee;font-family:sans-serif;text-align:center;padding-top:16px}
video{width:640px;max-width:95vw;border-radius:12px;background:#000}
.danmu{margin-top:10px}input{padding:10px;width:55%;font-size:14px;border-radius:8px;border:1px solid #444}
button{padding:10px 18px;font-size:14px;border-radius:8px;border:0;background:#e91e63;color:#fff;margin-left:6px}</style></head>
<body><h2>数字人直播间（HTTP-FLV 低延迟）</h2>
<video id="v" autoplay controls muted playsinline></video>
<div class="danmu">
  <input id="t" placeholder="输入弹幕，数字人会开口回答（如：多少钱）">
  <button onclick="send()">发送</button>
</div>
<p class="hint" id="latency" style="color:#888;font-size:12px">正在连接低延迟直播...</p>
<script>
const v=document.getElementById('v');
let player=null, hls=null;

if(flvjs.isSupported()){
  player=flvjs.createPlayer(
    {type:'flv',url:'/flv/live/stream',isLive:true},
    {enableStashBuffer:false,stashInitialSize:128,lazyLoad:false,enableWorker:false}
  );
  player.attachMediaElement(v);
  player.load();
  player.play();
  window.__flvPlayer=player;
  player.on(flvjs.Events.ERROR,()=>{ if(!hls) startHls(); });
}else{
  startHls();
}

function startHls(){
  if(hls)return;
  hls=new Hls({lowLatencyMode:true,backBufferLength:5,liveSyncDurationCount:1,maxLiveSyncPlaybackRate:2});
  hls.loadSource('/live/h264/index.m3u8');hls.attachMedia(v);
  hls.on(Hls.Events.MANIFEST_PARSED,()=>v.play());
  window.__hls=hls;
}

async function updateLatency(){
  try{
    const s=await (await fetch('/flv/status')).json();
    const el=document.getElementById('latency');
    if(!el)return;
    if(hls){el.textContent=`播放延迟 ${hls.latency.toFixed(2)}s · HLS备用`;return;}
    // 真实延迟 = 最新帧到服务端的年龄 + 播放器前方缓冲量
    const age=s.now-s.latest_video_recv_time;
    const ahead=v.buffered.length?Math.max(0,v.buffered.end(v.buffered.length-1)-v.currentTime):0;
    const latency=age+ahead;
    if(isFinite(latency))el.textContent=`播放延迟 ${latency.toFixed(2)}s · 目标 &lt;2s`;
  }catch(e){}
}
setInterval(updateLatency,500);

function send(){
  const t=document.getElementById('t');
  if(!t.value)return;
  fetch('/human',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({sessionid:'0',text:t.value,type:'echo',interrupt:true})});
  t.value='';
}
document.getElementById('t').addEventListener('keydown',e=>{if(e.key==='Enter')send()});
</script></body></html>'''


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
