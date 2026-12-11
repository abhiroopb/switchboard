"""Intro, body and outro cards: prepared PNGs from your design tool, or drawn here from the profile.

Drawn cards follow one neutral layout, given in 1920x1080 units and scaled to the canvas:
flat background with no gradient, device frame or shadow; logo top left at (160, 160), 144 wide;
an uppercase monospace eyebrow (the part of the title before a colon) above a large headline at
top 445; the disclosure at the bottom; the outro centers its call to action with the logo above.
The body card is the plain background plus an optional fixed footer under the recording.
"""
import os
from pathlib import Path
import sys

from PIL import Image, ImageDraw, ImageFont

SANS = ['C:/Windows/Fonts/segoeui.ttf', 'C:/Windows/Fonts/arial.ttf',
        '/System/Library/Fonts/Supplemental/Arial.ttf', '/System/Library/Fonts/Helvetica.ttc',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', '/usr/share/fonts/dejavu/DejaVuSans.ttf']
MONO = ['C:/Windows/Fonts/consolab.ttf', 'C:/Windows/Fonts/consola.ttf',
        '/System/Library/Fonts/Menlo.ttc', '/System/Library/Fonts/Supplemental/Courier New Bold.ttf',
        '/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf',
        '/usr/share/fonts/dejavu/DejaVuSansMono-Bold.ttf']
KINDS = ('intro', 'body', 'outro')


def resolve(profile, key):
    value = profile.get(key)
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        path = Path(profile['_dir']) / path
    return path.resolve(strict=True)


def font(profile, key, fallbacks, size):
    chosen = resolve(profile, key)
    candidates = [str(chosen)] if chosen else [p for p in fallbacks if os.path.exists(p)]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def color(value, default):
    return value or default


def wrap(draw, text, face, width):
    lines, line = [], ''
    for word in text.split():
        trial = (line + ' ' + word).strip()
        if line and draw.textlength(trial, font=face) > width:
            lines.append(line)
            line = word
        else:
            line = trial
    return lines + ([line] if line else [])


def spaced(draw, xy, text, face, fill, spacing, anchor_center=False):
    """Draw with letter spacing; anchor_center centers the whole run on x."""
    x, y = xy
    widths = [draw.textlength(ch, font=face) for ch in text]
    total = sum(widths) + spacing * max(0, len(text) - 1)
    if anchor_center:
        x -= total / 2
    for ch, w in zip(text, widths):
        draw.text((x, y), ch, font=face, fill=fill, anchor='ls')
        x += w + spacing
    return total


def headline_lines(draw, profile, text, s, width, start=140, floor=72, max_lines=3):
    size = start
    while True:
        face = font(profile, 'font', SANS, round(size * s))
        lines = wrap(draw, text, face, width * s)
        if len(lines) <= max_lines or size <= floor:
            return face, lines, size
        size -= 8


def place_logo(canvas, profile, s, x, y, center=False):
    path = resolve(profile, 'logo')
    if not path:
        return 0
    with Image.open(path) as logo:
        logo = logo.convert('RGBA')
        width = round(144 * s)
        height = round(logo.height * width / logo.width)
        logo = logo.resize((width, height), Image.LANCZOS)
        left = round(x - width / 2) if center else round(x)
        canvas.alpha_composite(logo, (left, round(y)))
    return height


def draw_card(kind, title, profile, size):
    """Draw one card at the canvas size. The title may be 'Eyebrow: Headline'."""
    w, h = size
    s = w / 1920
    bg = color(profile.get('background'), '#eeedeb')
    ink = color(profile.get('text_color'), '#111111')
    canvas = Image.new('RGBA', size, bg)
    draw = ImageDraw.Draw(canvas)
    disclosure = profile.get('disclosure', '')
    small = font(profile, 'font', SANS, round(20 * s))
    if kind == 'body':
        footer = profile.get('footer', '')
        if footer:
            mono = font(profile, 'mono_font', MONO, round(24 * s))
            spaced(draw, (w / 2, h - 80 * s + 24 * s), footer, mono, ink, 2 * s, anchor_center=True)
        return canvas.convert('RGB')
    if kind == 'intro':
        place_logo(canvas, profile, s, 160 * s, 160 * s)
        eyebrow, sep, headline = title.partition(':')
        eyebrow, headline = (eyebrow.strip(), headline.strip()) if sep else ('', title.strip())
        top = 445 * s
        if eyebrow:
            mono = font(profile, 'mono_font', MONO, round(24 * s))
            spaced(draw, (160 * s, top + 24 * s), eyebrow.upper(), mono, ink, 2 * s)
            top += (24 + 42) * s
        face, lines, px = headline_lines(draw, profile, headline, s, 1500)
        for i, line in enumerate(lines):
            draw.text((160 * s, top + (i + 1) * px * s), line, font=face, fill=ink, anchor='ls')
        lines = wrap(draw, disclosure, small, 1600 * s)
        for i, line in enumerate(lines):
            y = h - 45 * s - (len(lines) - 1 - i) * 20 * 1.45 * s
            draw.text((160 * s, y), line, font=small, fill=ink, anchor='ls')
    else:
        cta = profile.get('outro_title', '')
        face, lines, px = headline_lines(draw, profile, cta, s, 1500, start=98, floor=56)
        block = len(lines) * px * s
        top = (h - block) / 2
        url = profile.get('outro_url', '')
        logo_path = resolve(profile, 'logo')
        if logo_path:
            with Image.open(logo_path) as logo:
                logo_h = round(logo.height * round(144 * s) / logo.width)
            place_logo(canvas, profile, s, w / 2, top - 60 * s - logo_h, center=True)
        for i, line in enumerate(lines):
            draw.text((w / 2, top + (i + 1) * px * s), line, font=face, fill=ink, anchor='ms')
        if url:
            link = font(profile, 'font', SANS, round(32 * s))
            draw.text((w / 2, top + block + 70 * s), url, font=link, fill=ink, anchor='ms')
        lines = wrap(draw, disclosure, small, 1600 * s)
        for i, line in enumerate(lines):
            y = h - 45 * s - (len(lines) - 1 - i) * 20 * 1.45 * s
            draw.text((w / 2, y), line, font=small, fill=ink, anchor='ms')
    return canvas.convert('RGB')


def prepare(profile, title, size, work):
    """Write intro.png, body.png and outro.png at the canvas size into work/. Returns provenance."""
    work = Path(work)
    prepared = profile.get('cards')
    if prepared:
        if set(prepared) != set(KINDS):
            raise ValueError('Prepared cards need intro, body and outro images')
        if profile.get('cards_title') != title:
            raise ValueError('Title differs from the prepared cards: export new cards and update cards_title together')
        notes = {}
        for kind in KINDS:
            path = resolve({**profile, 'card': prepared[kind]}, 'card')
            with Image.open(path) as image:
                original = image.size
                if abs(original[0] * 9 - original[1] * 16) > 16:
                    raise ValueError(f'Prepared {kind} card must be 16:9, got {original}')
                image.convert('RGB').resize(size, Image.LANCZOS).save(work / f'{kind}.png')
            notes[kind] = {'source': str(path), 'original_size': list(original),
                           'upscaled': original[0] < size[0]}
        return {'mode': 'prepared', 'cards': notes}
    for kind in KINDS:
        draw_card(kind, title, profile, size).save(work / f'{kind}.png')
    return {'mode': 'drawn', 'font': str(resolve(profile, 'font') or 'system fallback'),
            'logo': str(resolve(profile, 'logo') or 'none')}


if __name__ == '__main__':
    import json
    profile_path = Path(sys.argv[1])
    profile = {**json.loads(profile_path.read_text(encoding='utf-8')), '_dir': str(profile_path.parent)}
    out = Path(sys.argv[3]) if len(sys.argv) > 3 else Path.cwd()
    out.mkdir(parents=True, exist_ok=True)
    print(json.dumps(prepare(profile, sys.argv[2], (1920, 1080), out), indent=2))
