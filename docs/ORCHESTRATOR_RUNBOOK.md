# 编排端直播流程手册 · 照着做版

> **给谁看**：负责实现「编排端主循环」的开发者 / 团队 / AI。照这份做就能驱动执行端开一场直播、逐 SKU 讲解、换品、收尾、停播。
>
> **与另外两份文档的分工**：
> - 本文 = **运行流程规格**（顺序、状态机、事件确认、伪代码、验收），只讲一场直播怎么跑。
> - `docs/ORCHESTRATOR_INTEGRATION_GUIDE.md` = 全量接入指南（系统原理、素材生产、逐接口字段、排障、合规）。
> - `docs/executor_api.openapi.json` = 唯一机器契约（OpenAPI 3.0.3，可导入 Postman / Apifox），**字段定义以它为准**。
>
> **本文所有顺序都在执行端实跑验证过**：`tools/simulate_live_run.py --with-action-pack`，一轮开场白 + 2 个 SKU 的拿放讲解 + 收尾，10 个 `request_id` 双确认全部齐备。

---

## 1. 开工前必须拿到的 4 样东西

| 项 | 值 / 来源 | 说明 |
|---|---|---|
| `BASE` | `https://8186-cpod-1yluokeic8gh.pod.compshare.cn` | 执行端网关 HTTPS 入口；不需要 SSH 隧道，不要沿用历史 TCP 映射端口 |
| `TOKEN` | 部署方给的固定 token | 每个请求带请求头 `X-Gateway-Token: <TOKEN>` |
| `shop_id` | 如 `shop_a`，由编排端自定义 | `[A-Za-z0-9_-]{1,40}`；一场直播一个 ID；不同店不得共用同一 AI 主播形象/音色 |
| `avatar` / `refaudio` | 已上传并质检通过的形象 `asset_id`、公共音色名或 `voice:<asset_id>` | 没有可用素材时先用公共形象 + 公共音色跑通流程 |

连通自测（必须返回 `code:0`）：

```bash
curl -s -H "X-Gateway-Token: $TOKEN" "$BASE/health"
# {"code":0,"msg":"ok","data":{"ok":true,"shops":[],"ts":...}}
```

`data.shops` 是**当前内存中**的活跃店铺列表。网关重启会清空，编排端巡检发现自己的 `shop_id` 不在里面就必须重新 `start`——这是设计行为，不是故障。

---

## 2. 五条铁律（违反任意一条必出问题）

1. **`start` 只起画面，不自动说话。** 每一句口播都要编排端显式发 `cmd=speak`。开播后长时间沉默是正常现象，不是引擎坏了。

2. **`accepted:true` 只是入队，不代表播完。** 推进下一步的唯一依据是 SSE / Webhook 回执：`speak` 等 `status:end`，`action` 等 `action:action_done`。**禁止用固定 `sleep` 或"发完就走下一步"**，否则队列堆积、口播与动作错乱。

3. **换 SKU 的顺序是固定的**：`lower` 回空手 → **新 SKU 的 `speak`**（这一步确立 `current_sku`，同时承接介绍）→ 同 SKU 的 `lift` + 讲解 → `lower`。跳过 `speak` 直接拿新 SKU 发 `action`，会因 `current_sku` 仍是旧值返回 `409 sku_mismatch`。

4. **「拿起 / 展示 / 放下」是数字人动作帧状态机，不是三段视频。** 只有 `lift` / `lower` 两个指令；`lift` 完成后自动停在 hold 展示位，直到 `lower` 才放回。商品展示**成片**走 `play_clip`，但它会先 `interrupt_talk` 打断口播，**不能与 `speak` 并行**，且默认 `LIVE_CLIP_PLAYBACK_MODE=record` 只记录/回传事件、不切换直播画面；要播视频必须串行，以 `clip_playback_done` 作为下一条 `speak` 的触发条件。

5. **`request_id` 是幂等键，全局唯一且可安全重试。** 同一个 ID 重复提交不会重复播，返回 `{"duplicate":true,"request_id":"..."}`；网络超时拿不到响应时，**用同一个 `request_id` 重发**，不要换 ID。

> 合规硬约束：**Shopee 禁止纯预录循环**。上面的固定顺序是「流程骨架」，但实际话术节奏必须由评论问答、库存变化、真实互动事件驱动，不能写死无限重复同一段录音。

---

## 3. 事件确认模型（编排端必须先实现这一层）

### 3.1 两条消费通道，建议都做

| 通道 | 接入方式 | 用途 |
|---|---|---|
| **SSE（首选兜底）** | `GET /v1/events?shop_id=<shop_id>`，头带 `X-Gateway-Token` | 事件以 `data: {...}\n\n` 行推送，首条 `event: ready`，空闲约 15s 一条 `: keepalive`。**断线自动重连**（重连会补发最近 5 秒事件） |
| **Webhook（推荐主通道）** | `start` 时传 `callback_url` + `callback_token` | 执行端 POST 事件，带请求头 `X-Orchestrator-Token: <callback_token>`；编排端校验后按 `request_id` 幂等落库 |

SSE 事件对**所有订阅连接广播**，编排端多实例 + 测试页同时监听互不抢事件；不要自己再开一个共享队列去 `get()`。

### 3.2 事件匹配规则

事件公共字段：`event`（`status` / `action` / `heartbeat`）、`shop_id`、`run_id`、`ts`；`status` / `action` 事件另带 `request_id`、`sku_id`。

**匹配键 = `request_id` + `status`**，先按 `shop_id` 过滤。

| 你发过的指令 | 要等的终态事件 | 含义 |
|---|---|---|
| `cmd=speak` | `event:status, status:end` | 这句播完了，可以发下一句 / 下一步 |
| `cmd=action` | `event:action, status:action_done` | 动作帧已推进到目标状态（拿稳 / 放回） |
| `cmd=play_clip` | `clip_playback_done` | 展示片段播完，才允许下一条 `speak` |

**失败终态也要当终态处理**，否则编排端任务会悬空：网关对每个已 `accepted` 的 `speak` 做在途跟踪，TTS 失败或被打断时补发 `event:status, status:failed`：

| `reason` | 触发 | 编排端处理 |
|---|---|---|
| `speak_start_timeout` | 超过 25s 没收到 `status:start`（常见于 TTS 合成失败） | 标记该句失败，可重试 |
| `speak_end_timeout` | 已 `start` 但超时未 `end`（下限 90s，随文本长度增长） | 标记失败，先 `interrupt` 再重试 |
| `interrupted` | 被 `interrupt` / `play_clip` / `stop` / `update` 打断 | 按取消收口，不要当成功 |

`action_error(reason=sku_mismatch)` 同理：命令接口同时返回 `409`，说明 `sku_id` 与 `current_sku` 不一致。

### 3.3 巡检

`heartbeat` 每 10 秒一条，含 `speaking`、`relay_up`（真播时 Shopee RTMP 是否健康）、`is_true_live`、`preview_url`、`callback_url`。真播下 `relay_up=false`，或 `/health` 里店铺消失 → 重新 `start`。

---

## 4. 一场直播的标准调用序列

```mermaid
sequenceDiagram
    participant O as 编排端
    participant G as 执行端网关
    participant E as 8010 引擎

    O->>G: GET /health（巡检）
    O->>G: POST /v1/shops action=start（不自动说话）
    Note over O,E: 建立 SSE 订阅，确认 event: ready

    O->>G: cmd=speak 开场白 rid=opening
    E-->>O: status:end(opening)

    loop 每个 SKU
        O->>G: cmd=speak 介绍, sku_id=本SKU, rid=i（确立 current_sku）
        E-->>O: status:end(i)
        O->>G: cmd=action action=lift, sku_id=本SKU, rid=a1
        Note over O: 约 0.3s 后（动作先入队）
        O->>G: cmd=speak 讲解, sku_id=本SKU, rid=s1
        E-->>O: action:action_done(a1) + status:end(s1)
        Note over O: 双确认齐备才继续
        O->>G: cmd=action action=lower, sku_id=本SKU, rid=a2
        E-->>O: action:action_done(a2)
    end

    O->>G: cmd=speak 收尾 rid=closing
    E-->>O: status:end(closing)
    O->>G: POST /v1/shops action=stop
```

### 4.1 逐步规格表

| # | 动作 | 请求 | 必须等到 | 超时建议 | 不通过怎么办 |
|---|---|---|---|---|---|
| 0 | 巡检 | `GET /health` | `code:0` | 10s | 查入口地址/token；店铺不在 `shops` 里就走第 1 步 |
| 1 | 开播 | `POST /v1/shops action=start` | 响应 `destination` / `preview_url` | **≥120s**（1080p 首次加载慢） | `start failed: ...` 看 `msg`，多为动作包与主形象尺寸不匹配 |
| 1.5 | 订阅 | `GET /v1/events?shop_id=` | `event: ready` | 10s | 断线重连；同时检查 Webhook 是否可达 |
| 2 | 开场白 | `cmd=speak` rid=`opening` | `status:end` | 90s | `status:failed` → 按 reason 重试；`interrupt` 后重发 |
| 3.1 | 介绍本 SKU | `cmd=speak` **带 `sku_id`** | `status:end` | 90s | 同上 |
| 3.2 | 拿起展示 | `cmd=action action=lift` **带同 `sku_id`** | — | — | 与 3.3 一起等双确认 |
| 3.3 | 讲解（0.3s 后） | `cmd=speak` **带同 `sku_id`** | `action_done(a1)` **且** `end(s1)` | 90s | 缺 `action_done` 查 `sku_mismatch`；缺 `end` 按 reason 处理 |
| 3.4 | 放回 | `cmd=action action=lower` **带同 `sku_id`** | `action_done(a2)` | 30s | 未 `action_done` 不得进入下一个 SKU |
| 4 | 收尾 | `cmd=speak` rid=`closing` | `status:end` | 90s | 同上 |
| 5 | 停播 | `POST /v1/shops action=stop` | 200 | 10s | 停渲染、停 Shopee relay、回收预览转码 |

> **3.1 的 `sku_id` 不能省**：`speak` 会更新店铺的 `current_sku`，这是让 `lift` 通过 SKU 校验的前提。

---

## 5. 可直接复制的请求模板

以下统一用 `$BASE` / `$TOKEN`，`shop_id=shop_a` 举例。

### 5.1 开播（测试模式，不推 Shopee）

```bash
curl -s -X POST "$BASE/v1/shops" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "action": "start",
    "shop_id": "shop_a",
    "avatar": "avatar_49a80ab2-5830-5292-8765-74e639cb4aa4",
    "refaudio": "en-US-AriaNeural",
    "action_pack": null,
    "run_id": "run_20261231_shop_a_01",
    "callback_url": "https://your-orchestrator.example.com/livetalking/events",
    "callback_token": "<回调密钥>"
  }'
```

- **不传 `is_true_live`**（默认 0）→ `destination=preview`，画面进测试页 `preview_url`，**忽略任何 `stream_config`**。
- `action_pack` 显式传 `null` 表示空手讲解；**不传或写错会被全局动作包回退**，导致 544×960 与 1080p 尺寸冲突。
- 要用拿放动作，必须传与**主形象同机位/同尺寸**的动作包，例如已验证组合：
  ```json
  {"avatar":"wav2lip_host_calm2_20261215",
   "action_pack":{"avatar":"wav2lip_host_action33_20261215",
                  "bounds":[124,182,400,516],"lower_start":446,"step":1}}
  ```
  这两者是 544×960；**1080p 高清形象没有配套动作包，只能 `action_pack: null` 空手讲解**。
- `start` 会先清掉 8010 上同名残留会话再按本次参数重建，所以重新 `start` 换 `avatar` / `action_pack` / `refaudio` 一定生效。
- 返回：
  ```json
  {"code":0,"msg":"ok","data":{"shop_id":"shop_a","status":"started",
    "push_url":"http://127.0.0.1:8890/live/shop_a/whip",
    "refaudio":"en-US-AriaNeural","voice_fallback":false,
    "is_true_live":false,"destination":"preview",
    "preview_url":"https://8186-cpod-1yluokeic8gh.pod.compshare.cn/preview/shop_a"}}
  ```

### 5.2 订阅事件（SSE）

```bash
curl -sN -H "X-Gateway-Token: $TOKEN" "$BASE/v1/events?shop_id=shop_a"
```

### 5.3 一句话口播

```bash
curl -s -X POST "$BASE/v1/command" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"shop_id":"shop_a","cmd":"speak","sku_id":"SKU-PB20K",
       "request_id":"shop_a-run01-p1-intro",
       "text":"First up is our twenty thousand milliamp hour fast charging power bank."}'
```

返回 `{"code":0,"msg":"ok","data":{"accepted":true,"request_id":"..."}}` —— **入队，不是播完**。

### 5.4 拿起 / 放下

```bash
# lift：推进到 hold 帧并保持（展示产品）
curl -s -X POST "$BASE/v1/command" -H "X-Gateway-Token: $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"shop_id":"shop_a","cmd":"action","action":"lift",
       "sku_id":"SKU-PB20K","request_id":"shop_a-run01-p1-lift"}'

# lower：放回空手待机，换下一个 SKU 前必做
curl -s -X POST "$BASE/v1/command" -H "X-Gateway-Token: $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"shop_id":"shop_a","cmd":"action","action":"lower",
       "sku_id":"SKU-PB20K","request_id":"shop_a-run01-p1-lower"}'
```

### 5.5 立刻闭嘴 / 停播

```bash
curl -s -X POST "$BASE/v1/command" -H "X-Gateway-Token: $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"shop_id":"shop_a","cmd":"interrupt","request_id":"shop_a-run01-i1"}'

curl -s -X POST "$BASE/v1/shops" -H "X-Gateway-Token: $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"action":"stop","shop_id":"shop_a"}'
```

---

## 6. 编排端主循环伪代码（可直接翻译）

与 `tools/simulate_live_run.py` 完全一致，只是把话术换成你自己的商品数据。

```python
# 0) 连接 + 巡检
if shop_id not in GET("/health").data.shops:
    POST("/v1/shops", {"action":"start", "shop_id":shop_id,
                        "avatar":AVATAR, "refaudio":VOICE,
                        "action_pack":ACTION_PACK, "run_id":RUN_ID,
                        "callback_url":..., "callback_token":...})   # timeout >= 120s
start_sse("/v1/events?shop_id=" + shop_id)                        # 等 event: ready

# 事件收集器：按 (request_id, status) 匹配，带超时
def wait(rid, status, timeout=90):
    return events.wait_for(lambda e: e.get("request_id")==rid
                                    and e.get("status")==status, timeout)

def speak(tag, text, sku=None):
    rid = next_rid(tag)                    # 全局唯一，重试复用同一个
    POST("/v1/command", {"shop_id":shop_id,"cmd":"speak",
                         "request_id":rid,"text":text,
                         **({"sku_id":sku} if sku else {})})
    return rid

def action(tag, name, sku):
    rid = next_rid(tag)
    POST("/v1/command", {"shop_id":shop_id,"cmd":"action",
                         "action":name,"sku_id":sku,"request_id":rid})
    return rid

# 1) 开场白
wait(speak("opening", OPENING), "end")

# 2) 逐 SKU
for p in PRODUCTS:                      # 顺序由真实互动/库存事件决定，不是写死循环
    sku = p["sku_id"]
    wait(speak(f"{sku}-intro", p["intro"], sku), "end")     # 确立 current_sku

    a1 = action(f"{sku}-lift", "lift", sku)
    sleep(0.3)                                              # 动作先入队
    s1 = speak(f"{sku}-talk", p["detail"], sku)
    wait(a1, "action_done"); wait(s1, "end")                 # 双确认

    a2 = action(f"{sku}-lower", "lower", sku)
    wait(a2, "action_done")                                 # 回空手才换下一个 SKU

# 3) 收尾
wait(speak("closing", CLOSING), "end")

# 4) 停播或继续由评论问答事件驱动下一轮
POST("/v1/shops", {"action":"stop","shop_id":shop_id})
```

**事件收集器必须把 `status:failed` / `action_error` 也算终态**，否则超时后主循环会卡死在那个 `wait()`。

---

## 7. 异常与重试规则

| HTTP / 事件 | `msg` / `reason` 典型值 | 编排端动作 |
|---|---|---|
| 400 | `route not found: ...` | 路径写错，核对 OpenAPI 契约 |
| 400 | `invalid body` / `invalid shop_id` / `invalid request_id` / `invalid text` | 参数不合法，修正后重发 |
| 400 | `start failed: ...` / `rebuild failed: ...` | 冷启动或尺寸不匹配；检查 `action_pack` 与主形象 `img_size` |
| 403 | `forbidden: invalid token` / `client ip not allowed` | token 或出口 IP 白名单问题 |
| 409 | `unknown shop...` | 店铺没 `start`（或网关重启清空了）→ 重新 `start` |
| 409 | `sku mismatch: action product must match current speak` | 换 SKU 漏了"新 SKU 的 `speak`"这一步；补 `lower` → 新 SKU `speak` → `lift` |
| 502 | `start failed: ...` / `speak failed: ...` | 内部异常；用**同一 `request_id`** 重试 |
| 事件 | `status:failed` / `speak_start_timeout` | 标记该句失败，重试；连续失败换目标语种 `refaudio` |
| 事件 | `status:failed` / `speak_end_timeout` / `interrupted` | `interrupt` 后用同一 ID 重发 |
| 事件 | `action_error` / `sku_mismatch` | 修正 `sku_id` 顺序，不要直接重发 `action` |
| 拿到 **HTML** 而不是 JSON | 请求没打到网关 | 查入口地址 / 端口映射，别当成业务错误解析 |

补充：
- **客户端超时**：`start` ≥120s，普通 `command` ≥20s，SSE 自带 keepalive 不要设短读超时。
- **音色**：中文话术配 `en-*` 公共音色会被网关自动切到中文音色兜底，但**正式 Shopee 东南亚站点应按目标站点语言直接配置对应语种 `refaudio`**，不要依赖兜底。
- **测试页只读**：`https://8186-.../preview/{shop_id}` 只显示编排端 `speak` 下发的话术，不会自己生成话术；页面默认静音，点画面任意位置解锁声音。

### 7.1 测试页画面/声音是「全局单路」，不按 shop 区分（排查必看）

`/preview/flv/{shop_id}` 与 `/preview/flv/status/{shop_id}` 只校验这个 `shop_id` 的会话存在且非真播，然后**都代理同一个 8188 FLV 广播流**。这个广播流拉哪一路源，由 8188 的 `LIVE_PROXY_RTSP` 决定：

```
8010 → MediaMTX rtsp://127.0.0.1:8556/live/{某一个店}
     → 8188 FLVBroadcaster（唯一 1 路 VP8/Opus→H264/AAC）
     → 网关 /preview/flv/{任意 shop_id} → 所有测试页
```

**后果**：如果你在推 `961649735`，但 `LIVE_PROXY_RTSP` 还指向 `shop_a`，那么打开 `/preview/961649735` 看到的是 `shop_a` 的静止画面、听不到 `961649735` 的播报，而 8010 里 `961649735` 的 `notify start/end` 和 TTS 音频其实都正常。话术字幕走 `/preview/events/{shop_id}`（按店区分），所以字幕有、画面声音没有，也是这个症状。

**切换方法**（部署方操作，改完约 5 秒生效）：

```bash
# /etc/supervisor/conf.d/lt-test-proxy.conf
LIVE_PROXY_RTSP="rtsp://127.0.0.1:8556/live/961649735"
supervisorctl reread && supervisorctl update && supervisorctl restart lt-test-proxy
# 验证：curl 该店 /preview/flv/{shop_id}，ffprobe 应看到目标分辨率的 h264 + aac
```

- 这是当初为降 CPU 砍掉多路转码后的**单路折中**：任意时刻只有 1 个店的画面/声音能被测试页看到。
- 要 2–3 店同时各自可预览，必须按店各起 1 路 ffmpeg 转码并让网关按 `shop_id` 路由（1080×1920 ≈3.4 核/路），CPU 成本明显上升；生产真播走各自 `stream_config` 推 Shopee，不依赖这条测试页链路。
- `play_clip` 默认 `LIVE_CLIP_PLAYBACK_MODE=record` 模式只记录事件、**不切换真实推流源**。测试页为了便于验收，会在收到 `clip_playback_started` 时把同一份 clip 资产**叠加**在预览画面上播放（角标写明"测试页叠加预览（真实推流未切源）"），播完自动收起。也就是说：编排端推了 `play_clip`，测试页能看到展示片段，但真实直播间/推流源仍是数字人画面；要真实切源需部署方设 `switch`（见接入指南，尚未压测）。别把"测试页有叠加画面"误判成"真播已切源"。

### 7.2 两套"商品展示"机制别混用（2026-12-31 实测）

| 编排端指令 | 实际效果 | 当前 `961649735` 是否可用 |
| --- | --- | --- |
| `cmd=play_clip`（`clip_asset_id` / `clip_id`） | 插播一段**预先录好的商品展示成片**；先 `interrupt_talk` 打断当前口播，播完发 `clip_playback_done`。测试会话恒为 `record`（只回事件 + 测试页叠加预览）；`switch` 只对 `is_true_live=1` 真播会话生效、才真正切推流源（见 §8.1） | ✅ 可用：`display_a31f2c92-...` 已登记（5.084s / 720×1280 拖鞋展示成片），编排端本轮推的 `de8b253c-...` 播放状态 `done`、`mode=record` |
| `cmd=action` + `action=lift/lower` | 数字人**动作帧状态机**（拿起→展示→放下），不是视频；需要动作形象 + 核对过的动作包 | ❌ 实测返回 `action failed: {'code': -1, 'msg': 'no verified product action configured'}`——该店用的是高清形象 `avatar_49a80ab2-...`，按约束高清形象必须 `action_pack:null`，不支持动作 |

因此"没看到商品拿起放下的视频"的正确解读：本轮编排端推的是 `play_clip`（展示成片插播），不是 `action`；而 `record` 模式下真实推流源没切，所以此前测试页只显示数字人画面。现在测试页会叠加播放该片段（角标标注），能看到商品展示；**"拿起/放下"动作需要换成动作形象店（如 `wav2lip_host_calm2_20261215` + 动作包）才能用**。

### 7.3 多语种混合话术（中文 + 泰文，Shopee 泰国站）

编排端可直接在同一条 `cmd=speak` 里下发混合脚本文本，例如本轮那条：

```
咱们马上开启今天的精彩直播！接下来为大家介绍รองเท้าบ้าน คาพิบาลา ที่บ้าน รองเท้าแตะ ผ่อนคลายและมีความสุข。
```

执行端按 Unicode 脚本自动切段、各段用对应公共音色合成后拼成**一条**音频播放，编排端无需改任何参数、仍是单次 `status:start`/`status:end` 双确认：

| 脚本 | 音色 | 环境变量 |
| --- | --- | --- |
| 中日韩 | `zh-CN-XiaoxiaoNeural`（或编排端显式 `zh/ja/ko-*` 音色） | `LIVE_TTS_VOICE_CJK` |
| 泰文 | `th-TH-PremwadeeNeural` | `LIVE_TTS_VOICE_THAI` |
| 拉丁/其它 | 店铺音色，否则 `en-US-AriaNeural` | `LIVE_TTS_VOICE_LATIN` |

实测（2026-12-31）：中文段 `zh-CN-XiaoxiaoNeural` 4.80s + 泰文段 `th-TH-PremwadeeNeural` 4.22s，合成 7.26s，`start`/`end` 各一条；纯泰文话术同样正确出声（4.22s）。修复前中文音色读泰文会静默跳过泰文字符，症状正是"只能读中文，泰文不说话了"。用 `LIVE_TTS_MULTILANG=0` 可整体关闭分段（不推荐）。

---

## 8. 从测试模式切到真实 Shopee 开播

流程骨架、话术与动作节奏**完全不变**，只是开播参数换成 `is_true_live=1` + 完整 `stream_config`。建议先用第 5.1 节验完画面和声音，再用 `update` 热切换：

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

- `stream_config` 仅内存持有、不落盘、不进日志；`session_id` 必须与凭据内 `response.session_id` 一致。
- 真播成功标志：响应 `is_true_live=true`、`destination=shopee`，随后 `heartbeat.relay_up=true`。
- 切回测试：`{"action":"update","shop_id":"shop_a","is_true_live":0}`，立即停 Shopee relay。
- 真播时测试页不再转码（要看画面去 Shopee 后台）；`preview/events` 仍可用于只读话术字幕。

> `stream_config` 校验字段（`session_id` / `allow_status` / `credential` / `allow_production` / `domain_id`）与凭据规则见接入指南 6.2、错误码表见 8.2。

### 8.1 真播时把画面切成商品展示视频（`play_clip` 切源）

测试会话下 `play_clip` 只做「叠加预览」，**真实推流画面（推给 Shopee 的那路）不变**。要让 Shopee 直播间画面真的切换成展示成片，编排端照下面做：

**前置条件（缺一不可，2026-12-31 已固化并实测）**

| # | 条件 | 怎么确认 |
| --- | --- | --- |
| 1 | 部署方已设 `LIVE_CLIP_PLAYBACK_MODE=switch` | 网关进程 `/proc/<pid>/environ` 里有该变量；本环境已固定在 supervisor 配置 |
| 2 | 会话是 `is_true_live=1` 真播 | `/v1/shops` list 里该店 `is_true_live=true`、`destination=shopee` |
| 3 | `stream_config` 已下发有效凭据，relay 起来了 | `heartbeat.relay_up=true`；`8030/health` 里该店 `relay_up=true`。**没有有效凭据（relay_up=false）时切源接口虽能切本地 RTSP，但没有画面推到 Shopee** |
| 4 | 有已登记的 clip 资产 | `GET /v1/clip-assets/{asset_id}` 或 `GET /v1/clip-playbacks/{request_id}` 查得到 |

> ⚠️ `switch` **只对真播会话生效**：测试会话（`is_true_live=0`）即使部署方开了 `switch`，也仍然走 `record` + 测试页叠加预览，不会被误切、不会因店铺不在 relay 而失败。这是刻意的分流保护。

**调用序列（与测试模式的节奏完全一样，只是这次画面真变）**

```
1. 真播 start / update：is_true_live=1 + stream_config  → 等 heartbeat.relay_up=true
2. （可选）cmd=speak 介绍  → 等 status:end
3. cmd=play_clip（clip_asset_id=已登记资产）  → 返回 202，mode=switch
4. 等 SSE/Webhook 的 clip_playback_started（画面已切到成片）
5. 等 clip_playback_done（播完自动恢复数字人源）  → 再下一条 speak / 下一个 SKU
```

`play_clip` 请求模板（`duration` 不传则用资产真实时长，上限 `LIVE_CLIP_PLAYBACK_MAX_SEC=180`）：

```bash
curl -s -X POST "$BASE/v1/command" \
  -H "X-Gateway-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "shop_id": "shop_a",
    "cmd": "play_clip",
    "clip_asset_id": "display_xxxxxxxx-xxxx",
    "request_id": "<全局唯一>",
    "run_id": "<本场>",
    "sku_id": "53203634399"
  }'
```

**切源到底做了什么（部署方视角，便于排障）**

`play_clip` 受理后执行端：① `interrupt_talk` 打断口播；② ffmpeg 把该成片以 `-re -stream_loop -1 -c copy -f rtsp` 推到 `rtsp://127.0.0.1:8556/live/{shop_id}_clip`；③ 调 relay 控制接口 `POST 8030/source` 把该店推流源临时切到这条 RTSP；④ 等待 `duration`；⑤ 发 `clip_playback_done` 并用 `source:""` 恢复默认数字人源；⑥ 结束 ffmpeg。全程约 `1.5s 准备 + duration`。

**事件与失败处理**

| SSE / Webhook `status` | 含义 | 编排端动作 |
| --- | --- | --- |
| `clip_playback_started` | 已切源、正在播成片 | 不要下一条 `speak`（会被打断或叠音） |
| `clip_playback_done` | 播完并已恢复数字人源 | 才允许下一条 `speak` / 下一个 SKU |
| `clip_playback_failed` | 切源失败（如 ffmpeg/relay 异常） | 查 `reason`；执行端会自动恢复源，编排端按取消收口、可重试 |

也可用 `GET /v1/clip-playbacks/{request_id}` 轮询 `status`（`playing`/`done`/`failed`）与 `mode`（`switch`/`record`）兜底。

**切源只影响 Shopee 那路画面，不影响测试页**：8188 测试页是独立单路 FLV 代理（见 §7.1），切源切的是 relay 推给 Shopee 的 RTSP 输入。真播期间要看真实画面请去 Shopee 直播后台；`preview/events` 仍可用于只读话术字幕。

**实测记录（2026-12-31，零外推方式验证链路本身）**：用 relay 已注册但无有效凭据的 `shop_b`（`relay_up=false`，确保不会真推 Shopee）走完整链路，ffmpeg 推 `live/shop_b_clip` 成 `h264/720×1280 + aac`、`8030/source` 切源返回 `ok`、`/health` 的 source 变为 clip 路径、播完 `_play_clip_switch` 发出 `clip_playback_done` 并自动恢复默认源，无残留 ffmpeg；同一时刻全局 `switch` 开着，预览店 `961649735` 的 `play_clip` 仍为 `mode=record/done`、叠加预览不受影响。**真推 Shopee 需编排端在 `stream_config` 下发有效凭据令 `relay_up=true`，这一步未替编排端执行。**

---

## 9. 实测基线（验收时对照）

`sim-full-run-003`：`shop_a` 测试模式、`--with-action-pack`、开场白 + 2 个 SKU + 收尾，一轮约 **80 秒**，10 个 `request_id` 双确认全部齐备：

| 步骤 | 实测耗时 |
|---|---|
| 开场白 `status:end` | 8.6s |
| `SKU-PB20K` 介绍 `end` | 5.0s |
| `SKU-PB20K` `lift` `action_done` | 2.6s |
| `SKU-PB20K` 讲解 `end` | 21.4s |
| `SKU-PB20K` `lower` `action_done` | 3.4s |
| `SKU-CABLE60W` 介绍 `end` | 7.2s |
| `SKU-CABLE60W` `lift` `action_done` | 2.6s |
| `SKU-CABLE60W` 讲解 `end` | 17.6s |
| `SKU-CABLE60W` `lower` `action_done` | 3.4s |
| 收尾 `end` | 11.8s |

如果你的某一步明显偏离，先看是不是漏了 `wait()` 或把 `accepted` 当成播完；动作类固定 2.6s / 3.4s，播报类随文本长度线性增长。

可直接复跑验证你的实现：

```bash
export LIVE_GATEWAY_TOKEN='<token>'
python tools/simulate_live_run.py \
  --base "$BASE" --shop shop_a --with-action-pack --run-id <你的run_id>
```

---

## 10. 编排端交付前自检清单

- [ ] `/health` 带 `X-Gateway-Token` 返回 `code:0`；无 token 时确认返回 403 而不是当成宕机。
- [ ] SSE 订阅能收到 `event: ready` 和 `heartbeat`；断线会自动重连且能补收事件。
- [ ] `start` 之后**不主动发 `speak` 就保持沉默**，符合"start 不自动说话"。
- [ ] 每句 `speak` 都等 `status:end`；每个 `action` 都等 `action_done`；`lift + 讲解` 等**双确认**。
- [ ] 事件收集器把 `status:failed` / `action_error` 当终态，不会卡死 `wait()`。
- [ ] `request_id` 全局唯一、重试复用同 ID；重复提交验证过返回 `duplicate:true`。
- [ ] 换 SKU 顺序为 `lower` → 新 SKU `speak`（带 `sku_id`）→ `lift` + 讲解 → `lower`；故意错配能收到 `409 sku_mismatch` 并有兜底。
- [ ] 客户端超时：`start` ≥120s；没有用固定 `sleep` 代替事件确认。
- [ ] 巡检 `/health` 发现店铺消失会自动重新 `start`；真播下 `relay_up=false` 有告警/重连。
- [ ] 话术节奏由评论问答 / 库存 / 互动事件驱动，不是无限重复同一段录音（Shopee 合规）。
- [ ] 目标站点语言的 `refaudio` 已配置；不同店使用了不同形象/音色。
- [ ] `stop` 能停渲染、停 relay、回收预览转码。

---

**参考文件**：`tools/simulate_live_run.py`（可运行演练）、`docs/executor_api.openapi.json`（机器契约）、`docs/ORCHESTRATOR_INTEGRATION_GUIDE.md` 第 5、6、7、8 节（字段与排障细节）。
