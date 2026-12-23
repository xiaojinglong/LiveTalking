# 编排端对接说明（执行端网关 v1）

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
| POST | `/v1/assets` | 形象/动作包同步（https 签名 URL + sha256） |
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
