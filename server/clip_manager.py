"""编排端旧契约兼容：clip 资产、生成/归一化任务与播放状态的持久化管理。

背景：现有编排系统除 /v1/assets/build 外，还使用一套 clip 接口：
  POST /v1/clip-assets              登记/上传商品展示视频片段
  POST /v1/clips                    提交 clip 生成/归一化任务（或 action=list 刷新 UNKNOWN）
  GET  /v1/clips/{job_id}           查询任务
  GET  /v1/clips/{job_id}/video     获取成片 MP4
  GET  /v1/clip-playbacks/{rid}     查询 play_clip 播放状态

本模块只做「素材接收 + 归一化质检 + 状态记录 + 事件」，不产生商品话术或
选品决策，也不保存 Shopee 凭据。所有状态落盘到 data/cache/clips/index.json，
网关重启后 UNKNOWN 任务仍可通过列表接口反查恢复。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from server.asset_builder import _download_source, _parse_target_size

CLIP_ROOT = Path(os.environ.get("LIVE_CLIP_DIR", "./data/cache/clips")).resolve()
CLIP_MAX_BYTES = int(os.environ.get("LIVE_CLIP_MAX_BYTES", str(512 * 1024 * 1024)))
CLIP_MAX_DURATION = float(os.environ.get("LIVE_CLIP_MAX_DURATION", "180"))
CLIP_DEFAULT_FPS = float(os.environ.get("LIVE_CLIP_FPS", "25"))
SAFE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


def _now() -> int:
    return int(time.time())


class ClipManager:
    """线程/协程安全的 clip 状态机，状态持久化避免重启丢 UNKNOWN。"""

    def __init__(self, root: Path | None = None):
        self.root = (root or CLIP_ROOT).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / "index.json"
        self._lock = asyncio.Lock()
        self._q: asyncio.Queue = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._state: dict = {"assets": {}, "jobs": {}, "playbacks": {}}
        self._load()

    # ── 持久化 ────────────────────────────────────────────────────────────
    def _load(self):
        if self.index_path.is_file():
            try:
                data = json.loads(self.index_path.read_text(encoding="utf-8"))
                for key in ("assets", "jobs", "playbacks"):
                    if isinstance(data.get(key), dict):
                        self._state[key] = data[key]
            except Exception:
                pass
        # 进程重启后，上次仍在 running/queued 的任务无法续跑，标记 failed 避免永久 UNKNOWN
        for job in self._state["jobs"].values():
            if job.get("status") in ("queued", "running"):
                job["status"] = "failed"
                job["error"] = "executor restarted while clip job was in progress"
                job["finished_at"] = _now()
        for pb in self._state["playbacks"].values():
            if pb.get("status") in ("queued", "playing"):
                pb["status"] = "failed"
                pb["error"] = "executor restarted while clip was playing"
                pb["finished_at"] = _now()
        self._save()

    def _save(self):
        tmp = self.index_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.index_path)

    async def start(self):
        if self._worker is None:
            self._worker = asyncio.create_task(self._run())

    async def stop(self):
        if self._worker is not None:
            self._worker.cancel()
            self._worker = None

    # ── ffprobe / 归一化 QC ───────────────────────────────────────────────
    @staticmethod
    def _ffprobe(path: Path) -> dict:
        out = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate",
            "-of", "json", str(path),
        ], text=True, timeout=30)
        info = json.loads(out)
        streams = info.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video"), {})
        audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
        duration = float(info.get("format", {}).get("duration") or 0)
        if duration <= 0 or duration > CLIP_MAX_DURATION:
            raise ValueError(f"invalid clip duration: {duration:.2f}s (limit {CLIP_MAX_DURATION}s)")
        if not video.get("width") or not video.get("height"):
            raise ValueError("clip has no video stream")
        return {
            "duration": round(duration, 3),
            "width": int(video["width"]),
            "height": int(video["height"]),
            "fps": _parse_rate(video.get("r_frame_rate") or "0/1"),
            "video_codec": video.get("codec_name", ""),
            "audio_codec": audio.get("codec_name", ""),
            "has_audio": bool(audio),
        }

    @staticmethod
    def _normalize(src: Path, dst: Path, target_size=None, fps: float = 0) -> dict:
        """统一转 H264/AAC + yuv420p + faststart，补静音轨，保证可无缝进 RTMP/RTSP。"""
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src)]
        info = ClipManager._ffprobe(src)
        if not info["has_audio"]:
            cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
        vf = []
        size = _parse_target_size(target_size) if target_size else None
        if size:
            w, h = size
            vf.append(f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                      f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2")
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
        if vf:
            cmd += ["-vf", ",".join(vf)]
        rate = fps or info["fps"] or CLIP_DEFAULT_FPS
        if rate > 0:
            cmd += ["-r", f"{min(rate, 60):.2f}"]
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
                "-movflags", "+faststart"]
        if not info["has_audio"]:
            cmd += ["-shortest"]
        cmd += [str(dst)]
        subprocess.run(cmd, check=True, timeout=600)
        res = ClipManager._ffprobe(dst)
        # 亮度跳变质检：拦截 AI 生成视频常见闪烁/黑帧
        import cv2
        cap = cv2.VideoCapture(str(dst))
        prev = None
        jumps = 0
        black = 0
        samples = 0
        step = max(1, int(res["fps"] or 25))
        idx = 0
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if idx % step == 0:
                lum = float(cv2.resize(frame, (32, 32)).mean())
                if lum < 6:
                    black += 1
                if prev is not None and abs(lum - prev) > 70:
                    jumps += 1
                prev = lum
                samples += 1
            idx += 1
        cap.release()
        if samples and black > samples * 0.8:
            raise ValueError(f"clip quality check failed: {black}/{samples} black frames")
        strict = os.environ.get("LIVE_CLIP_QC_STRICT", "0") == "1"
        if strict and samples and jumps > max(2, samples // 5):
            raise ValueError(f"clip quality check failed: {jumps}/{samples} brightness jumps")
        res["qc"] = {"samples": samples, "jumps": jumps, "black": black, "ok": True}
        return res

    # ── 资产登记 ──────────────────────────────────────────────────────────
    async def register_asset(self, params: dict) -> dict:
        """从上传临时文件或签名 URL 登记 clip 资产，返回资产记录。"""
        aid = str(params.get("asset_id") or "").strip()
        if not SAFE_ID.fullmatch(aid):
            raise ValueError("invalid asset_id")
        sha = str(params.get("sha256") or "").strip().lower()
        if sha and not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("sha256 must be 64 hex chars")
        src_tmp = str(params.get("_tmp_file") or "")
        url = str(params.get("url") or params.get("video_url") or params.get("file_url") or "").strip()

        async with self._lock:
            existing = self._state["assets"].get(aid)
            if existing and existing.get("path") and Path(existing["path"]).is_file():
                if not sha or existing.get("sha256") == sha:
                    return dict(existing)
            if src_tmp:
                tmp = Path(src_tmp)
            else:
                fd, name = tempfile.mkstemp(prefix="lt_clip_", suffix=".mp4")
                os.close(fd)
                tmp = Path(name)
                tmp.unlink()
            try:
                if src_tmp:
                    if not tmp.is_file():
                        raise ValueError("uploaded file missing")
                else:
                    if not url:
                        raise ValueError("url or video upload is required")
                    await asyncio.get_event_loop().run_in_executor(
                        None, _download_source, url, sha, tmp, CLIP_MAX_BYTES, "clip"
                    )
                size = tmp.stat().st_size
                if size > CLIP_MAX_BYTES:
                    raise ValueError("clip exceeds size limit")
                digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
                if sha and digest != sha:
                    raise ValueError("sha256 mismatch")
                # 快速探测，确保是可解码视频
                meta = await asyncio.get_event_loop().run_in_executor(None, self._ffprobe, tmp)
                dst = self.root / f"{aid}.mp4"
                in_place = tmp.resolve() == dst.resolve()
                if not in_place:
                    os.replace(tmp, dst)
                rec = {
                    "asset_id": aid, "status": "ready", "kind": str(params.get("kind") or "clip"),
                    "sku_id": str(params.get("sku_id") or ""),
                    "name": str(params.get("name") or ""),
                    "sha256": digest, "size": size, "path": str(dst),
                    "video_url": f"/v1/clip-assets/{aid}/video",
                    "created_at": _now(), **meta,
                }
                self._state["assets"][aid] = rec
                self._save()
                return dict(rec)
            finally:
                if tmp.exists() and tmp.resolve() != (self.root / f"{aid}.mp4").resolve():
                    tmp.unlink()

    def get_asset(self, aid: str) -> dict | None:
        rec = self._state["assets"].get(str(aid))
        if rec and rec.get("path") and Path(rec["path"]).is_file():
            return dict(rec)
        return None

    # ── 任务队列 ──────────────────────────────────────────────────────────
    async def submit(self, params: dict) -> dict:
        """提交 clip 生成/归一化任务；同名 request_id/job_id 幂等。"""
        rid = str(params.get("request_id") or "").strip()
        if rid and not SAFE_ID.fullmatch(rid):
            raise ValueError("invalid request_id")
        given = str(params.get("job_id") or "").strip()
        if given and not SAFE_ID.fullmatch(given):
            raise ValueError("invalid job_id")
        async with self._lock:
            for job in self._state["jobs"].values():
                if rid and job.get("request_id") == rid:
                    return dict(job)
                if given and job.get("job_id") == given:
                    return dict(job)
            jid = given or ("clip_" + uuid.uuid4().hex[:12])
            job = {
                "job_id": jid, "request_id": rid,
                "status": "queued", "progress": 0,
                "asset_id": str(params.get("asset_id") or params.get("clip_asset_id")
                                or params.get("source_asset_id") or ""),
                "sku_id": str(params.get("sku_id") or ""),
                "shop_id": str(params.get("shop_id") or ""),
                "prompt": str(params.get("prompt") or params.get("text") or ""),
                "url": str(params.get("url") or params.get("video_url")
                           or params.get("source_url") or params.get("file_url") or ""),
                "sha256": str(params.get("sha256") or ""),
                "target_size": params.get("target_size"),
                "fps": params.get("fps"),
                "created_at": _now(), "finished_at": 0,
                "result": None, "error": "", "video_url": "",
            }
            self._state["jobs"][jid] = job
            if len(self._state["jobs"]) > 300:
                oldest = next(iter(self._state["jobs"]))
                if oldest != jid:
                    self._state["jobs"].pop(oldest, None)
            self._save()
            self._q.put_nowait(jid)
            return dict(job)

    def get_job(self, jid: str) -> dict | None:
        job = self._state["jobs"].get(str(jid))
        return dict(job) if job else None

    def list_jobs(self, limit: int = 50) -> list:
        items = list(self._state["jobs"].values())
        return [dict(j) for j in items[-max(1, min(300, int(limit))):]]

    async def _run(self):
        while True:
            jid = await self._q.get()
            try:
                await self._execute(jid)
            finally:
                self._q.task_done()

    async def _execute(self, jid: str):
        async with self._lock:
            job = self._state["jobs"].get(jid)
            if job is None:
                return
            job["status"] = "running"
            job["progress"] = 10
            self._save()
        try:
            params = dict(job)
            asset_id = str(params.get("asset_id") or "")
            url = str(params.get("url") or "")
            if asset_id and self.get_asset(asset_id):
                rec = self.get_asset(asset_id)
                result = {k: v for k, v in rec.items() if k != "path"}
                out_path = rec["path"]
            elif url or asset_id:
                aid = asset_id or ("clip_" + jid.replace("clip_", ""))
                fd, name = tempfile.mkstemp(prefix="lt_clip_src_", suffix=".mp4")
                os.close(fd)
                tmp = Path(name)
                tmp.unlink()
                try:
                    await asyncio.get_event_loop().run_in_executor(
                        None, _download_source, url, params.get("sha256") or "",
                        tmp, CLIP_MAX_BYTES, "clip"
                    )
                    job["progress"] = 50
                    fd2, name2 = tempfile.mkstemp(prefix="lt_clip_norm_", suffix=".mp4")
                    os.close(fd2)
                    dst = Path(name2)
                    dst.unlink()
                    try:
                        meta = await asyncio.get_event_loop().run_in_executor(
                            None, self._normalize, tmp, dst,
                            params.get("target_size"), float(params.get("fps") or 0),
                        )
                        os.replace(dst, self.root / f"{aid}.mp4")
                    finally:
                        dst.unlink(missing_ok=True)
                    rec = await self.register_asset({
                        "asset_id": aid, "_tmp_file": str(self.root / f"{aid}.mp4"),
                        "sku_id": params.get("sku_id") or "",
                    })
                    out_path = rec["path"]
                    result = {k: v for k, v in rec.items() if k != "path"}
                finally:
                    tmp.unlink(missing_ok=True)
            else:
                raise ValueError(
                    "AI text-to-video model is not deployed on this executor; "
                    "provide a generated video url or a registered clip asset_id"
                )
            async with self._lock:
                job = self._state["jobs"].get(jid)
                if job is None:
                    return
                job["status"] = "done"
                job["progress"] = 100
                job["asset_id"] = result.get("asset_id", job.get("asset_id", ""))
                job["video_url"] = f"/v1/clips/{jid}/video"
                job["result"] = result
                job["finished_at"] = _now()
                self._save()
        except Exception as exc:
            async with self._lock:
                job = self._state["jobs"].get(jid)
                if job is None:
                    return
                job["status"] = "failed"
                job["error"] = str(exc)
                job["finished_at"] = _now()
                self._save()

    def video_path(self, jid: str) -> Path | None:
        """解析 clip 任务成片路径。"""
        job = self._state["jobs"].get(str(jid))
        if job is None:
            return None
        if job.get("status") != "done":
            return None
        aid = job.get("asset_id") or ""
        rec = self._state["assets"].get(aid)
        if rec and rec.get("path") and Path(rec["path"]).is_file():
            return Path(rec["path"])
        direct = self.root / f"{jid}.mp4"
        return direct if direct.is_file() else None

    # ── 播放状态 ──────────────────────────────────────────────────────────
    async def playback_start(self, rid: str, shop_id: str, asset_id: str,
                             duration: float, mode: str) -> dict:
        rec = {
            "request_id": rid, "shop_id": shop_id, "asset_id": asset_id,
            "status": "playing", "mode": mode, "duration": round(duration, 3),
            "started_at": _now(), "finished_at": 0, "error": "",
        }
        async with self._lock:
            self._state["playbacks"][rid] = rec
            self._save()
        return dict(rec)

    async def playback_finish(self, rid: str, status: str = "done", error: str = ""):
        async with self._lock:
            rec = self._state["playbacks"].get(rid)
            if rec is None or rec.get("status") not in ("queued", "playing"):
                return
            rec["status"] = status
            rec["error"] = error
            rec["finished_at"] = _now()
            self._save()

    def get_playback(self, rid: str) -> dict | None:
        rec = self._state["playbacks"].get(str(rid))
        return dict(rec) if rec else None


def _parse_rate(raw: str) -> float:
    try:
        a, b = str(raw).split("/")
        b = float(b)
        return float(a) / b if b else 0.0
    except Exception:
        return 0.0
