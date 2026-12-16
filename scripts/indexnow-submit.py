#!/usr/bin/env python3
"""Submit verifieddocuments.shop URLs to IndexNow (Bing/Yandex).

IndexNow key: the key value lives ONLY in the public verification file
at the site root (see KEY_FILE below) — this script reads it from there,
it is not hard-coded here. The key file must be live at
https://verifieddocuments.shop/<key>.txt before submitting, otherwise IndexNow
rejects the submission (key not verified).

Why this script does NOT use plain urllib:
  api.indexnow.org drops urllib's requests from this VM — the default
  "Python-urllib/3.x" User-Agent gets "Remote end closed connection
  without response", and even a browser-style User-Agent only works
  intermittently (one batch succeeds, the next is dropped). The
  `requests` library (urllib3) works reliably for every batch, and
  plain `curl` also works. So: try `requests` first, fall back to
  urllib (browser UA + retries), then to `curl` as a last resort.
  Verified 2026-11-25: requests -> HTTP 200 for all batches.

Usage:
  python3 scripts/indexnow-submit.py            # submit all sitemap URLs
  python3 scripts/indexnow-submit.py --dry-run  # print what would be sent
  python3 scripts/indexnow-submit.py --check    # check the key file is live
"""
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOST = "verifieddocuments.shop"
KEY_FILE = "5a3f7f5b843dfd258e06ae2e94431188b3099c490552b94bba0d4a481a8f6420.txt"
ENDPOINT = "https://api.indexnow.org/indexnow"
BATCH_SIZE = 100
# Browser-style User-Agent: api.indexnow.org drops urllib's default UA.
USER_AGENT = "Mozilla/5.0 (compatible; verifieddocuments.shop IndexNow submitter)"
TIMEOUT = 30
MAX_RETRIES = 3
RETRY_BACKOFF = (2, 5)  # seconds before retry 1 and 2

try:
    import requests
except ImportError:  # pragma: no cover - requests is installed on this VM
    requests = None


def load_key():
    return (ROOT / KEY_FILE).read_text(encoding="utf-8").strip()


def load_urls():
    tree = ET.parse(ROOT / "sitemap.xml")
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    return [loc.text.strip() for loc in tree.getroot().findall("s:url/s:loc", ns)]


def check_key_live(key):
    headers = {"User-Agent": USER_AGENT}
    for scheme_host in (f"https://{HOST}", "https://www.verifieddocuments.shop"):
        url = f"{scheme_host}/{KEY_FILE}"
        try:
            if requests is not None:
                resp = requests.get(url, headers=headers, timeout=TIMEOUT)
                print(f"{url}: HTTP {resp.status_code}, body matches key: {resp.text.strip() == key}")
            else:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                    body = resp.read().decode("utf-8").strip()
                    print(f"{url}: HTTP {resp.status}, body matches key: {body == key}")
        except Exception as e:
            print(f"{url}: NOT reachable: {e}")


def _post_with_requests(batch, key):
    resp = requests.post(
        ENDPOINT,
        json={"host": HOST, "key": key, "urlList": batch},
        headers={"User-Agent": USER_AGENT},
        timeout=TIMEOUT,
    )
    return resp.status_code


def _post_with_urllib(batch, key):
    """urllib fallback: browser UA + retries on connection drops."""
    payload = {"host": HOST, "key": key, "urlList": batch}
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(
            ENDPOINT,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            # Real HTTP response (e.g. 400/403/429) — retrying won't help.
            print(f"  -> HTTP {e.code} {e.reason}: {e.read().decode('utf-8', 'replace')[:300]}")
            return e.code
        except Exception as e:
            last_error = e
            if attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF[attempt - 1]
                print(f"  -> urllib attempt {attempt} failed ({type(e).__name__}: {e}); retrying in {wait}s")
                time.sleep(wait)
    raise last_error


def _post_with_curl(batch, key):
    """curl fallback: plain curl reliably returns HTTP 200 from this VM."""
    payload = json.dumps({"host": HOST, "key": key, "urlList": batch})
    result = subprocess.run(
        ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
         "-X", "POST", "-H", "Content-Type: application/json",
         "-H", f"User-Agent: {USER_AGENT}",
         "-d", payload, ENDPOINT],
        capture_output=True, text=True, timeout=TIMEOUT,
    )
    if result.returncode != 0:
        raise RuntimeError(f"curl failed: {result.stderr.strip()}")
    return int(result.stdout.strip())


def _post_batch(batch, key):
    """POST one batch via requests, urllib, then curl. Returns HTTP status."""
    methods = []
    if requests is not None:
        methods.append(("requests", _post_with_requests))
    methods.append(("urllib", _post_with_urllib))
    methods.append(("curl", _post_with_curl))
    last_error = None
    for name, method in methods:
        try:
            status = method(batch, key)
            if status == 200:
                return status, name
            print(f"  -> {name} returned HTTP {status}, trying next method")
        except Exception as e:
            last_error = e
            print(f"  -> {name} failed ({type(e).__name__}: {e}), trying next method")
    raise last_error if last_error is not None else RuntimeError("all methods failed")


def submit(urls, key, dry_run=False):
    failed = 0
    for i in range(0, len(urls), BATCH_SIZE):
        batch = urls[i:i + BATCH_SIZE]
        print(f"Batch {i // BATCH_SIZE + 1}: {len(batch)} URLs")
        if dry_run:
            print(json.dumps({"host": HOST, "key": key, "urlList": batch})[:200] + "...")
            continue
        try:
            status, method = _post_batch(batch, key)
            print(f"  -> HTTP {status} via {method}")
            if status != 200:
                failed += 1
        except Exception as e:
            print(f"  -> failed with all methods: {type(e).__name__}: {e}")
            failed += 1
    return failed


if __name__ == "__main__":
    key = load_key()
    urls = load_urls()
    print(f"Key file: {KEY_FILE} ({len(key)} chars)")
    print(f"Sitemap URLs: {len(urls)}")
    if "--check" in sys.argv:
        check_key_live(key)
    else:
        failed = submit(urls, key, dry_run="--dry-run" in sys.argv)
        if failed:
            print(f"FAILED: {failed} batch(es) did not return HTTP 200")
            sys.exit(1)
        print("OK: all batches returned HTTP 200")
