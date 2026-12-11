"""Select an installed, verified CJK TrueType font for Windows CI PDF tests."""

import argparse
import hashlib
import os
import sys
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

FONT_DIRECTORY = Path("C:/Windows/Fonts")
PREFERRED_FONTS = (
    "simhei.ttf",
    "msyh.ttc",
    "simsun.ttc",
    "msjh.ttc",
    "mingliub.ttc",
    "YuGothM.ttc",
    "YuGothR.ttc",
    "malgun.ttf",
)
PROBE_TEXT = "中文研究报告推理"


def validate_font(path):
    """Require real Chinese glyphs and a readable, one-page embedded-font PDF."""
    name = "CIPdfProbe-" + hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12]
    font = TTFont(name, str(path))
    missing = [
        f"U+{ord(char):04X}" for char in PROBE_TEXT if font.face.charToGlyph.get(ord(char), 0) <= 0
    ]
    if missing:
        raise ValueError(f"Missing nonzero Chinese glyphs: {', '.join(missing)}")
    pdfmetrics.registerFont(font)
    buffer = BytesIO()
    page = canvas.Canvas(buffer, pagesize=(300, 100))
    page.setFont(name, 14)
    page.drawString(12, 50, PROBE_TEXT)
    page.showPage()
    page.save()
    data = buffer.getvalue()
    if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
        raise ValueError("Chinese probe did not produce complete PDF bytes")
    reader = PdfReader(BytesIO(data))
    if len(reader.pages) != 1 or PROBE_TEXT not in reader.pages[0].extract_text():
        raise ValueError("Chinese probe PDF did not preserve all probe characters on one page")


def find_font(directory=FONT_DIRECTORY):
    """Probe preferred names, then all other .ttf/.ttc files in stable order."""
    try:
        entries = sorted(directory.iterdir(), key=lambda path: (path.name.casefold(), path.name))
    except OSError as error:
        raise ValueError(
            f"Cannot list font directory {directory}. Font directory entries: <unavailable>: {error}"
        ) from error
    files = {path.name.casefold(): path for path in entries if path.is_file()}
    preferred = [files[name.casefold()] for name in PREFERRED_FONTS if name.casefold() in files]
    candidates = preferred + [
        path
        for path in entries
        if path.is_file() and path.suffix.lower() in {".ttf", ".ttc"} and path not in preferred
    ]
    for path in candidates:
        try:
            validate_font(path)
        except Exception as error:
            # Unsupported or malformed installed fonts must not stop the search.
            print(
                f"Rejected PDF font {path.name}: {type(error).__name__}: {error}", file=sys.stderr
            )
            continue
        return path.resolve()
    listing = ", ".join(path.name for path in entries) or "<empty>"
    raise ValueError(
        f"No usable CJK TrueType font in {directory}. Font directory entries: {listing}"
    )


def configure_font(directory, github_env):
    path = find_font(directory)
    with github_env.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"TOPIC_PDF_FONT={path.as_posix()}\n")
    print(f"Verified Chinese glyphs and PDF rendering: TOPIC_PDF_FONT={path.as_posix()}")
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fonts-dir", type=Path, default=FONT_DIRECTORY)
    parser.add_argument("--github-env", type=Path, default=os.environ.get("GITHUB_ENV"))
    args = parser.parse_args()
    if args.github_env is None:
        parser.error("GITHUB_ENV or --github-env is required")
    try:
        configure_font(args.fonts_dir, args.github_env)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Windows CJK PDF font configuration failed: {error}\n")


if __name__ == "__main__":
    main()
