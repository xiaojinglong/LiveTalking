#!/bin/bash
# 把 models/ 下的全部强依赖模型打成一个离线模型包，便于上传对象存储 / GitHub Release / 内网文件服务器。
# 用法：bash tools/export_model_bundle.sh [输出目录，默认 /opt/data/lt-model-bundle]
# 产物：
#   <OUT>/wav2lip.pth  <OUT>/s3fd.pth  <OUT>/VoxCPM2/...     （与 models/ 同构，可直接 --bundle-dir）
#   <OUT>/lt-models.tar.part-000 ... + lt-models.tar.sha256  （1.8GB 分卷 tar，适配 Release 2GB 单文件限制）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-/opt/data/lt-model-bundle}"
PY="${LT_PYTHON:-python3}"

mkdir -p "$OUT/VoxCPM2"
cp "$ROOT/models/wav2lip.pth" "$ROOT/models/s3fd.pth" "$OUT/"
cp "$ROOT/models/VoxCPM2/"* "$OUT/VoxCPM2/"

# 用部署/验收同源的 manifest 校验输出目录
"$PY" "$ROOT/tools/fetch_models.py" --check --models-dir "$OUT"

# 生成分卷 tar（模型本身已二进制打包，不再 gzip）
rm -f "$OUT"/lt-models.tar.part-*
tar -C "$OUT" -cf - wav2lip.pth s3fd.pth VoxCPM2 | split -b 1800m -d -a 3 - "$OUT/lt-models.tar.part-"
( cd "$OUT" && sha256sum lt-models.tar.part-* > lt-models.tar.sha256 )

echo "离线模型包已生成：$OUT"
echo "上传：把 $OUT 下的 lt-models.tar.part-* 与 lt-models.tar.sha256 传到对象存储 / GitHub Release"
echo "恢复："
echo "  sha256sum -c lt-models.tar.sha256"
echo "  cat lt-models.tar.part-* | tar -C /some/dir -xf -"
echo "  python tools/fetch_models.py --bundle-dir /some/dir"
