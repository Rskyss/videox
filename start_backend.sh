#!/bin/bash
# 生产环境启动。密钥/代理等服务器专属配置放在同目录 .env 文件（不进仓库），启动时自动注入。
cd "$(dirname "$0")"
source venv/bin/activate
export FLASK_ENV=production
if [ -f .env ]; then
    set -a
    source .env
    set +a
fi
# 官网入口走 5001，不能被本机端口或 .env 误改掉
export PORT=5001

# 启动时静默升级解析组件，避免 TikTok 等站点改版后长期失效。
# 失败不阻断启动（沿用现有版本）。
python3 -m pip install -q -U 'yt-dlp>=2026.08.19' >/tmp/videox-ytdlp-update.log 2>&1 || true

python3 app.py
