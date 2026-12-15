###############################################################################
# 本地离线 TTS：sherpa-onnx + VITS aishell3
# 目标：消除 EdgeTTS 网络首包延迟（实测 1.8s+），本地合成可低至 0.1~0.4s
###############################################################################

import os
import time

import numpy as np
import resampy
import sherpa_onnx

from utils.logger import logger
from .base_tts import BaseTTS, State
from registry import register


@register("tts", "sherpa-onnx")
class SherpaOnnxTTS(BaseTTS):
    def __init__(self, opt, parent):
        super().__init__(opt, parent)

        model_dir = os.environ.get(
            "SHERPA_TTS_MODEL_DIR",
            "/opt/data/models/tts/vits-zh-aishell3",
        )
        self.sid = int(os.environ.get("SHERPA_TTS_SID", "0"))
        self.speed = float(os.environ.get("SHERPA_TTS_SPEED", "1.0"))
        num_threads = int(os.environ.get("SHERPA_TTS_THREADS", "4"))

        # 自动识别模型：中文 aishell3 用 lexicon.txt；英文 piper 用 espeak-ng-data。
        # 通过 SHERPA_TTS_MODEL_FILE 指定具体 onnx，留空则按目录推断。
        model_file = os.environ.get("SHERPA_TTS_MODEL_FILE", "").strip()
        if not model_file:
            for cand in ("vits-aishell3.onnx", "en_US-amy-low.onnx"):
                fp = os.path.join(model_dir, cand)
                if os.path.isfile(fp):
                    model_file = fp
                    break
        if not model_file:
            onnx = [f for f in os.listdir(model_dir) if f.endswith(".onnx")]
            if not onnx:
                raise FileNotFoundError("no .onnx in " + model_dir)
            model_file = os.path.join(model_dir, onnx[0])

        vits_kwargs = dict(
            model=model_file,
            tokens=os.path.join(model_dir, "tokens.txt"),
        )
        lexicon = os.path.join(model_dir, "lexicon.txt")
        if os.path.isfile(lexicon):
            vits_kwargs["lexicon"] = lexicon
        espeak = os.path.join(model_dir, "espeak-ng-data")
        if os.path.isdir(espeak):
            vits_kwargs["data_dir"] = espeak

        config = sherpa_onnx.OfflineTtsConfig(
            model=sherpa_onnx.OfflineTtsModelConfig(
                vits=sherpa_onnx.OfflineTtsVitsModelConfig(**vits_kwargs),
                num_threads=num_threads,
                provider="cpu",
            ),
            max_num_sentences=1,
        )
        self.tts = sherpa_onnx.OfflineTts(config)

        # 预热首帧路径，避免第一条弹幕支付 numba / librosa 冷启动成本
        # resampy 首次约 0.7s，librosa mel 首次约 0.25s
        resampy.resample(
            np.zeros(8000, dtype=np.float32), sr_orig=8000, sr_new=16000
        )
        try:
            from avatars.wav2lip import audio as wav2lip_audio
            wav2lip_audio.melspectrogram(np.zeros(16000, dtype=np.float32))
        except Exception as exc:
            logger.debug("mel prewarm skipped: %s", exc)

        logger.info(
            "SherpaOnnxTTS loaded: dir=%s sid=%d speed=%.2f threads=%d",
            model_dir, self.sid, self.speed, num_threads,
        )

    def txt_to_audio(self, msg: tuple[str, dict]):
        text, textevent = msg
        started = time.perf_counter()
        audio = self.tts.generate(text, sid=self.sid, speed=self.speed)
        elapsed = time.perf_counter() - started
        logger.info("-------sherpa tts time:%.4fs", elapsed)

        stream = np.asarray(audio.samples, dtype=np.float32)
        if stream.ndim > 1:
            stream = stream[:, 0]

        # 音量归一化：VITS 原始输出峰值偏低（实测 -19dBFS），听感像"没声音/很小声"。
        # 按句把峰值抬到 TTS_PEAK（默认 0.85 ≈ -1.4dBFS），已达标的不动，避免削波。
        try:
            target_peak = float(os.getenv("TTS_PEAK", "0.85"))
        except ValueError:
            target_peak = 0.85
        if stream.size and 0 < target_peak <= 1.0:
            peak = float(np.max(np.abs(stream)))
            if peak > 1e-4 and peak < target_peak:
                stream = np.clip(stream * (target_peak / peak), -1.0, 1.0)

        if audio.sample_rate != self.sample_rate and stream.size:
            stream = resampy.resample(
                stream, sr_orig=audio.sample_rate, sr_new=self.sample_rate
            )

        for idx in range(0, len(stream), self.chunk):
            if self.state != State.RUNNING:
                return
            chunk = stream[idx:idx + self.chunk]
            if len(chunk) < self.chunk:
                chunk = np.pad(chunk, (0, self.chunk - len(chunk)))
            eventpoint = {**textevent, 'status': 'start', 'text': text} if idx == 0 else {}
            self.parent.put_audio_frame(chunk, eventpoint)
        if len(stream) and self.state == State.RUNNING:
            self.parent.asr.put_silent_marker({**textevent, 'status': 'end', 'text': text})
