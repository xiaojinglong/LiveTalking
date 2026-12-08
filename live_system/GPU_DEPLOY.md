# GPU 租用部署 LiveTalking 多并发试点方案

> 目标：租 1 张 RTX 4090，跑 10 路并发数字人直播，实测真实成本（帧率/显存/费用），验证店群规模自建路线是否成立。
> 预算：按量计费约 2 元/小时，7×24 跑 3 天 ≈ 150 元。先充 200 元足够。

---

## 一、租用步骤（以 AutoDL 为例，约 10 分钟）

1. 打开 https://www.autodl.com 注册并**实名认证**（必做，否则无法访问实例）
2. 充值 200 元（支付宝）
3. 「算力市场」筛选：
   - GPU：**RTX 4090 / 24G 显存**（约 1.98~2.2 元/小时）
   - 计费模式：**按量计费**（先用按量，POC 通过后再转包月约 1100~1400 元/月）
   - 地区：选显示"有余量"的即可
   - 镜像：选 **PyTorch 2.x + CUDA 12.x** 基础镜像
4. 创建实例 → 进入 JupyterLab 或用 SSH 终端

备选平台（更便宜 10% 左右，可对比）：晨涧云、极智算。

> ⚠️ AutoDL 是容器实例，适合 POC。转生产 7×24 时再评估包月专用实例或 GPU 托管整机（后续再定，先跑通再说）。

---

## 二、部署命令（SSH/JupyterLab 终端里整段执行）

```bash
# 1. 装在数据盘（实例释放数据也保留）
cd /root/autodl-tmp
git clone https://github.com/lipku/LiveTalking.git
cd LiveTalking

# 2. 安装 GPU 版依赖（注意是 cu 版，不是 CPU 版）
pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu124
pip install -r requirements.txt

# 3. 下载模型和形象（国内走 hf-mirror 加速）
export HF_ENDPOINT=https://hf-mirror.com
mkdir -p models data/avatars
wget -O models/wav2lip.pth https://hf-mirror.com/shibing624/ai-avatar-wav2lip/resolve/main/wav2lip.pth
wget -O data/wav2lip_avatar_glass_man.zip https://hf-mirror.com/shibing624/ai-avatar-wav2lip/resolve/main/wav2lip_avatar_glass_man.zip
python -c "import zipfile; zipfile.ZipFile('data/wav2lip_avatar_glass_man.zip').extractall('data/avatars')"

# 4. 启动：关键参数 max_session=10（10 路并发）、batch_size 适当调大
python app.py --transport webrtc --model wav2lip \
  --avatar_id wav2lip_avatar_glass_man \
  --batch_size 8 --max_session 10 --listenport 8010
```

（模型文件也可以从本机 D:/www/LiveTalking 直接上传：AutoDL 控制台有 JupyterLab 拖拽上传和网盘中转，模型 400MB + 形象包，几分钟传完，可跳过第 3 步。）

---

## 三、10 路并发压测（本机内验证，绕开网络限制）

> 注意：AutoDL 容器对外不开放 UDP 端口，浏览器直连 WebRTC 可能不通。
> **先在容器内部压测并发能力**（本地回环 UDP 可用），推流验证走 RTMP（见第四节）。

```bash
# 另开一个终端，跑 10 个并发 WebRTC 会话客户端（本地回环）
pip install aiohttp
python - <<'PY'
import asyncio, aiohttp, json
from aiortc import RTCPeerConnection, RTCSessionDescription

async def one_session(i, stats):
    pc = RTCPeerConnection()
    pc.addTransceiver('audio', direction='recvonly')
    pc.addTransceiver('video', direction='recvonly')
    frames = {'v': 0, 'a': 0}
    @pc.on('track')
    def on_track(track):
        async def eat():
            while True:
                await track.recv()
                frames[track.kind[0]] += 1
        asyncio.ensure_future(eat())
    await pc.setLocalDescription(await pc.createOffer())
    async with aiohttp.ClientSession() as s:
        async with s.post('http://127.0.0.1:8010/offer', json={
            'sdp': pc.localDescription.sdp, 'type': pc.localDescription.type,
            'avatar': 'wav2lip_avatar_glass_man'}) as r:
            ans = await r.json()
        sid = ans['sessionid']
        await pc.setRemoteDescription(RTCSessionDescription(sdp=ans['sdp'], type=ans['type']))
        async with s.post('http://127.0.0.1:8010/human', json={
            'sessionid': sid, 'text': f'第{i}路测试，这款商品今天有优惠，欢迎咨询。',
            'type': 'echo', 'interrupt': False}) as r:
            pass
    stats[i] = frames
    return pc, sid

async def main():
    stats = {}
    pcs = []
    for i in range(10):
        pc, sid = await one_session(i, stats)
        pcs.append(pc)
        print(f'session {i} up, sid={sid}')
    await asyncio.sleep(30)   # 跑 30 秒采样
    for i, f in stats.items():
        print(f'session {i}: video {f["v"]/30:.1f} fps, audio {f["a"]/30:.1f} fps')
    for pc in pcs: await pc.close()

asyncio.run(main())
PY
```

同时另开终端观察资源：

```bash
watch -n 2 nvidia-smi      # 显存占用、GPU 利用率
```

### 压测通过标准

| 指标 | 目标 |
|---|---|
| 每路视频帧率 | ≥ 20 fps（wav2lip 在 4090 上通常能到 25） |
| 显存占用 | 10 路合计 < 20G（wav2lip 很轻，一般 3~6G） |
| 会话无掉线 | 10 路同时在线 30 分钟无断开 |
| 口型音画同步 | 抽查无明显漂移 |

- 如果 fps 达标、显存富余 → 可加 `--max_session 15` 继续测，把单卡并发上限摸出来
- 如果 fps 不足 → 换 `--model ultralight`（更轻的多并发模型）重测

---

## 四、RTMP 输出验证（对接你的推流链路）

单机压测通过后，验证推流出口。你的 Shopee 推流链路已有，这里先推到你的流媒体中转：

```bash
# 安装 RTMP 推流依赖（requirements 里没有，需单独装）
pip install rtmp_streaming
# 启动时改用 rtmp 传输模式（地址换成你自己的接收服务器）
python app.py --transport rtmp --model wav2lip \
  --avatar_id wav2lip_avatar_glass_man \
  --max_session 10 --listenport 8010
# 然后调 human 接口时带 rtmp 推流参数（见 docs/api.md 的 rtmp 部分）
```

先用 1 路验证：推流稳定 → 音频是 AAC → 你方转推 Shopee 成功 → 再开 10 路。

---

## 五、成本记账表（跑完填）

| 项目 | 数值 |
|---|---|
| 单卡每小时费用（元） | |
| 实测单卡并发路数（fps≥20 的上限） | |
| 每路每小时费用（÷） | |
| 每路每月费用（×24×30） | |
| 显存余量（还能加几路） | |

**判断标准：每路每月 ≤ 300 元，且连续 3 天 7×24 无人工干预不崩，试点即成功** → 下一步规划 10 卡集群 + 按店铺分配形象/音色的调度设计。

---

## 六、风险提醒（POC 阶段就要验证的合规项）

- 店群小批量（5~10 店）先用**不同形象 + 不同音色 + 不同话术**差异化，观察 Shopee 风控 3~7 天
- AI 直播资格、AI 标识、禁纯预录循环这三条 Shopee 红线，试点店铺必须全部满足
- EdgeTTS 是微软免费接口，生产规模大量调用可能被限流——转生产前测 CosyVoice 自部署（同一张卡可顺带跑）
