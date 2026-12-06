#!/usr/bin/env python3
"""Refreshes src/data/projects.generated.json from the curated whitelist.

Reads src/data/projects.json (a list of owner/name repositories), fetches each
repository's metadata and its README's first non-badge image, and writes a
stable JSON file keyed by owner/name. Requires python3 and curl; set
GITHUB_TOKEN to raise the GitHub API rate limit. Astro builds offline from the
generated file, so no GitHub token is needed at deploy time.

Image hosts are limited to the hosts allowed by the CSP in public/_headers;
keep ALLOWED_IMAGE_HOSTS in sync with that img-src list. If a repository's
metadata or image cannot be fetched, its previous entry is kept, so a
transient failure never blanks the page.
"""

import base64
import html
import json
import os
import posixpath
import re
import subprocess
import sys
import urllib.parse

API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WHITELIST = os.environ.get("PROJECTS_WHITELIST", os.path.join(ROOT, "src/data/projects.json"))
OUTPUT = os.environ.get("PROJECTS_OUTPUT", os.path.join(ROOT, "src/data/projects.generated.json"))

TOKEN = os.environ.get("GITHUB_TOKEN", "")
USER_AGENT = "adrienbrage-projects-refresher"
MAX_CANDIDATES = 8
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MIN_IMAGE_EDGE = 32

# Must mirror the img-src hosts in public/_headers.
ALLOWED_IMAGE_HOSTS = {"github.com", "adrienbrault.github.io"}
ALLOWED_IMAGE_SUFFIX = ".githubusercontent.com"

REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
URL_PATTERN = re.compile(r"^https?://", re.I)
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CODE_FENCE = re.compile(r"```.*?```", re.S)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
INLINE_CODE = re.compile(r"`[^`\n]+`")
IMAGE = re.compile(
    r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)"
    r"|<img\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)[\"']",
    re.I,
)
BADGE_HOST = re.compile(
    r"shields\.io|badgen\.net|badge\.fury\.io|badges\.gitter\.im|api\.codacy\.com"
    r"|codecov\.io|coveralls\.io|travis-ci\.(?:org|com)|circleci\.com"
    r"|semaphoreci\.com|sonarcloud\.io|deps\.rs|data\.jsdelivr\.com"
    r"|codeclimate\.com|snyk\.io/badge|bundlephobia\.com|packagephobia\.com"
    r"|libraries\.io|goreportcard\.com|opencollective\.com|liberapay\.com"
    r"|buymeacoffee\.com|ko-fi\.com|paypal\.com"
    r"|github\.com/[^/]+/[^/]+/(?:actions/)?workflows/[^/]+/badge",
    re.I,
)
BADGE_WORD = re.compile(r"(?:^|[/_.-])badges?(?:[/_.-]|$)", re.I)


class HttpError(RuntimeError):
    def __init__(self, status, url):
        super().__init__(f"HTTP {status} for {url}")
        self.status = status


def curl(url, headers=(), extra=()):
    """Fetches URL and returns (status code, body). Raises on transport errors."""
    command = ["curl", "-sS", "-L", "--max-time", "30", "--retry", "2"]
    command += ["--retry-delay", "1", "-w", "\n%{http_code}"]
    for header in headers:
        command += ["-H", header]
    command += list(extra)
    command.append(url)
    result = subprocess.run(command, capture_output=True)
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"curl failed ({result.returncode}) for {url}: {message}")
    body, _, status = result.stdout.rpartition(b"\n")
    return int(status or 0), body


def api_headers(accept="application/vnd.github+json"):
    headers = [
        f"User-Agent: {USER_AGENT}",
        f"Accept: {accept}",
        "X-GitHub-Api-Version: 2022-11-28",
    ]
    if TOKEN:
        headers.append(f"Authorization: Bearer {TOKEN}")
    return headers


def host_allowed(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return host in ALLOWED_IMAGE_HOSTS or host.endswith(ALLOWED_IMAGE_SUFFIX)


def is_badge(src):
    low = src.lower()
    if low.startswith(("data:", "javascript:")):
        return True
    path = low.split("?", 1)[0].split("#", 1)[0]
    if BADGE_HOST.search(low):
        return True
    if path.endswith(".svg") and BADGE_WORD.search(path.rsplit("/", 1)[-1]):
        return True
    return False


def resolve(src, repo, ref, base_dir=""):
    src = html.unescape(src.strip())
    if src.startswith("//"):
        src = "https:" + src
    if src.startswith("http://"):
        src = "https://" + src[len("http://"):]
    blob = re.match(r"https?://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$", src)
    if blob:
        return f"{RAW}/{blob.group(1)}/{blob.group(2)}/{blob.group(3)}/{blob.group(4)}"
    if src.startswith("https://"):
        return src
    if src.startswith("/"):
        path = src.lstrip("/")
    else:
        path = posixpath.normpath(posixpath.join(base_dir, src))
        # A path that climbs above the repository root is not fetchable.
        path = re.sub(r"^(?:\.\./)+", "", path)
    quoted = urllib.parse.quote(path, safe="/%:@!$&()*+,;=-._~")
    return f"{RAW}/{repo}/{ref}/{quoted}"


def image_candidates(text, repo, ref, base_dir=""):
    text = CODE_FENCE.sub("", text)
    text = HTML_COMMENT.sub("", text)
    text = INLINE_CODE.sub("", text)
    for match in IMAGE.finditer(text):
        src = match.group(1) or match.group(2)
        if not src or is_badge(src):
            continue
        yield resolve(src, repo, ref, base_dir)


def parse_size(data):
    """Returns (width, height) from an image header, or None."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return (
            int.from_bytes(data[16:20], "big"),
            int.from_bytes(data[20:24], "big"),
        )
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return (
            int.from_bytes(data[6:8], "little"),
            int.from_bytes(data[8:10], "little"),
        )
    if data[:2] == b"\xff\xd8":
        offset = 2
        while offset + 9 < len(data):
            if data[offset] != 0xFF:
                offset += 1
                continue
            marker = data[offset + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                offset += 2
                continue
            if marker == 0xDA:
                break
            length = int.from_bytes(data[offset + 2:offset + 4], "big")
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return (
                    int.from_bytes(data[offset + 7:offset + 9], "big"),
                    int.from_bytes(data[offset + 5:offset + 7], "big"),
                )
            offset += 2 + length
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X":
            return (
                int.from_bytes(data[24:27], "little") + 1,
                int.from_bytes(data[27:30], "little") + 1,
            )
        if chunk == b"VP8 ":
            return (
                int.from_bytes(data[26:28], "little") & 0x3FFF,
                int.from_bytes(data[28:30], "little") & 0x3FFF,
            )
        if chunk == b"VP8L" and len(data) >= 25:
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    head = data[:4096].decode("utf-8", "replace")
    tag = re.search(r"<svg\b[^>]*>", head, re.I | re.S)
    if tag:
        tag = tag.group(0)
        viewbox = re.search(r"\bviewBox\s*=\s*[\"']([^\"']+)", tag, re.I)
        if viewbox:
            numbers = re.findall(r"-?\d+(?:\.\d+)?", viewbox.group(1))
            if len(numbers) == 4 and float(numbers[2]) and float(numbers[3]):
                return float(numbers[2]), float(numbers[3])
        width = re.search(r"\bwidth\s*=\s*[\"']\s*([\d.]+)", tag, re.I)
        height = re.search(r"\bheight\s*=\s*[\"']\s*([\d.]+)", tag, re.I)
        if width and height:
            return float(width.group(1)), float(height.group(1))
    return None


def probe(url):
    try:
        status, data = curl(
            url,
            headers=[f"User-Agent: {USER_AGENT}"],
            extra=("-r", "0-262143", "--max-filesize", str(MAX_IMAGE_BYTES)),
        )
    except RuntimeError as error:
        print(f"  image probe failed: {error}", file=sys.stderr)
        return None
    if status not in (200, 206):
        print(f"  image probe failed: HTTP {status}", file=sys.stderr)
        return None
    return parse_size(data)


def fetch_repo(repo):
    status, body = curl(f"{API}/repos/{repo}", api_headers())
    if status != 200:
        raise HttpError(status, f"{API}/repos/{repo}")
    return json.loads(body)


def fetch_head(repo):
    """Returns the default branch's tip SHA, or None for an empty repository."""
    url = f"{API}/repos/{repo}/commits/HEAD"
    status, body = curl(url, api_headers("application/vnd.github.sha"))
    if status == 409:
        return None
    if status != 200:
        raise HttpError(status, url)
    return body.decode("ascii").strip()


def fetch_readme(repo, ref):
    url = f"{API}/repos/{repo}/readme?ref={ref}"
    status, body = curl(url, api_headers())
    if status == 404:
        return None
    if status != 200:
        raise HttpError(status, url)
    return json.loads(body)


def clean_text(value):
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", " ", value).strip()
    return text or None


def first_image(repo):
    # Relative images are pinned to the commit the README was read at: a HEAD
    # URL breaks as soon as the repository renames or deletes the file, while
    # the generated data is only refreshed weekly.
    sha = fetch_head(repo)
    readme = fetch_readme(repo, sha) if sha else None
    if not readme:
        print(f"{repo}: no README", file=sys.stderr)
        return None
    text = base64.b64decode(readme["content"]).decode("utf-8", "replace")
    base_dir = posixpath.dirname(readme.get("path") or "")
    for index, src in enumerate(image_candidates(text, repo, sha, base_dir)):
        if index >= MAX_CANDIDATES:
            break
        if not host_allowed(src):
            host = urllib.parse.urlparse(src).hostname
            print(f"{repo}: skipping image on disallowed host {host}", file=sys.stderr)
            continue
        size = probe(src)
        if size and min(size) >= MIN_IMAGE_EDGE:
            return src, size
    return None


def load_whitelist(path):
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list) or not data:
        raise ValueError("whitelist must be a non-empty JSON array")
    entries, seen = [], set()
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("each whitelist entry must be an object")
        repo = item.get("repo")
        if not isinstance(repo, str) or not REPO_PATTERN.match(repo):
            raise ValueError(f"invalid repo: {repo!r}")
        if repo in seen:
            raise ValueError(f"duplicate repo: {repo}")
        seen.add(repo)
        for key in ("title", "blurb", "image", "url"):
            if key in item and not isinstance(item[key], str):
                raise ValueError(f"{repo}: {key} must be a string")
        if "url" in item and not URL_PATTERN.match(item["url"]):
            raise ValueError(f"{repo}: url must start with http:// or https://")
        entries.append(item)
    return entries


def load_previous(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    projects = data.get("projects") if isinstance(data, dict) else None
    return projects if isinstance(projects, dict) else {}


def carry_image(result, previous):
    if previous.get("image"):
        result["image"] = previous["image"]
        for key in ("imageWidth", "imageHeight"):
            if key in previous:
                result[key] = previous[key]


def entry_for(entry, previous):
    repo = entry["repo"]
    info = fetch_repo(repo)
    full_name = info.get("full_name") or repo
    if not isinstance(full_name, str) or not REPO_PATTERN.match(full_name):
        full_name = repo
    if full_name != repo:
        print(
            f"{repo}: now resolves to {full_name}; update the whitelist key when convenient",
            file=sys.stderr,
        )

    pushed = info.get("pushed_at") or ""
    html_url = info.get("html_url") or ""
    result = {
        "description": clean_text(info.get("description")),
        "stars": int(info.get("stargazers_count") or 0),
        "language": info.get("language"),
        "pushedAt": pushed[:10] if DATE_PATTERN.match(pushed[:10]) else None,
        "htmlUrl": html_url
        if html_url.startswith("https://github.com/")
        else f"https://github.com/{full_name}",
        "homepage": clean_text(info.get("homepage")),
    }

    image, size = None, None
    override = entry.get("image")
    if override:
        if override.lower().startswith("http://"):
            override = "https://" + override[len("http://"):]
        if host_allowed(override):
            image = override
            size = probe(image)
        else:
            host = urllib.parse.urlparse(override).hostname
            print(
                f"{repo}: image override on disallowed host {host}; using README image",
                file=sys.stderr,
            )

    if image is None:
        try:
            found = first_image(full_name)
        except (HttpError, RuntimeError) as error:
            print(
                f"{repo}: README/image unavailable ({error}); keeping previous image",
                file=sys.stderr,
            )
            carry_image(result, previous)
            return result
        if found:
            image, size = found

    if image:
        result["image"] = image
        if size:
            result["imageWidth"], result["imageHeight"] = (
                int(round(size[0])),
                int(round(size[1])),
            )
    elif not override:
        # The README was scanned successfully and no usable image remains;
        # drop a stale previous image instead of pinning it forever.
        print(f"{repo}: no usable image", file=sys.stderr)
    return result


def write_output(path, projects):
    payload = {"projects": {repo: projects[repo] for repo in sorted(projects)}}
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path = os.path.abspath(path)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)


def main():
    try:
        entries = load_whitelist(WHITELIST)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        sys.exit(f"cannot read whitelist {WHITELIST}: {error}")

    previous = load_previous(OUTPUT)
    results = {}
    for entry in entries:
        repo = entry["repo"]
        prior = previous.get(repo)
        prior = prior if isinstance(prior, dict) else {}
        try:
            results[repo] = entry_for(entry, prior)
        except HttpError as error:
            if error.status == 403:
                sys.exit(f"{repo}: {error} (rate limited); leaving output untouched")
            print(f"{repo}: {error}; keeping previous entry", file=sys.stderr)
            if prior:
                results[repo] = prior
        except (RuntimeError, ValueError, KeyError, json.JSONDecodeError) as error:
            print(f"{repo}: {error}; keeping previous entry", file=sys.stderr)
            if prior:
                results[repo] = prior
        else:
            print(f"{repo}: {results[repo].get('image') or 'no image'}")

    if not results:
        sys.exit("no project metadata could be fetched; leaving output untouched")

    write_output(OUTPUT, results)
    print(f"wrote {len(results)} projects to {os.path.relpath(os.path.abspath(OUTPUT), ROOT)}")


if __name__ == "__main__":
    main()
