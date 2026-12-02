# TapeBackup

实验室把 NAS 上每个人的数据备份到 LTFS 磁带的桌面软件（Windows，PySide6）：备份、查询、取回、统计，备份后可删除 NAS 源数据。在磁带机电脑上以单个 exe 运行。

## 规模

- 备份记录最多约 2000 条；记录页刷新 1 秒内，查询页（最多显示 2000 条）和统计页 0.5 秒内。
- 单人可达几十万个文件，raw 文件单个约 8 GB；一次取回不超过 1 TB（所以不做取回的断点续跑）。
- NAS 顶层约 60 个文件夹。

## 运行与检查

- 环境：`.venv`（没有就运行 `build.ps1`，会自动重建）
- 运行：`.venv\Scripts\python.exe run.py`
- 快速检查（hook 每次改完自动跑）：`.venv\Scripts\python.exe tools\check_fast.py`
- 全部测试（含真实窗口的界面速度检查，会弹出窗口）：`.venv\Scripts\python.exe -m pytest -q`
- 打包：`powershell -ExecutionPolicy Bypass -File build.ps1`，产物 `dist\TapeBackup.exe`

## 结构

- 核心模块不许引用界面模块，规则在 `pyproject.toml` 的 import-linter 里。
- 会删除用户数据的规则只在 `source_cleanup.py`；所有删除都经过 `plan_deletion()`。
- 表格自动列宽只能用 `ui_style.auto_width()`，填表放进 `ui_style.bulk_update()`（ruff 禁用了直接用 `ResizeToContents`）。

## 只能靠判断的要求

- 界面只放控件、简短字段名和数据；不写规则说明、内部做法和操作提示。
- 会删除或覆盖数据的改动：先写测试（含故意改坏后测试必须失败），再请另一个模型只按需求写测试。

## 尚未验证

- 真实磁带读写、真实 NAS 上的备份和删除，只能在磁带机电脑上验证。
- 隐私文件夹 `<名字>_1` 的跳过、"只删 raw"的删除范围：还没在磁带机电脑上用真实数据跑过。
