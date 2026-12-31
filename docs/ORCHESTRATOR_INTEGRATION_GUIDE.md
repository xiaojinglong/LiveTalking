# LiveTalking 数字人直播执行端 · 编排系统接入指南

> **这份文档是给人看的**：讲清楚这套系统是干什么的、数据怎么流动、按什么顺序调接口、每个接口怎么发请求、出错怎么查。
>
> **机器导入用另一份**：`docs/executor_api.openapi.json` 是唯一对外 API 契约（OpenAPI 3.0.3，可直接导入 Postman / Apifox）。两者描述同一套接口；字段定义以 OpenAPI 契约为准，本文负责解释和串流程。
>
> **编排端实现主循环看精简版**：`docs/ORCHESTRATOR_RUNBOOK.md` 是「照着做」的运行流程规格——只讲一场直播的调用序列、事件确认、状态机、伪代码与验收清单；本文是全量参考手册，两者顺序一致。

---

## 目录

1. [这套系统到底是干什么的](#1-这套系统到底是干什么的)
2. [先记住 6 个核心概念](#2-先记住-6-个核心概念)
3. [接入前的准备：地址、Token、鉴权](#3-接入前的准备地址token鉴权)
4. [完整业务流程总览](#4-完整业务流程总览)
5. [分阶段操作手册（照着做就能跑通）](#5-分阶段操作手册照着做就能跑通)
6. [API 逐接口说明](#6-api-逐接口说明)
7. [事件模型：怎么知道一句播完了](#7-事件模型怎么知道一句播完了)
8. [错误码与排障速查](#8-错误码与排障速查)
9. [合规、画质与并发约束](#9-合规画质与并发约束)
10. [附录：一键联调脚本与环境变量](#10-附录一键联调脚本与环境变量)

---

## 1. 这套系统到底是干什么的

一句话：**编排端决定「谁、用什么形象和声音、在哪个店、说什么、拿不拿商品」，执行端把这些指令变成一路稳定的 Shopee 数字人直播画面和声音。**

### 1.1 两端分工

| 角色 | 负责什么（举例） | 不负责什么 |
|---|---|---|
| **编排端**（你的系统） | 商品/SKU 主数据、话术脚本、评论问答、直播节奏、形象与音色映射、Shopee 直播凭据、事件落库、断点续播 | 视频拆帧、人脸坐标提取、口型渲染、RTMP 编码推流、音色克隆模型推理 |
| **执行端**（本项目） | Token 鉴权、素材拆帧与质检、单进程 2–3 店并发渲染、拿放商品动作状态机、TTS 配音 + Wav2Lip 口型、WebRTC→MediaMTX→Shopee RTMP 转推、事件回传 | 保存业务数据、保存 Shopee 凭据、决定下一句说什么 |

**为什么要这么分**：渲染和推流是 GPU / 高 CPU 的重活，且需要常驻进程；商品、话术、评论是变化频繁的业务数据。拆开之后，你改话术不需要动 GPU 服务器，执行端换机器也不需要迁业务库。Shopee 凭据只在 `start` 时通过 HTTPS 请求体传进来，**只留在内存，不落盘、不进日志**。

### 1.2 一帧画面是怎么到观众眼前的

```mermaid
flowchart LR
    A["编排端<br/>POST /v1/command<br/>speak / action"] -->|X-Gateway-Token| G["执行端网关<br/>8020 / 18020 / 8186"]
    G -->|start / command| E["8010 渲染引擎<br/>Wav2Lip + EdgeTTS / VoxCPM2"]
    E -->|WHIP / VP8 ≤8Mbps| M["MediaMTX<br/>8890 / 8556 / 8891"]
    M -->|H264/AAC 6Mbps CBR| R["8030 转推控制<br/>shopee_relay"]
    R -->|RTMP| S["Shopee 直播间<br/>观众可见"]

    M -.->|测试模式低延迟 FLV（只读）| P["GET /preview/{shop_id}<br/>浏览器观看页"]
    G -.->|status / action / heartbeat| A
```

关键点：

- **默认不推 Shopee**。不传 `is_true_live` 时，数字人只推到执行端内置的 `preview_url` 测试页，方便你先验画面和声音；只有显式 `is_true_live=1` + 合法 `stream_config` 才会启动 Shopee RTMP relay。
- **`start` 不会自动说话**。它只把数字人和推流链路拉起来；口播必须由编排端不断调用 `POST /v1/command` `cmd=speak` 驱动。不送话术时，观众看到画面但听不到任何声音。
- **拿商品动作和话术是两条独立指令**。因为动作要与讲解商品一致，必须成对下发并用 `sku_id` 强校验，防止「拿着 A 商品讲 B 商品」。

---

## 2. 先记住 6 个核心概念

| 概念 | 是什么 | 怎么来的 / 怎么用 |
|---|---|---|
| `X-Gateway-Token` | 调用所有接口的固定密钥 | 部署时生成，由执行端运维交给你；放在 HTTP 头 `X-Gateway-Token: <TOKEN>` |
| `shop_id` | 店铺会话 ID（如 `shop_a`） | 你自定义，1–40 位 `[A-Za-z0-9_-]+`；一个 `shop_id` 对应一路独立数字人直播 |
| `asset_id` | 素材 ID（形象 / 动作包 / 音色 / 片段共用命名空间） | `POST /v1/assets` 或 `/v1/assets/build` 时你自己指定，之后用 ID 引用 |
| `avatar` | 5 秒空手待机视频拆帧后的形象素材 | `start` 时作为 `avatar` 传入；高清建议 `1080x1920` |
| `action_pack` | 拿放商品动作素材 + 帧号时间轴 | `{avatar, bounds, lower_start, step}`；没有核对过的动作素材就传 `null` 空手讲解 |
| `refaudio` | 音色名 | 公共音色如 `en-US-AriaNeural`；克隆音色为 `voice:<asset_id>`，未注册会自动降级公共音色。若使用 `en-*` 公共音色却下发中文话术，网关会自动切 `LIVE_PREVIEW_CJK_VOICE`（默认 `zh-CN-XiaoxiaoNeural`），避免英文音色读中文整句无声；显式 `tts.ref_file` 与 `voice:*` 克隆音色不受影响 |
| `request_id` | 每条指令的幂等键 | 你生成全局唯一 ID（如 UUID）；重复提交同一 ID 不会重复播，返回 `duplicate:true` |
| `is_true_live` | 推流目标开关 | 不传/0 = 推测试页；1 = 推 Shopee |

> **合规底线**：不同店铺不得使用同一个 AI 主播形象 + 音色组合；手持实物必须与当前讲解 SKU 一致；Shopee 禁止纯预录循环，必须由真实话术/互动驱动。

---

## 3. 接入前的准备：地址、Token、鉴权

### 3.1 执行端入口地址

| 用途 | 地址 | 说明 |
|---|---|---|
| **首选（编排端调用）** | `https://8186-cpod-1yluokeic8gh.pod.compshare.cn` | 云平台 HTTP 端口 8186 的 HTTPS 入口，网关同时监听 8186；已实测全链路通过 |
| 备选 | `http://cpod-1yluokeic8gh.podtcp.compshare.cn:<当前映射端口>` | 平台 TCP 18020 映射端口，**重启后可能重新分配**，以控制台显示为准；不要沿用历史端口 |
| 测试观看页 | `https://8186-cpod-1yluokeic8gh.pod.compshare.cn/preview/<shop_id>` | 免鉴权，浏览器直接打开看测试模式画面和声音 |
| 老版弹幕演示页 | `https://8188-cpod-1yluokeic8gh.pod.compshare.cn/` | 人工调试用的单店页面，**不属于编排 API**，编排端不要调它 |

**不需要 SSH 隧道**，也不需要额外网络配置；拿域名 + 端口 + token 即可直连。

### 3.2 鉴权方式

所有 `/v1/*` 与 `/health` 请求必须带请求头：

```
X-Gateway-Token: <TOKEN>
```

免鉴权路径只有两个：`GET /system_stats`（云平台健康探针）和 `GET /preview*`（只读测试观看页）。

可选加固：`LT_GATEWAY_ALLOW_IPS` 可限制编排端出口 IP/CIDR；如果经过反向代理，还需 `LIVE_GATEWAY_TRUST_PROXY=1` 才会采信 `X-Forwarded-For`。token 错误返回 `403 {"code":-1,"msg":"forbidden: invalid token"}`。

### 3.3 第一次连通性自测

```bash
BASE="https://8186-cpod-1yluokeic8gh.pod.compshare.cn"
TOKEN="<你的固定token>"

curl -s -H "X-Gateway-Token: $TOKEN" "$BASE/health"
```

正常返回：

```json
{"code": 0, "msg": "ok", "data": {"ok": true, "shops": [], "ts": 1798627404}}
```

`shops` 是当前内存中的活跃店铺会话列表；网关重启后会清空，编排端要据此重新 `start`。

---

## 4. 完整业务流程总览

```mermaid
flowchart TD
    S0["0. 连通性自测<br/>GET /health"] --> S1["1. 准备素材<br/>POST /v1/assets 或 /v1/assets/build"]
    S1 --> S2["轮询 /v1/assets/jobs<br/>直到 status=done"]
    S2 --> S3["2. 标定时装动作帧号<br/>GET /v1/assets/contact/{asset_id}"]
    S3 --> S4["3. 测试模式开播<br/>POST /v1/shops start<br/>不传 is_true_live"]
    S4 --> S5["打开 preview_url 验画面<br/>发 1~2 句 speak 验声音"]
    S5 --> S6{"验收通过？"}
    S6 -->|否| S1
    S6 -->|是| S7["4. 切真播<br/>POST /v1/shops update<br/>is_true_live=1 + stream_config"]
    S7 --> S8["5. 循环推内容<br/>action(lift) + speak 并行<br/>等双确认 → 下一句"]
    S8 --> S9["换 SKU 时<br/>action(lower) → speak 新 SKU → action(lift)"]
    S9 --> S10["可选：插播商品展示片段<br/>clip-assets → clips → play_clip"]
    S10 --> S11["6. 巡检 heartbeat / health<br/>异常自动重 start"]
    S11 --> S12["停播<br/>POST /v1/shops action=stop"]
```

**每阶段的检查点**

| 阶段 | 检查点 | 没通过怎么办 |
|---|---|---|
| 连通 | `/health` 返回 `code:0` | `token=bad` 查 token；无 `[GW]` 日志查平台端口映射 |
| 素材 | 任务 `status=done`、`warnings:[]`、`hd_ready=true` | 看 `error` 字段，按第 8 节处理质检失败 |
| 标定 | 联系表帧号与实际抬手/放下帧吻合 | AI 视频时间轴不准时以联系表为准重新填 `bounds` |
| 测试开播 | 响应 `destination="preview"`、`preview_url` 可打开 | 冷启动最长 120s，期间不要用短超时判定失败 |
| 验声音 | 下发 `speak` 后 SSE 出现 `status:start/end` | 未下发 `speak` 时 `speaking=false` 属正常 |
| 切真播 | 响应 `is_true_live=true`、`heartbeat.relay_up=true` | `stream_config` 校验失败会 400，检查 Shopee 凭据 |
| 循环 | 每句都收到 `status:end`、每个动作收到 `action_done` | 卡住时先 `interrupt` 再重发，避免队列堆积 |

---

## 5. 分阶段操作手册（照着做就能跑通）

下面所有示例统一用这两个变量，实际调用时替换成你的值：

```bash
BASE="https://8186-cpod-1yluokeic8gh.pod.compshare.cn"
TOKEN="<你的固定token>"
```

> 示例话术以本项目自带的 20000mAh / 22.5W 快充移动电源为具体商品（零售价 ¥158，直播价 ¥79），用于演示真实字段格式；实际商品、价格、卖点请以编排端 SKU 主数据为准，不要照抄示例。

### 阶段 0：确认执行端活着

```bash
curl -s -H "X-Gateway-Token: $TOKEN" "$BASE/health"
```

### 阶段 1：准备素材（三条路径任选）

执行端不存业务素材库，素材由 `asset_id` 标识。有三种准备方式：

#### 方式 A：已有打包好的 zip，直接同步（`POST /v1/assets`）

适合你离线已完成拆帧打包的场景。zip 必须是 https 签名链接并附 sha256，上限 300 MB。

```bash
curl -s -X POST "$BASE/v1/assets" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "asset_id": "host_th_idle_1080",
    "kind": "avatar",
    "url": "https://your-cdn.example.com/avatar/host_th_idle_1080.zip?sign=...",
    "sha256": "<64位十六进制sha256>"
  }'
```

返回示例：

```json
{"code":0,"msg":"ok","data":{"asset_id":"host_th_idle_1080","kind":"avatar",
 "sha256":"...","frames":125,"path":"/opt/data/LiveTalking/data/cache/avatars/host_th_idle_1080"}}
```

#### 方式 B：上传原始视频，让执行端生成素材（`POST /v1/assets/build`）

适合直接用原片或 AI 生成视频。异步返回 `job_id`，之后轮询任务。

```bash
# 上传 5 秒空手待机形象
curl -s -X POST "$BASE/v1/assets/build" \
  -H "X-Gateway-Token: $TOKEN" \
  -F "asset_id=host_th_idle_1080" \
  -F "kind=avatar" \
  -F "fps=25" \
  -F "target_size=1080x1920" \
  -F "strict=true" \
  -F "video=@/path/to/host_idle.mp4"

# 上传 15 秒拿放商品动作包（继承主形象尺寸）
curl -s -X POST "$BASE/v1/assets/build" \
  -H "X-Gateway-Token: $TOKEN" \
  -F "asset_id=host_th_action_pb01" \
  -F "kind=action_pack" \
  -F "base_avatar=host_th_idle_1080" \
  -F "strict=true" \
  -F "video=@/path/to/host_action_powerbank.mp4"
```

也可以用 JSON 传 https 源链接（字段相同，用 `url` 代替 `video`）。AI 视频建议 `strict=true`，质检不过直接 `failed` 并给出原因，便于换 seed 重试。

#### 方式 C：上传参考录音生成克隆音色（`POST /v1/assets/build` `kind=voice`）

5–60 秒干净人声，生成后从 `result.refaudio` 取 `voice:<asset_id>`。

```bash
curl -s -X POST "$BASE/v1/assets/build" \
  -H "X-Gateway-Token: $TOKEN" \
  -F "asset_id=host_th_voice" \
  -F "kind=voice" \
  -F "audio=@/path/to/host_reference.wav"
```

**先不定制也能跑**：公共音色（如 `en-US-AriaNeural`、`en-US-AriaNeural` 之外的 EdgeTTS 音色）可直接用于 `refaudio`，先用公共形象 + 公共音色把链路跑通，再决定是否克隆真人形象与声音。

#### 轮询任务直到完成

```bash
curl -s "$BASE/v1/assets/jobs/build_3c03f59948b1" \
  -H "X-Gateway-Token: $TOKEN"
```

返回示例（视频素材）：

```json
{"code":0,"msg":"ok","data":{
  "job_id":"build_3c03f59948b1","status":"done","progress":100,
  "asset_id":"host_th_idle_1080","kind":"avatar",
  "result":{"frames":125,"width":1080,"height":1920,"hd_ready":true,
            "img_size":256,"quality":{},"warnings":[],
            "contact_sheet_url":"/v1/assets/contact/host_th_idle_1080?step=10"}
}}
```

只看三个字段即可：`status=done`、`warnings` 为空、`hd_ready=true`。克隆音色额外看 `result.registered=true` 和 `result.refaudio`。

### 阶段 2：标定动作帧号

拿到动作包后，下载带帧号的联系表，肉眼确认四个关键帧（25fps）：

```bash
curl -s "$BASE/v1/assets/contact/host_th_action_pb01?step=10" \
  -H "X-Gateway-Token: $TOKEN" -o contact_sheet.jpg
```

按联系表填 `bounds: [start, hold_start, hold_end, end]`：

| 帧位 | 含义 | 示例（15 秒 / 375 帧） |
|---|---|---|
| `start` | 开始伸手拿商品 | 50 |
| `hold_start` | 持稳商品在胸前 | 88 |
| `hold_end` | 开始放回商品 | 250 |
| `end` | 手回到空手待机 | 288 |

`lower_start` 可省略（默认取 `hold_end`）。**没有核对过的动作素材时，`action_pack` 传 `null` 空手讲解**——绝不能用原视频里的道具或其他款冒充当前商品。

### 阶段 3：测试模式开播（不推 Shopee）

```bash
curl -s -X POST "$BASE/v1/shops" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "action": "start",
    "shop_id": "shop_a",
    "avatar": "host_th_idle_1080",
    "refaudio": "en-US-AriaNeural",
    "action_pack": {
      "avatar": "host_th_action_pb01",
      "bounds": [50, 88, 250, 288],
      "lower_start": 250,
      "step": 1
    },
    "run_id": "run_20261231_shop_a_01"
  }'
```

注意：**没有 `is_true_live`，也没有 `stream_config`**。返回：

```json
{"code":0,"msg":"ok","data":{
  "shop_id":"shop_a","status":"started",
  "push_url":"http://127.0.0.1:8890/live/shop_a/whip",
  "refaudio":"en-US-AriaNeural","voice_fallback":false,
  "is_true_live":false,"destination":"preview",
  "preview_url":"https://8186-cpod-1yluokeic8gh.pod.compshare.cn/preview/shop_a"
}}
```

浏览器打开 `preview_url` 看画面；首次建 HLS 流约 10–20 秒，页面会自动重连。此时**还没有声音**，发一句播报验证：

```bash
curl -s -X POST "$BASE/v1/command" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "shop_id": "shop_a",
    "cmd": "speak",
    "request_id": "shop_a-r1-s1",
    "sku_id": "SKU-PB01",
    "text": "This 20,000 milliamp hour power bank delivers 22.5 watt fast charging, takes your phone from zero to fifty percent in thirty minutes, and is airline approved. Retail price is 158, today only 79, with a free fast charging cable included."
  }'
```

返回 `{"code":0,"msg":"ok","data":{"accepted":true,"request_id":"shop_a-r1-s1"}}`。这表示**已入队**，不代表播完；播完以 SSE/Webhook 的 `status:"end"` 为准。

### 阶段 4：从测试切到真实 Shopee 开播

用 `update` 热切换，带 `is_true_live=1` 与完整 `stream_config`：

```bash
curl -s -X POST "$BASE/v1/shops" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "action": "update",
    "shop_id": "shop_a",
    "is_true_live": 1,
    "stream_config": {
      "session_id": 29162170,
      "allow_status": [0],
      "domain_id": 23,
      "allow_production": true,
      "credential": { "<Shopee session API 返回的完整 JSON 原样放在这里>": "" }
    }
  }'
```

也可以直接 `start` 时带 `is_true_live=1` + `stream_config`，但**强烈建议先按阶段 3 验完画面和声音再切真播**，避免把异常推到正式直播间。

- `stream_config` 仅内存持有，不落盘、不进日志；`session_id` 必须与凭据内的 `response.session_id` 一致。
- 切回测试模式：`{"action":"update","shop_id":"shop_a","is_true_live":0}`，会立即停掉 Shopee relay。
- 真播成功标志：响应 `is_true_live=true`、`destination="shopee"`，随后 `heartbeat.relay_up=true`。

### 阶段 5：循环推内容（核心运行逻辑）

这是编排端主循环的推荐写法：**先用新 SKU 的 `speak` 确立 `current_sku`，再让 `action=lift` 与讲解话术并行下发，等两个回执齐备后再 `lower` 并切下一个 SKU**。

```mermaid
sequenceDiagram
    participant O as 编排端
    participant G as 执行端网关
    participant E as 8010 引擎

    O->>G: POST /v1/command speak, sku_id=SKU-PB01, rid=i1（介绍本SKU，确立current_sku）
    G-->>O: status: end (i1)
    O->>G: action=lift, sku_id=SKU-PB01, rid=a1
    O->>G: speak, sku_id=SKU-PB01, rid=s1（讲解，lift 后保持 hold 展示）
    G->>E: 动作先入队，随后话术
    E-->>G: action: action_done (a1)
    E-->>G: status: start / end (s1)
    G-->>O: SSE / Webhook 两个回执
    Note over O: 双确认齐备 → lower 回空手，再切下一个 SKU
    O->>G: action=lower, sku_id=SKU-PB01, rid=a2
    G-->>O: action: action_done (a2)
    O->>G: speak 下一个 SKU ...
```

具体请求（顺序不能颠倒）：

0) 先用本 SKU 的 `speak` 确立 `current_sku`（这一步也承接口播介绍）：

```json
{"shop_id":"shop_a","cmd":"speak","sku_id":"SKU-PB01","request_id":"shop_a-r1-i1",
 "text":"First up is our 20,000 milliamp hour fast charging power bank."}
```
等 `status:end` 后再发动作。

1) 拿起商品（与当前讲解 SKU 强绑定；`lift` 会推进到 hold 帧并保持，即「展示产品」）：

```json
{"shop_id":"shop_a","cmd":"action","action":"lift","sku_id":"SKU-PB01","request_id":"shop_a-r1-a1"}
```

2) 稍后（约 0.3 秒）并行下发该 SKU 讲解话术，主播举着产品讲解：

```json
{"shop_id":"shop_a","cmd":"speak","sku_id":"SKU-PB01","request_id":"shop_a-r1-s1",
 "text":"This 20,000 milliamp hour power bank delivers 22.5 watt fast charging and fits in your bag."}
```

3) 等 `action_done(a1)` 与 `status:end(s1)` 齐备后放回：

```json
{"shop_id":"shop_a","cmd":"action","action":"lower","sku_id":"SKU-PB01","request_id":"shop_a-r1-a2"}
```

- **换 SKU 顺序固定为**：`lower` 回空手 → 新 SKU 的 `speak`（确立 `current_sku`）→ 同 SKU 的 `lift` + 讲解话术 → `lower`。若跳过 `speak` 直接用新 SKU 发 `action`，会因 `current_sku` 仍是旧值而返回 `409`。
- 若 `action.sku_id` 与店铺当前 `current_sku` 不一致，接口返回 `409` 且发 `action_error(reason=sku_mismatch)`，防止手持实物与讲解商品不一致。
- **「拿起 / 展示 / 放下」是数字人动作帧状态机，不是三段视频**：只有 `lift` / `lower` 两个指令，lift 完成后自动停在 hold 展示位直到 lower；当前已验证的动作包 `wav2lip_host_action33_20261215` 需配套 `wav2lip_host_calm2_20261215`（544×960），与 1080p 高清形象尺寸不兼容，高清形象请传 `action_pack: null` 空手讲解。
- **商品展示成片 `play_clip` 与 `speak` 不能同时推**：下发 `play_clip` 会先 `interrupt_talk` 打断当前口播；且默认 `LIVE_CLIP_PLAYBACK_MODE=record` 只记录/回传事件、不切换真实推流源（测试页会叠加预览该片段，见阶段 6）。要按「先播展示视频、播完再讲解」串行编排，并以 `clip_playback_done` 作为下一条 `speak` 的触发条件。
- **多语种混合话术直接发即可**：一条 `cmd=speak` 里同时含中文与泰文（Shopee 泰国站常见「中文开场白 + 泰文商品名」）时，执行端按 Unicode 脚本分段、各段用对应公共音色合成再拼成一条音频，编排端无需拆句、无需传 `tts`，`status:start`/`status:end` 仍各一条。详见第 9 节音色与环境变量表，以及 Runbook §7.3 实测基线。
- 同一个 `request_id` 重复提交不会重复播，返回 `{"duplicate":true}`；网络超时重试可放心用同一 ID。
- 需要立刻闭嘴时发 `{"shop_id":"shop_a","cmd":"interrupt","request_id":"shop_a-r1-i1"}`。
- **Shopee 禁止纯预录循环**：话术节奏应由评论问答、库存变化、真实互动事件驱动，不要写死无限重复同一段录音。
- **完整可运行示例**：`python tools/simulate_live_run.py --base <基地址> --shop shop_a --with-action-pack`（测试模式，不推 Shopee），按上述顺序演练开场白 + 2 个 SKU 的拿放讲解 + 收尾，并逐条打印 SSE 回执与耗时。
- **给编排端实现者的精简流程规格**：`docs/ORCHESTRATOR_RUNBOOK.md`，含逐步调用序列表、可复制请求模板、主循环伪代码、异常重试规则、实测耗时基线与交付自检清单；本节内容与之等价，按实现视角重排。

### 阶段 6（可选）：插播商品展示片段 clip

执行端**不内置文生视频模型**，只接收已有的成片视频，做 H264/AAC + yuv420p + faststart 归一化、尺寸/帧率统一、黑帧/闪烁质检。

```bash
# 1) 登记片段资产（或 multipart 直接上传 file）
curl -s -X POST "$BASE/v1/clip-assets" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"asset_id":"clip_pb01_demo","url":"https://your-cdn.example.com/pb01.mp4",
       "sha256":"<64位sha256>","sku_id":"SKU-PB01","name":"Power Bank 20K demo"}'

# 2) 提交归一化质检任务
curl -s -X POST "$BASE/v1/clips" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"asset_id":"clip_pb01_demo","sku_id":"SKU-PB01","shop_id":"shop_a",
       "target_size":"1080x1920","fps":25,"request_id":"clip-job-pb01"}'

# 3) 轮询至 status=done，再用该 request_id 触发播放
curl -s "$BASE/v1/clips/clip_8f3c1a2b9d0e" -H "X-Gateway-Token: $TOKEN"

curl -s -X POST "$BASE/v1/command" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"shop_id":"shop_a","cmd":"play_clip","clip_id":"clip_pb01_demo",
       "request_id":"shop_a-r5-c1"}'

# 4) 查询播放状态
curl -s "$BASE/v1/clip-playbacks/shop_a-r5-c1" -H "X-Gateway-Token: $TOKEN"
```

`LIVE_CLIP_PLAYBACK_MODE` 决定 `play_clip` 是否真的切推流源，**按会话分流**（2026-12-31 修复并实测）：

- `record`（默认，或任何 `is_true_live=0` 测试会话）：打断当前口播 + 记录/回传播放事件与状态，**不切换真实推流源**，测试页叠加预览该成片。全局设成 `switch` 也不会影响测试会话。
- `switch`（仅对 `is_true_live=1` 且 `stream_config` 已下发有效凭据令 `relay_up=true` 的真播会话生效）：切的是 8030 relay 的推流源 —— ffmpeg 把成片推到 `rtsp://127.0.0.1:8556/live/{shop_id}_clip`，`POST 8030/source` 临时切源，播完 `clip_playback_done` 并自动恢复默认数字人源。完整前置条件、事件与操作步骤见 **Runbook §8.1**。
- 部署方需设 `LIVE_CLIP_PLAYBACK_MODE=switch` 并重启网关（本环境已固化）；切源只影响推给 Shopee 的那路画面，不影响 8188 测试页（见 7.1 / Runbook §8.1）。

**测试页的叠加预览（2026-12-31 新增）**：测试页 `/preview/{shop_id}` 订阅 `/preview/events/{shop_id}`，收到 `clip_playback_started`（含 `asset_id`、`duration`、`mode`）后会把该 clip 资产叠加在预览画面上播放，角标标注「编排端展示片段 · 测试页叠加预览（真实推流未切源）」，`clip_playback_done` 或播放结束自动收起。这是**只读可视化**，不产生话术、不改变 8010/relay 的推流；别据此判断真播已切源。事件白名单只放行 `asset_id`/`duration`/`mode`，`callback_url`、凭据等内部字段一律不转发。

### 阶段 7：事件消费、巡检与停播

见第 7 节事件模型。编排端应同时实现：

- **Webhook**：`start` 时提供 `callback_url`（默认仅 https）+ `callback_token`，执行端回调时带 `X-Orchestrator-Token`，按 `request_id` 幂等落库。
- **SSE 兜底**：连 `GET /v1/events?shop_id=shop_a`，断线自动重连。
- **巡检**：每 10 秒一条 `heartbeat`；`relay_up=false`（真播时）或 `/health` 中店铺消失时，重新 `start`。
- **停播**：`{"action":"stop","shop_id":"shop_a"}`，会停渲染、停 Shopee relay、回收预览转码。

---

## 6. API 逐接口说明

统一约定：

- 成功：`{"code":0,"msg":"ok","data":{...}}`；失败：`{"code":-1,"msg":"可读原因"}` + HTTP 状态码。
- 除文件下载（JPEG / MP4）、SSE、multipart 上传外，均为 `application/json; charset=utf-8`。
- 以下所有接口除标注「免鉴权」外，均需请求头 `X-Gateway-Token: <TOKEN>`。
- 标识符正则：`shop_id` `[A-Za-z0-9_-]{1,40}`，`asset_id` / `sku_id` `[A-Za-z0-9_-]{1,60}`，`request_id` `[A-Za-z0-9_.:-]{1,80}`，`sha256` 64 位十六进制。

### 6.1 系统

#### `GET /health`

探活并列出当前内存中的活跃店铺会话。

```json
{"code":0,"msg":"ok","data":{"ok":true,"shops":["shop_a"],"ts":1798627404}}
```

> 网关重启会清空会话；编排端若发现应播店铺不在 `shops` 中，需重新 `start`。

另有免鉴权 `GET /system_stats`，仅云平台健康探针使用，不含业务数据。

### 6.2 店铺会话：`POST /v1/shops`

一个接口通过 `action` 字段区分 4 种操作。

| `action` | 用途 |
|---|---|
| `start` | 新建并启动一路数字人直播会话 |
| `update` | 热更新形象/音色/话术回调，或热切换测试 ↔ 真播 |
| `stop` | 停止该店渲染、Shopee relay 与预览转码 |
| `list` | 列出所有活跃店铺会话 |

**`start` 关键参数**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `shop_id` | string | 是 | 店铺唯一标识 |
| `avatar` | string | 是 | 主形象 `asset_id`（5 秒空手待机素材） |
| `refaudio` | string | 是 | 公共音色名，或克隆音色 `voice:<asset_id>` |
| `action_pack` | object \| null | 否 | `{avatar, bounds, lower_start, step}`；**不传空手讲解；显式传 `null` 避免回退全局动作包** |
| `run_id` | string | 否 | 本场直播批次 ID，用于事件关联 |
| `callback_url` | string | 否 | 事件 Webhook 地址，默认仅 https |
| `callback_token` | string | 否 | 回调密钥，执行端以 `X-Orchestrator-Token` 回传 |
| `is_true_live` | int \| bool | 否 | 默认 0 推测试页；`1` / `true` / `"1"` 推 Shopee |
| `stream_config` | object | 条件 | 仅 `is_true_live=1` 时必填且校验；测试模式即使传入也忽略 |
| `push_url` | string | 否 | 默认 `http://127.0.0.1:8890/live/{shop_id}/whip`，一般不用下发 |

> `start` 会先停掉 8010 上该 `shop_id` 的残留会话再按本次参数重建，因此重新 `start` 时 `avatar` / `action_pack` / `refaudio` 一定会生效，不会出现旧会话 `already_running` 导致参数被静默忽略。

**`action_pack` 字段**

| 字段 | 必填 | 说明 |
|---|---|---|
| `avatar` | 是 | 动作包 `asset_id`，必须与主形象同机位/同尺寸/同 `img_size` |
| `bounds` | 是 | 帧号 `[start, hold_start, hold_end, end]`，25fps |
| `lower_start` | 否 | 放回动作起点帧号，默认取 `hold_end` |
| `step` | 否 | 状态机步进，默认 1 |

**`stream_config` 字段**

| 字段 | 必填 | 说明 |
|---|---|---|
| `session_id` | 是 | Shopee 直播 session ID，须与凭据内 `response.session_id` 一致 |
| `allow_status` | 是 | 允许推流的 session 状态列表，如 `[0]`；不匹配立即 400 |
| `credential` | 是 | Shopee session API 返回的完整 JSON 对象（仅内存持有） |
| `allow_production` | 否 | 是否允许正式直播间，默认 false |
| `domain_id` | 否 | Shopee 站点 domain ID |

**响应（`start`）**

```json
{"code":0,"msg":"ok","data":{
  "shop_id":"shop_a","status":"started",
  "push_url":"http://127.0.0.1:8890/live/shop_a/whip",
  "refaudio":"en-US-AriaNeural","voice_fallback":false,
  "is_true_live":false,"destination":"preview",
  "preview_url":"https://8186-cpod-1yluokeic8gh.pod.compshare.cn/preview/shop_a"
}}
```

`update` 支持只改部分字段（如只切 `is_true_live`，或换 `refaudio`）；真播→测试只需 `is_true_live=0`。`list` 返回以 `shop_id` 为键的对象，含 `avatar`、`refaudio`、`run_id`、`current_sku`、`is_true_live`、`destination`、`preview_url`、`voice_fallback`、`requested_refaudio`。

### 6.3 指令下发：`POST /v1/command`

所有指令都需要 `shop_id` 和 `request_id`（幂等键）。

| `cmd` | 关键字段 | 说明 | 成功码 |
|---|---|---|---|
| `speak` | `text`（1–1000 字）、`sku_id?`、`interrupt?`、`tts?` | 播报一句话并更新 `current_sku`；`tts` 可单句覆盖 `{"ref_file":"voice:<id>"}` 或 EdgeTTS `rate` | 200 |
| `action` | `action`=`lift`\|`lower`、`sku_id?` | 拿放商品；若店铺已有 `current_sku`，`sku_id` 必须一致否则 409 | 200 |
| `interrupt` | — | 清空当前播报队列 | 200 |
| `play_clip` | `clip_id` / `asset_id` / `job_id` / `url` 四选一、`duration?` | 播放商品展示片段（见阶段 6） | 202 |

`speak` 示例与返回：

请求：

```json
{"shop_id":"shop_a","cmd":"speak","sku_id":"SKU-PB01","request_id":"shop_a-r1-s1",
 "text":"The 20,000 milliamp hour battery gives two full charges and is airline approved."}
```

返回（`accepted` = 已入队，不等于播完）：

```json
{"code":0,"msg":"ok","data":{"accepted":true,"request_id":"shop_a-r1-s1"}}
```

同一 `request_id` 重复提交：

```json
{"code":0,"msg":"ok","data":{"duplicate":true,"request_id":"shop_a-r1-s1"}}
```

`action` 示例：

```json
{"shop_id":"shop_a","cmd":"action","action":"lift","sku_id":"SKU-PB01","request_id":"shop_a-r1-a1"}
```

### 6.4 成品素材同步：`POST /v1/assets`

| 字段 | 必填 | 说明 |
|---|---|---|
| `asset_id` | 是 | 自定义素材 ID |
| `kind` | 否 | `avatar`（默认）/ `action_pack` |
| `url` | 是 | https 签名下载链接，≤300 MB（可用 `LIVE_ASSET_HOSTS` 限制域名） |
| `sha256` | 是 | zip 文件 SHA-256 |

返回 `data` 含 `asset_id`、`kind`、`sha256`、`frames`、`path`。

### 6.5 原始素材生成：`POST /v1/assets/build`

异步接口，成功返回 HTTP `202` + `job_id`。支持 `multipart/form-data` 直接上传或 `application/json` 传 https 链接。

| 字段 | 说明 |
|---|---|
| `asset_id` / `kind` | 必填；`kind` = `avatar` / `action_pack` / `voice` |
| `video` 或 `file` | 视频文件（avatar / action_pack，≤300 MB） |
| `audio` | 参考录音（voice，≤20 MB，5–60 秒干净人声） |
| `url` / `sha256` | JSON 方式传 https 源链接及校验值 |
| `fps` | 目标帧率，默认 25，自动重采样 |
| `target_size` | 如 `"1080x1920"` 或 `[1080,1920]`；有 `base_avatar` 时默认继承其尺寸 |
| `trim_seconds` | 只取前 N 秒，超预算时用来截短 |
| `strict` | 默认 false；AI 视频建议 true，质检不合格直接 `failed` |
| `base_avatar` | 动作包指定主形象 ID，继承尺寸与 `img_size` |
| `img_size` / `pads` / `sample_step` / `contact_step` / `allow_missing_face` / `nosmooth` | 拆帧与质检高级参数，一般不用改 |

返回示例：

```json
{"code":0,"msg":"ok","data":{"job_id":"build_3c03f59948b1","status":"queued","asset_id":"host_th_idle_1080","kind":"avatar"}}
```

### 6.6 素材任务查询

以下 5 个接口返回同一结构（`BuildJob`），用于兼容不同版本编排端：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/assets/jobs` | `{"action":"get","job_id":"..."}` 或 `{"action":"list"}` |
| GET | `/v1/assets/jobs` | 任务列表别名（旧代码刷新 UNKNOWN 可直接调） |
| GET | `/v1/assets/jobs/{job_id}` | 单个任务详情（推荐） |
| GET | `/v1/assets/job/{job_id}` | 单数别名 |
| GET | `/v1/assets/build/{job_id}` | build 别名 |

`BuildJob` 主要字段：`job_id`、`status`（`queued`/`running`/`done`/`failed`）、`progress`、`asset_id`、`kind`、`result`、`error`、`created_at`、`finished_at`。

- `done` 时视频 `result` 含 `frames`、`width`、`height`、`hd_ready`、`img_size`、`missing_face_frames`、`quality`、`warnings`、`contact_sheet_url`；音色 `result` 含 `refaudio`、`duration`、`rms`、`peak`、`voiced_ratio`、`registered`。
- `failed` 时看 `error`，按第 8 节处理。

### 6.7 动作帧号联系表：`GET /v1/assets/contact/{asset_id}`

返回 `image/jpeg`，带帧号抽帧拼图，用于标定 `bounds` 与 `lower_start`。可加 `?step=10` 指定抽帧间隔。找不到时返回 400 JSON（`contact sheet not found`）。

### 6.8 商品展示片段（clip，共 7 个路径）

| 方法 | 路径 | 用途 | 关键字段 |
|---|---|---|---|
| POST | `/v1/clip-assets` | 登记片段资产 | `asset_id?`、`url`（或 multipart `file`）、`sha256?`、`sku_id?`、`name?` |
| GET | `/v1/clip-assets/{asset_id}/video` | 下载片段原 MP4 | 路径参数 `asset_id` |
| POST | `/v1/clips` | 提交归一化质检任务（202）；`{"action":"list"}` 刷新 UNKNOWN（200） | `asset_id`/`url`/`clip_asset_id`、`sku_id`、`shop_id`、`target_size`、`fps`、`request_id?` |
| GET | `/v1/clips` | clip 任务列表别名 | `?limit=50` |
| GET | `/v1/clips/{job_id}` | 查询任务状态（持久化） | 路径参数 `job_id` |
| GET | `/v1/clips/{job_id}/video` | 下载归一化成片 MP4 | 仅 `status=done` 后可用 |
| GET | `/v1/clip-playbacks/{request_id}` | 查询 `play_clip` 播放状态 | 返回 `playing`/`done`/`failed`、`mode`、`duration` |

`ClipJob` 字段：`job_id`、`request_id`、`status`、`progress`、`asset_id`、`sku_id`、`video_url`（如 `/v1/clips/clip_8f3c1a2b9d0e/video`）、`result`、`error`、`created_at`、`finished_at`。任务状态持久化在 `data/cache/clips/index.json`，网关重启后仍可查。

> 只传 `prompt` 不给视频源会快速 `failed`——执行端没有文生视频模型，成片由编排端或外部 AI 生成后再送入。

### 6.9 事件流：`GET /v1/events`

SSE 长连接，可选 `?shop_id=shop_a` 过滤；也支持 Webhook（见第 7 节）。

### 6.10 默认测试直播页（免鉴权、纯只读）

页面**只接收编排端通过 `POST /v1/command cmd=speak` 下发的话术**并实时显示字幕与历史，不自带自动演示、不提供输入框、不向 8010 发送任何话术；也没有任何免鉴权的话术写入接口。

| 路径 | 用途 |
|---|---|
| `GET /preview/{shop_id}` | 测试模式低延迟 HTTP-FLV 观看页，顶部标识「测试直播 · 未推 Shopee」与实时延迟；默认静音自动播放，点画面任意位置开启主播声音 |
| `GET /preview` | 默认店铺观看页（`?shop_id=` 可指定，否则取当前活跃店或 `shop_a`） |
| `GET /preview/flv.min.js` / `GET /preview/flv/{shop_id}` | 本地内置 flv.js 与低延迟 FLV 流代理 |
| `GET /preview/flv/status/{shop_id}` | 流延迟指标（供页面显示「播放缓冲 + 流延迟」） |
| `GET /preview/events/{shop_id}` | 只读白名单话术事件流（不含凭据或回调地址） |
| `GET /preview/hls.min.js` / `GET /preview/hls/{shop_id}/...` | HLS 兼容代理（不额外起转码，供 VLC 等拉流） |

---

## 7. 事件模型：怎么知道一句播完了

调用 `/v1/command` 返回 `accepted:true` 只代表**入队成功**，不代表播完。编排端推进下一句必须等回执。

两种消费方式（建议同时做，SSE 兜底）：

1. **Webhook**：`start` 时给 `callback_url`（默认仅 https，同机联调可设 `LIVE_ALLOW_HTTP_CALLBACK=1`）和 `callback_token`；执行端 POST 事件，带请求头 `X-Orchestrator-Token: <callback_token>`，编排端校验后按 `request_id` 幂等处理。
2. **SSE**：`GET /v1/events?shop_id=shop_a`，事件以 `data: {...}` 行推送，首条为 `event: ready`。事件对**所有订阅连接广播**（编排端多实例、测试页同时监听互不抢事件），断线重连会补发最近 5 秒事件。

公共字段：`event`（`status` / `action` / `heartbeat`）、`shop_id`、`run_id`、`ts`（Unix 秒）、`payload`（引擎原始事件）；`status` / `action` 事件另带 `request_id`、`sku_id`。

### 7.1 `status`（播报状态）

`status` 为 `start` / `end`，附 `text`。**以 `status:"end"` + `request_id` 匹配作为一句播报完成确认。**

```json
{"event":"status","shop_id":"shop_a","run_id":"run_20261231_shop_a_01",
 "request_id":"shop_a-r1-s1","status":"end","sku_id":"SKU-PB01",
 "text":"...","ts":1798021962,"payload":{"status":"end","request_id":"shop_a-r1-s1"}}
```

**失败终态 `status:"failed"`**：引擎侧 TTS 合成失败（例如 EdgeTTS 返回 `NoAudioReceived`）时按设计不产出音频帧，也就不会发 `status:start/end`。为避免编排端话术任务停在 `CLAIMED` 直到租约到期变成 `UNKNOWN`，网关对每个已 `accepted` 的 `speak` 做在途跟踪，超时或被打断时补发 `status:"failed"`（同样走 SSE 与 Webhook，按 `request_id` 幂等）：

| `reason` | 触发条件 | 编排端处理 |
|---|---|---|
| `speak_start_timeout` | 超过 `LIVE_SPEAK_START_TIMEOUT`（默认 25s）仍未收到引擎 `status:start`；常见于 TTS 合成失败 | 标记话术失败，可重试 |
| `speak_end_timeout` | 已收到 `status:start`，但超过 `min(300, max(LIVE_SPEAK_END_TIMEOUT, 文本长度/3))` 秒仍未收到 `status:end`（默认下限 90s） | 标记话术失败，`interrupt` 后重试 |
| `interrupted` | `cmd=interrupt`、`play_clip`、`stop` 或 `update` 重建会话打断了在途播报 | 按取消/打断收口 |

```json
{"event":"status","shop_id":"shop_a","run_id":"livetalking:15:29390708",
 "request_id":"e66d1cfe-29f9-57f5-b232-0942f992e17e","status":"failed",
 "reason":"speak_start_timeout","sku_id":"53203634399","ts":1798021962}
```

### 7.2 `action`（动作回执）

| `status` | 含义 |
|---|---|
| `action_done` | 真实帧已推进到目标状态（拿稳 / 放回） |
| `action_error` | 动作失败或 SKU 错配；错配附带 `reason:"sku_mismatch"`，同时命令接口返回 409 |

动作完成：

```json
{"event":"action","shop_id":"shop_a","request_id":"shop_a-r1-a1","status":"action_done","sku_id":"SKU-PB01","ts":1798021962}
```

SKU 错配拒绝：

```json
{"event":"action","shop_id":"shop_a","status":"action_error","reason":"sku_mismatch","request_id":"shop_a-r1-a2","sku_id":"SKU-OTHER"}
```

### 7.3 `heartbeat`（每 10 秒）

| 字段 | 类型 | 说明 |
|---|---|---|
| `speaking` | bool | 当前是否在播报；**未下发 `speak` 时恒为 false** |
| `relay_up` | bool | Shopee RTMP 转推是否健康（测试模式为 false） |
| `is_true_live` | bool | 当前是否真推 Shopee |
| `preview_url` | string | 测试直播页地址 |
| `callback_url` | string | 当前 Webhook 地址 |

```json
{"event":"heartbeat","shop_id":"shop_a","run_id":"run_20261231_shop_a_01",
 "speaking":true,"relay_up":true,"is_true_live":true,
 "preview_url":"https://8186-cpod-1yluokeic8gh.pod.compshare.cn/preview/shop_a",
 "ts":1798021962}
```

---

## 8. 错误码与排障速查

### 8.1 为什么经常看到 400 而不是 404 / 502

云平台 HTTP 入口会把后端任何 **404 / 502** 替换成平台 HTML 错误页，编排端拿到 HTML 会解析失败。因此网关默认 `LIVE_GATEWAY_AVOID_404=1`：

- 路由或资源不存在 → 统一返回 **`400` + `{"code":-1,"msg":"route not found: ..."}` 或 `"... not found"`**；
- 8010 冷启动超时（已放宽到 120 秒）或内部业务拒绝 → 返回 **`400` + `{"code":-1,"msg":"start failed: ..."}`**；
- 只有非业务性的内部异常才会出现 502。

**判断原则**：只要拿到 JSON，就能按 `msg` 定位；拿到 HTML 说明请求没打到网关，先查入口地址和端口映射。

### 8.2 错误码表

| HTTP | `msg` 典型值 | 原因与处理 |
|---|---|---|
| 400 | `route not found: ...` / `... not found` | 路径写错或资源不存在；核对第 6 节路径 |
| 400 | `invalid body` / `invalid shop_id` / `invalid request_id` / `invalid text` / `invalid is_true_live` | 参数缺失或不符合标识符约束 |
| 400 | `stream_config required when is_true_live=1` / `invalid credential: ...` / `stream_config rejected: ...` | 真播凭据缺失或不合法；核对 `session_id`、`allow_status`、`end_time`、`is_test`、`allow_production`、`domain_id` |
| 400 | `start failed: ...` / `rebuild failed: ...` | 内部业务拒绝或冷启动超时；常见于动作包与主形象尺寸不匹配（`Product action and main avatar video sizes must match`） |
| 400 | `asset url must be https` / `asset sha256 mismatch` / `unsafe path in asset archive` | 成品包问题；改 https、核对 sha256、重打包 |
| 400 | `face detection failed on N frames` / `brightness flicker detected` / `face appearance drifts` | 视频质检失败；用静止正面素材或 `strict=false` 先看结果 |
| 400 | `audio is too quiet or mostly silent` / `audio is clipped` / `audio duration ... out of range` | 参考录音不合格；重录 5–60 秒干净人声 |
| 400 | `asset exceeds runtime memory budget 6144MB` / `asset exceeds disk budget 4096MB` | 素材超预算；用 `trim_seconds` 截短、降 `720x1280` 或调大预算 |
| 403 | `forbidden: invalid token` / `forbidden: client ip not allowed` | token 错误或 IP 不在白名单 |
| 409 | `unknown shop...` / `sku mismatch: action product must match current speak` | 店铺未 `start`，或 `action.sku_id` 与 `current_sku` 不一致 |
| 413 | `payload too large` | 普通 JSON 超 32 MB |
| 502 | `start failed: ...` / `speak failed: ...` / `action failed: ...` | 内部 8010/8030 非业务性异常 |

### 8.3 现象 → 原因 → 处理

| 现象 | 原因 | 处理 |
|---|---|---|
| **有画面但完全不说话** | ① `start` 不会自动播报，编排端没发 `speak`；② 中文话术配 `en-*` 英文公共音色，EdgeTTS 报 `NoAudioReceived` 整句无声；③ 老 8188 页面输入框走旧 `8010/human`（`sessionid=0`），驱动不了新会话；④ 测试页浏览器默认静音，未点「点击开启主播声音」 | 调 `POST /v1/command cmd=speak` 并等 `status:end`；网关已对 `en-* + 中文` 自动切中文音色（也可直接用中文/目标语种 `refaudio`）；测试页点画面任意位置解锁声音 |
| **打开 `preview_url` 一直「等待推流信号」** | 店铺未 `start`，或当前是 `is_true_live=1` 真播模式（测试页不转码） | 先默认 `start` 验画面；真播要看 Shopee 后台 |
| **编排端在推 A 店，但 A 店测试页没声音/画面不动，8010 的 `notify` 却正常** | 测试页 FLV 是**全局单路广播**，由 8188 的 `LIVE_PROXY_RTSP` 决定拉哪一路源；网关 `/preview/flv/{shop_id}` 不按店区分，若还指向 B 店，所有页面看到的都是 B 店画面 | 把 `LIVE_PROXY_RTSP` 改成 `rtsp://127.0.0.1:8556/live/A店` 并 `supervisorctl restart lt-test-proxy`；话术字幕走 `/preview/events/{shop_id}`（按店区分），所以「字幕有、声音画面没有」是典型症状；`play_clip` 默认 `record` 不切画面 |
| **中泰混合话术只能读中文，泰文不说话** | 网关 `_cjk_voice_fallback` 检测到 CJK 就把整段 `tts.ref_file` 钉成 `zh-CN-XiaoxiaoNeural`；中文音色读泰文字符会静默跳过（纯泰文用中文/英文音色则整句 `NoAudioReceived`） | 已修复：TTS 层按 Unicode 脚本分段，CJK 段用中文音色、泰文段用 `th-TH-PremwadeeNeural`，拼成一条 PCM 播放；编排端无需改参数。日志出现 `multilang seg script=...` 即为生效；音色可由 `LIVE_TTS_VOICE_CJK/THAI/LATIN` 覆盖、`LIVE_TTS_MULTILANG=0` 关闭 |
| **推了 `play_clip` 却没看到展示视频 / 没看到拿起放下** | ① `play_clip` 是插播**展示成片**，不是「拿起/放下」动作；② 测试会话恒 `record` 不切真实推流源；③ 「拿起/放下」是 `cmd=action lift/lower` 动作状态机，需动作形象 + 动作包，高清形象店实测返回 `no verified product action configured` | 测试页现在会把 `clip_playback_started` 的 clip 资产**叠加预览**（角标标注"真实推流未切源"）；要真播切源需 `is_true_live=1` + 有效 `stream_config`（`relay_up=true`）+ 部署方设 `LIVE_CLIP_PLAYBACK_MODE=switch`，见 Runbook §8.1；要做拿起放下动作需换成 `wav2lip_host_calm2_20261215` + `wav2lip_host_action33_20261215` 动作包的店，高清形象请保持 `action_pack:null` 空手讲解 |
| **克隆音色没声音** | `voice:<id>` 未在 8021 注册 | 网关会自动降级 `LIVE_PUBLIC_VOICE`，检查响应 `voice_fallback=true`；要真克隆就用 `kind=voice` 生成音色并确认 `result.registered=true` |
| **所有请求 502 / 平台 HTML** | 入口端口漂移，或请求没打到网关 | 核对控制台当前映射端口，改用 `servers[0]` HTTPS 域名；看网关日志有无 `[GW]` 行 |
| **start 超时** | 8010 首次加载 1080p 形象较慢 | 网关上游超时已放宽至 120s，客户端超时也要 ≥120s |
| **画面糊 / 卡顿** | VP8/H264 码率低或多店并发超过 CPU 预算 | 检查 `actual avg final fps` 是否 ≥25；3 店并发送 `720x1280`，1080p 建议 1–2 店 |
| **测试页延迟 3–5s / 缓冲堆积** | 走了 HLS（LL-HLS part-hold-back 0.5s + 播放器回退 1s + MSE 缓冲膨胀），或多路空转 ffmpeg 抢 CPU | 测试页已切 HTTP-FLV 低延迟链路（`/preview/flv/{shop_id}`，flv.js 关 stash、缓冲 >0.35s 追帧至 end−0.1s，250ms 轮询），画面顶部实时显示延迟；8188 广播器直连 `rtsp://127.0.0.1:8556/live/{shop_id}`，只保留 1 路转码，`HLS_BRIDGE_SHOPS` 默认留空（仅需要 HLS 中转时再启用） |
| **网关重启后店铺全没了** | 店铺会话只在内存，不落盘 | 这是设计行为；编排端巡检 `/health` 发现缺失即重新 `start` |

> **测试页延迟链路**：`8010 (WHIP) → MediaMTX → hls_bridge (H264/AAC) → 8188 FLVBroadcaster (zerolatency/no-lookahead) → 网关 /preview/flv/{shop_id} → flv.js`。此前 2.6s→0.85s 的优化只作用于 8188 FLV 页面；测试页原用 HLS，未继承这些参数，故一度卡到 3–5s。现在两者共用同一条低延迟 FLV 广播，端到端 <2s（页面顶部可看分解：播放缓冲 + 流延迟）。HLS 代理 `/preview/hls/...` 仅作兼容保留，默认不再额外起转码进程。

### 8.4 访问日志怎么读

网关把每次请求写成一行结构化日志到 `/opt/data/LiveTalking/data/new_host_20261215/lt-live-gateway.log`：

```
[GW] 2026-12-30 10:43:24 POST /v1/shops 200 0.2ms ip=127.0.0.1 token=ok action=start shop_id=shop_a
```

`token=ok|bad` 用来快速区分鉴权问题与业务问题；日志**不记录** token、Shopee 凭据、话术正文、`callback_token`。

---

## 9. 合规、画质与并发约束

### 9.1 平台与内容合规（Shopee）

- Shopee AI 直播需先申请获批；必须做 AI 标识、真实互动，**禁止纯预录循环**，禁止同一 AI 主播跨多账号开播。不同站点规则需单独核实。
- 不同店铺使用**可区分的 `avatar` 与 `refaudio`**。
- 手持实物必须与当前讲解 SKU 一致；缺少核对过的动作素材时空手讲解，不用原视频道具或其他款冒充。`action` 的 `sku_id` 强校验就是为此设计的。
- 执行端不保存 Shopee 凭据，凭据仅随 `start` / `update` 请求进入内存。

### 9.2 画质与容量参考

管线：`数字人引擎(BGR帧) → WHIP/VP8(≤8 Mbps) → MediaMTX → ffmpeg(libx264 6 Mbps CBR) → Shopee RTMP`

| 项 | 默认 / 建议 | 备注 |
|---|---|---|
| 素材分辨率 | 形象与动作包一致；推荐 `1080x1920`，3 店并发建议 `720x1280` | 码率无法凭空生成细节，素材本身必须高清 |
| 单套素材内存 | 1080×1920 每帧约 6.2 MB；5 秒 idle ≈0.8 GB，25 秒动作 ≈3.9 GB | 构建逐帧落盘；开播预算 `LIVE_ASSET_MAX_MB=6144`、落盘预算 `LIVE_ASSET_MAX_DISK_MB=4096` |
| 并发 CPU（14 核实测估算） | 544×960 ≈1.7 核/路；720×1280 ≈2.5 核/路；1080×1920 ≈3.4 核/路 | 1080p 建议 1–2 店；8010 日志 `actual avg final fps` 是**所有会话合计输出帧率**，单路满帧≈25，N 路满帧≈25N；若合计低于 25×会话数即掉帧卡顿。8010 启动自启店铺由 `LIVE_SHOP_IDS` 控制（默认 `shop_a`，避免自启 3 路空转抢算力），编排端 `start`/`stop` 动态管理的店铺不要再列入该变量 |
| 生产验收 | 25 FPS、连续运行、断流重连、内容审核、人工接管、平台合规、成本上限 | 至少全部过一遍再上正式直播间 |

**测试页延迟构成与下限**：画面顶部「延迟 = 播放缓冲 + 流延迟」，实测流延迟（`now - latest_video_recv_time`）为 **0.003–0.03s**；浏览器端 MSE 留 0.1–0.35s 缓冲（超过 0.35s 追帧到 `end-0.1s`，250ms 轮询），因此端到端稳态约 **0.15–0.35s**。要做到 0.01s（10ms）端到端不可行：25 FPS 单帧间隔就是 40ms，公网 TLS/RTT 单程 60–260ms，浏览器 MSE 解码与合成至少需留 2–3 帧防抖；即使换成 WebRTC/WHEP 直出，公网上通常也在 100–200ms。降低延迟真正有效的手段是**减少重复转码**（8188 广播器直连 `rtsp://127.0.0.1:8556/live/{shop_id}`，只做一次 VP8/Opus→H264/AAC）和**保证 8010 推理帧率 ≥25**（单路转码后实测由 ~25 升至 37–40 FPS），而不是继续压播放缓冲到 0（会引发反复卡顿）。

### 9.3 AI 视频素材提示词模板（执行端运维 / 素材生产参考）

- **avatar（5 秒待机）**：`<角色描述>，半身近景，正面看向镜头，站在<纯色背景>前，全程静止不动，嘴唇自然闭合，双手自然垂放，固定机位，无运镜，无字幕，竖屏 9:16，真实摄影质感`
- **action_pack（15 秒严格时间轴）**：`同一角色，同一服装，同一纯色背景，固定机位。0-2 秒空手站立待机；2-3.5 秒伸手拿起桌上的<商品名>；3.5-10 秒持握商品在胸前展示、手不遮挡脸部；10-11.5 秒把商品放回桌面；11.5-15 秒收回手回到空手待机。全片正脸清晰可见，无镜头切换，无字幕，竖屏 9:16`

归一化后 25fps 共 375 帧，可先按 `bounds:[50,88,250,288]`、`lower_start:250` 下发，再用联系表复核；AI 时间控制不准时必须以联系表为准。

---

## 10. 附录：一键联调脚本与环境变量

### 10.1 执行端自带的联调脚本

云端 `/opt/data/LiveTalking/tools/mock_orchestrator.py` 模拟编排端，按正式契约跑通鉴权 → `start` → `action + speak` → 幂等 → SKU 错配拒绝 → Webhook → `stop`，结束时自动清理测试会话：

```bash
cd /opt/data/LiveTalking
TOKEN=$(cat data/private/gateway_token)
/usr/local/miniconda3/envs/py312/bin/python -u tools/mock_orchestrator.py --token "$TOKEN" --shop shop_probe
```

它默认用本机 `http://127.0.0.1:8020`；从外部调用时设 `LIVE_GATEWAY_BASE=https://8186-cpod-1yluokeic8gh.pod.compshare.cn`。

### 10.2 最小可运行 curl 序列（测试模式，不推 Shopee）

```bash
BASE="https://8186-cpod-1yluokeic8gh.pod.compshare.cn"
TOKEN="<你的固定token>"

# 1. 连通
curl -s -H "X-Gateway-Token: $TOKEN" "$BASE/health"

# 2. 测试模式开播（公共形象 + 公共音色 + 空手）
curl -s -X POST "$BASE/v1/shops" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"action":"start","shop_id":"shop_a",
       "avatar":"avatar_265aa5fa-9f13-514f-9b2c-0523a8b9a450",
       "refaudio":"en-US-AriaNeural","action_pack":null,
       "run_id":"run_smoke_01"}'

# 3. 发一句真实话术（有声音）
curl -s -X POST "$BASE/v1/command" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"shop_id":"shop_a","cmd":"speak","request_id":"smoke-s1",
       "sku_id":"SKU-PB01",
       "text":"This 20,000 milliamp hour power bank delivers 22.5 watt fast charging, retail 158, today 79 with a free cable."}'

# 4. 浏览器打开返回的 preview_url 观看；确认后停播
curl -s -X POST "$BASE/v1/shops" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"action":"stop","shop_id":"shop_a"}'
```

### 10.3 常用环境变量（执行端 supervisor 配置）

不设即用默认值；编排端通常不需要关心，运维排障时对照。

| 变量 | 默认 | 作用 |
|---|---|---|
| `LIVE_GATEWAY_TOKEN` | 部署生成 | 网关与音色服务共用 token |
| `LIVE_GATEWAY_BIND` | `127.0.0.1` | 编排端直连设 `0.0.0.0` 或内网 IP |
| `LIVE_GATEWAY_EXTRA_PORTS` | `18020 8186` | 网关额外监听端口 |
| `LIVE_GATEWAY_ALLOW_IPS` | 空 | 编排端出口 IP/CIDR 白名单 |
| `LIVE_GATEWAY_TRUST_PROXY` | 未设 | 设 1 才采信 `X-Forwarded-For` |
| `LIVE_GATEWAY_AVOID_404` | `1` | 404 映射为 400 JSON，避免平台替换成 HTML |
| `LIVE_GATEWAY_ACCESS_LOG` | `1` | 结构化访问日志开关 |
| `LIVE_PREVIEW_BASE` | 空（按请求入口生成） | 测试页 `preview_url` 公网基地址 |
| `LIVE_PREVIEW_FLV_URL` / `LIVE_PREVIEW_FLV_STATUS_URL` | `http://127.0.0.1:8188/flv/live/stream` / `.../flv/status` | 测试页低延迟 FLV 与延迟指标上游 |
| `HLS_BRIDGE_SHOPS` | 空 | hls_bridge 转码店铺列表（生成 `/live/view_{shop_id}`，仅 HLS 中转/旧消费者需要）；默认关闭，避免多余一路 4000k 转码抢 CPU |
| `LIVE_PUBLIC_VOICE` | `en-US-AriaNeural` | 公共音色兜底名 |
| `LIVE_PREVIEW_CJK_VOICE` | `zh-CN-XiaoxiaoNeural` | `en-*` 公共音色收到中文话术时的自动兜底音色（网关层） |
| `LIVE_TTS_MULTILANG` | `1` | 混合脚本话术按语种分段合成；设 `0` 关闭（TTS 层，8010 进程环境变量） |
| `LIVE_TTS_VOICE_THAI` | `th-TH-PremwadeeNeural` | 泰文段的公共音色 |
| `LIVE_TTS_VOICE_CJK` | `zh-CN-XiaoxiaoNeural` | CJK 段的回退音色（编排端显式 `zh/ja/ko-*` 优先） |
| `LIVE_TTS_VOICE_LATIN` | `en-US-AriaNeural` | 拉丁/其它段的回退音色 |
| `LIVE_FALLBACK_PUBLIC_VOICE` | `1` | 未注册克隆音色时自动降级公共音色 |
| `LIVE_VOICE_SERVICE` | `http://127.0.0.1:8021` | 克隆音色服务地址 |
| `LIVE_ASSET_MAX_MB` / `LIVE_ASSET_MAX_DISK_MB` | `6144` / `4096` | 单套素材运行时内存 / 落盘预算（MB） |
| `LIVE_AVATAR_CACHE` | `4` | 动作包帧缓存套数 |
| `LIVE_ASSET_HOSTS` | 空（不限） | 素材/源视频下载域名白名单 |
| `LIVE_RTC_VP8_BITRATE` | `8000000` | WHIP 中间流码率上限（bps） |
| `LIVE_RELAY_VIDEO_BITRATE` / `_MAXRATE` / `_BUFSIZE` | `6000k` / 同码率 / `12000k` | Shopee 推流编码 |
| `HLS_BRIDGE_VIDEO_BITRATE` | `4000k` | 预览 HLS 转码码率 |
| `LIVE_CLIP_DIR` | `./data/cache/clips` | clip 资产/任务/播放状态持久化目录 |
| `LIVE_CLIP_MAX_BYTES` | `536870912` | 单个 clip 视频大小上限（字节） |
| `LIVE_CLIP_PLAYBACK_MODE` | `record` | `record` 仅记录事件（测试页会叠加预览 clip，见阶段 6）；`switch` 仅对 `is_true_live=1` 真播会话真实切换 8030 relay 推流源（2026-12-31 实测，见 Runbook §8.1）；本环境网关已设为 `switch` |
| `LIVE_CLIP_QC_STRICT` | `0` | 设 1 时亮度跳变直接判质检失败 |
| `LIVE_ALLOW_HTTP_CALLBACK` | 未设 | 同机联调设 1 允许 http Webhook |
| `LIVE_PROXY_PORT` | `8186` | 老版单店演示页端口（云端 8188 设为 8188） |
| `LIVE_PROXY_RTSP` | `rtsp://127.0.0.1:8556/live/stream` | 老版演示页/测试页 FLV 拉流源；云端当前为 `rtsp://127.0.0.1:8556/live/961649735`（VP8/Opus 一次转成 H264/AAC FLV，省掉中转重编码）。**全局单路**：`/preview/flv/{任意 shop_id}` 都代理这一路广播流，要预览哪个店就把该值改成对应 `live/{shop_id}` 并 `supervisorctl restart lt-test-proxy`；多店同时各自可看需按店起转码 |
| `LIVE_SPEAK_START_TIMEOUT` | `25` | 已 accepted 的 speak 等待引擎 `status:start` 超时秒数，超时补发 `status:failed(reason=speak_start_timeout)` |
| `LIVE_SPEAK_END_TIMEOUT` | `90` | 收到 `status:start` 后等待 `status:end` 的下限秒数（长话术按文本长度/3 放宽，上限 300s），超时补发 `status:failed(reason=speak_end_timeout)` |

### 10.4 联调检查清单（交付前逐项打勾）

- [ ] `GET /health` 返回 `code:0`，token 正确
- [ ] 素材任务 `done`、`warnings:[]`、`hd_ready=true`；克隆音色 `registered=true`
- [ ] 联系表标定 `bounds`，或确认空手讲解 `action_pack:null`
- [ ] 测试模式 `start` → `preview_url` 有画面；发一句 `speak` 后 SSE 有 `status:end`，观众能听到声音
- [ ] 同一 `request_id` 重发返回 `duplicate:true`
- [ ] `action.sku_id` 故意填错 → 返回 409 + `action_error(sku_mismatch)`
- [ ] Webhook 收到事件且 `X-Orchestrator-Token` 校验通过
- [ ] `update is_true_live=1` + 完整 `stream_config` → `heartbeat.relay_up=true`，Shopee 后台可见画面
- [ ] `stop` 后店铺从 `/health` 消失，无残留 ffmpeg / shopee_relay 进程
- [ ] 合规项：AI 标识、不同店铺形象/音色可区分、无非真实互动的纯循环

---

**相关文件**

- 唯一可导入 API 契约：`docs/executor_api.openapi.json`
- 本接入指南：`docs/ORCHESTRATOR_INTEGRATION_GUIDE.md`
- 部署与运维脚本：`deploy_final.sh`、`tools/mock_orchestrator.py`
