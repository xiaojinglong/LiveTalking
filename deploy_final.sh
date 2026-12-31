#!/bin/bash
# ============================================================
# LiveTalking GPU 节点一键部署脚本（幂等，可重复执行）
#
# 做的事：
#   1) 系统依赖：ffmpeg（含 libx264）
#   2) Python 强依赖：requirements.txt（精确版本）+ voxcpm 无冗余安装
#   3) 模型权重：tools/fetch_models.py 下载并 sha256 强校验
#      （wav2lip.pth / s3fd.pth / VoxCPM2 全量）
#   4) MediaMTX v1.11.3（校验 sha256）与配置文件
#   5) 生成 / 更新 supervisor 服务配置（gateway/avatar/voice/hls-bridge/mediamtx）
#   6) 运行 tools/verify_deps.py 验收，不通过直接失败
#   7) 启动/重启服务并做健康检查
#
# 可选环境变量：
#   LT_ROOT=/opt/data/LiveTalking        项目目录
#   LT_PYTHON=...                        指定 Python；不存在则新建 venv 到 /opt/data/lt-venv
#   LT_MODELS_DIR=...                    模型目录（默认 $LT_ROOT/models）
#   LT_MODEL_BUNDLE_DIR=...              离线模型包目录（优先于联网）
#   LT_MODEL_MIRROR=https://...          自建模型镜像/对象存储前缀
#   LT_CONF_DIR=/etc/supervisor/conf.d   supervisor 配置目录
#   LT_GATEWAY_BIND=0.0.0.0              编排端直连 HTTP 时设为 0.0.0.0（默认 127.0.0.1）
#   LT_GATEWAY_EXTRA_PORTS="18020 8186"  额外监听端口（空格分隔），适配云平台 TCP 18020 与 HTTP 8186 端口
#   LT_GATEWAY_ALLOW_IPS="1.2.3.4/32"    可选：编排端出口 IP/CIDR 白名单，空格分隔
#   LT_PREVIEW_BASE=https://...          测试直播页公网基地址（用于 start 响应中的 preview_url）
#   LT_NO_RESTART=1                      只部署与验收，不重启服务
# 用法：bash deploy_final.sh
# ============================================================
set -euo pipefail

LT="${LT_ROOT:-/opt/data/LiveTalking}"
STREAM="${LT_STREAM:-/opt/data/stream}"
PY="${LT_PYTHON:-/usr/local/miniconda3/envs/py312/bin/python}"
PIP_INDEX="${LT_PIP_INDEX:-https://pypi.tuna.tsinghua.edu.cn/simple}"
MODELS_DIR="${LT_MODELS_DIR:-$LT/models}"
CONF_DIR="${LT_CONF_DIR:-/etc/supervisor/conf.d}"
LOG_DIR="$LT/data/logs"
TOKEN_FILE="$LT/data/private/gateway_token"
MEDIAMTX_VERSION="v1.11.3"
MEDIAMTX_SHA256="b2e65c0be00434b13e01feb64e85af4bc65fa3c62d1b9aa2d4139bd28d795cba"
DEFAULT_AVATAR="${LT_DEFAULT_AVATAR:-wav2lip_host_calm2_20261215}"
DEFAULT_REF="${LT_DEFAULT_REF:-en-US-AriaNeural}"

echo "==== [1/8] 环境与系统包 ===="
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader || { echo "!! 未检测到 GPU"; exit 1; }
mkdir -p "$STREAM" "$MODELS_DIR" "$LT/data/avatars" "$LOG_DIR" "$LT/data/private" "$CONF_DIR"
# 注意：pipefail 下不能用 `ffmpeg | grep -q`（grep 提前退出会让 ffmpeg 收到 SIGPIPE 误判缺失）
if [ "$(/usr/bin/ffmpeg -hide_banner -encoders 2>/dev/null | grep -c libx264 || true)" = "0" ]; then
  apt-get update -y && apt-get install -y ffmpeg wget tar
fi
[ "$(/usr/bin/ffmpeg -hide_banner -encoders 2>/dev/null | grep -c libx264 || true)" != "0" ] && echo "ffmpeg OK (libx264 present)"

echo "==== [2/8] Python 类库（强依赖，精确版本）===="
cd "$LT"
if [ ! -x "$PY" ]; then
  echo "未找到 $PY，创建独立 venv：/opt/data/lt-venv"
  BASE_PY="$(command -v python3.12 || command -v python3)"
  "$BASE_PY" -m venv /opt/data/lt-venv
  PY=/opt/data/lt-venv/bin/python
fi
"$PY" -V

# 优先用锁文件精确还原；voxcpm 的元数据声明了 gradio/funasr/datasets 等运行时用不到的大包，
# 因此统一 --no-deps 安装（传递依赖已全部列在 lock 中），无 lock 时回退 requirements.txt。
if [ -f requirements.lock.txt ]; then
  "$PY" -m pip install -q -i "$PIP_INDEX" --no-deps -r requirements.lock.txt
else
  TMP_REQ="$(mktemp /tmp/lt_req_XXXX.txt)"
  grep -v '^voxcpm==' requirements.txt > "$TMP_REQ"
  "$PY" -m pip install -q -i "$PIP_INDEX" -r "$TMP_REQ"
  "$PY" -m pip install -q --no-deps -i "$PIP_INDEX" voxcpm==2.0.3
  rm -f "$TMP_REQ"
fi
echo "Python 依赖安装完成（优先使用 requirements.lock.txt 精确版本）"

echo "==== [3/8] 模型权重（下载 + sha256 校验）===="
"$PY" "$LT/tools/fetch_models.py" --models-dir "$MODELS_DIR"

echo "==== [4/8] MediaMTX $MEDIAMTX_VERSION ===="
cd "$STREAM"
if [ ! -x ./mediamtx ] || [ ! -f ./mediamtx.yml ]; then
  curl -fsSL "https://github.com/bluenviron/mediamtx/releases/download/${MEDIAMTX_VERSION}/mediamtx_${MEDIAMTX_VERSION}_linux_amd64.tar.gz" -o mediamtx.tar.gz
  echo "${MEDIAMTX_SHA256}  mediamtx.tar.gz" | sha256sum -c - || { echo "!! mediamtx 校验失败"; exit 1; }
  tar -xzf mediamtx.tar.gz mediamtx mediamtx.yml
  chmod +x mediamtx
fi
"$PY" - <<'EOF'
import re
p = 'mediamtx.yml'
s = open(p).read()
cfg = {
  'hls': 'yes', 'rtspAddress': ':8556', 'rtmpAddress': ':1936',
  'hlsAddress': ':8891', 'webrtcAddress': ':8890',
  'hlsVariant': 'lowLatency', 'hlsSegmentDuration': '1s', 'hlsPartDuration': '200ms',
}
for k, v in cfg.items():
    if re.search(r'(?m)^#?\s*' + k + r':', s):
        s = re.sub(r'(?m)^#?\s*' + k + r':.*$', f'{k}: {v}', s)
    else:
        s += f'\n{k}: {v}\n'
open(p, 'w').write(s)
print('mediamtx.yml OK')
EOF
cd "$LT"

echo "==== [5/8] 生成网关 token（已有则保留）===="
if [ ! -s "$TOKEN_FILE" ]; then
  "$PY" -c "import secrets; open('$TOKEN_FILE','w').write(secrets.token_urlsafe(32))"
  chmod 600 "$TOKEN_FILE"
  echo "已生成新 token：$TOKEN_FILE"
else
  echo "沿用已有 token：$TOKEN_FILE"
fi
TOKEN="$(cat "$TOKEN_FILE")"

echo "==== [6/8] supervisor 配置 ===="
write_conf() {
  local name="$1"
  cat > "$CONF_DIR/$name.conf"
  chmod 600 "$CONF_DIR/$name.conf"
}

write_conf lt-mediamtx <<EOF
[program:lt-mediamtx]
directory=$STREAM
command=$STREAM/mediamtx $STREAM/mediamtx.yml
environment=MTX_RTSPTRANSPORTS="tcp",MTX_WEBRTCADDITIONALHOSTS="127.0.0.1",MTX_RTMP="no",MTX_HLS="yes",MTX_SRT="no"
priority=900
autostart=true
autorestart=true
startsecs=2
stopasgroup=true
killasgroup=true
stdout_logfile=$STREAM/mediamtx.log
redirect_stderr=true
EOF

write_conf lt-voice-service <<EOF
[program:lt-voice-service]
directory=$LT
command=$PY -u -m server.voice_service
environment=LIVE_GATEWAY_TOKEN="$TOKEN",LIVE_VOICE_MODEL="$MODELS_DIR/VoxCPM2",LIVE_VOICE_CACHE="$MODELS_DIR/hf_cache",LIVE_VOICE_DIR="$LT/data/cache/voices",LIVE_VOICE_HOST="127.0.0.1",LIVE_VOICE_PORT="8021"
autostart=true
autorestart=true
startsecs=2
stopasgroup=true
killasgroup=true
stdout_logfile=$LOG_DIR/lt-voice-service.log
redirect_stderr=true
EOF

write_conf lt-test-avatar <<EOF
[program:lt-test-avatar]
directory=$LT
command=$PY -u app.py --transport rtcpush --push_url http://127.0.0.1:8890/live/{shop_id}/whip --model wav2lip --avatar_id $DEFAULT_AVATAR --batch_size 2 --tts edgetts --REF_FILE $DEFAULT_REF --max_session 5 --listenport 8010
environment=LIVE_GATEWAY_TOKEN="$TOKEN",LIVE_VOICE_SERVICE="http://127.0.0.1:8021",LIVE_S3FD_MODEL="$MODELS_DIR/s3fd.pth",LIVE_SHOP_IDS="${LT_SHOP_IDS:-shop_a}"
autostart=true
autorestart=true
startsecs=2
stopasgroup=true
killasgroup=true
stdout_logfile=$LOG_DIR/lt-test-avatar.log
redirect_stderr=true
EOF

write_conf lt-live-gateway <<EOF
[program:lt-live-gateway]
directory=$LT
command=$PY -u -m server.live_gateway
environment=LIVE_GATEWAY_TOKEN="$TOKEN",LIVE_VOICE_SERVICE="http://127.0.0.1:8021",LIVE_PUBLIC_VOICE="${LT_PUBLIC_VOICE:-en-US-AriaNeural}",LIVE_FALLBACK_PUBLIC_VOICE="${LT_FALLBACK_PUBLIC_VOICE:-1}",LIVE_GATEWAY_BIND="${LT_GATEWAY_BIND:-127.0.0.1}",LIVE_GATEWAY_EXTRA_PORTS="${LT_GATEWAY_EXTRA_PORTS:-18020 8186}",LIVE_GATEWAY_ALLOW_IPS="${LT_GATEWAY_ALLOW_IPS:-}",LIVE_ASSET_MAX_MB="${LT_ASSET_MAX_MB:-6144}",LIVE_ASSET_MAX_DISK_MB="${LT_ASSET_MAX_DISK_MB:-4096}",LIVE_PREVIEW_BASE="${LT_PREVIEW_BASE:-https://8186-cpod-1yluokeic8gh.pod.compshare.cn}",LIVE_PREVIEW_FLV_URL="${LT_PREVIEW_FLV_URL:-http://127.0.0.1:8188/flv/live/stream}",LIVE_PREVIEW_FLV_STATUS_URL="${LT_PREVIEW_FLV_STATUS_URL:-http://127.0.0.1:8188/flv/status}"
autostart=true
autorestart=true
startsecs=2
stopasgroup=true
killasgroup=true
stdout_logfile=$LOG_DIR/lt-live-gateway.log
redirect_stderr=true
EOF

write_conf lt-hls-bridge <<EOF
[program:lt-hls-bridge]
directory=$LT
command=$PY -u $LT/tools/hls_bridge.py
environment=HLS_BRIDGE_SHOPS="${LT_HLS_SHOPS:-}",HLS_BRIDGE_RTSP_HOST="127.0.0.1:8556"
autostart=true
autorestart=true
startsecs=3
stopasgroup=true
killasgroup=true
stdout_logfile=$LOG_DIR/lt-hls-bridge.log
redirect_stderr=true
EOF

write_conf lt-multi-relay <<EOF
[program:lt-multi-relay]
directory=$LT
command=$PY -u -m server.multi_relay_daemon --shops-config $LT/data/private/shops_relay.json --control-port 8030
environment=LIVE_GATEWAY_TOKEN="$TOKEN"
autostart=true
autorestart=true
startsecs=3
stopasgroup=true
killasgroup=true
stdout_logfile=$LOG_DIR/lt-multi-relay.log
redirect_stderr=true
EOF
echo "supervisor 配置已写入 $CONF_DIR"

echo "==== [7/8] 依赖验收（类库 + 导入 + 模型 + ffmpeg + GPU）===="
"$PY" "$LT/tools/verify_deps.py" --models-dir "$MODELS_DIR"

echo "==== [8/8] 启动与健康检查 ===="
if [ "${LT_NO_RESTART:-0}" = "1" ]; then
  echo "LT_NO_RESTART=1，跳过重启；新配置需手动 supervisorctl reread && supervisorctl update"
  exit 0
fi
supervisorctl reread
supervisorctl update
supervisorctl restart lt-mediamtx lt-voice-service lt-live-gateway lt-test-avatar || true
sleep 3

wait_http() {
  local name="$1" url="$2" header="${3:-}" tries=40
  local code=""
  for _ in $(seq 1 "$tries"); do
    if [ -n "$header" ]; then
      code="$(curl -s -o /dev/null -w '%{http_code}' -H "$header" --max-time 5 "$url" || true)"
    else
      code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$url" || true)"
    fi
    if [ "$code" = "200" ]; then echo "  [ok] $name ($url)"; return 0; fi
    sleep 3
  done
  echo "  [!!] $name ($url) HTTP=$code（等待 $((tries * 3)) 秒仍未就绪）"
  return 1
}
FAILED=0
wait_http "编排网关" "http://127.0.0.1:8020/health" "X-Gateway-Token: $TOKEN" || FAILED=1
wait_http "音色服务" "http://127.0.0.1:8021/health" "X-Gateway-Token: $TOKEN" || FAILED=1
wait_http "数字人进程" "http://127.0.0.1:8010/index.html" || FAILED=1
[ "$FAILED" = "0" ] && echo "==== 部署完成，全部服务在线 ====" || { echo "!! 有服务未就绪，请查看 $LOG_DIR 与 supervisorctl status"; exit 1; }
echo "注意：音色服务首次加载 VoxCPM2 需约 3 分钟，期间 /health 返回 loading=true，随后自动就绪。"
echo "编排网关监听：${LT_GATEWAY_BIND:-127.0.0.1}:8020"
echo "直连方式：云平台将 8020 映射到公网/内网端口后，编排端直接请求 http://<入口域名>:<映射端口> + X-Gateway-Token"
echo "token 文件：$TOKEN_FILE"
