#!/bin/bash
# ============================================================
# LiveTalking 云端 4090 一键部署脚本（幂等，可重复执行）
# 配套文档：FINAL_DEPLOY_RUNBOOK.md
# 前提：4090 容器、Python3.12 环境已激活、项目代码已在 $LT
# 用法：bash deploy_final.sh
# ============================================================
set -e

LT=/opt/data/LiveTalking
STREAM=/opt/data/stream

echo "==== [0/7] 环境检查 ===="
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader || { echo "!! 未检测到 GPU"; exit 1; }
python -c "import sys; print('python', sys.version.split()[0])"
mkdir -p "$STREAM" "$LT/models" "$LT/data/avatars"

echo "==== [1/7] 系统包：ffmpeg（必须是 apt 版，带 libx264）===="
if ! /usr/bin/ffmpeg -encoders 2>/dev/null | grep -q libx264; then
  apt-get update -y && apt-get install -y ffmpeg wget tar
fi
/usr/bin/ffmpeg -encoders 2>/dev/null | grep libx264 && echo "ffmpeg OK"

echo "==== [2/7] Python 类库 ===="
cd "$LT"
python - <<'EOF'
import importlib.util as u
need = {
  'torch':'torch', 'aiortc':'aiortc', 'aiohttp':'aiohttp', 'aiohttp_cors':'aiohttp_cors',
  'edge_tts':'edge_tts', 'cv2':'opencv-python-headless', 'soundfile':'soundfile==0.12.1',
  'resampy':'resampy', 'librosa':'librosa', 'numpy':'numpy', 'scipy':'scipy',
  'einops':'einops', 'transformers':'transformers', 'diffusers':'diffusers',
  'accelerate':'accelerate', 'openai':'openai', 'websockets':'websockets==12.0',
  'dashscope':'dashscope', 'flask':'flask', 'yaml':'pyyaml', 'dotenv':'python-dotenv',
}
missing = [pkg for mod, pkg in need.items() if u.find_spec(mod) is None]
print('MISSING=' + ' '.join(missing) if missing else 'ALL_PRESENT')
if missing:
    import subprocess, sys
    subprocess.check_call([sys.executable, '-m', 'pip', 'install', *missing])
EOF
python - <<'EOF'
import aiortc
v = tuple(int(x) for x in aiortc.__version__.split('.')[:2])
print('aiortc', aiortc.__version__, 'OK' if v >= (1, 17) else 'TOO_OLD')
EOF

echo "==== [3/7] 模型与形象检查（缺失则提示手动下载）===="
if [ ! -f "$LT/models/wav2lip.pth" ]; then
  echo "!! 缺少 models/wav2lip.pth"
  echo "   请从 https://pan.quark.cn/s/83a750323ef0 下载 wav2lip256.pth 并重命名为 wav2lip.pth"
fi
if [ ! -d "$LT/data/avatars/wav2lip_avatar_glass_man" ] && [ ! -d "$LT/avatars/wav2lip/wav2lip_avatar_glass_man" ]; then
  echo "!! 未找到形象 wav2lip_avatar_glass_man，请解压 wav2lip256_avatar1.tar.gz 到 data/avatars/"
fi

echo "==== [4/7] MediaMTX 下载 + 配置 ===="
cd "$STREAM"
if [ ! -x ./mediamtx ]; then
  wget -q https://github.com/bluenviron/mediamtx/releases/download/v1.11.3/mediamtx_v1.11.3_linux_amd64.tar.gz -O mediamtx.tar.gz
  tar -xzf mediamtx.tar.gz mediamtx mediamtx.yml
  chmod +x mediamtx
fi
python3 - <<'EOF'
import re
p = 'mediamtx.yml'
s = open(p).read()
cfg = {
  'hls': 'yes',
  'rtspAddress': ':8556',
  'rtmpAddress': ':1936',
  'hlsAddress': ':8891',
  'webrtcAddress': ':8890',
  'hlsVariant': 'lowLatency',
  'hlsSegmentDuration': '1s',
  'hlsPartDuration': '200ms',
}
for k, v in cfg.items():
    s = re.sub(r'(?m)^#?\s*' + k + r':\s*.*$', f'{k}: {v}', s)
open(p, 'w').write(s)
print('mediamtx.yml OK')
EOF

echo "==== [5/7] 补丁：WHIP 的 Content-Type 头 ===="
cd "$LT"
python3 - <<'EOF'
p = 'server/rtc_manager.py'
s = open(p).read()
if 'application/sdp' in s:
    print('already patched, skip')
else:
    old = 'data=pc.localDescription.sdp,'
    new = 'data=pc.localDescription.sdp,\n                headers={"Content-Type": "application/sdp"},'
    assert old in s, '未找到目标代码，请确认 LiveTalking 版本'
    open(p, 'w').write(s.replace(old, new, 1))
    print('PATCH OK')
EOF

echo "==== [6/7] 写入 proxy.py（已含路径透传修复 + 低延迟）===="
cat > "$LT/proxy.py" <<'PYEOF'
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
const v=document.getElementById('v');
const hls=new Hls({lowLatencyMode:true,backBufferLength:10,liveSyncDurationCount:1,maxLiveSyncPlaybackRate:2});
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
PYEOF
echo "proxy.py OK"

echo "==== [7/7] 写入 start_live.sh 并启动验收 ===="
cat > /opt/data/start_live.sh <<'SHEOF'
#!/bin/bash
cd /opt/data/stream
nohup ./mediamtx mediamtx.yml > mediamtx.log 2>&1 &
sleep 2

cd /opt/data/LiveTalking
nohup python app.py \
  --transport rtcpush \
  --push_url http://127.0.0.1:8890/live/stream/whip \
  --model wav2lip \
  --avatar_id wav2lip_avatar_glass_man \
  --batch_size 8 \
  --max_session 1 \
  --listenport 8010 \
  --tts edgetts \
  --REF_FILE zh-CN-XiaoxiaoNeural \
  > app.log 2>&1 &
sleep 8

nohup /usr/bin/ffmpeg -loglevel warning -rtsp_transport tcp -fflags nobuffer -flags low_delay \
  -i rtsp://127.0.0.1:8556/live/stream \
  -c:v libx264 -preset ultrafast -tune zerolatency -b:v 2500k -r 25 -g 25 -pix_fmt yuv420p \
  -c:a aac -b:a 128k -ar 44100 -ac 2 \
  -f flv rtmp://127.0.0.1:1936/live/h264 > ffmpeg.log 2>&1 &

nohup python proxy.py > proxy.log 2>&1 &
echo "OK: mediamtx / app.py / ffmpeg / proxy 全部拉起"
SHEOF
chmod +x /opt/data/start_live.sh

pkill -f app.py 2>/dev/null || true
pkill -f ffmpeg 2>/dev/null || true
pkill -f proxy.py 2>/dev/null || true
pkill -f mediamtx 2>/dev/null || true
sleep 3
bash /opt/data/start_live.sh
sleep 15

echo "--- 进程（应恰好 4 行）---"
ps aux | grep -E "mediamtx|app.py|ffmpeg|proxy.py" | grep -v grep
echo "--- app 报错数（应 0）---"
grep -c Traceback "$LT/app.log" || true
echo "--- HLS 状态（应 200）---"
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8186/live/h264/index.m3u8
echo "--- MediaMTX 发布状态 ---"
tail -n 8 "$STREAM/mediamtx.log"

echo "==== 完成 ===="
echo "浏览器打开 8186 代理页根路径，Ctrl+F5 强刷即可看到画面"
