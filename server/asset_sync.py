"""编排侧形象/动作素材包同步：签名 URL 下载 → sha256 校验 → 安全解压 → 本地缓存。

执行端不保存原始拍摄视频，也不接收任意文件路径；只接受 https 下载链接与哈希，
缓存目录仅为渲染加速，删除后可由编排端重新下发。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

CACHE_ROOT = Path(os.environ.get("LIVE_ASSET_CACHE_DIR", "./data/cache/avatars"))
MAX_BYTES = int(os.environ.get("LIVE_ASSET_MAX_BYTES", str(300 * 1024 * 1024)))
CACHE_MAX = max(1, int(os.environ.get("LIVE_ASSET_CACHE_MAX", "8")))
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,60}")


def _allowed_host(host: str) -> bool:
    allow = os.environ.get("LIVE_ASSET_HOSTS", "").strip()
    if not allow:
        return True
    return host in {h.strip() for h in allow.split(",") if h.strip()}


def sync_asset(asset_id: str, url: str, sha256: str, kind: str = "avatar") -> dict:
    if not SAFE_ID.fullmatch(str(asset_id)):
        raise ValueError("invalid asset_id")
    if kind not in ("avatar", "action_pack"):
        raise ValueError("invalid asset kind")
    u = urlsplit(url)
    if u.scheme != "https" and not (u.scheme == "http" and os.environ.get("LIVE_ASSET_ALLOW_HTTP") == "1"):
        raise ValueError("asset url must be https")
    if not u.hostname or not _allowed_host(u.hostname):
        raise ValueError("asset host is not allowed")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", str(sha256)):
        raise ValueError("sha256 must be 64 hex chars")

    dest = CACHE_ROOT / asset_id
    tmp_dir = CACHE_ROOT / (".tmp_" + asset_id)
    tmp_file = None
    try:
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        tmp_dir.mkdir(parents=True)

        digest = hashlib.sha256()
        size = 0
        with urlopen(url, timeout=120) as resp, tempfile.NamedTemporaryFile(delete=False) as out:
            tmp_file = out.name
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError("asset exceeds size limit")
                digest.update(chunk)
                out.write(chunk)
        actual = digest.hexdigest()
        if actual.lower() != sha256.lower():
            raise ValueError("asset sha256 mismatch")

        # 支持 zip 包（内部为 full_imgs/ face_imgs/ coords.pkl）或单文件直接解压
        if zipfile.is_zipfile(tmp_file):
            with zipfile.ZipFile(tmp_file) as zf:
                for info in zf.infolist():
                    name = info.filename
                    if name.startswith("/") or ".." in Path(name).parts or "\\" in name:
                        raise ValueError("unsafe path in asset archive")
                    if info.is_dir():
                        continue
                    target = (tmp_dir / name).resolve()
                    if not str(target).startswith(str(tmp_dir.resolve()) + os.sep):
                        raise ValueError("unsafe path in asset archive")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
        else:
            raise ValueError("asset must be a zip archive")

        # 兼容 zip 内多包一层目录
        if not (tmp_dir / "coords.pkl").exists():
            subs = [p for p in tmp_dir.iterdir() if p.is_dir() and (p / "coords.pkl").exists()]
            if len(subs) == 1:
                tmp_dir = subs[0]

        full_imgs = tmp_dir / "full_imgs"
        face_imgs = tmp_dir / "face_imgs"
        coords = tmp_dir / "coords.pkl"
        if not (coords.is_file() and full_imgs.is_dir() and face_imgs.is_dir()):
            raise ValueError("asset must contain coords.pkl, full_imgs/ and face_imgs/")
        n_full = len(list(full_imgs.glob("*.[jpJP][pnPN]*[gG]")))
        n_face = len(list(face_imgs.glob("*.[jpJP][pnPN]*[gG]")))
        if n_full == 0 or n_full != n_face:
            raise ValueError("invalid frame counts in asset")

        (tmp_dir / "manifest.json").write_text(
            json.dumps({"asset_id": asset_id, "kind": kind, "sha256": actual,
                        "frames": n_full, "synced_at": int(time.time())}, indent=2),
            encoding="utf-8",
        )
        if dest.exists():
            shutil.rmtree(dest)
        tmp_dir.rename(dest)
        _evict_lru(except_id=asset_id)
        return {"asset_id": asset_id, "kind": kind, "sha256": actual,
                "frames": n_full, "path": str(dest)}
    finally:
        if tmp_file and os.path.isfile(tmp_file):
            os.remove(tmp_file)
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _evict_lru(except_id: str) -> None:
    entries = [p for p in CACHE_ROOT.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name != except_id]
    if len(entries) < CACHE_MAX:
        return
    entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for old in entries[CACHE_MAX - 1:]:
        shutil.rmtree(old, ignore_errors=True)
