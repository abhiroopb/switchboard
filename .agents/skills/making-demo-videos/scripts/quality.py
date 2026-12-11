"""Check caption timing and layout, and card-fade smoothness, without changing any words."""
import argparse
import csv
import json
import math
from pathlib import Path
import re


def seconds(value):
    h, m, s, ms = map(int, re.split('[:,.]', value.strip()))
    return h * 3600 + m * 60 + s + ms / 1000


def stamp(value):
    ms = round(value * 1000)
    return f'{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}'


def read_srt(text):
    cues = []
    for block in text.replace('\r\n', '\n').strip().split('\n\n'):
        lines = [line for line in block.splitlines() if line.strip()]
        if len(lines) < 2:
            continue
        if '-->' not in lines[0]:
            lines = lines[1:]
        start, end = lines[0].split(' --> ')
        cues.append({'start': seconds(start), 'end': seconds(end), 'text': '\n'.join(lines[1:])})
    return cues


def write_srt(cues):
    return '\n'.join(f"{i}\n{stamp(c['start'])} --> {stamp(c['end'])}\n{c['text']}\n"
                     for i, c in enumerate(cues, 1))


def shift_srt(text, offset):
    """Move every cue by the card offset; the words stay exactly as written."""
    return write_srt([dict(c, start=c['start'] + offset, end=c['end'] + offset) for c in read_srt(text)])


def caption_report(text, duration):
    """1 to 7 s per cue, at most 20 characters per second, two lines of 42, no overlap."""
    cues = read_srt(text)
    issues = []
    previous = 0
    for i, cue in enumerate(cues, 1):
        span = cue['end'] - cue['start']
        reasons = []
        if span < .999:
            reasons.append('under 1 second')
        if span > 7.001:
            reasons.append('over 7 seconds')
        if span <= 0 or len(cue['text'].replace('\n', ' ')) / span > 20.01:
            reasons.append('over 20 characters per second')
        lines = cue['text'].splitlines()
        if len(lines) > 2 or any(len(line) > 42 for line in lines):
            reasons.append('over two lines or 42 characters per line')
        if cue['start'] < previous - .001 or not 0 <= cue['start'] < cue['end'] <= duration:
            reasons.append('overlap or outside video')
        previous = cue['end']
        if reasons:
            issues.append({'cue': i, **cue, 'reasons': reasons})
    return {'pass': bool(cues) and not issues, 'cues': len(cues), 'issues': issues}


def fade_report(path, offset, duration, fade, step):
    """Planned alpha per output frame: monotonic, every frame sampled, steps within the cosine bound."""
    with Path(path).open(encoding='utf-8') as file:
        rows = [{k: float(v) for k, v in row.items()} for row in csv.DictReader(file)]
    results = []
    for field, start, end, direction in (
            ('intro_alpha', offset, offset + fade, -1),
            ('outro_alpha', offset + duration - fade, offset + duration, 1)):
        values = [(r['output_seconds'], r[field]) for r in rows
                  if start - 1e-7 <= r['output_seconds'] < end - 1e-7]
        values.append((end, 0 if direction < 0 else 1))
        gaps = [b[0] - a[0] for a, b in zip(values, values[1:])]
        passed = (len(values) >= 2 and -1e-7 <= values[0][0] - start < step - 1e-7
                  and max(gaps) <= step + 1e-6
                  and all(0 < direction * (b[1] - a[1]) <= math.pi * step / (2 * fade) + 1e-6
                          for a, b in zip(values, values[1:])))
        results.append({'fade': field, 'pass': passed, 'samples': len(values),
                        'maximum_gap': max(gaps, default=None),
                        'maximum_alpha_step': max((abs(b[1] - a[1]) for a, b in zip(values, values[1:])),
                                                  default=None)})
    return {'pass': all(r['pass'] for r in results), 'fades': results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('captions', type=Path)
    parser.add_argument('--duration', type=float, required=True)
    args = parser.parse_args()
    report = caption_report(args.captions.read_text(encoding='utf-8'), args.duration)
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report['pass'] else 1)


if __name__ == '__main__':
    main()
