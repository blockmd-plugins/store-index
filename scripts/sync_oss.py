"""Mirror only the verified desktop inventories to private Standard LRS storage."""
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

BUCKET = 'cooool-block-hk'
REGION = 'cn-hongkong'
HOST = f'{BUCKET}.oss-{REGION}.aliyuncs.com'
REPO = 'eachann1024/block'
INSTALLERS = {'block-macos-arm64.dmg', 'block-macos-x64.dmg', 'block-windows-x64-setup.exe',
              'block-linux-x64.AppImage', 'block-linux-x64.deb'}


def request(method, path, data=None, metadata=None):
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    scope = [stamp[:8], REGION, 'oss', 'aliyun_v4_request']
    headers = {'x-oss-date': stamp, 'x-oss-content-sha256': 'UNSIGNED-PAYLOAD'}
    if data is not None:
        headers.update({'content-type': 'application/octet-stream',
                        'content-md5': base64.b64encode(hashlib.md5(data).digest()).decode(),
                        'x-oss-meta-sha256': metadata})
    canonical = ''.join(f'{k}:{v}\n' for k, v in sorted(headers.items()))
    text = f'{method}\n/{BUCKET}/{path}\n\n{canonical}\n\nUNSIGNED-PAYLOAD'
    signing = 'OSS4-HMAC-SHA256\n' + stamp + '\n' + '/'.join(scope) + '\n' + hashlib.sha256(text.encode()).hexdigest()
    key = ('aliyun_v4' + os.environ['OSS_SK']).encode()
    for value in scope:
        key = hmac.digest(key, value.encode(), 'sha256')
    signature = hmac.new(key, signing.encode(), 'sha256').hexdigest()
    headers['Authorization'] = (f"OSS4-HMAC-SHA256 Credential={os.environ['OSS_AK']}/" +
                                '/'.join(scope) + ',Signature=' + signature)
    req = urllib.request.Request(f'https://{HOST}/{path}', data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as response:
        return response.headers


def matches(path, asset):
    try:
        headers = request('HEAD', path)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    return (headers.get('x-oss-meta-sha256') == asset['sha256'] and
            int(headers['content-length']) == asset['size'])


def mirror(item):
    tag, asset = item
    path = 'desktop/' + asset['cos_path']
    for attempt in range(4):
        try:
            if matches(path, asset):
                return
            url = f"https://github.com/{REPO}/releases/download/{tag}/{asset['name']}"
            with urllib.request.urlopen(url, timeout=90) as response:
                data = response.read(asset['size'] + 1)
            if len(data) != asset['size'] or hashlib.sha256(data).hexdigest() != asset['sha256']:
                raise ValueError(f'Invalid release bytes for {path}')
            request('PUT', path, data, asset['sha256'])
            if not matches(path, asset):
                raise ValueError(f'OSS verification failed for {path}')
            print(f'Verified {path}', flush=True)
            return
        except OSError as error:
            if attempt == 3 or getattr(error, 'code', 0) in (401, 403):
                raise
            time.sleep(2 ** attempt)


def inventory(channel):
    name = 'latest' if channel == 'stable' else 'nightly'
    doc = json.loads(Path(f'desktop-{name}.json').read_bytes())
    entry = doc['releases'][0]
    tag = entry['tag']
    full, patches = entry['assets'], entry.get('deltas', [])
    if (doc['repo'] != REPO or tag != doc['latest_tag'] or not re.fullmatch(r'v\d+\.\d+\.\d+', tag)
            or len(full) != 5 or {a['name'] for a in full} != INSTALLERS or len(patches) > 40):
        raise ValueError('Invalid desktop inventory')
    # Bound even the high-water mark of all four slots, including old patches.
    # 4 * (5 * 48 + 40 * 22) MiB = 4480 MiB. Versioning must stay off.
    for i, asset in enumerate(full + patches):
        target = asset['name'] if i < 5 else f'delta-{i - 5}.bpatch'
        if (not re.fullmatch(fr'{channel}/[ab]/{re.escape(target)}', asset['cos_path'])
                or not re.fullmatch(r'block-[a-zA-Z0-9.-]+', asset['name'])
                or not re.fullmatch('[0-9a-f]{64}', asset['sha256'])
                or not 0 < asset['size'] <= 64 << 20):
            raise ValueError(f'Invalid or oversized object in {channel}')
        # Larger verified assets still have their COS and edge routes. Keep
        # the per-slot budget without blocking all other incremental updates.
        if asset['size'] > (48 if i < 5 else 22) << 20:
            print(f"Using COS/edge for {asset['name']} (outside OSS slot budget)", flush=True)
            continue
        yield tag, asset


if __name__ == '__main__':
    items = list(inventory('stable')) + list(inventory('nightly'))
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(mirror, items))
    print(f'Confirmed {len(items)} objects in Hong Kong')
