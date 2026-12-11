"""Timing, zoom, mute and naming rules. Pure Python: no ffmpeg, no images.

Every time here is in source seconds unless a name says otherwise. The rules never cut or
stretch the source timeline: zooms crop in place and mutes silence in place.
"""
import csv
import json
import math
from pathlib import Path
import re

FPS = 30
TIMESCALE = 30000
FADE = 1.6                      # card crossfade, cosine
MUSIC_DUCK, MUSIC_END_FADE = 2.4, 2.4
MUSIC_OPEN_DB, MUSIC_BED_DB = -4, -17
ZOOM_EASE, ZOOM_MAX_SCALE, ZOOM_MAX_SECONDS = 1.5, 1.8, 33
ZOOM_LEAD = 1.8                 # ease starts 1.8 s before the event, reaching target 0.3 s before it
ZOOM_KINDS = ('click', 'selection', 'focus-typing')
FILLERS = ('um', 'umm', 'uh', 'uhh', 'ah', 'ahh', 'aah', 'erm')
DEFAULT_SCREEN_RECT = (0.0833333, 0.0740741, 0.8333333, 0.8333333)  # x, y, w, h as canvas fractions


def card_hold(*text):
    """Orient, read every visible word at 3.5 words/s, settle; round up; never under 4 s."""
    return max(4, math.ceil(0.5 + sum(len(t.split()) for t in text if t) / 3.5 + 0.5))


def card_timing(title, profile):
    shared = (profile.get('disclosure', ''), profile.get('logo_text', ''))
    return card_hold(title, *shared), card_hold(profile.get('outro_title', ''), *shared)


def complete_zoom(event):
    """Fill in ease and end from the observed event: hold 1 s past the interaction, then ease out."""
    event = dict(event)
    event['ease'] = ZOOM_EASE
    event.setdefault('interaction_end', event['start'])
    event.setdefault('end', max(event['start'] + ZOOM_EASE, event['interaction_end']) + 1 + ZOOM_EASE)
    return event


def validate_plan(plan, source_hash, duration):
    """Zooms and mutes only, both in source seconds. The format has no way to express a cut."""
    if plan.get('source_sha256') != source_hash:
        raise ValueError("Edit plan must match this source's SHA-256")
    if set(plan) != {'source_sha256', 'zooms', 'mutes'}:
        raise ValueError('Edit plan holds only source_sha256, zooms and mutes: no timeline cuts')
    for kind in ('zooms', 'mutes'):
        previous = 0
        for event in plan[kind]:
            start, end = event['start'], event['end']
            if not (math.isfinite(start) and math.isfinite(end)
                    and previous <= start < end <= duration and str(event.get('reason', '')).strip()):
                raise ValueError(f'Invalid or overlapping {kind} interval at {start}: each needs a reason')
            previous = start if kind == 'zooms' else end
            if kind == 'zooms':
                ok = (1 < event['scale'] <= ZOOM_MAX_SCALE and 0 <= event['cx'] <= 1
                      and 0 <= event['cy'] <= 1 and event['ease'] == ZOOM_EASE
                      and 2 * ZOOM_EASE + 1 <= end - start <= ZOOM_MAX_SECONDS
                      and start - ZOOM_LEAD >= FADE and end <= duration - FADE
                      and event.get('kind') in ZOOM_KINDS
                      and start <= event.get('interaction_end', -1)
                      and abs(end - (max(start + ZOOM_EASE, event['interaction_end']) + 1 + ZOOM_EASE)) < 1e-6)
                if not ok:
                    raise ValueError(
                        f'Zoom at {start}s: needs kind click/selection/focus-typing, scale above 1 and at most '
                        f'{ZOOM_MAX_SCALE}, cx/cy in 0..1, a {ZOOM_LEAD}s lead clear of the {FADE}s card fades, '
                        'and end = max(start+1.5, interaction_end) + 2.5')
            elif event['kind'] not in ('filler', 'pause') or end - start < 0.02:
                raise ValueError('A mute needs kind filler or pause and at least 20 ms')
    return plan


def mute_filter(events):
    """10 ms ramps inside each reviewed interval avoid clicks and keep the words around it."""
    gain = '1'
    for e in events:
        s, end = e['start'], e['end']
        ramp = f'if(lt(t,{s + 0.01}),({s + 0.01}-t)/0.01,if(gt(t,{end - 0.01}),(t-{end - 0.01})/0.01,0))'
        gain += f'*if(between(t,{s},{end}),{ramp},1)'
    return f"aeval=exprs='val(0)*({gain})|val(1)*({gain})'"


def automatic_mutes(records, silence_log, duration):
    """Fillers from word timestamps (when a transcript exists) and pauses over 1 s below -40 dBFS."""
    events = []
    for segment in records:
        for word in segment.get('words') or []:
            if word['word'].strip().lower().strip('.,!?') in FILLERS and word['end'] - word['start'] >= 0.02:
                events.append({'start': word['start'], 'end': word['end'], 'kind': 'filler',
                               'reason': 'ASR-identified filler; listen at this boundary in QA.'})
    start = None
    for match in re.finditer(r'silence_(start|end): ([0-9.]+)', silence_log):
        if match[1] == 'start':
            start = float(match[2])
        elif start is not None:
            end = min(duration, float(match[2]))
            if end - start > 1:
                events.append({'start': start + 0.15, 'end': end - 0.15, 'kind': 'pause',
                               'reason': 'Measured silence below -40 dBFS for over one second.'})
            start = None
    if start is not None and duration - start > 1:
        events.append({'start': start + 0.15, 'end': duration - 0.15, 'kind': 'pause',
                       'reason': 'Measured trailing silence below -40 dBFS.'})
    merged = []
    for event in sorted(events, key=lambda e: e['start']):
        if merged and event['start'] <= merged[-1]['end']:
            merged[-1]['end'] = max(merged[-1]['end'], event['end'])
            if event['kind'] == 'filler':
                merged[-1]['kind'] = 'filler'
        else:
            merged.append(event)
    return merged


def zoom_target(event):
    size = 1 / event['scale']
    return (min(1 - size, max(0, event['cx'] - size / 2)),
            min(1 - size, max(0, event['cy'] - size / 2)), size)


def zoom_groups(events):
    """Cycles whose lead overlaps the previous ease-out share one still crop, never a pan."""
    groups = []
    for event in events:
        start = event['start'] - ZOOM_LEAD
        if groups and start < groups[-1]['end']:
            group = groups[-1]
            group['end'] = max(group['end'], event['end'])
            group['scale'] = min(group['scale'], event['scale'])
            group['events'].append(event)
        else:
            groups.append({**event, 'start': start, 'events': [event]})
    for group in groups:
        # Widen the first-click crop until every click in the group has a 3% margin.
        while True:
            x, y, size = zoom_target(group)
            if all(x <= e['cx'] <= x + size and y <= e['cy'] <= y + size
                   and (len(group['events']) == 1 or
                        x + .03 * size <= e['cx'] <= x + .97 * size
                        and y + .03 * size <= e['cy'] <= y + .97 * size)
                   for e in group['events']) or group['scale'] <= 1.000001:
                break
            group['scale'] = max(1, group['scale'] - .01)
    return groups


def zoom_moves(events):
    """(start, end, from, to) cosine moves: ease in ahead of the event, hold still, ease out."""
    full = (0., 0., 1.)
    moves = []
    for group in zoom_groups(events):
        target = zoom_target(group)
        moves.append((group['start'], group['start'] + group['ease'], full, target))
        moves.append((group['end'] - group['ease'], group['end'], target, full))
    return moves


def zoom_crop(events, seconds, width, height, crop_right=0):
    """Crop rectangle (x, y, w, h) in source pixels at a source time, after a fixed right-edge trim."""
    if type(crop_right) is not int or not 0 <= crop_right < width:
        raise ValueError('source_crop_right must be whole pixels smaller than the source width')
    if crop_right:
        events = [dict(e, cx=min(1, e['cx'] * width / (width - crop_right))) for e in events]
        width -= crop_right
    x, y, size = 0.0, 0.0, 1.0
    for start, end, before, after in zoom_moves(events):
        if seconds < start:
            break
        phase = min(1, (seconds - start) / (end - start))
        weight = .5 - .5 * math.cos(math.pi * phase)
        x, y, size = (a + (b - a) * weight for a, b in zip(before, after))
        if seconds < end:
            break
    return x * width, y * height, size * width, size * height


def music_gain(t, offset):
    """ffmpeg volume expression: rise from silence to -4 dB over the intro, duck to -17 dB under speech."""
    onset = f'(0.5-0.5*cos(PI*min(1,max(0,{t}/{offset}))))'
    progress = f'min(1,max(0,({t}-{offset})/{MUSIC_DUCK}))'
    span = MUSIC_BED_DB - MUSIC_OPEN_DB
    return f'{onset}*pow(10,({MUSIC_OPEN_DB}{span:+}*(0.5-0.5*cos(PI*({progress}))))/20)'


def fit_screen_rect(bounds, source_width, source_height):
    """Fit the source aspect inside the panel without stretching, centered."""
    x, y, width, height = bounds
    scale = min(width / source_width, height / source_height)
    sw, sh = round(source_width * scale), round(source_height * scale)
    sw, sh = sw - sw % 2, sh - sh % 2
    return x + (width - sw) // 2, y + (height - sh) // 2, sw, sh


def screen_rect_pixels(profile, canvas_w, canvas_h):
    """screen_rect in the profile is canvas fractions, so one profile serves 1080p and 4K."""
    fx, fy, fw, fh = profile.get('screen_rect') or DEFAULT_SCREEN_RECT
    return round(fx * canvas_w), round(fy * canvas_h), round(fw * canvas_w), round(fh * canvas_h)


def video_filename(title):
    """Keep the approved title readable; swap filesystem separators for spaced dashes."""
    stem = re.sub(r'\s*[:/\\<>"|?*\x00-\x1f]\s*', ' - ', title)
    stem = re.sub(r'\s+', ' ', stem).strip(' .')
    if not stem or not stem.strip('- '):
        raise ValueError('A nonempty video title is required')
    return stem + '.mp4'


def delivery_paths(out, title=None):
    """Paths relative to the video folder, used as manifest hash keys."""
    title = title if title is not None else (Path(out) / 'title.txt').read_text(encoding='utf-8').strip()
    video = video_filename(title)
    return {'video.mp4': video, 'master-4k.mp4': 'work/master-4k.mp4',
            'sound-off.mp4': 'work/' + video[:-4] + ' (sound-off).mp4',
            **{name: name for name in ('title.txt', 'description.txt', 'transcript.txt')},
            **{name: 'work/package/' + name for name in
               ('captions.srt', 'captions.json', 'thumbnail.jpg', 'manifest.json', 'qa.json',
                'review.md', 'quality-review.md', 'retention.json', 'retention-result.json')}}


def verify_crops(path, events):
    """Check the written crop values: full view between cycles, smooth ramps, still holds, speed caps."""
    with Path(path).open(encoding='utf-8') as file:
        rows = [{key: float(value) for key, value in row.items()} for row in csv.DictReader(file)]
    results = []
    source_width = max((r['width'] for r in rows), default=1)
    source_height = max((r['height'] for r in rows), default=1)
    groups = zoom_groups(events)
    for r in rows:
        if not any(e['start'] <= r['source_seconds'] <= e['end'] for e in groups):
            if not (abs(r['x']) < 1e-7 and abs(r['y']) < 1e-7 and abs(r['width'] - source_width) < 1e-7
                    and abs(r['height'] - source_height) < 1e-7):
                raise AssertionError(f"Frame at {r['source_seconds']:.3f}s is outside a zoom but not full view")
    for event in groups:
        start, end, ease = event['start'], event['end'], event['ease']
        ramp = [r for r in rows if start <= r['source_seconds'] <= start + ease]
        fall = [r for r in rows if end - ease <= r['source_seconds'] <= end]
        hold = [r for r in rows if start + ease <= r['source_seconds'] <= end - ease]
        if event['scale'] > 1:
            assert all(b['width'] < a['width'] for a, b in zip(ramp, ramp[1:])), 'Stepped or reversed zoom-in'
            assert all(b['width'] > a['width'] for a, b in zip(fall, fall[1:])), 'Stepped or reversed zoom-out'
        assert all(all(abs(r[k] - hold[0][k]) < 1e-7 for k in ('x', 'y', 'width', 'height'))
                   for r in hold), 'Zoom hold drifts'
        fractional = sum(abs(r['width'] - round(r['width'])) > 1e-7 for r in ramp)
        assert event['scale'] == 1 or fractional or len(ramp) < 3, 'Crop values snapped to whole pixels'
        active = [r for r in rows if start <= r['source_seconds'] <= end]
        scale = max((source_width / r['width'] for r in active), default=1)
        scale_speed = position_speed = 0
        for a, b in zip(active, active[1:]):
            dt = b['source_seconds'] - a['source_seconds']
            scale_speed = max(scale_speed, abs(source_width / b['width'] - source_width / a['width']) / dt)
            position_speed = max(position_speed, abs(b['x'] - a['x']) / source_width / dt,
                                 abs(b['y'] - a['y']) / source_height / dt)
        assert scale <= ZOOM_MAX_SCALE + 1e-6, 'Zoom exceeds 1.8x'
        assert scale_speed <= .950001 and position_speed <= .500001, 'Zoom moves faster than the limits'
        results.append({'start': start, 'end': end, 'ramp_frames': len(ramp), 'hold_frames': len(hold),
                        'fractional_ramp_frames': fractional, 'monotonic': True, 'hold_stable': True,
                        'ease_seconds': ease, 'max_scale': scale, 'max_scale_per_second': scale_speed,
                        'max_axis_fraction_per_second': position_speed,
                        'event_count': len(event['events']), 'hold_seconds': end - start - 2 * ease})
    return results


def load_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))
