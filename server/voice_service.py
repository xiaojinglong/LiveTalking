"""常驻音色复刻与合成服务（仅 loopback，默认 127.0.0.1:8021）。

由 supervisor 的 lt-voice-service 管理。底层使用 VoxCPM2（Apache-2.0，
免费商用，30 语种含泰/越/印尼/马来/菲），零样本克隆无需训练：
编排端上传参考录音生成 voice 素材后，只需按 voice_id 引用，本服务负责
用该参考音频把任意文本实时合成为 16kHz 单声道 PCM 供 Wav2Lip 驱动口型。

接口（均需 X-Gateway-Token，与编排网关共用）：
  GET    /health              模型加载状态与已注册音色数
  GET    /v1/voices           已注册音色列表
  POST   /v1/voices           注册/更新音色 {voice_id, wav_path}
  DELETE /v1/voices/{id}      删除音色注册
  POST   /v1/tts              合成 {voice_id, text, cfg_value?, style?} → 16kHz WAV
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np
import soundfile as sf
from aiohttp import web

from utils.logger import logger

SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,60}")
TOKEN = os.environ.get("LIVE_VOICE_TOKEN") or os.environ.get("LIVE_GATEWAY_TOKEN", "")
VOICE_ROOT = Path(os.environ.get("LIVE_VOICE_DIR", "./data/cache/voices")).resolve()
# 默认使用项目内预置模型（由 tools/fetch_models.py 下载并校验 sha256），
# 离线可用；只有显式设置为 HF 仓库 ID 时才需要联网。
MODEL_ID = os.environ.get("LIVE_VOICE_MODEL", "./models/VoxCPM2")
MODEL_CACHE = os.environ.get("LIVE_VOICE_CACHE", "./models/hf_cache")
SAMPLE_RATE = int(os.environ.get("LIVE_VOICE_SR", "16000"))
MAX_TEXT = int(os.environ.get("LIVE_VOICE_MAX_TEXT", "400"))
CACHE_MAX = int(os.environ.get("LIVE_VOICE_TTS_CACHE", "512"))
VOICE_MAX = int(os.environ.get("LIVE_VOICE_MAX", "64"))
HOST = os.environ.get("LIVE_VOICE_HOST", "127.0.0.1")
PORT = int(os.environ.get("LIVE_VOICE_PORT", "8021"))


def ok(data=None):
    body = {"code": 0, "msg": "ok"}
    if data is not None:
        body["data"] = data
    return web.json_response(body)


def err(msg: str, status: int = 400):
    return web.json_response({"code": -1, "msg": str(msg)}, status=status)


class VoiceEngine:
    def __init__(self):
        self.model = None
        self.model_sr = 48000
        self.loading = False
        self.load_error = ""
        self._lock = asyncio.Lock()
        self._cache: OrderedDict = OrderedDict()

    def start_loading(self):
        if self.model is not None or self.loading:
            return
        self.loading = True
        loop = asyncio.get_event_loop()
        loop.run_in_executor(None, self._load_sync)

    def _load_sync(self):
        t0 = time.time()
        try:
            from voxcpm import VoxCPM
            logger.info("[voice] loading %s ...", MODEL_ID)
            kwargs = {"load_denoiser": False, "cache_dir": MODEL_CACHE, "optimize": True}
            if Path(MODEL_ID).is_dir():
                kwargs["local_files_only"] = True
            model = VoxCPM.from_pretrained(MODEL_ID, **kwargs)
            self.model_sr = int(getattr(model.tts_model, "sample_rate", 48000))
            self.model = model
            logger.info("[voice] model ready in %.1fs, native sr=%d", time.time() - t0, self.model_sr)
        except Exception as exc:
            self.load_error = str(exc)
            logger.exception("[voice] model load failed")
        finally:
            self.loading = False

    def _check_voice(self, voice_id: str) -> Path:
        if not SAFE_ID.fullmatch(str(voice_id)):
            raise ValueError("invalid voice_id")
        p = (VOICE_ROOT / str(voice_id) / "reference.wav").resolve()
        if not str(p).startswith(str(VOICE_ROOT) + os.sep) or not p.is_file():
            raise ValueError(f"voice not found: {voice_id}")
        return p

    def _synth_sync(self, voice_id: str, text: str, cfg_value: float, style: str) -> np.ndarray:
        if self.model is None:
            raise RuntimeError("voice model is not loaded: " + (self.load_error or "still loading"))
        wav_path = str(self._check_voice(voice_id))
        prompt = text
        if style:
            prompt = f"[{style}] {text}"
        wav = self.model.generate(
            text=prompt,
            reference_wav_path=wav_path,
            cfg_value=float(cfg_value),
        )
        wav = np.asarray(wav, dtype=np.float32).reshape(-1)
        if wav.size == 0:
            raise RuntimeError("empty synthesis result")
        if self.model_sr != SAMPLE_RATE:
            import resampy
            wav = resampy.resample(wav, sr_orig=self.model_sr, sr_new=SAMPLE_RATE)
        peak = float(np.max(np.abs(wav))) if wav.size else 0.0
        if peak > 1.0:
            wav = wav / peak * 0.95
        return np.ascontiguousarray(wav, dtype=np.float32)

    def cache_get(self, key):
        v = self._cache.get(key)
        if v is not None:
            self._cache.move_to_end(key)
        return v

    def cache_put(self, key, value):
        self._cache[key] = value
        while len(self._cache) > CACHE_MAX:
            self._cache.popitem(last=False)


class VoiceService:
    def __init__(self):
        self.engine = VoiceEngine()

    async def startup(self, app):
        if not TOKEN:
            raise RuntimeError("LIVE_VOICE_TOKEN / LIVE_GATEWAY_TOKEN is required")
        VOICE_ROOT.mkdir(parents=True, exist_ok=True)
        self.engine.start_loading()

    @staticmethod
    async def check_auth(request):
        if request.remote not in ("127.0.0.1", "::1"):
            return err("forbidden: loopback only", 403)
        if request.headers.get("X-Gateway-Token") != TOKEN:
            return err("forbidden: invalid token", 403)
        return None

    async def health(self, request):
        denied = await self.check_auth(request)
        if denied:
            return denied
        voices = []
        if VOICE_ROOT.is_dir():
            voices = [p.name for p in VOICE_ROOT.iterdir()
                      if p.is_dir() and (p / "reference.wav").is_file()
                      and SAFE_ID.fullmatch(p.name)]
        return ok({
            "loaded": self.engine.model is not None,
            "loading": self.engine.loading,
            "load_error": self.engine.load_error,
            "model": MODEL_ID,
            "sample_rate": SAMPLE_RATE,
            "voices": len(voices),
        })

    async def list_voices(self, request):
        denied = await self.check_auth(request)
        if denied:
            return denied
        items = []
        if VOICE_ROOT.is_dir():
            for p in sorted(VOICE_ROOT.iterdir()):
                if not (p.is_dir() and (p / "reference.wav").is_file()):
                    continue
                mf = p / "manifest.json"
                meta = {}
                if mf.is_file():
                    try:
                        meta = __import__("json").loads(mf.read_text(encoding="utf-8"))
                    except Exception:
                        pass
                items.append({"voice_id": p.name, "refaudio": f"voice:{p.name}",
                              "duration": meta.get("duration"), "sha256": meta.get("sha256")})
        return ok({"voices": items})

    async def register(self, request):
        denied = await self.check_auth(request)
        if denied:
            return denied
        try:
            body = await request.json()
            voice_id = str(body.get("voice_id") or "")
            src = Path(str(body.get("wav_path") or "")).resolve()
            if not SAFE_ID.fullmatch(voice_id):
                return err("invalid voice_id")
            if not str(src).startswith(str(VOICE_ROOT) + os.sep) or not src.is_file():
                return err("wav_path must be an existing file inside voice cache root")
            existing = [p for p in VOICE_ROOT.iterdir() if p.is_dir() and (p / "reference.wav").is_file()]
            if len(existing) >= VOICE_MAX and voice_id not in [p.name for p in existing]:
                return err("voice cache limit reached", 409)
            return ok({"voice_id": voice_id, "refaudio": f"voice:{voice_id}", "registered": True})
        except Exception as exc:
            return err(str(exc))

    async def unregister(self, request):
        denied = await self.check_auth(request)
        if denied:
            return denied
        voice_id = request.match_info.get("id", "")
        if not SAFE_ID.fullmatch(voice_id):
            return err("invalid voice_id")
        import shutil
        d = (VOICE_ROOT / voice_id).resolve()
        if str(d).startswith(str(VOICE_ROOT) + os.sep) and d.is_dir():
            shutil.rmtree(d)
            for k in list(self.engine._cache):
                if k[0] == voice_id:
                    self.engine._cache.pop(k, None)
        return ok({"voice_id": voice_id, "deleted": True})

    async def tts(self, request):
        denied = await self.check_auth(request)
        if denied:
            return denied
        try:
            body = await request.json()
            voice_id = str(body.get("voice_id") or "")
            text = str(body.get("text") or "").strip()
            cfg_value = float(body.get("cfg_value") or 2.0)
            style = str(body.get("style") or "").strip()[:120]
            if not text or len(text) > MAX_TEXT:
                return err(f"text must be 1..{MAX_TEXT} chars")
            if not 1.0 <= cfg_value <= 5.0:
                return err("cfg_value must be in [1, 5]")
            self.engine._check_voice(voice_id)
            key = (voice_id, text, cfg_value, style)
            pcm = self.engine.cache_get(key)
            if pcm is None:
                t0 = time.time()
                async with self.engine._lock:
                    pcm = self.engine.cache_get(key)
                    if pcm is None:
                        loop = asyncio.get_event_loop()
                        pcm = await loop.run_in_executor(
                            None, self.engine._synth_sync, voice_id, text, cfg_value, style
                        )
                        self.engine.cache_put(key, pcm)
                logger.info("[voice] synth voice=%s chars=%d %.2fs", voice_id, len(text), time.time() - t0)
            buf = io.BytesIO()
            sf.write(buf, pcm, SAMPLE_RATE, subtype="FLOAT", format="WAV")
            return web.Response(body=buf.getvalue(), content_type="audio/wav",
                                headers={"X-Sample-Rate": str(SAMPLE_RATE)})
        except ValueError as exc:
            return err(str(exc), 400)
        except Exception as exc:
            logger.exception("[voice] synth failed")
            return err(str(exc), 500)


def create_app():
    svc = VoiceService()
    app = web.Application(client_max_size=1024 * 1024)
    app.on_startup.append(svc.startup)
    app.router.add_get("/health", svc.health)
    app.router.add_get("/v1/voices", svc.list_voices)
    app.router.add_post("/v1/voices", svc.register)
    app.router.add_delete("/v1/voices/{id}", svc.unregister)
    app.router.add_post("/v1/tts", svc.tts)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host=HOST, port=PORT, access_log=None)
