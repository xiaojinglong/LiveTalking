"""把每路 VP8/Opus 的 RTSP 实时转成 H264/AAC 并回推 MediaMTX，供浏览器 HLS 播放。

用途：只读监视/预览，不参与 Shopee 推流链路。每路独立子进程，异常自动重启。
"""
import os
import signal
import subprocess
import time

SHOPS = [s.strip() for s in os.environ.get("HLS_BRIDGE_SHOPS", "shop_a,shop_b,shop_c").split(",") if s.strip()]
RTSP_HOST = os.environ.get("HLS_BRIDGE_RTSP_HOST", "127.0.0.1:8556")
# 预览转码质量：原来 ultrafast + 默认 CRF23 看直播像蒙了一层雾，改成 4 Mbps veryfast。
HLS_VIDEO_BITRATE = os.environ.get("HLS_BRIDGE_VIDEO_BITRATE", "4000k")
HLS_VIDEO_MAXRATE = os.environ.get("HLS_BRIDGE_VIDEO_MAXRATE", "4500k")
HLS_VIDEO_BUFSIZE = os.environ.get("HLS_BRIDGE_VIDEO_BUFSIZE", "8000k")
HLS_VIDEO_PRESET = os.environ.get("HLS_BRIDGE_VIDEO_PRESET", "veryfast")
STOP = False


def cmd_for(shop_id):
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-rtsp_transport", "tcp",
        "-i", f"rtsp://{RTSP_HOST}/live/{shop_id}",
        "-c:v", "libx264", "-preset", HLS_VIDEO_PRESET, "-tune", "zerolatency",
        "-pix_fmt", "yuv420p", "-g", "25", "-keyint_min", "25",
        "-b:v", HLS_VIDEO_BITRATE, "-maxrate", HLS_VIDEO_MAXRATE, "-bufsize", HLS_VIDEO_BUFSIZE,
        "-c:a", "aac", "-b:a", "96k",
        "-f", "rtsp", "-rtsp_transport", "tcp",
        f"rtsp://{RTSP_HOST}/live/view_{shop_id}",
    ]


def run_shop(shop_id):
    backoff = 1.0
    while not STOP:
        t0 = time.time()
        print(f"[bridge {shop_id}] start", flush=True)
        proc = subprocess.Popen(cmd_for(shop_id), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            for line in proc.stdout:
                text = line.decode("utf-8", errors="replace").rstrip()
                if "Keyframe missing" not in text:
                    print(f"[bridge {shop_id}] {text}", flush=True)
        finally:
            proc.wait()
        if STOP:
            break
        print(f"[bridge {shop_id}] exited rc={proc.returncode}, restart in {backoff:.1f}s", flush=True)
        time.sleep(backoff)
        backoff = min(backoff * 1.5, 10.0) if time.time() - t0 < 10 else 1.0


def main():
    global STOP
    signal.signal(signal.SIGTERM, lambda *_: _stop())
    procs = []
    for sid in SHOPS:
        pid = os.fork()
        if pid == 0:
            run_shop(sid)
            os._exit(0)
        procs.append(pid)
    print(f"HLS bridge started for {SHOPS}, pids={procs}", flush=True)
    try:
        for pid in procs:
            os.waitpid(pid, 0)
    except KeyboardInterrupt:
        pass
    finally:
        for pid in procs:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


def _stop():
    global STOP
    STOP = True
    raise SystemExit(0)


if __name__ == "__main__":
    main()
