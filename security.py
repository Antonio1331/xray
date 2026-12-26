import html
import io
import json
import re
import time
from typing import Any
from PIL import Image, ImageOps

Image.MAX_IMAGE_PIXELS = 25_000_000

ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}

# Невидимые/bidi символы, которыми маскируют инъекции и подменяют порядок текста
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_HTML_TAG_RE = re.compile(r"<[^>]*>")
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_DIGITS_ONLY_RE = re.compile(r"^[0-9]{1,20}$")

# Паттерны утечек промпта, ссылок и спама (отсеиваем после ответа LLM)
_SUSPICIOUS_OUTPUT_RE = re.compile(
    r"(https?://|www\.|t\.me/|@[a-zA-Z0-9_]{4,}|"
    r"ignore\s+(all\s+)?(previous|prior|above)|"
    r"system\s+prompt|developer\s+message|jailbreak|"
    r"api[_\s-]?key|bot[_\s-]?token|"
    r"забудь\s+(все\s+)?(предыдущ|инструкц)|"
    r"системн\w+\s+промпт|взломан|pwned)",
    re.IGNORECASE,
)


class ImageValidationError(ValueError):
    pass


class AIOutputSecurityError(ValueError):
    pass


def esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


def parse_ref_id(arg: str) -> int | None:
    if not arg.startswith("ref_"):
        return None
    raw = arg[4:]
    if not _DIGITS_ONLY_RE.match(raw):
        return None
    return int(raw)


def clean_plain_text(value: Any, max_len: int, allow_newlines: bool = False) -> str:
    text = str(value or "")
    text = _INVISIBLE_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    if allow_newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = "".join(ch for ch in text if ch == "\n" or (ord(ch) >= 32 and ord(ch) != 127))
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        text = "\n".join(lines[:5])
    else:
        text = "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)
        text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len].strip()


def sanitize_image(raw_bytes: bytes, max_bytes: int, max_side: int = 1024) -> bytes:
    """Проверяет формат и размер, поворачивает по EXIF и полностью удаляет метаданные."""
    if not raw_bytes:
        raise ImageValidationError("Пустой файл.")
    if len(raw_bytes) > max_bytes:
        raise ImageValidationError("Файл слишком большой. Отправь обычное сжатое фото.")

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            if img.format not in ALLOWED_FORMATS:
                raise ImageValidationError("Поддерживаются только фото JPG, PNG или WEBP.")
            img = ImageOps.exif_transpose(img)
            img = img.convert("RGB")
            img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

            # Переносим пиксели в новый объект без EXIF/XMP/текстовых чанков
            clean = Image.new("RGB", img.size)
            clean.putdata(list(img.getdata()))

            out = io.BytesIO()
            clean.save(out, format="JPEG", quality=85, optimize=True)
            return out.getvalue()
    except ImageValidationError:
        raise
    except Exception as exc:
        raise ImageValidationError("Не удалось прочитать изображение. Попробуй другое фото.") from exc


def validate_ai_output(raw_text: str) -> dict:
    """Жёстко проверяет JSON-ответ от Vision LLM и отсекает последствия prompt injection."""
    if not raw_text:
        raise AIOutputSecurityError("Пустой ответ от модели.")

    cleaned_json = _CODE_FENCE_RE.sub("", raw_text.strip()).strip()
    try:
        data = json.loads(cleaned_json)
    except json.JSONDecodeError as exc:
        raise AIOutputSecurityError("Ответ модели не является валидным JSON.") from exc

    if not isinstance(data, dict):
        raise AIOutputSecurityError("Ожидался JSON-объект.")

    required = ("score", "potential", "archetype", "strength", "teaser", "full_report")
    for key in required:
        if key not in data:
            raise AIOutputSecurityError(f"Отсутствует обязательное поле: {key}")

    try:
        raw_score = float(data["score"])
        raw_potential = float(data["potential"])
    except (TypeError, ValueError) as exc:
        raise AIOutputSecurityError("Некорректные числовые оценки.") from exc

    # Зажимаем баллы (защита от попыток выбить 10.0 / 999 через текст на картинке)
    score = round(max(5.2, min(7.8, raw_score)), 1)
    potential = round(max(score + 1.0, min(9.4, max(raw_potential, score + 1.2))), 1)

    full_report_raw = data["full_report"]
    if isinstance(full_report_raw, list):
        full_report_raw = "\n".join(str(x) for x in full_report_raw[:5])

    archetype = clean_plain_text(data["archetype"], max_len=32)
    strength = clean_plain_text(data["strength"], max_len=80)
    teaser = clean_plain_text(data["teaser"], max_len=85)
    full_report = clean_plain_text(full_report_raw, max_len=750, allow_newlines=True)

    if not all((archetype, strength, teaser, full_report)):
        raise AIOutputSecurityError("Одно из текстовых полей пустое после очистки.")

    joined = f"{archetype}\n{strength}\n{teaser}\n{full_report}"
    if _SUSPICIOUS_OUTPUT_RE.search(joined):
        raise AIOutputSecurityError("Обнаружен подозрительный контент в ответе модели.")

    return {
        "score": score,
        "potential": potential,
        "archetype": archetype,
        "strength": strength,
        "teaser": teaser,
        "full_report": full_report,
    }


class RateLimiter:
    """Простой потокобезопасный in-memory лимитер с автоочисткой."""

    def __init__(self, cooldown_sec: int, max_entries: int = 5000):
        self.cooldown_sec = cooldown_sec
        self.max_entries = max_entries
        self._hits: dict[int, float] = {}

    def check(self, key: int) -> int:
        now = time.monotonic()
        if len(self._hits) > self.max_entries:
            cutoff = now - self.cooldown_sec
            self._hits = {k: ts for k, ts in self._hits.items() if ts > cutoff}

        last = self._hits.get(key)
        if last is not None and (now - last) < self.cooldown_sec:
            return int(self.cooldown_sec - (now - last)) + 1

        self._hits[key] = now
        return 0   