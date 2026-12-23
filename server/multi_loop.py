"""多店铺并发编排器：一个进程并发驱动 2–3 路独立直播循环。

每家店拥有独立的：
  - sessionid（等于 shop_id，对应 8010 的独立数字人会话）
  - SSE 事件订阅（/sse?sessionid={shop_id}）
  - 话术脚本、语速/音色、拿放动作开关
  - request_id 命名空间与双确认（status:end + action_done）

调度逻辑完全复用 server.auto_loop.Orchestrator，只做多实例并发与日志隔离。

配置示例（私有文件）：
{
  "shop_a": {"script": "demo_script_en.txt", "voice": "en-US-AriaNeural", "actions": true},
  "shop_b": {"script": "demo_script_b.txt", "voice": "en-US-JennyNeural", "actions": true},
  "shop_c": {"script": "demo_script_c.txt", "voice": "en-US-AriaNeural", "actions": false}
}

用法：
  python -m server.multi_loop --shops-config /opt/data/LiveTalking/data/private/shops_loop.json
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import logging
import os
import signal
import sys

from server import auto_loop

logger = logging.getLogger("multi_loop")
_shop_var: contextvars.ContextVar[str] = contextvars.ContextVar("shop_id", default="")


class ShopLogFilter(logging.Filter):
    """给并发日志加上 [shop_id] 前缀，便于区分多路直播。"""
    def filter(self, record: logging.LogRecord) -> bool:
        sid = _shop_var.get()
        if sid and not record.getMessage().startswith(f"[{sid}]"):
            record.msg = f"[{sid}] {record.msg}"
            if record.args:
                # 若原 msg 带 %s 占位，前缀拼接不影响参数顺序
                pass
        return True


def build_orch_args(shop_id: str, cfg: dict, global_args) -> argparse.Namespace:
    args = auto_loop.build_parser().parse_args([])
    args.session = shop_id
    args.base = cfg.get("base", global_args.base)
    args.script = cfg.get("script", global_args.script)
    args.loop = bool(cfg.get("loop", global_args.loop))
    args.gap = float(cfg.get("gap", global_args.gap))
    args.actions = bool(cfg.get("actions", global_args.actions))
    args.voice = cfg.get("voice", global_args.voice or "")
    args.qa_file = cfg.get("qa_file", "")
    args.action_timeout = float(cfg.get("action_timeout", global_args.action_timeout))
    args.min_timeout = float(cfg.get("min_timeout", global_args.min_timeout))
    args.extra_timeout = float(cfg.get("extra_timeout", global_args.extra_timeout))
    args.speak_attempts = int(cfg.get("speak_attempts", global_args.speak_attempts))
    return args


class MultiLoop:
    def __init__(self, shops: dict[str, dict], global_args, config_path: str = ''):
        self.shops = dict(shops)
        self.global_args = global_args
        self.config_path = config_path
        self.stopping = False
        self._orchs: dict[str, auto_loop.Orchestrator] = {}
        self._cfgs: dict[str, dict] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    def _start_shop(self, shop_id: str, cfg: dict) -> None:
        self._cfgs[shop_id] = dict(cfg)
        self._tasks[shop_id] = asyncio.create_task(self.run_shop(shop_id, cfg))

    async def reload(self, shops: dict) -> None:
        """热加载店铺编排配置：新增启动、移除停止、变更重建。"""
        wanted = {str(k): dict(v) for k, v in shops.items() if isinstance(v, dict)}
        for shop_id in list(self._tasks):
            if shop_id not in wanted or wanted[shop_id] != self._cfgs.get(shop_id):
                orch = self._orchs.get(shop_id)
                if orch:
                    orch.request_stop()
                task = self._tasks.pop(shop_id)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                logger.info("店铺编排已停止: %s", shop_id)
        for shop_id, cfg in wanted.items():
            if shop_id not in self._tasks:
                logger.info("热加载新店铺编排: %s", shop_id)
                self._start_shop(shop_id, cfg)

    async def run_shop(self, shop_id: str, cfg: dict) -> None:
        token = _shop_var.set(shop_id)
        backoff = 3.0
        try:
            while not self.stopping:
                orch_args = build_orch_args(shop_id, cfg, self.global_args)
                orch = auto_loop.Orchestrator(orch_args)
                self._orchs[shop_id] = orch
                try:
                    rc = await orch.run()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("编排异常")
                    rc = 9
                finally:
                    self._orchs.pop(shop_id, None)
                if rc == 0 or self.stopping:
                    logger.info("编排结束 (rc=%s)", rc)
                    return
                logger.error("编排异常退出 (rc=%s)，%ss 后重启本店", rc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
        finally:
            _shop_var.reset(token)

    async def run(self) -> int:
        for sid, cfg in self.shops.items():
            self._start_shop(sid, cfg)
        logger.info("多店编排已启动，共 %d 路: %s", len(self._tasks), ", ".join(self._tasks))
        mtime = os.stat(self.config_path).st_mtime_ns if self.config_path else None
        try:
            while self._tasks:
                if mtime is not None:
                    try:
                        cur = os.stat(self.config_path).st_mtime_ns
                        if cur != mtime:
                            mtime = cur
                            with open(self.config_path, encoding='utf-8') as fh:
                                await self.reload(json.load(fh))
                    except Exception:
                        logger.exception("热加载店铺编排配置失败")
                await asyncio.sleep(1.0)
        finally:
            for t in self._tasks.values():
                if not t.done():
                    t.cancel()
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        return 0

    def request_stop(self) -> None:
        self.stopping = True
        for orch in list(self._orchs.values()):
            orch.request_stop()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shops-config", required=True)
    p.add_argument("--only", default="", help="逗号分隔，仅运行指定 shop_id")
    p.add_argument("--base", default="http://127.0.0.1:8010")
    p.add_argument("--script", default="demo_script_en.txt")
    p.add_argument("--loop", action="store_true", default=True)
    p.add_argument("--no-loop", dest="loop", action="store_false")
    p.add_argument("--gap", type=float, default=0.2)
    p.add_argument("--actions", action="store_true", default=True)
    p.add_argument("--no-actions", dest="actions", action="store_false")
    p.add_argument("--voice", default="")
    p.add_argument("--action-timeout", type=float, default=30.0)
    p.add_argument("--min-timeout", type=float, default=18.0)
    p.add_argument("--extra-timeout", type=float, default=10.0)
    p.add_argument("--speak-attempts", type=int, default=2)
    return p


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    # 给 auto_loop 的模块 logger 挂过滤器（并发时所有日志自动带 [shop_id]）
    auto_loop.logger.addFilter(ShopLogFilter())
    args = build_parser().parse_args(argv)
    with open(args.shops_config, encoding="utf-8") as fh:
        all_shops = json.load(fh)
    if not isinstance(all_shops, dict) or not all_shops:
        raise ValueError("shops config 必须是非空对象")
    if args.only:
        wanted = {s.strip() for s in args.only.split(",") if s.strip()}
        shops = {sid: cfg for sid, cfg in all_shops.items() if sid in wanted}
    else:
        shops = all_shops
    if not shops:
        raise ValueError("没有匹配的店铺配置")
    multi = MultiLoop(shops, args, config_path=args.shops_config)

    def on_signal(signum, _frame):
        logger.info("收到信号 %s，停止多店编排", signum)
        multi.request_stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, on_signal)

    try:
        return asyncio.run(multi.run())
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0


if __name__ == "__main__":
    sys.exit(main())
