# Basalt Console

一个面向本地 [Basalt](https://github.com/jesdga95/basalt) 推理引擎的轻量控制台：**网页版**（`ui/`，默认 8099）和 **Windows 桌面版**（`desktop/`，打包为 `BasaltConsole.exe`，默认 8100），两者功能一致、共享同一份页面代码。

> 本项目是独立的控制台界面，不属于 Basalt 上游仓库。它只通过 HTTP 调用 Basalt 引擎（默认 `127.0.0.1:8080`）并读写引擎目录下的配置文件（`basalt_config.json` 等），不修改也不包含引擎源码、模型或二进制。

## 功能

- **总览 / 运行状态**：实时速率、并发槽位、显存/内存占用、加载状态、KV 池等。
- **运行参数面板**：
  - 模型包选择、量化徽标识别（NVFP4 / MXFP8 / FP8 / IQ 系列 / STQ 3.00bpw 等）
  - 上下文长度、KV 精度（fp16 / int8 / nvfp4）
  - 并发槽位 `max-running`（1 / 2 / 3 / 4 / 6 / 8）
  - 显存预留 `vram-reserve-mib`、内存预留 `ram-reserve-mib`
  - 视觉编码器、专家常驻、磁盘/内存卸载、投机解码（drafter）等引擎参数
  - **稠密模型高级面板**（面向 Muse-Glimmer 等 dense 模型）：投机解码 `spec`（0/8/16/32）、`drafter`（dflash2 / dmtp / mtp）、多卡 `gpu` / `gpuMode` / `gpuShare`、KV 池 `kvPool`、`prompt-cache`、`conversation-cache-mib`
  - 保存时会保留配置中未被界面托管的字段，不再把 `gpu` 硬写回 `"0"`；非法取值（如 `gpu=abc`、`gpuMode=bogus`）会被拒绝
- **保存并应用 / 重启引擎**：后台静默执行（不弹日志控制台窗口），失败时在页面提示输出末尾。
- **模型列表**：扫描 `models/` 目录，显示构建/量化标签与占用。
- **仪表盘 / 监控页**：打开 Basalt 自带的 Web 页面；会先校验 8080 端口上运行的确实是 Basalt 引擎，并用 `localhost` 源打开以避开浏览器 Service Worker 缓存干扰。
- **一键接入 Codex**：切换 Codex 配置指向本机 Basalt；从界面启动 Codex 时优先用 AppX（`explorer.exe shell:AppsFolder\...`）激活，不闪黑框。
- **DSH 对话**：优先拉起 DeepSeek Harness 桌面版。
- **操作日志**：`ui/console_access.log` 记录 restart / apply / stop / save 等接口的调用时间、来源和调用栈，用于排查引擎被意外重启的问题。
- **链路测试 / 一键修复 / Benchmark** 等工具页。

## 目录结构

```
ui/                 网页版控制台（端口 8099）
  server.py         全部后端逻辑（仅用 Python 标准库）
  web/              前端静态页面（index.html / app.js / app.css / fonts）
  measured.json     模型实测数据（速率/体积缓存，可选）
desktop/            桌面版（端口 8100）
  server.py         与 ui/server.py 相同的代码，仅 ROOT/UI_DIR/UI_PORT 不同
  web/              与 ui/web 相同的页面
  launcher.py       PyInstaller 入口（隐藏控制台窗口启动）
  BasaltConsole.spec PyInstaller 打包配置
```

## 运行环境

- Windows 10/11 x64，Python 3.10+（**只用标准库**，无需 `pip install`）
- 本机已安装 Basalt（引擎 `basalt.exe`、模型目录 `models/`、`.venv` 虚拟环境）

## 使用前需要改的路径

`ui/server.py` 与 `desktop/server.py` 顶部写死了本机路径，请按你的安装位置修改：

```python
ROOT = Path(r"H:\basalt")        # Basalt 安装根目录
UI_DIR = ROOT / "ui"             # desktop/server.py 里是 ROOT / "desktop"
UI_PORT = 8099                   # desktop/server.py 里是 8100
DSH_DIR = Path("H:/dsh")         # 可选：DSH 安装目录，可用环境变量 BASALT_DSH_DIR 覆盖
```

`desktop/launcher.py` 中的日志/配置目录（`H:\basalt\desktop\...`）同理。

## 启动

网页版：

```powershell
cd H:\basalt
pythonw ui\server.py
# 浏览器打开 http://127.0.0.1:8099/
```

桌面版：

```powershell
cd H:\basalt\desktop
python -m PyInstaller --clean --noconfirm BasaltConsole.spec
# 产物：dist\BasaltConsole.exe（启动后监听 8100，入口页面用 Edge 打开）
```

## 说明

- 控制台不会自动重启引擎；只有点击「保存并应用」「重启引擎」或在接口里显式调用 `/api/restart` 才会重启。
- 引擎启动时使用 `.venv\Scripts\basalt-real.exe`（若存在，否则回退 `python.exe`），避免其他进程按 `python` 进程名批量结束进程时误杀引擎。
- 许可证：MIT（见 `LICENSE`）。Basalt 上游同样采用 MIT 许可。
