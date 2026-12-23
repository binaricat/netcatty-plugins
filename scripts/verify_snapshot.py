"""Verify the complete build artifact before granting publication credentials."""
import argparse
import hashlib
import json
import pathlib
import re


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify(root, expected_manifest_sha, registry_commit):
    root = pathlib.Path(root)
    manifest = (root / 'SHA256SUMS').read_bytes()
    if digest(manifest) != expected_manifest_sha:
        raise ValueError('Snapshot manifest does not match the trusted build job output')
    listed = set()
    for line in manifest.decode().splitlines():
        checksum, path = line.split('  ', 1)
        if not re.fullmatch('[a-f0-9]{64}', checksum) or path in listed:
            raise ValueError('Invalid checksum entry')
        if not re.fullmatch(r'[A-Za-z0-9_./-]+', path) or any(p in ('', '.', '..') for p in path.split('/')):
            raise ValueError('Invalid snapshot path')
        candidate = root / path
        if candidate.is_symlink() or not candidate.is_file() or digest(candidate.read_bytes()) != checksum:
            raise ValueError('Snapshot file does not match manifest: ' + path)
        listed.add(path)
    actual = {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() or p.is_symlink()}
    if actual != listed | {'SHA256SUMS'}:
        raise ValueError('Snapshot has missing or unlisted files')
    verify_channel(root, listed, registry_commit, 'v1')
    if 'v2/snapshot.json' in listed:
        verify_channel(root, listed, registry_commit, 'v2')


def verify_channel(root, listed, registry_commit, channel):
    pointer = json.loads((root/channel/'snapshot.json').read_bytes())
    aliases = root if channel == 'v1' else root/channel
    if channel == 'v1' and pointer['registryCommit'] != registry_commit:
        retained = pathlib.Path(__file__).resolve().parents[1]/'distribution/retained-v1.json'
        if digest(retained.read_bytes()) == pointer['snapshotId']:
            registry_commit = json.loads(retained.read_bytes())['registryCommit']
    if pointer['registryCommit'] != registry_commit or pointer['snapshotId'] != digest((aliases/'delivery.json').read_bytes()):
        raise ValueError('Snapshot provenance mismatch')
    for name in ('catalog', 'index', 'delivery'):
        record = pointer[name]
        path = f"/snapshots/{pointer['snapshotId']}/{name}.json"
        content = (aliases / (name + '.json')).read_bytes()
        if record['path'] != path or path.lstrip('/') not in listed or record['sha256'] != digest(content) or record['size'] != len(content):
            raise ValueError('Snapshot pointer does not match verified files')
        if (root / path.lstrip('/')).read_bytes() != content:
            raise ValueError('Snapshot aliases disagree')
    delivery = json.loads((aliases/'delivery.json').read_bytes())
    if (delivery['registryCommit'] != registry_commit or
            delivery['catalogSha256'] != pointer['catalog']['sha256'] or
            delivery['indexSha256'] != pointer['index']['sha256']):
        raise ValueError('Delivery provenance mismatch')
    for plugin in delivery['plugins']:
        for kind in ('readme', 'iconLight', 'iconDark', 'avatar', 'artifact'):
            ref = plugin[kind]
            if ref is None:
                continue
            suffixes = ('md',) if kind == 'readme' else ('ncpkg',) if kind == 'artifact' else ('png', 'webp')
            limit = 16 * 1024 * 1024 if kind == 'artifact' else 256 * 1024
            if (set(ref) != {'path','sha256','size'} or type(ref['size']) is not int or
                    not 0 < ref['size'] <= limit or not re.fullmatch('[a-f0-9]{64}', ref['sha256']) or
                    ref['path'] not in [f"/assets/{ref['sha256']}.{suffix}" for suffix in suffixes] or
                    ref['path'].lstrip('/') not in listed):
                raise ValueError('Invalid or missing delivery resource')
            content = (root/ref['path'].lstrip('/')).read_bytes()
            if len(content) != ref['size'] or digest(content) != ref['sha256']:
                raise ValueError('Delivery resource size/hash mismatch')
        readme_images = plugin.get('readmeImages', [])
        if type(readme_images) is not list or len(readme_images) > 8:
            raise ValueError('Invalid delivery readmeImages list')
        seen_images = set()
        for ref in readme_images:
            if (set(ref) != {'path','sha256','size'} or type(ref['size']) is not int or
                    not 0 < ref['size'] <= 256 * 1024 or not re.fullmatch('[a-f0-9]{64}', ref['sha256']) or
                    ref['path'] not in [f"/assets/{ref['sha256']}.{suffix}" for suffix in ('png', 'webp')] or
                    ref['path'] in seen_images or ref['path'].lstrip('/') not in listed):
                raise ValueError('Invalid or missing delivery readme image')
            seen_images.add(ref['path'])
            content = (root/ref['path'].lstrip('/')).read_bytes()
            if len(content) != ref['size'] or digest(content) != ref['sha256']:
                raise ValueError('Delivery readme image size/hash mismatch')
    print('Verified complete static snapshot for', registry_commit)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True, type=pathlib.Path)
    parser.add_argument('--manifest-sha', required=True)
    parser.add_argument('--registry-ref', required=True)
    args = parser.parse_args()
    if not (args.root/'v2/snapshot.json').is_file():
        raise ValueError('Missing GPUI channel')
    verify(args.root, args.manifest_sha, args.registry_ref)
