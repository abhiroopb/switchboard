#!/usr/bin/env python3
"""Render an approved sound-off cut: chosen master intervals, burned-in captions, music only.

python companion.py "<folder>/<Title>.mp4" clips.json --music track.mp3 [--font font.ttf] --output OUT

clips.json is an ordered list of {"start", "end", "caption"} in export seconds; cards use
{"kind": "card", "caption": ""} so their disclosure stays clear. 45 s minimum, at most 60 s of
body. The master is read, never written, and its narration is never used.
"""
import argparse
import json
from pathlib import Path
import sys
import textwrap

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from cards import SANS, font  # noqa: E402
from cfr import encode_options, verify as verify_cfr  # noqa: E402
from ffmpeg_tools import digest, probe, run  # noqa: E402
from plan import delivery_paths  # noqa: E402
from produce import normalization  # noqa: E402


def validate(clips, source_duration):
    previous = 0
    for clip in clips:
        if not previous <= clip['start'] < clip['end'] <= source_duration:
            raise ValueError('Companion clips must be ordered, disjoint, and inside the master')
        if ((not clip['caption'].strip() and clip.get('kind') != 'card')
                or len(textwrap.wrap(clip['caption'], 48)) > 2):
            raise ValueError('Each body clip needs a short, evidence-checked caption of at most two lines')
        previous = clip['end']
    duration = sum(c['end'] - c['start'] for c in clips)
    card_seconds = sum(c['end'] - c['start'] for c in clips if c.get('kind') == 'card')
    if not 45 <= duration <= 60 + card_seconds:
        raise ValueError('Companion must run at least 45 s with at most 60 s of body')
    return duration


def caption_overlay(text, path, face):
    image = Image.new('RGBA', (1920, 1080), (0, 0, 0, 0))
    if text:
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 900, 1920, 1080), fill=(15, 15, 15, 255))
        for i, line in enumerate(textwrap.wrap(text, 48)):
            draw.text((960, 925 + i * 62), line, font=face, fill='white', anchor='mt')
    image.save(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('master', type=Path)
    parser.add_argument('plan', type=Path, help='Ordered master-time clips with captions')
    parser.add_argument('--music', type=Path, required=True, help='The licensed track named in the manifest')
    parser.add_argument('--font', type=Path, help='Licensed TrueType font for captions (default: system sans)')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.output.exists():
        parser.error('Keep the existing companion: move it aside before making a new one')
    clips = json.loads(args.plan.read_text(encoding='utf-8'))
    duration = validate(clips, float(probe(args.master)['format']['duration']))
    source_hash = digest(args.master)
    folder = args.master.parent
    if folder.name == 'work':
        folder = folder.parent
    manifest_file = folder / 'work/package/manifest.json'
    packaged = manifest_file.exists()
    if not packaged:
        manifest_file = args.master.parent / 'manifest.json'
    manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
    if packaged and args.output.resolve() != (folder / delivery_paths(folder)['sound-off.mp4']).resolve():
        parser.error('Companion output must use the title-named path inside work/')
    music = manifest['music']
    if not music or digest(args.music) != music['sha256']:
        parser.error('Use the licensed track recorded in the master manifest')
    work = (folder / 'work' if packaged else args.output.parent / 'work') / ('companion-' + args.output.stem)
    work.mkdir(parents=True, exist_ok=False)
    face = font({'font': str(args.font.resolve(strict=True)), '_dir': '.'} if args.font else {}, 'font', SANS, 56)
    segments = []
    for i, clip in enumerate(clips):
        overlay = work / f'caption-{i}.png'
        caption_overlay(clip['caption'], overlay, face)
        segment = work / f'segment-{i}.mp4'
        run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-ss', clip['start'], '-i', args.master, '-i', overlay,
             '-t', clip['end'] - clip['start'], '-filter_complex',
             '[0:v]scale=1920:1080:flags=lanczos,fps=30[v];[v][1:v]overlay=0:0:format=auto[o]', '-map', '[o]',
             '-an', '-c:v', 'libx264', '-preset', 'fast', '-crf', '16', '-pix_fmt', 'yuv420p', segment])
        segments.append(segment)
    listing = work / 'segments.txt'
    listing.write_text(''.join(f"file '{s.as_posix()}'\n" for s in segments), encoding='utf-8')
    run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-f', 'concat', '-safe', '0', '-i', listing,
         *encode_options(), '-an', work / 'picture.mp4'])
    verify_cfr(work / 'picture.mp4')
    normalization(args.music, work / 'music.wav', work)
    opening = clips[0]['end'] - clips[0]['start'] if clips[0].get('kind') == 'card' else 1.6
    opening = max(1.6, opening - 1.6)
    run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', work / 'picture.mp4', '-stream_loop', '-1',
         '-i', work / 'music.wav', '-map', '0:v', '-map', '1:a', *encode_options(), '-af',
         f'afade=t=in:d={opening}:curve=hsin,afade=t=out:st={duration - 2.4}:d=2.4:curve=hsin',
         '-t', duration, '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', args.output])
    if digest(args.master) != source_hash:
        raise AssertionError('Master changed')
    report = {'master_sha256': source_hash, 'master_unchanged': True, 'duration': duration,
              'cfr': verify_cfr(args.output, player=True), 'clips': clips, 'narration': False,
              'music': music, 'music_sha256': digest(args.music), 'sha256': digest(args.output),
              'output': str(args.output)}
    report_file = manifest_file.parent / 'sound-off.json' if packaged else args.output.with_suffix('.json')
    report_file.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    if packaged:
        key = args.output.resolve().relative_to(folder.resolve()).as_posix()
        manifest['sha256s'][key] = digest(args.output)
        manifest_file.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'output': str(args.output), 'duration': duration}))


if __name__ == '__main__':
    main()
