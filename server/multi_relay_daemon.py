"""多店铺常驻推流守护：单进程并发管理 N 路 Shopee RTMP 推流。

每个 shop_id 独立：
  - 独立本地 RTSP 源  rtsp://127.0.0.1:8556/live/{shop_id}
  - 独立私有凭据文件（0600，不进仓库、不写日志），每轮重读支持热更新
  - 独立 shopee_relay 子进程与指数退避重连
  - 独立诊断日志（已脱敏，不含 push_key）

凭据来源顺序：内存注入 set_credential() > 凭据文件。
后续接入独立编排服务时，可直接由网关调用 set_credential() 内存下发，无需落盘。

配置示例（私有文件，勿提交 Git）：
{
  "shop_a": {
    "cred_file": "/opt/data/LiveTalking/data/private/shop_a.json",
    "session_id": 29162169,
    "allow_status": [0],
    "domain_id": 23,
    "allow_production": true
  }
}

用法：
  python -m server.multi_relay_daemon --shops-config /opt/data/LiveTalking/data/private/shops_relay.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

logger = logging.getLogger("multi_relay_daemon")
MAX_JSON = 128 * 1024
DEFAULT_SOURCE_TPL = "rtsp://127.0.0.1:8556/live/{shop_id}"


class ShopRelayWorker:
    def __init__(self, shop_id: str, cfg: dict, args):
        self.shop_id = shop_id
        self.cfg = cfg
        self.args = args
        self.source = cfg.get("source") or args.source_template.replace("{shop_id}", shop_id)
        self.memory_cred: bytes | None = None
        self.child: subprocess.Popen | None = None
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name=f"relay-{shop_id}", daemon=True)

    def log(self, level, msg, *a):
        logger.log(level, "[%s] " + msg, self.shop_id, *a)

    def set_credential(self, raw: bytes) -> None:
        if len(raw) > MAX_JSON:
            raise ValueError("凭据超过大小限制")
        self.memory_cred = raw

    def _read_credential(self) -> bytes:
        if self.memory_cred is not None:
            return self.memory_cred
        path = self.cfg.get("cred_file")
        if not path or not os.path.isfile(path):
            raise FileNotFoundError(f"凭据文件不存在: {path}")
        mode = os.stat(path).st_mode & 0o777
        if mode & 0o077:
            raise PermissionError(f"凭据文件权限过宽({oct(mode)})，请 chmod 600: {path}")
        with open(path, "rb") as fh:
            raw = fh.read(MAX_JSON + 1)
        if len(raw) > MAX_JSON:
            raise ValueError("凭据文件超过大小限制")
        return raw

    def _validate(self, raw: bytes) -> tuple[str, str]:
        from server.shopee_relay import parse_destination
        dest = parse_destination(
            json.loads(raw),
            session_id=self.cfg["session_id"],
            allowed_statuses=self.cfg["allow_status"],
            allow_production=bool(self.cfg.get("allow_production", False)),
            domain_id=self.cfg.get("domain_id"),
        )
        u = urlsplit(dest.ingest)
        return dest.ingest, u.path.lstrip("/")  # 不返回 key

    def _stop_child(self) -> None:
        child = self.child
        self.child = None
        if child is not None and child.poll() is None:
            self.log(logging.INFO, "停止 relay 子进程 (pid=%d)", child.pid)
            child.terminate()
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    def run(self) -> None:
        backoff = self.args.min_backoff
        cred_file = self.cfg.get("cred_file")
        log_path = self.cfg.get("log_file") or (cred_file + ".relay.log" if cred_file else f"/tmp/{self.shop_id}.relay.log")
        while not self._stop.is_set():
            try:
                raw = self._read_credential()
                ingest, path = self._validate(raw)
                self.log(logging.INFO, "凭据校验通过，目标 %s/%s，源 %s（key 已隐藏）",
                         ingest, path, self.source)
            except Exception as exc:
                self.log(logging.ERROR, "凭据读取/校验失败: %s", exc)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, self.args.max_backoff)
                continue

            cmd = [
                self.args.python, "-m", "server.shopee_relay",
                "--session-id", str(self.cfg["session_id"]),
                "--source", self.source,
            ]
            if self.cfg.get("allow_production"):
                cmd.append("--allow-production")
            for st in self.cfg["allow_status"]:
                cmd += ["--allow-status", str(st)]
            if self.cfg.get("domain_id") is not None:
                cmd += ["--domain-id", str(self.cfg["domain_id"])]
            cmd.append("--start")

            try:
                log_fh = open(log_path, "a", buffering=1)
                self.child = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=log_fh, stderr=subprocess.STDOUT,
                    cwd=os.getcwd(),
                )
                self.child.stdin.write(raw)
                self.child.stdin.close()
                self.log(logging.INFO, "relay 已启动 (pid=%d)", self.child.pid)
            except OSError as exc:
                self.log(logging.ERROR, "无法启动 relay: %s", exc)
                try:
                    log_fh.close()
                except Exception:
                    pass
                self._stop.wait(backoff)
                backoff = min(backoff * 2, self.args.max_backoff)
                continue

            backoff = self.args.min_backoff
            while not self._stop.is_set() and self.child is not None and self.child.poll() is None:
                self._stop.wait(0.5)

            code = self.child.returncode if self.child is not None else None
            self._stop_child()
            try:
                log_fh.close()
            except Exception:
                pass
            if self._stop.is_set():
                break
            self.log(logging.WARNING, "relay 退出(code=%s)，%ss 后重连；详见 %s",
                     code, backoff, log_path)
            self._stop.wait(backoff)


class MultiRelayDaemon:
    def __init__(self, args):
        self.args = args
        self.workers: dict[str, ShopRelayWorker] = {}
        self.reload()

    def reload(self) -> None:
        """热加载店铺配置：新增启动、删除停止、变更重建（不重启守护进程）。"""
        with open(self.args.shops_config, encoding="utf-8") as fh:
            cfg = json.load(fh)
        if not isinstance(cfg, dict):
            raise ValueError("shops config 必须是对象")
        for shop_id, item in cfg.items():
            if not isinstance(item, dict):
                raise ValueError(f"店铺 {shop_id} 配置必须是对象")
            for key in ("session_id", "allow_status", "cred_file"):
                if key not in item:
                    raise ValueError(f"店铺 {shop_id} 缺少 {key}")
        wanted = {str(k): v for k, v in cfg.items()}
        for shop_id in list(self.workers):
            if shop_id not in wanted or wanted[shop_id] != self.workers[shop_id].cfg:
                w = self.workers.pop(shop_id)
                logger.info("[%s] 配置变更或店铺移除，停止旧 relay", shop_id)
                w._stop.set()
                w._stop_child()
                w.thread.join(timeout=10)
        for shop_id, item in wanted.items():
            if shop_id not in self.workers:
                w = ShopRelayWorker(shop_id, item, self.args)
                self.workers[shop_id] = w
                w.thread.start()
                logger.info("[%s] 热加载新店铺 relay（源 %s）", shop_id, w.source)

    def set_credential(self, shop_id: str, raw: bytes) -> None:
        if shop_id not in self.workers:
            raise KeyError(f"未知店铺: {shop_id}")
        self.workers[shop_id].set_credential(raw)

    def start(self) -> None:
        for w in self.workers.values():
            if not w.thread.is_alive():
                w.thread.start()
        logger.info("多店推流守护已启动，共 %d 路: %s", len(self.workers), ", ".join(self.workers))

    def stop(self) -> None:
        for w in self.workers.values():
            w._stop.set()
        for w in self.workers.values():
            w._stop_child()
        for w in self.workers.values():
            w.thread.join(timeout=10)
        logger.info("多店推流守护已停止")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shops-config", required=True)
    p.add_argument("--source-template", default=DEFAULT_SOURCE_TPL)
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--min-backoff", type=float, default=2.0)
    p.add_argument("--max-backoff", type=float, default=30.0)
    return p


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = build_parser().parse_args(argv)
    daemon = MultiRelayDaemon(args)
    stopping = False

    def on_signal(signum, _frame):
        nonlocal stopping
        logger.info("收到信号 %s，守护将停止", signum)
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, on_signal)

    daemon.start()
    mtime = os.stat(args.shops_config).st_mtime_ns
    try:
        while not stopping:
            time.sleep(1.0)
            try:
                cur = os.stat(args.shops_config).st_mtime_ns
                if cur != mtime:
                    mtime = cur
                    daemon.reload()
            except Exception as exc:
                logger.error("热加载店铺配置失败: %s", exc)
    finally:
        daemon.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
