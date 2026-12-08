from aiohttp import web, ClientSession, ClientTimeout

PLAYER = '''<!DOCTYPE html><html><head><meta charset="utf-8"><title>数字人直播间</title>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.13/dist/hls.min.js"></script>
<style>body{margin:0;background:#141414;color:#eee;font-family:sans-serif;text-align:center;padding-top:16px}
video{width:640px;max-width:95vw;border-radius:12px;background:#000}
.danmu{margin-top:10px}input{padding:10px;width:55%;font-size:14px;border-radius:8px;border:1px solid #444}
button{padding:10px 18px;font-size:14px;border-radius:8px;border:0;background:#e91e63;color:#fff;margin-left:6px}</style></head>
<body><h2>数字人直播间（HLS 拉流）</h2>
<video id="v" autoplay controls muted></video>
<div class="danmu">
  <input id="t" placeholder="输入弹幕，数字人会开口回答（如：多少钱）">
  <button onclick="send()">发送</button>
</div>
<p class="hint" style="color:#888;font-size:12px">HLS 延迟约 3~8 秒，发完弹幕稍等数字人回复</p>
<script>
const v=document.getElementById('v'),hls=new Hls({lowLatencyMode:true,backBufferLength:10,liveSyncDurationCount:1,maxLiveSyncPlaybackRate:2});
hls.loadSource('/live/h264/index.m3u8');hls.attachMedia(v);
hls.on(Hls.Events.MANIFEST_PARSED,()=>v.play());
function send(){
  const t=document.getElementById('t');
  if(!t.value)return;
  fetch('/human',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({sessionid:'0',text:t.value,type:'echo',interrupt:true})});
  t.value='';
}
document.getElementById('t').addEventListener('keydown',e=>{if(e.key==='Enter')send()});
</script></body></html>'''

async def player(req):
    return web.Response(text=PLAYER, content_type='text/html')

async def stream(req):
    url = 'http://127.0.0.1:8891' + req.rel_url.path_qs
    async with ClientSession(timeout=ClientTimeout(total=None)) as s:
        async with s.get(url) as r:
            body = await r.read()
            return web.Response(body=body, content_type=r.headers.get('Content-Type','application/octet-stream'))

async def human(req):
    data = await req.json()
    async with ClientSession() as s:
        async with s.post('http://127.0.0.1:8010/human', json=data) as r:
            return web.Response(text=await r.text())

app = web.Application()
app.router.add_get('/', player)
app.router.add_get('/live/{path:.*}', stream)
app.router.add_post('/human', human)
web.run_app(app, port=8186)
