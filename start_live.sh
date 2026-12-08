#!/bin/bash
PY=/usr/local/miniconda3/envs/py312/bin/python
export SHERPA_TTS_SID=50  # sid 50 女声
export AVATAR_NAME=小雅  # 页面显示的主播名
export IDLE_FRAME_IDX=178  # 无弹幕时固定的待机帧(嘴不动)，-1=循环
export IDLE_MODE=lip  # 静音待机：lip=保留微动+嘴闭合；static=定格一帧

# 1. 流媒体服务器
cd /opt/data/stream && nohup ./mediamtx mediamtx.yml > mediamtx.log 2>&1 &
sleep 2

# 2. LiveTalking（必须 max_session=1）
cd /opt/data/LiveTalking
nohup "$PY" app.py --transport rtcpush --push_url http://127.0.0.1:8890/live/stream/whip \
  --model wav2lip --avatar_id wav2lip_avatar_lady --batch_size 2 --tts sherpa-onnx \
  --max_session 1 --listenport 8010 > app.log 2>&1 &

# 3. 等流真正就绪再启动转码，避免 RTSP 404 导致 ffmpeg 退出
for i in $(seq 1 40); do
  if /usr/bin/ffprobe -v error -rtsp_transport tcp -timeout 1000000 \
      -i rtsp://127.0.0.1:8556/live/stream -t 0.1 -f null - >/dev/null 2>&1; then
    echo "LiveTalking 流已就绪"
    break
  fi
  sleep 1
done

# 4. 转码 H264+AAC
nohup /usr/bin/ffmpeg -loglevel warning -rtsp_transport tcp -fflags nobuffer -flags low_delay \
  -i rtsp://127.0.0.1:8556/live/stream \
  -c:v libx264 -preset ultrafast -tune zerolatency -b:v 2500k -r 25 -g 25 -pix_fmt yuv420p \
  -c:a aac -b:a 128k -ar 44100 -ac 2 \
  -f flv rtmp://127.0.0.1:1936/live/h264 > ffmpeg.log 2>&1 &

# 5. 8186 网页代理（播放 + 弹幕）
nohup "$PY" proxy.py > proxy.log 2>&1 &

echo "已启动：mediamtx + app.py(max_session=1) + ffmpeg + proxy.py"
