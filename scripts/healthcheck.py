#!/usr/bin/env python3
"""Verify Block App Store catalog & download routes and report health to block.cooool.top."""

import hashlib
import io
import json
import os
import re
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone

EDGE_BASE = os.environ.get("STORE_EDGE_BASE", "https://block.cooool.top/api/store").rstrip("/")
COS_BUCKET = os.environ.get("COS_BUCKET", "").strip()
COS_REGION = os.environ.get("COS_REGION", "").strip()
CN_BASE = os.environ.get(
    "STORE_CN_BASE",
    f"https://{COS_BUCKET}.cos.{COS_REGION}.myqcloud.com/api/store" if (COS_BUCKET and COS_REGION) else "",
).rstrip("/")
HEALTH_TOKEN = os.environ.get("STORE_HEALTH_TOKEN", "").strip()
RUN_URL = ""
if os.environ.get("GITHUB_SERVER_URL") and os.environ.get("GITHUB_REPOSITORY") and os.environ.get("GITHUB_RUN_ID"):
    RUN_URL = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"

UA = "Block-Store-Healthcheck/1.0"
RELEASE_ASSET_RE = re.compile(r"^https://github\.com/([^/]+/[^/]+)/releases/download/([^/]+)/([^/]+)$")
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024


def http_fetch(url, headers=None, timeout=25, method="GET", body=None):
    req_headers = {"User-Agent": UA}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(MAX_ARCHIVE_BYTES + 1)
        if len(data) > MAX_ARCHIVE_BYTES:
            raise ValueError(f"response exceeds {MAX_ARCHIVE_BYTES} bytes")
        return resp.status, dict(resp.headers.items()), data


def inspect_archive_manifest(data, expected_id):
    """Verify the archive unpacks cleanly and contains a manifest.json with expected_id."""
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for name in zf.namelist():
                if name == "manifest.json" or name.endswith("/manifest.json"):
                    m = json.loads(zf.read(name).decode("utf-8"))
                    if m.get("id") == expected_id:
                        return True, ""
                    return False, f"manifest id mismatch: got {m.get('id')!r}"
        return False, "manifest.json not found in zip archive"
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = member.name.lstrip("./")
            if name == "manifest.json" or name.endswith("/manifest.json"):
                f = tf.extractfile(member)
                if f is None:
                    continue
                m = json.loads(f.read().decode("utf-8"))
                if m.get("id") == expected_id:
                    return True, ""
                return False, f"manifest id mismatch: got {m.get('id')!r}"
    return False, "manifest.json not found in tar archive"


def load_all_entries(index_data):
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


def refresh_and_check_edge_index(local_updated_at, issues):
    if HEALTH_TOKEN:
        for attempt in range(3):
            try:
                http_fetch(
                    f"{EDGE_BASE}/index.json?refresh=1",
                    headers={"Authorization": f"Bearer {HEALTH_TOKEN}"},
                    timeout=15,
                )
                break
            except Exception:
                if attempt < 2:
                    time.sleep(2)

    last_err = None
    for attempt in range(3):
        try:
            status, headers, data = http_fetch(f"{EDGE_BASE}/index.json", timeout=15)
            if status != 200:
                last_err = f"HTTP {status}"
            else:
                parsed = json.loads(data.decode("utf-8"))
                edge_updated = str(parsed.get("updated_at") or "")
                edge_count = len(load_all_entries(parsed))
                if edge_count == 0:
                    last_err = "edge index returned 0 plugins"
                elif local_updated_at and edge_updated != local_updated_at and attempt < 2:
                    # Wait briefly for raw.githubusercontent.com propagation right after commit push.
                    if HEALTH_TOKEN:
                        try:
                            http_fetch(
                                f"{EDGE_BASE}/index.json?refresh=1",
                                headers={"Authorization": f"Bearer {HEALTH_TOKEN}"},
                                timeout=15,
                            )
                        except Exception:
                            pass
                    time.sleep(3)
                    continue
                else:
                    return parsed, headers.get("x-block-store-via", headers.get("X-Block-Store-Via", ""))
        except Exception as err:
            last_err = str(err)
        if attempt < 2:
            time.sleep(3)

    issues.append({
        "id": "store-index",
        "check": "edge_index",
        "detail": f"block.cooool.top /api/store/index.json 不可用或异常: {last_err}",
    })
    return None, ""


def check_archive(url, expected_sha, expected_id, validate_manifest=False):
    started = time.monotonic()
    last_err = None
    for attempt in range(2):
        try:
            status, headers, data = http_fetch(url, timeout=25)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if status != 200:
                last_err = f"HTTP {status}"
                continue
            got_sha = hashlib.sha256(data).hexdigest()
            if expected_sha and got_sha.lower() != expected_sha.lower():
                return False, elapsed_ms, f"SHA-256 mismatch (expected {expected_sha[:12]}, got {got_sha[:12]})", headers
            if validate_manifest:
                ok_manifest, manifest_err = inspect_archive_manifest(data, expected_id)
                if not ok_manifest:
                    return False, elapsed_ms, manifest_err, headers
            return True, elapsed_ms, "", headers
        except urllib.error.HTTPError as err:
            last_err = f"HTTP {err.code}"
        except Exception as err:
            last_err = str(err)
        if attempt == 0:
            time.sleep(1.5)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return False, elapsed_ms, last_err or "unknown error", {}


def check_cn_index(issues):
    if not CN_BASE:
        return
    last_err = None
    for attempt in range(2):
        try:
            status, _, data = http_fetch(f"{CN_BASE}/index.json", timeout=15)
            if status != 200:
                last_err = f"HTTP {status}"
            else:
                parsed = json.loads(data.decode("utf-8"))
                if len(load_all_entries(parsed)) > 0:
                    return
                last_err = "CN COS index returned 0 plugins"
        except Exception as err:
            last_err = str(err)
        if attempt == 0:
            time.sleep(2)
    issues.append({
        "id": "store-index",
        "check": "cn_index",
        "detail": f"腾讯云广州 COS 索引不可用 ({CN_BASE}/index.json): {last_err}",
    })


def check_cn_archive(url, expected_sha, expected_id, full_download=False):
    started = time.monotonic()
    if full_download:
        ok, ms, err, _ = check_archive(url, expected_sha, expected_id, validate_manifest=False)
        return ok, ms, err
    last_err = None
    for attempt in range(2):
        try:
            status, headers, _ = http_fetch(url, timeout=15, method="HEAD")
            elapsed_ms = int((time.monotonic() - started) * 1000)
            lower = {k.lower(): v for k, v in headers.items()}
            if status != 200:
                last_err = f"HTTP {status}"
                continue
            clen = int(lower.get("content-length") or "0")
            if clen <= 0:
                return False, elapsed_ms, "empty content-length"
            got_sha = lower.get("x-cos-meta-sha256", "").strip().lower()
            if expected_sha and got_sha != expected_sha.lower():
                return False, elapsed_ms, f"meta sha256 mismatch (expected {expected_sha[:12]}, got {got_sha[:12]})"
            return True, elapsed_ms, ""
        except urllib.error.HTTPError as err:
            last_err = f"HTTP {err.code}"
        except Exception as err:
            last_err = str(err)
        if attempt == 0:
            time.sleep(1.5)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return False, elapsed_ms, last_err or "unknown error"


def report_health(payload):
    if not HEALTH_TOKEN:
        print("STORE_HEALTH_TOKEN is not set; skipping remote health report.")
        return None
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        status, _, data = http_fetch(
            f"{EDGE_BASE}/health",
            headers={
                "Authorization": f"Bearer {HEALTH_TOKEN}",
                "Content-Type": "application/json",
            },
            method="POST",
            body=body,
            timeout=20,
        )
        res = json.loads(data.decode("utf-8"))
        print(f"Health report posted (HTTP {status}): {json.dumps(res, ensure_ascii=False)}")
        return res
    except Exception as err:
        print(f"::warning::Failed to post health report to {EDGE_BASE}/health: {err}", file=sys.stderr)
        return None


def main():
    with open("store-index.json", "r", encoding="utf-8") as f:
        index_data = json.load(f)
    verified = {}
    if os.path.exists("verified.json"):
        with open("verified.json", "r", encoding="utf-8") as f:
            verified = json.load(f)
    blocklist = set()
    if os.path.exists("blocklist.json"):
        with open("blocklist.json", "r", encoding="utf-8") as f:
            raw_bl = json.load(f)
            if isinstance(raw_bl, list):
                blocklist = set(raw_bl)

    entries = load_all_entries(index_data)
    by_id = {e["id"]: e for e in entries}
    local_updated_at = str(index_data.get("updated_at") or "")
    issues = []

    # 1. Verify edge & CN COS store-index.json availability & freshness.
    refresh_and_check_edge_index(local_updated_at, issues)
    check_cn_index(issues)

    # 2. Verify all verified official plugins exist and publish formal GitHub Releases.
    for vid, vrepo in sorted(verified.items()):
        if vid in blocklist:
            continue
        entry = by_id.get(vid)
        if not entry:
            issues.append({
                "id": vid,
                "check": "missing_verified",
                "detail": f"官方认证插件 {vid} ({vrepo}) 未出现在 store-index.json 中",
            })
            continue
        dl_url = str(entry.get("download_url") or "")
        if not dl_url.startswith("builtin://") and not RELEASE_ASSET_RE.match(dl_url):
            issues.append({
                "id": vid,
                "check": "missing_release",
                "detail": f"官方插件未发布正式 GitHub Release，当前退化为 {dl_url}",
            })

    # 3. Real download + SHA-256 + archive integrity checks across edge, CN COS, and origin.
    summary_rows = []
    checked_plugins = 0
    cn_full_checked = False
    for entry in entries:
        pid = entry["id"]
        ver = str(entry.get("version") or "").strip()
        dl_url = str(entry.get("download_url") or "").strip()
        sha = str(entry.get("sha256") or "").strip()
        if dl_url.startswith("builtin://"):
            continue
        checked_plugins += 1
        edge_url = f"{EDGE_BASE}/archive/{pid}/{urllib.parse.quote(ver, safe='')}"
        edge_ok, edge_ms, edge_err, edge_headers = check_archive(edge_url, sha, pid, validate_manifest=True)
        origin_ok, origin_ms, origin_err, _ = check_archive(dl_url, sha, pid, validate_manifest=False)
        edge_via = edge_headers.get("x-block-store-via", edge_headers.get("X-Block-Store-Via", "-"))

        cn_col = "disabled"
        if CN_BASE:
            cn_url = f"{CN_BASE}/archive/{pid}/{urllib.parse.quote(ver, safe='')}"
            do_full = (pid == "block-solid-shell") or (not cn_full_checked and checked_plugins == len(entries))
            cn_ok, cn_ms, cn_err = check_cn_archive(cn_url, sha, pid, full_download=do_full)
            if do_full:
                cn_full_checked = True
            if not cn_ok:
                issues.append({
                    "id": pid,
                    "check": "cn_archive",
                    "detail": f"腾讯云广州 COS 下载校验失败 ({cn_url}): {cn_err}",
                })
            cn_col = f"OK ({cn_ms}ms, {'GET' if do_full else 'HEAD'})" if cn_ok else f"FAIL ({cn_err})"

        if not edge_ok:
            issues.append({
                "id": pid,
                "check": "edge_archive",
                "detail": f"自有边缘下载失败 ({edge_url}): {edge_err}",
            })
        if not origin_ok:
            issues.append({
                "id": pid,
                "check": "origin_archive",
                "detail": f"源站下载或 SHA-256 校验失败 ({dl_url}): {origin_err}",
            })

        summary_rows.append((
            pid,
            ver,
            cn_col,
            f"OK ({edge_ms}ms, {edge_via})" if edge_ok else f"FAIL ({edge_err})",
            f"OK ({origin_ms}ms)" if origin_ok else f"FAIL ({origin_err})",
        ))

    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "checked_at": checked_at,
        "total": checked_plugins,
        "ok": len(issues) == 0,
        "issues": issues,
        "run_url": RUN_URL,
    }

    report_health(payload)

    summary_lines = [
        "### Store Health Check",
        "",
        f"- Checked plugins: **{checked_plugins}**",
        f"- Issues: **{len(issues)}**",
        "",
        "| Plugin | Version | CN COS (`ap-guangzhou`) | Edge (`block.cooool.top`) | Origin |",
        "| --- | --- | --- | --- | --- |",
    ]
    for pid, ver, cn_col, edge_col, origin_col in summary_rows:
        summary_lines.append(f"| `{pid}` | `{ver}` | {cn_col} | {edge_col} | {origin_col} |")
    if issues:
        summary_lines.append("")
        summary_lines.append("#### Issues")
        for issue in issues:
            summary_lines.append(f"- **{issue['id']}** (`{issue['check']}`): {issue['detail']}")

    summary_text = "\n".join(summary_lines) + "\n"
    print(summary_text)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as sf:
            sf.write(summary_text)

    if issues:
        sys.exit(1)


if __name__ == "__main__":
    main()
