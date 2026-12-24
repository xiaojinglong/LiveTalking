# 数字人直播执行端 API 参考（v1）

> 面向对象：编排系统后端开发。本文档定义执行端（LiveTalking 渲染与推流节点）对编排端开放的**全部接口、请求参数、返回结构、事件回调与错误码**，可直接作为联调契约使用。
>
> 版本：v1.0（2026-12-24）　|　对应实现：`server/live_gateway.py`、`server/asset_builder.py`、`server/asset_sync.py`、`server/voice_service.py`
>
> 配套阅读：素材规格与 AI 视频约束见 `AVATAR_VIDEO_SPEC.md`；画质参数与运维调优见 `docs/ORCHESTRATOR_API.md`；机器可读定义见 `docs/executor_api.openapi.yaml`。

---

## 1. 服务介绍

### 1.1 职责边界

| 角色 | 负责 | 不负责 |
|---|---|---|
| **编排端**（你方系统） | 商品/SKU 数据、话术脚本、直播节奏、评论问答、形象与音色映射、Shopee 会话凭据、事件落库、断点续播 | 拆帧、人脸坐标提取、口型渲染、RTMP 编码推流、音色克隆模型推理 |
| **执行端**（本服务） | 鉴权与白名单校验、素材生成/同步、单进程多店渲染、拿放动作状态机、实时配音与口型驱动、WebRTC→MediaMTX→Shopee RTMP 转推、事件回传 | 保存业务数据、保存 Shopee 凭据、产生话术内容决策 |

一句话：**编排端下发「谁、用什么形象/音色、推哪个店、说什么、拿放什么」，执行端负责把它变成稳定的 Shopee 直播画面。**

### 1.2 能力清单

| 能力 | 对应接口 | 说明 |
|---|---|---|
| 健康检查 | `GET /health` | 探活、查看当前纳管店铺 |
| 店铺会话 lifecycle | `POST /v1/shops` | 开播 `start`、停播 `stop`、热更新 `update`、列表 `list` |
| 话术与动作下发 | `POST /v1/command` | `speak` 文本播报、`action` 拿放商品、`interrupt` 打断 |
| 成品素材包同步 | `POST /v1/assets` | 通过 https 签名 URL + sha256 同步已打好的 zip 包 |
| 原始素材生成 | `POST /v1/assets/build` | 上传 MP4/录音 → 生成 `avatar` / `action_pack` / `voice` 素材（异步） |
| 素材任务查询 | `POST /v1/assets/jobs`、`GET /v1/assets/jobs/{job_id}` | 查询生成进度、结果、质检指标与错误 |
| 帧号联系表 | `GET /v1/assets/contact/{asset_id}` | 下载带帧号的抽帧联系表，用于标定动作时间轴 |
| 事件推送 | `GET /v1/events`（SSE）+ 编排端 Webhook | 播报结束、动作回执、心跳、推流健康状态 |

### 1.3 地址与网络安全

- 网关监听：`127.0.0.1:8020`（仅 loopback，**禁止裸暴露公网**）。
- 跨机对接方式（执行端保持**零入站路由**，无须为公司网关申请入站地址）：
  ```bash
  # 方式 A（推荐）：编排端主动建立 SSH 隧道，然后访问 http://127.0.0.1:18020
  ssh -N -L 18020:127.0.0.1:8020 gpu
  # 方式 B：同 VPC 内 mTLS 反向代理，TLS 终止后转发到 127.0.0.1:8020
  ```
- 执行端**不会主动请求编排端的任何业务地址**；唯一的反向请求是编排端在 `start` 中主动提供的 `callback_url`（事件 Webhook）。若不使用 Webhook，可只消费 SSE，实现完全零反向请求。
- 内部音色服务 `127.0.0.1:8021`、渲染引擎 `127.0.0.1:8010`、转推控制 `127.0.0.1:8030` 均为 loopback 内部服务，**编排端不需要直接调用**（见附录 A）。

### 1.4 鉴权

| 位置 | 请求头 | 值 | 缺失/错误 |
|---|---|---|---|
| 所有网关接口 | `X-Gateway-Token` | 部署时生成的固定 token（`data/private/gateway_token`，0600，不进仓库） | `403 {"code":-1,"msg":"forbidden: invalid token"}` |
| 来源限制 | 客户端 IP | 必须为 `127.0.0.1` 或 `::1` | `403 {"code":-1,"msg":"forbidden: loopback only"}` |
| 编排端 Webhook 接收方 | `X-Orchestrator-Token` | 编排端在 `start` 中通过 `callback_token` 下发，执行端回调时回传 | 编排端自行校验 |

### 1.5 通用约定

- 除 `GET /v1/assets/contact/{asset_id}` 返回 `image/jpeg`、`GET /v1/events` 返回 `text/event-stream`、`POST /v1/assets/build` 支持 `multipart/form-data` 外，其余接口请求与响应均为 `application/json; charset=utf-8`。
- 成功响应统一包装：
  ```json
  {"code": 0, "msg": "ok", "data": { ... }}
  ```
- 失败响应统一包装（附带 HTTP 状态码）：
  ```json
  {"code": -1, "msg": "可读错误原因"}
  ```
- 异步素材生成提交成功返回 HTTP `202`：
  ```json
  {"code": 0, "msg": "ok", "data": { "job_id": "build_xxxxxxxxxxxx", "status": "queued", ... }}
  ```
- 标识符约束：

| 字段 | 正则 | 长度 | 说明 |
|---|---|---|---|
| `shop_id` | `[A-Za-z0-9_-]+` | 1–40 | 店铺唯一标识，如 `shop_a`；并发最多 2–3 店 |
| `asset_id` | `[A-Za-z0-9_-]+` | 1–60 | 形象/动作包/音色素材 ID |
| `sku_id` | `[A-Za-z0-9_-]+` | 1–60 | 商品 ID；与 `action` 强绑定校验 |
| `request_id` | `[A-Za-z0-9_.:-]+` | 1–80 | 指令幂等键，建议全局唯一（如 UUID） |
| `sha256` | `[0-9a-fA-F]{64}` | 64 | 源文件/压缩包 SHA-256 |

- 普通 JSON 请求体上限 32 MB；`/v1/assets/build` 的 multipart 上传上限 300 MB（视频）/ 20 MB（音频）。
- 事件内时间戳 `ts` 为 Unix 秒级整数（UTC）。

---

## 2. 接口总览

| # | 方法 | 路径 | 成功状态码 | 能力 |
|---|---|---|---|---|
| 1 | `GET` | `/health` | 200 | 健康检查 |
| 2 | `POST` | `/v1/shops` | 200 | 店铺会话 start / stop / update / list |
| 3 | `POST` | `/v1/command` | 200 | 播报 `speak` / 拿放 `action` / 打断 `interrupt` |
| 4 | `POST` | `/v1/assets` | 200 | 同步已打包 zip 素材 |
| 5 | `POST` | `/v1/assets/build` | 202 | 上传视频/录音异步生成素材 |
| 6 | `POST` | `/v1/assets/jobs` | 200 | 查询任务（get / list） |
| 7 | `GET` | `/v1/assets/jobs/{job_id}` | 200 | 查询单个任务 |
| 8 | `GET` | `/v1/assets/contact/{asset_id}` | 200 | 下载带帧号联系表（JPEG） |
| 9 | `GET` | `/v1/events` | 200 | SSE 事件流 |

---

## 3. 接口详细定义

### 3.1 健康检查 `GET /health`

**能力**：确认网关存活、token 有效，并列出当前内存纳管的店铺 ID。

**请求参数**：无（仅需 `X-Gateway-Token`）。

**返回字段（`data`）**

| 字段 | 类型 | 说明 |
|---|---|---|
| `ok` | bool | 固定 `true` |
| `shops` | string[] | 当前已 `start` 且未 `stop` 的 `shop_id` 列表 |
| `ts` | int | Unix 秒级时间戳 |

**示例**

```http
GET /health HTTP/1.1
X-Gateway-Token: <TOKEN>
```

```json
{"code": 0, "msg": "ok", "data": {"ok": true, "shops": ["shop_a", "shop_b"], "ts": 1798110530}}
```

> 运维提示：`lt-live-gateway` 重启后内存店铺状态会清空，`shops` 变为空数组。编排端应以心跳/健康巡检触发重新 `start`。

---

### 3.2 店铺会话管理 `POST /v1/shops`

**能力**：启动/停止/热更新单店直播会话；下发渲染参数（形象、音色、动作包）、Shopee 推流凭据和事件回调地址。

**公共请求参数**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | `start` / `stop` / `update` / `list` |
| `shop_id` | string | 除 `list` 外必填 | 店铺 ID，正则同 1.5 |

#### 3.2.1 `action = start`

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| `avatar` | string | 是 | — | 主形象 `asset_id`；先查 `data/avatars/<id>`，再查素材缓存 `data/cache/avatars/<id>`。各店配不同 `avatar` 即不同数字人 |
| `refaudio` | string | 是 | — | 音色标识。EdgeTTS 名（如 `en-US-JennyNeural`、`th-TH-PremwadeeNeural`）或克隆音色 `voice:<asset_id>`；**实际配音由此字段决定** |
| `action_pack` | object \| null | 否 | `null` | 拿放动作包配置，不传/传 `null` 表示空手讲解；结构见下表 |
| `run_id` | string | 否 | `""` | 本场直播业务 ID；随事件回传，用于编排端关联 |
| `callback_url` | string | 否 | `""` | 编排端 Webhook 地址，**必须 https**（同机联调可设 `LIVE_ALLOW_HTTP_CALLBACK=1`） |
| `callback_token` | string | 否 | `""` | 回调鉴权密钥，事件 POST 时以 `X-Orchestrator-Token` 回传 |
| `push_url` | string | 否 | `http://127.0.0.1:8890/live/{shop_id}/whip` | 引擎 WHIP 推流目标，一般无需下发 |
| `stream_config` | object | 否 | — | Shopee 推流凭据，结构见下表；**仅内存持有，不落盘、不进日志** |

`action_pack` 对象：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `avatar` | string | 是 | 动作包 `asset_id`，必须与主形象同机位/同尺寸/同 `img_size` |
| `bounds` | int[4] | 是 | 动作帧号边界 `[start, hold_start, hold_end, end]`（25fps 帧号），对应「抬手起点、持稳起点、放下起点、回待机终点」；用 3.7 联系表标定 |
| `lower_start` | int | 否 | 放回商品动作起点帧号；不传则用 `hold_end` |
| `step` | int | 否 | `1` | 状态机步进 |

`stream_config` 对象：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `session_id` | int | 是 | Shopee 直播 session ID，必须与凭据内的 `response.session_id` 一致 |
| `allow_status` | int[] | 是 | 允许推流的 Shopee session 状态整数列表（如 `[0]`）；不匹配立即 400 |
| `credential` | object | 是 | **完整** Shopee session API 响应 JSON（顶层 `error` 与 `response`，`response.stream_url_list[]` 含 `push_url`/`push_key`；另需 `status`、`end_time=0`、`is_test`、`domain_id`） |
| `allow_production` | bool | 否 | `false` | 正式直播凭据的 `is_test=false` 时必须显式传 `true` |
| `domain_id` | int | 否 | — | 存在多个推流端点时用于唯一筛选；筛选结果不唯一则 400 |

网关会用与转推进程相同的 `parse_destination` 同步校验凭据（域名白名单、RTMP(S) 格式、session/status/key），**非法凭据立即返回 400，错误消息不含 `push_key`**。

**请求示例**

```json
{
  "action": "start",
  "shop_id": "shop_b",
  "avatar": "host_b_idle_1080",
  "refaudio": "voice:host_b_voice",
  "action_pack": {
    "avatar": "host_b_action_sku01",
    "bounds": [50, 88, 250, 288],
    "lower_start": 250,
    "step": 1
  },
  "run_id": "run_20261224_shop_b_01",
  "callback_url": "https://orchestrator.example.com/live/events",
  "callback_token": "<编排端回调密钥>",
  "stream_config": {
    "session_id": 29162170,
    "allow_status": [0],
    "domain_id": 23,
    "allow_production": true,
    "credential": {
      "error": "",
      "response": {
        "session_id": 29162170,
        "status": 0,
        "end_time": 0,
        "is_test": false,
        "stream_url_list": [
          {"domain_id": 23, "push_url": "rtmp://push-ws-th.lvb.shopee.cn/livestreaming", "push_key": "..."}
        ]
      }
    }
  }
}
```

**返回字段（`data`）**

| 字段 | 类型 | 说明 |
|---|---|---|
| `shop_id` | string | 店铺 ID |
| `status` | string | 固定 `"started"`（引擎侧对已运行会话幂等，不重复创建渲染） |
| `push_url` | string | 执行端内部 WHIP 推流地址，供排障核对 |

```json
{"code": 0, "msg": "ok", "data": {"shop_id": "shop_b", "status": "started", "push_url": "http://127.0.0.1:8890/live/shop_b/whip"}}
```

#### 3.2.2 `action = update`

仅需传 `shop_id` + 要变更的字段。

| 变更字段 | 生效方式 |
|---|---|
| `refaudio` | 立即生效，不中断画面 |
| `stream_config` | 凭据热更新，立即生效，不落盘；要求同 `start` 的完整校验 |
| `callback_url`、`callback_token`、`run_id` | 立即生效 |
| `avatar` 或 `action_pack` | 自动 `stop → start` 重建该店会话（数秒中断，relay 自动重连）；`avatar` 和 `action_pack` 可一次同传，只重建一次 |

**返回字段（`data`）**：`shop_id`、`status: "updated"`、`avatar`、`refaudio`。

#### 3.2.3 `action = stop`

停掉该店渲染与 Shopee 转推，释放会话与事件订阅。未知店铺返回 404。

**返回**：`{"code":0,"msg":"ok","data":{"shop_id":"shop_b","status":"stopped"}}`。

#### 3.2.4 `action = list`

无需 `shop_id`。**返回字段（`data`）**：以 `shop_id` 为键的对象，值为 `{"avatar","refaudio","run_id","current_sku"}`。

```json
{"code": 0, "msg": "ok", "data": {"shop_b": {"avatar": "host_b_idle_1080", "refaudio": "voice:host_b_voice", "run_id": "run_20261224_shop_b_01", "current_sku": "SKU-02"}}}
```

---

### 3.3 指令下发 `POST /v1/command`

**能力**：向已开播店铺下发话术播报、拿放商品动作、打断当前播报。所有指令均需 `request_id` 幂等；重复提交**不会重复播**，返回 `{"duplicate": true, "request_id": "..."}`。

**公共参数**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `shop_id` | string | 是 | 已 `start` 的店铺，否则 404 |
| `cmd` | string | 是 | `speak` / `action` / `interrupt` |
| `request_id` | string | 是 | 幂等键，正则同 1.5；网关按店铺保留最近 2000 个 |
| `run_id` | string | 否 | 覆盖店铺当前 `run_id` 用于事件关联 |

公共成功返回：`{"code":0,"msg":"ok","data":{"accepted":true,"request_id":"..."}}`（表示已入队，非播放完成；完成以事件为准）。

#### 3.3.1 `cmd = speak`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | string | 是 | 播报文本，1–1000 字符 |
| `sku_id` | string | 否 | 当前讲解商品 ID；下发后更新店铺 `current_sku`，供 `action` 强校验 |
| `interrupt` | bool | 否 | `false` | `true` 时先清空当前播报队列再播本句 |
| `tts` | object | 否 | 单句音色覆盖，如 `{"ref_file": "voice:other_voice"}`；也可传 `cfg_value` / `style`（仅克隆音色生效）。`rate` 仅 EdgeTTS 有效 |

```json
{"shop_id": "shop_b", "cmd": "speak", "text": "Let me show you this power bank.", "sku_id": "SKU-02", "request_id": "b-r1-s1", "run_id": "run_20261224_shop_b_01"}
```

播报开始/结束通过 `status` 事件回传（`status: "start"` / `status: "end"`，带同一 `request_id`）。

#### 3.3.2 `cmd = action`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 仅 `lift`（拿起展示）/ `lower`（放回待机）；店铺未配置 `action_pack` 会失败 |
| `sku_id` | string | 否 | **若店铺已有 `current_sku`，必须与其一致**，否则返回 409 并回传 `action_error(reason=sku_mismatch)`，防止手持实物与讲解商品不一致 |

```json
{"shop_id": "shop_b", "cmd": "action", "action": "lift", "sku_id": "SKU-02", "request_id": "b-r1-a1", "run_id": "run_20261224_shop_b_01"}
```

动作完成通过 `action` 事件回传（`status: "action_done"` / `status: "action_error"`，带 `request_id`）。

**推荐时序**：`action(lift)` 与 `speak` 并行下发 → 等待 `status:end` 与 `action_done` 两个回执到齐 → 推进下一句；换 SKU 前必须先 `action(lower)` 回到空手待机，再发新 `speak` 更新 `current_sku`。

#### 3.3.3 `cmd = interrupt`

立即打断并清空该店当前播报队列。无额外参数。

```json
{"shop_id": "shop_b", "cmd": "interrupt", "request_id": "b-r1-i1"}
```

---

### 3.4 成品素材包同步 `POST /v1/assets`

**能力**：编排端自己托管已打好的 zip 包时，通过 https 签名 URL + sha256 同步到执行端缓存；无需上传原始视频。通常建议直接用 3.5 的 `/v1/assets/build`。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `asset_id` | string | 是 | 素材 ID，正则同 1.5 |
| `kind` | string | 否 | `avatar`（默认）或 `action_pack` |
| `url` | string | 是 | https 下载链接（可带限时签名参数）；可用 `LIVE_ASSET_HOSTS` 限定域名白名单 |
| `sha256` | string | 是 | zip 文件 SHA-256，64 位 hex，下载后强校验 |

zip 内容要求：包含 `coords.pkl`、`full_imgs/`、`face_imgs/`（两目录帧数一致且 >0，帧文件名按数字排序）；允许包内多一层目录；禁止绝对路径、`..`、反斜杠（路径穿越防护）；包大小 ≤ 300 MB。

**返回字段（`data`）**

| 字段 | 类型 | 说明 |
|---|---|---|
| `asset_id` | string | 素材 ID |
| `kind` | string | `avatar` / `action_pack` |
| `sha256` | string | 实际计算得到的 SHA-256 |
| `frames` | int | 校验通过的帧数 |
| `path` | string | 执行端缓存目录（仅供排障） |

```json
{"code":0,"msg":"ok","data":{"asset_id":"host_lady_v1","kind":"avatar","sha256":"...","frames":125,"path":"/opt/data/LiveTalking/data/cache/avatars/host_lady_v1"}}
```

缓存采用 LRU（默认保留 8 套）；同步成功后即可在 `POST /v1/shops` 的 `avatar` 或 `action_pack.avatar` 中直接引用 `asset_id`。

---

### 3.5 原始素材生成 `POST /v1/assets/build`

**能力**：编排端只需上传原始 MP4 或参考录音，执行端自动完成拆帧 → 尺寸/帧率归一化 → 人脸检测 → 质检 → 联系表 → 缓存注册。生成 `kind=avatar`（待机形象）、`kind=action_pack`（拿放动作包）或 `kind=voice`（零样本音色克隆）。**任务串行执行**，避免抢占直播 GPU。

> 这是编排端最推荐使用的素材入口：不需要自己拆帧、算 `coords.pkl` 或打 zip。

#### 3.5.1 上传方式

**方式 A：multipart/form-data 直接上传（推荐，最省事）**

- 视频素材（`avatar` / `action_pack`）：文件字段名 `video` 或 `file`（MP4/H.264）。
- 音色素材（`voice`）：文件字段名 `audio`、`video` 或 `file`（WAV/MP3/M4A/OGG/FLAC/AAC/OPUS）。
- 其余参数以普通 form 字段传递；`pads` 传 JSON 字符串如 `[0,10,0,0]`；布尔字段传 `true`/`1`/`yes`/`on`。

```bash
curl -X POST http://127.0.0.1:18020/v1/assets/build \
  -H "X-Gateway-Token: <TOKEN>" \
  -F "asset_id=host_a_action_sku01" \
  -F "kind=action_pack" \
  -F "base_avatar=host_a_idle_1080" \
  -F "target_size=1080x1920" \
  -F "strict=true" \
  -F "video=@action_sku01.mp4"
```

**方式 B：JSON + https 签名 URL（大文件走对象存储）**

```json
{
  "asset_id": "host_a_idle_1080",
  "kind": "avatar",
  "url": "https://cdn.example.com/host_a_idle_1080.mp4?sign=...",
  "sha256": "<64位十六进制>",
  "target_size": "1080x1920",
  "trim_seconds": 5,
  "strict": true
}
```

#### 3.5.2 请求参数表

| 字段 | 类型 | 必填 | 默认 | 适用 | 说明 |
|---|---|---|---|---|---|
| `asset_id` | string | 是 | — | 全部 | 素材 ID，正则同 1.5；同名重建会覆盖旧缓存 |
| `kind` | string | 是 | `avatar` | 全部 | `avatar` / `action_pack` / `voice` |
| `url` | string | 否 | — | 全部 | https 签名下载链接（方式 B 必填）；≤300 MB（视频）/ ≤20 MB（音频） |
| `sha256` | string | 否 | — | 全部 | 源文件 SHA-256（方式 B 建议提供以校验完整性） |
| `fps` | float | 否 | `25` | 视频 | 目标帧率；按时间重采样，源 24/30/60fps 自动对齐到 25fps |
| `target_size` | string \| int[2] | 否 | 自动 | 视频 | `"1080x1920"` / `"720x1280"` 或 `[1080,1920]`；等比缩放+居中裁剪。**传了 `base_avatar` 而未传时自动继承主形象尺寸**；不传则保持源尺寸 |
| `trim_seconds` | float | 否 | `0` | 视频 | 只取前 N 秒（按目标帧率截断），如 AI 生成 10 秒 idle 传 `5` 截为 125 帧 |
| `strict` | bool | 否 | `false` | 视频 | `true` 时 `warnings` 非空直接 `failed`（适合 AI 生成自动回炉） |
| `base_avatar` | string | 否 | — | 视频 | 主形象 `asset_id`；动作包传此值时强制校验全图与人脸裁切 shape 与主形象一致 |
| `img_size` | int | 否 | `256` | 视频 | 人脸裁切边长，须与主形象一致 |
| `pads` | int[4] | 否 | `[0,10,0,0]` | 视频 | 人脸框上下左右扩展 `[top,bottom,left,right]` |
| `sample_step` | int | 否 | `1` | 视频 | 抽帧步长，`>1` 时按步长降采样 |
| `contact_step` | int | 否 | 自动 | 视频 | 联系表抽帧间隔，数值越小帧号越密 |
| `allow_missing_face` | bool | 否 | `false` | 视频 | 默认要求每帧有正脸；设 `true` 放过缺脸帧（缺失帧口型会失真，不建议） |
| `nosmooth` | bool | 否 | `false` | 视频 | 关闭人脸框平滑 |

**提交成功返回 HTTP `202`（`data` 即任务对象）**

| 字段 | 类型 | 说明 |
|---|---|---|
| `job_id` | string | 任务 ID，如 `build_3c03f59948b1` |
| `status` | string | `queued` / `running` / `done` / `failed` |
| `progress` | int | 0–100 |
| `asset_id` | string | 回显素材 ID |
| `kind` | string | 回显素材类型 |
| `created_at` / `finished_at` | int | Unix 秒；未完成 `finished_at=0` |
| `result` | object \| null | `done` 时的结果对象，结构见 3.5.3 |
| `error` | string | `failed` 时的错误原因 |

```json
{"code": 0, "msg": "ok", "data": {"job_id": "build_3c03f59948b1", "status": "queued", "progress": 0, "asset_id": "host_a_idle_1080", "kind": "avatar", "created_at": 1798110530, "finished_at": 0, "result": null, "error": ""}}
```

#### 3.5.3 任务完成结果（`data.result`）

**视频素材（`avatar` / `action_pack`）**

| 字段 | 类型 | 说明 |
|---|---|---|
| `asset_id` / `kind` | string | 素材 ID 与类型 |
| `frames` | int | 输出帧数（25fps 下 5 秒 = 125 帧） |
| `width` / `height` | int | 输出分辨率 |
| `hd_ready` | bool | 短边 ≥720 且长边 ≥1280 为 `true`（高清档判定） |
| `img_size` | int | 人脸裁切边长 |
| `missing_face_frames` | int | 未检出人脸的帧数（默认须为 0） |
| `source_sha256` | string | 源视频 SHA-256 |
| `source_fps` / `fps` | float | 源帧率 / 输出帧率 |
| `target_size` | int[2] \| null | 目标尺寸 |
| `quality` | object | 质检指标，见 3.5.4 |
| `warnings` | string[] | 质检告警列表；为空表示通过 |
| `contact_sheet_url` | string | 联系表路径 `/v1/assets/contact/{asset_id}` |
| `contact_step` / `contact_cells` | int | 联系表抽帧步长 / 格子数 |

```json
{
  "asset_id": "host_a_idle_1080", "kind": "avatar", "frames": 125,
  "width": 1080, "height": 1920, "hd_ready": true, "img_size": 256,
  "missing_face_frames": 0, "source_sha256": "...",
  "source_fps": 25.0, "fps": 25.0, "target_size": [1080, 1920],
  "quality": {"frames": 125, "width": 1080, "height": 1920, "fps": 25.0,
              "hd_ready": true, "duration_sec": 5.0, "face_found_frames": 125,
              "face_width_ratio_mean": 0.31, "face_width_ratio_min": 0.28,
              "face_height_ratio_mean": 0.34, "face_box_jitter_mean": 0.002,
              "face_size_jitter_mean": 0.001, "frame_diff_mean": 0.003,
              "frame_diff_p95": 0.008, "brightness_std": 0.002,
              "brightness_jump_mean": 0.0007, "brightness_jump_p95": 0.002,
              "face_drift_mean": 0.01},
  "warnings": [],
  "contact_sheet_url": "/v1/assets/contact/host_a_idle_1080",
  "contact_step": 5, "contact_cells": 25
}
```

**音色素材（`kind=voice`）**

| 字段 | 类型 | 说明 |
|---|---|---|
| `asset_id` / `kind` | string | 素材 ID / `"voice"` |
| `refaudio` | string | **`voice:<asset_id>`**，直接用于 `POST /v1/shops` 的 `refaudio` 或 `speak.tts.ref_file` |
| `duration` | float | 参考录音时长（秒），要求 5–60 秒 |
| `sample_rate` | int | 固定 `16000` |
| `rms` / `peak` / `voiced_ratio` | float | 音量/峰值/有效语音占比（用于质量复核） |
| `sha256` | string | 源音频 SHA-256 |
| `registered` | bool | 是否成功注册到常驻音色服务 |
| `register_error` | string | 注册失败原因（正常为空） |

```json
{"asset_id": "host_a_voice", "kind": "voice", "refaudio": "voice:host_a_voice",
 "duration": 12.4, "sample_rate": 16000, "rms": 0.031, "peak": 0.72,
 "voiced_ratio": 0.68, "sha256": "...", "registered": true, "register_error": ""}
```

#### 3.5.4 质检指标与告警阈值

`quality` 与 `warnings` 同时写入任务结果和素材 `manifest.json`。指标用于诊断；**只有 `strict=true` 时告警才导致任务失败**；人脸缺失在默认模式下直接失败。

| 指标 | 含义 | 告警阈值 |
|---|---|---|
| `face_width_ratio_mean` / `_min` | 人脸宽度占画面比例 | 均值 < 0.16 或最小 < 0.10 |
| `frame_diff_mean` / `_p95` | 相邻帧差异（idle 应静止） | `avatar` 均值 > 0.02 或 p95 > 0.06 |
| `brightness_jump_mean` / `_p95` | 相邻帧亮度跳变（闪烁） | 均值 > 0.008 或 p95 > 0.025 |
| `face_box_jitter_mean` | 人脸框位置抖动 | > 0.03 |
| `face_drift_mean` | 上半脸外观漂移（身份漂移） | > 0.15 |
| `duration_sec` | 归一化后时长 | `avatar` <2.5s 或 >8s；`action_pack` <8s 或 >35s |

**失败示例**：`{"code":-1,"msg":"quality check failed: brightness flicker detected ..."}`、`face detection failed on 11 frames, first=[50,51,...]`、`asset exceeds memory limit 3072MB at 519 frames (1080x1920); shorten the clip (trim_seconds), build at 720x1280, or raise LIVE_ASSET_MAX_MB`。

#### 3.5.5 源素材硬约束

| 类型 | 要求 |
|---|---|
| `avatar` | 竖屏、建议 **1080×1920**（最低 720×1280）、25fps、3–6 秒 MP4(H.264)；半身正脸、脸宽 ≥ 1/4 画面、全程静止、纯色背景均匀光 |
| `action_pack` | 与主形象**同一主播/机位/服装/灯光/分辨率**，连续录「空手待机 → 拿起商品 → 持握展示 → 放回桌面 → 回到待机」约 20–25 秒（AI 生成 15 秒亦可）；手与商品全程不挡脸 |
| `voice` | 单一说话人、安静无回声、无背景音乐、正常语速；WAV/MP3/M4A/OGG/FLAC/AAC/OPUS，≤20 MB，5–60 秒（推荐 10–30 秒）；有效语音占比 ≥30%、RMS ≥0.005、无削波；**克隆真人声音须取得本人授权** |
| AI 生成视频 | 每帧完整可见正脸、固定机位无切镜/运镜、无字幕/水印/多人物、人物与服装背景光线稳定、商品外观与所讲 SKU 一致；建议图生视频锁 seed + `strict=true`（详见 `AVATAR_VIDEO_SPEC.md` 与 `docs/ORCHESTRATOR_API.md` 2.6.1） |

> 队列上限 20 个任务、任务历史保留最近 100 个；单套视频 ≤2000 帧且内存 ≤3072 MB（1080×1920 约 19 秒动作包上限）。

---

### 3.6 任务查询 `POST /v1/assets/jobs` 与 `GET /v1/assets/jobs/{job_id}`

**能力**：轮询异步素材生成任务的状态、进度与结果。

`POST /v1/assets/jobs` 请求参数：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `action` | string | 否 | `get` | `get`（查单个）/ `list`（查列表） |
| `job_id` | string | `get` 必填 | — | 3.5 返回的 `job_id`；不存在返回 404 |
| `limit` | int | `list` 可选 | `20` | 返回最近 N 条，范围 1–100 |

`GET /v1/assets/jobs/{job_id}` 等价于 `{"action":"get","job_id":"..."}`。

**返回（`data`）**：单任务时返回 3.5.2 的任务对象；`list` 时返回 `{"jobs": [任务对象, ...]}`。

```bash
curl -s -H "X-Gateway-Token: <TOKEN>" \
  -X POST http://127.0.0.1:18020/v1/assets/jobs \
  -H 'Content-Type: application/json' \
  -d '{"action":"get","job_id":"build_3c03f59948b1"}'
```

建议轮询间隔 2–5 秒；`status` 为终态 `done` 或 `failed` 时停止轮询。`failed` 时读取 `error` 字段驱动自动重试或人工介入。

---

### 3.7 帧号联系表 `GET /v1/assets/contact/{asset_id}`

**能力**：获取带 `#帧号` 标注的抽帧联系表 JPEG，用于核对动作时间轴并标定 `action_pack.bounds` 与 `lower_start`。

| 参数 | 位置 | 说明 |
|---|---|---|
| `asset_id` | path | 已生成/同步的素材 ID，正则同 1.5 |
| `X-Gateway-Token` | header | 必填 |

**返回**：`200 image/jpeg`（`Cache-Control: no-cache`）；素材不存在返回 `404 {"code":-1,"msg":"contact sheet not found"}`。

联系表抽帧步长见生成结果 `contact_step`（可用 `contact_step` 参数调密）。帧号即 25fps 下的帧索引：`帧号 = 秒数 × 25`。例如 15 秒动作按固定时间轴生成时，可直接用 `bounds:[50,88,250,288]`、`lower_start:250`，仍建议用联系表复核。

---

### 3.8 SSE 事件流 `GET /v1/events`

**能力**：以 Server-Sent Events 实时接收所有店铺（或指定店铺）的事件，作为 Webhook 的替代或冗余通道。

| 参数 | 位置 | 必填 | 说明 |
|---|---|---|---|
| `shop_id` | query | 否 | 只推送该店铺事件；不传推送全部 |
| `X-Gateway-Token` | header | 是 | 鉴权 |

**响应头**：`Content-Type: text/event-stream`、`Cache-Control: no-cache`、`Connection: keep-alive`。

**帧格式**：
- 连接建立即发送就绪帧：`event: ready\ndata: {}\n\n`
- 事件帧：`data: {"event":"...","shop_id":"...",...}\n\n`
- 15 秒无事件发送注释保活：`: keepalive\n\n`

每个 SSE 连接拥有独立订阅队列，多消费方互不影响。事件结构见第 4 节。

---

### 3.9 编排端 Webhook 回调规范（反向接口）

若编排端在 `start` 中提供 `callback_url`，执行端会在事件产生时主动 POST 事件 JSON 到该地址。这是执行端**唯一**对编排端的反向请求。

| 项 | 约定 |
|---|---|
| 方法 / 协议 | `POST`，**必须 https**（同机联调可通过 `LIVE_ALLOW_HTTP_CALLBACK=1` 放宽） |
| 请求头 | `Content-Type: application/json`；若 `callback_token` 非空则带 `X-Orchestrator-Token: <callback_token>` |
| 请求体 | 第 4 节事件对象（内部字段 `callback_url` 已剔除） |
| 超时 | 执行端单次 POST 超时 8 秒；建议编排端 200 快速应答后异步处理 |
| 失败策略 | 回调失败仅记录告警日志，**当前不重试**；重要场景建议编排端同时消费 `/v1/events` SSE 做兜底，或按 `request_id` 幂等去重 |

---

## 4. 事件模型

所有事件公共字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `event` | string | `status` / `action` / `heartbeat` |
| `shop_id` | string | 店铺 ID |
| `run_id` | string | 发起指令或店铺当前的 `run_id` |
| `request_id` | string | 关联指令的幂等键（`heartbeat` 无） |
| `sku_id` | string | 店铺当前讲解 SKU |
| `ts` | int | Unix 秒级时间戳（网关补充） |
| `payload` | object | `status`/`action` 事件附带的 8010 引擎原始事件对象 |

### 4.1 `status` 事件（播报状态）

引擎 `status` 字段为 `start`（开始播报）/ `end`（播报结束）。**编排端应以 `status:"end"` 且 `request_id` 匹配作为一句播报完成的确认。**

```json
{"event":"status","shop_id":"shop_b","run_id":"run_20261224_shop_b_01","request_id":"b-r1-s1","status":"end","sku_id":"SKU-02","ts":1798021962,"payload":{"status":"end","request_id":"b-r1-s1"}}
```

### 4.2 `action` 事件（动作回执）

`status` 字段为：
- `action_done`：拿放动作执行完成（对应真实帧推进到目标状态）；
- `action_error`：动作执行失败或 SKU 错配；错配时附带 `reason: "sku_mismatch"`（同时 `POST /v1/command` 返回 409）。

```json
{"event":"action","shop_id":"shop_b","run_id":"run_20261224_shop_b_01","request_id":"b-r1-a1","status":"action_done","sku_id":"SKU-02","ts":1798021962}
{"event":"action","shop_id":"shop_b","status":"action_error","reason":"sku_mismatch","request_id":"b-r1-a2","sku_id":"SKU-03"}
```

### 4.3 `heartbeat` 事件（每 10 秒）

| 字段 | 类型 | 说明 |
|---|---|---|
| `speaking` | bool | 该店当前是否在播报 |
| `relay_up` | bool | 该店 Shopee RTMP 转推是否健康 |

```json
{"event":"heartbeat","shop_id":"shop_b","run_id":"run_20261224_shop_b_01","speaking":true,"relay_up":true,"ts":1798021962}
```

### 4.4 双确认推进时序（推荐）

```
编排端                                     执行端
  |-- POST /v1/command (action=lift, rid=a1) --->|
  |-- POST /v1/command (speak, rid=s1) --------->|
  |<-- event: status  start/end (s1) ------------|
  |<-- event: action  action_done (a1) ----------|
  |-- 两个回执齐备后推进下一句 / 下个 SKU ------->|
  |-- 换 SKU 前先 action=lower 回空手待机 ------->|
```

---

## 5. 错误码与常见问题

| HTTP | `msg` 典型值 | 原因与处理 |
|---|---|---|
| 400 | `invalid body` / `invalid action` / `invalid cmd` / `invalid shop_id` / `invalid request_id` / `invalid text` / `invalid sku_id` | 参数缺失或不符合 1.5 约束 |
| 400 | `invalid credential: ...` / `stream_config missing ...` | Shopee 凭据结构或状态不合法；检查 `session_id`、`allow_status`、`end_time`、`is_test`、`allow_production`、`domain_id` |
| 400 | `asset url must be https` / `asset sha256 mismatch` / `asset exceeds size limit` / `unsafe path in asset archive` | 成品包同步失败；改 https、核对 sha256、检查 zip |
| 400 | `face detection failed on N frames, first=[...]`（任务 `failed` 中的 `error`） | 视频有遮脸/转头/切镜；重生成或设 `strict` 自动回炉 |
| 400 | `audio is too quiet or mostly silent` / `audio is clipped` / `too much silence` / `audio duration ... out of range` | 参考录音不合格，重录 5–60 秒干净人声 |
| 400 | `asset exceeds memory limit 3072MB ...` | 高清视频过长；用 `trim_seconds` 截短、改 `720x1280` 或调大 `LIVE_ASSET_MAX_MB` |
| 403 | `forbidden: loopback only` / `forbidden: invalid token` | 非本机来源或 token 错误；通过 SSH 隧道访问并携带正确 `X-Gateway-Token` |
| 404 | `unknown shop` / `job not found` / `contact sheet not found` | 店铺未 `start`、任务 ID 错或联系表尚未生成 |
| 409 | `sku mismatch: action product must match current speak` | `action.sku_id` 与店铺 `current_sku` 不一致；先 `speak` 更新 SKU 或补齐 `sku_id` |
| 413 | `payload too large` | 普通 JSON 超过 32 MB |
| 500 | 内部异常文本 | 查看执行端网关日志 |
| 502 | `start failed: ...` / `speak failed: ...` / `action failed: ...` | 内部 8010/8030 服务异常（例如动作包未配置、素材 shape 不匹配） |

---

## 6. 对接实施步骤

1. **建立通道并验证鉴权**：编排端建立到执行端的 SSH 隧道（或内网 mTLS 代理），调用 `GET /health` 确认 `code:0`。
2. **准备素材**：
   - 上传形象与动作视频到 `POST /v1/assets/build`（`kind=avatar` / `kind=action_pack`，高清传 `target_size=1080x1920`，动作包传 `base_avatar` 继承尺寸，AI 视频建议 `strict=true`）；
   - 上传参考录音生成音色（`kind=voice`，取 `result.refaudio = voice:<asset_id>`）；
   - 轮询 `/v1/assets/jobs` 至 `done`，检查 `warnings:[]`、`hd_ready`、`registered:true`；
   - 用 `GET /v1/assets/contact/{asset_id}` 标定动作包的 `bounds` 与 `lower_start`。
   - 合规要求：不同店铺使用**可区分的 `avatar` 与 `refaudio`**，不得同一 AI 主播跨多账号开播。
3. **开播**：`POST /v1/shops` `action=start`，下发 `avatar`、`refaudio`、`action_pack`、`run_id`、`callback_url`、`callback_token` 与 `stream_config`。
4. **订阅事件**：实现 Webhook 接收（`X-Orchestrator-Token` 校验、按 `request_id` 幂等），并可选同时连 `GET /v1/events` 兜底。
5. **推内容**：按 4.4 双确认时序下发 `speak` 与 `action(lift/lower)`，换 SKU 前先 `lower`。
6. **巡检与自愈**：监控 `heartbeat.relay_up` 与 `/health`；网关重启后内存会话清空，编排端检测到 `shops` 中缺失该店时重新 `start`。
7. **联调脚本**：执行端自带 `tools/mock_orchestrator.py`，可一键验证鉴权、start、action+speak、幂等、SKU 错配拒绝、Webhook 与 stop：
   ```bash
   cd /opt/data/LiveTalking
   TOKEN=$(cat data/private/gateway_token)
   /usr/local/miniconda3/envs/py312/bin/python -u tools/mock_orchestrator.py --token "$TOKEN" --shop shop_probe
   ```

---

## 7. 画质、并发与容量参考

执行端管线：`数字人引擎(BGR 帧) → WHIP/VP8(≤8 Mbps) → MediaMTX → ffmpeg(libx264 6 Mbps CBR) → Shopee RTMP`。

| 项 | 默认/建议 | 备注 |
|---|---|---|
| 素材分辨率 | 形象与动作包一致；**推荐 1080×1920**，3 店并发建议 **720×1280** | 码率无法凭空生成细节，素材必须本身高清 |
| 单套素材内存 | 1080×1920 每帧约 6.2 MB；5 秒 idle ≈0.8 GB，15 秒动作 ≈2.3 GB | `LIVE_ASSET_MAX_MB=3072` 上限保护；动作包缓存 `LIVE_AVATAR_CACHE=4` |
| 并发 CPU（14 核实测估算） | 544×960 ≈1.7 核/路；720×1280 ≈2.5 核/路；1080×1920 ≈3.4 核/路 | 1080p 建议 1–2 店；掉帧时先看 `actual avg final fps` 是否低于 25 |
| 可调节环境变量 | `LIVE_RTC_VP8_*`、`LIVE_RELAY_VIDEO_*`、`HLS_BRIDGE_VIDEO_*`、`FLV_BITRATE`、`LIVE_ASSET_MAX_MB` 等 | 完整清单见 `docs/ORCHESTRATOR_API.md` 2.6.2 |

---

## 附录 A：内部音色服务接口（编排端通常不直接调用）

音色复刻服务监听 `127.0.0.1:8021`（loopback + 同一 `X-Gateway-Token`），底层 VoxCPM2 常驻模型。编排端**通过 `/v1/assets/build` (`kind=voice`) 注册音色，通过 `refaudio="voice:<asset_id>"` 使用**，无需直接访问 8021；以下仅供执行端内部联调参考。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/health` | `loaded`、`loading`、`load_error`、`model`、`sample_rate`、`voices` 数量；模型加载中 `loading:true` |
| `GET` | `/v1/voices` | 已注册音色列表 `voices:[{voice_id, refaudio, duration, sha256}]` |
| `POST` | `/v1/voices` | 注册音色 `{voice_id, wav_path}`（路径须在 `LIVE_VOICE_DIR` 内），返回 `{voice_id, refaudio, registered:true}` |
| `DELETE` | `/v1/voices/{id}` | 删除音色注册及对应合成缓存 |
| `POST` | `/v1/tts` | `{voice_id, text, cfg_value?, style?}` → `audio/wav`（16kHz float WAV，响应头 `X-Sample-Rate: 16000`）；`text` ≤400 字符，`cfg_value` ∈ `[1,5]` 默认 `2.0`，`style` ≤120 字符 |

性能参考（4090）：单句冷合成 RTF≈0.9（3.7s 音频约 3.2s），相同文本命中缓存约 0.04s；合成按句串行并缓存 16kHz PCM，2–3 店并发实时性需按实际话术长度压测。

---

## 附录 B：相关文件

| 文件 | 作用 |
|---|---|
| `docs/executor_api.openapi.yaml` | 本文档的 OpenAPI 3.0 机器可读定义（可导入 Postman / 生成 SDK） |
| `docs/ORCHESTRATOR_API.md` | 编排对接补充说明、AI 视频提示词模板、画质与环境变量清单 |
| `AVATAR_VIDEO_SPEC.md` | 形象/动作视频录制规格 |
| `docs/DEPENDENCIES.md` | 强依赖与模型文件校验说明 |
| `tools/mock_orchestrator.py` | 编排协议端到端联调脚本 |
