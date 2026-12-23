#!/usr/bin/env python3
"""获取并强校验 LiveTalking 运行时所需的全部模型权重。

用法：
  python tools/fetch_models.py                 # 检查缺失并下载（官方源，支持续传/重试）
  python tools/fetch_models.py --check         # 只校验，不下载（部署后验收/巡检用）
  python tools/fetch_models.py --mirror https://cdn.example.com/lt-models
  python tools/fetch_models.py --bundle-dir /mnt/lt-model-bundle   # 离线包优先

离线包目录约定（与 models/ 同构）：
  <bundle>/wav2lip.pth
  <bundle>/s3fd.pth
  <bundle>/VoxCPM2/{model.safetensors,audiovae.pth,...}

模型来源：
  - VoxCPM2      ModelScope openbmb/VoxCPM2（锁定 commit + 逐文件 sha256）
  - wav2lip.pth  hf-mirror shibing624/ai-avatar-wav2lip
  - s3fd.pth     adrianbulat.com python-fan（人脸检测）
所有文件下载后都按 sha256 强校验，不匹配即失败，保证任何机器拿到的权重一致。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODELS_DIR = Path(os.environ.get("LT_MODELS_DIR", str(ROOT / "models")))

VOXCPM2_REVISION = "8d81fcb3ba8f2aeb5a6ea5c219e9eb9d171e0bac"
VOXCPM2_BASE = "https://modelscope.cn/models/openbmb/VoxCPM2/resolve/" + VOXCPM2_REVISION + "/"

# relpath -> {size, sha256, urls, group}
MANIFEST: dict[str, dict] = {
    "wav2lip.pth": {
        "group": "wav2lip",
        "size": 214670409,
        "sha256": "b22d7ac86295df667644b17254dc71250c2600b89e20403e90e58812450bc173",
        "urls": [
            "https://hf-mirror.com/shibing624/ai-avatar-wav2lip/resolve/main/wav2lip.pth",
            "https://huggingface.co/shibing624/ai-avatar-wav2lip/resolve/main/wav2lip.pth",
        ],
    },
    "s3fd.pth": {
        "group": "s3fd",
        "size": 89843225,
        "sha256": "619a31681264d3f7f7fc7a16a42cbbe8b23f31a256f75a366e5a1bcd59b33543",
        "urls": [
            "https://www.adrianbulat.com/downloads/python-fan/s3fd-619a316812.pth",
        ],
    },
    "VoxCPM2/.gitattributes": {
        "group": "voxcpm2",
        "size": 2106,
        "sha256": "5b59e8a0d94eae3f04dbdaa6b9df0dc1840b4803abaf8738db141f4013e1ef34",
        "urls": [VOXCPM2_BASE + ".gitattributes"],
    },
    "VoxCPM2/README.md": {
        "group": "voxcpm2",
        "size": 7903,
        "sha256": "feb850b390aa5051b81cbdc73b048361273552f003dd386b4da9c39ec9b6f055",
        "urls": [VOXCPM2_BASE + "README.md"],
    },
    "VoxCPM2/audiovae.pth": {
        "group": "voxcpm2",
        "size": 376951122,
        "sha256": "94b5d51e107e0507d4acc976cfdadb64edd6fd06d1f751dadbf2fd1594274bf1",
        "urls": [VOXCPM2_BASE + "audiovae.pth"],
    },
    "VoxCPM2/config.json": {
        "group": "voxcpm2",
        "size": 4336,
        "sha256": "405f0dcd92f7feba6011ed4eac5c8d4f74cba9712f07fd5cfa3063bbdd95402c",
        "urls": [VOXCPM2_BASE + "config.json"],
    },
    "VoxCPM2/model.safetensors": {
        "group": "voxcpm2",
        "size": 4580080592,
        "sha256": "f7f964cfa9da23653baec6e6f7750719977ad944ed9f95fe52fe3a620506891d",
        "urls": [VOXCPM2_BASE + "model.safetensors"],
    },
    "VoxCPM2/special_tokens_map.json": {
        "group": "voxcpm2",
        "size": 1632,
        "sha256": "068594063e37662c02b21acf42ebb334ef6a74fb810e68a2368f88f08351de76",
        "urls": [VOXCPM2_BASE + "special_tokens_map.json"],
    },
    "VoxCPM2/tokenization_voxcpm2.py": {
        "group": "voxcpm2",
        "size": 2895,
        "sha256": "84489ea32b6ee0cae22ed5480cacb6df85c46624c3119be9a2021c3649a12729",
        "urls": [VOXCPM2_BASE + "tokenization_voxcpm2.py"],
    },
    "VoxCPM2/tokenizer.json": {
        "group": "voxcpm2",
        "size": 3676772,
        "sha256": "f8984687e4a92a3503d521396d454b7d68e9fdaab2a0288eb3536c7c1aa4bc20",
        "urls": [VOXCPM2_BASE + "tokenizer.json"],
    },
    "VoxCPM2/tokenizer_config.json": {
        "group": "voxcpm2",
        "size": 5059,
        "sha256": "e78a3ebb48a0b9437efd1823b6b726c823da89e49dd8bcc90c02419d9baa772b",
        "urls": [VOXCPM2_BASE + "tokenizer_config.json"],
    },
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(4 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def file_state(path: Path, spec: dict) -> str:
    """返回 ok / missing / size / sha。"""
    if not path.is_file():
        return "missing"
    if path.stat().st_size != spec["size"]:
        return "size"
    if sha256_file(path) != spec["sha256"]:
        return "sha"
    return "ok"


def _progress(name: str, done: int, total: int, last: float) -> float:
    now = time.time()
    if now - last < 5 and done < total:
        return last
    pct = 100.0 * done / total if total else 0.0
    print(f"  {name}: {done / 1048576:.1f}/{total / 1048576:.1f} MB ({pct:.1f}%)", flush=True)
    return now


def download_file(url: str, dest: Path, size: int, sha256: str, retries: int = 3) -> None:
    """断点续传下载到 dest.part，校验大小与 sha256 后原子替换。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    last_err = ""
    for attempt in range(1, retries + 1):
        try:
            have = part.stat().st_size if part.exists() else 0
            if have > size:
                part.unlink()
                have = 0
            headers = {"User-Agent": "LiveTalking-model-fetcher/1.0"}
            if have and have < size:
                headers["Range"] = f"bytes={have}-"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                status = getattr(resp, "status", 200)
                if have and status != 206:
                    have = 0
                mode = "ab" if have else "wb"
                total = size
                last = 0.0
                if have == 0:
                    print(f"  下载 {dest.name} <- {url}", flush=True)
                else:
                    print(f"  续传 {dest.name} @ {have / 1048576:.1f} MB", flush=True)
                with open(part, mode) as f:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        have += len(chunk)
                        last = _progress(dest.name, have, total, last)
            got = part.stat().st_size if part.exists() else 0
            if got != size:
                last_err = f"size mismatch: got {got}, want {size}"
            elif sha256_file(part) != sha256:
                last_err = "sha256 mismatch"
                part.unlink()
            else:
                os.replace(part, dest)
                return
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and part.exists():
                part.unlink()
            last_err = f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
        print(f"  !! 第 {attempt}/{retries} 次失败：{last_err}", flush=True)
        if attempt < retries:
            time.sleep(2 * attempt)
    raise RuntimeError(f"下载失败 {url}：{last_err}")


def resolve_group(only: str | None) -> set[str]:
    if not only:
        return {spec["group"] for spec in MANIFEST.values()}
    want = {x.strip() for x in only.split(",") if x.strip()}
    groups = {spec["group"] for spec in MANIFEST.values()}
    unknown = want - groups
    if unknown:
        raise SystemExit(f"未知分组: {', '.join(sorted(unknown))}；可选: {', '.join(sorted(groups))}")
    return want


def check_models(models_dir: Path, only: str | None = None) -> list[str]:
    """返回问题列表（空列表表示全部校验通过）。"""
    groups = resolve_group(only)
    issues: list[str] = []
    for rel, spec in MANIFEST.items():
        if spec["group"] not in groups:
            continue
        state = file_state(models_dir / rel, spec)
        if state != "ok":
            issues.append(f"{rel}: {state}")
    return issues


def fetch_models(models_dir: Path, only: str | None = None, mirror: str = "",
                 bundle_dir: str = "") -> int:
    groups = resolve_group(only)
    failed = 0
    for rel, spec in MANIFEST.items():
        if spec["group"] not in groups:
            continue
        dst = models_dir / rel
        state = file_state(dst, spec)
        if state == "ok":
            print(f"[ok]     {rel}", flush=True)
            continue
        if dst.exists():
            print(f"[reject] {rel}: 已存在但校验失败({state})，重新获取", flush=True)
        candidates: list[str] = []
        if bundle_dir:
            candidates.append("bundle")
        if mirror:
            candidates.append(mirror.rstrip("/") + "/" + rel)
        candidates.extend(spec["urls"])
        done = False
        for src in candidates:
            try:
                if src == "bundle":
                    bp = Path(bundle_dir) / rel
                    if file_state(bp, spec) != "ok":
                        print(f"  !! 离线包缺失或校验失败: {bp}", flush=True)
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dst.with_name(dst.name + ".part")
                    shutil.copyfile(bp, tmp)
                    if file_state(tmp, spec) == "ok":
                        os.replace(tmp, dst)
                        done = True
                    else:
                        tmp.unlink(missing_ok=True)
                        continue
                else:
                    download_file(src, dst, spec["size"], spec["sha256"])
                    done = True
                if done:
                    print(f"[fetched] {rel} ({spec['size'] / 1048576:.1f} MB, sha256 校验通过)", flush=True)
                    break
            except Exception as exc:  # noqa: BLE001
                print(f"  !! 来源失败 {src}: {exc}", flush=True)
        if not done:
            print(f"[FAIL]   {rel}", flush=True)
            failed += 1
    return failed


def main() -> int:
    ap = argparse.ArgumentParser(description="获取/校验 LiveTalking 运行时模型权重")
    ap.add_argument("--models-dir", default=str(DEFAULT_MODELS_DIR), help="模型目录，默认 ./models")
    ap.add_argument("--only", default="", help="只处理指定分组: wav2lip,s3fd,voxcpm2")
    ap.add_argument("--check", action="store_true", help="只校验，不下载")
    ap.add_argument("--mirror", default=os.environ.get("LT_MODEL_MIRROR", ""),
                    help="自建镜像/对象存储前缀（按 models/ 同构路径）")
    ap.add_argument("--bundle-dir", default=os.environ.get("LT_MODEL_BUNDLE_DIR", ""),
                    help="离线模型包目录（按 models/ 同构路径），优先于联网下载")
    args = ap.parse_args()
    models_dir = Path(args.models_dir).expanduser().resolve()

    if args.check:
        issues = check_models(models_dir, args.only or None)
        if issues:
            print("模型校验未通过：")
            for item in issues:
                print("  -", item)
            print("修复：python tools/fetch_models.py" + (f" --only {args.only}" if args.only else ""))
            return 1
        print(f"全部模型校验通过（{models_dir}）")
        return 0

    failed = fetch_models(models_dir, args.only or None, args.mirror, args.bundle_dir)
    if failed:
        print(f"有 {failed} 个模型文件获取失败")
        return 1
    print(f"模型全部就绪（{models_dir}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
