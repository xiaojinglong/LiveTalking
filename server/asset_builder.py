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
import os
import pickle
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections import OrderedDict
from pathlib import Path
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
MAX_QUEUE = int(os.environ.get("LIVE_ASSET_BUILD_QUEUE", "20"))
BUILD_DEVICE = os.environ.get("LIVE_ASSET_BUILD_DEVICE", "")
DEFAULT_IMG_SIZE = int(os.environ.get("LIVE_ASSET_IMG_SIZE", "256"))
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
    try:
        bs = max(1, int(batch_size))
        while True:
            try:
                predictions = []
                for i in range(0, len(frames), bs):
                    predictions.extend(
                        detector.get_detections_for_batch(np.array(frames[i:i + bs]))
                    )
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


def _download_source(url: str, sha256: str, dst: Path, max_bytes: int = MAX_BYTES, label: str = "video"):
    u = urlsplit(url)
    if u.scheme != "https" and not (u.scheme == "http" and os.environ.get("LIVE_ASSET_ALLOW_HTTP") == "1"):
        raise ValueError(f"{label} url must be https")
    if not u.hostname or not _allowed_host(u.hostname):
        raise ValueError(f"{label} host is not allowed")
    if sha256 and not re.fullmatch(r"[0-9a-fA-F]{64}", str(sha256)):
        raise ValueError("sha256 must be 64 hex chars")
    digest = hashlib.sha256()
    size = 0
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
    progress=None,
) -> dict:
    """把原始 MP4 生成可直接使用的 avatar / action_pack 素材包。"""
    if not SAFE_ID.fullmatch(str(asset_id)):
        raise ValueError("invalid asset_id")
    if kind not in ("avatar", "action_pack"):
        raise ValueError("invalid asset kind")
    if not (64 <= int(img_size) <= 256):
        raise ValueError("img_size must be in [64, 256]")
    if len(pads) != 4 or any(int(p) < 0 for p in pads):
        raise ValueError("pads must be 4 non-negative ints")
    sample_step = max(1, int(sample_step))

    def _p(pct):
        if progress:
            progress(int(pct))

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise ValueError("cannot open video file")
    frames = []
    try:
        while len(frames) < MAX_FRAMES:
            ok, frame = cap.read()
            if not ok:
                break
            frames.append(frame)
    finally:
        cap.release()
    if sample_step > 1:
        frames = frames[::sample_step]
    if not frames:
        raise ValueError("no frames read from video")
    _p(25)

    device = BUILD_DEVICE or ("cuda" if _cuda_available() else "cpu")
    predictions = _detect_faces(frames, device=device, nosmooth=bool(nosmooth))
    if len(predictions) != len(frames):
        raise ValueError("face detection length mismatch")
    _p(65)

    missing = [i for i, rect in enumerate(predictions) if rect is None]
    if missing and not allow_missing_face:
        raise ValueError(f"face detection failed on {len(missing)} frames, first={missing[:20]}")

    pady1, pady2, padx1, padx2 = map(int, pads)
    tmp_dir = CACHE_ROOT / (".tmp_build_" + asset_id)
    full_dir = tmp_dir / "full_imgs"
    face_dir = tmp_dir / "face_imgs"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    full_dir.mkdir(parents=True)
    face_dir.mkdir(parents=True)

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
        cv2.imwrite(str(full_dir / name), frame)
        crop = frame[y1:y2, x1:x2]
        cv2.imwrite(str(face_dir / name), cv2.resize(crop, (int(img_size), int(img_size))))
        coords.append((y1, y2, x1, x2))
    with open(tmp_dir / "coords.pkl", "wb") as f:
        pickle.dump(coords, f)
    _p(85)

    if base_avatar:
        base_full, base_face = _base_shape(str(base_avatar))
        if frames[0].shape != base_full:
            raise ValueError(f"frame size {frames[0].shape} != base_avatar {base_full}")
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
        "width": int(frames[0].shape[1]), "height": int(frames[0].shape[0]),
        "img_size": int(img_size), "pads": list(pads), "sample_step": sample_step,
        "source_sha256": video_sha, "missing_face_frames": len(missing),
        "base_avatar": base_avatar or None, "built_at": int(time.time()),
    }, indent=2), encoding="utf-8")

    dest = CACHE_ROOT / asset_id
    if dest.exists():
        shutil.rmtree(dest)
    tmp_dir.rename(dest)
    _evict_lru(except_id=asset_id)
    _p(100)
    return {
        "asset_id": asset_id, "kind": kind, "frames": len(frames),
        "width": int(frames[0].shape[1]), "height": int(frames[0].shape[0]),
        "img_size": int(img_size), "missing_face_frames": len(missing),
        "source_sha256": video_sha,
        "contact_sheet_url": f"/v1/assets/contact/{asset_id}",
        "contact_step": sheet["step"], "contact_cells": sheet["cells"],
    }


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
                progress=progress,
            )
        finally:
            if params.get("_tmp_video") and os.path.isfile(params["_tmp_video"]):
                os.remove(params["_tmp_video"])
