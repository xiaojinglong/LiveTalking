"""编排端原始 MP4 → 执行端素材包（avatar / action_pack）生成服务。

编排端只推视频与参数；本模块完成逐帧拆图、人脸检测、坐标生成、尺寸/质量校验，
产物直接落在 asset_sync 使用的缓存目录，生成成功后即可在 start/update 中按
asset_id 引用，无需编排端了解 coords.pkl / full_imgs / face_imgs 内部格式。

与 avatars/wav2lip/genavatar.py 保持完全一致的帧格式：
  - full_imgs/00000000.png ... 纯数字文件名，按整数排序
  - face_imgs/00000000.png ... img_size×img_size 人脸裁切（默认 256，与主形象包一致）
  - coords.pkl             ... [(y1, y2, x1, y2), ...]，T=5 平滑

kind=voice 走 build_voice：原始录音（mp3/wav/m4a/ogg/flac）经 ffmpeg 归一化
为 16kHz 单声道并做质量校验，落 data/cache/voices/<asset_id>/reference.wav，
再向常驻音色服务注册；直播时 refaudio="voice:<asset_id>" 即可实时合成。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import pickle
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

import cv2
import numpy as np
import soundfile as sf

from utils.logger import logger
from server.asset_sync import CACHE_ROOT, MAX_BYTES, _allowed_host, _evict_lru

CONTACT_ROOT = Path(os.environ.get("LIVE_ASSET_CONTACT_DIR", "./data/cache/contacts"))
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,60}")
MAX_FRAMES = int(os.environ.get("LIVE_ASSET_MAX_FRAMES", "2000"))
# 运行时 wav2lip 会把 full_imgs 全量加载进内存：1080×1920 每帧约 6.2MB，
# 25 秒@25fps 约 3.9GB。默认 6144MB 适配 48GB GPU 实例，仍防超长高清素材拖垮多店直播。
# 构建阶段改为逐帧落盘，不再把整段视频缓存在内存里。
MAX_ASSET_MEMORY_MB = int(os.environ.get("LIVE_ASSET_MAX_MB", "6144"))
MAX_ASSET_DISK_MB = int(os.environ.get("LIVE_ASSET_MAX_DISK_MB", "4096"))
MAX_QUEUE = int(os.environ.get("LIVE_ASSET_BUILD_QUEUE", "20"))
BUILD_DEVICE = os.environ.get("LIVE_ASSET_BUILD_DEVICE", "")
DEFAULT_IMG_SIZE = int(os.environ.get("LIVE_ASSET_IMG_SIZE", "256"))
DEFAULT_FPS = float(os.environ.get("LIVE_ASSET_FPS", "25"))
DEFAULT_PADS = (0, 10, 0, 0)
VOICE_ROOT = Path(os.environ.get("LIVE_VOICE_DIR", "./data/cache/voices")).resolve()
VOICE_SERVICE = os.environ.get("LIVE_VOICE_SERVICE", "http://127.0.0.1:8021").rstrip("/")
VOICE_MAX_BYTES = int(os.environ.get("LIVE_VOICE_MAX_BYTES", str(20 * 1024 * 1024)))
VOICE_MIN_SEC = float(os.environ.get("LIVE_VOICE_MIN_SEC", "5"))
VOICE_MAX_SEC = float(os.environ.get("LIVE_VOICE_MAX_SEC", "60"))
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac", ".opus"}


def _smooth_boxes(boxes, T):
    for i in range(len(boxes)):
        if boxes[i] is None:
            continue
        window = [x for x in boxes[i:min(i + T, len(boxes))] if x is not None]
        if window:
            boxes[i] = np.mean(window, axis=0)
    return boxes


def _detect_faces(frames, device, batch_size=16, nosmooth=False):
    from avatars.wav2lip import face_detection

    detector = face_detection.FaceAlignment(
        face_detection.LandmarksType._2D, flip_input=False, device=device
    )
    # s3fd 对不同输入分辨率检出的脸框尺寸有差异（1080p 比 720p 略小），
    # 会让同一条素材在高清放大后上半脸裁切错位、drift 虚高甚至质检结论翻转。
    # 统一在短边 <=720 的基准分辨率检测，再把框等比映射回原分辨率。
    h0, w0 = frames[0].shape[:2]
    scale = min(1.0, 720.0 / float(min(h0, w0)))
    scaled = scale < 0.999

    def _prep(frame):
        if not scaled:
            return frame
        return cv2.resize(frame, (max(1, int(round(w0 * scale))),
                                  max(1, int(round(h0 * scale)))),
                          interpolation=cv2.INTER_AREA)

    try:
        bs = max(1, int(batch_size))
        while True:
            try:
                predictions = []
                for i in range(0, len(frames), bs):
                    batch = np.array([_prep(f) for f in frames[i:i + bs]])
                    found = detector.get_detections_for_batch(batch)
                    if scaled:
                        found = [None if r is None else np.asarray(r, dtype=np.float32) / scale
                                 for r in found]
                    predictions.extend(found)
                break
            except RuntimeError:
                if bs == 1:
                    raise
                bs //= 2
                logger.warning("face detection OOM, retry batch_size=%d", bs)
    finally:
        del detector
    if not nosmooth:
        predictions = _smooth_boxes(list(predictions), T=5)
    return predictions


DOWNLOAD_RETRIES = max(1, int(os.environ.get("LIVE_ASSET_DOWNLOAD_RETRIES", "3")))
# 代理/CDN 偶发 TLS 提前断连（UNEXPECTED_EOF_WHILE_READING）属瞬时错误，重试即可恢复；
# ValueError（非法 URL、超限、sha256 不符）是确定性错误，不重试。
_DOWNLOAD_TRANSIENT_ERRORS = (URLError, ssl.SSLError, ConnectionError, TimeoutError, OSError)


def _download_source(url: str, sha256: str, dst: Path, max_bytes: int = MAX_BYTES, label: str = "video"):
    u = urlsplit(url)
    if u.scheme != "https" and not (u.scheme == "http" and os.environ.get("LIVE_ASSET_ALLOW_HTTP") == "1"):
        raise ValueError(f"{label} url must be https")
    if not u.hostname or not _allowed_host(u.hostname):
        raise ValueError(f"{label} host is not allowed")
    if sha256 and not re.fullmatch(r"[0-9a-fA-F]{64}", str(sha256)):
        raise ValueError("sha256 must be 64 hex chars")
    last_exc = None
    for attempt in range(1, DOWNLOAD_RETRIES + 1):
        digest = hashlib.sha256()
        size = 0
        try:
            with urlopen(url, timeout=180) as resp, open(dst, "wb") as out:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError(f"{label} exceeds size limit")
                    digest.update(chunk)
                    out.write(chunk)
            if sha256 and digest.hexdigest().lower() != str(sha256).lower():
                raise ValueError(f"{label} sha256 mismatch")
            return size
        except _DOWNLOAD_TRANSIENT_ERRORS as exc:
            last_exc = exc
            if attempt >= DOWNLOAD_RETRIES:
                break
            logger.warning("%s download transient error (attempt %d/%d): %s",
                           label, attempt, DOWNLOAD_RETRIES, exc)
            time.sleep(min(2 ** (attempt - 1), 4))
    raise RuntimeError(f"{label} download failed after {DOWNLOAD_RETRIES} attempts: {last_exc}") from last_exc


def _make_contact_sheet(frames, out_path: Path, step: int = 0, max_cells: int = 48):
    """生成带帧号的抽帧联系表，供编排端人工/半自动标定 action_pack.bounds。"""
    n = len(frames)
    if step <= 0:
        step = max(1, (n + max_cells - 1) // max_cells)
    indices = list(range(0, n, step))
    cols = 6
    rows = (len(indices) + cols - 1) // cols
    cell_w, cell_h = 160, 284
    sheet = np.full((rows * cell_h, cols * cell_w, 3), 245, dtype=np.uint8)
    for pos, idx in enumerate(indices):
        r, c = divmod(pos, cols)
        frame = frames[idx]
        h, w = frame.shape[:2]
        scale = min(cell_w / w, (cell_h - 22) / h)
        small = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))))
        x0 = c * cell_w + (cell_w - small.shape[1]) // 2
        y0 = r * cell_h + 22 + (cell_h - 22 - small.shape[0]) // 2
        sheet[y0:y0 + small.shape[0], x0:x0 + small.shape[1]] = small
        cv2.rectangle(sheet, (c * cell_w, r * cell_h), (c * cell_w + 72, r * cell_h + 22), (0, 0, 0), -1)
        cv2.putText(sheet, f"#{idx}", (c * cell_w + 5, r * cell_h + 16),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out_path), sheet)
    return {"step": step, "cells": len(indices), "path": str(out_path)}


def _base_shape(base_avatar: str):
    for root in (CACHE_ROOT, Path("./data/avatars")):
        d = root / base_avatar
        full = sorted(d.glob("full_imgs/*.[jpJP][pnPN]*[gG]"))
        face = sorted(d.glob("face_imgs/*.[jpJP][pnPN]*[gG]"))
        if full and face:
            return cv2.imread(str(full[0])).shape, cv2.imread(str(face[0])).shape
    raise ValueError(f"base_avatar not found: {base_avatar}")


def _parse_target_size(value):
    """解析 target_size：'544x960' / [544,960]；None/'source'/'keep' 表示保持原尺寸。"""
    if value in (None, "", "source", "keep", "none", "None"):
        return None
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise ValueError("target_size list must be [width, height]")
        w, h = int(value[0]), int(value[1])
    else:
        m = re.fullmatch(r"\s*(\d{3,4})\s*[xX×,]\s*(\d{3,4})\s*", str(value))
        if not m:
            raise ValueError("target_size must look like 544x960")
        w, h = int(m.group(1)), int(m.group(2))
    if not (240 <= w <= 2160 and 240 <= h <= 3840):
        raise ValueError("target_size out of range [240..2160]x[240..3840]")
    return w, h


def _fit_frame(frame, size):
    """等比缩放并居中裁剪到目标尺寸（cover 模式），让不同来源视频尺寸严格一致。"""
    tw, th = size
    h, w = frame.shape[:2]
    if (w, h) == (tw, th):
        return frame
    scale = max(tw / float(w), th / float(h))
    nw = max(tw, int(round(w * scale)))
    nh = max(th, int(round(h * scale)))
    interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    resized = cv2.resize(frame, (nw, nh), interpolation=interp)
    x0, y0 = (nw - tw) // 2, (nh - th) // 2
    return np.ascontiguousarray(resized[y0:y0 + th, x0:x0 + tw])


class _DiskFrameStore:
    """逐帧落盘的帧序列：对外兼容 list 的 len/索引/切片/迭代，构建峰值内存只有一批帧。

    1080×1920 每帧约 6.2MB，若把整段动作包缓存在内存，20 秒就会撞上 3GB；
    落盘后由人脸检测、质检、联系表按需读取，构建峰值降到 ~100MB。
    """

    def __init__(self, full_dir: Path):
        self.full_dir = full_dir
        self.count = 0
        self.shape = None

    def append(self, frame) -> int:
        path = self.full_dir / f"{self.count:08d}.png"
        if not cv2.imwrite(str(path), frame, [int(cv2.IMWRITE_PNG_COMPRESSION), 1]):
            raise ValueError(f"failed to write frame {self.count}")
        if self.shape is None:
            self.shape = frame.shape
        self.count += 1
        return path.stat().st_size

    def __len__(self):
        return self.count

    def __getitem__(self, key):
        def _read(idx: int):
            if idx < 0 or idx >= self.count:
                raise IndexError(idx)
            img = cv2.imread(str(self.full_dir / f"{idx:08d}.png"))
            if img is None:
                raise ValueError(f"failed to read frame {idx}")
            return img
        if isinstance(key, slice):
            return [_read(i) for i in range(*key.indices(self.count))]
        return _read(key)

    def __iter__(self):
        for i in range(self.count):
            yield self[i]


def _quality_metrics(frames, predictions, fps: float, kind: str):
    """对处理后的帧序列做人脸/稳定性质检，返回 (metrics, warnings)。

    针对 AI 生成视频常见的几类问题：脸太小、镜头/人物漂移、亮度闪烁、
    身份外观漂移、帧间跳变。指标只做诊断与提示；strict=true 时才据此拒绝。
    """
    n = len(frames)
    h, w = frames[0].shape[:2]
    # 质检指标统一在短边 <=720 的基准分辨率上计算：放大到 1080p 后插值锐度与
    # s3fd 检测框尺度变化会让灰度差/上半脸漂移虚高，导致同一素材换分辨率结论相反。
    eval_scale = min(1.0, 720.0 / float(min(w, h)))
    ew, eh = max(1, int(round(w * eval_scale))), max(1, int(round(h * eval_scale)))
    scale_eval = eval_scale < 0.999
    rects = []
    for idx, r in enumerate(predictions):
        if r is None:
            continue
        bw = max(1.0, float(r[2]) - float(r[0]))
        bh = max(1.0, float(r[3]) - float(r[1]))
        rects.append((idx, float(r[0]) + bw / 2.0, float(r[1]) + bh / 2.0, bw, bh))
    widths = [bw / w for _, _cx, _cy, bw, _bh in rects]
    heights = [bh / h for _, _cx, _cy, _bw, bh in rects]
    jitter = []
    size_jitter = []
    for a, b in zip(rects, rects[1:]):
        jitter.append(math.hypot((b[1] - a[1]) / w, (b[2] - a[2]) / h))
        size_jitter.append(abs(b[3] - a[3]) / w)

    diffs = []
    means = []
    id_diffs = []
    prev_small = None
    face_ref = None
    for idx, frame in enumerate(frames):
        ef = cv2.resize(frame, (ew, eh), interpolation=cv2.INTER_AREA) if scale_eval else frame
        gray = cv2.cvtColor(ef, cv2.COLOR_BGR2GRAY)
        means.append(float(gray.mean()) / 255.0)
        small = cv2.resize(gray, (64, max(1, int(round(64 * eh / ew)))),
                           interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
        if prev_small is not None:
            diffs.append(float(np.mean(np.abs(small - prev_small))))
        prev_small = small
        r = predictions[idx]
        if r is None:
            continue
        y1, y2 = max(0, int(r[1] * eval_scale)), min(eh, int(r[3] * eval_scale))
        x1, x2 = max(0, int(r[0] * eval_scale)), min(ew, int(r[2] * eval_scale))
        if y2 - y1 < 8 or x2 - x1 < 8:
            continue
        # 只取上半脸做身份稳定性判断，避免嘴部开合干扰
        upper = ef[y1:y1 + max(1, (y2 - y1) // 2), x1:x2]
        fs = cv2.resize(cv2.cvtColor(upper, cv2.COLOR_BGR2GRAY), (32, 32),
                        interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
        if face_ref is None:
            face_ref = fs
        else:
            id_diffs.append(float(np.mean(np.abs(fs - face_ref))))

    def _mean(xs):
        return round(float(np.mean(xs)), 4) if xs else 0.0

    b_jumps = [abs(b - a) for a, b in zip(means, means[1:])]
    sec = (n / float(fps)) if fps and fps > 0 else 0.0
    metrics = {
        "frames": n, "width": w, "height": h, "fps": round(float(fps or 0), 3),
        "hd_ready": bool(min(w, h) >= 720 and max(w, h) >= 1280),
        "duration_sec": round(sec, 2),
        "face_found_frames": len(rects),
        "face_width_ratio_mean": _mean(widths),
        "face_width_ratio_min": round(float(np.min(widths)), 4) if widths else 0.0,
        "face_height_ratio_mean": _mean(heights),
        "face_box_jitter_mean": _mean(jitter),
        "face_size_jitter_mean": _mean(size_jitter),
        "frame_diff_mean": _mean(diffs),
        "frame_diff_p95": round(float(np.percentile(diffs, 95)), 4) if diffs else 0.0,
        "brightness_std": round(float(np.std(means)), 4) if means else 0.0,
        "brightness_jump_mean": _mean(b_jumps),
        "brightness_jump_p95": round(float(np.percentile(b_jumps, 95)), 4) if b_jumps else 0.0,
        "face_drift_mean": _mean(id_diffs),
    }
    warnings = []
    if len(rects) < n:
        warnings.append(f"face missing on {n - len(rects)} frames")
    if widths:
        if metrics["face_width_ratio_mean"] < 0.16:
            warnings.append(
                f"face too small: width is {metrics['face_width_ratio_mean']:.0%} of frame, need >= 25% (record closer)")
        elif metrics["face_width_ratio_min"] < 0.10:
            warnings.append(
                f"face too small on some frames: min width {metrics['face_width_ratio_min']:.0%}, need >= 25%")
    if metrics["brightness_jump_mean"] > 0.008 or metrics["brightness_jump_p95"] > 0.025:
        warnings.append(
            f"brightness flicker detected (jump_mean={metrics['brightness_jump_mean']}, "
            f"jump_p95={metrics['brightness_jump_p95']})")
    if metrics["face_drift_mean"] > 0.15:
        warnings.append(f"face appearance drifts across frames (drift={metrics['face_drift_mean']})")
    if metrics["face_box_jitter_mean"] > 0.03:
        warnings.append(f"face box jitters (jitter={metrics['face_box_jitter_mean']})")
    if kind == "avatar":
        if metrics["frame_diff_mean"] > 0.02 or metrics["frame_diff_p95"] > 0.06:
            warnings.append(
                f"idle video is not static enough (motion={metrics['frame_diff_mean']}, "
                f"p95={metrics['frame_diff_p95']}); it loops back and forth")
        if sec and sec < 2.5:
            warnings.append(f"idle video too short: {sec:.1f}s, need 3~6s")
        if sec and sec > 8.0:
            warnings.append(f"idle video too long: {sec:.1f}s, suggested 3~6s")
    elif kind == "action_pack":
        if metrics["frame_diff_mean"] > 0.10:
            warnings.append(
                f"action video changes too fast/blinks (motion={metrics['frame_diff_mean']}), keep camera fixed")
        if sec and sec < 8.0:
            warnings.append(f"action video too short: {sec:.1f}s, need 12~25s")
        if sec and sec > 35.0:
            warnings.append(f"action video too long: {sec:.1f}s, suggested 12~25s")
    if sec and n > 0 and metrics["face_found_frames"] == 0:
        warnings.append("no face detected at all")
    return metrics, warnings


def build_asset(
    asset_id: str,
    kind: str,
    video_path: str,
    *,
    img_size: int = DEFAULT_IMG_SIZE,
    pads=DEFAULT_PADS,
    nosmooth: bool = False,
    sample_step: int = 1,
    base_avatar: str = "",
    allow_missing_face: bool = False,
    contact_step: int = 0,
    fps: float = 0.0,
    target_size=None,
    trim_seconds: float = 0.0,
    strict: bool = False,
    progress=None,
) -> dict:
    """把原始 MP4 生成可直接使用的 avatar / action_pack 素材包。

    AI 生成视频常见规格不一，这里统一归一化：
      - fps: 目标帧率（默认 25），按时间重采样，源 24/30/60fps 均可自动对齐
      - target_size: 目标尺寸（如 "544x960"）；未传且给了 base_avatar 时自动继承主形象尺寸
      - trim_seconds: 只取前 N 秒（0 表示不截断）
      - strict: 质检 warnings 非空时直接失败（默认仅回传 warnings）
    """
    if not SAFE_ID.fullmatch(str(asset_id)):
        raise ValueError("invalid asset_id")
    if kind not in ("avatar", "action_pack"):
        raise ValueError("invalid asset kind")
    if not (64 <= int(img_size) <= 256):
        raise ValueError("img_size must be in [64, 256]")
    if len(pads) != 4 or any(int(p) < 0 for p in pads):
        raise ValueError("pads must be 4 non-negative ints")
    sample_step = max(1, int(sample_step))
    fps = float(fps or DEFAULT_FPS)
    if not (1.0 <= fps <= 60.0):
        raise ValueError("fps must be in [1, 60]")
    trim_seconds = float(trim_seconds or 0.0)
    if trim_seconds < 0:
        raise ValueError("trim_seconds must be >= 0")
    target_px = _parse_target_size(target_size)
    base_shapes = _base_shape(str(base_avatar)) if base_avatar else None
    if target_px is None and base_shapes is not None:
        # 动作包默认跟着主形象走，避免 AI 生成视频尺寸不同导致开播加载失败
        target_px = (int(base_shapes[0][1]), int(base_shapes[0][0]))

    def _p(pct):
        if progress:
            progress(int(pct))

    pady1, pady2, padx1, padx2 = map(int, pads)
    tmp_dir = CACHE_ROOT / (".tmp_build_" + asset_id)
    full_dir = tmp_dir / "full_imgs"
    face_dir = tmp_dir / "face_imgs"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    full_dir.mkdir(parents=True)
    face_dir.mkdir(parents=True)
    frames = _DiskFrameStore(full_dir)
    committed = False
    try:
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            raise ValueError("cannot open video file")
        src_fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
        if not math.isfinite(src_fps) or src_fps <= 0.1 or src_fps > 240.0:
            src_fps = 0.0
        max_out = MAX_FRAMES
        if trim_seconds > 0:
            max_out = min(max_out, max(1, int(round(trim_seconds * fps))))
        src_index = 0
        next_keep = 0.0
        mem_limit = MAX_ASSET_MEMORY_MB * 1024 * 1024
        disk_limit = MAX_ASSET_DISK_MB * 1024 * 1024
        mem_bytes = 0
        disk_bytes = 0
        kept = 0

        def _append(frame):
            nonlocal kept, mem_bytes, disk_bytes
            should_write = (kept % sample_step == 0)
            kept += 1
            if not should_write:
                return
            h, w = frame.shape[:2]
            # 构建期逐帧落盘，这里累计的是开播时 wav2lip 全量加载这套素材的内存预算
            mem_bytes += int(frame.nbytes)
            if mem_bytes > mem_limit:
                sec_hint = (frames.count + 1) / float(fps)
                raise ValueError(
                    f"asset exceeds runtime memory budget {MAX_ASSET_MEMORY_MB}MB at "
                    f"{frames.count + 1} frames ({w}x{h}, ~{sec_hint:.1f}s at {fps:g}fps); "
                    f"shorten the clip (trim_seconds), build at 720x1280, "
                    f"or raise LIVE_ASSET_MAX_MB")
            written = frames.append(frame)
            disk_bytes += written
            if disk_bytes > disk_limit:
                raise ValueError(
                    f"asset exceeds disk budget {MAX_ASSET_DISK_MB}MB at {frames.count} frames "
                    f"({w}x{h}); shorten the clip (trim_seconds), build at 720x1280, "
                    f"or raise LIVE_ASSET_MAX_DISK_MB")

        try:
            while frames.count < max_out:
                ok, frame = cap.read()
                if not ok:
                    break
                if src_fps and abs(src_fps - fps) > 0.05:
                    t = src_index / src_fps
                    eps = 0.5 / src_fps
                    src_index += 1
                    if t + eps < next_keep:
                        continue
                    while t + eps >= next_keep and frames.count < max_out:
                        _append(_fit_frame(frame, target_px) if target_px else frame)
                        next_keep += 1.0 / fps
                else:
                    _append(_fit_frame(frame, target_px) if target_px else frame)
                    src_index += 1
        finally:
            cap.release()
        fps_effective = fps if (src_fps == 0.0 or abs(src_fps - fps) > 0.05) else src_fps
        if sample_step > 1:
            fps_effective = fps_effective / sample_step
        if frames.count == 0:
            raise ValueError("no frames read from video")
        _p(25)

        device = BUILD_DEVICE or ("cuda" if _cuda_available() else "cpu")
        predictions = _detect_faces(frames, device=device, nosmooth=bool(nosmooth))
        if len(predictions) != len(frames):
            raise ValueError("face detection length mismatch")
        _p(65)

        missing = [i for i, rect in enumerate(predictions) if rect is None]
        if missing and not allow_missing_face:
            raise ValueError(
                f"face detection failed on {len(missing)} frames, first={missing[:20]} "
                f"(visible face required on every frame; avoid hands/objects covering the face or turning away)")
        quality, warnings = _quality_metrics(frames, predictions, fps_effective, kind)
        if strict and warnings:
            raise ValueError("quality check failed: " + "; ".join(warnings))

        coords = []
        for idx, (rect, frame) in enumerate(zip(predictions, frames)):
            if rect is None:
                rect = [0, 0, frame.shape[1], frame.shape[0]]
            y1 = max(0, int(rect[1]) - pady1)
            y2 = min(frame.shape[0], int(rect[3]) + pady2)
            x1 = max(0, int(rect[0]) - padx1)
            x2 = min(frame.shape[1], int(rect[2]) + padx2)
            if y2 <= y1 or x2 <= x1:
                raise ValueError(f"invalid face box at frame {idx}")
            name = f"{idx:08d}.png"
            crop = frame[y1:y2, x1:x2]
            cv2.imwrite(str(face_dir / name), cv2.resize(crop, (int(img_size), int(img_size))))
            coords.append((y1, y2, x1, x2))
        with open(tmp_dir / "coords.pkl", "wb") as f:
            pickle.dump(coords, f)
        _p(85)

        if base_shapes is not None:
            base_full, base_face = base_shapes
            if frames.shape != base_full:
                raise ValueError(
                    f"frame size {frames.shape} != base_avatar {base_full}; "
                    f"omit target_size or set it to match the base avatar")
            face0 = cv2.imread(str(face_dir / "00000000.png"))
            if face0.shape != base_face:
                raise ValueError(f"face size {face0.shape} != base_avatar {base_face}")

        sheet = _make_contact_sheet(frames, CONTACT_ROOT / (asset_id + ".jpg"), step=int(contact_step))
        digest = hashlib.sha256()
        with open(video_path, "rb") as src:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                digest.update(chunk)
        video_sha = digest.hexdigest()
        (tmp_dir / "manifest.json").write_text(json.dumps({
            "asset_id": asset_id, "kind": kind, "frames": len(frames),
            "width": int(frames.shape[1]), "height": int(frames.shape[0]),
            "img_size": int(img_size), "pads": list(pads), "sample_step": sample_step,
            "source_sha256": video_sha, "missing_face_frames": len(missing),
            "source_fps": round(float(src_fps), 3), "fps": round(float(fps_effective), 3),
            "target_size": list(target_px) if target_px else None,
            "trim_seconds": trim_seconds or None,
            "quality": quality, "warnings": warnings,
            "base_avatar": base_avatar or None, "built_at": int(time.time()),
        }, indent=2), encoding="utf-8")

        dest = CACHE_ROOT / asset_id
        if dest.exists():
            shutil.rmtree(dest)
        tmp_dir.rename(dest)
        committed = True
        _evict_lru(except_id=asset_id)
        _p(100)
        return {
            "asset_id": asset_id, "kind": kind, "frames": len(frames),
            "width": int(frames.shape[1]), "height": int(frames.shape[0]),
            "hd_ready": bool(quality.get("hd_ready")),
            "img_size": int(img_size), "missing_face_frames": len(missing),
            "source_sha256": video_sha,
            "source_fps": round(float(src_fps), 3), "fps": round(float(fps_effective), 3),
            "target_size": list(target_px) if target_px else None,
            "quality": quality, "warnings": warnings,
            "contact_sheet_url": f"/v1/assets/contact/{asset_id}",
            "contact_step": sheet["step"], "contact_cells": sheet["cells"],
        }
    finally:
        if not committed and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


def build_voice(asset_id: str, audio_path: str, progress=None) -> dict:
    """把编排端上传的参考录音复刻为可复用的音色素材。

    零样本克隆无需训练：归一化为 16kHz 单声道、做时长/静音/削波校验、
    落 data/cache/voices/<asset_id>/reference.wav 并向常驻音色服务注册。
    直播时用 refaudio="voice:<asset_id>" 即可合成任意新话术。
    """
    if not SAFE_ID.fullmatch(str(asset_id)):
        raise ValueError("invalid asset_id")
    src = Path(str(audio_path))
    if not src.is_file() or src.suffix.lower() not in AUDIO_EXTS:
        raise ValueError("unsupported audio file, use wav/mp3/m4a/ogg/flac")
    if src.stat().st_size > VOICE_MAX_BYTES:
        raise ValueError("audio exceeds size limit")

    def _p(pct):
        if progress:
            progress(int(pct))

    _p(20)
    tmp_dir = VOICE_ROOT / (".tmp_voice_" + asset_id)
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True)
    norm_wav = tmp_dir / "reference.wav"
    try:
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn",
               "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(norm_wav)]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if res.returncode or not norm_wav.is_file():
            raise ValueError("ffmpeg decode failed: " + (res.stderr or "").strip()[:200])
        pcm, sr = sf.read(str(norm_wav), dtype="float32")
        pcm = np.asarray(pcm).reshape(-1)
        duration = len(pcm) / float(sr)
        if duration < VOICE_MIN_SEC or duration > VOICE_MAX_SEC:
            raise ValueError(f"audio duration {duration:.1f}s out of range [{VOICE_MIN_SEC}, {VOICE_MAX_SEC}]s")
        rms = float(np.sqrt(np.mean(pcm ** 2)))
        peak = float(np.max(np.abs(pcm)))
        if rms < 0.005:
            raise ValueError("audio is too quiet or mostly silent; please re-record")
        if peak > 0.999:
            raise ValueError("audio is clipped; please re-record without distortion")
        frame = 320  # 20ms @16k
        n = len(pcm) // frame
        energies = np.sqrt(np.mean((pcm[:n * frame].reshape(n, frame)) ** 2, axis=1))
        voiced_ratio = float(np.mean(energies > 0.002))
        if voiced_ratio < 0.3:
            raise ValueError("too much silence in reference audio; please re-record")
        _p(65)

        digest = hashlib.sha256()
        with open(src, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        source_sha = digest.hexdigest()
        (tmp_dir / "manifest.json").write_text(json.dumps({
            "asset_id": asset_id, "kind": "voice", "duration": round(duration, 2),
            "sample_rate": sr, "rms": round(rms, 5), "peak": round(peak, 5),
            "voiced_ratio": round(voiced_ratio, 3), "sha256": source_sha,
            "refaudio": f"voice:{asset_id}", "built_at": int(time.time()),
        }, indent=2), encoding="utf-8")
        dest = VOICE_ROOT / asset_id
        if dest.exists():
            shutil.rmtree(dest)
        tmp_dir.rename(dest)
        _p(85)
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)

    registered, register_error = False, ""
    try:
        import urllib.request
        token = os.environ.get("LIVE_VOICE_TOKEN") or os.environ.get("LIVE_GATEWAY_TOKEN", "")
        req = urllib.request.Request(
            VOICE_SERVICE + "/v1/voices",
            data=json.dumps({"voice_id": asset_id,
                             "wav_path": str((VOICE_ROOT / asset_id / "reference.wav").resolve())}).encode(),
            headers={"Content-Type": "application/json", "X-Gateway-Token": token},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            registered = json.loads(resp.read().decode()).get("code", -1) == 0
    except Exception as exc:
        register_error = str(exc)
        logger.warning("[voice] register failed voice=%s: %s", asset_id, exc)
    _p(100)
    return {
        "asset_id": asset_id, "kind": "voice", "refaudio": f"voice:{asset_id}",
        "duration": round(duration, 2), "sample_rate": sr,
        "rms": round(rms, 5), "peak": round(peak, 5),
        "voiced_ratio": round(voiced_ratio, 3), "sha256": source_sha,
        "registered": registered, "register_error": register_error,
    }


def _cuda_available():
    try:
        import torch
        return torch.cuda.is_available()
    except Exception:
        return False


class AssetBuildQueue:
    """串行素材生成队列：避免与人脸检测/直播推理争抢 GPU。"""

    def __init__(self):
        self._jobs: OrderedDict[str, dict] = OrderedDict()
        self._q: asyncio.Queue = asyncio.Queue()
        self._worker: asyncio.Task | None = None

    async def start(self):
        if self._worker is None:
            self._worker = asyncio.create_task(self._run())

    async def stop(self):
        if self._worker is not None:
            self._worker.cancel()
            self._worker = None

    def submit(self, params: dict) -> dict:
        if len(self._jobs) >= 100:
            self._jobs.popitem(last=False)
        if self._q.qsize() >= MAX_QUEUE:
            raise ValueError("build queue is full")
        job_id = "build_" + uuid.uuid4().hex[:12]
        job = {
            "job_id": job_id, "status": "queued", "progress": 0,
            "asset_id": params.get("asset_id", ""), "kind": params.get("kind", ""),
            "created_at": int(time.time()), "finished_at": 0,
            "result": None, "error": "",
        }
        job["_params"] = params
        self._jobs[job_id] = job
        self._q.put_nowait(job_id)
        return self._public(job)

    @staticmethod
    def _public(job: dict) -> dict:
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def get(self, job_id: str) -> dict | None:
        job = self._jobs.get(str(job_id))
        return self._public(job) if job else None

    def list(self, limit: int = 20) -> list:
        items = [self._public(j) for j in self._jobs.values()]
        return items[-max(1, min(100, int(limit))):]

    async def _run(self):
        while True:
            job_id = await self._q.get()
            job = self._jobs.get(job_id)
            if job is None:
                continue
            job["status"] = "running"
            params = job.pop("_params", {})
            try:
                result = await asyncio.get_event_loop().run_in_executor(
                    None, self._execute, params,
                    lambda pct: job.__setitem__("progress", int(pct)),
                )
                job["status"] = "done"
                job["progress"] = 100
                job["result"] = result
            except Exception as exc:
                logger.warning("asset build failed job=%s: %s", job_id, exc)
                job["status"] = "failed"
                job["error"] = str(exc)
            finally:
                job["finished_at"] = int(time.time())
                self._q.task_done()

    @staticmethod
    def _execute(params: dict, progress) -> dict:
        tmp_video = params.get("_tmp_video")
        try:
            kind = str(params.get("kind") or "avatar")
            video_path = tmp_video or params.get("_video_path", "")
            if not video_path and params.get("url"):
                suffix = ".mp3" if kind == "voice" else ".mp4"
                fd, video_path = tempfile.mkstemp(prefix="lt_asset_", suffix=suffix)
                os.close(fd)
                _download_source(
                    str(params["url"]), str(params.get("sha256") or ""), Path(video_path),
                    max_bytes=VOICE_MAX_BYTES if kind == "voice" else MAX_BYTES,
                    label="audio" if kind == "voice" else "video",
                )
                params["_tmp_video"] = video_path
            if not video_path or not os.path.isfile(video_path):
                raise ValueError("no source file")
            if kind == "voice":
                return build_voice(str(params["asset_id"]), video_path, progress=progress)
            return build_asset(
                str(params["asset_id"]), kind, video_path,
                img_size=int(params.get("img_size") or DEFAULT_IMG_SIZE),
                pads=params.get("pads") or DEFAULT_PADS,
                nosmooth=bool(params.get("nosmooth", False)),
                sample_step=int(params.get("sample_step") or 1),
                base_avatar=str(params.get("base_avatar") or ""),
                allow_missing_face=bool(params.get("allow_missing_face", False)),
                contact_step=int(params.get("contact_step") or 0),
                fps=float(params.get("fps") or 0),
                target_size=params.get("target_size"),
                trim_seconds=float(params.get("trim_seconds") or 0),
                strict=bool(params.get("strict", False)),
                progress=progress,
            )
        finally:
            if params.get("_tmp_video") and os.path.isfile(params["_tmp_video"]):
                os.remove(params["_tmp_video"])
