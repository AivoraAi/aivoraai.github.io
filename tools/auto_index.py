#!/usr/bin/env python3
"""
auto_index.py - Automated SERP indexing dispatcher for Aivora AI.

Submits URLs automatically after GitHub Pages builds succeed:
  1. IndexNow (https://api.indexnow.org/indexnow) -> Microsoft Bing, Yandex,
     Seznam, Naver, Yep, plus Bing-powered AI search (Copilot / ChatGPT Search).
  2. WebSub / PubSubHubbub (https://pubsubhubbub.appspot.com/) -> Google push
     hub notification for https://aivoraai.github.io/rss.xml.
  3. Optional Google Search Console API (sitemaps.submit) when
     GSC_SERVICE_ACCOUNT_JSON secret is set in GitHub Actions.
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

HOST = "aivoraai.github.io"
BASE_URL = f"https://{HOST}"
INDEXNOW_KEY = "a8f4d9c2e1b7403e9c5a2d8f1b4e6a90"
KEY_LOCATION = f"{BASE_URL}/{INDEXNOW_KEY}.txt"
SITEMAP_URL = f"{BASE_URL}/sitemap.xml"
RSS_URL = f"{BASE_URL}/rss.xml"
ROOT = Path(os.environ.get("SITE_ROOT", ".")).resolve()
UA = "AivoraAutoIndexer/1.0 (+https://aivoraai.github.io/)"


def parse_sitemap(sitemap_path: Path):
    """Return list of (loc, lastmod) tuples sorted with newest lastmod first."""
    if not sitemap_path.exists():
        raise FileNotFoundError(f"Missing sitemap: {sitemap_path}")
    tree = ET.parse(sitemap_path)
    root = tree.getroot()
    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    urls = []
    for url_el in root.findall("sm:url", ns):
        loc_el = url_el.find("sm:loc", ns)
        mod_el = url_el.find("sm:lastmod", ns)
        if loc_el is not None and loc_el.text:
            loc = loc_el.text.strip()
            lastmod = mod_el.text.strip() if (mod_el is not None and mod_el.text) else "1970-01-01"
            urls.append((loc, lastmod))
    urls.sort(key=lambda x: x[1], reverse=True)
    return urls


def git_recent_urls(max_commits: int = 4):
    """Collect canonical URLs for HTML pages modified in the last few commits."""
    urls = []
    try:
        out = subprocess.run(
            ["git", "diff", "--name-only", f"HEAD~{max_commits}..HEAD"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout
    except Exception:
        return urls

    skip = {"404.html", "thank-you.html", "sitemap.html"}
    for line in out.splitlines():
        rel = line.strip().replace("\\", "/")
        if not rel.endswith(".html") or rel in skip:
            continue
        if rel.startswith(("google", "yandex", "_")):
            continue
        full = ROOT / rel
        if not full.exists():
            continue
        if rel == "index.html":
            urls.append(f"{BASE_URL}/")
        else:
            urls.append(f"{BASE_URL}/{rel}")
    return urls


def verify_key_live(retries: int = 3, delay: int = 5) -> bool:
    """Confirm IndexNow verification file is live and HTTP 200 before posting."""
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(KEY_LOCATION, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=12) as resp:
                body = resp.read().decode("utf-8", errors="replace").strip()
                if resp.status == 200 and body == INDEXNOW_KEY:
                    print(f"[IndexNow] Key verified live at {KEY_LOCATION}")
                    return True
                print(f"[IndexNow] Key mismatch (status={resp.status}, attempt={attempt})")
        except Exception as exc:
            print(f"[IndexNow] Key check attempt {attempt} failed: {exc}")
        if attempt < retries:
            time.sleep(delay)
    return False


def submit_indexnow(url_list):
    """Submit URL list via IndexNow (Bing & Yandex) in batches up to 10,000 URLs."""
    results = []
    endpoints = [
        ("Bing IndexNow", "https://www.bing.com/indexnow"),
        ("Yandex IndexNow", "https://yandex.com/indexnow"),
    ]
    chunk_size = 9500
    for start in range(0, len(url_list), chunk_size):
        chunk = url_list[start:start + chunk_size]
        payload = json.dumps({
            "host": HOST,
            "key": INDEXNOW_KEY,
            "keyLocation": KEY_LOCATION,
            "urlList": chunk,
        }).encode("utf-8")
        for label, ep in endpoints:
            req = urllib.request.Request(
                ep,
                data=payload,
                method="POST",
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "User-Agent": UA,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    print(f"[{label}] Submitted {len(chunk)} URLs -> HTTP {resp.status}")
                    results.append((label, resp.status, len(chunk)))
            except urllib.error.HTTPError as err:
                body = err.read().decode("utf-8", errors="replace")
                print(f"[{label}] HTTP {err.code} for {len(chunk)} URLs: {body}")
                results.append((label, err.code, len(chunk)))
            except Exception as exc:
                print(f"[{label}] Error submitting {len(chunk)} URLs: {exc}")
                results.append((label, 0, len(chunk)))
    return results


def submit_websub():
    """Notify Google PubSubHubbub / WebSub hub about updated rss.xml feed."""
    data = urllib.parse.urlencode({
        "hub.mode": "publish",
        "hub.url": RSS_URL,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://pubsubhubbub.appspot.com/",
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": UA,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"[WebSub] Pinged pubsubhubbub.appspot.com for {RSS_URL} -> HTTP {resp.status}")
            return resp.status
    except urllib.error.HTTPError as err:
        print(f"[WebSub] HTTP {err.code}: {err.read().decode('utf-8', errors='replace')}")
        return err.code
    except Exception as exc:
        print(f"[WebSub] Error: {exc}")
        return 0


def submit_gsc_sitemap():
    """Submit sitemap.xml to Google Search Console API if GSC_SERVICE_ACCOUNT_JSON is configured."""
    raw_sa = os.environ.get("GSC_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw_sa:
        print("[Google Search Console] GSC_SERVICE_ACCOUNT_JSON secret not set; skipping API sitemap submit.")
        return "skipped"

    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
    except ImportError:
        print("[Google Search Console] google-auth not installed; skipping.")
        return "missing-dependency"

    info = json.loads(raw_sa)
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/webmasters"]
    )
    session = AuthorizedSession(creds)
    site_enc = urllib.parse.quote(f"{BASE_URL}/", safe="")
    feed_enc = urllib.parse.quote(SITEMAP_URL, safe="")
    endpoint = f"https://www.googleapis.com/webmasters/v3/sites/{site_enc}/sitemaps/{feed_enc}"
    resp = session.put(endpoint, timeout=20)
    print(f"[Google Search Console] Submitted {SITEMAP_URL} -> HTTP {resp.status_code}")
    return f"HTTP {resp.status_code}"


def write_summary(mode: str, url_count: int, indexnow_res, websub_status: int, gsc_status: str):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    lines = [
        "## Automated SERP Indexing Report",
        "",
        f"- **Mode:** `{mode}`",
        f"- **URLs Submitted:** `{url_count}`",
        f"- **WebSub (Google PubSubHubbub for rss.xml):** `HTTP {websub_status}`",
        f"- **Google Search Console API (`sitemaps.submit`):** `{gsc_status}`",
        "",
        "### IndexNow Results (Bing, Yandex, Seznam, Naver, Yep)",
    ]
    for name, code, count in indexnow_res:
        lines.append(f"- `{name}`: `HTTP {code}` (`{count}` URLs)")
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description="Automated SERP Indexer for Aivora AI")
    parser.add_argument("--mode", choices=["recent", "all"], default="recent")
    args = parser.parse_args()

    sitemap_entries = parse_sitemap(ROOT / "sitemap.xml")
    if args.mode == "all":
        seen = set()
        target_urls = []
        for loc, _ in sitemap_entries:
            if loc not in seen:
                seen.add(loc)
                target_urls.append(loc)
    else:
        seen = set()
        target_urls = []
        for u in [f"{BASE_URL}/", f"{BASE_URL}/blog.html"] + git_recent_urls(4) + [loc for loc, _ in sitemap_entries[:35]]:
            if u not in seen:
                seen.add(u)
                target_urls.append(u)

    print(f"[AutoIndex] Mode={args.mode} | Selected {len(target_urls)} URLs")
    if not verify_key_live():
        print("[AutoIndex] IndexNow key file is not live yet; aborting IndexNow push.")
        indexnow_res = [("IndexNow", 0, 0)]
    else:
        indexnow_res = submit_indexnow(target_urls)

    websub_status = submit_websub()
    gsc_status = submit_gsc_sitemap()
    write_summary(args.mode, len(target_urls), indexnow_res, websub_status, gsc_status)


if __name__ == "__main__":
    main()
