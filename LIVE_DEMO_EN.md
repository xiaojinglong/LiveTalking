# 30 分钟英文直播测试 · 使用说明

## 打开演示

浏览器打开（务必带 `?demo=1`）：

```
http://127.0.0.1:18186/?demo=1
```

页面会自动：
- 把 205 条英文话术填入「弹幕编排」框
- 基础间隔设为 4.5 秒、随机抖动设为 0
- 音色显示 EN·Aria（微软英文女声）

## 开播三步

1. 点右上角「开启声音」（或画面左下角「已静音」）
2. 确认「打断当前话术」已勾选
3. 点「开始发送」

## 中途插入问答（5 次）

脚本里每一行 `(PAUSE — insert Q&A ...)` 就是插入点。到点时：

1. 点「暂停」
2. 在底部「单条弹幕」输入框依次发送下方 3 句（每次等她说完再发下一句）
3. 点「继续」，从原位置接着讲

### Q1 · 第 4 款后（约 07:00）
- Someone's asking if we can go any lower on the price.
- Honestly, this is already our lowest — but I'm throwing in a free charging cable, so you save another thirty.
- Alright, let's move on. Number five is coming up and it's a big one.

### Q2 · 第 8 款后（约 13:00）
- A few of you are asking about shipping time.
- Order today and it ships within forty-eight hours — mainland orders arrive in two to three days.
- Good question. Now let's look at number nine, the portable blender.

### Q3 · 第 12 款后（约 18:00）
- Someone asked if this comes with a warranty.
- Yes — twelve months, and if anything goes wrong we replace it, no questions asked.
- Okay, back to the show. Number thirteen is a skincare steal.

### Q4 · 第 16 款后（约 22:00）
- I see a question — is this gift-wrapping available?
- It is. Just leave a note at checkout and we'll add a free gift card and ribbon.
- Let's continue with number seventeen, everyone.

### Q5 · 第 19 款后（约 24:30）
- Lots of you are asking about the final phone — when is it coming?
- Right now, next up. Stay tuned because the price is going to shock you.
- Here it is — our grand finale, number twenty.

## 技术说明

- 英文 TTS 用 EdgeTTS `en-US-AriaNeural`：本地中文模型 aishell3 读英文会 OOV 全部丢弃（实测 60 字符只合成 1 秒静音），所以英文必须走 EdgeTTS。
- 启动脚本用 `LANG_MODE=en`（默认）走英文；要切回中文：`LANG_MODE=zh ./start_live.sh`。
- 205 条话术、页面预估 1224 秒；实际朗读因英文语速会更长，约 25-30 分钟。
- 问答必须「暂停→快发→继续」，因为队列话术和快发问答都带 interrupt，不暂停会被下一条抢断。
