# 依赖与模型强约束（Deployment Dependencies）

> 目标：**新机器按本文部署一次，就把运行直播、素材生成、声音克隆所需的类库与模型全部装齐并校验**，不会等到某个功能被调用时才发现缺包/缺权重。

## 1. 组成与各文件职责

| 文件 | 作用 |
|---|---|
| `requirements.txt` | 运行时**直接依赖**，全部精确版本；可直接 `pip install -r requirements.txt` |
| `requirements.lock.txt` | 在干净 Python 3.12 环境按 `requirements.txt` 实装后 `pip freeze` 得到的**全量传递依赖快照**（验收脚本按它逐包比对版本） |
| `tools/fetch_models.py` | 下载并 **sha256 强校验**全部模型权重；支持 `--check` 只校验、`--mirror` 对象存储镜像、`--bundle-dir` 离线包 |
| `tools/verify_deps.py` | 一键验收：类库版本 + 关键模块 import + 模型 sha256 + ffmpeg(libx264) + CUDA |
| `tools/export_model_bundle.sh` | 把当前 `models/` 打成离线模型包（目录 + 1.8GB 分卷 tar + sha256），用于上传对象存储 / GitHub Release |
| `deploy_final.sh` | 一键幂等部署：系统包 → Python 依赖 → 模型 → MediaMTX → supervisor 配置 → 验收 → 启动健康检查 |

## 2. 模型清单（全部锁定 sha256）

统一放在项目 `models/` 下（已被 `.gitignore` 忽略，不入代码仓库）：

| 相对路径 | 大小 | sha256 | 来源 |
|---|---|---|---|
| `wav2lip.pth` | 214,670,409 | `b22d7ac86295df667644b17254dc71250c2600b89e20403e90e58812450bc173` | hf-mirror `shibing624/ai-avatar-wav2lip` |
| `s3fd.pth` | 89,843,225 | `619a31681264d3f7f7fc7a16a42cbbe8b23f31a256f75a366e5a1bcd59b33543` | adrianbulat.com（人脸检测） |
| `VoxCPM2/model.safetensors` | 4,580,080,592 | `f7f964cfa9da23653baec6e6f7750719977ad944ed9f95fe52fe3a620506891d` | ModelScope `openbmb/VoxCPM2` |
| `VoxCPM2/audiovae.pth` | 376,951,122 | `94b5d51e107e0507d4acc976cfdadb64edd6fd06d1f751dadbf2fd1594274bf1` | 同上 |
| `VoxCPM2/tokenizer.json` | 3,676,772 | `f8984687e4a92a3503d521396d454b7d68e9fdaab2a0288eb3536c7c1aa4bc20` | 同上 |
| `VoxCPM2/config.json` | 4,336 | `405f0dcd92f7feba6011ed4eac5c8d4f74cba9712f07fd5cfa3063bbdd95402c` | 同上 |
| `VoxCPM2/tokenizer_config.json` | 5,059 | `e78a3ebb48a0b9437efd1823b6b726c823da89e49dd8bcc90c02419d9baa772b` | 同上 |
| `VoxCPM2/special_tokens_map.json` | 1,632 | `068594063e37662c02b21acf42ebb334ef6a74fb810e68a2368f88f08351de76` | 同上 |
| `VoxCPM2/tokenization_voxcpm2.py` | 2,895 | `84489ea32b6ee0cae22ed5480cacb6df85c46624c3119be9a2021c3649a12729` | 同上 |
| `VoxCPM2/README.md` | 7,903 | `feb850b390aa5051b81cbdc73b048361273552f003dd386b4da9c39ec9b6f055` | 同上 |
| `VoxCPM2/.gitattributes` | 2,106 | `5b59e8a0d94eae3f04dbdaa6b9df0dc1840b4803abaf8738db141f4013e1ef34` | 同上 |

- VoxCPM2 锁定 ModelScope `master` 提交 `8d81fcb3ba8f2aeb5a6ea5c219e9eb9d171e0bac`（下载直链带该 revision），并逐文件再校验 sha256；上游更新导致不一致时会明确报 `sha256 mismatch` 而不是静默换模型。
- 人脸检测权重 `s3fd.pth` 已改为**优先读 `models/s3fd.pth`**（环境变量 `LIVE_S3FD_MODEL` 可覆盖），不再依赖 `~/.cache/torch` 或首次运行时联网下载。
- 声音服务 `server/voice_service.py` 默认读 `./models/VoxCPM2`（`LIVE_VOICE_MODEL` 可覆盖），离线可用。

系统级依赖（`deploy_final.sh` 自动处理）：`ffmpeg`（apt 版，含 `libx264`）、MediaMTX `v1.11.3`（sha256 `b2e65c0be00434b13e01feb64e85af4bc65fa3c62d1b9aa2d4139bd28d795cba`）。

## 3. 新机器一键部署

```bash
git clone https://github.com/xiaojinglong/LiveTalking.git /opt/data/LiveTalking
cd /opt/data/LiveTalking
bash deploy_final.sh
```

脚本幂等，可反复执行。它会：装系统包 → 装 `requirements.txt`（其中 `voxcpm` 用 `--no-deps` 安装并补齐其真实依赖，避免拉入运行时不用的 gradio/funasr/datasets）→ 调用 `fetch_models.py` 拉齐并校验模型 → 部署 MediaMTX → 生成 supervisor 配置与 token → 运行 `verify_deps.py` → 重启服务并做 `/health` 检查。

常用环境变量：

| 变量 | 说明 |
|---|---|
| `LT_PYTHON` | 指定 Python；不存在时自动创建 venv `/opt/data/lt-venv` |
| `LT_MODEL_BUNDLE_DIR` | 离线模型包目录（优先于联网） |
| `LT_MODEL_MIRROR` | 自建对象存储/镜像前缀，按 `models/` 同构路径取文件 |
| `LT_CONF_DIR` | supervisor 配置目录（默认 `/etc/supervisor/conf.d`） |
| `LT_NO_RESTART=1` | 只部署+验收，不重启服务 |

只补装依赖或只校验：

```bash
python tools/fetch_models.py              # 只补齐缺失/损坏的模型
python tools/fetch_models.py --check      # 只校验模型
python tools/verify_deps.py               # 全量验收（类库+导入+模型+ffmpeg+GPU）
```

## 4. 模型要不要上传到 Git 仓库？

**当前这几个权重无法直接放进 GitHub 普通仓库**：GitHub 单文件硬限制 100MB（`wav2lip.pth` 205MB、s3fd 86MB、`model.safetensors` 4.6GB 均超），Git LFS 免费配额仅 1GB，而 VoxCPM2 权重约 4.7GB。因此代码仓库只保存**清单 + sha256 + 拉取/校验脚本**，权重按以下任一种方式分发：

1. **对象存储/内网制品库（推荐）**：把 `export_model_bundle.sh` 生成的目录或分卷上传，部署时：
   ```bash
   LT_MODEL_MIRROR=https://oss.example.com/lt-models bash deploy_final.sh
   # 或离线包放到本地目录：
   LT_MODEL_BUNDLE_DIR=/mnt/lt-model-bundle bash deploy_final.sh
   ```
2. **GitHub Release 分卷**：`bash tools/export_model_bundle.sh` 生成 `lt-models.tar.part-000..`（每卷 1.8GB）与 `lt-models.tar.sha256`，作为 Release assets 上传；目标机器下载后：
   ```bash
   sha256sum -c lt-models.tar.sha256
   cat lt-models.tar.part-* | tar -C /mnt/lt-model-bundle -xf -
   python tools/fetch_models.py --bundle-dir /mnt/lt-model-bundle
   ```
3. **不预置任何离线包**：`fetch_models.py` 直接走官方源（ModelScope / hf-mirror / adrianbulat），下载后按上表 sha256 强校验，**校验不通过即失败**，不会带着坏权重启动。

> 想让「git 仓库本身」带走小模型：可把 `wav2lip.pth`、`s3fd.pth`（合计约 300MB）放进 Git LFS（1GB 免费额度内），但 VoxCPM2 仍需走对象存储或 Release，且克隆机需安装 `git-lfs`；一般不如统一放对象存储省事。

## 5. 依赖锁文件如何维护

新增/升级类库时：

```bash
# 在目标 Python 3.12 环境重新生成锁文件
pip install -r requirements.txt
pip freeze > requirements.lock.txt
python tools/fetch_models.py --check && python tools/verify_deps.py
```

- 运行环境必须与 `requirements.lock.txt` 一致，否则 `verify_deps.py` 报「版本不一致」。
- `torch` 使用 PyPI 的 `2.8.0`（Linux wheel 即 CUDA 12.8 构建）；若环境里是 `2.8.0+cu128` 本地版本号，验收脚本按等价处理。
- 只增不减：下线功能时才从清单移除，避免别的代码还在 import 却没人发现。

## 6. 常见缺项与修复

| 现象 | 原因 | 修复 |
|---|---|---|
| `verify_deps.py` 报 `缺失类库` | 环境未按 `requirements.txt` 安装 | `pip install -r requirements.txt` + `pip install --no-deps voxcpm==2.0.3`，或直接重跑 `deploy_final.sh` |
| 报 `模型权重问题` | 未下载或被替换 | `python tools/fetch_models.py`（会按 sha256 拒绝坏文件并重下） |
| 素材生成时报 `s3fd.pth not found` | 缺少人脸检测权重 | `python tools/fetch_models.py --only s3fd` |
| 声音服务 `/health` 的 `load_error` 非空 | VoxCPM2 权重缺失/不完整 | `python tools/fetch_models.py --only voxcpm2 --check` 后补齐 |
| `torch.cuda.is_available()=False` | 驱动/CUDA 与 torch 不匹配 | 确认镜像为 PyTorch 2.8 + CUDA 12.8 |
| `transformers`/`voxcpm` 报 `Unable to compare versions for packaging>=20.0: found=None` | 旧环境覆盖安装后 `packaging` 的 `.dist-info` 残缺 | `pip install --no-deps --force-reinstall packaging==26.4` |
