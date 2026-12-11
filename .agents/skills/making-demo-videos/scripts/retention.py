#!/usr/bin/env python3
"""Finalize a verified export: keep declared inputs, evidence and one rollback; trash the rest of work/.

python retention.py OUTPUT --plan OUTPUT/work/package/retention.json          (preview)
python retention.py OUTPUT --plan OUTPUT/work/package/retention.json --apply  (move to the trash)

Files move into one hash-manifested batch folder beside the export, then that folder goes to the
system trash (macOS Trash, Windows Recycle Bin, Linux gio trash). Nothing is deleted outright and
the trash is never emptied. If the trash step fails, the batch folder stays where it is.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import unquote, urlsplit
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from plan import delivery_paths  # noqa: E402


def is_link(path):
    """A symlink or a Windows junction: moved as a link, never followed."""
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def digest(path):
    if is_link(path):
        return hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def snapshot(path):
    return {'bytes': path.lstat().st_size, 'sha256': digest(path),
            'symlink_target': os.readlink(path) if is_link(path) else None}


def walk(root):
    """Every entry under root. Links and junctions are listed but never entered."""
    for parent, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not is_link(Path(parent) / d)]
        links = sorted(d for d in os.listdir(parent) if d not in files and d not in dirs)
        for name in sorted(dirs + files + links):
            yield Path(parent) / name


def recycle_bin_ready(path, size):
    """Windows only: True when the Recycle Bin on this local fixed drive will take the batch.

    Explorer's API silently deletes for good what the bin cannot hold (a network or removable
    drive, a disabled bin, a file over the bin's size), so anything uncertain answers False.
    """
    import ctypes
    import winreg
    drive = os.path.splitdrive(os.path.abspath(path))[0] + '\\'
    if ctypes.windll.kernel32.GetDriveTypeW(drive) != 3:          # DRIVE_FIXED
        return False
    name = ctypes.create_unicode_buffer(64)
    if not ctypes.windll.kernel32.GetVolumeNameForVolumeMountPointW(drive, name, 64):
        return False
    guid = name.value[name.value.find('{'):name.value.find('}') + 1]
    key = r'Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume' + '\\' + guid
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            if winreg.QueryValueEx(handle, 'NukeOnDelete')[0]:
                return False
            capacity_mb = winreg.QueryValueEx(handle, 'MaxCapacity')[0]
    except OSError:
        return False
    return size < capacity_mb * 1024 * 1024 * 0.9


def send_to_trash(path, size):
    """Hand one folder to the system trash. Returns where it went, or raises (the folder stays)."""
    path = Path(path)
    if sys.platform == 'darwin':
        if shutil.which('trash'):
            subprocess.run(['trash', str(path)], check=True)
            return 'macOS Trash'
        target = Path.home() / '.Trash' / path.name
        path.rename(target)
        return str(target)
    if os.name == 'nt':
        if not recycle_bin_ready(path, size):
            raise OSError('the Recycle Bin on this drive cannot safely take the batch')
        script = ("Add-Type -AssemblyName Microsoft.VisualBasic; "
                  "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory($env:DEMO_TRASH_PATH, "
                  "'OnlyErrorDialogs', 'SendToRecycleBin')")
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script], check=True,
                       env={**os.environ, 'DEMO_TRASH_PATH': str(path)}, capture_output=True, timeout=120)
        if path.exists():
            raise OSError('Recycle Bin move did not complete')
        return 'Windows Recycle Bin'
    subprocess.run(['gio', 'trash', str(path)], check=True)
    return 'gio trash'


def finalize(out, plan_file, *, apply=False, trash_root=None):
    out = Path(out).resolve(strict=True)
    work = out / 'work'
    if not work.is_dir() or work.is_symlink():
        raise ValueError('Expected a real export work/ directory')
    plan = json.loads(Path(plan_file).read_text(encoding='utf-8'))
    locations = delivery_paths(out)
    qa = json.loads((out / locations['qa.json']).read_text(encoding='utf-8'))
    master = out / locations['video.mp4']
    master_hash = digest(master)
    if not (plan.get('successful_export') is True and qa.get('source_preserved') is True
            and master_hash == plan.get('master_sha256') == qa.get('output_sha256')):
        raise ValueError('A successful export with matching current master hashes is required')
    companion = out / locations['sound-off.mp4']
    if companion.exists():
        if digest(companion) != plan.get('companion_sha256'):
            raise ValueError('Current companion hash is required')
    elif plan.get('companion_sha256') is not None:
        raise ValueError('Declared companion is missing')

    def absolute(value):
        path = Path(value).expanduser()
        return Path(os.path.abspath(path if path.is_absolute() else out / path))

    protected = {out / 'work/models', out / 'work/inputs', Path(plan_file).resolve(),
                 work / 'package', work / 'master-4k.mp4', companion}
    if not plan.get('inputs') or not plan.get('review_notes'):
        raise ValueError('Declare rebuild inputs and at least one completed review note')
    for value in [*plan['inputs'], *plan.get('evidence', []), *plan['review_notes']]:
        path = absolute(value)
        if not path.exists():
            raise ValueError(f'Required retained path is missing: {path}')
        protected.update((path, path.resolve()))
    source = absolute(qa['input'])
    if not source.is_file() or digest(source) != qa['source_sha256']:
        raise ValueError('Source input is missing or changed')
    protected.update((source, source.resolve()))
    if qa.get('native_timing'):
        timing = absolute(qa['native_timing'])
        if not timing.is_file():
            raise ValueError('Current timing evidence is missing')
        protected.update((timing, timing.resolve()))
    rollback = plan.get('rollback')
    if rollback:
        rollback = absolute(rollback)
        if (rollback.parent != work or not re.fullmatch(r'previous-v\d+|previous-export', rollback.name)
                or not rollback.is_dir() or rollback.is_symlink() or not any(rollback.rglob('*.mp4'))):
            raise ValueError('Rollback must be one existing previous export directly under work/')
        protected.add(rollback)
    # Keep evidence that review notes link to, including percent-encoded file URLs.
    for note in plan['review_notes']:
        note = absolute(note)
        for target in re.findall(r'\]\(([^\n]+?)\)', note.read_text(encoding='utf-8')):
            target = target.strip().strip('<>')
            parsed = urlsplit(target)
            if parsed.scheme not in ('', 'file') or parsed.netloc not in ('', 'localhost'):
                continue
            raw = unquote(parsed.path)
            if re.match(r'^/[A-Za-z]:', raw):
                raw = raw[1:]
            path = Path(raw)
            path = Path(os.path.abspath(path if path.is_absolute() else note.parent / path))
            if path.is_relative_to(work) or path.resolve().is_relative_to(work):
                if not path.exists():
                    raise ValueError(f'Review links missing work evidence: {path}')
                protected.update((path, path.resolve()))

    def kept(path):
        return any(path == keep or path.is_relative_to(keep) for keep in protected)

    entries = list(walk(work))
    for directory in work.iterdir():
        if re.fullmatch(r'previous-v\d+|previous-export|revision-.*', directory.name) and directory != rollback:
            if any(kept(p) for p in [directory, *[p for p in entries if p.is_relative_to(directory)]]):
                raise ValueError(f'Copy retained dependencies out of superseded version first: {directory}')
    candidates = [p for p in entries if (p.is_file() or is_link(p)) and not kept(p)]
    directories = [p for p in entries if p.is_dir() and not is_link(p) and not kept(p)
                   and not any(keep.is_relative_to(p) for keep in protected)]
    records = [{'source': str(p), 'relative': p.relative_to(out).as_posix(), **snapshot(p)} for p in candidates]
    result = {'master_sha256': master_hash, 'companion_sha256': plan.get('companion_sha256'),
              'rollback': str(rollback) if rollback else None, 'files': records,
              'bytes': sum(r['bytes'] for r in records), 'apply': apply}
    if not apply or (not records and not directories):
        return result

    staging = Path(trash_root).resolve(strict=True) if trash_root else out.parent
    if staging == out or staging.is_relative_to(out):
        raise ValueError('The retention batch must sit outside the export')
    batch = staging / f'.demo-retention-{out.name}-{uuid.uuid4().hex}'
    batch.mkdir()
    for row in records:
        row['destination'] = str(batch / row['relative'])
        source = Path(row['source'])
        if not is_link(source) and not source.resolve().is_relative_to(work.resolve()):
            raise ValueError(f'Refusing a file that resolves outside work/: {source}')
        if snapshot(source) != {k: row[k] for k in ('bytes', 'sha256', 'symlink_target')}:
            raise ValueError(f"Work changed during retention preflight: {row['source']}")
    result['batch'] = str(batch)
    (batch / 'manifest.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    with (batch / 'completed.jsonl').open('x', encoding='utf-8') as journal:
        for row in records:
            source, destination = Path(row['source']), Path(row['destination'])
            destination.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(destination):
                raise ValueError(f'Batch collision: {destination}')
            source.rename(destination)
            if snapshot(destination) != {k: row[k] for k in ('bytes', 'sha256', 'symlink_target')}:
                raise ValueError(f'Batch verification mismatch: {destination}')
            journal.write(json.dumps(row) + '\n')
            journal.flush()
    for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        (batch / directory.relative_to(out)).mkdir(parents=True, exist_ok=True)
        directory.rmdir()  # Only empty containers, never a recursive delete.
    if digest(master) != master_hash or (companion.exists() and digest(companion) != plan['companion_sha256']):
        raise ValueError('Deliverable changed during retention')
    result['verified'] = True
    (batch / 'verified.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    if trash_root:
        result['trashed_to'] = str(batch)
    else:
        try:
            result['trashed_to'] = send_to_trash(batch, result['bytes'])
        except (OSError, subprocess.SubprocessError) as error:
            result['trashed_to'] = None
            result['trash_error'] = f'{error}; the batch stays at {batch}'
    (out / locations['retention-result.json']).write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('output', type=Path)
    parser.add_argument('--plan', required=True, type=Path)
    parser.add_argument('--apply', action='store_true', help='Move the previewed set to the system trash')
    args = parser.parse_args()
    result = finalize(args.output, args.plan, apply=args.apply)
    if args.apply:
        print(json.dumps({k: v for k, v in result.items() if k != 'files'} | {'files': len(result['files'])}))
    else:
        print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
