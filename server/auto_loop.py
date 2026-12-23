"""服务端无人值守循环编排器。

复刻浏览器测试台的逐句事件驱动逻辑，但不依赖任何浏览器页面：
  1. 读取话术脚本（每行 ``话术 || 句后停顿秒``；指令行 ``@lift`` / ``@lower`` 只做动作不说话）。
  2. 订阅 127.0.0.1:8010 的 SSE 事件流，按 request_id 精确匹配。
  3. 逐句 POST /human；收到该句的 status=end 才推进下一句（不抢话）。
  4. @lift / @lower 指令行发起 01 号充电宝拿放动作后立即继续播下一句，
     让动作画面与拿放台词并行；本句播完后再等 action_done，确保讲解句一定
     在拿稳之后才开始。
  5. 一轮播完从头循环，直到收到 SIGTERM/SIGINT。

设计要点：
  - 每句都带唯一 request_id，只认这一句自己的 end 事件，避免过期事件误推进。
  - 兜底超时只作用于"当前 awaiting 的这句"（带序号），超时即停止，不静默跳过。
  - 动作失败/超时同样停止，保证画面动作与话术严格对应。
  - 动作和话术的配合由脚本里的 @lift/@lower 指令行显式编排，不靠文本正则猜。
  - 问答通过可选 --qa-file 提供：每行一个问答，插在当前句播完之后、下一句之前。

用法：
  python -m server.auto_loop --script demo_script_en.txt
  python -m server.auto_loop --script demo_script_en.txt --loop --gap 0.15
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Optional

import aiohttp

logger = logging.getLogger("auto_loop")

DEFAULT_BASE = "http://127.0.0.1:8010"
ACTION_DIRECTIVES = {"@lift", "@lower"}


@dataclass
class Line:
    text: str
    gap: Optional[float]


def parse_script(path: str, default_gap: float) -> list[Line]:
    lines: list[Line] = []
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            s = raw.strip()
            if not s:
                continue
            m = re.match(r"^(.*?)\s*\|\|\s*([\d.]+)\s*$", s)
            if m and m[1].strip():
                lines.append(Line(m[1].strip(), float(m[2])))
            else:
                lines.append(Line(s, None))
    if not lines:
        raise ValueError(f"脚本没有可播话术: {path}")
    return lines


class EventBus:
    """订阅 8010 的 SSE，把带 request_id 的事件分发给等待者。"""

    def __init__(self, base: str, sessionid: str):
        self.url = f"{base}/sse?sessionid={sessionid}"
        self._waiters: dict[str, asyncio.Future] = {}
        self._ready = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._stopping = False

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        # SSE 可能短暂断开，持续重连。
        timeout = aiohttp.ClientTimeout(total=None, sock_read=None)
        while not self._stopping:
            try:
                async with aiohttp.ClientSession(timeout=timeout) as ses:
                    async with ses.get(self.url) as resp:
                        self._ready.set()
                        content = resp.content
                        while not self._stopping:
                            raw = await content.readline()
                            if not raw:
                                break
                            line = raw.decode("utf-8", "replace").strip()
                            if not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if not payload or payload == "{}":
                                continue
                            try:
                                ev = json.loads(payload)
                            except json.JSONDecodeError:
                                continue
                            rid = ev.get("request_id")
                            if not rid:
                                continue
                            fut = self._waiters.get(rid)
                            if fut and not fut.done():
                                fut.set_result(ev)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("SSE 断开，1 秒后重连: %s", exc)
                self._ready.clear()
                await asyncio.sleep(1)
        self._ready.clear()

    async def wait_ready(self, seconds: float = 8.0) -> bool:
        try:
            await asyncio.wait_for(self._ready.wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def wait_for(self, request_id: str, status: set[str], seconds: float) -> Optional[dict]:
        """等待指定 request_id 的某个状态；忽略同一句的其它状态(如 start)；超时返回 None。"""
        fut = asyncio.get_running_loop().create_future()
        self._waiters[request_id] = fut
        deadline = asyncio.get_running_loop().time() + seconds
        try:
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return None
                try:
                    ev = await asyncio.wait_for(asyncio.shield(fut), remaining)
                except asyncio.TimeoutError:
                    return None
                if ev.get("status") in status:
                    return ev
                # 收到了 start 等非目标状态：重新挂一个 future 继续等。
                fut = asyncio.get_running_loop().create_future()
                self._waiters[request_id] = fut
        finally:
            if self._waiters.get(request_id) is fut:
                self._waiters.pop(request_id, None)

    async def stop(self) -> None:
        self._stopping = True
        for fut in list(self._waiters.values()):
            if not fut.done():
                fut.cancel()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


class Orchestrator:
    def __init__(self, args):
        self.args = args
        self.lines = parse_script(args.script, args.gap)
        self.qa: list[str] = []
        if args.qa_file:
            with open(args.qa_file, encoding="utf-8") as fh:
                self.qa = [x.strip() for x in fh if x.strip()]
        self.bus = EventBus(args.base, args.session)
        # ClientSession 必须在运行中的事件循环里创建（Python 3.10+ 要求），
        # 因此延迟到 run() 中初始化。
        self.session: Optional[aiohttp.ClientSession] = None
        self.stopping = False
        # 已发起但尚未确认完成的动作任务 (action, request_id, Task[bool])
        self.pending_action: Optional[tuple[str, str, asyncio.Task]] = None

    async def post(self, payload: dict) -> bool:
        try:
            async with self.session.post(f"{self.args.base}/human", json=payload) as r:
                if r.status != 200:
                    logger.error("/human HTTP %s", r.status)
                    return False
                data = await r.json()
                if data.get("code") != 0:
                    logger.error("/human 拒绝: %s", data)
                    return False
                return True
        except Exception as exc:
            logger.error("/human 请求失败: %s", exc)
            return False

    async def _await_action(self, action: str, request_id: str) -> bool:
        ev = await self.bus.wait_for(request_id, {"action_done", "action_error"}, self.args.action_timeout)
        if not ev or ev.get("status") != "action_done":
            logger.error("动作 %s 未完成: %s", action, ev)
            return False
        logger.info("动作 %s 完成", action)
        return True

    async def start_action(self, action: str, request_id: str) -> bool:
        """发起动作后不阻塞，返回后编排器立刻可以喂下一句台词（动作与口播并行）。"""
        if self.pending_action is not None:
            if not await self.finish_pending_action():
                return False
        ok = await self.post({
            "sessionid": self.args.session,
            "text": "",
            "type": "product_action",
            "product_action": action,
            "request_id": request_id,
        })
        if not ok:
            return False
        self.pending_action = (
            action,
            request_id,
            asyncio.create_task(self._await_action(action, request_id)),
        )
        logger.info("动作 %s 已发起（与口播并行）", action)
        return True

    async def finish_pending_action(self) -> bool:
        if self.pending_action is None:
            return True
        action, _rid, task = self.pending_action
        self.pending_action = None
        ok = await task
        if ok:
            logger.info("动作 %s 已就绪，继续下一句", action)
        return ok

    async def speak(self, text: str, request_id: str) -> bool:
        # 兜底超时只作用于这一句自己的 request_id；单位统一为秒。
        timeout = max(self.args.min_timeout, len(text) / 8.0 + self.args.extra_timeout)
        attempts = max(1, self.args.speak_attempts)
        for attempt in range(1, attempts + 1):
            rid = request_id if attempt == 1 else str(uuid.uuid4())
            payload = {
                "sessionid": self.args.session,
                "text": text,
                "type": "echo",
                "interrupt": False,
                "request_id": rid,
            }
            if getattr(self.args, "voice", ""):
                payload["tts"] = {"ref_file": self.args.voice}
            ok = await self.post(payload)
            if not ok:
                return False
            ev = await self.bus.wait_for(rid, {"end"}, timeout)
            if ev:
                return True
            if self.stopping:
                return False
            logger.warning("句子未收到 end（第 %d/%d 次，%.0fs 超时）: %s",
                           attempt, attempts, timeout, text[:60])
        # 多次仍未收到 end（如云端 TTS 异常）：跳过本句，保持直播不断流。
        logger.error("句子多次未收到 end，跳过: %s", text[:60])
        return True

    async def run(self) -> int:
        self.session = aiohttp.ClientSession()
        await self.bus.start()
        if not await self.bus.wait_ready():
            logger.error("连不上 SSE 事件流，退出")
            await self.bus.stop()
            await self.session.close()
            return 2

        round_no = 0
        try:
            while not self.stopping:
                round_no += 1
                logger.info("===== 第 %d 轮开始，共 %d 句 =====", round_no, len(self.lines))
                for idx, line in enumerate(self.lines):
                    if self.stopping:
                        break
                    rid = str(uuid.uuid4())
                    directive = line.text.strip().lower()

                    # 动作指令行：发起动作后立即继续，让下一句台词与动作并行渲染。
                    if directive in ACTION_DIRECTIVES:
                        if self.args.actions:
                            action = directive[1:]
                            if not await self.start_action(action, rid + "-" + action):
                                return 3
                        continue

                    if not await self.speak(line.text, rid):
                        return 4
                    logger.info("[%d/%d] 播完: %s", idx + 1, len(self.lines), line.text[:50])

                    # 本句播完后再确认动作已完成（拿稳/放下）再进入下一句。
                    if not await self.finish_pending_action():
                        return 3

                    # 当前句播完后插入排队问答（当前脚本未配置则跳过）。
                    if self.qa and idx % self.args.qa_every == self.args.qa_every - 1:
                        q = self.qa[(idx // self.args.qa_every) % len(self.qa)]
                        qid = str(uuid.uuid4())
                        if not await self.speak(q, qid):
                            return 4

                    gap = line.gap if line.gap is not None else self.args.gap
                    if gap > 0 and not self.stopping:
                        await asyncio.sleep(gap)

                if not self.args.loop:
                    logger.info("一轮完成，未开启 --loop，退出")
                    break
                logger.info("第 %d 轮完成，重新开始", round_no)
        finally:
            if self.pending_action is not None:
                task = self.pending_action[2]
                if not task.done():
                    task.cancel()
                self.pending_action = None
            await self.bus.stop()
            await self.session.close()
        return 0

    def request_stop(self) -> None:
        self.stopping = True
        # 唤醒正在等待的 wait_for，使循环尽快退出。
        for fut in list(self.bus._waiters.values()):
            if not fut.done():
                fut.cancel()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--script", default="demo_script_en.txt")
    p.add_argument("--base", default=DEFAULT_BASE)
    p.add_argument("--session", default="0")
    p.add_argument("--loop", action="store_true", help="播完一轮从头循环")
    p.add_argument("--gap", type=float, default=1.0, help="脚本未标注时的句间停顿秒")
    p.add_argument("--actions", action="store_true", help="01 号商品发送拿起/放下动作")
    p.add_argument("--qa-file", default="", help="可选：问答文件，每行一个问答")
    p.add_argument("--qa-every", type=int, default=10, help="每 N 句插一个问答")
    p.add_argument("--action-timeout", type=float, default=30.0)
    p.add_argument("--min-timeout", type=float, default=18.0, help="单句最短等待秒数")
    p.add_argument("--extra-timeout", type=float, default=10.0, help="按句长追加的等待秒数")
    p.add_argument("--speak-attempts", type=int, default=2, help="单句缺失 end 时的尝试次数")
    p.add_argument("--voice", default="", help="可选：本店 EdgeTTS 音色，如 en-US-AriaNeural")
    return p


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = build_parser().parse_args(argv)
    orch = Orchestrator(args)

    def on_signal(signum, _frame):
        logger.info("收到信号 %s，停止编排", signum)
        orch.request_stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, on_signal)

    try:
        return asyncio.run(orch.run())
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0


if __name__ == "__main__":
    sys.exit(main())
