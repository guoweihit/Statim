"""Fetch the signed-index-locked Ubuntu pool files, checking every downloaded byte."""
import argparse
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.parse import quote


MIRRORS = [
    'https://archive.ubuntu.com/ubuntu',
    'https://security.ubuntu.com/ubuntu',
    'https://mirrors.edge.kernel.org/ubuntu',
    'https://mirrors.mit.edu/ubuntu',
    'https://ftp.osuosl.org/pub/ubuntu',
    'http://archive.ubuntu.com/ubuntu',
]


def valid(path, entry):
    if not path.is_file() or path.stat().st_size != entry['size']:
        return False
    return hashlib.sha256(path.read_bytes()).hexdigest() == entry['sha256']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--cache', type=Path, help='Optional preloaded package directory; contents are always verified.')
    parser.add_argument('--mirror', action='append', default=[], help='Prefer another Ubuntu-compatible mirror root.')
    args = parser.parse_args()
    packages = json.loads(Path(__file__).with_name('ubuntu-deps.lock.json').read_text(encoding='utf-8'))['debs']
    args.directory.mkdir(parents=True, exist_ok=True)
    curl = shutil.which('curl.exe' if os.name == 'nt' else 'curl')

    def fetch(entry):
        remote_path = entry['path']
        name = Path(remote_path).name
        dest = args.directory / name
        if valid(dest, entry):
            return
        with tempfile.TemporaryDirectory(dir=str(args.directory)) as scratch:
            part = Path(scratch) / 'payload'
            if args.cache and valid(args.cache / name, entry):
                shutil.copyfile(args.cache / name, part)
            else:
                if not curl:
                    raise RuntimeError('Install curl or supply every locked package in --cache.')
                for mirror in args.mirror + MIRRORS:
                    url = mirror.rstrip('/') + '/' + quote(remote_path, safe='/+~.-')
                    response = subprocess.run([curl, '--fail', '--silent', '--show-error', '--location',
                                               '--connect-timeout', '7', '--max-time', '45', '-o', str(part), url],
                                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    if response.returncode == 0 and valid(part, entry):
                        break
                else:
                    raise RuntimeError('No mirror returned the locked SHA-256 for ' + name)
            if not valid(part, entry):
                raise RuntimeError('Digest mismatch: ' + name)
            os.replace(part, dest)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fetch, packages))
    sums = ''.join('{}  {}\n'.format(e['sha256'], Path(e['path']).name) for e in packages)
    (args.directory / 'SHA256SUMS').write_bytes(sums.encode('ascii'))
    print('Verified {} public packages, {} bytes.'.format(len(packages), sum(e['size'] for e in packages)))


if __name__ == '__main__':
    main()
