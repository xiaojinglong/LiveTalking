#!/usr/bin/env python3
"""LiveTalking 运行时依赖验收：类库版本 + 关键模块导入 + 模型权重 + 系统工具。

部署后 / 换机 / 排障时执行：
  python tools/verify_deps.py
  python tools/verify_deps.py --skip-gpu        # 无 GPU 的机器只验依赖与模型
  python tools/verify_deps.py --json            # 机器可读输出

任何一项不通过都会以非 0 退出，并打印修复命令。
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata as md
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 运行时真正会 import 的模块（新增功能时同步补充）
REQUIRED_IMPORTS = [
    "torch", "torchvision", "numpy", "scipy", "cv2", "PIL", "einops",
    "transformers", "diffusers", "accelerate", "safetensors", "tokenizers",
    "av", "soundfile", "resampy", "librosa", "aiortc", "aiohttp", "aiohttp_cors",
    "websockets", "flask", "yaml", "dotenv", "tqdm", "requests",
    "edge_tts", "openai", "dashscope",
    "voxcpm", "addict", "argbind", "inflect", "matplotlib", "simplejson",
    "sortedcontainers", "spaces", "modelscope", "pydantic", "wetext",
]


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(path: Path) -> dict[str, str]:
    pinned: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        if "==" not in line:
            continue
        name, ver = line.split("==", 1)
        # 去掉环境标记
        ver = ver.split(";", 1)[0].strip()
        pinned[norm(name)] = ver
    return pinned


def check_versions(pinned: dict[str, str]) -> tuple[list[str], list[str]]:
    missing: list[str] = []
    mismatch: list[str] = []
    for name, want in pinned.items():
        try:
            got = md.version(name) or ""
        except md.PackageNotFoundError:
            missing.append(f"{name}=={want}")
            continue
        if not got:
            mismatch.append(f"{name}: 已安装但缺少版本元数据，要求 {want}")
            continue
        if got != want and got.replace("+cu128", "") != want.replace("+cu128", ""):
            mismatch.append(f"{name}: 已装 {got}，要求 {want}")
    return missing, mismatch


def check_imports() -> list[str]:
    errors: list[str] = []
    for mod in REQUIRED_IMPORTS:
        try:
            importlib.import_module(mod)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"import {mod} 失败: {type(exc).__name__}: {exc}")
    return errors


def _load_fetch_models():
    spec = importlib.util.spec_from_file_location("lt_fetch_models", ROOT / "tools" / "fetch_models.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def check_models(models_dir: Path) -> list[str]:
    fm = _load_fetch_models()
    return fm.check_models(models_dir)


def check_system(check_gpu: bool) -> tuple[list[str], dict]:
    errors: list[str] = []
    info: dict = {}
    ff = shutil.which("ffmpeg")
    info["ffmpeg"] = ff or ""
    if not ff:
        errors.append("未找到 ffmpeg（apt-get install -y ffmpeg）")
    else:
        try:
            enc = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=20).stdout
            if "libx264" not in enc:
                errors.append("ffmpeg 缺少 libx264 编码器（HLS 预览与推流转码需要）")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"ffmpeg 检测失败: {exc}")
    if check_gpu:
        try:
            import torch
            cuda = bool(torch.cuda.is_available())
            info["torch"] = torch.__version__
            info["cuda"] = torch.version.cuda
            info["cuda_available"] = cuda
            if not cuda:
                errors.append("torch.cuda.is_available() = False（需要 NVIDIA GPU 与匹配驱动）")
            else:
                info["gpu"] = torch.cuda.get_device_name(0)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"torch/CUDA 检测失败: {exc}")
    return errors, info


def main() -> int:
    ap = argparse.ArgumentParser(description="LiveTalking 运行时依赖验收")
    ap.add_argument("--models-dir", default=str(ROOT / "models"))
    ap.add_argument("--skip-gpu", action="store_true")
    ap.add_argument("--skip-imports", action="store_true", help="只校验版本、模型与系统工具")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    lock = ROOT / "requirements.lock.txt"
    src = lock if lock.is_file() else ROOT / "requirements.txt"
    pinned = parse_lock(src)
    missing, mismatch = check_versions(pinned)
    import_errors = [] if args.skip_imports else check_imports()
    model_issues = check_models(Path(args.models_dir))
    sys_errors, sys_info = check_system(not args.skip_gpu)

    report = {
        "python": sys.version.split()[0],
        "lock_file": str(src),
        "pinned_packages": len(pinned),
        "missing_packages": missing,
        "version_mismatch": mismatch,
        "import_errors": import_errors,
        "model_issues": model_issues,
        "system_errors": sys_errors,
        "system": sys_info,
        "ok": not (missing or mismatch or import_errors or model_issues or sys_errors),
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Python {report['python']} | 依赖清单 {src.name}（{len(pinned)} 个包）")
        sections = [
            ("缺失类库", missing),
            ("版本不一致", mismatch),
            ("模块导入失败", import_errors),
            ("模型权重问题", model_issues),
            ("系统环境问题", sys_errors),
        ]
        for title, items in sections:
            if items:
                print(f"[FAIL] {title}（{len(items)}）")
                for it in items[:40]:
                    print("   -", it)
                if len(items) > 40:
                    print(f"   ... 其余 {len(items) - 40} 项省略")
            else:
                print(f"[ok]   {title}")
        if sys_info.get("gpu"):
            print(f"[info] GPU: {sys_info['gpu']} | torch {sys_info.get('torch')} | CUDA {sys_info.get('cuda')}")
        print("RESULT:", "PASS 全部依赖就绪" if report["ok"] else "FAIL 存在缺项，见上方列表")
        if not report["ok"]:
            print("修复：pip install -r requirements.txt && python tools/fetch_models.py")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
