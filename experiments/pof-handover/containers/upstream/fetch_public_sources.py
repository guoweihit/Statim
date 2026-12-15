"""Fetch the two upstream Git commits on the recipient's machine; verify before building any source."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile


def git(directory, *argv):
    return subprocess.check_output(['git', '-C', str(directory)] + list(argv))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fetch(entry, destination, cache):
    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory)
        git(temp, 'init', '--bare', '--quiet', '.')
        origin = str((cache / entry['id']).resolve()) if cache else entry['url']
        git(temp, 'fetch', '--quiet', '--no-tags', '--depth=1', origin, entry['commit'])
        if git(temp, 'rev-parse', 'FETCH_HEAD').decode().strip() != entry['commit']:
            raise ValueError('Wrong commit from ' + origin)
        if git(temp, 'rev-parse', 'FETCH_HEAD^{tree}').decode().strip() != entry['git_tree']:
            raise ValueError('Wrong Git tree from ' + origin)
        # Reproduce the public source export that was actually used, including its text EOLs.
        empty_attributes = temp / 'empty-global-attributes'
        empty_attributes.touch()
        archive = ('-c', 'core.autocrlf=true', '-c', 'core.eol=crlf',
                   '-c', 'core.attributesFile=' + str(empty_attributes), 'archive', '--format=tar',
                   '--prefix=' + entry['prefix'], 'FETCH_HEAD')
        raw = git(temp, *archive)
        if sha(raw) != entry['exported_tar_sha256']:
            raise ValueError('Unexpected canonical source tar: ' + entry['id'])
        allow = {item['path']: item['sha256'] for item in entry['selected']}
        with tarfile.open(fileobj=io.BytesIO(raw)) as original:
            if sum(member.isfile() for member in original) != entry['full_files']:
                raise ValueError('Invalid upstream file count')
        # Git supplies the same canonical tar headers on all supported Python hosts.
        selected = raw if entry['id'] == 'pofswitch' else git(temp, *archive, '--', *sorted(allow))
    included = []
    with tarfile.open(fileobj=io.BytesIO(selected)) as snapshot:
        for member in snapshot:
            if member.isdir():
                continue
            name = member.name[len(entry['prefix']):]
            if not member.isfile() or name not in allow or sha(snapshot.extractfile(member).read()) != allow[name]:
                raise ValueError('Unexpected build input: ' + name)
            included.append(name)
    if sorted(included) != sorted(allow):
        raise ValueError('Incomplete source selection')
    file_name = 'switch.tgz' if entry['id'] == 'pofswitch' else 'controller.tgz'
    target = destination / file_name
    with target.open('wb') as f, gzip.GzipFile(filename='', mode='wb', fileobj=f, compresslevel=9, mtime=0) as gz:
        gz.write(selected)
    print('{}: {} pinned upstream paths selected'.format(entry['id'], len(included)))
    return {'upstream': entry['url'], 'commit': entry['commit'], 'tree': entry['git_tree'],
            'verified_upstream_tar': sha(raw), 'runtime_files': len(included),
            'runtime_tar_sha256': sha(selected), 'local_archive': file_name, 'local_archive_sha256': sha(target.read_bytes())}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--git-cache', type=Path, help='Optional directory of verified public local Git clones named pctrl and pofswitch.')
    args = parser.parse_args()
    args.destination.mkdir(parents=True, exist_ok=False)
    lock = json.loads(Path(__file__).with_name('source-lock.json').read_text(encoding='utf-8'))
    records = [fetch(entry, args.destination, args.git_cache) for entry in lock['upstreams']]
    (args.destination / 'fetch-provenance.json').write_text(json.dumps(records, indent=2) + '\n', encoding='utf-8')
