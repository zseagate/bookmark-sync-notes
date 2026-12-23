#!/bin/sh
# 启动书签同步 Web 管理界面（后台运行）并打开页面。
DIR="$(cd "$(dirname "$0")" && pwd)"
nohup python3 "$DIR/server.py" >> "$DIR/server.log" 2>&1 &
sleep 1
xdg-open "http://127.0.0.1:8787" >/dev/null 2>&1 || true
