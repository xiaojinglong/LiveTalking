#!/bin/bash
PY=/usr/local/miniconda3/envs/py312/bin/python
export SHERPA_TTS_SID=50  # sid 50 女声
export AVATAR_NAME=小雅  # 页面显示的主播名
export IDLE_FRAME_IDX=${IDLE_FRAME_IDX:-178}  # -1=循环
export LIVE_APP_BIND=127.0.0.1
export LIVE_PROXY_BIND=127.0.0.1
AVATAR_ID=${AVATAR_ID:-wav2lip_avatar_lady}
export IDLE_MODE=lip  # 静音待机：lip=保留微动+嘴闭合；static=定格一帧
# 只加载与 1 号商品核对过的专属动作包，不再默认使用原视频道具。
export PRODUCT_ACTION_AVATAR=''
if [[ ${PRODUCT1_VERIFIED_ACTION_AVATAR:-} =~ ^[a-zA-Z0-9_-]+$ ]] &&
   [ "$PRODUCT1_VERIFIED_ACTION_AVATAR" != 'wav2lip_product1_action' ] &&
   [ -f "/opt/data/LiveTalking/data/avatars/$PRODUCT1_VERIFIED_ACTION_AVATAR/coords.pkl" ]; then
  export PRODUCT_ACTION_AVATAR="$PRODUCT1_VERIFIED_ACTION_AVATAR"
fi

# 语言切换：zh=中文(sherpa 本地女声 sid50) / en=英文(EdgeTTS 微软女声 Aria)
# 英文演示用 EdgeTTS：本地 aishell3 模型读英文会 OOV 全部丢弃，只能合成静音。
export LANG_MODE=${LANG_MODE:-en}
if [ "$LANG_MODE" = "en" ]; then
  export TTS_ENGINE=edgetts
  export TTS_VOICE=en-US-AriaNeural
else
  export TTS_ENGINE=sherpa-onnx
  export TTS_VOICE=zh-CN-YunxiaNeural
fi

# 1. 流媒体服务器
cd /opt/data/stream && MTX_RTSPADDRESS=127.0.0.1:8556 MTX_RTSPTRANSPORTS=tcp \
  MTX_WEBRTCADDRESS=127.0.0.1:8890 MTX_WEBRTCLOCALUDPADDRESS=127.0.0.1:8189 \
  MTX_WEBRTCADDITIONALHOSTS=127.0.0.1 MTX_RTMP=no MTX_HLS=no MTX_SRT=no \
  nohup ./mediamtx mediamtx.yml > mediamtx.log 2>&1 < /dev/null &
sleep 2

# 2. LiveTalking（必须 max_session=1）
cd /opt/data/LiveTalking
nohup "$PY" app.py --transport rtcpush --push_url http://127.0.0.1:8890/live/stream/whip \
  --model wav2lip --avatar_id "$AVATAR_ID" --batch_size 2 --tts "$TTS_ENGINE" --REF_FILE "$TTS_VOICE" \
  --max_session 1 --listenport 8010 > app.log 2>&1 &

# 3. 等流真正就绪再启动转码，避免 RTSP 404 导致 ffmpeg 退出
for i in $(seq 1 40); do
  if /usr/bin/ffprobe -v error -rtsp_transport tcp -timeout 1000000 \
      -show_entries stream=codec_name rtsp://127.0.0.1:8556/live/stream >/dev/null 2>&1; then
    echo "LiveTalking 流已就绪"
    break
  fi
  sleep 1
done

# 4. 【已停用】HLS 备用转码链
#    原因：LiveTalking 推的是 VP8，经 mediamtx 转 RTSP 后，中途接入的 reader 拿不到关键帧，
#    转出来的 H264/HLS 一直 "Discarding interframe without a prior keyframe" 花屏丢帧，
#    且额外吃掉一路 x264 编码 + 一路 RTSP 分发。FLV 主通道已能自愈，故不再需要。
#    如确需 HLS，把下面几行取消注释，并接受它的花屏问题。
# nohup /usr/bin/ffmpeg -loglevel warning -rtsp_transport tcp -fflags nobuffer -flags low_delay \
#   -i rtsp://127.0.0.1:8556/live/stream \
#   -c:v libx264 -preset ultrafast -tune zerolatency -b:v 1000k -maxrate 1200k -bufsize 1400k \
#   -x264-params keyint=25:min-keyint=25:scenecut=0:rc-lookahead=0:sync-lookahead=0:bframes=0 \
#   -r 25 -g 25 -pix_fmt yuv420p \
#   -c:a aac -b:a 96k -ar 44100 -ac 2 \
#   -f flv rtmp://127.0.0.1:1936/live/h264 > ffmpeg.log 2>&1 &

# 5. 8186 网页代理（播放 + 弹幕）
nohup "$PY" proxy.py > proxy.log 2>&1 < /dev/null &

# Explicit opt-in: set LIVE_WATCH_BIND to the Pod's non-loopback IP.
if [[ -n ${LIVE_WATCH_BIND:-} ]]; then
  nohup "$PY" -m server.watch_gateway > watch_gateway.log 2>&1 < /dev/null &
fi

echo "已启动：mediamtx + app.py(max_session=1) + proxy.py（含 FLV 转码）"
