# 数字人直播系统骨架（Shopee）

这是一套**可直接交给技术团队对接的代码骨架**，不是成品。
它把「数字人」抽象成统一接口，让**内容开发**和**选哪家数字人服务**解耦：
你现在研究买谁家的形象，团队可以先按接口开发，定了服务商只改一个适配器。

---

## 一、整个系统怎么跑（就是你问的"流程"）

```text
启动数字人会话 ──> 得到一条持续的直播流 ──> 推给 Shopee
        │
        ├─ 状态机决定"下一句讲什么"
        │        ↓
        │   LLM + 商品事实 → 生成一句台词
        │        ↓
        │   send_text 送进去 → 数字人开口说（口型/声音/画面自动生成）
        │
        └─ 收到弹幕 → QA引擎(FAQ/知识库/LLM) → 护栏检查 → send_text 回答
```

**关键认知**（前面几轮已解释清楚）：
- 你不是"生成一段视频再播"，而是"开一条持续的流，不停往里送台词"；
- 你送的是**台词**，不是提示词；提示词是给 LLM 用来"决定说什么"的；
- 你能控制"说什么、画面叠什么图层"，控制不了"举手、拿商品"这类精细动作。

---

## 二、目录结构

```text
live_system/
├── main.py                    主编排（主循环，读懂这个文件就懂全局）
├── avatar/
│   ├── base.py                ★ 数字人统一接口（5 个方法）
│   ├── aliyun.py              阿里云适配器示例（占位，需按官方文档核对）
│   ├── mock.py                本地模拟器（不买服务也能跑通）
│   └── __init__.py
├── brain/
│   ├── knowledge.py           商品知识表（价格/优惠/FAQ，事实唯一来源）
│   ├── script_engine.py       直播状态机（开场→讲品→促单→换品）
│   ├── qa_engine.py           弹幕问答（规则→知识库→LLM）
│   ├── safety.py              护栏（敏感词/事实校验/去重限频/人工接管）
│   ├── llm.py                 LLM 客户端（OpenAI 兼容，可换豆包/通义）
│   └── __init__.py
├── adapters/
│   ├── shopee_comment.py      ★ Shopee 评论接入占位（你们已有 API）
│   ├── pusher.py              ★ 推流占位（你们已有能力）
│   └── __init__.py
└── data/
    └── products.json          商品知识表示例
```

★ = 你需要重点对接/替换的地方。

---

## 三、马上能跑（无需买任何服务）

```bash
# 在项目根目录 D:/www/LiveTalking 下，用之前建好的 .venv
DEMO_COMMENT=1 .venv/Scripts/python.exe live_system/main.py
```

会看到：数字人"讲"商品 → 3 秒后自动注入一条"多少钱？" → 数字人按商品表回答 → 进入下一句。
这就是完整闭环的演练，速度为模拟值。

停播：按 Ctrl+C。

---

## 四、接真实服务时，按顺序做 4 件事

### 1. 定数字人服务商，填 `avatar/` 适配器
现在 `base.py` 定义了 5 个标准方法：

| 方法 | 作用 |
|---|---|
| `start_session(config)` | 启动会话，返回 session_id |
| `send_text(session_id, text, interrupt)` | 送一句台词（interrupt=是否打断） |
| `get_stream_url(session_id)` | 拿到持续视频流地址 |
| `on_speak_event(callback)` | 注册"开始说/说完/出错"回调 |
| `stop_session(session_id)` | 关播 |

`aliyun.py` 是填好的**结构示例**（字段名标了 TODO，**以官方文档为准**）。
换任何服务商，新写一个实现这 5 个方法的类，然后在 `main.py` 的 `build_provider()` 换成它即可。

### 2. 填 Shopee 评论接入（`adapters/shopee_comment.py`）
在 `poll_loop()` 里调你们现有的 Shopee API 拉评论，构造 `Comment` 对象 `emit` 即可；
或走 webhook 用 `handle_webhook()`。

### 3. 填推流（`adapters/pusher.py`）
把 Shopee 给你的 RTMP 地址传进 `StreamPusher()`。
数字人若直接输出 RTMP 最简单；若输出 WebRTC，用 ffmpeg 转推（示例已给）。

### 4. 填真实 LLM（`main.py` 的 `_real_llm()`）
填 API Key / base_url / model。`__init__.py` 里的 `LLMClient` 用 OpenAI 兼容接口，豆包/通义/DeepSeek 都能接。

---

## 五、买数字人服务前，务必先验证这 6 项（别直接买年包）

| # | 测试项 | 预期 |
|---|---|---|
| 1 | 发第一条文本 | 数字人开始播报 |
| 2 | 播报中发第二条文本 | 能继续播/能插话 |
| 3 | `interrupt=true` | 能打断上一条 |
| 4 | 连续发 10 条 | 不乱序、不卡死 |
| 5 | 播报回调 | 知道"开始说/说完"的时刻 |
| 6 | 输出流地址 | 能拿到持续流并推给 Shopee |

**6 项都过，再买；任何一项过不了，说明它做不了 Shopee 实时弹幕问答。**

另外必须确认：
- 支持你目标站点的语言（马来站英语/马来语、泰国站泰语、印尼站印尼语…）
- 支持 RTMP 或可转 RTC→RTMP
- 画面能叠 AI 标识 + 商品图 + 字幕
- 有商用授权、肖像/声音合规

---

## 六、合规护栏（已内置，别删）

- `safety.py` 里敏感词、事实校验、去重限频、人工接管开关都已实现；
- `qa_engine.py` 对"疗效/绝对化"等高风险问题不自动回答；
- 价格/优惠/库存只读 `products.json`，**绝不让 LLM 编造**。

Shopee 硬性要求：AI 标识常驻、不能纯预录循环、不能误导宣传、每店独立形象。

---

## 七、已知占位清单（团队接手逐条填）

- [ ] `avatar/aliyun.py`：按官方文档核对 endpoint、鉴权、字段名
- [ ] `adapters/shopee_comment.py`：接真实 Shopee 评论 API
- [ ] `adapters/pusher.py`：填 Shopee RTMP 地址、核对推流编码参数
- [ ] `main.py build_provider()`：换成你买的数字人实现
- [ ] `main.py _real_llm()`：填 LLM Key
- [ ] `data/products.json`：换成你的真实商品（价格必须核对）
- [ ] 商品图层叠加：数字人画面上叠商品图/价格/字幕（用服务商图层能力或 ffmpeg 合成）
