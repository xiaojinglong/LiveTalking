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
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
        # 立即终止当前子进程，worker 主循环会用新凭据重连（无需等待退避）。
        self._stop_child()

    def apply_config(self, cfg: dict) -> None:
        """热更新单店运行参数（session_id / domain_id / allow_status 等）并触发重连。"""
        old = self.cfg
        old_source = self.source
        self.cfg = dict(cfg)
        self.source = cfg.get("source") or self.args.source_template.replace("{shop_id}", self.shop_id)
        if (old_source != self.source or
                any(old.get(k) != cfg.get(k) for k in ("session_id", "allow_status", "domain_id", "allow_production"))):
            self._stop_child()

    @property
    def relay_up(self) -> bool:
        return self.child is not None and self.child.poll() is None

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
        self.disabled: set[str] = set()
        self._control_srv = None
        self._control_thread = None
        if args.control_port:
            self._start_control()
        self.reload()

    def _make_worker(self, shop_id: str, cfg: dict) -> ShopRelayWorker:
        w = ShopRelayWorker(shop_id, cfg, self.args)
        self.workers[shop_id] = w
        w.thread.start()
        return w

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
        wanted = {str(k): v for k, v in cfg.items() if k not in self.disabled}
        for shop_id in list(self.workers):
            if self.workers[shop_id].cfg.get("memory_only"):
                continue  # 编排内存下发的店铺不受本地配置文件热加载影响
            if shop_id not in wanted or wanted[shop_id] != self.workers[shop_id].cfg:
                w = self.workers.pop(shop_id)
                logger.info("[%s] 配置变更或店铺移除，停止旧 relay", shop_id)
                w._stop.set()
                w._stop_child()
                w.thread.join(timeout=10)
        for shop_id, item in wanted.items():
            if shop_id not in self.workers:
                w = self._make_worker(shop_id, item)
                logger.info("[%s] 热加载新店铺 relay（源 %s）", shop_id, w.source)

    def set_credential(self, shop_id: str, raw: bytes) -> None:
        if shop_id not in self.workers:
            raise KeyError(f"未知店铺: {shop_id}")
        self.workers[shop_id].set_credential(raw)

    def update_shop(self, shop_id: str, cfg: dict, credential: dict | None = None) -> None:
        """编排下发：更新单店参数与内存凭据，凭据不落盘。"""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", shop_id):
            raise ValueError("invalid shop_id")
        self.disabled.discard(shop_id)
        base = {"session_id": cfg["session_id"], "allow_status": cfg["allow_status"],
                "domain_id": cfg.get("domain_id"), "allow_production": bool(cfg.get("allow_production", False)),
                "memory_only": True}
        raw = json.dumps(credential, ensure_ascii=False).encode("utf-8") if credential is not None else None
        if raw is not None and len(raw) > MAX_JSON:
            raise ValueError("凭据超过大小限制")
        if shop_id in self.workers:
            self.workers[shop_id].apply_config(base)
        else:
            self._make_worker(shop_id, base)
        if raw is not None:
            self.workers[shop_id].set_credential(raw)
        logger.info("[%s] 编排下发 stream_config 已生效（凭据仅内存持有）", shop_id)

    def set_source(self, shop_id: str, source: str = "") -> None:
        """播放片段时临时切换单店本地 RTSP 源，传空串恢复默认数字人源。"""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", shop_id):
            raise ValueError("invalid shop_id")
        if shop_id not in self.workers:
            raise KeyError(f"未知店铺: {shop_id}")
        if source and not re.fullmatch(r"rtsp://127\.0\.0\.1:8556/live/[A-Za-z0-9_-]{1,80}", source):
            raise ValueError("source must be a local RTSP path")
        w = self.workers[shop_id]
        cfg = dict(w.cfg)
        cfg.pop("source", None)
        if source:
            cfg["source"] = source
        w.apply_config(cfg)
        logger.info("[%s] 临时切换推流源 -> %s", shop_id, w.source)

    def stop_shop(self, shop_id: str) -> None:
        self.disabled.add(shop_id)
        w = self.workers.pop(shop_id, None)
        if w is not None:
            w._stop.set()
            w._stop_child()
            w.thread.join(timeout=10)
        logger.info("[%s] 编排停止推流", shop_id)

    def status(self) -> dict:
        return {sid: {"relay_up": w.relay_up, "session_id": w.cfg.get("session_id"),
                      "source": w.source} for sid, w in self.workers.items()}

    def _start_control(self) -> None:
        token = os.environ.get("LIVE_GATEWAY_TOKEN", "")
        if not token:
            raise RuntimeError("启用 --control-port 必须设置 LIVE_GATEWAY_TOKEN")
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def _reply(self, code, obj):
                data = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path != "/health" or self.headers.get("X-Gateway-Token") != token:
                    return self._reply(403, {"error": "forbidden"})
                return self._reply(200, {"shops": daemon.status()})

            def do_POST(self):
                if self.headers.get("X-Gateway-Token") != token:
                    return self._reply(403, {"error": "forbidden"})
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    if n <= 0 or n > MAX_JSON:
                        return self._reply(400, {"error": "invalid body size"})
                    body = json.loads(self.rfile.read(n))
                    if self.path == "/credentials":
                        sid = str(body["shop_id"])
                        cfg = {k: body[k] for k in ("session_id", "allow_status", "domain_id", "allow_production") if k in body}
                        daemon.update_shop(sid, cfg, body.get("credential"))
                        return self._reply(200, {"ok": True, "shop_id": sid})
                    if self.path == "/stop":
                        sid = str(body["shop_id"])
                        daemon.stop_shop(sid)
                        return self._reply(200, {"ok": True, "shop_id": sid})
                    if self.path == "/source":
                        sid = str(body["shop_id"])
                        daemon.set_source(sid, str(body.get("source") or ""))
                        return self._reply(200, {"ok": True, "shop_id": sid,
                                                 "source": daemon.workers[sid].source})
                    return self._reply(404, {"error": "not found"})
                except Exception as exc:
                    return self._reply(400, {"error": str(exc)})

        self._control_srv = ThreadingHTTPServer(("127.0.0.1", self.args.control_port), Handler)
        self._control_thread = threading.Thread(target=self._control_srv.serve_forever, daemon=True)
        self._control_thread.start()
        logger.info("relay 控制接口已监听 127.0.0.1:%d", self.args.control_port)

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
        if self._control_srv is not None:
            self._control_srv.shutdown()
            self._control_srv.server_close()
        logger.info("多店推流守护已停止")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shops-config", required=True)
    p.add_argument("--source-template", default=DEFAULT_SOURCE_TPL)
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--min-backoff", type=float, default=2.0)
    p.add_argument("--max-backoff", type=float, default=30.0)
    p.add_argument("--control-port", type=int, default=0,
                   help="本机控制端口（0=关闭）；启用需 LIVE_GATEWAY_TOKEN")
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
