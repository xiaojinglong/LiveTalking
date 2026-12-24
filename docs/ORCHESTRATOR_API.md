# 编排端对接说明（执行端网关 v1）

> **正式接口契约**：标准 API 参考（全部接口的请求/返回字段、事件模型、错误码）见 `docs/EXECUTOR_API.md`，机器可读 OpenAPI 3.0 定义见 `docs/executor_api.openapi.yaml`。本文档保留素材规格、AI 视频提示词、画质调优与运维补充说明。

执行端只做「安全接收 → 渲染 → 推流」，所有业务数据（商品、话术、脚本、形象/音色映射、素材、Shopee 凭据、评论问答、断点）均由编排端保管与决策。

## 1. 连接与鉴权

- 网关地址：执行端 `127.0.0.1:8020`（仅 loopback，禁止裸公网）。
- 鉴权：所有请求必须带 `X-Gateway-Token: <TOKEN>`，无 token 返回 403。
- 当前 token 位于执行端私有文件 `/opt/data/LiveTalking/data/private/gateway_token`（0600，未进仓库）。
- **跨机对接方式**（二选一，禁止直接暴露 8020 到公网）：
  ```bash
  # 方式 A：编排端 SSH 隧道（推荐，执行端不开入站端口）
  ssh -N -L 18020:127.0.0.1:8020 gpu
  # 编排端访问 http://127.0.0.1:18020
  ```
  方式 B：同 VPC 内 mTLS 反向代理，TLS 终止后转发到 127.0.0.1:8020。

## 2. 接口清单

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/health` | 健康检查、当前纳管店铺 |
| POST | `/v1/shops` | `start` / `stop` / `update` / `list` |
| POST | `/v1/command` | `speak` / `action` / `interrupt` |
| POST | `/v1/assets` | 形象/动作包同步（https 签名 URL + sha256，已打好包时用） |
| POST | `/v1/assets/build` | **上传原始 MP4 或参考录音 → 生成形象/动作包/音色素材**（异步任务，推荐） |
| POST | `/v1/assets/jobs` | 查询素材生成任务（`get` / `list`），也可 `GET /v1/assets/jobs/{job_id}` |
| GET | `/v1/assets/contact/{asset_id}` | 获取带帧号的抽帧联系表（标定动作帧号用） |
| GET | `/v1/events` | 事件 SSE（可选 `?shop_id=`） |

响应统一为 `{"code": 0, "msg": "ok", "data": ...}`；错误为 HTTP 4xx/5xx + `{"code": -1, "msg": "..."}`。

### 2.1 开播一家店 `POST /v1/shops`

```json
{
  "action": "start",
  "shop_id": "shop_b",
  "avatar": "wav2lip_avatar_lady",
  "refaudio": "en-US-JennyNeural",
  "action_pack": {
    "avatar": "wav2lip_host_action33_20261215",
    "bounds": [124, 182, 400, 516],
    "lower_start": 446,
    "step": 1
  },
  "run_id": "run_20261223_shop_b_01",
  "callback_url": "https://orchestrator.example.com/live/events",
  "callback_token": "<编排端回调密钥>",
  "stream_config": {
    "session_id": 29162170,
    "allow_status": [0],
    "domain_id": 23,
    "allow_production": true,
    "credential": { "response": { "...": "完整 Shopee session JSON" } }
  }
}
```

- `avatar`：形象包 ID。执行端先查本地 `data/avatars/<id>`，再查缓存 `data/cache/avatars/<id>`；不同店配不同 `avatar` 即不同数字人形象（模型只加载一份）。
- `refaudio`：EdgeTTS 音色名，如 `en-US-JennyNeural`、`en-US-AriaNeural`、`th-TH-PremwadeeNeural`。**实际配音由此字段决定**，编排端自己记录的 voice 字段必须下发到这里才生效。
- `action_pack`：拿放动作包；不传或 `null` 表示该店空手讲解。动作包必须与当前形象机位/尺寸一致。
- `stream_config`：Shopee 推流凭据，**只在内存持有、不落盘、不进日志**；`credential` 必须是完整 Shopee session 响应 JSON（含 `response.stream_url_list[].push_url/push_key`）。网关会用 `shopee_relay.parse_destination` 同步校验，非法凭据立即返回 400。
- `callback_url`：事件 Webhook 地址（必须 https；同机联调可设 `LIVE_ALLOW_HTTP_CALLBACK=1`）。事件 POST 时带 `X-Orchestrator-Token: <callback_token>`。

### 2.2 热更新 `{"action":"update", ...}`

- 改 `refaudio`：立即生效，不中断画面。
- 改 `avatar` 或 `action_pack`：自动 `stop → start` 重建该店会话（约数秒中断，relay 自动重连）。
- 改 `stream_config`：凭据热更新，立即生效，不落盘。
- 改 `callback_url` / `callback_token` / `run_id`：立即生效。

### 2.3 下发指令 `POST /v1/command`

所有指令需带 `shop_id`、`cmd`、`request_id`（幂等键，重复提交直接返回 `{"duplicate": true}`，不会重复播）。

```json
{"shop_id":"shop_b","cmd":"action","action":"lift","sku_id":"SKU-02","request_id":"b-r1-a1","run_id":"run_01"}
{"shop_id":"shop_b","cmd":"speak","text":"Let me show you this power bank.","sku_id":"SKU-02","request_id":"b-r1-s1","run_id":"run_01"}
{"shop_id":"shop_b","cmd":"interrupt","request_id":"b-r1-i1","run_id":"run_01"}
```

- `speak`：`text` 1–1000 字符；可选 `sku_id` 更新该店「当前讲解商品」；可选 `interrupt: true` 插队（先清空当前队列）；可选 `tts: {"ref_file": "..."}` 单句覆盖音色。
- `action`：`action` 仅 `lift` / `lower`；**强校验 `sku_id` 必须与最近一次 `speak` 的 `sku_id` 一致**，否则返回 409 并回传 `action_error`（防止手持实物与讲解商品不一致）。
- 建议按现有已验证时序：**发 `action(lift)` 与 `speak` 并行，等 `status:end` 与 `action_done` 两个回执都到齐再推进下一条**；换 SKU 前必须先 `lower` 回空手待机。

### 2.4 事件消费（二选一或同时）

**Webhook**（推荐，编排端提供 `callback_url`）：事件产生即 POST，带 `X-Orchestrator-Token`。

**SSE**：`GET /v1/events?shop_id=shop_b`，带 `X-Gateway-Token`，每条为 `data: {...}\n\n`，15 秒无事件发 keepalive。

事件格式（引擎原始字段已展平到顶层）：

```json
{"event":"status","shop_id":"shop_b","run_id":"run_01","request_id":"b-r1-s1","status":"end","sku_id":"SKU-02","ts":1798021962}
{"event":"action","shop_id":"shop_b","run_id":"run_01","request_id":"b-r1-a1","status":"action_done","sku_id":"SKU-02"}
{"event":"action","shop_id":"shop_b","status":"action_error","reason":"sku_mismatch","request_id":"b-r1-a2"}
{"event":"heartbeat","shop_id":"shop_b","speaking":true,"relay_up":true,"ts":1798021962}
```

引擎 `status` 为 `start` / `end`；动作回执为 `action_done` / `action_error`。心跳每 10 秒一次，含 `relay_up`（Shopee 推流是否健康）。

### 2.5 素材同步 `POST /v1/assets`

形象包/动作包不必拷进执行端机器，由编排端统一托管：

```json
{"asset_id":"host_lady_v1","kind":"avatar","url":"https://cdn.example.com/host_lady_v1.zip","sha256":"<64位十六进制>"}
```

- `url` 必须 https（可带限时签名参数）；可设 `LIVE_ASSET_HOSTS` 限定下载域名白名单。
- zip 内容须包含 `coords.pkl`、`full_imgs/`、`face_imgs/`（两目录帧数一致；帧文件名按数字排序）；支持包内多一层目录。
- 执行端下载后校验 sha256、防路径穿越、校验帧数，再缓存到 `data/cache/avatars/<asset_id>`；缓存淘汰 LRU（默认保留 8 套）。
- 同步成功后即可在 `start` / `update` 中把 `asset_id` 作为 `avatar`（或 `action_pack.avatar`）使用。

### 2.6 素材生成接口（编排端只录视频，不碰内部格式）

编排端**无需自己拆帧、算人脸坐标或打 zip**：把原始 MP4 推给执行端，执行端按与 `genavatar.py` 完全一致的格式生成 `full_imgs/` + `face_imgs/` + `coords.pkl`，校验后直接放进素材缓存，生成成功即可用 `asset_id` 开播。

**方式 A：multipart 直接上传（最省事）**

```bash
curl -X POST http://127.0.0.1:18020/v1/assets/build \
  -H "X-Gateway-Token: <TOKEN>" \
  -F "asset_id=host_a_action_sku01" \
  -F "kind=action_pack" \
  -F "base_avatar=host_a_idle" \
  -F "video=@action_sku01.mp4"
```

**方式 B：JSON + https 签名 URL（大文件走对象存储，不占网关带宽）**

```json
{"asset_id":"host_a_idle","kind":"avatar",
 "url":"https://cdn.example.com/host_a_idle.mp4?sign=...","sha256":"<64位十六进制>",
 "img_size":256,"pads":[0,10,0,0],"sample_step":1}
```

返回一个异步任务（`202`）：`{"code":0,"data":{"job_id":"build_xxxx","status":"queued",...}}`。轮询结果：

```bash
curl -s -H "X-Gateway-Token: <TOKEN>" \
  -X POST http://127.0.0.1:18020/v1/assets/jobs \
  -d '{"action":"get","job_id":"build_xxxx"}'
# 或 GET /v1/assets/jobs/build_xxxx，list 用 {"action":"list","limit":20}
```

`status` 为 `queued` / `running` / `done` / `failed`，`done` 时 `result` 含 `frames`、`width`、`height`、`fps`、`source_fps`、`target_size`、`missing_face_frames`、`quality`、`warnings`、`contact_sheet_url`、`contact_step`。生成任务**串行执行**，避免人脸检测抢占直播 GPU；上传/下载视频 ≤ 300MB、最多 2000 帧，临时文件用完即删。

**可选归一化与质检参数**（专为 AI 生成视频/不同来源素材准备，录制视频不传也兼容）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `fps` | `25` | 目标帧率；按时间重采样，源 24/30/60fps 自动对齐到 25fps（24→25 会少量补帧，30/60→25 会丢多余帧） |
| `target_size` | 自动 | 目标尺寸 `"1080x1920"` / `"720x1280"` 或 `[1080,1920]`（等比缩放+居中裁剪）；不传则保持源视频尺寸。**传了 `base_avatar` 而未传时自动继承主形象尺寸**，AI 生成的 720×1280 / 1080×1920 动作视频无需手工缩放 |
| `trim_seconds` | `0` | 只取前 N 秒（按目标帧率截断）；AI 生成了 10 秒 idle 时传 `5` 直接截成 125 帧 |
| `strict` | `false` | `true` 时若 `warnings` 非空直接任务失败（适合编排端自动回炉重生成）；默认只回传警告 |

**质检字段 `quality` / `warnings`**（`result` 与 `manifest.json` 内都有）：`face_width_ratio_mean/min`（脸宽占画面比，均值 < 16% 或个别帧 < 10% 告警）、`frame_diff_mean/p95`（帧间差异，idle 视频 >0.02 或 p95>0.06 告警「不够静止」）、`brightness_jump_mean/p95`（相邻帧亮度跳变，均值 >0.008 或 p95>0.025 告警「亮度闪烁」）、`face_box_jitter_mean`（人脸框抖动）、`face_drift_mean`（上半脸外观漂移，>0.15 告警「人物/身份漂移」）。时长也会检查：avatar 建议 3~8 秒、action_pack 建议 8~35 秒。

**质量校验与动作帧号标定**：
- 默认要求**每一帧都能检测到正脸**，失败即任务 `failed` 并返回失败帧号列表（`face detection failed on N frames, first=[...]`，重录或重生成即可）；若确需放过，传 `allow_missing_face: true`，但缺失帧口型会失真。
- `img_size` 为人脸裁切边长，默认 `256`（与当前线上形象包一致，也是 `genavatar.py` 的 `--img_size`）；动作包必须与主形象包的 `img_size` 相同。动作包传 `base_avatar: "<主形象 asset_id>"` 时，执行端会把全图等比裁切到主形象尺寸，并强制校验全图与人脸裁切尺寸一致，避免 `start` 时加载失败。
- 生成后取 `GET /v1/assets/contact/{asset_id}`（带 token）得到带 `#帧号` 的抽帧联系表，据此数出 `bounds = [start, hold_start, hold_end, end]` 与 `lower_start`，再在 `POST /v1/shops` 中连同 `action_pack.avatar` 一起下发。需要更密的帧号可调 `contact_step`。

**录制要求**（与 `AVATAR_VIDEO_SPEC.md` 一致）：
- `kind=avatar`：竖屏、**建议 1080×1920（最低 720×1280）**、25fps、3~6 秒 MP4(H.264)，半身正脸、脸宽 ≥ 1/4 画面、全程静止、纯色背景均匀光。同店的形象包与动作包尺寸必须一致；旧的 544×960 素材仍可播放但属于标清，高清要求见 2.6.2。
- `kind=action_pack`：**同一主播/机位/服装/灯光/分辨率**，连续录「空手待机 → 拿起商品 → 持握展示 → 放回桌面 → 回到待机」约 20~25 秒，手与商品全程不挡脸。

#### 2.6.1 用 AI 生成视频充当源素材（文生视频 / 图生视频）

**结论：可以**。AI 生成的 MP4 与实拍走完全相同的 `/v1/assets/build`，执行端会按 `fps=25`、`target_size`（动作包默认继承主形象）自动归一化并做质检。但 AI 视频有几类**会直接导致失败或效果变差**的问题，编排端生成时必须约束：

| 硬约束（否则直接 `failed` 或告警） | 说明 |
|---|---|
| **每一帧都要有完整可见的正脸** | 手、商品、字幕、贴纸遮住脸，或人物转头/低头，都会让该帧人脸检测失败并按帧号报错；AI 生成拿放动作时最容易在「拿起瞬间」挡脸 |
| **脸要够大、正对镜头** | 均值脸宽 < 16% 告警，< 10% 单帧告警；生成时用半身近景，不要全身/远景 |
| **固定机位、无运镜、无切镜** | 镜头推拉/切镜头会产生帧间跳变，质检 `frame_diff`/`face_box_jitter` 告警，直播中表现为口型和画面抽搐 |
| **人物/服装/背景/光线稳定** | 身份或亮度漂移会触发 `face_drift`/`brightness_jump` 告警；同一店铺的形象包和动作包必须是**同一角色设定、同一服装、同一机位构图**（同一张角色参考图 + 同一场景描述），否则动作切换会跳变 |
| **视频里不要出现字幕/水印/画中画/多人物** | 会被当成人脸或污染 `face_imgs`；商品要保持一致（拿起的必须是所讲 SKU 的真实外观，不能 AI 自由发挥变形） |
| **格式** | MP4(H.264)、竖屏 9:16 最佳（横屏会被居中裁剪丢两侧）、5~15 秒，分辨率 544×960~1080×1920 均可（自动归一化）；音频轨无所谓，会被忽略 |

**建议的 AI 生成方式**：用「角色图 + 场景/动作提示词」的图生视频（首帧参考图固定角色与背景），并锁定 seed；`kind=avatar` 录 5 秒站立待机，`kind=action_pack` 录 15 秒固定时间轴动作。

- **avatar 提示词模板**（5 秒）：`<角色描述>，半身近景，正面看向镜头，站在<纯色背景>前，全程静止不动，嘴唇自然闭合，双手自然垂放，固定机位，无运镜，无字幕，竖屏 9:16，真实摄影质感`
- **action_pack 提示词模板**（15 秒，严格按时间轴，便于用固定公式标 bounds）：`同一角色，同一服装，同一纯色背景，固定机位。0-2 秒空手站立待机；2-3.5 秒伸手拿起桌上的<商品名>；3.5-10 秒持握商品在胸前展示、手不遮挡脸部；10-11.5 秒把商品放回桌面；11.5-15 秒收回手回到空手待机。全片正脸清晰可见，无镜头切换，无字幕，竖屏 9:16`
- 若 AI 模型支持精确秒数控制且输出了 15 秒：归一化后 25fps 共 375 帧，可直接下发 `bounds:[50,88,250,288]`、`lower_start:250`（对应时间点 2.0s / 3.5s / 10.0s / 11.5s，帧号 = 秒数 × 25）。AI 时间控制不精确时，仍以 `/v1/assets/contact/{asset_id}` 联系表核对后再填或微调。
- 建议编排端上传时带 `strict:true`：AI 生成不合格直接 `failed` 并回传具体原因（如 `brightness flicker detected`、`face missing on N frames`），由其自动重试/换 seed，而不是把坏素材塞进直播。
- **能力边界**：执行端只负责把视频变成可用素材，不负责判断「商品外观是否与 SKU 一致」；AI 生成拿放动作时商品形变是常见问题，需编排端用首帧/尾帧参考图或人工抽检把关（可用联系表抽检）。另外 AI 生成的 idle 每帧也可能有细微抖动，`quality` 指标会记录，threshold 只是启发式提示，不能替代抽检。

云端实测（4090，`/v1/assets/build` 走网关 multipart）：
- 1080×1920@30fps 5 秒 idle → 传 `target_size=544x960, trim_seconds=5` → 32 秒完成，输出 125 帧 @25fps、544×960，`load_avatar` 通过，`warnings:[]`。
- **1080×1920 高清实测（2026-12-23）**：1080×1920@25fps 视频传 `target_size=1080x1920, trim_seconds=5` → 输出 125 帧、1080×1920、`hd_ready:true`、`warnings:[]`，`load_avatar` 0.8 秒加载完成、约 0.78 GB 内存；23.7 秒 1080p 长视频（约 592 帧）被内存上限在 518 帧处直接拒绝并返回修复建议。
- 720×1280@30fps 15 秒动作 → 传 `base_avatar` 自动归一化 → 46 秒完成，输出 375 帧 @25fps、544×960，与主形象全图/人脸 shape 完全一致，`load_avatar` 通过。
- 遮脸 0.4 秒样本 → 10 秒即失败并报 `face detection failed on 11 frames, first=[50..60]`。
- 亮度闪烁样本 → 非严格模式完成并回传 2 条 `warnings`；`strict=true` 直接失败并列明原因。

#### 2.6.2 高清画质（1080×1920）与出流参数

执行端推 Shopee 的链路是：`数字人引擎(BGR 帧) → 本地 WHIP/VP8 → MediaMTX → ffmpeg(libx264) → Shopee RTMP`。默认参数已按高清调好：
- WHIP 中间流：VP8 上限 8 Mbps，关闭降噪与静态块丢弃（aiortc 原始默认只有 500 kbps，还强制抹平背景/皮肤纹理，进入转推前画面就已经糊）；
- Shopee 出流：libx264 6 Mbps CBR、`preset=veryfast`、GOP 50、无 B 帧；
- 预览转码：HLS bridge 4 Mbps、FLV 预览 3 Mbps。

**码率只能保住细节，不能凭空生成细节，要真正高清，素材本身必须高清**：

| 素材 | 建议分辨率 | 说明 |
|---|---|---|
| 形象包 `avatar` | **1080×1920**（最低 720×1280） | 实拍/AI 生成视频直接用 1080×1920@25/30fps；上传时 `target_size=1080x1920`（不传则保持源尺寸，不会自动缩到 544×960） |
| 动作包 `action_pack` | 与主形象**完全相同**分辨率 | 上传时传 `base_avatar`，执行端自动继承主形象尺寸并做全图/人脸 shape 强校验；旧 544×960 动作包不能直接配新 1080×1920 形象，需同一套高清源重新生成 |

- 旧 544×960 素材仍能播（链路码率提升后色块/涂抹感会明显减少），但放大后依然偏软；编排端按 1080×1920 重新生成并上传形象包与动作包，再在 `POST /v1/shops` 的 `start`/`update` 里换成新 `asset_id` 即生效，执行端无需重启。
- 内存：1080×1920 每帧约 6.2 MB，5 秒 idle（125 帧）≈ 0.8 GB，15 秒动作包（375 帧）≈ 2.3 GB。`/v1/assets/build` 默认单套内存上限 `LIVE_ASSET_MAX_MB=3072`（约 19 秒 1080p 动作包），超限任务直接失败并提示截短或改用 720×1280；多店建议共用同一套形象/动作包（帧只读共享），动作包缓存默认 `LIVE_AVATAR_CACHE=4` 套。
- **并发与 CPU**（14 核执行端实测估算）：544×960 单路约 1.7 核、720×1280 单路约 2.5 核、1080×1920 单路约 3.4 核（含 WHIP 编码 + 转推编码 + 预览转码）。因此 **3 店并发建议 720×1280**；**1080×1920 建议单店或双店**，若必须 3 店全 1080p，可降低 `HLS_BRIDGE_VIDEO_BITRATE=2500k` 或减少预览路数，并接受更高 CPU 占用（掉帧时先看日志 `actual avg final fps` 是否低于 25）。
- 构建结果 `result` 与 `quality` 新增 `hd_ready` 字段（短边 ≥720 且长边 ≥1280 为 `true`），编排端可据此判断素材是否达到高清档。
- 可调环境变量（不设即用默认值，写在对应 supervisor 配置的 `environment` 里）：

| 变量 | 默认 | 作用 |
|---|---|---|
| `LIVE_RTC_VP8_BITRATE` | `8000000` | WHIP 中间流码率上限（bps） |
| `LIVE_RTC_VP8_CPU_USED` | 自动 | libvpx 速度/质量档：不设时按分辨率自动选（≤544×960 用 `-3`，720×1280 用 `-4`，1080×1920 用 `-6`，保证单路实时 ≥25fps）；显式设值则全部尺寸固定使用该档 |
| `LIVE_RTC_VP8_THREADS` | 自动 | 单路 VP8 线程数：不设时 544p/720p 为 2、1080p 为 3 |
| `LIVE_RTC_VP8_ENABLED` | `1` | 设 `0` 退回 aiortc 原始低码率编码器 |
| `LIVE_RELAY_VIDEO_BITRATE` / `_MAXRATE` / `_BUFSIZE` / `_PRESET` | `6000k` / 同码率 / `12000k` / `veryfast` | Shopee 推流编码；弱网或平台限码率时可降 `3500k`，单店追求压缩率可设 `faster` |
| `HLS_BRIDGE_VIDEO_BITRATE` / `HLS_BRIDGE_VIDEO_PRESET` | `4000k` / `veryfast` | 预览 HLS 转码质量 |
| `FLV_BITRATE` / `FLV_PRESET` | `3000k` / `veryfast` | FLV 预览质量（SSH 隧道带宽紧时可降 `1500k`） |
| `LIVE_ASSET_MAX_MB` | `3072` | 单套素材内存上限（MB） |
| `LIVE_AVATAR_CACHE` | `4` | 动作包帧缓存套数（每套高清包很占内存，按机器内存调整） |

### 2.7 声音素材生成（上传录音 → 复刻成可复用音色）

与视频素材**同一个接口**：把 `kind` 设为 `voice`，上传一段 5~60 秒（推荐 10~30 秒）干净人声，执行端自动转 16kHz 单声道、做时长/静音/削波校验，并向常驻音色服务（`lt-voice-service`，底层 VoxCPM2，Apache-2.0 免费商用，30 语种含泰/越/印尼/马来/菲）注册为可复用音色。**零样本克隆，无需训练**，任务 `done` 即可使用。

```bash
curl -X POST http://127.0.0.1:18020/v1/assets/build \
  -H "X-Gateway-Token: <TOKEN>" \
  -F "asset_id=host_a_voice" \
  -F "kind=voice" \
  -F "audio=@host_a_sample.mp3"
```

也可用 JSON + https 签名 URL：`{"asset_id":"host_a_voice","kind":"voice","url":"https://...","sha256":"<64位hex>"}`。任务轮询方式与 2.6 相同，`done` 的 `result` 含：

```json
{"asset_id":"host_a_voice","kind":"voice","refaudio":"voice:host_a_voice",
 "duration":12.4,"sample_rate":16000,"sha256":"...","registered":true}
```

**使用方式**：在 `POST /v1/shops` 的 `start` / `update` 里把 `refaudio` 填成上图的 `refaudio` 值：

```json
{"action":"start","shop_id":"shop_a","avatar":"host_a_idle",
 "refaudio":"voice:host_a_voice","action_pack":{...},"stream_config":{...}}
```

此后该店所有 `speak` 文本由音色服务用克隆音色实时合成并驱动口型；单句也可在 `POST /v1/command` 的 `tts` 里临时覆盖 `"ref_file":"voice:<另一音色>"`，或传 `cfg_value` / `style` 调整表现力。`rate` 对克隆音色不生效（EdgeTTS 专用）。

**录音要求**：单一说话人、安静无回声、无背景音乐、正常语速，WAV/MP3/M4A/OGG/FLAC，≤20MB；有效语音占比需 ≥30%、RMS ≥0.005、无削波，否则任务失败并提示重录。克隆真人声音必须取得本人授权，且 Shopee 的 AI 直播标识与多店可区分要求仍需满足。

**边界**：音色服务仅监听执行端 `127.0.0.1:8021`（与网关同 token），不新增公司网关入站路由；模型（VoxCPM2，2B，权重约 4.6GB）首次启动需加载约 8GB 显存，加载期间 `/health` 返回 `loading: true`。云端 4090 实测：单句冷合成 RTF≈0.9（3.7s 音频约 3.2s），相同文本命中缓存约 0.04s，加载后单店从 `speak` 到 `status:end` 约 4.5s。合成按句串行并缓存 16kHz PCM，2~3 店并发的实时性需按实际话术长度压测，后续可改流式合成降低首包延迟。

## 3. 从现有本地编排切换到网关编排

当前正式链路仍由 `lt-multi-loop` 驱动三店，网关已并行就绪并完成联调。正式切换时：

1. 编排端按上文把 `shop_a/b/c` 的 `avatar`、`refaudio`、`action_pack`、`stream_config` 全部下发（`start` 幂等，会话已存在会返回 `already_running`）。
2. 编排端开始通过 `/v1/command` 发话术与动作，确认三路 `status:end` / `action_done` / `heartbeat` 正常。
3. 执行端停止旧本地编排：`supervisorctl stop lt-multi-loop`（不影响渲染与推流）。
4. 可选加固：在 `lt-test-avatar.conf` 的 environment 增加 `LIVE_GATEWAY_TOKEN="<token>"`，使 8010 内部接口也要求 token；此时所有本机运维命令需带 `X-Gateway-Token`。

## 4. 安全与合规边界

- 执行端不保存脚本、话术、商品数据、Shopee 凭据；`data/private/` 中的旧配置文件仅用于旧链路过渡，切换完成后可清空。
- `/proc/<ffmpeg_pid>/cmdline` 在同机 root 可见推流 key，因此执行端应限制 SSH/容器访问；日志永不输出 `push_key`。
- 合规：同一 AI 主播禁止跨多 Shopee 账号同时开播——编排端需为每个 `shop_id` 配**可区分的 `avatar` 与 `refaudio`**，并分别确认各店 AI 直播资格；画面需有 AI 标识、需真实互动，不能长期纯预录循环。

## 5. 联调样例

执行端自带 `tools/mock_orchestrator.py`，可验证完整流程（鉴权、start、action+speak、幂等、错配 SKU 拒绝、Webhook 事件、stop）：

```bash
cd /opt/data/LiveTalking
TOKEN=$(cat data/private/gateway_token)
/usr/local/miniconda3/envs/py312/bin/python -u tools/mock_orchestrator.py --token "$TOKEN" --shop shop_probe
```
