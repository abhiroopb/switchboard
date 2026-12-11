"""Encode and verify the 30 fps constant-frame-rate delivery contract.

Usage: python cfr.py <file.mp4> [--player]
"""
import argparse
from fractions import Fraction
import json
import math
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ffmpeg_tools import cfr_flags, output  # noqa: E402
from plan import FPS, TIMESCALE  # noqa: E402


def encode_options(width=None):
    """H.264 High, CRF 18, one 30 fps grid, track timescale 30000. Scale before fps."""
    filters = ([f'scale={width}:-2:flags=lanczos'] if width else []) + [f'fps={FPS}']
    return ['-vf', ','.join(filters), '-c:v', 'libx264', '-threads', '2',
            '-preset', 'fast', '-crf', '18', '-profile:v', 'high', '-pix_fmt', 'yuv420p',
            *cfr_flags(), '-r', str(FPS), '-video_track_timescale', str(TIMESCALE)]


def probe(path):
    return json.loads(output([
        'ffprobe', '-v', 'error', '-select_streams', 'v:0',
        '-show_streams', '-show_format', '-show_packets',
        '-show_entries', 'stream=width,height,r_frame_rate,avg_frame_rate,time_base,nb_frames,duration:'
        'format=duration:packet=pts_time,duration_time', '-of', 'json', path]))


def check(data, player_duration=None, fps=FPS):
    """Equal nominal and average 30 fps, every packet and PTS gap within 1%, player agrees within 0.5 s."""
    stream = data['streams'][0]
    nominal, average = (Fraction(stream[key]) for key in ('r_frame_rate', 'avg_frame_rate'))
    if nominal != average or average != fps:
        raise ValueError(f'CFR rate mismatch: nominal={nominal}, average={average}, expected={fps}')
    packets = data.get('packets') or []
    if not packets:
        raise ValueError('No encoded frames')
    durations = [float(p['duration_time']) for p in packets]
    times = sorted(float(p['pts_time']) for p in packets)
    intervals = durations + [b - a for a, b in zip(times, times[1:])]
    if any(not math.isfinite(t) or t < 1 / (fps * 1.01) or t > 1.01 / fps for t in intervals):
        raise ValueError('Nonconstant or sub-refresh frame duration')
    duration = float(data['format']['duration'])
    if player_duration is not None and (not math.isfinite(player_duration)
                                        or abs(player_duration - duration) > .5):
        raise ValueError(f'Player duration {player_duration} differs from ffprobe {duration}')
    return {'pass': True, 'frames': len(packets), 'fps': float(average),
            'min_frame_seconds': min(durations), 'max_frame_seconds': max(durations),
            'ffprobe_duration': duration, 'player_duration': player_duration,
            'player_delta_seconds': None if player_duration is None else abs(player_duration - duration),
            'resolution': [stream['width'], stream['height']], 'time_base': stream['time_base'],
            'timestamps': times}


def quicktime_duration(path):
    """macOS only: open the exact file in QuickTime, read its duration, close only that document."""
    script = '''on run argv
        tell application "QuickTime Player"
            repeat 50 times
                repeat with n from 1 to count documents
                    try
                        set movieFile to file of document n
                        if POSIX path of (movieFile as alias) is item 1 of argv then
                            if duration of document n > 0 then
                                pause document n
                                set movieDuration to duration of document n
                                close document n saving no
                                return movieDuration
                            end if
                        end if
                    end try
                end repeat
                delay 0.2
            end repeat
            error "Requested file did not load"
        end tell
    end run'''
    target = str(Path(path).resolve())
    subprocess.run(['open', '-g', '-a', 'QuickTime Player', target], check=True, capture_output=True, timeout=10)
    value = subprocess.check_output(['osascript', '-e', script, target], text=True,
                                    stderr=subprocess.PIPE, timeout=30)
    return float(value.strip())


def verify(path, *, player=False):
    """Probe the cadence; with player=True on macOS also compare QuickTime's duration."""
    data = probe(path)
    check(data)
    duration, method = None, 'not run: play the file in a desktop player before delivery'
    if player and sys.platform == 'darwin':
        try:
            duration, method = quicktime_duration(path), 'QuickTime Player'
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            method = f'QuickTime check failed: {error}'
    result = check(data, duration)
    result.pop('timestamps')
    return {**result, 'player_method': method}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('video', type=Path)
    parser.add_argument('--player', action='store_true', help='macOS: also check QuickTime duration')
    args = parser.parse_args()
    print(json.dumps(verify(args.video, player=args.player), indent=2))
