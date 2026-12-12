#!/usr/bin/env python3
"""Incrementally sync Block App Store catalog, changelogs, and SHA-256-verified archives to Tencent Cloud COS."""

import hashlib
import hmac
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Block-Store-COS-Sync/1.0"
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cos_sign(secret_id: str, secret_key: str, method: str, path: str, host: str, expires: int = 300, query=None) -> str:
    now = int(time.time())
    key_time = f"{now - 60};{now + expires}"
    sign_key = hmac.new(secret_key.encode("utf-8"), key_time.encode("utf-8"), hashlib.sha1).hexdigest()

    # V5 canonicalizes query names in lowercase, including multipart IDs.
    params = sorted((k.lower(), str(v)) for k, v in (query or {}).items())
    names = ';'.join(k for k, _ in params)
    canonical = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    header_list = "host"
    http_headers = f"host={urllib.parse.quote(host, safe='')}"
    http_string = f"{method.lower()}\n{path}\n{canonical}\n{http_headers}\n"
    http_string_sha1 = hashlib.sha1(http_string.encode("utf-8")).hexdigest()
    string_to_sign = f"sha1\n{key_time}\n{http_string_sha1}\n"
    signature = hmac.new(sign_key.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).hexdigest()

    return (
        f"q-sign-algorithm=sha1"
        f"&q-ak={secret_id}"
        f"&q-sign-time={key_time}"
        f"&q-key-time={key_time}"
        f"&q-header-list={header_list}"
        f"&q-url-param-list={names}"
        f"&q-signature={signature}"
    )


def cos_request(host: str, secret_id: str, secret_key: str, method: str, key: str, body: bytes = None, extra_headers=None, *, timeout=45, query=None, read_xml=False, attempts=5):
    clean_key = "/" + key.lstrip("/")
    quoted_path = urllib.parse.quote(clean_key, safe="/-_.~")
    url = f"https://{host}{quoted_path}"
    if query:
        url += '?' + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
    headers = {"Host": host, "User-Agent": UA}
    if extra_headers:
        headers.update(extra_headers)
    if body is not None:
        headers["Content-Length"] = str(len(body))
    # GitHub runners -> COS Guangzhou occasionally stall on the TLS handshake; retry transient failures.
    last_err = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(2 ** attempt)
        # Re-sign each attempt so a long backoff never outlives the signature.
        headers["Authorization"] = cos_sign(secret_id, secret_key, method, clean_key, host, query=query)
        # urllib otherwise calls sendall once for the entire file. Keep the
        # socket timeout as an inactivity limit instead of a whole-body limit.
        payload = io.BytesIO(body) if body and len(body) > 65536 else body
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if read_xml:
                    return resp.read(65536)
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as err:
            if err.code < 500 and err.code != 429:
                raise
            last_err = err
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as err:
            last_err = err
        print(f"[retry] {method} {clean_key} attempt {attempt + 1} failed: {last_err}", flush=True)
    raise last_err


def cos_head_sha256(host: str, secret_id: str, secret_key: str, key: str) -> str:
    try:
        status, headers = cos_request(host, secret_id, secret_key, "HEAD", key)
        if status == 200:
            return headers.get("x-cos-meta-sha256", "").strip().lower()
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return ""
        raise
    return ""


def cos_put_if_changed(host: str, secret_id: str, secret_key: str, key: str, data: bytes, content_type: str, cache_control: str, expected_sha: str = "") -> str:
    digest = (expected_sha or sha256_hex(data)).strip().lower()
    remote_sha = cos_head_sha256(host, secret_id, secret_key, key)
    if remote_sha and remote_sha == digest:
        return "skipped"
    cos_request(
        host,
        secret_id,
        secret_key,
        "PUT",
        key,
        body=data,
        extra_headers={
            "Content-Type": content_type,
            "Cache-Control": cache_control,
            "x-cos-meta-sha256": digest,
        },
    )
    return "uploaded"


def download_verified(url: str, expected_sha: str) -> bytes:
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA}, method="GET")
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read(MAX_ARCHIVE_BYTES + 1)
                if len(data) > MAX_ARCHIVE_BYTES:
                    raise ValueError(f"archive exceeds {MAX_ARCHIVE_BYTES} bytes")
                got = sha256_hex(data)
                if expected_sha and got != expected_sha.lower():
                    raise ValueError(f"SHA-256 mismatch for {url}: expected {expected_sha[:12]}, got {got[:12]}")
                return data
        except Exception as err:
            last_err = err
            if attempt < 2:
                time.sleep(2)
    raise RuntimeError(f"failed to download {url}: {last_err}")


def load_all_entries(index_data: dict):
    seen = set()
    entries = []
    for key in ("apps", "system_apps"):
        for item in index_data.get(key) or []:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            entries.append(item)
    return entries


def main():
    secret_id = os.environ.get("COS_SECRET_ID", "").strip()
    secret_key = os.environ.get("COS_SECRET_KEY", "").strip()
    bucket = os.environ.get("COS_BUCKET", "").strip()
    region = os.environ.get("COS_REGION", "").strip()

    if not (secret_id and secret_key and bucket and region):
        print("COS credentials or bucket/region not configured; skipping COS sync.")
        return

    host = f"{bucket}.cos.{region}.myqcloud.com"
    stats = {"uploaded": 0, "skipped": 0}

    with open("store-index.json", "rb") as f:
        index_bytes = f.read()
    index_data = json.loads(index_bytes.decode("utf-8"))

    # 1. Sync changelogs/*.json -> api/store/changelogs/<file>
    if os.path.isdir("changelogs"):
        for name in sorted(os.listdir("changelogs")):
            if not name.endswith(".json"):
                continue
            full_path = os.path.join("changelogs", name)
            if not os.path.isfile(full_path):
                continue
            with open(full_path, "rb") as f:
                raw = f.read()
            key = f"api/store/changelogs/{name}"
            res = cos_put_if_changed(
                host,
                secret_id,
                secret_key,
                key,
                raw,
                "application/json; charset=utf-8",
                "public, max-age=600",
            )
            stats[res] += 1
            print(f"[changelog] {key} -> {res}")

    # 2. Incrementally sync plugin archives -> api/store/archive/<id>/<version>
    for entry in load_all_entries(index_data):
        pid = str(entry.get("id") or "").strip()
        ver = str(entry.get("version") or "").strip()
        dl_url = str(entry.get("download_url") or "").strip()
        sha = str(entry.get("sha256") or "").strip().lower()
        if not pid or not ver or not dl_url or dl_url.startswith("builtin://") or not sha:
            continue
        key = f"api/store/archive/{pid}/{ver}"
        remote_sha = cos_head_sha256(host, secret_id, secret_key, key)
        if remote_sha == sha:
            stats["skipped"] += 1
            print(f"[archive] {key} -> skipped (sha256 match)")
            continue
        data = download_verified(dl_url, sha)
        cos_request(
            host,
            secret_id,
            secret_key,
            "PUT",
            key,
            body=data,
            extra_headers={
                "Content-Type": "application/octet-stream",
                "Cache-Control": "public, max-age=31536000, immutable",
                "x-cos-meta-sha256": sha,
            },
        )
        stats["uploaded"] += 1
        print(f"[archive] {key} -> uploaded ({len(data)} bytes)")

    # 3. Sync store-index.json last -> api/store/index.json, so clients never see a version
    #    whose changelog or archive has not reached COS yet.
    res = cos_put_if_changed(
        host,
        secret_id,
        secret_key,
        "api/store/index.json",
        index_bytes,
        "application/json; charset=utf-8",
        "public, max-age=300",
    )
    stats[res] += 1
    print(f"[index] api/store/index.json -> {res} ({len(index_bytes)} bytes)")

    print(f"COS sync complete: uploaded={stats['uploaded']}, skipped={stats['skipped']}")


if __name__ == "__main__":
    main()
