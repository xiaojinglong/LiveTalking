"""常驻推流守护：断线自动重连，凭据每次重连都重新读取。

持续把本机 RTSP 流转发到 Shopee 直播间。每一轮都：
  1. 从 --cred-file 读取最新 Shopee session JSON（凭据不进本仓库、不写日志）。
  2. 校验凭据（复用 shopee_relay 的严格解析），再把 JSON 通过 stdin 传给 relay。
  3. relay 退出后按退避间隔重连；凭据文件被更新则下一轮自动用新 key。

这样"一直推"在网络抖动、ffmpeg 异常退出、凭据续期后都能自愈。
凭据文件须为 0600，放在 GPU 私有目录，禁止提交到 Git。

用法：
  python -m server.relay_daemon \\
      --cred-file /opt/data/LiveTalking/data/private/shopee_session.json \\
      --session-id 29136646 --allow-status 0 --allow-production --domain-id 23
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import time
from urllib.parse import urlsplit

logger = logging.getLogger("relay_daemon")

MAX_JSON = 128 * 1024


def load_credentials(path: str) -> bytes:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"凭据文件不存在: {path}")
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        raise PermissionError(f"凭据文件权限过宽({oct(mode)})，请 chmod 600: {path}")
    with open(path, "rb") as fh:
        raw = fh.read(MAX_JSON + 1)
    if len(raw) > MAX_JSON:
        raise ValueError("凭据文件超过大小限制")
    return raw


def validate(raw: bytes, args) -> tuple[str, str]:
    """复用 shopee_relay 的解析器；返回 (ingest, playpath) 仅用于脱敏日志。"""
    from server.shopee_relay import parse_destination
    dest = parse_destination(json.loads(raw), session_id=args.session_id,
                             allowed_statuses=args.allow_status,
                             allow_production=args.allow_production,
                             domain_id=args.domain_id)
    u = urlsplit(dest.ingest)
    return dest.ingest, u.path.lstrip("/")  # 不返回 key


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cred-file", required=True)
    p.add_argument("--session-id", required=True, type=int)
    p.add_argument("--allow-status", action="append", required=True, type=int)
    p.add_argument("--domain-id", type=int)
    p.add_argument("--allow-production", action="store_true")
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--min-backoff", type=float, default=2.0)
    p.add_argument("--max-backoff", type=float, default=30.0)
    return p


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = build_parser().parse_args(argv)
    stopping = False

    def on_signal(signum, _frame):
        nonlocal stopping
        logger.info("收到信号 %s，守护将停止", signum)
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, on_signal)

    backoff = args.min_backoff
    child: subprocess.Popen | None = None

    def stop_child() -> None:
        nonlocal child
        if child is not None and child.poll() is None:
            logger.info("停止当前 relay 子进程")
            child.terminate()
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        child = None

    try:
        while not stopping:
            try:
                raw = load_credentials(args.cred_file)
                ingest, path = validate(raw, args)
                logger.info("凭据校验通过，目标 %s/%s（key 已隐藏）", ingest, path)
            except Exception as exc:
                logger.error("凭据读取/校验失败: %s", exc)
                time.sleep(backoff)
                backoff = min(backoff * 2, args.max_backoff)
                continue

            cmd = [
                args.python, "-m", "server.shopee_relay",
                "--session-id", str(args.session_id),
            ]
            if args.allow_production:
                cmd.append("--allow-production")
            for st in args.allow_status:
                cmd += ["--allow-status", str(st)]
            if args.domain_id is not None:
                cmd += ["--domain-id", str(args.domain_id)]
            cmd.append("--start")

            # 子进程的 stdout(progress) 与 stderr(错误) 追加到独立文件，
            # 既避免 PIPE 缓冲死锁，又保留诊断线索。凭据不会写入这些日志。
            log_path = args.cred_file + ".relay.log"
            log_fh = open(log_path, "a", buffering=1)
            try:
                child = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    cwd=os.getcwd(),
                )
                child.stdin.write(raw)
                child.stdin.close()
                logger.info("relay 已启动 (pid=%d)", child.pid)
            except OSError as exc:
                logger.error("无法启动 relay: %s", exc)
                log_fh.close()
                time.sleep(backoff)
                backoff = min(backoff * 2, args.max_backoff)
                continue

            # 等待子进程退出，或收到停止信号。
            while not stopping and child.poll() is None:
                time.sleep(0.5)

            if stopping:
                stop_child()
                log_fh.close()
                break

            code = child.returncode
            child = None
            log_fh.close()
            logger.warning("relay 退出(code=%s)，%ss 后重连；详见 %s", code, backoff, log_path)
            time.sleep(backoff)
            backoff = min(backoff * 2, args.max_backoff) if code != 0 else args.min_backoff
    finally:
        stop_child()

    logger.info("守护已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
