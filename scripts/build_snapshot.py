"""Build a deterministic, all-or-nothing static snapshot. Never execute plugin code."""
import argparse
import copy
import hashlib
import json
import pathlib
import posixpath
import re
import shutil
import subprocess
import tempfile
import urllib.request
from jsonschema import Draft202012Validator
import validate

ROOT = pathlib.Path(__file__).resolve().parents[1]
MAX_RESOURCE = 256 * 1024
MAX_TOTAL = 16 * 1024 * 1024
MAX_PACKAGE = MAX_TOTAL
ORIGIN = 'https://plugins.netcatty.app'
HEADERS = """/*
  Access-Control-Allow-Origin: *
  X-Content-Type-Options: nosniff
  Referrer-Policy: no-referrer
  Content-Security-Policy: default-src 'none'; frame-ancestors 'none'
/v2/*
  Cache-Control: public, max-age=60, must-revalidate
/v1/snapshot.json
  Cache-Control: public, max-age=60, must-revalidate
/catalog.json
  Cache-Control: public, max-age=60, must-revalidate
/index.json
  Cache-Control: public, max-age=60, must-revalidate
/delivery.json
  Cache-Control: public, max-age=60, must-revalidate
/assets/*
  Cache-Control: public, max-age=31536000, immutable
/snapshots/*
  Cache-Control: public, max-age=31536000, immutable
"""


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def reject_constant(value):
    raise ValueError('Nonstandard JSON constant: ' + value)


def parse(data):
    return validate.load_json(data)


def canonical(value):
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode()


def git_file(ref, path):
    require(bool(re.fullmatch('[a-f0-9]{40}', ref)), 'Registry ref must be a full commit SHA')
    return subprocess.check_output(['git', 'show', f'{ref}:{path}'], cwd=ROOT)


def fetch_source(repository, commit, source_path):
    # Fixed raw origin, full source commit, no credentials or redirects.
    require(bool(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository)), 'Invalid repository')
    require(bool(re.fullmatch('[a-f0-9]{40}', commit)), 'Unpinned source commit')
    require(bool(re.fullmatch(r'[A-Za-z0-9_./-]+', source_path)) and
            all(p not in ('', '.', '..') for p in source_path.split('/')), 'Unsafe source path')
    url = f'https://raw.githubusercontent.com/{repository}/{commit}/{source_path}'
    opener = urllib.request.build_opener(validate.NoRedirect)
    with opener.open(urllib.request.Request(url, headers={'User-Agent':'netcatty-static-snapshot'}), timeout=20) as response:
        content = response.read(MAX_RESOURCE + 1)
    require(len(content) <= MAX_RESOURCE, 'Source resource exceeds 256 KiB')
    return content


def fetch_avatar(source):
    if source['kind'] == 'repository':
        return fetch_source(source['repository'], source['commit'], source['sourcePath'])
    # Reviewed numeric account identity, never inferred from a repository owner.
    url = f"https://avatars.githubusercontent.com/u/{source['userId']}?s=128&v=4"
    opener = urllib.request.build_opener(validate.NoRedirect)
    with opener.open(urllib.request.Request(url, headers={'User-Agent':'netcatty-static-snapshot'}), timeout=20) as response:
        body = response.read(MAX_RESOURCE + 1)
    require(len(body) <= MAX_RESOURCE, 'Avatar exceeds 256 KiB')
    return body


def assert_raster(body, format):
    # Transport/type check only; clients still decode through their rasterizer.
    if format == 'png':
        require(len(body) >= 33 and body[:8] == b'\x89PNG\r\n\x1a\n' and body[12:16] == b'IHDR', 'Avatar is not PNG')
    else:
        require(len(body) >= 20 and body[:4] == b'RIFF' and body[8:12] == b'WEBP'
                and int.from_bytes(body[4:8], 'little') + 8 == len(body), 'Avatar is not WebP')


def rewrite_readme_images(text, readme_source_path, rewrites):
    readme_dir = posixpath.dirname(readme_source_path) or '.'
    candidates = []
    for src_path, asset_path in rewrites.items():
        rel_path = posixpath.relpath(src_path, readme_dir)
        variants = []
        for variant in (rel_path, f'./{rel_path}' if not rel_path.startswith(('./', '../')) else None, src_path):
            if variant and variant not in variants:
                variants.append(variant)
        for variant in variants:
            candidates.append((variant, asset_path))
    # Replace longest references first to avoid partial prefix overlap.
    candidates.sort(key=lambda pair: len(pair[0]), reverse=True)
    for ref, asset_path in candidates:
        esc = re.escape(ref)
        # Markdown inline image: ![alt](path) or ![alt](path "title") or ![alt](<path>)
        text = re.sub(
            rf'(!\[[^\]]*\]\(\s*<?){esc}(>?(?:\s+(?:"[^"]*"|\'[^\']*\'|\([^)]*\)))?\s*\))',
            lambda m, dst=asset_path: m.group(1) + dst + m.group(2),
            text,
        )
        # Markdown reference definition: [id]: path or [id]: <path> "title"
        text = re.sub(
            rf'(?m)^(\s*\[[^\]]+\]:\s*<?){esc}(>?(?:\s+(?:"[^"]*"|\'[^\']*\'|\([^)]*\)))?\s*)$',
            lambda m, dst=asset_path: m.group(1) + dst + m.group(2),
            text,
        )
        # HTML src/srcset attributes
        for attr in ('src', 'srcset'):
            for quote in ('"', "'"):
                text = text.replace(f'{attr}={quote}{ref}{quote}', f'{attr}={quote}{asset_path}{quote}')
    return text


def build(registry_ref, output, fetcher=fetch_source, package_fetcher=None, avatar_fetcher=fetch_avatar, *, channel='v1', retain=False):
    output = pathlib.Path(output)
    require(not output.exists(), 'Output already exists; use a new destination')
    require(channel in ('v1', 'v2'), 'Unknown channel')
    prefix = 'v2/' if channel == 'v2' else ''
    index_bytes = git_file(registry_ref, prefix + 'index.json')
    catalog_bytes = git_file(registry_ref, prefix + 'catalog.json')
    ledger, catalog = parse(index_bytes), parse(catalog_bytes)
    projected = validate.validate(ledger)
    require(canonical(catalog) == canonical(projected), 'Catalog differs from active ledger projection')
    if channel == 'v2':
        require(all(e['manifest']['engines']['api'] == '>=0.2.0 <0.3.0' and
                    'views.host-drawn' in e['manifest']['features']['required'] and e.get('artifact')
                    for e in catalog), 'GPUI requires API 0.2 host-drawn packages')
    pins_bytes = (ROOT / ('v2/sources.json' if prefix else 'distribution/sources.json')).read_bytes()
    pins = parse(pins_bytes)
    Draft202012Validator(parse((ROOT / 'schema/distribution-sources.schema.json').read_bytes())).validate(pins)
    version = pins.get('deliveryVersion', 1)
    require(version == 2 or all('artifact' not in e for e in catalog), 'Package mirroring requires reviewed deliveryVersion 2')
    authors = {author['subject']:author for author in pins.get('authors', [])}
    require(len(authors) == len(pins.get('authors', [])), 'Duplicate author subject')
    for author in authors.values():
        avatar = author['avatar']
        if avatar and avatar['source']['kind'] == 'github-avatar':
            require(author['subject'] == f"github-user:{avatar['source']['userId']}", 'Avatar account does not match author subject')
    keys = [(p['id'], p['version'], p['repository'], p['commit']) for p in pins['plugins']]
    require(len(keys) == len(set(keys)), 'Duplicate source-resource pin')
    pin_map = dict(zip(keys, pins['plugins']))
    selected = {(e['id'], e['version'], e['repository'], e['commit']) for e in catalog}
    require(set(pin_map) == selected, 'Resource pins must exactly cover current catalog')
    for entry in catalog:
        subject = pin_map[(entry['id'], entry['version'], entry['repository'], entry['commit'])].get('authorSubject')
        if subject is not None:
            require(subject in authors and authors[subject]['displayName'] == entry['author'], 'Author subject does not match displayed author')
    # Canonical ledger remains untouched. Only the generated distribution view
    # rewrites artifact locations; identity, manifest, tag and digest stay exact.
    upstream_catalog = catalog
    ledger = copy.deepcopy(ledger)
    if version == 2:
        for plugin in ledger['plugins']:
            for record in plugin['versions']:
                artifact = record['entry'].get('artifact')
                if artifact:
                    artifact['url'] = f"{ORIGIN}/assets/{artifact['sha256']}.ncpkg"
        catalog = [copy.deepcopy(record['entry']) for plugin in ledger['plugins']
                   for record in plugin['versions'] if record['entry']['version'] == plugin['current']]
        index_bytes, catalog_bytes = canonical(ledger), canonical(catalog)
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = pathlib.Path(tempfile.mkdtemp(prefix='.snapshot-', dir=output.parent))
    total = 0
    try:
        def asset(body, suffix, limit):
            nonlocal total
            require(0 < len(body) <= limit, 'Resource exceeds delivery limit')
            path = f'/assets/{sha(body)}{suffix}'
            target = stage / path.lstrip('/')
            if not target.exists():
                total += len(body)
                require(total <= MAX_TOTAL, 'Snapshot source resources exceed 16 MiB')
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(body)
            return {'path':path, 'sha256':sha(body), 'size':len(body)}

        delivery = {'schemaVersion':version, 'registryCommit':registry_ref, 'catalogSha256':sha(catalog_bytes),
                    'indexSha256':sha(index_bytes), 'sourceLockSha256':sha(pins_bytes),
                    'builderSha256':sha(pathlib.Path(__file__).read_bytes()), 'plugins':[]}
        avatar_cache = {}
        for e in upstream_catalog:
            key = (e['id'], e['version'], e['repository'], e['commit'])
            resources = pin_map[key]['resources']
            require(resources['readme']['sourcePath'] == e['readme'], 'README pin mismatch')
            declared_icon = e['manifest'].get('icon', {})
            for theme, kind in [('light','iconLight'), ('dark','iconDark')]:
                if kind in resources:
                    expected_icon = declared_icon.get(theme, '\0')
                    source_icon = resources[kind]['sourcePath']
                    require(declared_icon.get('kind') == 'package' and
                            (source_icon == expected_icon or source_icon.endswith('/'+expected_icon)),
                            'Icon pin must match declared package icon')
            item = {k:e[k] for k in ('id','version','repository','commit')}
            item.update({'readme':None,'iconLight':None,'iconDark':None,'avatar':None,'artifact':None})
            readme_rewrites = {}
            if 'readmeImages' in resources:
                require(version == 2, 'README images require delivery v2')
                readme_images = []
                seen_image_paths = set()
                for img_pin in resources['readmeImages']:
                    src_path = img_pin['sourcePath']
                    require(src_path not in readme_rewrites, 'Duplicate README image source path')
                    body = fetcher(e['repository'], e['commit'], src_path)
                    require(0 < len(body) <= MAX_RESOURCE and sha(body) == img_pin['sha256'], 'README image size/hash mismatch')
                    suffix = pathlib.PurePosixPath(src_path).suffix
                    require(suffix in ('.png', '.webp'), 'Unsupported README image type')
                    assert_raster(body, 'png' if suffix == '.png' else 'webp')
                    ref = asset(body, suffix, MAX_RESOURCE)
                    require(ref['path'] not in seen_image_paths, 'Duplicate README image asset')
                    seen_image_paths.add(ref['path'])
                    readme_rewrites[src_path] = ref['path']
                    readme_images.append(ref)
                if readme_images:
                    item['readmeImages'] = readme_images
            for kind, pin in resources.items():
                if kind == 'readmeImages':
                    continue
                body = fetcher(e['repository'], e['commit'], pin['sourcePath'])
                require(len(body) <= MAX_RESOURCE and sha(body) == pin['sha256'], 'Resource size/hash mismatch')
                suffix = pathlib.PurePosixPath(pin['sourcePath']).suffix
                require(suffix == '.md' if kind == 'readme' else suffix in ('.png','.webp'), 'Unsupported resource type')
                if kind == 'readme':
                    text = body.decode('utf-8')
                    if readme_rewrites:
                        text = rewrite_readme_images(text, pin['sourcePath'], readme_rewrites)
                        body = text.encode('utf-8')
                        require(len(body) <= MAX_RESOURCE, 'Rewritten README exceeds 256 KiB')
                item[kind] = asset(body, suffix, MAX_RESOURCE)
            subject = pin_map[key].get('authorSubject')
            avatar_pin = authors[subject]['avatar'] if subject else None
            if version == 2 and avatar_pin is not None:
                if subject not in avatar_cache:
                    body = avatar_fetcher(avatar_pin['source'])
                    require(len(body) == avatar_pin['size'] and sha(body) == avatar_pin['sha256'], 'Avatar size/hash mismatch')
                    assert_raster(body, avatar_pin['format'])
                    avatar_cache[subject] = asset(body, '.' + avatar_pin['format'], MAX_RESOURCE)
                item['avatar'] = avatar_cache[subject]
            if 'artifact' in e:
                body = (package_fetcher(e['artifact']['url']) if package_fetcher else
                        validate.download(e['artifact']['url'], limit=min(MAX_PACKAGE, MAX_TOTAL - total)))
                require(0 < len(body) <= MAX_PACKAGE and total + len(body) <= MAX_TOTAL, 'Package exceeds snapshot byte budget')
                validate.inspect_package(body, e)
                item['artifact'] = asset(body, '.ncpkg', MAX_PACKAGE)
            delivery['plugins'].append(item)
        schema = 'delivery-v2.schema.json' if version == 2 else 'delivery.schema.json'
        Draft202012Validator(parse((ROOT / 'schema' / schema).read_bytes())).validate(delivery)
        # Reuse the published Electron snapshot only after reproducing every
        # catalog, index, package and resource digest with the current builder.
        if retain and channel == 'v1':
            previous = parse((ROOT / 'distribution/retained-v1.json').read_bytes())
            if {**previous, 'registryCommit': registry_ref, 'builderSha256': delivery['builderSha256']} == delivery:
                delivery = previous
                registry_ref = previous['registryCommit']
        delivery_bytes = canonical(delivery)
        snapshot_id = sha(delivery_bytes)
        snapshot_dir = stage / 'snapshots' / snapshot_id
        snapshot_dir.mkdir(parents=True)
        pointer = {'schemaVersion':1,'registryCommit':registry_ref,'snapshotId':snapshot_id}
        for name, body in [('catalog',catalog_bytes),('index',index_bytes),('delivery',delivery_bytes)]:
            filename = name + '.json'
            (snapshot_dir / filename).write_bytes(body)
            (stage / filename).write_bytes(body)
            pointer[name] = {'path':f'/snapshots/{snapshot_id}/{filename}','sha256':sha(body),'size':len(body)}
        (stage/'v1').mkdir()
        (stage/'v1/snapshot.json').write_bytes(canonical(pointer))
        (stage/'_headers').write_text(HEADERS)
        files = sorted(p for p in stage.rglob('*') if p.is_file())
        checksum = ''.join(f'{sha(p.read_bytes())}  {p.relative_to(stage).as_posix()}\n' for p in files)
        (stage/'SHA256SUMS').write_text(checksum)
        # The destination appears only after every resource and document validates.
        stage.rename(output)
        return pointer
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def build_channels(registry_ref, output):
    output = pathlib.Path(output)
    require(not output.exists(), 'Output already exists')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage, gpui = pathlib.Path(tmp)/'site', pathlib.Path(tmp)/'gpui'
        v1 = build(registry_ref, stage, retain=True)
        v2 = build(registry_ref, gpui, channel='v2')
        (gpui/'v1').rename(stage/'v2')
        for name in ('index.json', 'catalog.json', 'delivery.json'):
            (gpui/name).rename(stage/'v2'/name)
        for folder in ('assets', 'snapshots'):
            for src in (gpui/folder).rglob('*'):
                if src.is_file():
                    dest = stage/src.relative_to(gpui)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.exists():
                        require(dest.read_bytes() == src.read_bytes(), 'Conflicting shared asset')
                    else:
                        src.rename(dest)
        files = sorted(f for f in stage.rglob('*') if f.is_file() and f.name != 'SHA256SUMS')
        (stage/'SHA256SUMS').write_text(''.join(
            f'{sha(f.read_bytes())}  {f.relative_to(stage).as_posix()}\n' for f in files))
        stage.rename(output)
        return {'v1': v1, 'v2': v2}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--registry-ref', required=True)
    parser.add_argument('--out', type=pathlib.Path, required=True)
    args = parser.parse_args()
    pointer = build_channels(args.registry_ref, args.out)
    print(json.dumps(pointer, indent=2))


if __name__ == '__main__':
    main()
