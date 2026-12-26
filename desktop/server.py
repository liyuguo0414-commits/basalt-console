#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Basalt Console - a local control panel for the Basalt engine + Codex.

Standard library only. Serves the page on 127.0.0.1:8100 and talks to:
  - H:\\basalt\\basalt_config.json        (engine: pack, kv, context, vision, idle-unload)
  - H:\\basalt\\codex-settings.json       (console's own copy of the knobs)
  - %USERPROFILE%\\.codex\\config.toml    (codex: provider, model, effort)
  - %USERPROFILE%\\.codex\\model_catalog.json
  - the running engine at http://127.0.0.1:<port>/v1
"""

import json
import os
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import urllib.error
import webbrowser
from datetime import datetime
from pathlib import Path

# 控制台用 pythonw 启动（无控制台），任何 subprocess 都会新建一个黑窗口闪一下。
# 统一带 CREATE_NO_WINDOW，子进程不会再弹控制台。
NO_WINDOW = 0x08000000
ENGINE_PID_FILE = None            # 运行期赋值（UI_DIR / "engine.pid"）
DETACHED = 0x00000008

_ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                   "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
PS_BIN = _ps if os.path.exists(_ps) else "powershell.exe"


def hide_window_kwargs():
    """给 Popen 用的隐藏窗口参数（含 startupinfo，防止子进程自己开控制台）。"""
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0            # SW_HIDE
    return {"startupinfo": si}

from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path(r"H:\basalt")
UI_DIR = ROOT / "desktop"
WEB_DIR = UI_DIR / "web"
SETTINGS_PATH = ROOT / "codex-settings.json"
ENGINE_CFG = ROOT / "basalt_config.json"
MODELS_DIR = ROOT / "models"
BIN_DIR = ROOT / "bin"
CODEX_DIR = Path(os.environ.get("USERPROFILE", "C:/Users/Administrator")) / ".codex"
TOML_PATH = CODEX_DIR / "config.toml"
CATALOG_PATH = CODEX_DIR / "model_catalog.json"
ENV_PATH = CODEX_DIR / ".env"
BACKUP_DIR = UI_DIR / "backups"
ACCESS_LOG = UI_DIR / "console_access.log"     # 访问/操作日志：排查“引擎为何自己掉线”
ENGINE_PID_FILE = UI_DIR / "engine.pid"
BENCH_DIR = ROOT / "bench-results"
UI_PORT = 8100

# DSH（DeepSeek Harness）本机安装位置与 Web 端口；控制台的「DSH 对话」按钮据此拉起并打开它
DSH_DIR = Path(os.environ.get("BASALT_DSH_DIR", "H:/dsh"))
DSH_PORT = 3080
DSH_LOG = DSH_DIR / "web-run.log"
DSH_ENTRY = DSH_DIR / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
DSH_DESKTOP_EXE = (Path(os.environ.get("LOCALAPPDATA", "C:/Users/Administrator/AppData/Local"))
                   / "Programs" / "DeepSeek Harness" / "DeepSeek Harness.exe")
_DSH_LOCK = threading.Lock()

KV_CHOICES = ["int8", "fp16", "nvfp4", "q4_0", "k8v4", "k8v5"]
EFFORT_CHOICES = ["none", "low", "medium", "high", "xhigh", "max"]
CODEX_EFFORTS = ["none", "low", "medium", "high", "xhigh"]
VISION_CHOICES = ["dynamic", "off"]
KV_MIB_PER_1K = 12.8          # measured on this box with int8
GPU_TOTAL_MIB = 16303


# --------------------------------------------------------------------------- util
def now():
    return time.strftime("%H:%M:%S")


_LOG_LOCK = threading.Lock()


def console_log(event, **fields):
    """轻量访问/操作日志：谁在什么时候对引擎做了什么。写 ui/console_access.log（JSON 行）。"""
    try:
        rec = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "event": event}
        rec.update({k: v for k, v in fields.items() if v is not None})
        line = json.dumps(rec, ensure_ascii=False)
        with _LOG_LOCK:
            try:
                if ACCESS_LOG.exists() and ACCESS_LOG.stat().st_size > 2 * 1024 * 1024:
                    shutil.copy2(ACCESS_LOG, ACCESS_LOG.with_name(ACCESS_LOG.name + ".1"))
                    ACCESS_LOG.write_text("", encoding="utf-8")
            except Exception:
                pass
            with open(ACCESS_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass


def _caller(depth=6):
    """当前调用链（函数:行号），用来分辨是哪个接口/任务触发的。"""
    try:
        st = traceback.extract_stack()[:-3]
        return " < ".join("%s:%d" % (f.name, f.lineno) for f in st[-depth:])
    except Exception:
        return ""


def tail_access_log(n=200):
    try:
        lines = ACCESS_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-max(1, min(n, 2000)):]
    except Exception:
        return []


def read_json(path, default=None):
    try:
        raw = Path(path).read_text(encoding="utf-8-sig")
        return json.loads(raw) if raw.strip() else default
    except Exception:
        return default


def write_json(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    Path(path).write_text(text, encoding="utf-8", newline="\n")   # no BOM: codex's serde rejects it


def human_gb(n):
    return round(n / 1e9, 1)


def gpu_free_mib():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=8, creationflags=NO_WINDOW)
        return int(out.stdout.strip().splitlines()[0])
    except Exception:
        return None


def gpu_total_mib():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=8, creationflags=NO_WINDOW)
        return int(out.stdout.strip().splitlines()[0])
    except Exception:
        return None


# --------------------------------------------------------------------------- host stats
try:
    import psutil                        # CPU 占用读数；缺失时退回 None
except Exception:
    psutil = None

_CPU_TEMP = {"at": 0.0, "c": None}       # CPU 温度缓存（WMI 查询较慢，后台 15 秒刷一次）
_TEMP_THREAD = None
_GPU_LOCAL = {"at": 0.0, "v": None}      # 引擎离线时 nvidia-smi 兜底结果
_GPU_THREAD = None

# 最近一次手动加载/卸载的结果，给面板做“有没有真的生效”的凭据
LAST_OP = {"at": None, "action": None, "ok": None, "text": None, "error": None,
           "vram_before": None, "vram_after": None, "loaded": None}


_CPU_PCT = {"pct": None}
_CPU_THREAD = None


def cpu_usage_pct():
    """整机 CPU 占用（0-100）。psutil 的无间隔模式按线程记账，
    HTTP 每个请求都是新线程，会永远读到 0，所以改成后台线程统一采样。"""
    global _CPU_THREAD
    if _CPU_THREAD is None:
        _CPU_THREAD = threading.Thread(target=_cpu_worker, name="cpu-pct", daemon=True)
        _CPU_THREAD.start()
    return _CPU_PCT["pct"]


def _cpu_worker():
    while True:
        if psutil:
            try:
                _CPU_PCT["pct"] = round(psutil.cpu_percent(interval=2), 0)
                continue
            except Exception:
                pass
        time.sleep(2)


def cpu_temp_c():
    """返回缓存里的 CPU 温度；后台线程每 15 秒刷新，不阻塞 HTTP 响应。"""
    global _TEMP_THREAD
    if _TEMP_THREAD is None:
        _TEMP_THREAD = threading.Thread(target=_temp_worker, name="cpu-temp", daemon=True)
        _TEMP_THREAD.start()
    return _CPU_TEMP["c"]


def _temp_worker():
    while True:
        try:
            _sample_cpu_temp()
        except Exception:
            pass
        # 自在星球每秒更新，读它很快；退回 ACPI 时 PowerShell 较慢，间隔拉长
        time.sleep(6 if _CPU_TEMP.get("src") == "igame" else 15)


IGAME_DB = Path(r"C:\Program Files\iGameCenter\DB\DB_iGameCenter.db")


def _igame_cpu_temp():
    """iGame Center（自在星球）每秒把 CPU 温度写进自己的 SQLite，直接取最新一行。
    这是真正的 CPU 封装温度，和 ACPI 热区（主板/环境）不是一回事。"""
    if not IGAME_DB.exists():
        return None
    try:
        con = sqlite3.connect("file:%s?mode=ro" % IGAME_DB.as_posix(), uri=True, timeout=1.5)
        try:
            row = con.execute(
                "select CPUTem, CreateTime from ComputerDataInfo order by CreateTime desc limit 1").fetchone()
        finally:
            con.close()
    except Exception:
        return None
    if not row or row[0] is None:
        return None
    try:
        ts = datetime.strptime(str(row[1])[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None
    # 超过 3 分钟没更新说明自在星球已退出，数据不可信
    if abs((datetime.now() - ts).total_seconds()) > 180:
        return None
    val = float(row[0])
    return val if -20 < val < 130 else None


def _sample_cpu_temp():
    val = _igame_cpu_temp()
    src = "igame" if val is not None else None
    script = (
        "$v=$null;$src='acpi';"
        "try{$s=Get-CimInstance -Namespace root\\LibreHardwareMonitor -ClassName Sensor -ErrorAction Stop |"
        " Where-Object {$_.SensorType -eq 'Temperature' -and $_.Name -match 'CPU Package|Core Max|Package'} |"
        " Sort-Object Value -Descending | Select-Object -First 1;"
        " if($s){$v=[math]::Round($s.Value,1);$src='package'}}catch{};"
        "if(-not $v){try{$v=[math]::Round((((Get-CimInstance -Namespace root\\WMI "
        "-ClassName MSAcpi_ThermalZoneTemperature -ErrorAction Stop).CurrentTemperature) |"
        " Measure-Object -Maximum).Maximum/10-273.15,1)}catch{}};"
        "if($v -ne $null){('{0}|{1}' -f $v,$src)}else{'NA'}"
    )
    try:
        if val is None:
            out = subprocess.run([PS_BIN, "-NoProfile", "-NonInteractive", "-Command", script],
                                 capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW)
            txt = (out.stdout or "").strip().replace("\r", "").replace("\n", "")
            if txt and txt.upper() != "NA":
                num, _, kind = txt.partition("|")
                val = float(num)
                if not (-20 < val < 130):
                    val = None
                src = kind.strip() or None
    except Exception:
        val = None
    if val is not None:
        _CPU_TEMP.update(at=time.time(), c=val, src=src)
    elif time.time() - (_CPU_TEMP.get("at") or 0) > 180:
        # 连续 3 分钟都读不到才认输；偶发失败保留上一次有效值
        _CPU_TEMP.update(at=time.time(), c=None, src=None)
    return _CPU_TEMP.get("c")


def cpu_info():
    return {"pct": cpu_usage_pct(), "temp_c": cpu_temp_c(),
            "temp_src": _CPU_TEMP.get("src"),
            "cores": (psutil.cpu_count(logical=True) if psutil else None),
            "name": (platform.processor() or None)}


def _read_gpu():
    """真正调 nvidia-smi。只在采样线程里跑：pythonw / 打包成 GUI 后，
    HTTP 请求线程里 spawn 子进程可能拿不到输出，会一直返回 None。"""
    try:
        q = "name,memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw"
        out = subprocess.run(["nvidia-smi", "--query-gpu=" + q, "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=8, creationflags=NO_WINDOW)
        parts = [x.strip() for x in (out.stdout or "").strip().splitlines()[0].split(",")]
        return {"name": parts[0], "used_mib": float(parts[1]), "total_mib": float(parts[2]),
                "util_pct": int(float(parts[3])), "temp_c": int(float(parts[4])),
                "power_w": float(parts[5]) if parts[5] not in ("", "[N/A]") else None}
    except Exception:
        return None


def _gpu_worker():
    while True:
        time.sleep(3)
        try:
            v = _read_gpu()
            if v:                       # 偶发失败时保留上一次成功值，别让界面闪成横线
                _GPU_LOCAL.update(at=time.time(), v=v)
        except Exception:
            pass


def local_gpu_stats():
    """引擎离线时的显存/温度/占用；读缓存，不阻塞 HTTP 请求。"""
    global _GPU_THREAD
    if _GPU_THREAD is None:
        _GPU_LOCAL.update(at=time.time(), v=_read_gpu())
        _GPU_THREAD = threading.Thread(target=_gpu_worker, name="gpu-stats", daemon=True)
        _GPU_THREAD.start()
    return _GPU_LOCAL["v"]


def vram_now():
    """取一次显存（卸载前后对比用）；优先实时读，失败则退回采样缓存。"""
    g = _read_gpu() or _GPU_LOCAL.get("v")
    if isinstance(g, dict):
        _GPU_LOCAL.update(at=time.time(), v=g)
        return g.get("used_mib")
    return None


def local_ram():
    total, free = ram_info()
    if total is None:
        return None
    return {"total_gib": total, "used_gib": round(total - free, 1)}


# ---------------------------------------------------------------- codex 会话
CODEX_DIR = Path.home() / ".codex"
_SESS = {"at": 0.0, "v": [], "hidden": 0}
_CTX_CACHE = {"at": 0.0, "port": None, "v": None}   # 引擎当前上下文窗口（会话卡片对照用）


def _ctx_from_rollout(path):
    """一次对话当前的上下文占用：取最后一条 token_count 的 last_token_usage。

    注意不能用 total_token_usage —— 那是整个会话的累计量，会超过窗口（746k / 498k 就是这么来的）。
    """
    used = window = total = 0
    p = Path(path) if path else None
    if not p or not p.exists():
        return used, window, total
    try:
        size = p.stat().st_size
        with open(p, "rb") as f:
            if size > 524288:
                f.seek(size - 262144)
                tail = f.read().decode("utf-8", "ignore")
            else:
                tail = f.read().decode("utf-8", "ignore")
    except Exception:
        return used, window, total
    for line in reversed(tail.splitlines()):
        if '"token_count"' in line:
            try:
                info = (json.loads(line).get("payload") or {}).get("info") or {}
                last = info.get("last_token_usage") or {}
                tot = info.get("total_token_usage") or {}
                if last:
                    used = int(last.get("total_tokens") or 0) or (
                        int(last.get("input_tokens") or 0) + int(last.get("output_tokens") or 0))
                total = int(tot.get("total_tokens") or 0)
                window = int(info.get("model_context_window") or 0)
            except Exception:
                pass
            break
    return used, window, total


def _clean_title(t):
    t = (t or "").strip()
    t = t.replace("\\", "")                     # Codex 会把 markdown 转义成 \#、角色\ 这种
    t = re.sub(r"^[#>*\-\s]+", "", t)
    t = re.sub(r"\s+", " ", t)
    return t[:60]


def _threads_from_state(limit):
    """Codex 桌面端线程表里「未归档的真实会话」，与桌面端会话列表口径一致。

    source='exec' 是命令行一次性调用（含桌面端发起的探针/测试），
    不进 Codex 的会话列表，这里也一律排除，不提供混入通道。
    返回 (会话行, 被排除的 exec 条数)，后者仅用于诊断。
    """
    db = CODEX_DIR / "state_5.sqlite"
    if not db.exists():
        return [], 0
    con = sqlite3.connect("file:%s?mode=ro" % db.as_posix(), uri=True, timeout=2.0)
    try:
        rows = con.execute(
            "select id, rollout_path, title, cwd, updated_at_ms, tokens_used, source, model "
            "from threads where coalesce(archived,0)=0 and coalesce(source,'')!='exec' "
            "order by updated_at_ms desc limit ?", (limit * 2,)).fetchall()
        exec_total = con.execute(
            "select count(*) from threads where coalesce(archived,0)=0 "
            "and coalesce(source,'')='exec'").fetchone()[0]
    finally:
        con.close()
    return rows, exec_total


def engine_context(port):
    """引擎当前真正运行的模型与上下文窗口（10 秒缓存，供会话卡片对照）。

    Codex 会把「创建会话那一刻」的窗口写进 rollout，之后改设置不会回填，
    所以卡片上的窗口可能比引擎现在的小一半——这里给出引擎的实时值做对照。
    """
    now = time.time()
    if now - _CTX_CACHE["at"] < 10 and _CTX_CACHE.get("port") == port:
        return _CTX_CACHE["v"]
    v = None
    try:
        st = http_json("http://127.0.0.1:%d/v1/status" % port, timeout=1.5)
        ctx = st.get("context") or {}
        native = int(ctx.get("native") or ctx.get("max_positions") or 0)
        v = {"model": st.get("model"), "context": native,
             "effective": int(native * 0.95) if native else 0}
    except Exception:
        v = None
    _CTX_CACHE.update(at=now, port=port, v=v)
    return v


def codex_sessions(limit=8, force=False):
    """未归档的 Codex 会话及其上下文占用：正在跑的置顶，其余按更新时间倒序。"""
    now = time.time()
    if not force and now - _SESS["at"] < 6:
        return _SESS["v"]
    try:
        rows, exec_total = _threads_from_state(limit)
    except Exception:
        # 数据库被桌面端锁住时沿用上次结果，别闪成空白，也不退回扫 sessions 目录
        return _SESS["v"]
    out = []
    for tid, rollout, title, cwd, upd_ms, tok, source, model in rows:
        used, window, total = _ctx_from_rollout(rollout)
        if not used and not tok:
            continue                                   # 一次请求都没跑过的空对话，没必要占位
        ts = (upd_ms or 0) / 1000.0
        try:
            mt = Path(rollout).stat().st_mtime if rollout else 0
        except Exception:
            mt = 0
        # 生成过程中 updated_at 未必刷新，rollout 的 mtime 更实时
        active = max(ts, mt)
        out.append({"id": (tid or "")[:8], "title": _clean_title(title) or "(未命名对话)",
                    "cwd": cwd or "", "model": model or "",
                    "used": used, "window": window or 0,
                    "total": total or int(tok or 0),
                    "updated": active, "source": source or "",
                    "live": (now - active) < 150 if active else False})
    out.sort(key=lambda m: (0 if m["live"] else 1, -m["updated"]))
    out = out[:limit]
    _SESS.update(at=now, v=out, hidden=exec_total)
    return out


def port_open(port):
    s = socket.socket()
    s.settimeout(0.35)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def http_json(url, payload=None, timeout=3.0, method=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"),
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


# --------------------------------------------------------------------------- state
_METRICS = {"at": 0.0, "v": None, "port": None}
_UP_CACHE = {"at": 0.0, "v": None}


def probe_live(port, timeout=2.0):
    """引擎 /metrics 的实时生成指标：只有真正在生成时 tok_s 才有值。

    /v1/status 的 last_timings 要等一次请求跑完才刷新，长请求期间数字会一直不动，
    看起来像卡住；这里补上 live.state / tok_s / generated / phase 做实时显示。
    """
    now = time.time()
    if _METRICS["port"] == port and now - _METRICS["at"] < 1.0:
        return _METRICS["v"]
    v = None
    try:
        d = http_json("http://127.0.0.1:%d/metrics" % port, timeout=timeout)
        live = d.get("live") or {}
        reqs = d.get("requests") or []
        last = reqs[0] if reqs else {}
        v = {
            "state": live.get("state"),
            "tok_s": live.get("tok_s"),
            "generated": live.get("generated"),
            "elapsed_s": live.get("elapsed_s"),
            "phase": live.get("phase"),
            "prefill_tok_s": live.get("prefill_tok_s_mean"),
            "last_at": last.get("time"),
            "last_decode_tok_s": last.get("decode_tok_s"),
            "last_prompt_ms": last.get("prompt_ms"),
            "last_output_tokens": last.get("output_tokens"),
        }
    except Exception:
        v = None
    _METRICS.update(at=now, v=v, port=port)
    return v


def load_settings():
    s = read_json(SETTINGS_PATH, {}) or {}
    cfg = read_json(ENGINE_CFG, {}) or {}
    entry = (cfg.get("models") or [{}])[0] if cfg.get("models") else {}
    toml = TOML_PATH.read_text(encoding="utf-8-sig") if TOML_PATH.exists() else ""

    def toml_val(key):
        m = re.search(r"(?m)^\s*" + re.escape(key) + r"\s*=\s*\"([^\"]*)\"", toml)
        return m.group(1) if m else None

    eff = toml_val("model_reasoning_effort") or s.get("effort") or "high"
    eng = cfg.get("engine") if isinstance(cfg.get("engine"), dict) else {}
    out = {
        "pack": Path(entry.get("model", "")).name if entry.get("model") else s.get("pack"),
        "alias": entry.get("alias") or s.get("alias") or "gpt-6.2-sol",
        "context": int(entry.get("max-context") or s.get("context") or 524288),
        "kv": entry.get("kv") or s.get("kv") or "int8",
        "vision": entry.get("vision") or s.get("vision") or "dynamic",
        "idleUnloadSeconds": int(entry.get("idle-unload") or s.get("idleUnloadSeconds") or 0),
        "reasoningBudget": int(entry.get("reasoning-budget-tokens") or s.get("reasoningBudget") or 0),
        "maxRunning": int(entry.get("max-running") or s.get("maxRunning") or 1),
        "effort": eff,
        "port": int((cfg.get("server") or {}).get("port") or s.get("port") or 8080),
        "temperature": entry.get("temperature", s.get("temperature")),
        "topP": entry.get("top-p", s.get("topP")),
        "topK": entry.get("top-k", s.get("topK")),
        "answerRoom": entry.get("answer-room", s.get("answerRoom")),
        "minFreeVram": entry.get("min-free-vram-mib", s.get("minFreeVram")),
        "vramReserve": eng.get("vram-reserve-mib", s.get("vramReserve")),
        "ramReserve": eng.get("ram-reserve-mib", s.get("ramReserve")),
        "lazy": bool((cfg.get("server") or {}).get("lazy", s.get("lazy", False))),
        # 稠密模型 / 通用高级项（写入 models[0]；None = 不写该项，用引擎默认）
        "spec": entry.get("spec", s.get("spec")),
        "drafter": entry.get("drafter", s.get("drafter")),
        "gpu": entry.get("gpu", s.get("gpu")) or "0",
        "gpuMode": entry.get("gpu-mode", s.get("gpuMode")),
        "gpuShare": entry.get("gpu-share", s.get("gpuShare")),
        "kvPool": entry.get("kv-pool", s.get("kvPool")),
        "promptCache": entry.get("prompt-cache", s.get("promptCache")),
        "convCache": entry.get("conversation-cache-mib", s.get("convCache")),
    }
    return out


def ram_info():
    """(总内存 GiB, 可用内存 GiB)，失败返回 (None, None)。"""
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = MEMORYSTATUSEX()
        m.dwLength = ctypes.sizeof(m)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return round(m.ullTotalPhys / 1024 ** 3, 1), round(m.ullAvailPhys / 1024 ** 3, 1)
    except Exception:
        pass
    return None, None


def list_packs(settings, measured):
    out = []
    if not MODELS_DIR.exists():
        return out
    for p in sorted(MODELS_DIR.glob("*.basalt")):
        size = p.stat().st_size
        name = p.name
        up = name.upper()
        # 量化徽标：先认 STQ-xxbpw（Muse-Glimmer 这类稠密 STQ-Trellis 包），
        # 再认 NVFP4/MXFP8 等常规标签，最后退回 IQ4_XS / Q4_K_M 这种 ggml 风格记号。
        quant = "?"
        mb = re.search(r"\d+(?:\.\d+)?\s*BPW", up)
        bpw = mb.group(0).replace(" ", "") if mb else None
        if "STQ" in up:
            quant = ("STQ " + bpw.lower()) if bpw else "STQ"
        else:
            for tag in ("NVFP4", "MXFP8", "FP8", "BF16", "FP16", "EXL3", "QAD"):
                if tag in up:
                    quant = tag
                    break
            else:
                mq = re.search(r"I?Q\d[A-Z0-9_]*|AWQ|GPTQ", up)
                if mq:
                    quant = mq.group(0)
                elif bpw:
                    quant = bpw.lower()
        m = measured.get(name) or {}
        gb = human_gb(size)
        out.append({"file": name, "sizeGb": gb, "quant": quant,
                    "active": name == settings.get("pack")})
    return out


def read_measured():
    return read_json(UI_DIR / "measured.json", {}) or {}


def save_measured(d):
    write_json(UI_DIR / "measured.json", d)


def _proc_start_epoch(pid):
    """Windows: 读进程创建时间，返回 epoch 秒。"""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            c, e, kt, u = (wintypes.FILETIME() for _ in range(4))
            if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e),
                                       ctypes.byref(kt), ctypes.byref(u)):
                return None
            v = (c.dwHighDateTime << 32) | c.dwLowDateTime     # 100ns since 1601-01-01
            return v / 1e7 - 11644473600.0
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def engine_uptime_seconds():
    """引擎进程真实运行秒数。

    /v1/status 的 uptime_s 用的是引擎内部计时基准（重启后仍接着上一个值），
    会显示成几十小时，所以这里改用 Windows 进程创建时间。
    优先 psutil 直读：pythonw 下 tasklist 子进程偶尔拿不到输出，会让这一格变「—」。
    """
    now = time.time()
    if now - _UP_CACHE["at"] < 3:
        return _UP_CACHE["v"]
    starts = []
    if psutil:
        try:
            for proc in psutil.process_iter(["name", "create_time"]):
                if (proc.info.get("name") or "").lower() == "basalt.exe":
                    ct = proc.info.get("create_time")
                    if ct:
                        starts.append(ct)
        except Exception:
            starts = []
    if not starts:
        try:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq basalt.exe", "/FO", "CSV", "/NH"],
                                 capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", creationflags=NO_WINDOW).stdout or ""
            pids = []
            for row in out.splitlines():
                cells = [c.strip('"') for c in row.split('","')]
                if len(cells) >= 2 and cells[1].isdigit():
                    pids.append(int(cells[1]))
            starts = [t for t in (_proc_start_epoch(p) for p in pids) if t]
        except Exception:
            starts = []
    v = int(max(0, now - min(starts))) if starts else None
    _UP_CACHE.update(at=now, v=v)
    return v


def probe_server(port, timeout=1.2):
    base = "http://127.0.0.1:%d/v1" % port
    st = {"online": False, "port": port, "baseUrl": base}
    try:
        status = http_json(base + "/status", timeout=timeout)
        st.update({
            "online": True,
            "loaded": bool(status.get("loaded")),
            "loading": bool(status.get("loading")),
            "asleep": bool(status.get("asleep")),
            "model": status.get("model"),
            "uptimeS": engine_uptime_seconds(),
            "engineUptimeS": status.get("uptime_s"),
            "requests": (status.get("activity") or {}).get("requests"),
            "concurrency": status.get("concurrency"),
            "vision": bool((status.get("vision") or {}).get("enabled")),
            "cacheMaxTokens": status.get("cache_max_tokens"),
            "tokens": status.get("context"),
            "gpu": (status.get("machine") or {}).get("gpu"),
            "ram": (status.get("machine") or {}).get("ram"),
            "timings": status.get("last_timings") or {},
            "swap": status.get("swap"),
        })
    except Exception as e:
        st["error"] = str(e)
        st["online"] = port_open(port)

    # 引擎离线时，显存/内存仍然从本机读，界面上不会变成一片横线
    if not st.get("gpu"):
        st["gpu"] = local_gpu_stats()
    if not st.get("ram"):
        st["ram"] = local_ram()
    st["cpu"] = cpu_info()
    return st


def codex_state():
    toml = TOML_PATH.read_text(encoding="utf-8-sig") if TOML_PATH.exists() else ""
    cat = read_json(CATALOG_PATH, {}) or {}
    entries = [m.get("slug") for m in (cat.get("models") or [])]

    def g(key):
        m = re.search(r"(?m)^\s*" + re.escape(key) + r"\s*=\s*\"([^\"]*)\"", toml)
        return m.group(1) if m else None

    return {"model": g("model"), "provider": g("model_provider"), "effort": g("model_reasoning_effort"),
            "baseUrl": g("base_url"), "catalog": entries, "hasEnv": ENV_PATH.exists()}


def warnings_for(s, srv, cx):
    w = []
    if srv.get("online") and srv.get("model") and s.get("alias") and srv["model"] != s["alias"]:
        w.append("服务端模型名 %s 与 Codex 发送的 %s 不一致 → 每个请求都会 404" % (srv["model"], s["alias"]))
    if cx.get("model") != s.get("alias"):
        w.append("Codex 的 model = %s，与控制台设的 %s 不同" % (cx.get("model"), s.get("alias")))
    if len(cx.get("catalog") or []) != 1:
        w.append("模型目录有 %d 个条目，应只保留 1 个（多条目会选到 404 的名字）" % len(cx.get("catalog") or []))
    elif cx.get("catalog") and cx["catalog"][0] != s.get("alias"):
        w.append("模型目录里的 slug = %s，与 alias %s 不一致" % (cx["catalog"][0], s.get("alias")))
    bp = re.search(r":(\d+)/v1", cx.get("baseUrl") or "")
    if bp and int(bp.group(1)) != int(s.get("port", 8080)):
        w.append("Codex base_url 用 %s，引擎配置是 %s" % (bp.group(1), s.get("port")))
    if not srv.get("online"):
        w.append("引擎没在运行（端口 %s 无响应）" % s.get("port"))
    if s.get("context"):
        kv_gb = int(s["context"]) * KV_MIB_PER_1K / 1024 / 1024
        if kv_gb > 8:
            w.append("上下文 %d 的 KV 预算约 %.1f GB，会挤占专家缓存、生成变慢" % (int(s["context"]), kv_gb))
    return w


def build_state():
    s = load_settings()
    srv = probe_server(s["port"])
    cx = codex_state()
    packs = list_packs(s, read_measured())
    return {"settings": s, "server": srv, "codex": cx, "packs": packs, "lastop": dict(LAST_OP),
            "live": probe_live(s["port"]),
            "warnings": warnings_for(s, srv, cx), "choices": {
                "kv": KV_CHOICES, "effort": EFFORT_CHOICES, "vision": VISION_CHOICES},
            "limits": {"contextMin": 4096, "contextMax": 1048576},
            "gpuTotalMib": GPU_TOTAL_MIB,
            "ui": {"port": UI_PORT, "root": str(ROOT)}}


def _op_text(want_unload, ok, before, after):
    """给面板的一句话凭据：时间 + 成败 + 显存前后变化。"""
    head = "%s %s%s" % (time.strftime("%H:%M:%S"), "卸载" if want_unload else "加载",
                        "成功" if ok else "没生效")
    if before is not None and after is not None:
        return head + (" · 显存 %.1f → %.1f GB" % (before / 1024.0, after / 1024.0))
    return head


# --------------------------------------------------------------------------- write side
def backup_files(tag="save"):
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = BACKUP_DIR / ("%s-%s" % (stamp, tag))
    dst.mkdir(exist_ok=True)
    for p in (ENGINE_CFG, SETTINGS_PATH, TOML_PATH, CATALOG_PATH, ENV_PATH):
        try:
            if p.exists():
                shutil.copy2(p, dst / (p.parent.name + "-" + p.name))
        except Exception:
            pass
    dirs = sorted([d for d in BACKUP_DIR.iterdir() if d.is_dir()], key=lambda d: d.name)
    for old in dirs[:-12]:
        shutil.rmtree(old, ignore_errors=True)
    return str(dst)


def set_toml_global(lines, key, value):
    line = '%s = "%s"' % (key, value)
    for i, cur in enumerate(lines):
        if re.match(r"^\s*\[", cur):
            break
        if re.match(r"^\s*" + re.escape(key) + r"\s*=", cur):
            lines[i] = line
            return lines
    lines.insert(0, line)
    return lines


def apply_codex(s):
    CODEX_DIR.mkdir(parents=True, exist_ok=True)
    raw_lines = TOML_PATH.read_text(encoding="utf-8-sig").splitlines() if TOML_PATH.exists() else []
    lines = []
    for l in raw_lines:
        l = l.rstrip("\r")
        if not l.strip() and (not lines or not lines[-1].strip()):
            continue                      # collapse blank runs (and stray empties at the top)
        lines.append(l)
    while lines and not lines[-1].strip():
        lines.pop()
    first_section = next((i for i, l in enumerate(lines) if l.lstrip().startswith("[")), len(lines))
    lines = [l for i, l in enumerate(lines) if i >= first_section or l.strip()]
    set_toml_global(lines, "model_provider", "basalt")
    set_toml_global(lines, "model", s["alias"])
    set_toml_global(lines, "model_catalog_json", str(CATALOG_PATH).replace("\\", "/"))
    effort = s["effort"] if s["effort"] in CODEX_EFFORTS else "high"
    set_toml_global(lines, "model_reasoning_effort", effort)

    prov = ["[model_providers.basalt]", 'name = "Basalt local"',
            'base_url = "http://127.0.0.1:%d/v1"' % int(s["port"]),
            'wire_api = "responses"', "requires_openai_auth = false", 'env_key = "BASALT_KEY"']
    start = next((i for i, l in enumerate(lines) if l.strip() == "[model_providers.basalt]"), -1)
    if start >= 0:
        end = len(lines)
        for i in range(start + 1, len(lines)):
            if re.match(r"^\s*\[", lines[i]):
                end = i
                break
        lines[start:end] = prov
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(prov)
    TOML_PATH.write_text("\r\n".join(l.rstrip("\r") for l in lines) + "\r\n", encoding="utf-8", newline="")
    env = [l for l in (ENV_PATH.read_text(encoding="utf-8-sig").splitlines() if ENV_PATH.exists() else [])
           if not re.match(r"^\s*BASALT_KEY\s*=", l)]
    env.append("BASALT_KEY=basalt")
    ENV_PATH.write_text("\r\n".join(env) + "\r\n", encoding="utf-8", newline="")

    cat = read_json(CATALOG_PATH, {}) or {}
    tmpl = (cat.get("models") or [None])[0] if cat.get("models") else None
    if tmpl is None:
        tmpl = template_from_codex()
    tmpl["slug"] = s["alias"]
    tmpl["display_name"] = "Basalt local (%s)" % s["alias"]
    tmpl["description"] = "Local Basalt engine, %d context" % int(s["context"])
    tmpl["context_window"] = int(s["context"])
    tmpl["max_context_window"] = int(s["context"])
    tmpl["use_responses_lite"] = False
    tmpl.pop("tool_mode", None)
    tmpl["supports_reasoning_effort_updates"] = True
    tmpl["visibility"] = "list"
    tmpl["supported_in_api"] = True
    levels = [l.get("effort") for l in tmpl.get("supported_reasoning_levels", [])]
    if levels and effort not in levels:
        tmpl["default_reasoning_level"] = levels[0] if levels[0] == "low" else levels[len(levels) // 2]
    elif levels:
        tmpl["default_reasoning_level"] = effort
    write_json(CATALOG_PATH, {"models": [tmpl]})
    return {"appliedEffort": effort}


def template_from_codex():
    cand = list(Path(os.environ.get("ProgramFiles", "C:/Program Files")).glob(
        "WindowsApps/OpenAI.Codex_*/app/resources/codex.exe"))
    for exe in cand:
        try:
            out = subprocess.run([str(exe), "debug", "models"], capture_output=True, text=True,
                                 timeout=60, creationflags=NO_WINDOW)
            models = json.loads(out.stdout).get("models") or []
            for m in models:
                if m.get("slug") == "gpt-5.5":
                    return m
            if models:
                return models[0]
        except Exception:
            continue
    raise RuntimeError("找不到 codex.exe，也没有可用的模型目录模板")


def save_settings(body):
    """body: settings dict from the page. Returns (saved settings, notes)."""
    s = load_settings()
    for k, v in (body or {}).items():
        if k not in s:
            continue
        s[k] = v
    s["alias"] = (s.get("alias") or "gpt-6.2-sol").strip()
    s["context"] = int(s["context"])
    s["port"] = int(s["port"])
    s["idleUnloadSeconds"] = int(s.get("idleUnloadSeconds") or 0)
    s["reasoningBudget"] = int(s.get("reasoningBudget") or 0)
    s["maxRunning"] = int(s.get("maxRunning") or 1)
    if not (1 <= s["maxRunning"] <= 64):
        raise ValueError("并发槽位必须在 1 .. 64 之间")
    for sk, label in (("vramReserve", "VRAM 预留"), ("ramReserve", "RAM 预留")):
        v = s.get(sk)
        if v in (None, ""):
            s[sk] = None
        else:
            try:
                v = int(v)
            except Exception:
                raise ValueError("%s必须是整数 MiB" % label)
            if not (0 <= v <= 262144):
                raise ValueError("%s必须在 0 .. 262144 MiB 之间" % label)
            s[sk] = v

    if not (4096 <= s["context"] <= 1048576):
        raise ValueError("上下文必须在 4096 .. 1048576 之间")
    if not (1024 <= s["port"] <= 65535):
        raise ValueError("端口必须在 1024 .. 65535 之间")
    if s["kv"] not in KV_CHOICES:
        raise ValueError("未知 KV 精度 %s" % s["kv"])
    if s.get("vision") not in VISION_CHOICES:
        raise ValueError("未知 vision 模式")
    if s.get("effort") not in EFFORT_CHOICES:
        raise ValueError("未知思考强度")

    # 稠密模型 / 通用高级项：空 = 不写该项（引擎默认）
    def _opt_int(sk, label, lo, hi):
        v = s.get(sk)
        if v in (None, ""):
            s[sk] = None
            return
        try:
            v = int(str(v).strip())
        except Exception:
            raise ValueError("%s 必须是整数" % label)
        if not (lo <= v <= hi):
            raise ValueError("%s 必须在 %d .. %d 之间" % (label, lo, hi))
        s[sk] = v

    _opt_int("spec", "投机解码 spec", 0, 256)
    _opt_int("promptCache", "提示词缓存 prompt-cache", 0, 1024)
    _opt_int("convCache", "对话缓存 conversation-cache-mib", 0, 1048576)
    drafter = (s.get("drafter") or "").strip() or None
    if drafter is not None and drafter not in ("mtp", "dflash2", "dmtp"):
        raise ValueError("未知草稿器 drafter：%s" % drafter)
    s["drafter"] = drafter
    gpu = str(s.get("gpu") or "0").strip() or "0"
    if not re.match(r"^(all|\d+(,\d+)*)$", gpu):
        raise ValueError("显卡 gpu 只能是 all 或逗号分隔的编号，如 0 或 0,1")
    s["gpu"] = gpu
    gpu_mode = (s.get("gpuMode") or "").strip() or None
    if gpu_mode is not None and gpu_mode not in ("peer", "split", "tensor", "pool"):
        raise ValueError("未知多卡模式 gpu-mode：%s" % gpu_mode)
    s["gpuMode"] = gpu_mode
    gpu_share = str(s.get("gpuShare") or "").strip() or None
    if gpu_share is not None and not re.match(r"^\d+(\.\d+)?(,\d+(\.\d+)?)*$", gpu_share):
        raise ValueError("显卡配比 gpu-share 形如 3,1（每张卡一个正数）")
    s["gpuShare"] = gpu_share
    kv_pool = s.get("kvPool")
    if kv_pool in (None, ""):
        kv_pool = None
    else:
        kv_pool = str(kv_pool).strip()
        low = kv_pool.lower()
        if low in ("on", "true"):
            kv_pool = True
        elif low in ("off", "false"):
            kv_pool = False
        elif low == "full":
            kv_pool = "full"
        elif re.match(r"^\d+$", kv_pool):
            kv_pool = int(kv_pool)
        elif re.match(r"^\d+(\.\d+)?[km]$", low):
            kv_pool = low
        else:
            raise ValueError("KV 池下限 kv-pool 只能是 on / full / 数字或 256k、1M")
    s["kvPool"] = kv_pool
    pack_path = MODELS_DIR / (s.get("pack") or "")
    if not s.get("pack") or not pack_path.exists():
        raise ValueError("模型包不存在：%s" % s.get("pack"))

    stamp = backup_files("save")

    cfg = read_json(ENGINE_CFG, {}) or {}
    cfg["version"] = cfg.get("version", 2)
    # 界面只管理下面这些模型级字段。其余字段（drafter / ple-io / spec 等引擎
    # 调优项由命令行或手工写入）必须在保存时原样保留，否则每次“保存并应用”
    # 都会把调优结果抹掉。界面字段随后覆盖同名键，保证界面改动仍然生效。
    ui_managed = {
        "alias", "model", "gpu", "gpu-mode", "gpu-share", "kv", "max-context", "vision", "idle-unload",
        "reasoning-effort", "reasoning-budget-tokens", "max-running", "spec", "drafter",
        "kv-pool", "prompt-cache", "conversation-cache-mib",
        "temperature", "top-p", "top-k", "answer-room", "min-free-vram-mib",
    }
    old_models = cfg.get("models") or []
    old_entry = old_models[0] if old_models and isinstance(old_models[0], dict) else {}
    entry = {k: v for k, v in old_entry.items() if k not in ui_managed}
    entry.update({
        "alias": s["alias"],
        "model": "models/" + s["pack"],
        "gpu": s["gpu"],
        "kv": s["kv"],
        "max-context": s["context"],
        "vision": s["vision"],
        "idle-unload": s["idleUnloadSeconds"],
    })
    if s["effort"] in EFFORT_CHOICES:
        entry["reasoning-effort"] = s["effort"]
    if s["reasoningBudget"]:
        entry["reasoning-budget-tokens"] = s["reasoningBudget"]
    if s["maxRunning"] > 1:
        entry["max-running"] = s["maxRunning"]
    # 投机解码 / 多卡 / KV 池 / 缓存：None 不写（用引擎默认）
    for key, sk in (("spec", "spec"), ("drafter", "drafter"), ("gpu-mode", "gpuMode"),
                    ("gpu-share", "gpuShare"), ("kv-pool", "kvPool"),
                    ("prompt-cache", "promptCache"), ("conversation-cache-mib", "convCache")):
        v = s.get(sk)
        if v is not None:
            entry[key] = v
    for key, sk in (("temperature", "temperature"), ("top-p", "topP"), ("top-k", "topK"),
                    ("answer-room", "answerRoom"), ("min-free-vram-mib", "minFreeVram")):
        v = s.get(sk)
        if v is not None and v != "":
            entry[key] = v
    cfg["models"] = [entry]
    engine = cfg.get("engine")
    if not isinstance(engine, dict):
        engine = {"resident-experts": True}
    for key, sk in (("vram-reserve-mib", "vramReserve"), ("ram-reserve-mib", "ramReserve")):
        v = s.get(sk)
        if v is None:
            engine.pop(key, None)
        else:
            engine[key] = int(v)
    cfg["engine"] = engine
    srv = cfg.get("server") or {"host": "127.0.0.1"}
    srv["host"] = srv.get("host", "127.0.0.1")
    srv["port"] = s["port"]
    if s.get("lazy"):
        srv["lazy"] = True
    else:
        srv.pop("lazy", None)
    cfg["server"] = srv
    write_json(ENGINE_CFG, cfg)

    write_json(SETTINGS_PATH, s)
    apply_codex(s)

    notes = ["配置已写入（备份 %s）" % Path(stamp).name]
    srv_now = probe_server(s["port"])
    if srv_now.get("online"):
        if srv_now.get("model") != s["alias"]:
            notes.append("注意：正在运行的引擎还是旧名字 %s，需要点“重启引擎”" % srv_now.get("model"))
        if srv_now.get("cacheMaxTokens") and int(srv_now["cacheMaxTokens"]) != s["context"]:
            notes.append("注意：运行中的引擎上下文是 %s，需重启才生效" % srv_now["cacheMaxTokens"])
        if srv_now.get("vision") is False and s["vision"] == "dynamic":
            notes.append("注意：视觉需重启引擎才生效")
    return s, notes


# --------------------------------------------------------------------------- engine control
def listener_pid(port):
    """返回监听该端口的 PID，找不到返回 None。"""
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", creationflags=NO_WINDOW).stdout or ""
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(":%d" % port) and parts[3].upper() == "LISTENING":
                return int(parts[4])
    except Exception:
        pass
    return None


def _kill_tree(pid):
    if not pid:
        return
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                   creationflags=NO_WINDOW)


def kill_engine():
    console_log("kill_engine", caller=_caller(), thread=threading.current_thread().name)
    # 我们自己起的 serve 进程（记了 pid）：带 /T 连子进程一起收
    pid = None
    try:
        if ENGINE_PID_FILE and ENGINE_PID_FILE.exists():
            pid = int(ENGINE_PID_FILE.read_text(encoding="utf-8").strip())
    except Exception:
        pid = None
    _kill_tree(pid)
    # 兜底：用户自己用 start.bat 起的引擎链，以及残留的监听进程
    subprocess.run(["taskkill", "/F", "/IM", "basalt.exe"], capture_output=True,
                   creationflags=NO_WINDOW)
    port = load_settings()["port"]
    _kill_tree(listener_pid(port))
    try:
        if ENGINE_PID_FILE and ENGINE_PID_FILE.exists():
            ENGINE_PID_FILE.unlink()
    except Exception:
        pass
    for _ in range(60):
        if not port_open(port):
            return True
        time.sleep(0.25)
    return not port_open(port)


def spawn_engine():
    log = ROOT / "serve_run.log"
    if log.exists():
        try:
            shutil.copy2(log, ROOT / "serve_run.prev.log")
        except Exception:
            pass
    f = open(log, "wb")
    # 直接跑 venv 里的 serve.server，绕过 basalt.exe 启动器：
    # 启动器会给子进程开一个新的控制台（Windows Terminal 里弹一个窗口），直接起就没有窗口。
    # 用改名后的「真实解释器」副本启动 serve：venv 里的 python.exe 只是重定向器，
    # 它会再拉起一个名为 python.exe 的子进程，照样会被 `Get-Process python | Stop-Process` 杀掉。
    # basalt-real.exe 是基础解释器的副本放在 Scripts 下（同级父目录有 pyvenv.cfg，venv 仍生效），
    # 进程名不是 python，其他工具按名字清 python 进程时不会误杀引擎。
    py = ROOT / ".venv" / "Scripts" / "basalt-real.exe"
    if not py.exists():
        py = ROOT / ".venv" / "Scripts" / "python.exe"
    cmd = [str(py), "-m", "serve.server",
           "--engine-bin", str(BIN_DIR / "basalt.exe"),
           "--config", str(ROOT / "basalt_config.json")]
    flags = NO_WINDOW | 0x00000200         # 隐藏控制台 + 独立进程组
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    console_log("spawn_engine", caller=_caller(), thread=threading.current_thread().name)
    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=f, stderr=subprocess.STDOUT, env=env,
                            creationflags=flags, close_fds=True, **hide_window_kwargs())
    try:
        if ENGINE_PID_FILE:
            ENGINE_PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    except Exception:
        pass
    return log


JOBS = {}
JOBS_LOCK = threading.Lock()


def new_job(kind):
    jid = "%s-%d" % (kind, int(time.time() * 1000) % 100000000)
    with JOBS_LOCK:
        JOBS[jid] = {"id": jid, "kind": kind, "running": True, "lines": [], "started": now(),
                     "code": None, "result": None}
    return jid


def job_line(jid, text):
    with JOBS_LOCK:
        j = JOBS.get(jid)
        if not j:
            return
        for part in str(text).splitlines() or [""]:
            j["lines"].append(part)
        if len(j["lines"]) > 6000:
            del j["lines"][:-4000]


def job_done(jid, code=0, result=None):
    with JOBS_LOCK:
        j = JOBS.get(jid)
        if j:
            j["running"] = False
            j["code"] = code
            j["result"] = result


def job_get(jid):
    with JOBS_LOCK:
        j = JOBS.get(jid)
        if not j:
            return None
        return {"id": j["id"], "kind": j["kind"], "running": j["running"], "lines": list(j["lines"]),
                "code": j["code"], "result": j["result"], "started": j["started"]}


def job_restart(reload_after=True):
    jid = new_job("restart")
    s = load_settings()
    port = s["port"]

    def run():
        try:
            free = gpu_free_mib()
            if free is not None and free < 11000:
                job_line(jid, "提示：当前空闲显存 %d MiB，权重约需 12.3 GB。" % free)
                job_line(jid, "      如果 Strata 正加载着模型，先让它卸载（或关掉），否则这里会 OOM。")
            job_line(jid, "停止 basalt.exe ...")
            kill_engine()
            job_line(jid, "启动引擎（后台，无窗口）...")
            spawn_engine()
            t0 = time.time()
            while time.time() - t0 < 1800:
                time.sleep(2)
                st = probe_server(port, timeout=1.0)
                if st.get("online"):
                    if s.get("lazy") and not st.get("loading"):
                        job_line(jid, "引擎已启动（lazy 模式：不预加载，首条请求时才载入权重）  用时 %.0fs" % (time.time() - t0))
                        job_done(jid, 0, {"model": st.get("model"), "seconds": round(time.time() - t0), "lazy": True})
                        return
                    if st.get("loaded"):
                        gpu = st.get("gpu") or {}
                        secs = time.time() - t0
                        job_line(jid, "已加载 %s  ctx=%s  用时 %.0fs  显存 %s/%s MiB" % (
                            st.get("model"), (st.get("tokens") or {}).get("native"),
                            secs, gpu.get("used_mib"), gpu.get("total_mib")))
                        job_done(jid, 0, {"model": st.get("model"), "seconds": round(secs)})
                        return
                    gpu = st.get("gpu") or {}
                    used = gpu.get("used_mib")
                    job_line(jid, "加载中 ... %.0fs%s" % (
                        time.time() - t0,
                        "，显存已用 %.1f GB" % (used / 1024.0) if used else ""))
            job_line(jid, "超时：1800 秒内没等到 loaded，最近日志：")
            for line in tail_log(14):
                job_line(jid, "  " + line)
            job_done(jid, 1)
        except Exception:
            job_line(jid, traceback.format_exc())
            job_done(jid, 1)

    threading.Thread(target=run, daemon=True).start()
    return jid


def job_repair():
    jid = new_job("repair")
    s = load_settings()

    def run():
        try:
            job_line(jid, "1) 写回引擎与 Codex 配置 ...")
            save_settings(s)
            job_line(jid, "2) 检查引擎 ...")
            st = probe_server(s["port"])
            if not st.get("online"):
                job_line(jid, "   未运行，启动中 ...")
                kill_engine()
                spawn_engine()
                t0 = time.time()
                while time.time() - t0 < 1800:
                    time.sleep(2)
                    st = probe_server(s["port"], timeout=1.0)
                    if st.get("online") and st.get("loaded"):
                        break
            if not st.get("online"):
                job_line(jid, "   失败：引擎起不来，见 serve_run.log")
                job_done(jid, 1)
                return
            job_line(jid, "   在线：model=%s ctx=%s" % (st.get("model"), (st.get("tokens") or {}).get("native")))
            job_line(jid, "3) 一致性核对 ...")
            cx = codex_state()
            problems = warnings_for(load_settings(), st, cx)
            for w in problems:
                job_line(jid, "   - " + w)
            if not problems:
                job_line(jid, "   全部一致")
            job_line(jid, "完成。重启 Codex 桌面端后生效。")
            job_done(jid, 0 if not problems else 2, {"warnings": problems})
        except Exception:
            job_line(jid, traceback.format_exc())
            job_done(jid, 1)

    threading.Thread(target=run, daemon=True).start()
    return jid


def job_bench(mode, depths, extra, autoreload=True):
    jid = new_job("bench")
    s = load_settings()
    port = s["port"]
    pack = MODELS_DIR / (s["pack"] or "")

    def run():
        try:
            if not pack.exists():
                job_line(jid, "模型包不存在：%s" % pack)
                job_done(jid, 1)
                return
            if port_open(port):
                job_line(jid, "先卸载服务的模型，把显存让给 bench ...")
                try:
                    http_json("http://127.0.0.1:%d/v1/unload" % port, {}, timeout=10)
                except Exception as e:
                    job_line(jid, "  卸载失败：%s（继续尝试）" % e)
                for _ in range(30):
                    st = probe_server(port, timeout=0.8)
                    if not st.get("loaded"):
                        break
                    time.sleep(1)
                gpu = (probe_server(port, timeout=1).get("gpu") or {})
                job_line(jid, "  显存已用 %s MiB" % gpu.get("used_mib"))

            cmd = [str(BIN_DIR / "basalt-bench.exe"), "--model", str(pack)]
            if mode == "community":
                cmd.append("--community")
            else:
                cmd += ["-p", depths, "-t", "conv,struct,prose"]
            engine_args = ["--kv", s["kv"], "--max-context", str(s["context"])]
            if extra:
                engine_args += extra.split()
            cmd += ["--"] + engine_args
            job_line(jid, "运行：" + " ".join(cmd))
            job_line(jid, "")
            BENCH_DIR.mkdir(exist_ok=True)
            outfile = BENCH_DIR / ("bench-%s.txt" % time.strftime("%Y%m%d-%H%M%S"))
            proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, bufsize=1,
                                    encoding="utf-8", errors="replace",
                                    creationflags=NO_WINDOW, **hide_window_kwargs())
            buf = []
            for line in proc.stdout:
                job_line(jid, line.rstrip())
                buf.append(line)
            proc.wait()
            outfile.write_text("".join(buf), encoding="utf-8")
            job_line(jid, "")
            job_line(jid, "退出码 %d，结果已存 %s" % (proc.returncode, outfile))
            if autoreload:
                job_line(jid, "重新加载服务模型 ...")
                try:
                    http_json("http://127.0.0.1:%d/v1/load" % port, {}, timeout=600)
                    job_line(jid, "已恢复")
                except Exception as e:
                    job_line(jid, "恢复失败：%s（打开 Codex 时下条请求会自动加载）" % e)
            job_done(jid, proc.returncode, {"file": str(outfile)})
        except Exception:
            job_line(jid, traceback.format_exc())
            job_done(jid, 1)

    threading.Thread(target=run, daemon=True).start()
    return jid


def job_chat_test():
    jid = new_job("test")
    s = load_settings()
    port = s["port"]

    def run():
        try:
            body = {"model": s["alias"], "max_output_tokens": 40,
                    "input": [{"role": "user", "content": [{"type": "input_text", "text": "只回复四个字：链路正常"}]}]}
            t0 = time.time()
            job_line(jid, "POST /v1/responses  model=%s" % s["alias"])
            d = http_json("http://127.0.0.1:%d/v1/responses" % port, body, timeout=180)
            text = "".join(c.get("text", "") for o in d.get("output", []) for c in o.get("content", []))
            u = d.get("usage") or {}
            job_line(jid, "耗时 %.1fs  输入 %s / 输出 %s tokens" % (time.time() - t0, u.get("input_tokens"), u.get("output_tokens")))
            job_line(jid, "回答：" + (text.strip()[:200] or "(空)"))
            job_done(jid, 0 if text.strip() else 2)
        except Exception as e:
            job_line(jid, "失败：%s" % e)
            job_done(jid, 1)

    threading.Thread(target=run, daemon=True).start()
    return jid


# --------------------------------------------------------------------------- http
def tail_log(n=120):
    p = ROOT / "serve_run.log"
    lines = []
    if p.exists():
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            lines = []
    if len(lines) < 5:                       # serve writes into its own log when stdout is buffered
        cand = sorted(Path(os.environ.get("USERPROFILE", ""), ".cache", "basalt").glob("*/engine.log"),
                      key=lambda f: f.stat().st_mtime, reverse=True)
        if cand:
            try:
                lines = cand[0].read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:
                pass
    return lines[-n:]


class Handler(BaseHTTPRequestHandler):
    server_version = "BasaltConsole/1.0"

    def log_message(self, fmt, *args):        # keep stdout quiet
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _body(self):
        n = int(self.headers.get("content-length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)
        try:
            if path.startswith("/api/"):
                return self._api_get(path, qs)
            if path in ("/", "/index.html"):
                return self._file(WEB_DIR / "index.html", "text/html; charset=utf-8")
            target = (WEB_DIR / path.lstrip("/")).resolve()
            if WEB_DIR.resolve() in target.parents and target.exists():
                ext = target.suffix.lower()
                ctype = {".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                         ".svg": "image/svg+xml", ".png": "image/png", ".woff2": "font/woff2"}.get(ext, "application/octet-stream")
                return self._file(target, ctype)
            return self._send(404, {"error": "not found"})
        except BrokenPipeError:
            pass
        except Exception:
            self._send(500, {"error": traceback.format_exc()})

    def _file(self, p, ctype):
        if not Path(p).exists():
            return self._send(404, "missing " + str(p), "text/plain; charset=utf-8")
        self._send(200, Path(p).read_bytes(), ctype)

    def _api_get(self, path, qs):
        if path == "/api/state":
            return self._send(200, build_state())
        if path == "/api/log":
            n = int((qs.get("n") or ["160"])[0])
            return self._send(200, {"lines": tail_log(n)})
        if path == "/api/accesslog":
            n = int((qs.get("n") or ["200"])[0])
            return self._send(200, {"lines": tail_access_log(n)})
        if path == "/api/job":
            j = job_get((qs.get("id") or [""])[0])
            return self._send(200, j or {"error": "no such job"})
        if path == "/api/codex":
            rows = codex_sessions(force=("t" in qs))
            return self._send(200, {"sessions": rows, "hidden": _SESS.get("hidden", 0),
                                    "engine": engine_context(load_settings()["port"])})
        if path == "/api/backups":
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            dirs = sorted([d.name for d in BACKUP_DIR.iterdir() if d.is_dir()], reverse=True)[:12]
            return self._send(200, {"backups": dirs})
        return self._send(404, {"error": "unknown api"})

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        body = self._body()
        if path in ("/api/save", "/api/apply", "/api/restart", "/api/stop", "/api/repair",
                    "/api/bench", "/api/load", "/api/unload", "/api/restore"):
            console_log("api", path=path,
                        client=(self.client_address[0] + ":" + str(self.client_address[1])) if self.client_address else None,
                        ua=(self.headers.get("User-Agent") or "")[:200] or None,
                        ref=(self.headers.get("Referer") or self.headers.get("Origin") or "")[:160] or None,
                        body=json.dumps(body, ensure_ascii=False)[:400] if body else None)
        try:
            if path == "/api/save":
                s, notes = save_settings(body)
                return self._send(200, {"ok": True, "settings": s, "notes": notes})
            if path == "/api/apply":
                s, notes = save_settings(body)
                jid = job_restart()
                return self._send(200, {"ok": True, "job": jid, "settings": s, "notes": notes})
            if path == "/api/restart":
                return self._send(200, {"ok": True, "job": job_restart()})
            if path == "/api/stop":
                port = load_settings()["port"]
                before = vram_now()
                kill_engine()
                stopped = False
                for _ in range(30):
                    if not port_open(port):
                        stopped = True
                        break
                    time.sleep(0.5)
                if stopped:
                    time.sleep(1.5)          # 给驱动一点时间把显存还回去
                after = vram_now()
                LAST_OP.update(at=time.time(), action="stop", ok=stopped,
                               text=_op_text(False, stopped, before, after).replace("加载", "停止引擎"),
                               error=None if stopped else "引擎进程还在，可能需要在任务管理器里结束",
                               vram_before=before, vram_after=after, loaded=False)
                return self._send(200, {"ok": stopped, "vram_before": before, "vram_after": after,
                                        "error": None if stopped else "引擎进程还在"})
            if path == "/api/repair":
                return self._send(200, {"ok": True, "job": job_repair()})
            if path == "/api/bench":
                jid = job_bench(body.get("mode", "quick"), body.get("depths", "16384"),
                                body.get("extra", ""), body.get("reload", True))
                return self._send(200, {"ok": True, "job": jid})
            if path == "/api/test":
                return self._send(200, {"ok": True, "job": job_chat_test()})
            if path in ("/api/load", "/api/unload"):
                port = load_settings()["port"]
                # 注意：不能写 path.endswith("load")，"/api/unload" 也满足它
                want_unload = path == "/api/unload"
                endpoint = "/v1/unload" if want_unload else "/v1/load"
                if not port_open(port):
                    return self._send(200, {"ok": False, "error": "引擎进程没在运行，先点“启动引擎”"})
                vram_before = vram_now()

                def op_fail(msg):
                    LAST_OP.update(at=time.time(), action=("unload" if want_unload else "load"), ok=False,
                                   text=None, error=msg, vram_before=vram_before, vram_after=vram_before,
                                   loaded=None)
                    return self._send(200, {"ok": False, "error": msg,
                                            "vram_before": vram_before, "vram_after": vram_before})

                try:
                    # 引擎刚重启时会回 503 "server is starting"，等一会儿再发
                    for attempt in range(4):
                        try:
                            http_json("http://127.0.0.1:%d%s" % (port, endpoint), {}, timeout=600)
                            break
                        except urllib.error.HTTPError as e:
                            msg = e.read()[:200].decode("utf-8", "replace")
                            if e.code == 503 and "starting" in msg and attempt < 3:
                                time.sleep(4)
                                continue
                            raise urllib.error.HTTPError(e.url, e.code, msg, e.headers, None)
                except urllib.error.HTTPError as e:
                    if e.code == 409:
                        return op_fail("Codex 正在生成，引擎要求等这一轮结束再卸载")
                    return op_fail("引擎回 HTTP %d %s" % (e.code, (e.reason or "").strip()))
                except Exception as e:
                    return op_fail(str(e))
                # 接口回 200 不等于真的成功了，以引擎 /v1/status 的实际状态为准
                want_loaded = not want_unload
                loaded = None
                for _ in range(15):
                    try:
                        st = http_json("http://127.0.0.1:%d/v1/status" % port, None, timeout=5)
                        if isinstance(st, dict) and "loaded" in st:
                            loaded = bool(st.get("loaded"))
                            if loaded == want_loaded:
                                break
                    except Exception:
                        pass
                    time.sleep(0.4)
                if loaded == want_loaded:
                    time.sleep(0.8)          # 等驱动把显存真正还回去，好让面板上的数字是可信的
                vram_after = vram_now()
                if loaded is None:
                    LAST_OP.update(at=time.time(), action=("unload" if want_unload else "load"), ok=False,
                                   text=None, error="引擎没有回应状态查询，结果未知",
                                   vram_before=vram_before, vram_after=vram_after, loaded=None)
                    return self._send(200, {"ok": False, "error": "引擎没有回应状态查询，结果未知"})
                ok = loaded == want_loaded
                err = None
                if not ok:
                    err = ("引擎仍处于加载状态（可能还有请求在跑）" if want_unload
                           else "引擎没有真正加载起来，看日志")
                LAST_OP.update(at=time.time(), action=("unload" if want_unload else "load"), ok=ok,
                               text=_op_text(want_unload, ok, vram_before, vram_after), error=err,
                               vram_before=vram_before, vram_after=vram_after, loaded=loaded)
                out = {"ok": ok, "loaded": loaded,
                       "vram_before": vram_before, "vram_after": vram_after}
                if not ok:
                    out["error"] = err
                    out["busy"] = True
                return self._send(200, out)
            if path == "/api/open":
                what = body.get("what")
                if what == "models":
                    os.startfile(str(MODELS_DIR))
                elif what == "root":
                    os.startfile(str(ROOT))
                elif what == "dashboard":
                    # 8080 可能被别的服务占着（例如 llama.cpp 的 llama-server 自带 Llama Chat 页面），
                    # 所以先确认 /v1/status 是 Basalt 再打开，并带时间戳避免浏览器复显旧页面缓存。
                    port = load_settings()["port"]
                    is_basalt = False
                    try:
                        st = http_json("http://127.0.0.1:%d/v1/status" % port, timeout=1.5)
                        is_basalt = isinstance(st, dict) and st.get("service") == "basalt"
                    except Exception:
                        is_basalt = False
                    if is_basalt:
                        # 用 localhost 而不是 127.0.0.1：此前 llama-server 的 Llama Chat 在
                        # 127.0.0.1:8080 这个源注册了 Service Worker，会劫持该源的所有导航（连 ?t= 也绕不过）。
                        # localhost:8080 是另一个源，不带那个 SW，直接拿到 Basalt 仪表盘。
                        url = "http://localhost:%d/?t=%d" % (port, int(time.time()))
                        webbrowser.open(url)
                        return self._send(200, {"ok": True, "url": url})
                    if port_open(port):
                        return self._send(200, {"ok": False, "error":
                            "端口 %d 被其他程序占用（不是 Basalt 引擎，可能是 llama-server 的 Llama Chat）" % port})
                    return self._send(200, {"ok": False, "error":
                        "Basalt 引擎没在运行，先点「加载模型」或「重启引擎」"})
                elif what == "monitor":
                    port = load_settings()["port"]
                    is_basalt = False
                    try:
                        st = http_json("http://127.0.0.1:%d/v1/status" % port, timeout=1.5)
                        is_basalt = isinstance(st, dict) and st.get("service") == "basalt"
                    except Exception:
                        is_basalt = False
                    if is_basalt:
                        url = "http://localhost:%d/api-monitor?t=%d" % (port, int(time.time()))
                        webbrowser.open(url)
                        return self._send(200, {"ok": True, "url": url})
                    return self._send(200, {"ok": False, "error":
                        "Basalt 引擎没在运行（或端口被其他程序占用），先启动引擎"})
                elif what == "bench":
                    BENCH_DIR.mkdir(exist_ok=True)
                    os.startfile(str(BENCH_DIR))
                elif what == "config":
                    os.startfile(str(ENGINE_CFG))
                elif what == "codex":
                    open_codex()
                elif what == "dsh":
                    ok, url, error = open_dsh()
                    return self._send(200, {"ok": ok, "url": url, "error": error})
                return self._send(200, {"ok": True})
            if path == "/api/restore":
                name = body.get("name", "")
                src = BACKUP_DIR / name
                if not src.is_dir():
                    return self._send(400, {"ok": False, "error": "备份不存在"})
                pairs = {"basalt-basalt_config.json": ENGINE_CFG, "codex-config.toml": TOML_PATH,
                         "codex-model_catalog.json": CATALOG_PATH, "codex-.env": ENV_PATH,
                         "basalt-codex-settings.json": SETTINGS_PATH}
                done = []
                for f in src.iterdir():
                    if f.name in pairs:
                        shutil.copy2(f, pairs[f.name])
                        done.append(f.name)
                return self._send(200, {"ok": True, "restored": done})
            return self._send(404, {"error": "unknown api"})
        except ValueError as e:
            return self._send(400, {"ok": False, "error": str(e)})
        except Exception:
            return self._send(500, {"ok": False, "error": traceback.format_exc()})


def _dsh_url_from_log():
    """DSH Web 每次启动都会生成新的 token，地址只在它的启动日志里；读最后一条。"""
    url = None
    try:
        for m in re.finditer(r"dsh web:\s*(http://\S+)", DSH_LOG.read_text(encoding="utf-8", errors="replace")):
            url = m.group(1)
    except Exception:
        pass
    return url


def open_dsh():
    """优先拉起 DSH 桌面版；没装桌面版则退回到本地 DSH Web。返回 (ok, url, error)。"""
    if DSH_DESKTOP_EXE.exists():
        try:
            # 经 explorer 拉起，脱离控制台服务进程树（Electron 也不会继承可能存在的
            # ELECTRON_RUN_AS_NODE 环境变量）；桌面版单实例，重复点只会聚焦已有窗口。
            subprocess.Popen(["explorer.exe", str(DSH_DESKTOP_EXE)], close_fds=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            return False, None, "启动 DSH 桌面版失败：%s" % e
        return True, "desktop", None
    with _DSH_LOCK:
        if not port_open(DSH_PORT):
            # 控制台进程里还有采样线程在跑子进程；并发 CreateProcess 带 close_fds 曾让
            # DSH 子进程拿到无效的标准句柄、node 无输出直接退出码 5。改走 ShellExecute
            # （os.startfile → dsh-web.lnk → pythonw 守护脚本），由独立的 shell 去拉起，
            # 彻底避开服务线程里的 CreateProcess；守护脚本再拉 node 并守着它。
            launcher = DSH_DIR / "dsh-web.lnk"
            if not DSH_ENTRY.exists() or not launcher.exists():
                return False, None, "没找到 DSH（%s）" % DSH_DIR
            try:
                DSH_LOG.parent.mkdir(parents=True, exist_ok=True)
                DSH_LOG.write_text("", encoding="utf-8")           # 清掉上次运行的旧 token，免得读到
            except Exception:
                pass
            try:
                os.startfile(str(launcher))
            except Exception as e:
                return False, None, "启动 DSH 失败：%s" % e
            deadline = time.time() + 60
            while time.time() < deadline:
                time.sleep(0.4)
                if port_open(DSH_PORT) and _dsh_url_from_log():
                    break
            if not port_open(DSH_PORT):
                try:
                    tail = DSH_LOG.read_text(encoding="utf-8", errors="replace").strip()[-300:]
                except Exception:
                    tail = ""
                return False, None, "DSH 没起来%s，看 %s" % (("：" + tail) if tail else "", DSH_LOG)
        url = _dsh_url_from_log() or ("http://127.0.0.1:%d/" % DSH_PORT)
        webbrowser.open(url)
        return True, url, None


def open_codex():
    """打开 Codex 桌面端（不弹黑色控制台窗口）。

    新版 Codex 是打包应用（OpenAI.Codex_*）：桌面窗口由 app/ChatGPT.exe（GUI）承载，
    而 app/resources/codex.exe 是控制台子系统的 CLI，直接拉起会带出一个黑色控制台窗口。
    所以优先走 AppX 激活（shell:AppsFolder\\<包族名>!App，经 explorer 转交，与从开始菜单
    点开完全一致）；找不到打包应用时再退回旧的 CLI 方式。
    """
    pf = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
    for pkg in sorted(pf.glob("WindowsApps/OpenAI.Codex_*"), reverse=True):
        gui = pkg / "app" / "ChatGPT.exe"
        if not gui.exists():
            continue
        targets = []
        parts = pkg.name.split("__")
        if len(parts) == 2:                       # OpenAI.Codex_<版本>_<架构>__<发布者ID>
            family = parts[0].rsplit("_", 2)[0] + "_" + parts[1]
            targets.append("shell:AppsFolder\\%s!App" % family)
        targets.append(str(gui))
        for arg in targets:
            try:
                subprocess.Popen(["explorer.exe", arg], close_fds=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            except Exception:
                continue
        break
    cand = list(pf.glob("WindowsApps/OpenAI.Codex_*/app/resources/codex.exe"))
    if not cand:
        return False
    subprocess.Popen([str(cand[0]), "app"], creationflags=DETACHED, close_fds=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **hide_window_kwargs())
    return True


_INSTANCE_HANDLES = []


def _claim_instance(port):
    """同一端口只允许一个服务进程。

    Windows 的 SO_REUSEADDR 允许重复绑定同一端口，光靠 bind 抛 OSError 拦不住
    第二次双击，会变成两个进程轮流应答。用命名互斥做真正的单实例闸门。
    """
    try:
        import ctypes
        h = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\BasaltConsole-%d" % port)
        if not h:
            return True
        if ctypes.windll.kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
            return False
        _INSTANCE_HANDLES.append(h)                           # 句柄活到进程退出
        return True
    except Exception:
        return True


def main():
    if "-h" in sys.argv or "--help" in sys.argv:
        print("Basalt Console: python server.py [--no-browser] [--port N]")
        return
    port = UI_PORT
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    url = "http://127.0.0.1:%d/" % port
    if port_open(port) or not _claim_instance(port):
        # 已有实例：只把页面带起来，不动那个进程
        if "--no-browser" not in sys.argv:
            webbrowser.open(url)
        print("Basalt Console already listening on %s" % url)
        return
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        # already running: just bring the page up and leave the old one alone
        if "--no-browser" not in sys.argv:
            webbrowser.open(url)
        print("Basalt Console already listening on %s" % url)
        return
    print("Basalt Console  ->  " + url)
    print("engine: %s   codex: %s" % (ENGINE_CFG, TOML_PATH))
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    # 提前把采样线程拉起来，避免服务刚启动的前几秒 CPU 卡显示「—」
    try:
        cpu_usage_pct()
        cpu_temp_c()
    except Exception:
        pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # pythonw 没有控制台，异常不落盘就等于静默死掉；留一份可查的现场
        try:
            with open(str(ROOT / "ui" / "ui_error.log"), "a", encoding="utf-8") as _f:
                _f.write("\n===== %s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
                _f.write(traceback.format_exc())
        except Exception:
            pass
        raise
