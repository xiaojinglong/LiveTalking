"""
自动录制一场「卖手机」直播演示。

流程：
    1. 连到已在 8010 端口运行的 LiveTalking 服务，建立 WebRTC 会话
    2. 逐句发送 phone_script.json 里的直播话术
    3. 用 /is_speaking 判断每句是否说完，说完再发下一句（不抢话）
    4. 用 aiortc 的 MediaRecorder 把音视频录成 mp4

运行（在服务已启动的前提下）：
    .venv/Scripts/python.exe live_system/record_live.py
输出：
    live_system/output/phone_live.mp4
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import aiohttp
from aiortc import RTCPeerConnection, RTCSessionDescription
from aiortc.contrib.media import MediaRecorder

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.environ.get("LIVE_SERVER", "http://127.0.0.1:8010")
AVATAR = os.environ.get("LIVE_AVATAR", "wav2lip_avatar_glass_man")
OUTPUT_DIR = os.path.join(HERE, "output")


async def is_speaking(session: aiohttp.ClientSession, sid: str) -> bool:
    async with session.post(f"{SERVER}/is_speaking", json={"sessionid": sid}) as r:
        data = await r.json()
    # json_ok 包了一层 {code,msg,data}
    return bool(data.get("data", False))


async def send_line(session: aiohttp.ClientSession, sid: str, text: str) -> None:
    payload = {"sessionid": sid, "text": text, "type": "echo", "interrupt": True}
    async with session.post(f"{SERVER}/human", json=payload) as r:
        result = await r.json()
    if result.get("code") != 0:
        raise RuntimeError(f"发送台词失败: {result}")


async def wait_until_done(
    session: aiohttp.ClientSession,
    sid: str,
    timeout: float = 90.0,
    poll: float = 0.5,
) -> None:
    """等这一句说完：先等进入 speaking，再等回到 not speaking。"""
    started = False
    deadline = time.monotonic() + timeout
    idle_ticks = 0
    while time.monotonic() < deadline:
        speaking = await is_speaking(session, sid)
        if speaking:
            started = True
            idle_ticks = 0
        else:
            if started:
                idle_ticks += 1
                # 连续多次检测到 not speaking 才认为真说完，避免 TTS  startup 抖动
                if idle_ticks >= 4:
                    return
            else:
                # 还没开始说，继续等（给 TTS 合成留时间）
                idle_ticks += 1
                if idle_ticks > 40:  # 20 秒都没开口，容错放过
                    return
        await asyncio.sleep(poll)


async def main() -> None:
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    script = json.load(open(os.path.join(HERE, "data", "phone_script.json"), encoding="utf-8"))
    lines = script["lines"]

    out_path = os.path.join(OUTPUT_DIR, "phone_live.mp4")
    recorder = MediaRecorder(out_path)

    pc = RTCPeerConnection()

    @pc.on("track")
    def on_track(track):
        kind = track.kind
        print(f"[track] 收到 {kind} 轨道，开始录制")
        recorder.addTrack(track)

    print("[1/4] 建立 WebRTC 会话...")
    pc.addTransceiver("audio", direction="recvonly")
    pc.addTransceiver("video", direction="recvonly")
    await pc.setLocalDescription(await pc.createOffer())

    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{SERVER}/offer",
            json={"sdp": pc.localDescription.sdp, "type": pc.localDescription.type, "avatar": AVATAR},
        ) as r:
            answer = await r.json()
        sid = answer.get("sessionid")
        if not sid or not answer.get("sdp"):
            raise RuntimeError(f"建链失败: {answer}")
        print(f"[2/4] 会话建立 sessionid={sid}")
        await pc.setRemoteDescription(RTCSessionDescription(sdp=answer["sdp"], type=answer["type"]))

        # 等连接真正建立
        for _ in range(60):
            if pc.connectionState == "connected":
                break
            await asyncio.sleep(0.1)
        print(f"[3/4] 连接状态={pc.connectionState}，开始播报 {len(lines)} 句直播话术")

        # 让轨道先跑起来，确保录到开头画面
        await asyncio.sleep(2)

        total = len(lines)
        for i, line in enumerate(lines, 1):
            stage = line["stage"]
            text = line["text"]
            print(f"[{i}/{total}][{stage}] {text}")
            await send_line(session, sid, text)
            await wait_until_done(session, sid)
            await asyncio.sleep(0.6)  # 句间自然停顿

        print("[4/4] 话术播完，等待收尾画面...")
        await asyncio.sleep(3)

    await recorder.stop()
    await pc.close()
    size = os.path.getsize(out_path) / 1024 / 1024
    print(f"录制完成: {out_path}  ({size:.2f} MB)")


if __name__ == "__main__":
    asyncio.run(main())
