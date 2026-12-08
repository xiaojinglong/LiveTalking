#!/bin/bash
# ============================================================
# 云服务器仓库接管脚本
# 作用：把 /opt/data/LiveTalking 原地接入你自己的 fork，不删除任何文件
# 用法：在云机器执行   bash cloud_repo_setup.sh
# 特点：幂等；先备份；不 add -A；不自动 push（push 需要 PAT，单独给命令）
# ============================================================
set -e

LT=/opt/data/LiveTalking
FORK=https://github.com/xiaojinglong/LiveTalking.git
UPSTREAM=https://github.com/lipku/LiveTalking.git
BK=/opt/data/backup_before_git_$(date +%Y%m%d_%H%M%S)

echo "==== [1/6] 备份云端独有成果（只复制，不删除）===="
mkdir -p "$BK"
[ -f "$LT/proxy.py" ]              && cp -a "$LT/proxy.py" "$BK/"
[ -f "$LT/server/rtc_manager.py" ] && cp -a "$LT/server/rtc_manager.py" "$BK/rtc_manager.py"
[ -f /opt/data/start_live.sh ]     && cp -a /opt/data/start_live.sh "$BK/"
[ -f /opt/data/stream/mediamtx.yml ] && cp -a /opt/data/stream/mediamtx.yml "$BK/"
[ -d "$LT/.git" ]                  && cp -a "$LT/.git" "$BK/git-metadata" 2>/dev/null || true
echo "备份目录：$BK"
ls -1 "$BK"

echo "==== [2/6] 检查 GitHub 连通性（含常见代理端口探测）===="
probe() { timeout 15 git "$@" ls-remote "$FORK" HEAD >/dev/null 2>&1; }
if probe; then
  echo "直连 GitHub 正常"
else
  echo "直连失败，探测本机代理端口..."
  OK=0
  for p in 7890 7897 10809 1080 20171; do
    if probe -c http.proxy=http://127.0.0.1:$p; then
      git config --global http.proxy  http://127.0.0.1:$p
      git config --global https.proxy http://127.0.0.1:$p
      echo "已启用代理 127.0.0.1:$p"; OK=1; break
    fi
  done
  if [ "$OK" != 1 ]; then
    echo "!! GitHub 不可达。请先配置代理后重跑本脚本，例如："
    echo "   git config --global http.proxy http://127.0.0.1:7890"
    echo "   git config --global https.proxy http://127.0.0.1:7890"
    exit 1
  fi
fi

echo "==== [3/6] 原地初始化 / 切换 remote（不删文件）===="
cd "$LT"
[ -d .git ] || git init -q
git symbolic-ref HEAD refs/heads/main
git remote remove origin   2>/dev/null || true
git remote add  origin   "$FORK"
git remote remove upstream 2>/dev/null || true
git remote add  upstream "$UPSTREAM"

echo "==== [4/6] 拉取基线，只对齐索引，工作区文件全部原样保留 ===="
git fetch -q origin main
git reset --mixed -q FETCH_HEAD
git branch --set-upstream-to=origin/main main 2>/dev/null || true

echo "==== [5/6] 精确收编云端独有文件（绝不 add -A）===="
# 这些是本地仓库没有、云端跑通链路必需的运行时文件，收进仓库便于以后同步
[ -f /opt/data/start_live.sh ] && cp -a /opt/data/start_live.sh "$LT/start_live.sh"
[ -f /opt/data/stream/mediamtx.yml ] && { mkdir -p "$LT/deploy"; cp -a /opt/data/stream/mediamtx.yml "$LT/deploy/mediamtx.yml"; }

git add -- .gitignore server/rtc_manager.py 2>/dev/null || true
for f in proxy.py start_live.sh deploy/mediamtx.yml; do
  [ -f "$f" ] && git add -- "$f"
done

if ! git diff --cached --quiet; then
  git -c user.name="chenxiongde" -c user.email="791652232@qq.com" \
    commit -q -m "chore: 云端运行时文件收编（proxy/启动脚本/mediamtx配置）"
  echo "已生成本地提交：$(git log --oneline -1)"
else
  echo "无新增改动，跳过提交"
fi

echo "==== [6/6] 状态核验 ===="
echo "--- remote ---";        git remote -v
echo "--- HEAD ---";          git log --oneline -3
echo "--- 工作区状态(前30) ---"; git status -sb | head -30
echo "--- 模型/形象仍在磁盘 ---";
ls -lh models/wav2lip.pth 2>/dev/null || echo "  (models 路径请按实际确认)"
echo ""
echo "接入完成。后续同步：本地改完 push 后，云机器执行 git pull 即可。"
echo "云端若要 push：需配置 GitHub PAT，命令见 FINAL_DEPLOY_RUNBOOK.md 附节。"
