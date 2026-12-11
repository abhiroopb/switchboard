"""Compose cards, the zoomed recording and fades on one 30 fps grid, one frame in memory at a time.

ffmpeg decodes the recording onto the 30 fps grid (elapsed time kept, pictures held or dropped
as the grid needs), Python crops and composites each frame with OpenCV at sub-pixel precision,
and a second ffmpeg encodes raw frames at exactly n/30 s. No PyAV, no browser.
"""
import csv
from fractions import Fraction
import json
import math
from pathlib import Path
import subprocess
import sys

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ffmpeg_tools import ffmpeg, probe  # noqa: E402
from plan import FPS, TIMESCALE, fit_screen_rect  # noqa: E402


def check_content(source, screen):
    """Fail when a near-white crop hides visible source content, such as a loading state."""
    def blank(image):
        sample = image[::4, ::4, :3].astype(np.float32)
        return bool((sample.min(axis=2) > 240).mean() > .98 and sample.std() < 5)
    if blank(screen) and not blank(source):
        raise ValueError('Near-uniform white demo frame hides nonblank source content')


def warp_screen(image, crop, width, height):
    x, y, w, h = crop
    source_height, source_width = image.shape[:2]
    if not (all(math.isfinite(v) for v in crop) and w > 0 and h > 0 and x >= -1e-7 and y >= -1e-7
            and x + w <= source_width + 1e-7 and y + h <= source_height + 1e-7):
        raise ValueError(f'Crop exits source bounds: {crop} in {source_width}x{source_height}')
    matrix = np.array([[width / w, 0, -x * width / w], [0, height / h, -y * height / h]], dtype=np.float64)
    return cv2.warpAffine(image, matrix, (width, height), flags=cv2.INTER_CUBIC,
                          borderMode=cv2.BORDER_REPLICATE)


def remove_white_matte(rgba):
    """Opaque monochrome-on-white asset: clear only the connected white exterior."""
    if np.any(rgba[:, :, 3] != 255):
        raise ValueError('White matte removal is only for opaque assets; keep supplied alpha')
    gray = rgba[:, :, :3].mean(axis=2)
    background = float(np.median([gray[0, 0], gray[0, -1], gray[-1, 0], gray[-1, -1]]))
    if background < 240:
        raise ValueError('A white matte asset needs white corners')
    foreground = float(gray.min())
    exterior = (gray > 40).astype(np.uint8)
    cv2.floodFill(exterior, None, (0, 0), 2)
    outside = exterior == 2
    result = rgba.copy()
    result[outside, 3] = np.round(255 * np.clip((background - gray[outside]) /
                                                max(1, background - foreground), 0, 1)).astype(np.uint8)
    result[outside, :3] = round(foreground)
    return result


class IconAnimation:
    """A supplied icon loop (video with or without alpha), sampled on the 30 fps grid and looped."""

    def __init__(self, config, scale=1.0):
        self.rect = tuple(round(v * scale) for v in config['rect'])
        self.replace_rect = tuple(round(v * scale) for v in config['replace_rect'])
        stream = next(s for s in probe(config['file'])['streams'] if s['codec_type'] == 'video')
        w, h = stream['width'], stream['height']
        # Stream one source frame at a time; only the small resized frames are kept.
        reader = subprocess.Popen([ffmpeg(), '-v', 'error', '-nostdin', '-i', config['file'],
                                   '-vf', f'fps={FPS}', '-f', 'rawvideo', '-pix_fmt', 'rgba', '-'],
                                  stdout=subprocess.PIPE)
        self.frames = []
        size = self.rect[2:]
        while True:
            raw = reader.stdout.read(w * h * 4)
            if len(raw) < w * h * 4:
                break
            rgba = np.frombuffer(raw, np.uint8).reshape(h, w, 4)
            if config.get('matte') == 'white':
                rgba = remove_white_matte(cv2.resize(rgba, size, interpolation=cv2.INTER_AREA))
            else:
                # Premultiply before resizing real alpha so edges do not pick up dark halos.
                alpha = rgba[:, :, 3:4].astype(np.float32) / 255
                premult = cv2.resize(rgba[:, :, :3] * alpha, size, interpolation=cv2.INTER_AREA)
                alpha = cv2.resize(alpha, size, interpolation=cv2.INTER_AREA)[:, :, None]
                rgb = np.divide(premult, alpha, out=np.zeros_like(premult), where=alpha > 0)
                rgba = np.concatenate([rgb, alpha * 255], axis=2).round().astype(np.uint8)
            self.frames.append(rgba)
        reader.stdout.close()
        if reader.wait() or not self.frames:
            raise ValueError(f"Animation could not be decoded: {config['file']}")

    def at(self, seconds):
        return self.frames[int(round(max(0, seconds) * FPS)) % len(self.frames)]


def animate_card(image, seconds, animation=None):
    """Cover the baked static icon with its background, then composite the loop frame."""
    if animation is None:
        return image
    x, y, width, height = animation.rect
    rx, ry, rw, rh = animation.replace_rect
    ih, iw = image.shape[:2]
    if not (0 <= x < x + width <= iw and 0 <= y < y + height <= ih
            and 0 < rx < rx + rw < iw and 0 < ry < ry + rh < ih):
        raise ValueError('Icon geometry exits the canvas')
    result = image.copy()
    result[ry:ry + rh, rx:rx + rw] = image[ry - 1, rx - 1]
    rgba = animation.at(seconds)
    alpha = rgba[:, :, 3:4].astype(np.float32) / 255
    result[y:y + height, x:x + width] = np.round(rgba[:, :, :3] * alpha +
                                                 result[y:y + height, x:x + width] * (1 - alpha)).astype(np.uint8)
    return result


def source_duration(info):
    video = next(s for s in info['streams'] if s['codec_type'] == 'video')
    return Fraction(str(video.get('duration') or info['format']['duration']))


def render(source, work, crop_at, *, offset, fade, outro, canvas, screen_rect,
           icon_animations=None, crop_right=0, icon_scale=1.0):
    """Write work/native-video.mp4 plus per-frame crop and fade CSVs. Returns the timing record."""
    cv2.setNumThreads(2)
    source, work = Path(source), Path(work)
    info = probe(source)
    stream = next(s for s in info['streams'] if s['codec_type'] == 'video')
    source_width, source_height = stream['width'], stream['height']
    if type(crop_right) is not int or not 0 <= crop_right < source_width:
        raise ValueError('source_crop_right must be whole pixels smaller than the source width')
    duration = source_duration(info)
    step = Fraction(1, FPS)
    offset, fade, outro = (Fraction(str(v)) for v in (offset, fade, outro))
    intended_total = offset + duration + outro - fade
    # One grid for cards, fades and zooms. Only the final hold rounds up, by under one frame.
    all_pts = [n * step for n in range(math.ceil(intended_total / step))]
    total = len(all_pts) * step
    intro_pts = [t for t in all_pts if t < offset]
    tail_start = offset + duration
    body_pts = [t - offset for t in all_pts if offset <= t < tail_start]
    tail_pts = [t for t in all_pts if t >= tail_start]
    width, height = canvas
    images = {kind: cv2.cvtColor(cv2.imread(str(work / f'{kind}.png')), cv2.COLOR_BGR2RGB)
              for kind in ('intro', 'body', 'outro')}
    for kind, image in images.items():
        if image.shape[:2] != (height, width):
            raise ValueError(f'{kind} card is {image.shape[1]}x{image.shape[0]}, canvas is {width}x{height}')
    x, y, sw, sh = fit_screen_rect(screen_rect, source_width - crop_right, source_height)
    if not (x >= 0 and y >= 0 and x + sw <= width and y + sh <= height):
        raise ValueError('Screen rectangle exits the canvas')
    animations = {kind: IconAnimation(config, icon_scale) for kind, config in (icon_animations or {}).items()}

    decode_log = (work / 'decode.log').open('w', encoding='utf-8')
    decoder = subprocess.Popen(
        [ffmpeg(), '-v', 'error', '-nostdin', '-i', str(source), '-map', '0:v:0', '-an',
         '-vf', f'setpts=PTS-STARTPTS,fps={FPS}:start_time=0,format=rgb24',
         '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], stdout=subprocess.PIPE, stderr=decode_log)
    encoder = subprocess.Popen(
        [ffmpeg(), '-v', 'error', '-nostdin', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
         '-s', f'{width}x{height}', '-framerate', str(FPS), '-i', '-',
         '-c:v', 'libx264', '-preset', 'fast', '-crf', '18', '-profile:v', 'high', '-bf', '0',
         '-pix_fmt', 'yuv420p', '-threads', '2', '-video_track_timescale', str(TIMESCALE),
         '-movflags', '+faststart', str(work / 'native-video.mp4')], stdin=subprocess.PIPE)

    def emit(image):
        encoder.stdin.write(np.ascontiguousarray(image, dtype=np.uint8).tobytes())

    frame_bytes = source_width * source_height * 3
    held = content_checks = 0
    failed = True
    try:
        with (work / 'native-crop-values.csv').open('w', newline='', encoding='utf-8') as file, \
                (work / 'fade-values.csv').open('w', newline='', encoding='utf-8') as fade_file:
            writer = csv.writer(file)
            writer.writerow(['source_frame', 'source_seconds', 'output_seconds', 'x', 'y', 'width', 'height'])
            fade_writer = csv.writer(fade_file)
            fade_writer.writerow(['output_seconds', 'intro_alpha', 'outro_alpha', 'held'])
            for pts in intro_pts:
                emit(animate_card(images['intro'], float(pts), animations.get('intro')))
            pixels = None
            next_check = 0.0
            for i, seconds in enumerate(body_pts):
                raw = decoder.stdout.read(frame_bytes)
                if len(raw) == frame_bytes:
                    pixels = np.frombuffer(raw, np.uint8).reshape(source_height, source_width, 3)
                    pixels = pixels[:, :source_width - crop_right]
                    is_held = 0
                elif pixels is None:
                    raise ValueError('The recording decoded to no frames')
                else:
                    held += 1
                    is_held = 1
                crop = crop_at(float(seconds), source_width, source_height)
                writer.writerow([i, float(seconds), float(offset + seconds), *crop])
                canvas_frame = animate_card(images['body'], float(seconds), animations.get('body')).copy()
                canvas_frame[y:y + sh, x:x + sw] = warp_screen(pixels, crop, sw, sh)
                if float(seconds) >= next_check:
                    try:
                        check_content(pixels, canvas_frame[y:y + sh, x:x + sw])
                    except ValueError as error:
                        raise ValueError(f'{error} at source {float(seconds):.3f}s') from error
                    content_checks += 1
                    next_check = float(seconds) + .5
                intro_alpha = .5 + .5 * math.cos(math.pi * min(1, float(seconds / fade)))
                outro_alpha = .5 - .5 * math.cos(math.pi * max(0, float((seconds - duration + fade) / fade)))
                if intro_alpha > 1e-12:
                    card = animate_card(images['intro'], float(offset + seconds), animations.get('intro'))
                    canvas_frame = cv2.addWeighted(card, intro_alpha, canvas_frame, 1 - intro_alpha, 0)
                else:
                    intro_alpha = 0.0
                if outro_alpha > 1e-12:
                    card = animate_card(images['outro'], float(seconds - duration + fade), animations.get('outro'))
                    canvas_frame = cv2.addWeighted(canvas_frame, 1 - outro_alpha, card, outro_alpha, 0)
                else:
                    outro_alpha = 0.0
                fade_writer.writerow([float(offset + seconds), intro_alpha, outro_alpha, is_held])
                emit(canvas_frame)
                if i % 300 == 0:
                    print(f'Compose: {i}/{len(body_pts)} body frames', flush=True)
            # The fps filter can end a frame or two short of the grid; more means the decode broke.
            if held > 2:
                raise ValueError(f'The recording stopped decoding {held} frames early: see {work / "decode.log"}')
            for pts in tail_pts:
                emit(animate_card(images['outro'], float(pts - tail_start + fade), animations.get('outro')))
        failed = False
    finally:
        decoder.kill()
        decoder.stdout.close()
        decoder.wait()
        decode_log.close()
        if failed:
            encoder.kill()  # never let a partial render finish as a playable file
        try:
            encoder.stdin.close()
        except OSError:
            pass
        code = encoder.wait()
    if code:
        raise RuntimeError(f'Encoder exited with {code}')
    result = {'output_frames': len(all_pts), 'body_frames': len(body_pts),
              'source_duration': float(duration), 'duration': float(total),
              'intended_duration': float(intended_total), 'cadence': f'CFR {FPS}',
              'output_time_base': f'1/{TIMESCALE}', 'canvas': [width, height],
              'held_last_frames': held, 'source_crop_right': crop_right, 'screen_rect': [x, y, sw, sh],
              'icon_animations': sorted(animations), 'content_checks': content_checks,
              'resampling': f'ffmpeg fps={FPS} filter on the source timeline'}
    (work / 'native-timing.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    return result


def verify(video, timing):
    """Check the muxed stream, not only the plan: frame count, n/30 timestamps and duration."""
    from cfr import probe as cfr_probe
    data = cfr_probe(video)
    times = sorted(float(p['pts_time']) for p in data['packets'])
    first = times[0] if times else 0
    if len(times) != timing['output_frames']:
        raise AssertionError(f"Encoded {len(times)} frames, planned {timing['output_frames']}")
    if not all(abs((t - first) - n / FPS) < 1e-4 for n, t in enumerate(times)):
        raise AssertionError('Encoded timestamps are off the 30 fps grid')
    duration = float(data['streams'][0].get('duration') or data['format']['duration'])
    if abs(duration - timing['duration']) > .002:
        raise AssertionError(f"Encoded duration {duration} differs from planned {timing['duration']}")
    return {'encoded_frames': len(times), 'timestamp_match': True, 'video_duration': duration}
