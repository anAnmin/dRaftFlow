#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键打包「带步骤指引的安装程序」。

会把 dist/DraftFlow.exe、icon.png、icon.ico 内嵌进安装器，
产物：setup_dist/DraftFlowSetup.exe（交付时重命名为「DraftFlow 安装程序.exe」）。

用法：python build_setup.py
"""
from __future__ import annotations

import os
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
ICON = os.path.join(BASE, "icon.ico")
ICON_PNG = os.path.join(BASE, "icon.png")
PAYLOAD = os.path.join(BASE, "dist", "DraftFlow.exe")


def main():
    for p in (ICON, ICON_PNG, PAYLOAD):
        if not os.path.isfile(p):
            raise SystemExit("缺少文件：%s\n请先运行 python make_icon.py 与 python build.py" % p)
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "DraftFlowSetup",
        "--icon", ICON,
        "--add-data", PAYLOAD + os.pathsep + ".",
        "--add-data", ICON_PNG + os.pathsep + ".",
        "--add-data", ICON + os.pathsep + ".",
        "--distpath", os.path.join(BASE, "setup_dist"),
        "--workpath", os.path.join(BASE, "build_setup"),
        "--specpath", BASE,
        os.path.join(BASE, "installer.py"),
    ]
    print("开始打包安装程序：", " ".join(cmd))
    subprocess.check_call(cmd, cwd=BASE)
    exe = os.path.join(BASE, "setup_dist", "DraftFlowSetup.exe")
    if not os.path.isfile(exe):
        raise SystemExit("打包失败：未找到 %s" % exe)
    print("\n完成：%s (%.1f MB)" % (exe, os.path.getsize(exe) / 1024 / 1024))


if __name__ == "__main__":
    main()
