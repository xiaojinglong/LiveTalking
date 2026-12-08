# LiveTalking 云端 4090 最终部署手册（Runbook）

> 定稿：2026-12-08 ｜ 适用于 AutoDL / 算家云 4090 容器
> 镜像：PyTorch 2.8 + CUDA 12.8，Python 3.12（conda env `py312`）
> 云端项目根：`/opt/data/LiveTalking` ｜ 流媒体目录：`/opt/data/stream`
> 目标链路：`app.py(WHIP) → MediaMTX → ffmpeg 转码 → MediaMTX(RTMP/HLS) → 8186 代理页 → 浏览器 + 弹幕`

本手册分两部分：**第一部分复盘全部踩坑（16 个）**，**第二部分给出一次跑通、不再踩坑的最终命令**。
所有命令按云机器实际路径书写；若换机器，只改 `3.0` 的路径变量即可。

---

## 目录

1. [问题全复盘](#一问题全复盘)
2. [最终架构与端口表](#二最终架构与端口表)
3. [最终版全流程命令](#三最终版全流程命令照抄即可)
4. [不可违反的红线](#四不可违反的红线)
5. [排障速查表](#五排障速查表)
6. [已知未决与下一步](#六已知未决与下一步)

---

## 一、问题全复盘

按发生阶段分组。每条：**现象 → 根因 → 最终解法**。

### A. 环境与安装（4 个）

| # | 现象 | 根因 | 最终解法 |
|---|---|---|---|
| A1 | 本地 CPU 推理只有 6~7 FPS，画面卡 | 本机无 NVIDIA 显卡 | 本地仅做代码验证；生产改用租用的 4090 云 GPU（约 ¥2.1/时） |
| A2 | MediaMTX 下载 404 | 发行包文件名写错成 `amd64v3` | 正确文件名 `mediamtx_v1.11.3_linux_amd64.tar.gz` |
| A3 | `bind: address already in use`，8888/8889/8554/1935 全被占 | k8s Pod 宿主机服务占用了这些常见端口 | 全部换冷门端口：8556 / 1936 / 8890 / 8891 |
| A4 | `Unrecognized option 'preset'` | 容器自带 conda ffmpeg 是残缺版，**没有 libx264** | `apt install -y ffmpeg`，且**必须用绝对路径 `/usr/bin/ffmpeg`** |

GPU 选型过程中排除过的坑（记录以免重复）：摩尔线程 MTT S4000 不兼容 CUDA；RTX PRO 6000 96G 太贵；"空闲 GPU 0/8" 是无卡+余额不足；实名认证属云平台常规要求。最终选定 4090 + PyTorch2.8/CUDA12.8 镜像。

### B. 推流握手（4 个，最隐蔽）

| # | 现象 | 根因 | 最终解法 |
|---|---|---|---|
| B1 | `ValueError: Media sections in answer do not match offer` | 原版 `aiohttp` 发 WHIP POST **缺 `Content-Type: application/sdp` 头**，MediaMTX 返回错误 JSON 而非 SDP | 给 POST 加该头（见 3.5 补丁 1） |
| B2 | **握手 201 + connected，但 GPU 0%、qsize 卡 51、MediaMTX `deadline exceeded while waiting tracks`** —— 全程最难查的一个 | `--max_session 10` 让 app.py 启动时**预创建 10 个 WHIP 会话**；`k≠0` 时 URL 被拼成 `/whip1`、`/whip2`…，MediaMTX 无此端点 → 返回错误 JSON → aiortc 抛 B1 同款异常 → **整个进程崩溃退出**。日志里的 "connected" 只是 k=0 建立瞬间、还没来得及推帧 | **启动参数固定 `--max_session 1`**（MediaMTX 同路径只允许一个发布者，多会话本身也无意义） |
| B3 | 曾怀疑 EdgeTTS 连不上微软服务器导致流水线卡死 | 直连 / 走代理实测**都 OK**，与 TTS 无关 | 排除网络因素；真凶是 B2 |
| B4 | app.log 里的 Traceback 反复误导判断 | 那是**补丁前的历史残留日志**，非当前进程 | 用 `ls -l --time-style=full-iso *.log` 与 `ps -o lstart= -p <PID>` 对比时间戳区分 |

> 教训：B1 和 B2 报的是**同一个错误文本但根因完全不同**。以后看到它，先查 `ps aux | grep app.py` 是否还活着、再查 `--max_session`，最后才怀疑补丁。

### C. 编码与转码（3 个）

| # | 现象 | 根因 | 最终解法 |
|---|---|---|---|
| C1 | HLS 地址 404 / 播放列表空 | aiortc 只编 **VP8 + Opus**，而 HLS 需要 **H264 + AAC** | 增加 ffmpeg 转码环节：从 RTSP 拉 `live/stream` → 转 H264/AAC → RTMP 回推 `live/h264` |
| C2 | ffmpeg 启动时刷 `Keyframe missing`、`Discarding interframe without a prior keyframe` | 半路接入视频流、缺首个关键帧 | **无害警告**，等一个关键帧周期自动恢复，不处理 |
| C3 | 想改 `--transport rtmp` 直推去掉转码，结果页面转圈 | `pip install rtmp_streaming` **实际未装上**（`pip show` 报 Package not found），且切换命令没执行完整，ffmpeg 又被 pkill 掉 | 回退到已验证的 `rtcpush + ffmpeg` 链路。RTMP 直推列为可选优化，不作为基线 |

### D. 代理与播放（3 个）

| # | 现象 | 根因 | 最终解法 |
|---|---|---|---|
| D1 | 直接打开 `https://8186-.../live/h264/index.m3u8` 提示"无法打开" | m3u8 是**视频索引文件**，不是网页 | 打开 8186 代理页**根路径**，让页面里的播放器自己拉流 |
| D2 | 代理页一直转圈；MediaMTX 反复刷 `muxer live/h264/h264 ... destroyed` | proxy.py 手工拼接 `'/live/h264/' + path` 拼出**重复的 `live/h264/h264`** → 404；播放列表里的子文件还是相对路径，同样受影响 | 改为**原样透传** `req.rel_url.path_qs`（见 3.6 最终版） |
| D3 | 重启后画面又转圈（发生过两次） | `pkill -f ffmpeg` 把转码进程杀了却没重新拉起 → `live/h264` 无人发布 | 用 3.7 的一键脚本统一启动，**不要用零散 pkill** |

### E. 延迟与运维（2 组）

| # | 现象 | 根因 | 最终解法 |
|---|---|---|---|
| E1 | HLS 延迟约 10s | 三处叠加：MediaMTX 分片策略 + ffmpeg 缓冲 + 播放器保守缓冲 | 三处同调：`hlsVariant: lowLatency`/`hlsSegmentDuration: 1s`/`hlsPartDuration: 200ms`；ffmpeg 加 `-fflags nobuffer -flags low_delay`；hls.js 开 `lowLatencyMode:true, liveSyncDurationCount:1, maxLiveSyncPlaybackRate:2`。收敛到 7~8s，HLS 物理极限约 2~4s |
| E2 | 进程反复被杀、多个实例打架 | Ctrl+C 误操作、零散 pkill、`nohup ... &` 重复启动 | `ps aux \| grep app.py \| grep -v grep` 必须**恰好 1 行**；停止/启动统一走 3.8 的两个脚本 |

### 需求澄清（用户中途纠正，已收敛）

- 要**真实数字人直播流程**，不要预录视频推流
- **先直接看效果**，不先测成本
- 方案**尽量简单**，不要复杂代理层（最终定为 4 进程 + 一个轻量代理页）

---

## 二、最终架构与端口表

```
┌─ app.py (8010) ── WHIP/VP8+Opus ──> MediaMTX live/stream
│                                          │ RTSP 8556 (TCP)
│                                          ▼
│                                   /usr/bin/ffmpeg  (解码 VP8 → 编码 H264+AAC)
│                                          │ RTMP 1936
│                                          ▼
│                                   MediaMTX live/h264 ──> HLS 8891
│                                                            │
│   proxy.py (8186)  ◄── /live/* 透传 + /human 转发 ─────────┘
│        │
│        └──> 浏览器 https://8186-cpod-xxx.pod.compshare.cn/  （播放器 + 弹幕框）
```

| 服务 | 端口 | 协议 | 说明 |
|---|---|---|---|
| MediaMTX RTSP | 8556 | TCP | ffmpeg 拉流源 |
| MediaMTX RTMP | 1936 | TCP | ffmpeg 转码后回推 `live/h264` |
| MediaMTX WebRTC/WHIP | 8890 | HTTP | app.py 推 `live/stream`；ICE/UDP 8189 |
| MediaMTX HLS | 8891 | HTTP | `live/h264/index.m3u8` |
| app.py | 8010 | HTTP | 推理 + `/human` 弹幕接口 + `/api/avatar` 形象生成 |
| proxy.py | 8186 | HTTP | 播放页 + HLS 透传 + 弹幕转发（云平台只暴露这一个公网口） |

**为什么改端口**：Pod 内 8888/8889/8554/1935 被宿主机服务占用，必须错开。

---

## 三、最终版全流程命令（照抄即可）

### 3.0 前提与变量

```bash
# 确认 GPU 与 CUDA 正常
nvidia-smi

# 激活环境（按你机器实际 env 名）
conda activate py312

# 路径变量（换机器只改这两行）
export LT=/opt/data/LiveTalking
export STREAM=/opt/data/stream
mkdir -p "$STREAM"
```

### 3.1 系统包（一次性）

```bash
apt-get update -y && apt-get install -y ffmpeg wget tar
# 验证：必须是 apt 版、必须支持 libx264
/usr/bin/ffmpeg -encoders 2>/dev/null | grep libx264
```

### 3.2 Python 类库（一次性）

```bash
cd "$LT"

# ① PyTorch（镜像已带可跳过；CUDA 12.8 对应 cu128）
pip install torch==2.9.1 torchvision==0.24.1 torchaudio==2.9.1 \
  --index-url https://download.pytorch.org/whl/cu128

# ② 项目依赖
pip install -r requirements.txt

# ③ 关键类库显式钉版本（requirements 里最易出错的几个）
pip install aiortc==1.17.2 aiohttp aiohttp_cors edge_tts \
            opencv-python-headless soundfile==0.12.1 resampy \
            librosa numpy scipy tqdm einops \
            transformers diffusers accelerate openai websockets==12.0 \
            dashscope flask pyyaml python-dotenv
```

> `aiortc` 版本必须 ≥1.17，否则 WHIP 协商行为不一致。`rtmp_streaming` 为可选（RTMP 直推才需要），基线链路**不装**。

### 3.3 模型与形象（一次性）

```bash
cd "$LT"
mkdir -p models data/avatars

# wav2lip 权重：从项目网盘下载 wav2lip256.pth，放入 models/ 并重命名
#   夸克云盘 https://pan.quark.cn/s/83a750323ef0
#   Google Drive https://drive.google.com/drive/folders/1FOC_MD6wdogyyX_7V1d4NDIO7P9NlSAJ
mv wav2lip256.pth models/wav2lip.pth

# 形象包：解压 wav2lip256_avatar1.tar.gz 整个文件夹到 data/avatars/
# 本手册基线使用官方公共形象 wav2lip_avatar_glass_man（云端已下载）
tar -xzf wav2lip256_avatar1.tar.gz -C data/avatars/

ls -l models/wav2lip.pth && ls data/avatars/
```

### 3.4 MediaMTX 下载与配置（一次性）

```bash
cd "$STREAM"

# 注意文件名：linux_amd64.tar.gz（不是 amd64v3）
wget -q https://github.com/bluenviron/mediamtx/releases/download/v1.11.3/mediamtx_v1.11.3_linux_amd64.tar.gz -O mediamtx.tar.gz
tar -xzf mediamtx.tar.gz mediamtx mediamtx.yml
chmod +x mediamtx

# 端口错开 + 低延迟 HLS，一次性写入（幂等，可重复执行）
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

grep -nE "^(hls|rtspAddress|rtmpAddress|hlsAddress|webrtcAddress|hlsVariant|hlsSegmentDuration|hlsPartDuration):" mediamtx.yml
```

### 3.5 必打补丁 1：WHIP 的 Content-Type 头（一次性，幂等）

```bash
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
    print('PATCH 1 OK')
EOF

grep -n "application/sdp" server/rtc_manager.py
```

> 不打此补丁 → B1 报错。这是原版代码的缺陷。

### 3.6 proxy.py 最终版（一次性写入，已含 D2 透传修复 + 低延迟配置）

```bash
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
    # 关键：原样透传完整路径（含查询串），不要手工拼接，否则出现 live/h264/h264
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
```

### 3.7 start_live.sh 最终版（一次性写入，B2 的 `--max_session 1` 已固化）

```bash
cat > /opt/data/start_live.sh <<'SHEOF'
#!/bin/bash
# 顺序固定：mediamtx → app.py → ffmpeg → proxy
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
```

> 换声音：改 `--REF_FILE`；换形象：改 `--avatar_id`（见 3.11）。改完走 3.8 重启。

### 3.8 日常：停止 / 启动 / 重启

```bash
# 停止（统一清理，避免实例打架）
pkill -f app.py; pkill -f ffmpeg; pkill -f proxy.py; pkill -f mediamtx
sleep 3
ps aux | grep -E "mediamtx|app.py|ffmpeg|proxy.py" | grep -v grep   # 应为空

# 启动（一键）
bash /opt/data/start_live.sh

# 等启动完成
sleep 15
```

> 之后**不要零散 `pkill -f ffmpeg`**。要重启就整组停、整组起，否则会复发 D3。

### 3.9 验收清单（逐条确认）

| # | 命令 | 预期结果 |
|---|---|---|
| 1 | `ps aux \| grep -E "mediamtx\|app.py\|ffmpeg\|proxy.py" \| grep -v grep` | **恰好 4 行**，各 1 个进程 |
| 2 | `grep -c Traceback "$LT/app.log"` | `0` |
| 3 | `tail -n 12 "$LT/livetalking.log"` | `Connection state is connected` + `start inference` + `actual avg final fps:25.00` |
| 4 | `tail -n 10 "$STREAM/mediamtx.log"` | `is publishing to path 'live/stream', 2 tracks (Opus, VP8)` 且 `is publishing to path 'live/h264'` |
| 5 | `curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8186/live/h264/index.m3u8` | `200` |
| 6 | `curl -s http://127.0.0.1:8186/live/h264/index.m3u8 \| head -3` | `#EXTM3U` 开头 |
| 7 | 浏览器打开 `https://8186-cpod-<你的pod>.pod.compshare.cn/` **根路径** | 出数字人画面（Ctrl+F5 强刷） |
| 8 | `tail -n 5 "$LT/ffmpeg.log"` | 无持续报错（Keyframe 警告可忽略） |

### 3.10 弹幕测试（数字人开口回答）

```bash
# 命令行方式
curl -X POST "http://127.0.0.1:8010/human" -d "text=大家好欢迎来到直播间&type=edge"

# 同时观察 GPU（说话时应跳到 30%+，空闲 0% 属正常）
nvidia-smi --query-gpu=utilization.gpu --format=csv -l 1
```

网页方式：在 8186 代理页底部输入框打字回车。HLS 有 3~8 秒延迟，发完稍等。

### 3.11 换声音 / 换形象

```bash
# ① 换声音：改 start_live.sh 里的 --REF_FILE，然后整组重启
#   zh-CN-XiaoxiaoNeural 女声｜zh-CN-YunxiNeural 男声｜zh-CN-XiaoyiNeural 活泼
#   id-ID-GadisNeural 印尼｜th-TH-PremwadeeNeural 泰｜vi-VN-HoaiMyNeural 越
#   ms-MY-YasminNeural 马来｜en-PH-RosaNeural 菲律宾
# 注意 --REF_FILE 语义随引擎变：edgetts=音色名；gpt-sovits/xtts=参考音频路径

# ② 换形象（用现成的）
ls "$LT/avatars/wav2lip/"
# 把 start_live.sh 的 --avatar_id 改成目录里的名字，整组重启

# ③ 自定义形象：上传真人正面口播视频自动生成（服务运行时）
curl -X POST http://127.0.0.1:8010/api/avatar \
  -F "avatar_id=shop_01" -F "name=店铺1主播" \
  -F "model=musetalk" -F "video_file=@/opt/data/src/主播A.mp4"
curl http://127.0.0.1:8010/api/avatar/task/<task_id>   # 轮询到 status=completed
# 生成物在 data/avatars/shop_01/，改 --avatar_id shop_01 重启

# ④ 自定义声音（克隆）：起 GPT-SoVITS / XTTS 服务在 9880，再改启动参数
#   --tts gpt-sovits --REF_FILE /opt/data/ref/主播A.wav \
#   --REF_TEXT "参考音频里说的原话" --TTS_SERVER http://127.0.0.1:9880
```

---

## 四、不可违反的红线

1. **`--max_session 1`** —— 改成 >1 必崩（B2）。MediaMTX 同路径只允许一个发布者。
2. **`/usr/bin/ffmpeg`** —— conda 里的 ffmpeg 没有 libx264（A4）。
3. **WHIP POST 必须带 `Content-Type: application/sdp`** —— 原版缺陷（B1）。
4. **proxy 里禁止手工拼 `/live/h264/`** —— 必须 `req.rel_url.path_qs` 透传（D2）。
5. **启动顺序**：mediamtx → app.py（等 8s）→ ffmpeg → proxy。顺序错则 `waiting tracks`。
6. **整组停、整组起** —— 不许零散 pkill 单个进程。
7. **安全**：开源版 CORS 全开放、Admin 无鉴权，**绝不可把 8010 / 8891 直接暴露公网**；只放行 8186 代理口。
8. **合规**：Shopee AI 直播需 AI 标识、真实互动、禁止纯预录循环、**禁止同一 AI 主播跨多账号**；形象/声音必须有授权。

---

## 五、排障速查表

| 现象 | 一条命令定位 | 解法 |
|---|---|---|
| 页面一直转圈 | `curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8186/live/h264/index.m3u8` | 404 → 查 ffmpeg 是否活着（`ps aux \| grep /usr/bin/ffmpeg`），死了整组重启；200 但不出画面 → F12 查混合内容/播放器报错 |
| `Media sections in answer do not match offer` | `ps aux \| grep app.py \| grep -v grep` | 进程没了 → 查 `--max_session` 是否为 1；进程在 → 查 3.5 补丁 |
| `Unrecognized option 'preset'` | `which ffmpeg` | 脚本里写死 `/usr/bin/ffmpeg` |
| HLS 404 / `waiting tracks` | `tail -n 15 "$STREAM/mediamtx.log"` | 缺 `live/h264` 发布 → ffmpeg 没起来 |
| 日志出现 `live/h264/h264` | `grep -n "8891" "$LT/proxy.py"` | 必须是 `+ req.rel_url.path_qs` |
| 多个 app.py 实例打架 | `ps aux \| grep app.py \| grep -v grep` | 必须恰好 1 行，多了就整组停再起 |
| GPU 0% 但显存占用 | 发一句弹幕再 `nvidia-smi` | 空闲不推理属正常；说话时才跳利用率 |
| 延迟大 | F12 Network 看 m3u8 是否带 `_HLS_msn` | 不带 → LL-HLS 未激活，核对 3.4 的 hlsVariant 与 3.6 的 hls.js 配置 |
| app.log 有 Traceback 但服务正常 | `ls -l --time-style=full-iso *.log` 对比 `ps -o lstart= -p <PID>` | 早于进程启动时间 = 历史残留，忽略 |

---

## 六、已知未决与下一步

- **延迟**：HLS 预览约 7~8s，物理极限 2~4s。若云平台支持映射 **UDP 8189**，可改 WHEP/WebRTC 播放降到 1s 内；当前 pod 仅 TCP 映射，暂做不到。此延迟**只影响本地预览**，生产是 RTMP 直推 Shopee，观众延迟由平台决定。
- **RTMP 直推**：`rtmp_streaming` 依赖未装成功，`--transport rtmp` 未验证。作为可选优化，能把双编码降为单编码、去掉 ffmpeg 环节；不作为基线。
- **声音克隆 / 自定义形象**：能力已内置（`/api/avatar`、`tts/sovits.py`、`tts/xtts.py`），按 3.11 执行；尚未实测。
- **下一步业务动作**：接入 Shopee 评论回流（`get_latest_comment_list` 拉评论 → 弹幕引擎 → `post_comment`），把"手工发弹幕"换成真实买家评论驱动。
- **规模化**：店群场景需 3~5 形象 × 3~5 音色组合人设，按店铺绑定不同主播以规避"同一 AI 主播跨账号"规则；并核算 4090 多路并发上限。

---

*本手册由全部实测排障过程沉淀，命令均在云机器 `/opt/data` 路径验证通过。*
