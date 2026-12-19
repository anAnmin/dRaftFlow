#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 icon.png（1024x1024）与 icon.ico（多尺寸 Windows 图标）。

清晰度策略（v3，按用户提供的「应用图标交付」素材重做）：
  1. 源图用素材里分辨率最高的 豹猫图标_1024.png。目录里的 120/180/256/512
     是同一张插画的等比导出（像素与 icon.svg 内嵌位图完全一致），
     单纯换小尺寸源不会更清晰；960.png 是圆角成品卡片，但主体有效像素更低。
  2. 主图升到 1024，图案从 1024 源一次缩放，避免「1024 → 512 → ICO 各尺寸」
     的多代重采样损失。
  3. 白色圆角卡片 + 内缘淡描边 + 极轻投影，让白色图标在浅色背景上也有
     明确边界（之前图案直接贴边、边缘发虚，是「不清晰」的主要观感来源）。
  4. ICO 每个尺寸单独渲染，小尺寸做自适应锐化 / 对比增强，再以 PNG 帧
     手工封装成 ICO；不再交给 Pillow 从一张 512 图统一缩放。

依赖：Pillow（python -m pip install pillow）
用法：python make_icon.py
产物：icon.png、icon.ico（build.py / build_setup.py 直接使用）
"""
from __future__ import annotations

import base64
import io
import re
import struct
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

BASE = Path(__file__).resolve().parent
ASSETS = BASE / "图标素材"
SOURCE = ASSETS / "豹猫图标_1024.png"
SVG = BASE / "icon.svg"
PNG = BASE / "icon.png"
ICO = BASE / "icon.ico"

SIZE = 1024                 # 主图尺寸
MARGIN = 26                 # 透明外沿，留给投影
CARD = SIZE - 2 * MARGIN    # 白卡片边长
RADIUS = int(CARD * 0.20)   # 圆角
ART_SCALE = 0.96            # 图案（含呼吸白边）占卡片比例
BREATH_RATIO = 0.035
WHITE_THRESHOLD = 238
CARD_BG = (255, 253, 255, 255)   # 与源插画的白底一致，拼接无接缝
EDGE = (226, 222, 216, 190)      # 极淡内缘描边
ICO_SIZES = [16, 24, 32, 48, 64, 128, 256]


def source_bitmap():
    """优先用素材目录里的 1024 高清 PNG；缺失时回退到 icon.svg 内嵌位图。"""
    if SOURCE.is_file():
        return Image.open(SOURCE).convert("RGBA")
    if SVG.is_file():
        m = re.search(r"data:image/png;base64,([A-Za-z0-9+/=]+)",
                      SVG.read_text(encoding="utf-8"))
        if m:
            return Image.open(io.BytesIO(base64.b64decode(m.group(1)))).convert("RGBA")
    raise RuntimeError("找不到图标源图：请把 豹猫图标_1024.png 放进 图标素材/，或保留 icon.svg")


def content_box(img):
    """非白内容包围盒，用于去掉源图四周约 18% 的白边。"""
    gray = img.convert("RGB").convert("L")
    box = gray.point(lambda p: 255 if p < WHITE_THRESHOLD else 0).getbbox()
    if not box:
        raise RuntimeError("插画内容为空")
    return box


def square_crop(img, box):
    """以内容中心裁正方形，留少量呼吸；越界时用同色白底补齐，不裁掉耳朵。"""
    x0, y0, x1, y1 = box
    side = max(x1 - x0, y1 - y0) * (1 + BREATH_RATIO * 2)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    left, top = cx - side / 2, cy - side / 2
    right, bottom = left + side, top + side
    if left < 0 or top < 0 or right > img.width or bottom > img.height:
        padded = Image.new("RGBA", (int(side), int(side)), CARD_BG)
        padded.paste(img, (int(-left), int(-top)))
        return padded
    return img.crop((int(left), int(top), int(right), int(bottom)))


def build_icon():
    src = source_bitmap()
    box = content_box(src)
    art = square_crop(src, box)
    art_px = int(CARD * ART_SCALE)
    art = art.resize((art_px, art_px), Image.LANCZOS)

    # 圆角卡片：白底 + 图案 + 内缘描边
    card = Image.new("RGBA", (SIZE, SIZE), CARD_BG)
    off = (SIZE - art_px) // 2
    card.paste(art, (off, off))
    ImageDraw.Draw(card).rounded_rectangle(
        (MARGIN + 1, MARGIN + 1, SIZE - MARGIN - 2, SIZE - MARGIN - 2),
        radius=RADIUS - 1, outline=EDGE, width=2)

    mask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (MARGIN, MARGIN, SIZE - MARGIN - 1, SIZE - MARGIN - 1),
        radius=RADIUS, fill=255)
    card.putalpha(mask)

    # 极轻投影：只在卡片下缘透出一点，帮助白色图标从浅色背景里分离
    shadow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (MARGIN, MARGIN + 10, SIZE - MARGIN, SIZE - MARGIN + 10),
        radius=RADIUS, fill=(40, 36, 30, 34))
    shadow = shadow.filter(ImageFilter.GaussianBlur(18))

    canvas = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    canvas.alpha_composite(shadow)
    canvas.alpha_composite(card)

    w, h = box[2] - box[0], box[3] - box[1]
    ratio = (max(w, h) / (max(w, h) * (1 + BREATH_RATIO * 2)) *
             art_px / SIZE * 100)
    print("源图 %s，内容边界 %s，图案占整张图标约 %.1f%%" %
          (str(src.size), str(box), ratio))
    return canvas


def render_frame(base, size):
    """每个尺寸单独从 1024 主图重采样，并按尺寸自适应锐化。"""
    im = base.resize((size, size), Image.LANCZOS)
    alpha = im.getchannel("A")
    rgb = im.convert("RGB")
    if size <= 32:
        rgb = rgb.filter(ImageFilter.UnsharpMask(radius=0.55, percent=115, threshold=2))
        rgb = ImageEnhance.Contrast(rgb).enhance(1.06)
    elif size <= 64:
        rgb = rgb.filter(ImageFilter.UnsharpMask(radius=0.7, percent=80, threshold=2))
    elif size <= 128:
        rgb = rgb.filter(ImageFilter.UnsharpMask(radius=0.9, percent=45, threshold=3))
    else:
        rgb = rgb.filter(ImageFilter.UnsharpMask(radius=1.0, percent=25, threshold=3))
    out = rgb.convert("RGBA")
    out.putalpha(alpha)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return out, buf.getvalue()


def write_ico(path, frames):
    """手工封装 ICO：每帧独立 PNG（Vista+ 原生支持，保留完整 alpha）。"""
    n = len(frames)
    out = bytearray(struct.pack("<HHH", 0, 1, n))
    offset = 6 + 16 * n
    for size, data in frames:
        b = 0 if size >= 256 else size
        out += struct.pack("<BBBBHHII", b, b, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    for _, data in frames:
        out += data
    Path(path).write_bytes(bytes(out))


def main():
    img = build_icon()
    img.save(PNG)
    frames = []
    for size in ICO_SIZES:
        _, data = render_frame(img, size)
        frames.append((size, data))
        print("  ICO %3d px  %6d bytes" % (size, len(data)))
    write_ico(ICO, frames)
    print("已生成：%s（%d×%d）、%s（%d 帧，%s）" %
          (PNG.name, img.width, img.height, ICO.name, len(frames),
           ", ".join(str(s) for s in ICO_SIZES)))


if __name__ == "__main__":
    main()
