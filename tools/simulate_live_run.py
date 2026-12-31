#!/usr/bin/env python3
"""模拟真实直播的编排端主循环（测试模式，不推 Shopee）。

按执行端真实契约演练：
  start → 开场白 → 逐 SKU「介绍 → 拿起+展示并讲解 → 放下」→ 收尾

核心纪律：
  1. start 不自动说话；每一句都要编排端发 cmd=speak。
  2. accepted 只是入队；推进下一步必须等 SSE 回执（status:end / action:action_done）。
  3. 换 SKU 前必须 action=lower 回到空手，且 action 的 sku_id 必须与当前 current_sku 一致。
  4. action=lift/lower 是数字人动作帧状态机，不是视频；play_clip 会打断口播，不能与 speak 并行。
  5. 本脚本不传 is_true_live，也不接触任何 Shopee 凭据。

用法：
  export LIVE_GATEWAY_TOKEN='<token>'
  python tools/simulate_live_run.py --base https://<domain> --shop shop_a
"""

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_ACTION_PACK = {
    "avatar": "wav2lip_host_action33_20261215",
    "bounds": [124, 182, 400, 516],
    "lower_start": 446,
    "step": 1,
}

# 演练脚本：真实商品话术，按 SKU 串行讲解；lift 后保持 hold（展示产品）直到 lower。
OPENING = (
    "Hi everyone, welcome to the live show. Today we have two accessories for your phone, "
    "and I will walk you through each one step by step."
)
PRODUCTS = [
    {
        "sku_id": "SKU-PB20K",
        "intro": "First up is our twenty thousand milliamp hour fast charging power bank.",
        "detail": (
            "Take a closer look: it supports twenty two and a half watt fast charging, "
            "gives about two full charges for most phones, and is airline approved. "
            "The matte body fits easily in your bag. Retail price is one hundred fifty eight yuan, "
            "but in this live session it is only seventy nine yuan."
        ),
    },
    {
        "sku_id": "SKU-CABLE60W",
        "intro": "Next we have the matching sixty watt fast charging cable.",
        "detail": (
            "Here it is in my hand: the braided jacket resists tangling, the connector fits snugly, "
            "and it works with the power bank I just showed you for full speed charging. "
            "It is included free with the power bank today, or available separately at nineteen yuan."
        ),
    },
]
CLOSING = (
    "That is all for these two items. Tap the shopping bag to check stock and place your order, "
    "and tell us in the comments which one you want to see again."
)


class EventCollector:
    """消费 GET /v1/events 的 SSE 事件，按 request_id + status 做双确认。"""

    def __init__(self, base: str, token: str, shop_id: str):
        self.base = base.rstrip("/")
        self.token = token
        self.shop_id = shop_id
        self.events = []
        self.lock = threading.Lock()
        self.stop_ev = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            with self.lock:
                if self.events:
                    return
            time.sleep(0.1)
        raise RuntimeError("SSE 事件流未能建立")

    def stop(self):
        self.stop_ev.set()

    def _run(self):
        qs = urllib.parse.urlencode({"shop_id": self.shop_id})
        url = f"{self.base}/v1/events?{qs}"
        while not self.stop_ev.is_set():
            try:
                req = urllib.request.Request(url, headers={"X-Gateway-Token": self.token})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    for raw in resp:
                        if self.stop_ev.is_set():
                            return
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        try:
                            ev = json.loads(line[5:].strip())
                        except ValueError:
                            continue
                        with self.lock:
                            self.events.append(ev)
            except Exception:
                time.sleep(1)

    def wait(self, rid: str, status: str, timeout: float = 90) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.lock:
                for ev in self.events:
                    if ev.get("request_id") == rid and ev.get("status") == status:
                        return ev
            time.sleep(0.2)
        raise TimeoutError(f"等待事件超时: request_id={rid} status={status}")


class Orchestrator:
    def __init__(self, base: str, token: str, shop_id: str):
        self.base = base.rstrip("/")
        self.token = token
        self.shop_id = shop_id
        self.seq = int(time.time() % 100000)
        self.collector = EventCollector(base, token, shop_id)

    def next_rid(self, tag: str) -> str:
        self.seq += 1
        return f"sim-{self.shop_id}-{tag}-{self.seq}"

    def post(self, path: str, body: dict) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method="POST",
            headers={"X-Gateway-Token": self.token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            result = json.loads(exc.read().decode("utf-8"))
        if result.get("code") != 0:
            raise RuntimeError(f"{path} 失败: {result}")
        return result["data"]

    def speak(self, tag: str, text: str, sku_id: str | None = None) -> str:
        rid = self.next_rid(tag)
        body = {"shop_id": self.shop_id, "cmd": "speak", "request_id": rid, "text": text}
        if sku_id:
            body["sku_id"] = sku_id
        self.post("/v1/command", body)
        return rid

    def action(self, tag: str, name: str, sku_id: str | None = None) -> str:
        rid = self.next_rid(tag)
        body = {"shop_id": self.shop_id, "cmd": "action", "action": name, "request_id": rid}
        if sku_id:
            body["sku_id"] = sku_id
        self.post("/v1/command", body)
        return rid

    def step(self, label: str, rids: list[tuple[str, str]], timeout: float = 90):
        t0 = time.time()
        for rid, status in rids:
            ev = self.collector.wait(rid, status, timeout)
            print(f"  [回执] {label:22s} {status:12s} {round(time.time() - t0, 1):5.1f}s "
                  f"rid={rid}" + (f" sku={ev.get('sku_id')}" if ev.get("sku_id") else ""))
        print(f"  [完成] {label} · 共 {round(time.time() - t0, 1)}s")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("LIVE_GATEWAY_BASE", "http://127.0.0.1:8186"))
    ap.add_argument("--token", default=os.environ.get("LIVE_GATEWAY_TOKEN", ""))
    ap.add_argument("--shop", default="shop_a")
    ap.add_argument("--run-id", default="")
    ap.add_argument("--avatar", default="", help="形象 ID；默认按是否启用动作包选已验证组合")
    ap.add_argument("--refaudio", default="en-US-AriaNeural")
    ap.add_argument("--with-action-pack", action="store_true",
                    help="下发真实拿放动作包（自动切换到配套 544x960 形象）；默认空手讲解")
    ap.add_argument("--no-start", action="store_true", help="沿用云端已存在的会话")
    args = ap.parse_args()
    if not args.token:
        sys.exit("缺少 LIVE_GATEWAY_TOKEN")

    avatar = args.avatar or (
        "wav2lip_host_calm2_20261215" if args.with_action_pack
        else "avatar_49a80ab2-5830-5292-8765-74e639cb4aa4"
    )
    orch = Orchestrator(args.base, args.token, args.shop)
    orch.collector.start()
    try:
        if not args.no_start:
            body = {
                "action": "start",
                "shop_id": args.shop,
                "avatar": avatar,
                "refaudio": args.refaudio,
                "action_pack": DEFAULT_ACTION_PACK if args.with_action_pack else None,
            }
            if args.run_id:
                body["run_id"] = args.run_id
            # 不传 is_true_live / stream_config → 默认测试直播页
            data = orch.post("/v1/shops", body)
            print(f"[开播] shop={args.shop} destination={data.get('destination')} "
                  f"preview={data.get('preview_url')} action_pack={'已启用' if args.with_action_pack else '空手'}")
        else:
            print(f"[沿用会话] shop={args.shop}")

        rid = orch.speak("opening", OPENING)
        print("[步骤1] 开场白")
        orch.step("开场白", [(rid, "end")])

        for idx, prod in enumerate(PRODUCTS, 1):
            sku = prod["sku_id"]
            print(f"[步骤{idx + 1}] 产品 {sku}：介绍 → 拿起+展示并讲解 → 放下")
            rid_intro = orch.speak(f"p{idx}-intro", prod["intro"], sku)
            orch.step(f"{sku} 介绍", [(rid_intro, "end")])

            # 此时 current_sku 已切到本 SKU；lift 略早于讲解话术下发，动作先入队
            rid_lift = orch.action(f"p{idx}-lift", "lift", sku)
            time.sleep(0.3)
            rid_talk = orch.speak(f"p{idx}-talk", prod["detail"], sku)
            orch.step(f"{sku} 拿起+展示讲解", [(rid_lift, "action_done"), (rid_talk, "end")])

            rid_lower = orch.action(f"p{idx}-lower", "lower", sku)
            orch.step(f"{sku} 放下", [(rid_lower, "action_done")])

        rid = orch.speak("closing", CLOSING)
        print("[收尾] 引导下单与互动")
        orch.step("收尾", [(rid, "end")])
        print("\n[演练完成] 全程仅由编排端驱动，测试页无自动演示话术。")
    finally:
        orch.collector.stop()


if __name__ == "__main__":
    main()
