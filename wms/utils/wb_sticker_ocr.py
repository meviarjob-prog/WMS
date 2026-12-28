"""Чтение двух печатных строк на стикере возврата WB.

Доли рамки совпадают с направляющими камеры в шаблоне ТСД.
"""

import csv
import io
import re
import subprocess
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError


MAX_FRAME_BYTES = 400_000
MIN_CONFIDENCE = 70


class InvalidFrame(ValueError):
    pass


class OcrUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class StickerReading:
    number: str
    reliable: bool


def _read_line(image, pattern):
    grayscale = ImageOps.autocontrast(image.convert("L"), cutoff=1)
    if grayscale.height < 80:
        width = round(grayscale.width * 80 / grayscale.height)
        grayscale = grayscale.resize((width, 80), Image.Resampling.BICUBIC)
    prepared = ImageOps.expand(grayscale, border=10, fill=255)
    buffer = io.BytesIO()
    prepared.save(buffer, format="PNG")
    try:
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", "7",
             "-c", "tessedit_char_whitelist=0123456789", "tsv"],
            input=buffer.getvalue(), capture_output=True, timeout=3, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OcrUnavailable("Сервис распознавания цифр недоступен.") from exc
    words = [
        row for row in csv.DictReader(io.StringIO(result.stdout.decode("utf-8")), delimiter="\t")
        if row.get("level") == "5" and row.get("text", "").strip()
    ]
    number = "".join(row["text"].strip() for row in words)
    if not re.fullmatch(pattern, number):
        return "", 0
    return number, min(float(row["conf"]) for row in words)


def read_wb_sticker(frame):
    if not frame or len(frame) > MAX_FRAME_BYTES:
        raise InvalidFrame("Некорректный размер кадра.")
    try:
        with Image.open(io.BytesIO(frame), formats=["JPEG"]) as image:
            width, height = image.size
            if not (160 <= width <= 1200 and 80 <= height <= 600):
                raise InvalidFrame("Не удалось прочитать рамку с цифрами.")
            split = round(height * 0.32)
            top = image.crop((round(width * 0.42), 0, width, split))
            bottom = image.crop((0, split, width, height))
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise InvalidFrame("Не удалось прочитать кадр камеры.") from exc
    prefix, prefix_confidence = _read_line(top, r"[0-9]{4,12}")
    suffix, suffix_confidence = _read_line(bottom, r"[0-9]{4}")
    if not prefix or not suffix:
        return None
    return StickerReading(
        prefix + suffix, min(prefix_confidence, suffix_confidence) >= MIN_CONFIDENCE
    )
