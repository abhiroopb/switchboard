#!/usr/bin/env python3
"""Dry-run sample: make a short demo video from made-up inputs, offline, and check the result.

python sample.py DEST [--canvas 1080|2160]

DEST must not exist. Everything is invented here: a fake app screen recording with a cursor and one
click, synthetic narration with a long pause, a synthetic music bed with its own checksum, an SRT,
a plain logo, an RGBA icon loop and a neutral profile. No network, no speech recognition, no brand.
"""
import argparse
import json
import math
from pathlib import Path
import struct
import subprocess
import sys
import wave

import numpy as np
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from cards import MONO, SANS, font  # noqa: E402
from ffmpeg_tools import digest, ffmpeg  # noqa: E402
import produce  # noqa: E402

W, H, FPS, SECONDS = 1280, 720, 30, 12
BUTTON = (980, 560, 1200, 616)          # x0, y0, x1, y1 of the made-up "Create report" button
CLICK = 6.0
TITLE = 'Sample app: Build a weekly report'


def ui_frame(t, faces):
    """One frame of an invented dashboard. The click at 6 s opens a report panel."""
    big, mid, small = faces
    img = Image.new('RGB', (W, H), '#f7f7f5')
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, 56), fill='#22252a')
    d.text((24, 28), 'Sample app', font=mid, fill='white', anchor='lm')
    d.rectangle((0, 56, 220, H), fill='#ecebe7')
    for i, item in enumerate(['Overview', 'Reports', 'Settings']):
        d.text((24, 96 + i * 44), item, font=small, fill='#22252a', anchor='lm')
    for i, (label, value) in enumerate([('Visits', '1,204'), ('Sign-ups', '87'), ('Tasks done', '342')]):
        x = 260 + i * 330
        d.rounded_rectangle((x, 90, x + 300, 230), 12, fill='white', outline='#dddbd5')
        d.text((x + 20, 120), label, font=small, fill='#666', anchor='lm')
        d.text((x + 20, 180), value, font=big, fill='#22252a', anchor='lm')
    d.rounded_rectangle((260, 260, 1220, 520), 12, fill='white', outline='#dddbd5')
    for i in range(12):
        bar = 40 + 60 * (0.5 + 0.5 * math.sin(i * 0.9))
        d.rectangle((300 + i * 74, 500 - bar * 2, 340 + i * 74, 500), fill='#7a8ca6')
    pressed = CLICK <= t < CLICK + 0.25
    d.rounded_rectangle(BUTTON, 10, fill='#1f5fbf' if not pressed else '#163f80')
    d.text(((BUTTON[0] + BUTTON[2]) / 2, (BUTTON[1] + BUTTON[3]) / 2), 'Create report', font=small,
           fill='white', anchor='mm')
    if t >= CLICK + 0.3:
        d.rounded_rectangle((700, 380, 1200, 548), 12, fill='#ffffff', outline='#1f5fbf', width=3)
        d.text((724, 414), 'Weekly report ready', font=mid, fill='#22252a', anchor='lm')
        d.text((724, 460), '3 charts, 12 rows, sample data', font=small, fill='#555', anchor='lm')
    # Cursor glides to the button, clicks, then rests.
    target = ((BUTTON[0] + BUTTON[2]) / 2, (BUTTON[1] + BUTTON[3]) / 2)
    k = min(1, max(0, (t - 3) / (CLICK - 3 - 0.3)))
    k = .5 - .5 * math.cos(math.pi * k)
    cx, cy = 640 + (target[0] - 640) * k, 300 + (target[1] - 300) * k
    d.polygon([(cx, cy), (cx, cy + 22), (cx + 6, cy + 16), (cx + 14, cy + 16)], fill='black', outline='white')
    return img


def synth_voice(path, seconds=SECONDS, rate=48000):
    """Speech-like bursts (three partials, syllable envelopes) with a long pause from 7.6 s to 9.4 s."""
    rng = np.random.default_rng(7)
    t = np.arange(int(seconds * rate)) / rate
    signal = np.zeros_like(t)
    pos = 0.4
    while pos < seconds - 0.4:
        if 7.6 <= pos < 9.4:
            pos = 9.4
            continue
        length = rng.uniform(0.12, 0.28)
        mask = (t >= pos) & (t < pos + length)
        env = np.sin(np.pi * (t[mask] - pos) / length) ** 2
        f0 = rng.uniform(110, 150)
        signal[mask] += env * (np.sin(2 * np.pi * f0 * t[mask]) + .5 * np.sin(2 * np.pi * 2.7 * f0 * t[mask])
                               + .25 * np.sin(2 * np.pi * 5.1 * f0 * t[mask]))
        pos += length + rng.uniform(0.04, 0.18)
    signal += rng.normal(0, 0.002, t.size)
    write_wav(path, 0.3 * signal / np.abs(signal).max(), rate)


def synth_music(path, seconds=20, rate=48000):
    """A soft chord pad: invented, licence-free test material."""
    t = np.arange(int(seconds * rate)) / rate
    chords = [(220, 277.18, 329.63), (196, 246.94, 293.66), (174.61, 220, 261.63), (196, 246.94, 329.63)]
    signal = np.zeros_like(t)
    for i, chord in enumerate(chords):
        mask = (t >= i * 5) & (t < (i + 1) * 5)
        local = t[mask] - i * 5
        env = np.minimum(1, local / 0.8) * np.minimum(1, (5 - local) / 0.8)
        for f in chord:
            signal[mask] += env * np.sin(2 * np.pi * f * t[mask])
    write_wav(path, 0.2 * signal / np.abs(signal).max(), rate)


def write_wav(path, samples, rate):
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b''.join(struct.pack('<h', int(max(-1, min(1, s)) * 32767)) for s in samples))


def icon_loop(path, size=100, frames=12):
    """A small RGBA loop: a translucent dot orbiting, written as QuickTime Animation with alpha."""
    proc = subprocess.Popen([ffmpeg(), '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgba',
                             '-s', f'{size}x{size}', '-framerate', '12', '-i', '-', '-c:v', 'qtrle',
                             '-pix_fmt', 'argb', str(path)], stdin=subprocess.PIPE)
    for i in range(frames):
        img = Image.new('RGBA', (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        a = 2 * math.pi * i / frames
        cx, cy = size / 2 + 28 * math.cos(a), size / 2 + 28 * math.sin(a)
        d.ellipse((cx - 14, cy - 14, cx + 14, cy + 14), fill=(31, 95, 191, 200))
        proc.stdin.write(img.tobytes())
    proc.stdin.close()
    if proc.wait():
        raise RuntimeError('icon loop encode failed')


def make_inputs(dest):
    dest.mkdir(parents=True)
    assets = dest / 'assets'
    assets.mkdir()
    faces = (font({}, 'font', SANS, 44), font({}, 'font', SANS, 26), font({}, 'font', SANS, 18))
    encoder = subprocess.Popen([ffmpeg(), '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
                                '-s', f'{W}x{H}', '-framerate', str(FPS), '-i', '-', '-c:v', 'libx264',
                                '-preset', 'veryfast', '-pix_fmt', 'yuv420p', '-threads', '2',
                                str(dest / 'screen.mp4')], stdin=subprocess.PIPE)
    for n in range(SECONDS * FPS):
        encoder.stdin.write(ui_frame(n / FPS, faces).tobytes())
    encoder.stdin.close()
    if encoder.wait():
        raise RuntimeError('screen encode failed')
    synth_voice(dest / 'narration.wav')
    subprocess.run([ffmpeg(), '-v', 'error', '-y', '-i', str(dest / 'screen.mp4'), '-i', str(dest / 'narration.wav'),
                    '-map', '0:v', '-map', '1:a', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '160k', '-shortest',
                    str(dest / 'sample-recording.mp4')], check=True)
    synth_music(assets / 'pad.wav')
    (assets / 'music.json').write_text(json.dumps({
        'file': 'pad.wav', 'title': 'Synthetic pad', 'author': 'sample.py',
        'license': 'Invented test material, no licence needed', 'license_url': 'https://example.com/',
        'sha256': digest(assets / 'pad.wav')}, indent=2), encoding='utf-8')
    logo = Image.new('RGBA', (360, 120), (0, 0, 0, 0))
    d = ImageDraw.Draw(logo)
    d.rounded_rectangle((0, 10, 100, 110), 24, fill='#1f5fbf')
    d.text((120, 60), 'Sample', font=font({}, 'font', SANS, 50), fill='#111111', anchor='lm')
    logo.save(assets / 'logo.png')
    icon_loop(assets / 'icon.mov')
    profile = {
        'name': 'Sample app', 'logo': 'logo.png', 'logo_text': 'Sample', 'footer': 'SAMPLE APP',
        'background': '#eeedeb', 'text_color': '#111111', 'outro_title': 'Try the sample app',
        'outro_url': 'https://example.com', 'disclosure': 'Made-up product and data, for testing only.',
        'music': 'music.json',
        # 4K-unit geometry (scaled to the canvas): the loop sits on the intro's top-right corner.
        'icon_animations': {'intro': {'file': 'icon.mov', 'rect': [3360, 280, 200, 200],
                                      'replace_rect': [3380, 300, 160, 160]}}}
    (assets / 'profile.json').write_text(json.dumps(profile, indent=2), encoding='utf-8')
    (dest / 'captions.srt').write_text(
        '1\n00:00:00,400 --> 00:00:03,000\nThis is a sample app with made-up data.\n\n'
        '2\n00:00:03,100 --> 00:00:06,000\nWe open Reports and press Create report.\n\n'
        '3\n00:00:06,100 --> 00:00:07,500\nThe weekly report is ready.\n\n'
        '4\n00:00:09,500 --> 00:00:11,600\nThat is the whole flow.\n', encoding='utf-8')
    cx, cy = (BUTTON[0] + BUTTON[2]) / 2 / W, (BUTTON[1] + BUTTON[3]) / 2 / H
    (dest / 'zooms.json').write_text(json.dumps([{
        'start': CLICK, 'interaction_end': CLICK + 0.3, 'kind': 'click', 'scale': 1.6,
        'cx': round(cx, 4), 'cy': round(cy, 4),
        'reason': 'Cursor presses Create report at 6.0 s (made-up sample, exact).'}], indent=2), encoding='utf-8')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('destination', type=Path)
    ap.add_argument('--canvas', type=int, choices=(1080, 2160), default=1080)
    a = ap.parse_args(argv)
    dest = a.destination.resolve()
    if dest.exists():
        ap.error('DEST must not exist')
    make_inputs(dest)
    before = digest(dest / 'sample-recording.mp4')
    out = produce.main([str(dest / 'sample-recording.mp4'), '--title', TITLE, '--zooms', str(dest / 'zooms.json'),
                        '--profile', str(dest / 'assets/profile.json'), '--captions', str(dest / 'captions.srt'),
                        '--no-transcribe', '--out-dir', str(dest / 'produced/sample-demo'),
                        '--canvas', str(a.canvas)])
    qa = json.loads((out / 'work/package/qa.json').read_text(encoding='utf-8'))
    manifest = json.loads((out / 'work/package/manifest.json').read_text(encoding='utf-8'))
    video = 'Sample app - Build a weekly report.mp4'
    names = {p.name for p in out.iterdir()}
    assert names == {'title.txt', 'description.txt', 'transcript.txt', video, 'work'}, names
    assert manifest['resolution'] == {'width': 1920, 'height': 1080}
    assert qa['cfr']['pass'] and qa['encoded_timing']['timestamp_match'] and qa['timeline_cuts'] == []
    assert qa['intro_hold'] == 5 and qa['outro_hold'] == 5, (qa['intro_hold'], qa['outro_hold'])
    assert abs(manifest['duration'] - (SECONDS + 5 + 5)) < 0.05, manifest['duration']
    assert any(m['kind'] == 'pause' for m in qa['edit_plan']['mutes']), 'the 1.8 s pause was not muted'
    assert len(qa['zoom_checks']) == 1 and qa['zoom_checks'][0]['max_scale'] <= 1.8 + 1e-6
    assert qa['caption_checks']['pass'], qa['caption_checks']
    assert qa['fade_checks']['pass']
    assert digest(dest / 'sample-recording.mp4') == before
    for name, expected in manifest['sha256s'].items():
        assert digest(out / name) == expected, name
    for name in ('qa-intro.png', 'qa-zoom-1.png', 'qa-zoom-1-phone.png', 'qa-outro.png', 'thumbnail.jpg',
                 'review.md', 'quality-review.md'):
        assert (out / 'work/package' / name).is_file(), name
    result = {'passed': True, 'folder': str(out), 'video': str(out / video), 'duration': manifest['duration'],
              'loudness_lufs': qa['loudness']['input_i'], 'true_peak_dbtp': qa['loudness']['input_tp'],
              'mutes': len(qa['edit_plan']['mutes']), 'zoom': qa['zoom_checks'][0]}
    (dest / 'sample-result.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result))
    return result


if __name__ == '__main__':
    main()
