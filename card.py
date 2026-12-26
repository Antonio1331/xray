import io
from PIL import Image, ImageDraw, ImageFont, ImageFilter


def _load_font(size: int, bold: bool = False):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "arialbd.ttf" if bold else "arial.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int, max_lines: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    cur = words[0]
    for word in words[1:]:
        candidate = f"{cur} {word}"
        if draw.textlength(candidate, font=font) <= max_width:
            cur = candidate
        else:
            lines.append(cur)
            cur = word
            if len(lines) == max_lines - 1:
                break
    lines.append(cur)
    # Если не все слова поместились в последнюю строку — аккуратно обрезаем с многоточием
    if len(lines) > max_lines:
        lines = lines[:max_lines]
    while lines and draw.textlength(lines[-1], font=font) > max_width and len(lines[-1]) > 3:
        lines[-1] = lines[-1][:-2].rstrip() + "…"
    return lines


def generate_xray_card(data: dict, scan_id: int, bot_username: str, blurred: bool = True) -> io.BytesIO:
    W, H = 900, 1180
    img = Image.new("RGB", (W, H), "#0A0A0A")
    draw = ImageDraw.Draw(img)

    f_tag = _load_font(22, bold=True)
    f_score = _load_font(124, bold=True)
    f_denom = _load_font(44, bold=False)
    f_label = _load_font(19, bold=True)
    f_title = _load_font(34, bold=True)
    f_body = _load_font(24, bold=False)
    f_cta = _load_font(24, bold=True)

    pad = 64
    content_w = W - pad * 2

    # Шапка
    draw.text((pad, 54), "X-RAY // ВЕРДИКТ", fill="#888888", font=f_tag)
    id_str = f"#{scan_id:04d}"
    id_w = draw.textlength(id_str, font=f_tag)
    draw.text((W - pad - id_w, 54), id_str, fill="#555555", font=f_tag)
    draw.line([(pad, 100), (W - pad, 100)], fill="#222222", width=2)

    # Оценка и потенциал
    score = float(data["score"])
    potential = float(data["potential"])
    score_str = f"{score:.1f}"
    draw.text((pad, 134), score_str, fill="#FFFFFF", font=f_score)
    score_w = draw.textlength(score_str, font=f_score)
    draw.text((pad + score_w + 14, 198), "/ 10", fill="#555555", font=f_denom)

    pill = [(W - 300, 152), (W - pad, 258)]
    draw.rounded_rectangle(pill, radius=16, fill="#141414", outline="#2B2B2B", width=2)
    draw.text((W - 272, 172), "ПОТЕНЦИАЛ", fill="#777777", font=_load_font(18, bold=True))
    draw.text((W - 272, 202), f"→ {potential:.1f} / 10", fill="#FFFFFF", font=_load_font(33, bold=True))

    # Прогресс-бар с отметкой потенциала
    bar_x, bar_y, bar_w, bar_h = pad, 312, content_w, 12
    draw.rounded_rectangle([(bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h)], radius=6, fill="#1C1C1C")
    fill_w = int(bar_w * max(0.0, min(1.0, score / 10.0)))
    draw.rounded_rectangle([(bar_x, bar_y), (bar_x + fill_w, bar_y + bar_h)], radius=6, fill="#FFFFFF")
    pot_x = bar_x + int(bar_w * max(0.0, min(1.0, potential / 10.0)))
    draw.line([(pot_x, bar_y - 6), (pot_x, bar_y + bar_h + 6)], fill="#777777", width=3)

    # Открытые блоки
    draw.text((pad, 362), "ТИПАЖ", fill="#666666", font=f_label)
    arch_lines = _wrap_text(draw, str(data["archetype"]).upper(), f_title, content_w, 1)
    draw.text((pad, 392), arch_lines[0], fill="#FFFFFF", font=f_title)

    draw.text((pad, 456), "СИЛЬНАЯ СТОРОНА", fill="#666666", font=f_label)
    y = 486
    for line in _wrap_text(draw, str(data["strength"]), f_body, content_w, 2):
        draw.text((pad, y), line, fill="#DCDCDC", font=f_body)
        y += 32

    # Тизер-бокс
    teaser_lines = _wrap_text(draw, f"!  {data['teaser']}", _load_font(22, bold=False), content_w - 48, 2)
    box_top = 566
    box_h = 44 + len(teaser_lines) * 30
    draw.rounded_rectangle([(pad, box_top), (W - pad, box_top + box_h)], radius=14, fill="#141414", outline="#2E2E2E", width=2)
    ty = box_top + 22
    for line in teaser_lines:
        draw.text((pad + 24, ty), line, fill="#FFFFFF", font=_load_font(22, bold=False))
        ty += 30

    # Секция полного отчёта
    header_y = 696
    draw.text((pad, header_y), "ПОЛНЫЙ ПЛАН ПРОКАЧКИ", fill="#666666", font=f_label)

    blur_box = (48, header_y + 36, W - 48, H - 102)
    y = header_y + 50
    for raw_line in str(data["full_report"]).split("\n"):
        if not raw_line.strip():
            continue
        for wline in _wrap_text(draw, raw_line.strip(), f_body, content_w, 2):
            if y > H - 135:
                break
            draw.text((pad, y), wline, fill="#CFCFCF", font=f_body)
            y += 32
        y += 12

    if blurred:
        region = img.crop(blur_box).filter(ImageFilter.GaussianBlur(radius=14))
        img.paste(region, blur_box)
        cta_text = "ОТКРЫТЬ ПОЛНЫЙ РАЗБОР"
        cta_w = draw.textlength(cta_text, font=f_cta)
        pill_w = int(cta_w) + 84
        pill_x1 = (W - pill_w) // 2
        pill_y1 = 875
        draw.rounded_rectangle([(pill_x1, pill_y1), (pill_x1 + pill_w, pill_y1 + 82)], radius=18, fill="#FFFFFF")
        draw.text((pill_x1 + 42, pill_y1 + 27), cta_text, fill="#0A0A0A", font=f_cta)

    # Подвал
    draw.line([(pad, H - 82), (W - pad, H - 82)], fill="#1E1E1E", width=2)
    draw.text((pad, H - 56), f"@{bot_username}", fill="#666666", font=f_tag)
    sub = "AI STYLE ANALYSIS"
    sub_w = draw.textlength(sub, font=_load_font(19, bold=False))
    draw.text((W - pad - sub_w, H - 54), sub, fill="#444444", font=_load_font(19, bold=False))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf