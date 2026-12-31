"""东南亚多语种混合话术（中文+泰文等）按脚本分段、独立音色合成。

背景：EdgeTTS 单音色只能读对应语种；中文音色读泰文静默跳过，泰文音色读
纯中文整句 NoAudioReceived。网关 _cjk_voice_fallback 会把含中文的混合文本
整段钉到 zh-CN-XiaoxiaoNeural，导致"只能读中文、泰文不说话"。
本测试锁定 tts/edge.py 的分段 + 音色映射 + 单条 PCM 拼接行为。
"""
import sys
import types
import unittest
from unittest.mock import patch

import numpy as np

# 本地跑单测时未必装了 EdgeTTS/音频依赖，桩掉即可（分段逻辑是纯 Python）
for _name in ("edge_tts", "resampy", "soundfile"):
    try:
        __import__(_name)
    except Exception:
        sys.modules.setdefault(_name, types.ModuleType(_name))

from tts import edge  # noqa: E402

MIXED = ("咱们马上开启今天的精彩直播！接下来为大家介绍"
         "รองเท้าบ้าน คาพิบาลา ที่บ้าน รองเท้าแตะ ผ่อนคลายและมีความสุข。")


class _Opt:
    REF_FILE = "en-US-AriaNeural"
    fps = 25


def _make_tts():
    """不启动线程的 EdgeTTS 实例，仅用于纯方法测试。"""
    t = object.__new__(edge.EdgeTTS)
    t.opt = _Opt()
    t.sample_rate = 16000
    t.chunk = 320
    from io import BytesIO
    t.input_stream = BytesIO()
    t.state = edge.State.RUNNING
    t.parent = types.SimpleNamespace(
        put_audio_frame=lambda *a, **k: None,
        asr=types.SimpleNamespace(put_silent_marker=lambda *a, **k: None),
    )
    return t


class SplitByScriptTest(unittest.TestCase):
    def test_mixed_splits_into_cjk_and_thai(self):
        segs = edge.split_by_script(MIXED)
        self.assertEqual([s for s, _ in segs], ["cjk", "thai"])
        self.assertIn("咱们马上开启", segs[0][1])
        self.assertIn("！", segs[0][1], "中性标点应并入当前段，不单独成段")
        self.assertIn("รองเท้าบ้าน", segs[1][1])
        self.assertEqual("".join(t for _, t in segs), MIXED, "拼接后不能丢字符")

    def test_pure_scripts_are_single_segment(self):
        self.assertEqual(edge.split_by_script("纯中文话术"), [("cjk", "纯中文话术")])
        self.assertEqual(edge.split_by_script("Hello world 2026!"),
                         [("latin", "Hello world 2026!")])
        self.assertEqual(edge.split_by_script("สวัสดีครับ"), [("thai", "สวัสดีครับ")])

    def test_neutral_only_text_becomes_one_latin_segment(self):
        # 中性字符不单独成段造成空音频；整串归并为一段，且不触发 multilang
        self.assertEqual(edge.split_by_script("... 2026 !"),
                         [("latin", "... 2026 !")])
        self.assertFalse(edge.needs_multilang("... 2026 !"))

    def test_needs_multilang(self):
        self.assertTrue(edge.needs_multilang(MIXED))
        self.assertTrue(edge.needs_multilang("สวัสดีครับ"))
        for t in ("纯中文话术", "Hello world 2026!", "咱们马上开启"):
            self.assertFalse(edge.needs_multilang(t), t)


class VoiceForScriptTest(unittest.TestCase):
    def test_mapping(self):
        t = _make_tts()
        self.assertEqual(t._voice_for_script("thai", "zh-CN-XiaoxiaoNeural"), edge.THAI_VOICE)
        self.assertEqual(t._voice_for_script("cjk", "zh-CN-YunxiNeural"), "zh-CN-YunxiNeural")
        self.assertEqual(t._voice_for_script("cjk", "en-US-AriaNeural"), edge.CJK_VOICE)
        self.assertEqual(t._voice_for_script("latin", "en-US-AriaNeural"), "en-US-AriaNeural")
        self.assertEqual(t._voice_for_script("latin", "voice:host_a"), edge.LATIN_VOICE)


class MultilangPcmTest(unittest.TestCase):
    def test_concatenates_segments_in_order(self):
        t = _make_tts()
        calls = []

        def fake(voice, seg, rate):
            calls.append((voice, seg))
            return np.full(1600, 0.5, dtype=np.float32)

        with patch.object(t, "_synth_segment", side_effect=fake):
            pcm = t._multilang_pcm("zh-CN-XiaoxiaoNeural", MIXED, "+12%")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "zh-CN-XiaoxiaoNeural")
        self.assertEqual(calls[1][0], edge.THAI_VOICE)
        self.assertEqual(pcm.size, 3200)
        self.assertEqual(pcm.dtype, np.float32)

    def test_segment_failure_aborts_whole_sentence(self):
        t = _make_tts()
        with patch.object(t, "_synth_segment", side_effect=[np.full(160, 1, np.float32), None]):
            self.assertIsNone(t._multilang_pcm("zh-CN-XiaoxiaoNeural", MIXED, "+0%"))


class TxtToAudioMultilangTest(unittest.TestCase):
    def test_mixed_uses_multilang_and_pushes_one_stream(self):
        t = _make_tts()
        pushed = []
        with patch.object(t, "_multilang_pcm", return_value=np.full(3200, 1, np.float32)) as ml, \
             patch.object(t, "_synth_segment") as single, \
             patch.object(t, "_push_stream", side_effect=lambda s, ev, tx: pushed.append((s, ev, tx))):
            t.txt_to_audio((MIXED, {"tts": {"ref_file": "zh-CN-XiaoxiaoNeural"},
                                    "request_id": "rid-1"}))
        ml.assert_called_once()
        single.assert_not_called()
        self.assertEqual(len(pushed), 1, "只能 push 一次，编排端仍收到单次 start/end")
        self.assertEqual(pushed[0][1]["request_id"], "rid-1")

    def test_pure_chinese_keeps_original_single_path(self):
        t = _make_tts()
        with patch.object(t, "_multilang_pcm") as ml, \
             patch.object(t, "_synth_segment", return_value=np.full(320, 1, np.float32)) as single, \
             patch.object(t, "_push_stream"):
            t.txt_to_audio(("咱们马上开启今天的精彩直播", {"tts": {}}))
        ml.assert_not_called()
        single.assert_called_once()

    def test_multilang_cache_hit_skips_resynth(self):
        t = _make_tts()
        key = ("ml", "zh-CN-XiaoxiaoNeural", "+0%", MIXED)
        cached = np.full(3200, 1, np.float32)
        t._audio_cache[key] = cached
        with patch.object(t, "_multilang_pcm") as ml, \
             patch.object(t, "_push_stream", side_effect=lambda s, ev, tx: None):
            t.txt_to_audio((MIXED, {"tts": {"ref_file": "zh-CN-XiaoxiaoNeural"}}))
        ml.assert_not_called()


if __name__ == "__main__":
    unittest.main()
