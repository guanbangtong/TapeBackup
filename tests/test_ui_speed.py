"""界面速度：在单独的进程里用真实窗口计时（tools/ui_speed_check.py）。

不能在本进程里测：别的测试文件把 QT_QPA_PLATFORM 设成了 offscreen，离屏模式不排版，测不出慢。
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_table_pages_are_fast_in_a_real_window():
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "ui_speed_check.py")], env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=300, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
