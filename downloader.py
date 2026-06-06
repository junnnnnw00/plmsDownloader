#!/usr/bin/env python3
"""
POSTECH LMS VOD Downloader
Downloads MP4 video and MP3 audio from POSTECH LMS lecture pages.

Authentication uses Playwright to execute the SSO JavaScript (ECDH + SEED encryption).
After login, cookies are handed off to yt-dlp / ffmpeg for the actual download.

Usage:
    python downloader.py [url] [-o output_dir]
    python downloader.py https://plms.postech.ac.kr/mod/vod/viewer.php?id=222982
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

load_dotenv()

BASE_URL = "https://plms.postech.ac.kr"
SSO_ENTRY = f"{BASE_URL}/passni/sso/spLogin.php"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


# ---------------------------------------------------------------------------
# Auth – SSO via Playwright headless browser
# ---------------------------------------------------------------------------

def login_and_get_cookies() -> list[dict]:
    """
    Drive the POSTECH SSO login (ECDH + SEED encrypted) via headless Chromium.
    Returns a list of cookie dicts that can be used with requests / yt-dlp.
    """
    username = os.environ.get("POSTECH_ID", "")
    password = os.environ.get("POSTECH_PW", "")
    if not username or not password:
        sys.exit("ERROR: POSTECH_ID / POSTECH_PW not set in .env")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        # Korean locale so the Korean login div is visible
        ctx = browser.new_context(
            user_agent=HEADERS["User-Agent"],
            locale="ko-KR",
        )
        page = ctx.new_page()

        print("[+] Opening SSO login page …")
        page.goto(SSO_ENTRY, wait_until="networkidle", timeout=30_000)

        # Fill only visible inputs (page has both KOR/ENG divs; only one is shown)
        page.locator("input[name='login_id']:visible").fill(username)
        page.locator("input[name='login_pwd']:visible").fill(password)

        print("[+] Submitting credentials …")
        page.locator("input[type='button']:visible").click()

        # Wait for redirect back to LMS (or error page)
        page.wait_for_timeout(8_000)

        current = page.url
        print(f"    Post-login URL: {current}")

        if "sso.postech.ac.kr" in current:
            body = page.inner_text("body")
            sys.exit(f"ERROR: Still on SSO page – check credentials.\n{body[:300]}")

        cookies = ctx.cookies()
        browser.close()

    print(f"[+] Got {len(cookies)} cookies after login")
    return cookies


# ---------------------------------------------------------------------------
# Cookie helpers
# ---------------------------------------------------------------------------

def cookies_to_requests_session(cookies: list[dict]) -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    for c in cookies:
        s.cookies.set(c["name"], c["value"], domain=c.get("domain", ""))
    return s


def cookies_to_netscape_file(cookies: list[dict]) -> str:
    fd, path = tempfile.mkstemp(suffix=".txt")
    with os.fdopen(fd, "w") as f:
        f.write("# Netscape HTTP Cookie File\n")
        for c in cookies:
            domain = c.get("domain", "")
            secure = "TRUE" if c.get("secure") else "FALSE"
            expiry = str(int(c.get("expires", 0) or 0))
            name = c["name"]
            value = c["value"]
            path_val = c.get("path", "/")
            f.write(
                f"{domain}\tTRUE\t{path_val}\t{secure}\t{expiry}\t{name}\t{value}\n"
            )
    return path


def cookies_to_header(cookies: list[dict]) -> str:
    return "; ".join(f"{c['name']}={c['value']}" for c in cookies)


# ---------------------------------------------------------------------------
# Video source extraction
# ---------------------------------------------------------------------------

def _abs(url: str, base: str) -> str:
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http"):
        return url
    return urljoin(base, url)


def extract_sources(session: requests.Session, page_url: str,
                    _depth: int = 0, html: str = None) -> list[tuple[str, str]]:
    """Return list of (kind, url) tuples for every candidate video source."""
    if _depth > 2:
        return []

    if html is None:
        try:
            resp = session.get(page_url, timeout=20)
            html = resp.text
        except Exception as exc:
            print(f"    [!] Could not fetch {page_url}: {exc}")
            return []

    soup = BeautifulSoup(html, "html.parser")
    sources: list[tuple[str, str]] = []

    # <video src> / <source src>
    for tag in soup.find_all(["video", "source"]):
        src = tag.get("src") or tag.get("data-src")
        if src:
            sources.append(("tag", _abs(src, page_url)))

    # Scan all HTML tags for custom attributes like data-setup-lazy
    for tag in soup.find_all(True):
        for attr, val in tag.attrs.items():
            if not isinstance(val, str):
                continue

            # Check if it has data-setup-lazy or looks like JSON with video sources
            if attr == "data-setup-lazy" or ("sources" in val and (".mp4" in val or ".m3u8" in val)):
                try:
                    # Clean escaped slashes (e.g. \/ to /) if present
                    val_clean = val.replace("\\/", "/")
                    data = json.loads(val_clean)
                    if isinstance(data, dict):
                        # check if it's like {"sources": {"src": "...", ...}} or {"sources": [{"src": "..."}]}
                        srcs = data.get("sources")
                        if isinstance(srcs, dict) and "src" in srcs:
                            sources.append(("lazy_setup", _abs(srcs["src"], page_url)))
                        elif isinstance(srcs, list):
                            for s in srcs:
                                if isinstance(s, dict) and "src" in s:
                                    sources.append(("lazy_setup", _abs(s["src"], page_url)))
                        elif isinstance(data, dict) and "src" in data:
                            sources.append(("lazy_setup", _abs(data["src"], page_url)))
                except Exception:
                    # fallback regex search for urls in the attribute value
                    for m in re.finditer(r'https?(?:\:|\\:)(?:\\/\\/|\/\/)[^\s"\'\}]+', val):
                        url = m.group(0).replace("\\/", "/").replace("\\:", ":")
                        sources.append(("attr_regex_url", _abs(url, page_url)))

            # If it's a direct url in a custom attribute
            elif any(ext in val for ext in (".mp4", ".m3u8", ".webm")):
                if val.startswith("http") or val.startswith("//") or val.startswith("/"):
                    sources.append(("attr_val", _abs(val, page_url)))

    for script in soup.find_all("script"):
        text = script.string or ""

        for m in re.finditer(r'["\'`]([^"\'`]*\.mp4[^"\'`"\'`]{0,200})["\' `]', text):
            sources.append(("js_mp4", _abs(m.group(1), page_url)))

        for m in re.finditer(r'["\'`]([^"\'`]*\.m3u8[^"\'`"\'`]{0,200})["\' `]', text):
            sources.append(("js_m3u8", _abs(m.group(1), page_url)))

        for m in re.finditer(
            r'(?:file|src|source|url|streamUrl|videoUrl|mediaUrl|hlsUrl)\s*[=:]\s*["\'`]([^"\'`]+)["\'`]',
            text, re.IGNORECASE,
        ):
            val = m.group(1)
            if any(x in val for x in (".mp4", ".m3u8", ".webm", ".mov", "stream")):
                sources.append(("js_var", _abs(val, page_url)))

        # JSON blobs
        for m in re.finditer(r'\{[^<]{10,3000}\}', text):
            try:
                data = json.loads(m.group(0))
                for key in ("file", "src", "url", "source", "hlsUrl", "mp4Url"):
                    if key in data and isinstance(data[key], str) and data[key]:
                        sources.append(("js_json", _abs(data[key], page_url)))
            except (json.JSONDecodeError, TypeError):
                pass

    # <iframe> – recurse
    for iframe in soup.find_all("iframe"):
        iframe_src = iframe.get("src")
        if iframe_src:
            iframe_url = _abs(iframe_src, page_url)
            sources.append(("iframe", iframe_url))
            sources.extend(extract_sources(session, iframe_url, _depth + 1))

    return sources


# ---------------------------------------------------------------------------
# Download helpers
# ---------------------------------------------------------------------------

def find_python_3_10_plus() -> str | None:
    if sys.version_info >= (3, 10):
        return sys.executable

    paths = [
        "/Users/junwoo/anaconda3/bin/python",
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
    ]
    for name in ["python3", "python", "python3.13", "python3.12", "python3.11", "python3.10"]:
        p = shutil.which(name)
        if p and p not in paths:
            paths.append(p)

    for p in paths:
        if os.path.exists(p):
            try:
                res = subprocess.run(
                    [p, "-c", "import sys; print(sys.version_info >= (3, 10))"],
                    capture_output=True,
                    text=True,
                    timeout=2
                )
                if res.returncode == 0 and res.stdout.strip() == "True":
                    return p
            except Exception:
                pass
    return None


def run_ytdlp(url: str, tmpl: str, cookie_file: str,
              referer: str | None = None) -> bool:
    ytdlp_path = shutil.which("yt-dlp")
    if ytdlp_path:
        is_python_script = False
        try:
            with open(ytdlp_path, "rb") as f:
                first_line = f.readline()
                if first_line.startswith(b"#!") and b"python" in first_line:
                    is_python_script = True
        except Exception:
            pass

        if is_python_script:
            py_bin = find_python_3_10_plus()
            if py_bin:
                cmd = [py_bin, ytdlp_path]
            else:
                print("    [!] Warning: Could not find Python 3.10+ interpreter to run yt-dlp script.")
                cmd = [sys.executable, ytdlp_path]
        else:
            cmd = [ytdlp_path]
    else:
        cmd = ["yt-dlp"]

    cmd += [
        "--cookies", cookie_file,
        "-o", tmpl,
        "--no-playlist",
        "--retries", "3",
        "--fixup", "warn",  # only warn on post-processing errors (like HLS audio header missing sample rate) instead of failing
    ]
    if referer:
        cmd += ["--referer", referer]
    cmd.append(url)

    print(f"    Running yt-dlp command: {' '.join(cmd)}")
    return subprocess.run(cmd).returncode == 0


def run_ffmpeg_download(url: str, out: Path,
                        cookie_header: str, referer: str | None = None) -> bool:
    headers = f"Cookie: {cookie_header}"
    if referer:
        headers += f"\r\nReferer: {referer}"
    cmd = [
        "ffmpeg", "-y",
        "-probesize", "20M",
        "-analyzeduration", "20M",
        "-headers", headers,
        "-i", url,
        "-c:v", "copy",
        "-c:a", "aac",  # decode and re-encode audio to aac to set correct container metadata (sample rate, channels) for HLS
        str(out),
    ]
    return subprocess.run(cmd).returncode == 0


def extract_mp3(video: Path, mp3: Path) -> bool:
    cmd = [
        "ffmpeg", "-y",
        "-probesize", "20M",
        "-analyzeduration", "20M",
        "-i", str(video),
        "-vn",
        "-acodec", "libmp3lame",
        "-ab", "192k",
        "-ar", "44100",
        str(mp3),
    ]
    return subprocess.run(cmd).returncode == 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def clean_filename(filename: str) -> str:
    # Replace illegal characters
    filename = filename.replace("/", "-").replace(":", " -")
    # Strip any other character that is not alphanumeric, space, dot, hyphen, underscore, bracket
    filename = re.sub(r'[^\w\s\.\-\[\]\(\)]', '', filename)
    # Replace multiple spaces with a single space
    filename = re.sub(r'\s+', ' ', filename)
    return filename.strip()


def parse_lecture_number(text: str) -> float | None:
    # remove bracketed text like [4/20 Lecture Video]
    text_clean = re.sub(r'\[[^\]]*\]', '', text)
    # remove parenthesis
    text_clean = re.sub(r'\([^\)]*\)', '', text_clean)
    # Find numbers in the remaining text
    match = re.search(r'\b(\d+(?:\.\d+)?)\b', text_clean)
    if match:
        return float(match.group(1))
    return None


def extract_course_vod_links(session: requests.Session, course_url: str) -> list[tuple[str, str]]:
    try:
        resp = session.get(course_url, timeout=20)
    except Exception as exc:
        print(f"    [!] Could not fetch course page {course_url}: {exc}")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    vod_links = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/mod/vod/view.php" in href or "/mod/vod/viewer.php" in href:
            text = a.get_text().strip()
            span = a.find("span", class_="instancename")
            if span:
                text = span.get_text().strip()
                if text.startswith("VOD"):
                    text = text[3:].strip()
                if text.endswith("동영상"):
                    text = text[:-3].strip()
            
            # Normalize to viewer.php link
            viewer_href = href.replace("/mod/vod/view.php", "/mod/vod/viewer.php")
            vod_links.append((viewer_href, text))

    seen = set()
    unique_links = []
    for href, text in vod_links:
        if href not in seen:
            seen.add(href)
            unique_links.append((href, text))

    return unique_links


def download(viewer_url: str, output_dir: str = "downloads", cookies: list[dict] = None, audio_only: bool = False, initial_title: str = None) -> None:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    params = parse_qs(urlparse(viewer_url).query)
    vid_id = params.get("id", ["unknown"])[0]

    # 1. Login via headless browser (handles SSO JS crypto) if not provided
    if not cookies:
        cookies = login_and_get_cookies()

    session = cookies_to_requests_session(cookies)
    cookie_file = cookies_to_netscape_file(cookies)
    cookie_header = cookies_to_header(cookies)

    # 2. Fetch page once to extract title and sources
    try:
        resp = session.get(viewer_url, timeout=20)
        page_html = resp.text
    except Exception as exc:
        print(f"    [!] Could not fetch viewer page: {exc}")
        return

    soup = BeautifulSoup(page_html, "html.parser")

    # Extract title from viewer page if not provided
    title = initial_title
    if not title:
        title_tag = soup.find("title")
        if title_tag:
            title_str = title_tag.get_text().strip()
            parts = title_str.split(" : ")
            if len(parts) >= 2:
                title = " : ".join(parts[1:]).strip()
            else:
                title = title_str
        else:
            title = "unknown"

    # Clean title for filename
    safe_title = clean_filename(title)
    if not safe_title or safe_title.lower() == "unknown":
        safe_title = f"lecture_{vid_id}"

    print(f"    VOD Title: {title}")
    print(f"    Target Filename: {safe_title}")

    # Parse sources
    sources = extract_sources(session, viewer_url, html=page_html)
    unique_sources = list(dict.fromkeys(url for _, url in sources))
    print(f"    Found {len(unique_sources)} candidate source(s)")

    tmpl = str(out / f"{safe_title}.%(ext)s")
    mp4_path = out / f"{safe_title}.mp4"
    mp3_path = out / f"{safe_title}.mp3"

    def _find_downloaded() -> Path | None:
        for ext in (".mp4", ".mkv", ".webm", ".ts"):
            p = out / f"{safe_title}{ext}"
            if p.exists():
                return p
        return None

    downloaded: Path | None = None

    # 3a. Try yt-dlp on the viewer page directly
    print("\n[+] Trying yt-dlp on the viewer page …")
    if run_ytdlp(viewer_url, tmpl, cookie_file, referer=BASE_URL):
        downloaded = _find_downloaded()
        if downloaded:
            print(f"[+] Downloaded: {downloaded}")

    # 3b. Try each extracted source URL
    if not downloaded:
        for url in unique_sources:
            print(f"\n[+] Trying source: {url[:100]}")

            if run_ytdlp(url, tmpl, cookie_file, referer=viewer_url):
                downloaded = _find_downloaded()
                if downloaded:
                    print(f"[+] Downloaded: {downloaded}")
                    break

            if not downloaded and (".m3u8" in url or "stream" in url.lower()):
                if run_ffmpeg_download(url, mp4_path, cookie_header, viewer_url):
                    downloaded = mp4_path
                    print(f"[+] Downloaded via ffmpeg: {downloaded}")
                    break

    if not downloaded:
        print("\n[!] Could not download video automatically.")
        print("    Candidate sources found:")
        for kind, url in sources:
            print(f"      [{kind}] {url}")
        print("\n    Tip: open DevTools → Network in your browser and filter by 'm3u8' or 'mp4'")
        Path(cookie_file).unlink(missing_ok=True)
        return

    # 4. Normalise extension to .mp4
    if downloaded.suffix != ".mp4":
        downloaded.rename(mp4_path)
        downloaded = mp4_path

    # 5. Extract MP3
    print("\n[+] Extracting MP3 audio …")
    mp3_success = extract_mp3(downloaded, mp3_path)
    if mp3_success:
        print(f"[+] MP3 saved: {mp3_path}")
    else:
        print("[!] MP3 extraction failed (possibly no audio track in video)")

    Path(cookie_file).unlink(missing_ok=True)

    if audio_only and mp3_success:
        downloaded.unlink(missing_ok=True)
        print(f"\nDone.\n  Audio : {mp3_path}")
    elif audio_only and not mp3_success:
        print(f"\nDone (No audio track found, kept video).\n  Video : {downloaded}")
    else:
        print(f"\nDone.\n  Video : {downloaded}\n  Audio : {mp3_path if mp3_success else 'None'}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse
    print(f"[+] Running downloader.py under Python {sys.version.split()[0]} ({sys.executable})")

    parser = argparse.ArgumentParser(
        description="POSTECH LMS VOD Downloader – saves MP4 + MP3",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  python downloader.py "https://plms.postech.ac.kr/mod/vod/viewer.php?id=222982"
  python downloader.py "https://plms.postech.ac.kr/mod/vod/viewer.php?id=222982" "https://plms.postech.ac.kr/mod/vod/viewer.php?id=222983"
  python downloader.py "https://plms.postech.ac.kr/mod/vod/viewer.php?id=222982" -a -o my_lectures
""",
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="VOD viewer URL(s) or Course URL(s) to download",
    )
    parser.add_argument(
        "-o", "--output",
        default="downloads",
        help="Output directory (default: downloads/)",
    )
    parser.add_argument(
        "-a", "--audio-only",
        action="store_true",
        help="Download only audio (MP3) and delete the temporary video file",
    )
    parser.add_argument(
        "-r", "--range",
        default=None,
        help="Range of lecture numbers to download from a course page (e.g. 8-19)",
    )
    parser.add_argument(
        "--exclude",
        default="5minutes,5minute,summary,presentation",
        help="Comma-separated keywords to exclude from VOD titles (case-insensitive)",
    )
    args = parser.parse_args()

    # Default URL if none provided
    urls = args.urls
    if not urls:
        urls = ["https://plms.postech.ac.kr/mod/vod/viewer.php?id=222982"]

    # 1. Login once and get cookies for reuse
    try:
        cookies = login_and_get_cookies()
    except Exception as e:
        sys.exit(f"ERROR: Login failed: {e}")

    session = cookies_to_requests_session(cookies)

    # 2. Process URLs (resolving course pages to VOD links)
    resolved_urls = []
    for url in urls:
        if "/course/view.php" in url:
            print(f"[+] Scanning course page for VOD links: {url}")
            course_vods = extract_course_vod_links(session, url)
            print(f"    Found {len(course_vods)} VOD(s) on course page")

            exclude_keywords = [k.strip().lower() for k in args.exclude.split(",") if k.strip()]

            filtered_count = 0
            for href, text in course_vods:
                # 1. Exclude filter
                if any(kw in text.lower() for kw in exclude_keywords):
                    print(f"    [-] Excluded (matches keyword): {text}")
                    continue

                # 2. Range filter
                if args.range:
                    lec_num = parse_lecture_number(text)
                    if lec_num is not None:
                        try:
                            start, end = map(float, args.range.split("-"))
                            if not (start <= lec_num <= end):
                                print(f"    [-] Excluded (out of range {args.range}): {text} (Parsed Lec {lec_num})")
                                continue
                        except Exception:
                            pass
                    else:
                        print(f"    [-] Excluded (no lecture number found, but range is specified): {text}")
                        continue

                resolved_urls.append((href, text))
                filtered_count += 1
            print(f"    {filtered_count} VODs matched the filters.")
        else:
            resolved_urls.append((url, None))

    # Deduplicate resolved URLs while preserving order
    seen = set()
    unique_resolved_urls = []
    for href, text in resolved_urls:
        if href not in seen:
            seen.add(href)
            unique_resolved_urls.append((href, text))

    print(f"[+] Queue: {len(unique_resolved_urls)} VOD(s) to download")

    # 3. Download each VOD using the same cookies
    for i, (url, initial_title) in enumerate(unique_resolved_urls, 1):
        print(f"\n==================================================")
        print(f"[+] [{i}/{len(unique_resolved_urls)}] Processing URL: {url}")
        if initial_title:
            print(f"    Expected Title: {initial_title}")
        print(f"==================================================")
        try:
            download(url, args.output, cookies=cookies, audio_only=args.audio_only, initial_title=initial_title)
        except Exception as e:
            print(f"\n[!] ERROR: Failed to download {url}: {e}")

    print("\n[+] All tasks finished.")
