#!/usr/bin/env python3
"""Turn a narrated screen recording into a finished demo video folder. Nothing is uploaded.

python produce.py RECORDING --title "Title" --zooms zooms.json [--profile profile.json]
    [--narration narration.wav] [--captions captions.srt] [--out-dir DIR] [--canvas 1080|2160]

Output: one folder holding title.txt, description.txt, transcript.txt, "<Title>.mp4" (1920x1080,
30 fps CFR) and work/ (4K master when --canvas 2160, captions, QA frames, manifest, review notes).
Final-quality rendering is not a release approval.
"""
import argparse
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cards  # noqa: E402
from cfr import encode_options, verify as verify_cfr  # noqa: E402
from ffmpeg_tools import digest, output, probe, run, version  # noqa: E402
import plan as P  # noqa: E402
from quality import caption_report, fade_report, read_srt, shift_srt  # noqa: E402
import transcribe as T  # noqa: E402

SKILL = HERE.parent
# ffmpeg 4.x cannot negotiate formats for sidechaincompress on its own.
FMT = 'aformat=sample_fmts=dbl:sample_rates=48000:channel_layouts=stereo'
STANDARD_MUSIC = {
    'title': 'Digital Clouds', 'author': 'Alejandro Magaña (A. M.)', 'track_id': 175,
    'url': 'https://assets.mixkit.co/music/175/175.mp3',
    'license': 'Mixkit Stock Music Free License',
    'license_url': 'https://mixkit.co/license/#musicFree',
    'sha256': '71cd4ea39edcc7532672bd97311abadfd318d00e7a828310a88b4f57fad9cd48',
    'license_evidence': str(SKILL / 'reference/music-license.md'),
}


def load_profile(path):
    if path is None:
        example = SKILL / 'assets/profile.example.json'
        print(f'No --profile given: using the neutral example profile ({example})', flush=True)
        path = example
    path = Path(path).resolve(strict=True)
    profile = json.loads(path.read_text(encoding='utf-8'))
    profile['_dir'] = str(path.parent)
    profile['_path'] = str(path)
    return profile


def soundtrack(profile, override, work):
    """The standard track (fetched once, checksum-verified), an explicit override, or none."""
    choice = override or profile.get('music', 'standard')
    if choice == 'none':
        return None, None
    if choice == 'standard':
        music = dict(STANDARD_MUSIC)
        cache = profile.get('music_cache')
        target = work / 'music.mp3'
        cached = Path(profile['_dir'], cache) if cache else None
        if cached and cached.is_file() and digest(cached) == music['sha256']:
            shutil.copyfile(cached, target)
        else:
            urllib.request.urlretrieve(music['url'], target)
            if cached and digest(target) == music['sha256']:
                cached.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(target, cached)
    else:
        spec_path = Path(choice) if Path(choice).is_absolute() else Path(profile['_dir'], choice)
        music = json.loads(spec_path.read_text(encoding='utf-8'))
        for key in ('title', 'author', 'license', 'license_url', 'sha256'):
            if not music.get(key):
                raise ValueError(f'Music override needs {key}')
        target = work / ('music' + Path(music.get('file') or music.get('url', 'x.mp3')).suffix)
        if music.get('file'):
            shutil.copyfile((spec_path.parent / music['file']).resolve(strict=True), target)
        elif music.get('url'):
            urllib.request.urlretrieve(music['url'], target)
        else:
            raise ValueError('Music override needs file or url')
        if music.get('license_evidence'):
            music['license_evidence'] = str((spec_path.parent / music['license_evidence']).resolve(strict=True))
    if digest(target) != music['sha256']:
        raise ValueError('Music file changed: check its license before use')
    return music, target


def default_output(source):
    slug = re.sub(r'[^a-z0-9]+', '-', source.stem.lower()).strip('-') or 'demo'
    return Path(os.environ.get('DEMO_OUTPUT_ROOT', str(Path.cwd() / 'produced'))) / slug


def archive_previous(out):
    """Move the previous export's own files into work/previous-vN. Inputs are never touched.

    Only names the old title.txt implies are moved (the title-named MP4, title.txt,
    description.txt, transcript.txt, work/package, the 4K master and the companion), so a
    recording or narration kept in the same folder stays where it is.
    """
    if not (out / 'title.txt').is_file():
        return None
    old = P.delivery_paths(out)
    names = [old[k] for k in ('video.mp4', 'title.txt', 'description.txt', 'transcript.txt',
                              'master-4k.mp4', 'sound-off.mp4')] + ['work/package']
    present = [n for n in names if (out / n).exists()]
    if not any(n.endswith('.mp4') for n in present):
        return None
    work = out / 'work'
    versions = [int(p.name[10:]) for p in work.glob('previous-v*') if p.name[10:].isdigit()]
    target = work / f'previous-v{max(versions, default=0) + 1}'
    for name in present:
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        (out / name).rename(destination)
    return target


def loudness(path, filters='anull', log=None):
    args = ['ffmpeg', '-hide_banner', '-nostdin', '-i', path, '-vn', '-af',
            filters + ',loudnorm=I=-16:TP=-1:LRA=11:print_format=json', '-f', 'null', '-']
    run(args, log)
    found = re.findall(r'\{[^{}]*"input_i"[^{}]*\}', Path(log).read_text(encoding='utf-8'))
    return json.loads(found[-1])


def normalization(path, target, work, filters='anull'):
    """Two-pass loudnorm to -16 LUFS, -1 dBTP, 48 kHz stereo 24-bit."""
    m = loudness(path, filters, work / (Path(target).stem + '-measure.log'))
    if not all(math.isfinite(float(m[k])) for k in ('input_i', 'input_tp', 'input_lra', 'input_thresh',
                                                     'target_offset')):
        raise ValueError('Audio measurement is not finite: check for silent or invalid input')
    # A target LRA below the measured one switches loudnorm to dynamic mode. ffmpeg before 5.0
    # caps LRA at 20, so very dynamic input can still fall back to dynamic mode there.
    target_lra = min(max(11, float(m['input_lra'])), 50 if version() >= (5, 0) else 20)
    norm = (f"loudnorm=I=-16:TP=-1:LRA={target_lra}:measured_I={m['input_i']}:"
            f"measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}:"
            f"measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true")
    run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', path, '-vn', '-af', filters + ',' + norm,
         '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s24le', target])
    return m


def thumbnail_time(video, duration, offset, fade):
    """Pick the stillest nonblank moment among 25%, 40% and 60% of the body."""
    scores = []
    for f in (0.25, 0.4, 0.6):
        t = max(offset + fade, min(offset + duration * f, duration + offset - fade - 0.3))
        raw = output(['ffmpeg', '-v', 'error', '-ss', t, '-i', video, '-vf', 'fps=5,scale=64:36,format=gray',
                      '-frames:v', '2', '-f', 'rawvideo', '-'])
        first, second = raw[:2304], raw[2304:4608]
        if len(second) == 2304 and max(first) - min(first) > 20:
            scores.append((sum(abs(a - b) for a, b in zip(first, second)), t))
    if not scores:
        return offset + duration * 0.4
    return min(scores)[1]


def write_text(path, text):
    Path(path).write_text(text, encoding='utf-8', newline='\n')


def write_transcript(out, paths):
    srt = out / paths['captions.srt']
    cues = read_srt(srt.read_text(encoding='utf-8')) if srt.exists() else []
    text = ('\n'.join(c['text'].replace('\n', ' ') for c in cues) + '\n') if cues else \
        'Transcript pending: no captions were made for this export.\n'
    write_text(out / 'transcript.txt', text)


def write_manifest(out, title, description, thumbnail_at, voice, music):
    paths = P.delivery_paths(out, title)
    data = probe(out / paths['video.mp4'])
    stream = next(s for s in data['streams'] if s['codec_type'] == 'video')
    num, den = map(int, stream['avg_frame_rate'].split('/'))
    write_transcript(out, paths)
    names = ['video.mp4', 'thumbnail.jpg', 'title.txt', 'description.txt', 'transcript.txt',
             'captions.srt', 'master-4k.mp4', 'sound-off.mp4']
    files = [paths[n] for n in names if (out / paths[n]).exists()]
    manifest = {'title': title, 'description': description, 'description_status': 'draft for approval',
                'duration': float(data['format']['duration']), 'fps': num / den,
                'resolution': {'width': stream['width'], 'height': stream['height']},
                'bytes': (out / paths['video.mp4']).stat().st_size, 'thumbnail_at': thumbnail_at,
                'thumbnail_resolution': {'width': 1280, 'height': 720}, 'voice': voice,
                'music': music, 'delivery_paths': paths, 'delivery_path_base': str(out),
                'sha256s': {name: digest(out / name) for name in files},
                'release_status': 'NOT CLEARED FOR EXTERNAL RELEASE'}
    write_text(out / paths['manifest.json'], json.dumps(manifest, indent=2) + '\n')
    return manifest


QUALITY_ROWS = ['Semantic evidence', 'Card reading / time to value', 'Caption hygiene', 'Framing / motion',
                'Crop / blank-frame gate', 'Fade smoothness', 'Legibility (full, 720p, 390px)', 'Outro destination',
                'Audio / timing', 'Cards / design fidelity', 'Player playback', 'Companion']


def quality_template(title):
    rows = '\n'.join(f'| {row} | TODO | |' for row in QUALITY_ROWS)
    return (f'---\ntitle: "Quality review: {title}"\nstatus: to review\n---\n\n# Quality review\n\n'
            '## Narration against the screen\n\n'
            '| Time | Exact narration | Visible evidence | Severity | Mitigation | Residual |\n'
            '|---|---|---|---|---|---|\n\n'
            '## Checks\n\nFill every row with PASS or FAIL and the evidence. A FAIL on semantic accuracy '
            'or legibility blocks external release.\n\n| Check | Result | Evidence |\n|---|---|---|\n' + rows + '\n')


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('input', type=Path)
    p.add_argument('--title', required=True)
    p.add_argument('--zooms', type=Path, required=True, help='JSON list of click/selection events, or []')
    p.add_argument('--profile', type=Path, default=os.environ.get('DEMO_VIDEO_PROFILE'),
                   help='Brand profile JSON (default: the neutral example)')
    p.add_argument('--narration', type=Path, help='Full-length aligned narration; default is the recording audio')
    p.add_argument('--captions', type=Path, help='Reviewed SRT in source time, used when no local ASR runs')
    p.add_argument('--no-transcribe', action='store_true', help='Skip local speech recognition')
    p.add_argument('--out-dir', type=Path, help='Video folder (default: $DEMO_OUTPUT_ROOT or ./produced, plus a slug)')
    p.add_argument('--canvas', type=int, choices=(1080, 2160), help='Compose at 1080p, or 4K with a 4K master')
    p.add_argument('--crop-right', type=int, help='Whole pixels to trim from the right edge (outer scrollbar)')
    p.add_argument('--music-override', help='Track JSON for an explicitly requested different track, or none')
    p.add_argument('--thumbnail-at', type=float, help='Export-time seconds for the thumbnail')
    a = p.parse_args(argv)

    profile = load_profile(a.profile)
    source = a.input.resolve(strict=True)
    offset, outro_hold = P.card_timing(a.title, profile)
    zooms = [P.complete_zoom(e) for e in json.loads(a.zooms.read_text(encoding='utf-8'))]
    canvas_h = a.canvas or (2160 if profile.get('master_4k') else 1080)
    canvas = (canvas_h * 16 // 9, canvas_h)
    crop_right = a.crop_right if a.crop_right is not None else int(profile.get('source_crop_right', 0))

    out = (a.out_dir or default_output(source)).resolve()
    out.mkdir(parents=True, exist_ok=True)
    previous = archive_previous(out)
    paths = P.delivery_paths(out, a.title)
    final = out / paths['video.mp4']
    package = out / 'work/package'
    package.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='run-', dir=out / 'work'))
    music, music_file = soundtrack(profile, a.music_override, work)
    if music and music.get('license_evidence'):
        shutil.copyfile(music['license_evidence'], package / 'music-license.md')

    before = digest(source)
    data = probe(source)
    video = next(s for s in data['streams'] if s['codec_type'] == 'video')
    voice_input = (a.narration or source).resolve(strict=True)
    voice_data = probe(voice_input)
    audio = next((s for s in voice_data['streams'] if s['codec_type'] == 'audio'), None)
    if audio is None:
        p.error('The recording or --narration must contain narration audio')
    if abs(float(audio.get('start_time', 0)) - float(video.get('start_time', 0))) > 0.05:
        p.error('Audio and video start at different times: align a derived copy first')
    duration = float(video.get('duration') or data['format']['duration'])
    voice_duration = float(audio.get('duration') or voice_data['format']['duration'])
    if abs(voice_duration - duration) > 0.1:
        p.error('Narration must cover the whole recording, within 0.1 s')
    if duration < 2 * P.FADE + 1:
        p.error('The recording is too short for two card fades')
    screen_rect = P.screen_rect_pixels(profile, *canvas)
    _, _, fit_w, fit_h = P.fit_screen_rect(screen_rect, video['width'] - crop_right, video['height'])
    downscale = (video['width'] - crop_right) / fit_w
    total = duration + offset + outro_hold
    voice = {'tool': 'FFmpeg local cleanup', 'sha256': digest(voice_input), 'studio_enhanced': False,
             'note': 'Local processing only; nothing uploaded.'}

    asr = T.available() and not a.no_transcribe
    records = T.transcribe(voice_input, work / 'source.srt', model_dir=out / 'work/models') if asr else []
    run(['ffmpeg', '-hide_banner', '-nostdin', '-i', voice_input, '-vn', '-af', 'silencedetect=noise=-40dB:d=1',
         '-f', 'null', '-'], work / 'silence.log')
    edit = {'source_sha256': before, 'zooms': zooms,
            'mutes': P.automatic_mutes(records, (work / 'silence.log').read_text(encoding='utf-8'), duration)}
    write_text(work / 'edit-plan.json', json.dumps(edit, indent=2) + '\n')
    P.validate_plan(edit, before, duration)

    card_info = cards.prepare(profile, a.title, canvas, work)
    denoise = 'afftdn=nf=-30:nr=8:tn=1'
    normalization(voice_input, work / 'voice.wav', work,
                  f'{denoise},highpass=f=80,deesser=i=0.15,'
                  'acompressor=threshold=0.125:ratio=2:attack=20:release=200:makeup=1')
    run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', work / 'voice.wav', '-af', P.mute_filter(edit['mutes']),
         '-c:a', 'pcm_s24le', work / 'edited-voice.wav'])
    voice_graph = f'[0:a]adelay={round(offset * 1000)}:all=1,apad,atrim=duration={total}'
    if music_file:
        normalization(music_file, work / 'music-normalized.wav', work)
        music_duration = float(probe(work / 'music-normalized.wav')['format']['duration'])
        overlap = min(2, music_duration / 4)
        run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', work / 'music-normalized.wav', '-filter_complex',
             f'[0:a]asplit[a][b];[a][b]acrossfade=d={overlap}:c1=tri:c2=tri[m]', '-map', '[m]',
             work / 'music-loop.wav'])
        graph = (f'{voice_graph},{FMT},asplit[v][key];'
                 f'[1:a]atrim=start={overlap}:end={music_duration},asetpts=PTS-STARTPTS,'
                 f'aloop=loop=-1:size={round((music_duration - overlap) * 48000)},atrim=duration={total},'
                 f"volume='{P.music_gain('t', offset)}':eval=frame,"
                 f'afade=t=out:st={total - P.MUSIC_END_FADE}:d={P.MUSIC_END_FADE}:curve=hsin,{FMT}[m];'
                 '[m][key]sidechaincompress=threshold=0.08:ratio=2:attack=30:release=500:makeup=1[duck];'
                 '[v][duck]amix=inputs=2:duration=first:normalize=0[mix]')
        run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', work / 'edited-voice.wav', '-i', work / 'music-loop.wav',
             '-filter_complex_threads', '2', '-filter_complex', graph, '-map', '[mix]', work / 'mix.wav'])
    else:
        run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', work / 'edited-voice.wav', '-filter_complex',
             voice_graph + '[mix]', '-map', '[mix]', work / 'mix.wav'])
    normalization(work / 'mix.wav', work / 'final-audio.wav', work)

    from compose import render, verify
    timing = render(source, work, lambda t, w, h: P.zoom_crop(edit['zooms'], t, w, h, crop_right),
                    offset=offset, fade=P.FADE, outro=outro_hold + P.FADE, canvas=canvas,
                    screen_rect=screen_rect, icon_animations={
                        kind: {**spec, 'file': str(Path(profile['_dir'], spec['file']).resolve(strict=True))}
                        for kind, spec in (profile.get('icon_animations') or {}).items()},
                    crop_right=crop_right, icon_scale=canvas[0] / 3840)
    total = timing['duration']
    verify_cfr(work / 'native-video.mp4')
    audio_args = ['-af', 'volume=-0.35dB,apad', '-c:a', 'aac', '-b:a', '192k', '-ar', '48000',
                  '-t', str(total), '-movflags', '+faststart']
    master_cfr = None
    if canvas_h == 2160:
        master = out / paths['master-4k.mp4']
        run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', work / 'native-video.mp4', '-i', work / 'final-audio.wav',
             '-map', '0:v', '-map', '1:a', *encode_options(), *audio_args, master])
        master_cfr = verify_cfr(master, player=True)
        run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', master, '-map', '0:v', '-map', '0:a',
             *encode_options(1920), '-c:a', 'copy', '-movflags', '+faststart', final])
    else:
        run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', work / 'native-video.mp4', '-i', work / 'final-audio.wav',
             '-map', '0:v', '-map', '1:a', *encode_options(), *audio_args, final])
    final_cfr = verify_cfr(final, player=True)
    encoded_timing = verify(final, timing)
    zoom_checks = P.verify_crops(work / 'native-crop-values.csv', edit['zooms'])

    caption_source = 'none'
    if asr:
        T.transcribe(work / 'final-audio.wav', package / 'captions.srt', model_dir=out / 'work/models')
        caption_source = 'local ASR draft of the final mix: listen and correct'
    elif a.captions:
        write_text(package / 'captions.srt', shift_srt(a.captions.read_text(encoding='utf-8'), offset))
        caption_source = f'supplied SRT shifted by the {offset}s intro hold, words unchanged'
    measured = loudness(final, log=work / 'final-loudness.log')
    samples = [('intro', offset / 2), ('early-body', offset + duration * 0.1), ('late-body', offset + duration * 0.9),
               ('outro', total - 2), ('fade-in', offset + P.FADE / 2), ('fade-out', duration + offset - P.FADE / 2)]
    samples += [(f'zoom-{i + 1}', offset + (e['start'] + e['end']) / 2) for i, e in enumerate(edit['zooms'])]
    for name, t in samples:
        run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-ss', t, '-i', final, '-frames:v', '1',
             package / f'qa-{name}.png'])
        if name.startswith('zoom-'):
            for label, width in (('720p', 1280), ('phone', 390)):
                run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', package / f'qa-{name}.png',
                     '-vf', f'scale={width}:-2', '-frames:v', '1', package / f'qa-{name}-{label}.png'])
    if a.thumbnail_at is not None:
        if not offset + P.FADE <= a.thumbnail_at <= duration + offset - P.FADE:
            p.error('--thumbnail-at must be inside the unfaded body (export seconds)')
        selected = a.thumbnail_at
    else:
        selected = thumbnail_time(final, duration, offset, P.FADE)
    run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-ss', selected, '-i', final, '-frames:v', '1',
         '-vf', 'scale=1280:720', '-q:v', '2', package / 'thumbnail.jpg'])
    if digest(source) != before:
        raise AssertionError('Source hash changed')
    caption_checks = (caption_report((package / 'captions.srt').read_text(encoding='utf-8'), total)
                      if (package / 'captions.srt').exists() else {'pass': False, 'cues': 0,
                                                                  'issues': ['no captions made']})
    fade_checks = fade_report(work / 'fade-values.csv', offset, duration, P.FADE, 1 / P.FPS)
    if not fade_checks['pass']:
        raise AssertionError('Fade alpha cadence check failed')
    report = {'input': str(source), 'source_sha256': before, 'source_preserved': True,
              'output': str(final), 'output_sha256': digest(final), 'bytes': final.stat().st_size,
              'expected_duration': total, 'loudness': measured, 'denoise': denoise,
              'music': music, 'music_sha256': digest(music_file) if music_file else None, 'voice': voice,
              'thumbnail_at': selected, 'cards': card_info, 'canvas': list(canvas),
              'source_resolution': [video['width'], video['height']], 'screen_rect': timing['screen_rect'],
              'source_downscale': round(downscale, 4), 'native_timing': str(work / 'native-timing.json'),
              'encoded_timing': encoded_timing, 'zoom_checks': zoom_checks, 'cfr': final_cfr,
              'master_cfr': master_cfr, 'previous_export': str(previous) if previous else None,
              'edit_plan': edit, 'timeline_cuts': [], 'source_offset': offset, 'intro_hold': offset,
              'outro_hold': outro_hold, 'fade_seconds': P.FADE,
              'music_opening_gain_db': P.MUSIC_OPEN_DB if music else None,
              'music_bed_gain_db': P.MUSIC_BED_DB if music else None,
              'asr': 'faster-whisper' if asr else 'not run', 'caption_source': caption_source,
              'caption_checks': caption_checks, 'fade_checks': fade_checks,
              'release_status': 'NOT CLEARED FOR EXTERNAL RELEASE'}
    write_text(package / 'qa.json', json.dumps(report, indent=2))
    write_text(out / 'title.txt', a.title + '\n')
    description = f"Watch {a.title.rstrip('.')}.\n\n{profile.get('disclosure', '')}".rstrip()
    write_text(out / 'description.txt', description + '\n')
    write_manifest(out, a.title, description, selected, voice, music)
    if not (package / 'quality-review.md').exists():
        write_text(package / 'quality-review.md', quality_template(a.title))
    if abs(float(probe(final)['format']['duration']) - total) >= 0.1:
        raise AssertionError('Output duration mismatch')
    if abs(float(measured['input_i']) + 16) > 1:
        raise AssertionError(f"Integrated loudness {measured['input_i']} LUFS is outside -16 +/- 1")
    if float(measured['input_tp']) > -0.8:
        raise AssertionError(f"True peak {measured['input_tp']} dBTP is above -0.8")
    music_line = (f"Music: {music['title']}, {music['author']}, {music['license']}." if music else 'Music: none.')
    review = (f'---\ntitle: "Demo production review"\nstatus: to review\n---\n\n# {a.title}\n\n'
              f'[Video](<{Path(os.path.relpath(final, package)).as_posix()}>) · [Manifest](manifest.json) · [QA](qa.json) · '
              '[Quality review](quality-review.md)\n\n'
              f'1920x1080 30 fps CFR delivery'
              f"{' and 4K 30 fps CFR master' if master_cfr else ''}. Body {duration:.3f}s; cards add "
              f'{offset + outro_hold:.1f}s; export {total:.3f}s. No timeline cuts.\n\n'
              f"{music_line} Loudness {measured['input_i']} LUFS, peak {measured['input_tp']} dBTP.\n\n"
              f"Voice: local cleanup. {len(edit['mutes'])} in-place mutes need boundary listening.\n\n"
              f"Captions: {caption_source}. Timing and layout: {'PASS' if caption_checks['pass'] else 'FAIL'}.\n\n"
              f"Player check: {final_cfr['player_method']}.\n\n"
              '![Intro](qa-intro.png)\n\n![Body](qa-early-body.png)\n\n![Outro](qa-outro.png)\n\n'
              'Before sharing: inspect every zoom and fade, listen to the full mix and mute boundaries, '
              'correct captions, finish quality-review.md, and get brand, data, claims and legal clearance.\n')
    write_text(package / 'review.md', review)
    print(json.dumps({'video': str(final), 'folder': str(out), 'qa': str(package / 'qa.json'),
                      'review': str(package / 'review.md')}))
    return out


if __name__ == '__main__':
    main()
