import json
import os
import time
import asyncio
import urllib.request
from collections import OrderedDict
import numpy as np
import resampy
import soundfile as sf
import edge_tts
from io import BytesIO

from utils.logger import logger
from .base_tts import BaseTTS, State
from registry import register

VOICE_SERVICE = os.environ.get('LIVE_VOICE_SERVICE', 'http://127.0.0.1:8021').rstrip('/')
VOICE_PREFIX = 'voice:'
VOICE_TIMEOUT = int(os.environ.get('LIVE_VOICE_TTS_TIMEOUT', '90'))

@register("tts", "edgetts")
class EdgeTTS(BaseTTS):
    # 固定话术(演示脚本/常用问答)重复播放时复用已合成的 16k PCM，省去云端往返。
    # 仅缓存音频数据本身，start/end 事件仍按每次播放重新构造。
    _audio_cache = OrderedDict()
    _audio_cache_max = 1024
    edge_max_attempts = max(1, int(os.environ.get('EDGE_TTS_ATTEMPTS', '3')))

    def _voice_tts(self, voice_id: str, text: str, tts_opts: dict):
        """通过常驻音色服务用克隆音色合成 16k PCM（失败返回 None，不产生 end 事件）。"""
        key = (VOICE_PREFIX + voice_id, 'voice', text)
        stream = self._audio_cache.get(key)
        if stream is not None:
            self._audio_cache.move_to_end(key)
            logger.info('-------voice tts cache hit:%s', text[:24])
            return stream
        body = {'voice_id': voice_id, 'text': text}
        for k in ('cfg_value', 'style'):
            if tts_opts.get(k) is not None:
                body[k] = tts_opts[k]
        token = os.environ.get('LIVE_VOICE_TOKEN') or os.environ.get('LIVE_GATEWAY_TOKEN', '')
        req = urllib.request.Request(
            VOICE_SERVICE + '/v1/tts',
            data=json.dumps(body).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'X-Gateway-Token': token},
            method='POST',
        )
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=VOICE_TIMEOUT) as resp:
                raw = resp.read()
            pcm, sr = sf.read(BytesIO(raw), dtype='float32')
            pcm = np.asarray(pcm).reshape(-1).astype(np.float32)
            if sr != self.sample_rate and pcm.size:
                pcm = resampy.resample(pcm, sr_orig=sr, sr_new=self.sample_rate)
            pcm = np.ascontiguousarray(pcm, dtype=np.float32)
        except Exception:
            logger.exception('voice tts failed voice=%s text=%s', voice_id, text[:40])
            return None
        logger.info('-------voice tts time:%.4fs voice=%s', time.time() - t0, voice_id)
        if not pcm.size:
            return None
        self._audio_cache[key] = pcm
        if len(self._audio_cache) > self._audio_cache_max:
            self._audio_cache.popitem(last=False)
        return pcm

    def txt_to_audio(self,msg:tuple[str, dict]):
        text,textevent = msg
        voice = self.opt.REF_FILE or "zh-CN-YunxiaNeural"
        tts_opts = (textevent or {}).get('tts') or {}
        voicename = tts_opts.get('ref_file', voice) #self.opt.REF_FILE #"zh-CN-YunxiaNeural"
        if isinstance(voicename, str) and voicename.startswith(VOICE_PREFIX):
            stream = self._voice_tts(voicename[len(VOICE_PREFIX):], text, tts_opts)
            if stream is None:
                return
            self._push_stream(stream, textevent, text)
            return
        rate = str(tts_opts.get('rate') or os.environ.get('EDGE_TTS_RATE', '+0%'))
        key = (voicename, rate, text)
        stream = self._audio_cache.get(key)
        if stream is not None:
            self._audio_cache.move_to_end(key)
            logger.info(f'-------edge tts cache hit:{text[:24]}')
        else:
            # 云端偶发 503 限流：重试几次，只有完整拿到音频才入缓存/播放，
            # 避免半个音频或没有 end 事件把下游编排器卡住。
            t = time.time()
            complete = False
            for attempt in range(1, self.edge_max_attempts + 1):
                self.input_stream.seek(0)
                self.input_stream.truncate()
                complete = asyncio.new_event_loop().run_until_complete(
                    self.__main(voicename, text, rate))
                if self.state != State.RUNNING:
                    return
                if complete and self.input_stream.getbuffer().nbytes:
                    break
                logger.warning('edge tts failed (attempt %d/%d): %s',
                               attempt, self.edge_max_attempts, text[:40])
                if attempt < self.edge_max_attempts:
                    time.sleep(0.8 * attempt)
            logger.info(f'-------edge tts time:{time.time()-t:.4f}s')
            if not complete or not self.input_stream.getbuffer().nbytes:
                return  # Missing audio cannot produce a successful end event.
            self.input_stream.seek(0)
            stream = np.ascontiguousarray(self.__create_bytes_stream(self.input_stream))
            self._audio_cache[key] = stream
            if len(self._audio_cache) > self._audio_cache_max:
                self._audio_cache.popitem(last=False)
        self._push_stream(stream, textevent, text)

    def _push_stream(self, stream, textevent, text):
        try:
            for idx in range(0, len(stream), self.chunk):
                if self.state != State.RUNNING:
                    return
                audio = stream[idx:idx + self.chunk]
                if len(audio) < self.chunk:
                    audio = np.pad(audio, (0, self.chunk - len(audio)))
                eventpoint = {**textevent, 'status': 'start', 'text': text} if idx == 0 else {}
                self.parent.put_audio_frame(audio, eventpoint)
            if len(stream) and self.state == State.RUNNING:
                self.parent.asr.put_silent_marker({**textevent, 'status': 'end', 'text': text})
        finally:
            self.input_stream.seek(0)
            self.input_stream.truncate()

    def __create_bytes_stream(self,byte_stream):
        #byte_stream=BytesIO(buffer)
        stream, sample_rate = sf.read(byte_stream) # [T*sample_rate,] float64
        logger.info(f'[INFO]tts audio stream {sample_rate}: {stream.shape}')
        stream = stream.astype(np.float32)

        if stream.ndim > 1:
            logger.info(f'[WARN] audio has {stream.shape[1]} channels, only use the first.')
            stream = stream[:, 0]
    
        if sample_rate != self.sample_rate and stream.shape[0]>0:
            logger.info(f'[WARN] audio sample rate is {sample_rate}, resampling into {self.sample_rate}.')
            stream = resampy.resample(x=stream, sr_orig=sample_rate, sr_new=self.sample_rate)

        return stream
    
    async def __main(self,voicename: str, text: str, rate: str = '+0%') -> bool:
        try:
            communicate = edge_tts.Communicate(text, voicename, rate=rate)

            #with open(OUTPUT_FILE, "wb") as file:
            async for chunk in communicate.stream():
                if chunk["type"] == "audio" and self.state==State.RUNNING:
                    #self.push_audio(chunk["data"])
                    self.input_stream.write(chunk["data"])
                    #file.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    pass
            return True
        except Exception as e:
            logger.exception('edgetts')
            return False
