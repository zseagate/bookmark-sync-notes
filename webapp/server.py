#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Edge / Firefox 书签同步 —— Web 管理界面。

仅绑定 127.0.0.1（本机访问，无鉴权；请勿暴露到局域网/公网）。

用法：
    python3 server.py [端口]          # 默认 8787
    ./start.sh                        # 后台启动并打开页面

接口：
    GET  /            管理页面
    GET  /api/status  只读状态（计数、差异预览、浏览器进程）
    GET  /api/log     最近日志
    POST /api/sync    执行同步（关浏览器 -> 同步 -> 校验 -> 重启浏览器）
"""

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import bookmark_sync as bs  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
EDGE_BOOKMARKS = os.path.expanduser("~/.config/microsoft-edge/Default/Bookmarks")
FF_DIR = os.path.expanduser("~/.config/mozilla/firefox")
CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

BROWSER_PATTERNS = (
    ("Firefox", ("firefox", "firefox-bin", "firefox-esr")),
    ("Edge", ("msedge", "microsoft-edge", "microsoft-edge-stable")),
)

LOG = []          # [(时间, 消息)]
SYNC_LOCK = threading.Lock()
LAST_SYNC = None  # 最近一次同步报告


def log(msg):
    LOG.append((datetime.now().strftime("%H:%M:%S"), msg))
    del LOG[:-200]


def default_config():
    # 长期验证过的活动 profile；installs.ini 会被 Firefox 改写，不作为唯一依据
    return {
        "edge_bookmarks": EDGE_BOOKMARKS,
        "firefox_db": os.path.join(FF_DIR, "lxdk0zca.default-release-1", "places.sqlite"),
        "port": PORT,
    }


def load_config():
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if os.path.exists(cfg.get("firefox_db", "")) and \
               os.path.exists(cfg.get("edge_bookmarks", "")):
                return cfg
        except Exception:
            pass
    cfg = default_config()
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                           encoding="utf-8")


def list_profiles():
    out = []
    for name in sorted(os.listdir(FF_DIR)):
        p = os.path.join(FF_DIR, name, "places.sqlite")
        if os.path.exists(p):
            out.append({"name": name, "db": p})
    return out


CFG = load_config()


def pgrep_any(patterns):
    for pattern in patterns:
        try:
            out = subprocess.run(["pgrep", "-x", pattern],
                                 capture_output=True, text=True).stdout.strip()
        except FileNotFoundError:
            continue
        if out:
            return True
    return False


def close_browsers(timeout=20):
    """关闭 Edge / Firefox，返回 (是否成功, 仍在运行的列表)。"""
    for name, patterns in BROWSER_PATTERNS:
        if pgrep_any(patterns):
            for pattern in patterns:
                subprocess.run(["pkill", "-x", pattern])
    deadline = time.time() + timeout
    while time.time() < deadline:
        left = [name for name, patterns in BROWSER_PATTERNS if pgrep_any(patterns)]
        if not left:
            return True, []
        time.sleep(0.5)
    left = [name for name, patterns in BROWSER_PATTERNS if pgrep_any(patterns)]
    return False, left


def start_browsers():
    for cmd in (["setsid", "nohup", "firefox"],
                ["nohup", "microsoft-edge"]):
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True)
        except FileNotFoundError:
            pass
    time.sleep(3)


def integrity_check(db_path):
    con = sqlite3.connect(db_path)
    try:
        return con.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        con.close()


def do_sync():
    """同步全流程：关浏览器 -> 同步 -> 校验 -> 重启浏览器。"""
    global LAST_SYNC
    steps = []
    ff_db = CFG["firefox_db"]
    edge = CFG["edge_bookmarks"]

    # 1. 关闭浏览器
    ok, left = close_browsers()
    if not ok:
        return {"ok": False, "error": f"浏览器未能完全退出：{', '.join(left)}",
                "steps": steps}
    steps.append("浏览器已关闭")

    # 2. 同步
    rep = bs.run_sync(edge, ff_db)
    steps.append(
        f"同步：Edge {rep['counts']['edge']} 条 / Firefox {rep['counts']['firefox']} 条，"
        f"Edge→Firefox {len(rep['to_ff'])} 条，Firefox→Edge {len(rep['to_edge'])} 条"
    )
    if rep["backup"]:
        steps.append(f"已备份到 {rep['backup']}")

    # 3. 校验（dry-run 应为 0 差异 + 库完整性）
    dry = bs.run_sync(edge, ff_db, dry_run=True)
    dry_diff = len(dry["to_ff"]) + len(dry["to_edge"])
    integ = integrity_check(ff_db)
    steps.append(f"校验：剩余差异 {dry_diff}，integrity_check={integ}")
    if dry_diff or integ != "ok":
        LAST_SYNC = rep
        return {"ok": False, "error": f"校验未通过（差异 {dry_diff} / integrity {integ}）",
                "steps": steps, "report": rep}

    # 4. 重启浏览器
    start_browsers()
    steps.append("浏览器已重启")
    LAST_SYNC = rep
    return {"ok": True, "steps": steps, "report": rep}


def get_status():
    ff_db = CFG["firefox_db"]
    edge = CFG["edge_bookmarks"]
    running = [name for name, patterns in BROWSER_PATTERNS if pgrep_any(patterns)]
    rep = bs.run_sync(edge, ff_db, dry_run=True)
    return {
        "ok": True,
        "edge_path": EDGE_BOOKMARKS,
        "firefox_db": ff_db,
        "counts": rep["counts"],
        "to_ff": [{"title": t, "url": u} for u, t, _, _ in rep["to_ff"]],
        "to_edge": [{"title": t, "url": u} for u, t, _, _ in rep["to_edge"]],
        "skipped": [{"why": w, "url": u} for u, w in rep["skipped"]],
        "browsers_running": running,
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # 静默默认访问日志
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype):
        body = Path(path).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self._file(Path(__file__).parent / "index.html", "text/html; charset=utf-8")
        elif path == "/api/status":
            try:
                self._json(get_status())
            except Exception as e:
                self._json({"ok": False, "error": str(e)}, 500)
        elif path == "/api/log":
            self._json({"log": LOG[-100:]})
        elif path == "/api/config":
            self._json({"ok": True, "config": CFG, "profiles": list_profiles()})
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/config":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length) or b"{}")
            except Exception as e:
                self._json({"ok": False, "error": f"请求体无效：{e}"}, 400)
                return
            db = data.get("firefox_db")
            if db and os.path.exists(db) and os.path.isfile(db):
                CFG["firefox_db"] = db
                save_config(CFG)
                log(f"配置更新：Firefox profile -> {db}")
                self._json({"ok": True, "config": CFG})
            else:
                self._json({"ok": False, "error": f"profile 不存在：{db}"}, 400)
            return
        if path != "/api/sync":
            self._json({"ok": False, "error": "not found"}, 404)
            return
        if not SYNC_LOCK.acquire(blocking=False):
            self._json({"ok": False, "error": "已有同步正在进行，请稍候"}, 409)
            return
        try:
            log("Web 触发同步")
            result = do_sync()
            for step in result.get("steps", []):
                log(step)
            if not result["ok"]:
                log(f"同步失败：{result['error']}")
            self._json(result, 200 if result["ok"] else 500)
        except Exception as e:
            log(f"同步异常：{e}")
            self._json({"ok": False, "error": str(e)}, 500)
        finally:
            SYNC_LOCK.release()


def main():
    log(f"Web 管理界面启动：http://127.0.0.1:{PORT}")
    print(f"Bookmark Sync Web: http://127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
