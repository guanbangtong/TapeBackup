"""Fast checks for the Claude Code PostToolUse hook: ruff + import contracts.

Exit 0 = all passed. Exit 2 = failed; stderr is fed back to Claude so it fixes the code.
Copy to <project>/tools/check_fast.py.
"""
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # 本脚本放在 <项目>/tools/ 下

# 每项：(名称, 命令行工具名, 参数)。新增检查就往这里加一行
CHECKS = [
    ("ruff", "ruff", ["check", "tape_backup", "tests", "tools"]),
    ("import-linter", "lint-imports", []),
]

MAX_LINES = 500  # per program file (tests are not limited)


def long_files() -> list[str]:
    """Program files over MAX_LINES: smaller files keep each change local and easy to read in full."""
    out = []
    for path in sorted((ROOT / "tape_backup").rglob("*.py")):
        n = len(path.read_text(encoding="utf-8").splitlines())
        if n > MAX_LINES:
            out.append(f"{path.relative_to(ROOT)}：{n} 行")
    return out


def find_tool(name: str) -> str | None:
    # hook 运行时 PATH 里可能没有当前环境的 Scripts 目录，所以先在本解释器旁边找
    exe_dir = Path(sys.executable).parent
    search = os.pathsep.join([str(exe_dir), str(exe_dir / "Scripts"), os.environ.get("PATH", "")])
    return shutil.which(name, path=search)


def main() -> int:
    # Windows 默认 GBK 输出，中文报错会变乱码；统一 UTF-8，Agent 才读得懂报错
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8")
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    failed = []
    for label, tool, args in CHECKS:
        exe = find_tool(tool)
        if exe is None:
            # 工具没装不能当作"通过"，否则检查会悄悄失效
            failed.append(f"[{label}] 没有找到 `{tool}`，先在项目环境里安装。")
            continue
        r = subprocess.run([exe, *args], cwd=ROOT, env=env, capture_output=True, check=False,
                           text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            failed.append(f"[{label}] 未通过：\n{r.stdout}{r.stderr}".rstrip())
    too_long = long_files()
    if too_long:
        failed.append(f"[文件行数] 超过 {MAX_LINES} 行，请按功能拆成几个文件：\n" + "\n".join(too_long))
    if failed:
        print("\n\n".join(failed), file=sys.stderr)
        print("\n修根本原因；不要用临时写法、忽略注释或改规则来绕过检查。", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
