#!/usr/bin/env python3
"""
Anker A210C 原创圆形卡通小精灵 & 双横向能量进度条 UI 渲染器
- 严格遵循 Anker 官方色板 (#00A9E0 / #00D68F / #FFB020 / #EB4F00 / #282828 / #A7A7A7)
- 支持自定义 AI 品牌名称 (Gemini / Claude / Codex 等)
- 4x 超采样 (1280x960 -> 320x240) + 4:4:4 Baseline JPEG，微型屏幕清晰锐利
"""

import math
import os
import re
import time
from typing import List, Tuple, Union

from PIL import Image, ImageDraw, ImageFont

from .protocol import encode_baseline_jpeg

LATIN_FONT_CANDIDATES = [
    ("/System/Library/Fonts/HelveticaNeue.ttc", 1, 10),   # macOS Bold / Medium
    ("/System/Library/Fonts/SFNS.ttf", 0, 0),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0, 0),
    ("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf", 0, 0),
]

CJK_FONT_CANDIDATES = [
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 2),    # macOS 冬青黑体 W6
    ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
]


def load_latin_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    for path, bold_idx, med_idx in LATIN_FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size, index=(bold_idx if bold else med_idx))
            except Exception:
                continue
    return ImageFont.load_default()


def load_cjk_font(size: int) -> ImageFont.FreeTypeFont:
    for path, idx in CJK_FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size, index=idx)
            except Exception:
                continue
    return load_latin_font(size, bold=True)


def clean_project_name(raw_name: str) -> str:
    name = (raw_name or "").strip()
    name = re.sub(r"^\d{4}[-_]\d{2}[-_]\d{2}[-_\s]+", "", name)
    return name or raw_name.strip() or "AI Task"


def draw_centered_text(draw: ImageDraw.ImageDraw, cx: int, cy: int, text: str, font, fill) -> None:
    tb = draw.textbbox((0, 0), text, font=font)
    tw = tb[2] - tb[0]
    th = tb[3] - tb[1]
    draw.text((cx - tw / 2 - tb[0], cy - th / 2 - tb[1]), text, font=font, fill=fill)


def draw_sparkle(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, color: Tuple[int, int, int]) -> None:
    inner = r * 0.30
    pts = [
        (cx, cy - r),
        (cx + inner, cy - inner),
        (cx + r, cy),
        (cx + inner, cy + inner),
        (cx, cy + r),
        (cx - inner, cy + inner),
        (cx - r, cy),
        (cx - inner, cy - inner),
    ]
    draw.polygon(pts, fill=color)


def draw_orb_body(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    r: int,
    base_col: Tuple[int, int, int],
    highlight_col: Tuple[int, int, int],
    glow_col: Tuple[int, int, int],
) -> None:
    draw.ellipse([cx - r - 24, cy - r - 24, cx + r + 24, cy + r + 24], outline=glow_col, width=18)
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=base_col)
    hr = int(r * 0.78)
    draw.arc([cx - hr, cy - hr, cx + hr, cy + hr], start=208, end=312, fill=highlight_col, width=int(r * 0.11))
    hx, hy = cx - int(r * 0.56), cy - int(r * 0.42)
    dr = int(r * 0.06)
    draw.ellipse([hx - dr, hy - dr, hx + dr, hy + dr], fill=highlight_col)


def draw_happy_eyes(draw: ImageDraw.ImageDraw, cx: int, cy: int, spread: int, size: int, ink=(14, 24, 20), thick: int = 16) -> None:
    for dx in (-spread, spread):
        ex = cx + dx
        draw.arc([ex - size, cy - size, ex + size, cy + size], start=195, end=345, fill=ink, width=thick)


def draw_curious_eyes(draw: ImageDraw.ImageDraw, cx: int, cy: int, spread: int, r: int, ink=(26, 18, 8), look_x: int = 10) -> None:
    for idx, dx in enumerate((-spread, spread)):
        ex = cx + dx
        er = r if idx == 0 else int(r * 1.12)
        draw.ellipse([ex - er, cy - er, ex + er, cy + er], fill=ink)
        gx = ex + look_x - int(er * 0.25)
        gy = cy - int(er * 0.30)
        gr = max(4, int(er * 0.32))
        draw.ellipse([gx - gr, gy - gr, gx + gr, gy + gr], fill=(255, 255, 255))


def draw_dizzy_eyes(draw: ImageDraw.ImageDraw, cx: int, cy: int, spread: int, size: int, ink=(36, 10, 6), thick: int = 16) -> None:
    for dx in (-spread, spread):
        ex = cx + dx
        draw.line([(ex - size, cy - size), (ex + size, cy + size)], fill=ink, width=thick)
        draw.line([(ex + size, cy - size), (ex - size, cy + size)], fill=ink, width=thick)


def draw_cheeks(draw: ImageDraw.ImageDraw, cx: int, cy: int, spread: int, rx: int, ry: int, col) -> None:
    for dx in (-spread, spread):
        draw.ellipse([cx + dx - rx, cy - ry, cx + dx + rx, cy + ry], fill=col)


def _truncate_to_width(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
    tb = draw.textbbox((0, 0), text, font=font)
    if (tb[2] - tb[0]) <= max_w:
        return text
    cur = text
    while len(cur) > 2:
        cur = cur[:-1]
        cand = cur + "…"
        cb = draw.textbbox((0, 0), cand, font=font)
        if (cb[2] - cb[0]) <= max_w:
            return cand
    return cur + "…"


def _split_names_two_lines(draw: ImageDraw.ImageDraw, names: List[str], font, max_w: int) -> Tuple[str, str]:
    """优先按顿号切分，保证两行长度尽量平衡且每行不超宽"""
    best_idx = 1
    best_diff = 10**9
    for idx in range(1, len(names)):
        l1 = "、".join(names[:idx]) + "、"
        l2 = "、".join(names[idx:])
        w1 = draw.textbbox((0, 0), l1, font=font)[2]
        w2 = draw.textbbox((0, 0), l2, font=font)[2]
        diff = abs(w1 - w2)
        if diff < best_diff:
            best_diff = diff
            best_idx = idx
    line1 = _truncate_to_width(draw, "、".join(names[:best_idx]) + "、", font, max_w)
    line2 = _truncate_to_width(draw, "、".join(names[best_idx:]), font, max_w)
    return line1, line2


def render_status_card(project_name: Union[str, List[str]], status: str = "done") -> bytes:
    """居中画报式状态卡片：支持单任务或同状态多任务合并展示 (done / waiting / pending / error)"""
    W, H = 1280, 960
    BG = (0, 0, 0)
    TEXT_WHITE = (255, 255, 255)
    TEXT_MUTED = (146, 150, 158)

    raw_list = project_name if isinstance(project_name, (list, tuple)) else [project_name]
    names: List[str] = []
    seen = set()
    for item in raw_list:
        cleaned = clean_project_name(str(item or ""))
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            names.append(cleaned)
    if not names:
        names = ["AI Task"]

    if len(names) > 3:
        display_names = [names[0], f"{names[1]} 等{len(names)}项"]
    else:
        display_names = names

    merged_text = "、".join(display_names)
    is_multi = len(display_names) >= 2

    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # 先预判单行 vs 两行排布，以决定圆宝与底部状态坐标
    two_line_mode = False
    chosen_font = load_cjk_font(120)
    line1_txt = merged_text
    line2_txt = ""

    if not is_multi:
        max_w = W - 140
        font_size = 152
        while font_size >= 86:
            chosen_font = load_cjk_font(font_size)
            nb = draw.textbbox((0, 0), merged_text, font=chosen_font)
            if (nb[2] - nb[0]) <= max_w:
                break
            font_size -= 8
        line1_txt = _truncate_to_width(draw, merged_text, chosen_font, max_w)
    else:
        max_w = W - 140
        fitted_single = False
        for fs in range(128, 92, -8):
            f_cand = load_cjk_font(fs)
            nb = draw.textbbox((0, 0), merged_text, font=f_cand)
            if (nb[2] - nb[0]) <= max_w:
                chosen_font = f_cand
                line1_txt = merged_text
                fitted_single = True
                break
        if not fitted_single:
            two_line_mode = True
            max_w_2 = W - 130
            chosen_font = load_cjk_font(72)
            for fs in range(108, 66, -6):
                f_cand = load_cjk_font(fs)
                l1, l2 = _split_names_two_lines(draw, display_names, f_cand, max_w_2)
                w1 = draw.textbbox((0, 0), l1, font=f_cand)[2]
                w2 = draw.textbbox((0, 0), l2, font=f_cand)[2]
                if "…" not in l1 and "…" not in l2 and w1 <= max_w_2 and w2 <= max_w_2:
                    chosen_font = f_cand
                    line1_txt, line2_txt = l1, l2
                    break
            else:
                line1_txt, line2_txt = _split_names_two_lines(draw, display_names, chosen_font, max_w_2)

    cx = W // 2
    cy = 268 if two_line_mode else 292
    r = 174 if two_line_mode else 186

    if status in ("waiting", "pending"):
        accent = (255, 176, 32)
        hi = (255, 224, 140)
        glow = (52, 34, 6)
        badge_text = "待推进" if status == "pending" else "等你决定"
        bubble_char = "…" if status == "pending" else "?"
        ink = (30, 18, 4)

        draw_orb_body(draw, cx, cy, r, accent, hi, glow)
        draw_curious_eyes(draw, cx + 8, cy - 12, spread=60, r=28, ink=ink, look_x=8)
        draw_cheeks(draw, cx + 6, cy + 42, spread=96, rx=20, ry=12, col=(245, 134, 42))
        draw.ellipse([cx - 2, cy + 38, cx + 24, cy + 64], fill=ink)

        bx, by, br = cx + r - 8, cy - r + 40, 50
        draw.ellipse([bx - br, by - br, bx + br, by + br], fill=(42, 30, 10), outline=accent, width=6)
        draw_centered_text(draw, bx, by, bubble_char, load_latin_font(62, bold=True), accent)

    elif status == "error":
        accent = (235, 79, 0)
        hi = (255, 152, 108)
        glow = (56, 18, 6)
        badge_text = "出错了"
        ink = (36, 8, 4)

        draw_orb_body(draw, cx, cy, r, accent, hi, glow)
        draw_dizzy_eyes(draw, cx, cy - 16, spread=60, size=25, ink=ink, thick=17)
        draw.arc([cx - 34, cy + 40, cx + 34, cy + 92], start=195, end=345, fill=ink, width=14)

        bx, by, br = cx + r - 8, cy - r + 40, 50
        draw.ellipse([bx - br, by - br, bx + br, by + br], fill=(52, 16, 8), outline=accent, width=6)
        draw_centered_text(draw, bx, by, "!", load_latin_font(62, bold=True), (255, 148, 102))

    else:
        accent = (0, 214, 143)
        hi = (146, 248, 212)
        glow = (6, 48, 34)
        badge_text = "已完成"
        ink = (8, 30, 22)

        draw_orb_body(draw, cx, cy, r, accent, hi, glow)
        draw_happy_eyes(draw, cx, cy - 6, spread=60, size=30, ink=ink, thick=17)
        draw_cheeks(draw, cx, cy + 32, spread=98, rx=22, ry=12, col=(255, 140, 156))
        draw.arc([cx - 32, cy + 16, cx + 32, cy + 66], start=18, end=162, fill=ink, width=14)

        draw_sparkle(draw, cx + r + 4, cy - r + 44, 32, (46, 204, 255))
        draw_sparkle(draw, cx - r + 4, cy - r + 62, 22, (255, 214, 92))

    if two_line_mode:
        draw_centered_text(draw, W // 2, 588, line1_txt, chosen_font, TEXT_WHITE)
        draw_centered_text(draw, W // 2, 696, line2_txt, chosen_font, TEXT_WHITE)
        my = 836
    else:
        draw_centered_text(draw, W // 2, 652, line1_txt, chosen_font, TEXT_WHITE)
        my = 824

    now_str = time.strftime("%H:%M")
    f_meta_cn = load_cjk_font(52)
    f_meta_en = load_latin_font(50, bold=False)

    b_status = draw.textbbox((0, 0), badge_text, font=f_meta_cn)
    b_sep = draw.textbbox((0, 0), "·", font=f_meta_en)
    b_time = draw.textbbox((0, 0), now_str, font=f_meta_en)

    w_dot, gap = 24, 24
    total_w = w_dot + 18 + (b_status[2] - b_status[0]) + gap + (b_sep[2] - b_sep[0]) + gap + (b_time[2] - b_time[0])
    start_x = (W - total_w) / 2

    draw.ellipse([start_x, my - 12, start_x + w_dot, my + 12], fill=accent)
    x = start_x + w_dot + 18
    draw.text((x - b_status[0], my - (b_status[3] - b_status[1]) / 2 - b_status[1]), badge_text, font=f_meta_cn, fill=accent)
    x += (b_status[2] - b_status[0]) + gap
    draw.text((x - b_sep[0], my - (b_sep[3] - b_sep[1]) / 2 - b_sep[1]), "·", font=f_meta_en, fill=(84, 88, 96))
    x += (b_sep[2] - b_sep[0]) + gap
    draw.text((x - b_time[0], my - (b_time[3] - b_time[1]) / 2 - b_time[1]), now_str, font=f_meta_en, fill=TEXT_MUTED)

    return encode_baseline_jpeg(img, quality=94)


def render_working_card(brand: str = "Gemini", label: str = "正在工作中") -> bytes:
    """「AI 正在工作中」常驻画面（永久驻留 Flash，发送消息瞬间 0ms 切入）"""
    W, H = 1280, 960
    BG = (0, 0, 0)
    ANKER_CYAN = (0, 169, 224)
    ANKER_LIGHT = (46, 204, 255)
    ORBIT_PURPLE = (148, 128, 255)
    TEXT_WHITE = (255, 255, 255)
    TEXT_MUTED = (146, 150, 158)

    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    cx, cy, r = W // 2, 300, 178

    def draw_tilted_orbit(rx: int, ry: int, angle_deg: float, col: Tuple[int, int, int], width: int, half: str = "all"):
        rad = math.radians(angle_deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        pts = []
        steps = 120
        start_i = 0 if half in ("all", "front") else steps // 2
        end_i = steps if half in ("all", "back") else steps // 2
        for i in range(start_i, end_i + 1):
            t = 2 * math.pi * i / steps
            x0 = rx * math.cos(t)
            y0 = ry * math.sin(t)
            pts.append((cx + x0 * cos_a - y0 * sin_a, cy + x0 * sin_a + y0 * cos_a))
        if len(pts) >= 2:
            draw.line(pts, fill=col, width=width, joint="curve")

    draw_tilted_orbit(270, 94, -22, (16, 72, 98), 10, half="back")
    draw_tilted_orbit(256, 86, 24, (58, 48, 108), 9, half="back")

    draw_orb_body(draw, cx, cy, r, ANKER_CYAN, (140, 232, 255), (6, 44, 62))
    ink = (6, 24, 36)
    for dx in (-58, 58):
        ex = cx + dx
        draw.ellipse([ex - 26, cy - 34, ex + 26, cy + 20], fill=ink)
        draw.ellipse([ex - 14, cy - 26, ex + 2, cy - 10], fill=(255, 255, 255))
    draw_cheeks(draw, cx, cy + 36, spread=98, rx=20, ry=11, col=(72, 198, 255))
    draw.arc([cx - 24, cy + 20, cx + 24, cy + 54], start=20, end=160, fill=ink, width=12)

    draw_tilted_orbit(270, 94, -22, ANKER_LIGHT, 12, half="front")
    draw_tilted_orbit(256, 86, 24, ORBIT_PURPLE, 10, half="front")

    draw_sparkle(draw, cx + 236, cy - 86, 30, ANKER_LIGHT)
    draw_sparkle(draw, cx - 224, cy + 72, 22, ORBIT_PURPLE)

    draw_centered_text(draw, W // 2, 654, label, load_cjk_font(136), TEXT_WHITE)

    f_sub_cn = load_cjk_font(50)
    f_sub_en = load_latin_font(48, bold=False)
    s1, s2 = "思考执行中", brand
    b1 = draw.textbbox((0, 0), s1, font=f_sub_cn)
    bs = draw.textbbox((0, 0), "·", font=f_sub_en)
    b2 = draw.textbbox((0, 0), s2, font=f_sub_en)
    w_dot, gap = 22, 22
    total_w = w_dot + 16 + (b1[2] - b1[0]) + gap + (bs[2] - bs[0]) + gap + (b2[2] - b2[0])
    x = (W - total_w) / 2
    my = 824
    draw.ellipse([x, my - 11, x + w_dot, my + 11], fill=ANKER_LIGHT)
    x += w_dot + 16
    draw.text((x - b1[0], my - (b1[3] - b1[1]) / 2 - b1[1]), s1, font=f_sub_cn, fill=ANKER_LIGHT)
    x += (b1[2] - b1[0]) + gap
    draw.text((x - bs[0], my - (bs[3] - bs[1]) / 2 - bs[1]), "·", font=f_sub_en, fill=(84, 88, 96))
    x += (bs[2] - bs[0]) + gap
    draw.text((x - b2[0], my - (b2[3] - b2[1]) / 2 - b2[1]), s2, font=f_sub_en, fill=TEXT_MUTED)

    return encode_baseline_jpeg(img, quality=94)


def render_black_screen() -> bytes:
    """纯黑息屏图（约 1.5KB）"""
    return encode_baseline_jpeg(Image.new("RGB", (320, 240), (0, 0, 0)), quality=60)


def draw_progress_bar(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    percent: int,
    col_left: Tuple[int, int, int],
    col_right: Tuple[int, int, int],
    track_col: Tuple[int, int, int] = (36, 40, 46),
) -> None:
    h = y1 - y0
    r = h // 2
    draw.rounded_rectangle([x0, y0, x1, y1], radius=r, fill=track_col)

    p = max(0, min(100, int(percent)))
    if p <= 0:
        return

    fill_w = max(h, int((x1 - x0) * p / 100.0))
    fx1 = min(x1, x0 + fill_w)
    w = fx1 - x0
    grad = Image.new("RGB", (w, h), (0, 0, 0))
    px = grad.load()
    for x in range(w):
        t = x / max(1, w - 1)
        cr = int(col_left[0] + (col_right[0] - col_left[0]) * t)
        cg = int(col_left[1] + (col_right[1] - col_left[1]) * t)
        cb = int(col_left[2] + (col_right[2] - col_left[2]) * t)
        for y in range(h):
            px[x, y] = (cr, cg, cb)
    mask = Image.new("L", (w, h), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle([0, 0, w - 1, h - 1], radius=r, fill=255)
    img.paste(grad, (x0, y0), mask)


def draw_mini_avatar_icon(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, pct: int) -> None:
    if pct < 20:
        col, hi, ink = (235, 79, 0), (255, 160, 120), (36, 8, 4)
    elif pct >= 70:
        col, hi, ink = (0, 214, 143), (150, 248, 214), (8, 30, 22)
    else:
        col, hi, ink = (0, 169, 224), (144, 232, 255), (6, 24, 36)

    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col)
    hr = int(r * 0.74)
    draw.arc([cx - hr, cy - hr, cx + hr, cy + hr], start=210, end=310, fill=hi, width=max(5, int(r * 0.14)))

    if pct >= 70:
        for dx in (-int(r * 0.34), int(r * 0.34)):
            draw.arc([cx + dx - 12, cy - 10, cx + dx + 12, cy + 12], start=195, end=345, fill=ink, width=7)
    elif pct >= 20:
        for dx in (-int(r * 0.34), int(r * 0.34)):
            draw.ellipse([cx + dx - 9, cy - 10, cx + dx + 9, cy + 8], fill=ink)
            draw.ellipse([cx + dx - 5, cy - 7, cx + dx, cy - 2], fill=(255, 255, 255))
    else:
        for dx in (-int(r * 0.34), int(r * 0.34)):
            draw.line([(cx + dx - 9, cy - 9), (cx + dx + 9, cy + 9)], fill=ink, width=6)
            draw.line([(cx + dx + 9, cy - 9), (cx + dx - 9, cy + 9)], fill=ink, width=6)


def render_quota_card(
    brand: str = "Gemini",
    five_hour_pct: int = 72,
    weekly_pct: int = 45,
    five_hour_reset: str = "2h 40m",
    weekly_reset: str = "4d 14h",
    top_label: str = "5H",
    bottom_label: str = "WEEK",
    accent_theme: str = "anker",
) -> bytes:
    """
    安克风双横向渐变进度条额度页（低于 20% 自动变安克告警橙 #EB4F00）
    - accent_theme="anker": 默认 Gemini 配色（5H 翠绿 / WEEK 安克青）
    - accent_theme="codex": Codex (ChatGPT) 配色（5H 翡翠青 / WEEK 星云紫）
    """
    W, H = 1280, 960
    BG = (0, 0, 0)
    ANKER_CYAN = (0, 169, 224)
    ANKER_CYAN_HI = (64, 212, 255)
    ANKER_GREEN = (0, 200, 134)
    ANKER_GREEN_HI = (64, 236, 174)
    CODEX_PURPLE = (132, 114, 255)
    CODEX_PURPLE_HI = (176, 162, 255)
    CODEX_TEAL = (16, 185, 160)
    CODEX_TEAL_HI = (72, 228, 202)
    ANKER_WARN = (235, 79, 0)
    ANKER_WARN_HI = (255, 136, 72)
    ANKER_DIVIDER = (26, 28, 32)
    TEXT_WHITE = (255, 255, 255)
    TEXT_MUTED = (164, 170, 180)

    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    f_brand = load_latin_font(62, bold=True)
    f_time = load_latin_font(50, bold=False)
    f_pct = load_latin_font(112, bold=True)
    f_pill = load_latin_font(44, bold=True)
    f_reset = load_latin_font(48, bold=False)

    draw_mini_avatar_icon(draw, cx=116, cy=108, r=52, pct=five_hour_pct)
    draw.text((194, 70), brand, font=f_brand, fill=TEXT_WHITE)

    now_str = time.strftime("%H:%M")
    tb = draw.textbbox((0, 0), now_str, font=f_time)
    draw.text((W - 68 - (tb[2] - tb[0]) - tb[0], 108 - (tb[3] - tb[1]) / 2 - tb[1]), now_str, font=f_time, fill=TEXT_MUTED)

    draw.line([(68, 196), (W - 68, 196)], fill=ANKER_DIVIDER, width=4)

    def bar_colors(pct: int, c_l, c_r):
        if pct < 20:
            return ANKER_WARN, ANKER_WARN_HI
        return c_l, c_r

    if accent_theme == "codex":
        top_pair = (CODEX_TEAL, CODEX_TEAL_HI)
        bot_pair = (CODEX_PURPLE, CODEX_PURPLE_HI)
    else:
        top_pair = (ANKER_GREEN, ANKER_GREEN_HI)
        bot_pair = (ANKER_CYAN, ANKER_CYAN_HI)

    rows = [
        (246, five_hour_pct, top_label, five_hour_reset, *bar_colors(five_hour_pct, *top_pair)),
        (600, weekly_pct, bottom_label, weekly_reset, *bar_colors(weekly_pct, *bot_pair)),
    ]

    for y_top, pct, label, reset_str, c_l, c_r in rows:
        pct_txt = f"{pct}%"
        pb = draw.textbbox((0, 0), pct_txt, font=f_pct)
        draw.text((68 - pb[0], y_top - pb[1]), pct_txt, font=f_pct, fill=TEXT_WHITE)

        pw = max(132, len(label) * 44 + 44)
        ph = 68
        px0 = W - 68 - pw
        py0 = y_top + 18
        pill_bg = (c_l[0] // 7, c_l[1] // 7, c_l[2] // 7)
        draw.rounded_rectangle([px0, py0, px0 + pw, py0 + ph], radius=ph // 2, fill=pill_bg, outline=c_l, width=4)
        draw_centered_text(draw, px0 + pw // 2, py0 + ph // 2, label, f_pill, c_r)

        rb = draw.textbbox((0, 0), reset_str, font=f_reset)
        rw = rb[2] - rb[0]
        rh = rb[3] - rb[1]
        draw.text((px0 - 28 - rw - rb[0], py0 + ph // 2 - rh / 2 - rb[1]), reset_str, font=f_reset, fill=TEXT_MUTED)

        bar_y0 = y_top + 134
        bar_y1 = bar_y0 + 54
        draw_progress_bar(img, draw, 68, bar_y0, W - 68, bar_y1, pct, c_l, c_r)

    return encode_baseline_jpeg(img, quality=94)


def draw_source_badge(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    r: int,
    source: str,
    fallback_col: Tuple[int, int, int],
) -> None:
    """绘制高辨识度 AI 来源实心圆徽章（Antigravity 安克青星芒 / GPT 星云紫花环 / Claude 暖橘星芒）"""
    if source == "codex":
        bg = (132, 114, 255)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=bg)
        # 6 瓣对称花环 + 中心镂空
        pr = max(6, int(r * 0.28))
        orbit = int(r * 0.38)
        for k in range(6):
            ang = math.radians(k * 60 - 90)
            px = cx + orbit * math.cos(ang)
            py = cy + orbit * math.sin(ang)
            draw.ellipse([px - pr, py - pr, px + pr, py + pr], fill=(255, 255, 255))
        cr = max(4, int(r * 0.22))
        draw.ellipse([cx - cr, cy - cr, cx + cr, cy + cr], fill=bg)
    elif source == "antigravity":
        bg = (0, 169, 224)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=bg)
        draw_sparkle(draw, cx, cy, int(r * 0.68), (255, 255, 255))
    elif source == "claude":
        bg = (235, 130, 60)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=bg)
        ray = int(r * 0.56)
        w = max(4, int(r * 0.16))
        for k in range(4):
            ang = math.radians(k * 45)
            dx, dy = ray * math.cos(ang), ray * math.sin(ang)
            draw.line([(cx - dx, cy - dy), (cx + dx, cy + dy)], fill=(255, 255, 255), width=w)
    else:
        halo = (fallback_col[0] // 5, fallback_col[1] // 5, fallback_col[2] // 5)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=halo, outline=fallback_col, width=4)
        ir = max(8, int(r * 0.45))
        draw.ellipse([cx - ir, cy - ir, cx + ir, cy + ir], fill=fallback_col)


def render_radar_card(tasks: list, brand: str = "Gemini") -> bytes:
    """
    与双进度条额度页 100% 统一家族设计语言的多任务状态雷达：
    - 顶栏：完全对齐额度页（左上角迷你动态圆宝 + Tasks + 右上角状态/时间 + 细分割线）
    - 主体：纯黑无框融边，最多展示最近 3 个活跃项目，每行「状态光点 + 超大项目名 + 安克圆角胶囊」
    """
    W, H = 1280, 960
    BG = (0, 0, 0)
    ANKER_CYAN = (0, 169, 224)
    ANKER_CYAN_HI = (64, 212, 255)
    ANKER_GREEN = (0, 200, 134)
    ANKER_GREEN_HI = (64, 236, 174)
    ANKER_AMBER = (245, 168, 32)
    ANKER_AMBER_HI = (255, 206, 96)
    ANKER_RED = (235, 79, 0)
    ANKER_RED_HI = (255, 136, 72)
    ANKER_DIVIDER = (26, 28, 32)
    ROW_LINE = (22, 24, 28)
    TEXT_WHITE = (255, 255, 255)
    TEXT_MUTED = (164, 170, 180)

    STATUS_STYLE = {
        "working": (ANKER_CYAN, ANKER_CYAN_HI, "工作中"),
        "done": (ANKER_GREEN, ANKER_GREEN_HI, "已完成"),
        "waiting": (ANKER_AMBER, ANKER_AMBER_HI, "等你定"),
        "pending": (ANKER_AMBER, ANKER_AMBER_HI, "待推进"),
        "error": (ANKER_RED, ANKER_RED_HI, "出错了"),
    }

    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    items = (tasks or [])[:3]
    running_cnt = sum(1 for t in items if t.get("status") == "working")
    has_err = any(t.get("status") == "error" for t in items)

    # 顶栏迷你圆宝（与额度页完全同一尺寸、坐标与表情语言）
    avatar_pct = 10 if has_err else (50 if running_cnt > 0 else 90)
    draw_mini_avatar_icon(draw, cx=116, cy=108, r=52, pct=avatar_pct)

    f_brand = load_latin_font(62, bold=True)
    draw.text((194, 70), "Tasks", font=f_brand, fill=TEXT_WHITE)

    right_txt = f"{running_cnt} RUN" if running_cnt > 0 else time.strftime("%H:%M")
    f_time = load_latin_font(50, bold=(running_cnt > 0))
    tb = draw.textbbox((0, 0), right_txt, font=f_time)
    draw.text(
        (W - 68 - (tb[2] - tb[0]) - tb[0], 108 - (tb[3] - tb[1]) / 2 - tb[1]),
        right_txt,
        font=f_time,
        fill=(ANKER_CYAN_HI if running_cnt > 0 else TEXT_MUTED),
    )

    draw.line([(68, 196), (W - 68, 196)], fill=ANKER_DIVIDER, width=4)

    if not items:
        draw_centered_text(draw, W // 2, 560, "暂无活跃任务", load_cjk_font(76), TEXT_MUTED)
        return encode_baseline_jpeg(img, quality=94)

    f_proj = load_cjk_font(78)
    f_pill = load_cjk_font(42)

    # 3 行舒展纯黑无框排布（与额度页呼吸感完全一致）
    area_top = 224
    row_h = 228

    for idx, item in enumerate(items):
        cy = area_top + idx * row_h + row_h // 2
        if idx > 0:
            ly = area_top + idx * row_h
            draw.line([(68, ly), (W - 68, ly)], fill=ROW_LINE, width=3)

        st = str(item.get("status") or "done")
        src = str(item.get("source") or "")
        c_l, c_r, label = STATUS_STYLE.get(st, STATUS_STYLE["done"])

        # 左侧高辨识度 AI 来源实心圆徽章
        lx = 102
        draw_source_badge(draw, lx, cy, 34, src, c_r)

        # 右侧安克风圆角胶囊（与额度页 5H / WEEK 胶囊完全同款！）
        pw = 204
        ph = 72
        px0 = W - 68 - pw
        py0 = cy - ph // 2
        pill_bg = (c_l[0] // 7, c_l[1] // 7, c_l[2] // 7)
        draw.rounded_rectangle([px0, py0, px0 + pw, py0 + ph], radius=ph // 2, fill=pill_bg, outline=c_l, width=4)
        draw_centered_text(draw, px0 + pw // 2, cy, label, f_pill, c_r)

        # 中间超大纯白项目名
        name = clean_project_name(str(item.get("project") or "AI"))
        max_name_w = px0 - 202
        nb = draw.textbbox((0, 0), name, font=f_proj)
        if (nb[2] - nb[0]) > max_name_w:
            while len(name) > 2:
                name = name[:-1]
                cand = name + "…"
                cb = draw.textbbox((0, 0), cand, font=f_proj)
                if (cb[2] - cb[0]) <= max_name_w:
                    name = cand
                    break
            nb = draw.textbbox((0, 0), name, font=f_proj)
        draw.text((162 - nb[0], cy - (nb[3] - nb[1]) / 2 - nb[1]), name, font=f_proj, fill=TEXT_WHITE)

    return encode_baseline_jpeg(img, quality=94)


def render_on_air_card(app_name: str = "飞书会议") -> bytes:
    """会议防打扰状态牌：ON AIR（支持飞书会议 / 腾讯会议 / Zoom）"""
    W, H = 1280, 960
    BG = (0, 0, 0)
    RED = (235, 58, 42)
    RED_GLOW = (68, 14, 12)
    TEXT_WHITE = (255, 255, 255)
    TEXT_MUTED = (255, 168, 158)

    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # 整屏醒目红框暗红卡，远看一眼即知“请勿打扰”
    draw.rounded_rectangle([52, 52, W - 52, H - 52], radius=64, fill=(32, 8, 8), outline=RED, width=10)

    # 顶部居中发光录播红点 + ON AIR
    f_onair = load_latin_font(132, bold=True)
    ob = draw.textbbox((0, 0), "ON AIR", font=f_onair)
    ow = ob[2] - ob[0]
    total_w = 88 + 44 + ow
    sx = (W - total_w) / 2
    cy = 340
    draw.ellipse([sx - 18, cy - 62, sx + 106, cy + 62], fill=RED_GLOW)
    draw.ellipse([sx, cy - 44, sx + 88, cy + 44], fill=RED)
    draw.text((sx + 132 - ob[0], cy - (ob[3] - ob[1]) / 2 - ob[1]), "ON AIR", font=f_onair, fill=TEXT_WHITE)

    # 下半超大清晰中文提示
    draw_centered_text(draw, W // 2, 628, f"{app_name}中", load_cjk_font(120), TEXT_WHITE)
    draw_centered_text(draw, W // 2, 790, f"请勿打扰 · {time.strftime('%H:%M')}", load_cjk_font(50), TEXT_MUTED)

    return encode_baseline_jpeg(img, quality=94)
