"""Find ffmpeg and ffprobe, run them, and read their output. Standard library only."""
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

_FOUND = {}

# A title outside the console code page must not crash a long render at its last print.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors='backslashreplace')
    except (AttributeError, ValueError):
        pass


def _candidates(name):
    exe = name + ('.exe' if os.name == 'nt' else '')
    env = os.environ.get(name.upper())
    if env:
        yield env
    sibling = os.environ.get('FFMPEG') if name == 'ffprobe' else None
    if sibling:
        yield str(Path(sibling).with_name(exe))
    found = shutil.which(name)
    if found:
        yield found
    if os.name == 'nt':
        # Common Windows install spots, including apps that bundle a full ffmpeg build.
        roots = [os.environ.get('LOCALAPPDATA', ''), os.environ.get('ProgramFiles', ''),
                 os.environ.get('ProgramFiles(x86)', ''), 'C:/ffmpeg', 'C:/tools']
        patterns = ['{r}/' + exe, '{r}/bin/' + exe, '{r}/*/' + exe, '{r}/*/bin/' + exe,
                    '{r}/Programs/*/' + exe, '{r}/Microsoft/WinGet/Packages/*/*/bin/' + exe]
        for root in filter(None, roots):
            for pattern in patterns:
                yield from sorted(glob.glob(pattern.format(r=root)))
    else:
        yield from ('/opt/homebrew/bin/' + exe, '/usr/local/bin/' + exe, '/usr/bin/' + exe)


def find(name):
    """Return a working ffmpeg or ffprobe path. Set FFMPEG / FFPROBE to choose one."""
    if name in _FOUND:
        return _FOUND[name]
    for path in _candidates(name):
        if path and Path(path).is_file():
            try:
                subprocess.run([path, '-version'], check=True, capture_output=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                continue
            _FOUND[name] = path
            return path
    raise SystemExit(f'{name} not found: install it, put it on PATH, or set {name.upper()} to its path')


def ffmpeg():
    return find('ffmpeg')


def ffprobe():
    return find('ffprobe')


def version():
    """(major, minor) of ffmpeg, or (99, 0) for a git build with no release number."""
    text = subprocess.run([ffmpeg(), '-version'], capture_output=True, text=True).stdout
    match = re.search(r'ffmpeg version n?(\d+)\.(\d+)', text)
    return (int(match[1]), int(match[2])) if match else (99, 0)


def cfr_flags():
    """-fps_mode arrived in ffmpeg 5.1; older builds spell constant frame rate -vsync cfr."""
    return ['-fps_mode', 'cfr'] if version() >= (5, 1) else ['-vsync', 'cfr']


def run(args, log=None):
    args = [str(a) for a in args]
    if args[0] == 'ffmpeg':
        args[0] = ffmpeg()
    elif args[0] == 'ffprobe':
        args[0] = ffprobe()
    print('Running:', Path(args[0]).stem, args[-1], flush=True)
    if log:
        with open(log, 'w', encoding='utf-8') as f:
            subprocess.run(args, stdout=f, stderr=f, check=True)
    else:
        subprocess.run(args, check=True)


def output(args):
    args = [str(a) for a in args]
    if args[0] == 'ffmpeg':
        args[0] = ffmpeg()
    elif args[0] == 'ffprobe':
        args[0] = ffprobe()
    return subprocess.check_output(args)


def probe(path):
    return json.loads(output(['ffprobe', '-v', 'error', '-show_streams', '-show_format',
                              '-of', 'json', path]))


def digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


if __name__ == '__main__':
    print(json.dumps({'ffmpeg': ffmpeg(), 'ffprobe': ffprobe(), 'version': version(),
                      'cfr_flags': cfr_flags(), 'python': sys.version.split()[0]}, indent=2))
