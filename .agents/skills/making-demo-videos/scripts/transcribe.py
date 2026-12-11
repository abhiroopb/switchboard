#!/usr/bin/env python3
"""Local speech-to-text captions with faster-whisper, when it is installed. Nothing is uploaded.

faster-whisper is optional because it is a large install. Without it, pass your own SRT
(--captions to produce.py) or ship without captions and say so in the review.
"""
import argparse
import json
from pathlib import Path
import textwrap

MIN_CUE_SECONDS = 1.0
MAX_CUE_CHARS = 84


def available():
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return False
    return True


def stamp(seconds):
    ms = round(seconds * 1000)
    return f'{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}'


def captions(records):
    """Group word timestamps into cues of up to about 76 characters and 5 s, ending at sentences."""
    cues, words = [], []
    for segment in records:
        for word in segment['words']:
            # Continuation tokens (",000", "%", "-back") have no leading space: keep them attached.
            if words and word['word'].startswith(' ') and (
                    len(''.join(w['word'] for w in words) + word['word']) > 76
                    or word['end'] - words[0]['start'] > 5
                    or (words[-1]['word'].endswith(('.', '?', '!'))
                        and words[-1]['end'] - words[0]['start'] >= 1.5)):
                cues.append(words)
                words = []
            words.append(word)
        if words:
            cues.append(words)
            words = []
    # Never leave a flashing tail cue: merge it when it fits, else borrow words from the cue before.
    i = 1
    while i < len(cues):
        cue, previous = cues[i], cues[i - 1]
        if (cue[-1]['end'] - cue[0]['start'] < MIN_CUE_SECONDS
                and not (previous[-1]['word'].endswith(('.', '?', '!'))
                         and cue[0]['word'].strip()[:1].isupper())):
            joined = previous + cue
            if (len(''.join(w['word'] for w in joined).strip()) <= MAX_CUE_CHARS
                    and joined[-1]['end'] - joined[0]['start'] <= 7):
                cues[i - 1:i + 1] = [joined]
                continue
            while (len(previous) > 1 and cue[-1]['end'] - cue[0]['start'] < MIN_CUE_SECONDS
                   and len(''.join(w['word'] for w in previous[-1:] + cue).strip()) <= MAX_CUE_CHARS):
                cue.insert(0, previous.pop())
                while len(previous) > 1 and not cue[0]['word'].startswith(' '):
                    cue.insert(0, previous.pop())
        i += 1
    result = []
    for i, cue in enumerate(cues, 1):
        text = ''.join(w['word'] for w in cue).strip()
        end = max(cue[-1]['end'], cue[0]['start'] + MIN_CUE_SECONDS, cue[0]['start'] + len(text) / 20)
        if i < len(cues):
            end = min(end, cues[i][0]['start'])
        result.append(f"{i}\n{stamp(cue[0]['start'])} --> {stamp(end)}\n" + textwrap.fill(text, 42) + '\n')
    return '\n'.join(result)


def transcribe(audio, output, model='base.en', model_dir=None):
    from dataclasses import asdict
    from faster_whisper import WhisperModel
    whisper = WhisperModel(model, device='cpu', compute_type='int8', cpu_threads=2,
                           download_root=str(model_dir) if model_dir else None)
    segments, _info = whisper.transcribe(str(audio), language='en', beam_size=5,
                                         word_timestamps=True, vad_filter=True)
    records = [asdict(s) for s in segments]
    for record in records:
        record['words'] = [dict(w) if not isinstance(w, dict) else w for w in record.get('words') or []]
    Path(output).write_text(captions(records), encoding='utf-8')
    Path(output).with_suffix('.json').write_text(json.dumps(records, indent=2), encoding='utf-8')
    return records


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('audio', type=Path)
    p.add_argument('output', type=Path)
    p.add_argument('--model', default='base.en')
    p.add_argument('--model-dir', type=Path)
    a = p.parse_args()
    if not available():
        raise SystemExit('faster-whisper is not installed: pip install faster-whisper, or supply an SRT')
    transcribe(a.audio, a.output, a.model, a.model_dir)
    print('Wrote captions. ASR draft: listen and correct against the final audio before release.')


if __name__ == '__main__':
    main()
