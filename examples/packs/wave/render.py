# -*- coding: utf-8 -*-
"""wave —— 示例模板包：一行字随进度做波浪起伏。

模板包的约定：
    render(img, sc, p, ctx) -> img
      img  当前帧画布（RGBA，超采样尺寸）
      sc   该段的 spec 字典（sc["text"] 之类随便取）
      p    段内进度 0–1
      ctx  {"fps", "t", "size", "shot_source": callable}
"""
import math

from PIL import Image

from mgvideo import core as C


def render(img, sc, p, ctx):
    text = sc.get("text") or sc.get("title") or "wave"
    amp = float(sc.get("amplitude", 18))
    freq = float(sc.get("frequency", 2.2))
    letters = list(text)
    cx, cy = C.CW // 2, C.CH // 2
    f = C.font(int(96 * C.S), "Black")
    widths = [f.getlength(ch) for ch in letters]
    total = sum(widths) or 1
    x = cx - total / 2
    for i, ch in enumerate(letters):
        # 逐个字符起伏，错相避免整齐划一
        phase = p * math.pi * 4 * freq + i * 0.5
        dy = math.sin(phase) * amp * C.S / 1.25
        oy = int(cy - f.size * 0.5 + dy)
        lay = C.txt(ch, f, (int(x), oy), C.WHITE, anchor="lm")
        img = Image.alpha_composite(img, lay)
        x += widths[i]
    if sc.get("note"):
        img = C.reveal_text(img, sc["note"], C.font(int(36 * C.S), "Medium"),
                            (cx, int(C.CH * 0.62)), C.MUTED, C.seg(p, 0.3, 0.7))
    return img
