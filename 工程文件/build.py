#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一键打包：生成应用图标 + 用 PyInstaller 打成免安装单文件 exe。

用法：  python build.py
产物：  dist/DraftFlow.exe   （双击即用，无需 Python）
"""

import math
import os
import struct
import subprocess
import sys
import zlib

BASE = os.path.dirname(os.path.abspath(__file__))
ICON = os.path.join(BASE, "icon.ico")
W = H = 256


def make_icon():
    """优先使用工程图标 icon.ico（由 make_icon.py 从 icon.svg 生成）。

    若未执行过 make_icon.py / 缺少 icon.ico，则回退为纯标准库绘制的默认图标。
    """
    if os.path.exists(ICON):
        print("使用工程图标：", ICON)
        return
    buf = bytearray(W * H * 4)  # RGBA，默认全透明

    def put(x, y, c):
        if 0 <= x < W and 0 <= y < H:
            i = (y * W + x) * 4
            buf[i:i + 4] = bytes(c)

    def round_rect(x, y, x0, y0, x1, y1, r):
        if x < x0 or x > x1 or y < y0 or y > y1:
            return False
        cx = min(max(x, x0 + r), x1 - r)
        cy = min(max(y, y0 + r), y1 - r)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r

    def fill(x0, y0, x1, y1, c):
        for yy in range(y0, y1 + 1):
            for xx in range(x0, x1 + 1):
                put(xx, yy, c)

    def brush(cx, cy, rad, c):
        for yy in range(int(cy - rad - 1), int(cy + rad + 2)):
            for xx in range(int(cx - rad - 1), int(cx + rad + 2)):
                if (xx - cx) ** 2 + (yy - cy) ** 2 <= rad * rad:
                    put(xx, yy, c)

    ink = (33, 31, 28, 255)          # 深墨底
    paper = (247, 245, 241, 255)     # 纸白
    faint = (198, 193, 184, 255)     # 细线
    accent = (214, 86, 50, 255)      # 朱橘

    for y in range(H):
        for x in range(W):
            if round_rect(x, y, 8, 8, 248, 248, 48):
                put(x, y, ink)

    # 纸张
    for y in range(H):
        for x in range(W):
            if round_rect(x, y, 70, 48, 186, 208, 13):
                put(x, y, paper)
    # 右上角折角
    for y in range(48, 79):
        for x in range(156, 187):
            if x - 156 > 78 - y:
                put(x, y, ink)
    brush(163, 65, 3, accent)

    # 稿面细线
    fill(92, 92, 164, 97, faint)
    fill(92, 112, 164, 117, faint)
    fill(92, 132, 142, 137, faint)

    # 一笔朱橘笔触
    for i in range(121):
        t = i / 120
        x = 88 + t * 84
        y = 174 - 22 * math.sin(t * math.pi)
        brush(x, y, 5, accent)

    raw = bytearray()
    for y in range(H):
        raw.append(0)  # PNG 每行 filter = none
        raw += buf[y * W * 4:(y + 1) * W * 4]

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))

    png = (b"\x89PNG\r\n\x1a\n" +
           chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0)) +
           chunk(b"IDAT", zlib.compress(bytes(raw), 9)) +
           chunk(b"IEND", b""))
    # ICO 目录：256x256 用 0 表示，32 位 PNG 直接内嵌
    ico = (struct.pack("<HHH", 0, 1, 1) +
           struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22) + png)
    with open(ICON, "wb") as f:
        f.write(ico)
    print("图标已生成：", ICON)


def build():
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "DraftFlow",
        "--icon", ICON,
        "--add-data", ICON + os.pathsep + ".",  # 内嵌图标，供窗口 favicon 使用
        "--distpath", os.path.join(BASE, "dist"),
        "--workpath", os.path.join(BASE, "build"),
        "--specpath", BASE,
        os.path.join(BASE, "app.py"),
    ]
    print("开始打包：", " ".join(cmd))
    subprocess.check_call(cmd, cwd=BASE)
    exe = os.path.join(BASE, "dist", "DraftFlow.exe")
    if os.path.exists(exe):
        print("\n完成：%s (%.1f MB)" % (exe, os.path.getsize(exe) / 1024 / 1024))
    else:
        raise SystemExit("打包失败：未找到 exe")


if __name__ == "__main__":
    make_icon()
    build()
