"""Publish Block desktop releases under a dedicated, bounded COS mirror prefix."""
import base64
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from sync_cos import cos_request, sha256_hex

ROOT = 'api/store/desktop/'
REPO = 'eachann1024/block'
HOST = f"{os.environ['COS_BUCKET']}.cos.{os.environ['COS_REGION']}.myqcloud.com"
COS = (HOST, os.environ['COS_SECRET_ID'], os.environ['COS_SECRET_KEY'])
FILES = {'block-macos-arm64.dmg', 'block-macos-x64.dmg', 'block-windows-x64-setup.exe',
         'block-linux-x64.AppImage', 'block-linux-x64.deb'}
CHANNELS = {'stable': 'feed.json', 'nightly': 'nightly-feed.json'}


def get(url, limit, api=False, timeout=45):
    headers = {'User-Agent': 'Block-Desktop-Sync'}
    if api:
        url = f'https://api.github.com/repos/{REPO}/{url}'
        headers['Authorization'] = 'Bearer ' + os.environ['GH_TOKEN']
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
                data = r.read(limit + 1)
                if len(data) > limit:
                    raise ValueError('response too large')
                return data
        except urllib.error.HTTPError as exc:
            if exc.code == 404 or attempt == 3:
                raise
        except OSError:
            if attempt == 3:
                raise
        time.sleep(2 ** attempt)


def github(path):
    return json.loads(get(path, 4 << 20, api=True))


PART_SIZE = 1 << 20
STOP = threading.Event()


def md5(data):
    return base64.b64encode(hashlib.md5(data).digest()).decode()


def multipart(key, data, headers):
    # Only the inactive slot is uploaded. Commit atomically after every part
    # has passed COS's Content-MD5 check, preserving successful parts on retry.
    init = cos_request(*COS, 'POST', key, b'', headers, query={'uploads': ''},
                       timeout=12, attempts=2, read_xml=True)
    uid = ET.fromstring(init).findtext('{*}UploadId')
    if not uid:
        raise ValueError('COS did not return an upload ID')
    query = {'uploadId': uid}
    try:
        manifest = ET.Element('CompleteMultipartUpload')
        for number, pos in enumerate(range(0, len(data), PART_SIZE), 1):
            if STOP.is_set():
                raise InterruptedError('mirror sync stopping')
            part = data[pos:pos + PART_SIZE]
            _, result = cos_request(*COS, 'PUT', key, part, {'Content-MD5': md5(part),
                'Content-Type': 'application/octet-stream'}, query={**query, 'partNumber': number}, timeout=20, attempts=3)
            item = ET.SubElement(manifest, 'Part')
            ET.SubElement(item, 'PartNumber').text = str(number)
            ET.SubElement(item, 'ETag').text = result['etag']
        xml = ET.tostring(manifest, encoding='utf-8')
        response = cos_request(*COS, 'POST', key, xml, {'Content-Type': 'application/xml',
            'Content-MD5': md5(xml)}, query=query, read_xml=True)
        if not ET.fromstring(response).tag.endswith('CompleteMultipartUploadResult'):
            raise ValueError('COS multipart completion failed')
    except Exception:
        try:
            cos_request(*COS, 'DELETE', key, query=query, timeout=10, attempts=2)
        except OSError:
            print(f'Could not cancel unfinished parts for {key}', flush=True)
        raise


def put(key, data, digest, filename=None):
    headers = {'x-cos-meta-sha256': digest, 'Cache-Control': 'no-cache',
               'Content-Type': 'application/json; charset=utf-8'}
    if not filename:
        # Only sign validated manifests. Bind the channel/path too, so the
        # nightly feed cannot be replayed at the stable URL.
        headers['x-cos-meta-ed25519'] = subprocess.check_output(['node', '-e', '''
            const crypto = require('node:crypto');
            const seed = Buffer.from(process.env.DESKTOP_SIGNING_SEED, 'base64');
            const key = crypto.createPrivateKey({format:'der', type:'pkcs8',
              key: Buffer.concat([Buffer.from('302e020100300506032b657004220420','hex'), seed])});
            process.stdout.write(crypto.sign(null, require('fs').readFileSync(0), key).toString('base64'));
        '''], input=key.encode() + b'\n' + data).decode()
    if filename:
        headers.update({'Content-Disposition': f'attachment; filename="{filename}"',
                        'Content-Type': 'application/octet-stream'})
    if filename and len(data) > PART_SIZE:
        multipart(key, data, headers)
    else:
        cos_request(*COS, 'PUT', key, data, {**headers, 'Content-MD5': md5(data)})
    if not matches(key, digest, len(data)):
        raise ValueError(f'COS verification failed for {key}')


def matches(key, digest, size):
    try:
        _, h = cos_request(*COS, 'HEAD', key, timeout=8)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    return h.get('x-cos-meta-sha256') == digest and int(h['content-length']) == size


def upload(asset):
    if STOP.is_set():
        raise InterruptedError('mirror sync stopping')
    key = ROOT + asset['cos_path']
    size, digest = asset['size'], asset['sha256']
    if matches(key, digest, size):
        return
    data = get(asset['browser_download_url'], size)
    if len(data) != size or sha256_hex(data) != digest:
        raise ValueError(f'Source digest mismatch: {key}')
    put(key, data, digest, asset['name'])
    print(f"Verified {asset['name']} ({size} bytes)", flush=True)


def version(tag):
    if not re.fullmatch(r'v\d+\.\d+\.\d+', tag):
        raise ValueError('invalid tag')
    return tuple(map(int, tag[1:].split('.')))


def locator_file(channel):
    return Path('desktop-latest.json' if channel == 'stable' else 'desktop-nightly.json')


def publish_locator(channel, entry):
    # Cloudflare's overseas PoPs can't always reach Guangzhou. Replicate only
    # the small verified locator for the Worker, never binaries or credentials.
    latest = {k: entry[k] for k in ('tag', 'assets', 'published_at', 'html_url')}
    latest['deltas'] = [{k: a[k] for k in ('name', 'size', 'cos_path', 'sha256')}
                        for a in entry.get('deltas', [])]
    small = json.dumps({'repo': REPO, 'latest_tag': entry['tag'], 'releases': [latest]}, separators=(',', ':')).encode()
    locator_file(channel).write_bytes(small + b'\n')


def publish_feed(key, feed, slot, blob, pending=False):
    feed.update(cos_slot=slot, cos_source=blob, cos_checked=int(time.time()), cos_signed=1)
    if pending:
        feed['cos_pending'] = True
    else:
        feed.pop('cos_pending', None)
    data = json.dumps(feed, ensure_ascii=False, separators=(',', ':')).encode()
    put(key, data, sha256_hex(data))


def publish_marker(marker, feed, locator=None):
    head = {k: feed[k] for k in ('latest_tag', 'cos_checked', 'cos_source')}
    # Without a verified locator hash the next run must resume copying files.
    if locator is not None:
        head['locator_sha256'] = sha256_hex(locator)
    data = json.dumps(head, separators=(',', ':')).encode()
    put(marker, data, sha256_hex(data))


def sync(channel, filename, blob):
    key = ROOT + f'updates/{filename}'
    # Commit this tiny signed marker last. Only fetch the full manifest on
    # change, daily integrity check, or recovery from a partial publication.
    marker = key.replace('feed.json', 'version.json')
    try:
        head = json.loads(get(f'https://{HOST}/{marker}', 1024, timeout=8))
        local = locator_file(channel)
        if (head.get('cos_source') == blob and 0 <= time.time() - head.get('cos_checked', 0) < 86400
                and local.is_file() and sha256_hex(local.read_bytes()) == head.get('locator_sha256')):
            print(f'{channel} up to date')
            return
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    try:
        current = json.loads(get(f'https://{HOST}/{key}', 4 << 20, timeout=8))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        current = {}
    feed = json.loads(base64.b64decode(github('git/blobs/' + blob)['content']))
    entry = feed['releases'][0]
    tag = entry['tag']
    if current and current.get('cos_slot') not in ('a', 'b'):
        raise ValueError('invalid active slot')
    if current and version(tag) < version(current['latest_tag']):
        raise ValueError('refusing mirror rollback')
    version(tag)
    release = github(f'releases/tags/{tag}')
    if (release['draft'] or release['tag_name'] != tag or feed['repo'] != REPO
            or feed['latest_tag'] != tag or release['prerelease'] != entry.get('prerelease', False)
            or (channel == 'stable' and release['prerelease'])):
        raise ValueError('wrong release channel or tag')
    official = {a['name']: a for a in release['assets']}
    full, patches = entry['assets'], entry.get('deltas', [])
    if len(full) != len(FILES) or {a['name'] for a in full} != FILES or len(patches) > 40:
        raise ValueError('unexpected desktop inventory')
    # A nightly release also refreshes the stable feed timestamp. Do not
    # overwrite a second full set of binaries when only metadata changed.
    slot = current.get('cos_slot', 'b')
    previous = current.get('releases', [{}])[0]
    def inventory(release):
        return [(a['name'], a['sha256']) for a in release.get('assets', []) + release.get('deltas', [])]
    changed = tag != previous.get('tag') or inventory(entry) != inventory(previous)
    # Keep using the inactive slot across retries, even if a newer tag arrives.
    if changed and not current.get('cos_pending'):
        slot = 'b' if slot == 'a' else 'a'
    for i, a in enumerate(full + patches):
        name = a['name']
        if i >= len(full) and not re.fullmatch(r'block-(?:macos-(?:arm64|x64)|(?:linux|windows)-x64)-delta-\d+\.\d+\.\d+-to-\d+\.\d+\.\d+\.bpatch', name):
            raise ValueError('invalid patch name')
        ref = official[name]
        if (not re.fullmatch('[0-9a-f]{64}', a['sha256']) or ref['digest'] != 'sha256:' + a['sha256']
                or not 0 < a['size'] == ref['size'] <= 64 << 20
                or a['browser_download_url'] != f'https://github.com/{REPO}/releases/download/{tag}/{name}'):
            raise ValueError(f'invalid asset {name}')
        a.pop('cos_path', None)
    # A slow or failed copy must not strand clients on a full-only release.
    # The signed manifest already binds every download to its GitHub digest.
    # Omit every slot until verified: clients use the edge/GitHub in the meantime.
    if changed or current.get('cos_pending'):
        publish_feed(key, feed, slot, blob, pending=True)
        publish_marker(marker, feed)
        print(f'Published verified {channel} {tag} metadata with {len(patches)} patches before caching', flush=True)
    for i, a in enumerate(full + patches):
        name = a['name']
        target = name if i < len(full) else f'delta-{i - len(full)}.bpatch'
        a['cos_path'] = f'{channel}/{slot}/{target}'
    # Bound memory and allow independent uploads to progress on slow links.
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(upload, full + patches))
    if STOP.is_set():
        raise InterruptedError('mirror sync stopping')
    publish_feed(key, feed, slot, blob)
    publish_locator(channel, entry)
    small = locator_file(channel).read_bytes()
    if channel == 'stable':
        put(ROOT + 'updates/latest.json', small, sha256_hex(small))
    publish_marker(marker, feed, small)
    print(f"Published {channel} {tag}: {len(full)} installers and {len(patches)} patches")


def mirror_intro():
    # Only this fixed inventory can use the private video prefix. Never accept a caller-supplied URL.
    films = {
        'zh': (9735783, 'd28b14f2db9016b3407e092d0d77cd85e970f57e752f36d1606128518baa0c42'),
        'en': (9719528, 'e7c8394f2b7e59802beb9f35a0dcd8261bf7c1bd36d781c3009363c9e7e45bba'),
    }
    for lang, (size, digest) in films.items():
        name = f'block-mindmap-v1-{lang}.mp4'
        upload({'name': name, 'size': size, 'sha256': digest, 'cos_path': 'stable/intro/' + name,
                'browser_download_url': 'https://block.cooool.top/assets/' + name})


if __name__ == '__main__':
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())
    if sys.argv[1:] == ['--intro']:
        mirror_intro()
        raise SystemExit(0)
    files = {f['name']: f['sha'] for f in github('contents/updates?ref=main')}
    failures = []
    # Don't let a stalled trans-Pacific connection hold up the other channel.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        tasks = {pool.submit(sync, ch, name, files[name]): ch for ch, name in CHANNELS.items()}
        for task in concurrent.futures.as_completed(tasks):
            channel = tasks[task]
            try:
                task.result()
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    url = urllib.parse.urlsplit(exc.url)
                    print(f'HTTP {exc.code} on {url.hostname} {url.path[:100]}')
                print(f'::error::{channel}: {exc}', flush=True)
                failures.append(channel)
    if failures:
        raise SystemExit('Failed: ' + ', '.join(failures))
