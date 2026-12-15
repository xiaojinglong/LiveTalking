import os
import time
import asyncio
from collections import OrderedDict
import numpy as np
import resampy
import soundfile as sf
import edge_tts
from io import BytesIO

from utils.logger import logger
from .base_tts import BaseTTS, State
from registry import register

@register("tts", "edgetts")
class EdgeTTS(BaseTTS):
    # 固定话术(演示脚本/常用问答)重复播放时复用已合成的 16k PCM，省去云端往返。
    # 仅缓存音频数据本身，start/end 事件仍按每次播放重新构造。
    _audio_cache = OrderedDict()
    _audio_cache_max = 256

    def txt_to_audio(self,msg:tuple[str, dict]):
        text,textevent = msg
        voice = self.opt.REF_FILE or "zh-CN-YunxiaNeural" 
        tts_opts = (textevent or {}).get('tts') or {}
        voicename = tts_opts.get('ref_file', voice) #self.opt.REF_FILE #"zh-CN-YunxiaNeural"
        rate = str(tts_opts.get('rate') or os.environ.get('EDGE_TTS_RATE', '+0%'))
        key = (voicename, rate, text)
        stream = self._audio_cache.get(key)
        if stream is not None:
            self._audio_cache.move_to_end(key)
            logger.info(f'-------edge tts cache hit:{text[:24]}')
        else:
            t = time.time()
            asyncio.new_event_loop().run_until_complete(self.__main(voicename,text,rate))
            logger.info(f'-------edge tts time:{time.time()-t:.4f}s')
            if not self.input_stream.getbuffer().nbytes:
                return  # Missing audio cannot produce a successful end event.
            self.input_stream.seek(0)
            stream = np.ascontiguousarray(self.__create_bytes_stream(self.input_stream))
            self._audio_cache[key] = stream
            if len(self._audio_cache) > self._audio_cache_max:
                self._audio_cache.popitem(last=False)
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
    
    async def __main(self,voicename: str, text: str, rate: str = '+0%'):
        try:
            communicate = edge_tts.Communicate(text, voicename, rate=rate)

            #with open(OUTPUT_FILE, "wb") as file:
            first = True
            async for chunk in communicate.stream():
                if first:
                    first = False
                if chunk["type"] == "audio" and self.state==State.RUNNING:
                    #self.push_audio(chunk["data"])
                    self.input_stream.write(chunk["data"])
                    #file.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    pass
        except Exception as e:
            logger.exception('edgetts')
