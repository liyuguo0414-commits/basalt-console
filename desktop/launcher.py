# -*- coding: utf-8 -*-
"""Basalt Console Desktop — exe 启动器。

同进程内跑 HTTP 服务 (127.0.0.1:8100)，再开一个无地址栏的独立窗口。
窗口关闭即退出。不弹黑窗口，不改动现有 8099 控制台的任何文件。
打包后 server.py 与 web/ 由 PyInstaller 带进 _MEIPASS，exe 自包含。
"""

import os
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

PORT = 8100
EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
NO_WINDOW = 0x08000000


def base_dir():
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parent


def log_error(exc_text):
    # exe 是 GUI 子系统，没有控制台；异常必须落盘才可查
    try:
        p = Path(r"H:\basalt\desktop\launcher_error.log")
        with open(p, "a", encoding="utf-8") as f:
            f.write("\n===== %s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
            f.write(exc_text)
    except Exception:
        pass


def port_open(port):
    s = socket.socket()
    s.settimeout(0.35)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def normalize_env():
    """PyInstaller 的 bootloader 会改 PATH；把 System32 前置，
    否则 server.py 里的 nvidia-smi / powershell 子进程可能找不到。"""
    sysdir = os.environ.get("SystemRoot", r"C:\Windows")
    need = [os.path.join(sysdir, "System32"),
            os.path.join(sysdir, "System32", "WindowsPowerShell", "v1.0"),
            sysdir]
    path = os.environ.get("PATH", "")
    os.environ["PATH"] = os.pathsep.join(need + [p for p in path.split(os.pathsep) if p and p not in need])


def start_backend(base):
    """把 server.py 当模块加载，只起 HTTP 服务，不调用它的 main()。"""
    normalize_env()
    sys.path.insert(0, str(base))
    import server
    server.WEB_DIR = base / "web"          # 指向打包进来的 web/
    if port_open(PORT):
        return None                        # 8100 已有实例在跑，直接复用
    from http.server import ThreadingHTTPServer
    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
    threading.Thread(target=httpd.serve_forever, name="console-http", daemon=True).start()
    try:
        server.cpu_usage_pct()             # 预热采样线程，避免前几秒 CPU 卡是「—」
        server.cpu_temp_c()
        # 自检：确认打包环境里子进程调用可用（无控制台，只能落盘看）
        import json as _json
        with open(r"H:\basalt\desktop\launcher_diag.log", "a", encoding="utf-8") as _f:
            _f.write("%s gpu=%s igame=%s\n" % (
                time.strftime("%H:%M:%S"), _json.dumps(server.local_gpu_stats()),
                server._igame_cpu_temp()))
    except Exception:
        log_error("自检失败:\n" + traceback.format_exc())
    for _ in range(30):
        if port_open(PORT):
            break
        time.sleep(0.15)
    return httpd


def open_window():
    edge = next((p for p in EDGE_CANDIDATES if Path(p).exists()), None)
    url = "http://127.0.0.1:%d/" % PORT
    if not edge:
        import webbrowser
        webbrowser.open(url)
        return None
    profile = Path(r"H:\basalt\desktop\edge-profile")
    args = [edge, "--app=" + url,
            "--user-data-dir=" + str(profile),
            "--window-size=1440,940", "--window-position=120,80",
            "--no-first-run", "--no-default-browser-check",
            "--disable-features=msEdgeSplitScreen,msWebOOUI,msPdfOOUI"]
    # 独立 user-data-dir 保证是独立进程，Popen.wait() 才能正确代表「窗口关了」
    return subprocess.Popen(args)


def main():
    base = base_dir()
    start_backend(base)
    p = open_window()
    if p is None:
        # 没有 Edge 时退化为普通浏览器，保持进程存活一段时间
        time.sleep(8)
        return
    p.wait()                               # 窗口关掉就结束本进程，服务随之退出


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log_error(traceback.format_exc())
