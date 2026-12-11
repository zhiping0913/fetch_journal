#!/usr/bin/env python3
"""Fetch a Cambridge Core journal issue/continuous volume with headless Chrome."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, unquote, urlparse, urlsplit, urlunsplit


DEFAULT_CHROME_CANDIDATES = (
    Path("/opt/google/chrome/chrome"),
    Path("/usr/bin/google-chrome"),
    Path("/usr/bin/chromium"),
)


EXTRACT_ISSUE_SCRIPT = r"""
() => {
  const cleanText = (value) => String(value == null ? '' : value)
    .replace(/\s+/g, ' ')
    .replace(/\s+([,.;:])/g, '$1')
    .trim();

  const documentTitle = cleanText(document.title);
  const journalTitle = cleanText(
    document.querySelector('meta[name="citation_journal_title"]')?.content
    || document.querySelector('h1')?.textContent
  );
  const headingTexts = [...document.querySelectorAll('h1, h2, h3, h4')]
    .map(node => cleanText(node.textContent))
    .filter(Boolean);
  const volumeTitle = cleanText(document.querySelector('.issue.overview .number')?.textContent)
    || headingTexts.filter(value => /^Volume\b/i.test(value))
      .sort((left, right) => right.length - left.length)[0] || '';
  const seen = new Set();
  const articles = [];

  for (const card of document.querySelectorAll('div.representation.overview.search')) {
    const titleLink = card.querySelector('li.title h3 a.part-link, li.title a.part-link');
    const title = cleanText(titleLink?.textContent);
    if (!title || !titleLink) continue;

    const linkUrl = new URL(titleLink.getAttribute('href') || '', location.href);
    linkUrl.search = '';
    linkUrl.hash = '';
    const link = linkUrl.href;

    const doiNode = card.querySelector('[data-doi^="10."]');
    const doi = cleanText(doiNode?.getAttribute('data-doi'));
    const key = (doi || link || title).toLowerCase();
    if (seen.has(key)) continue;

    const authorNode = card.querySelector('li.author');
    const abstractNode = card.querySelector(
      'div.abstract[data-abstract-type="normal"], div.abstract'
    );
    const openAccessNode = card.querySelector('li.status.open-access');

    seen.add(key);
    articles.push({
      title,
      authors: cleanText(authorNode?.textContent),
      doi,
      link,
      abstract: cleanText(abstractNode?.textContent),
      access: openAccessNode ? 'Open access' : null
    });
  }

  return {
    documentTitle,
    journalTitle,
    volumeTitle,
    finalUrl: location.href,
    nextPageUrl: document.querySelector('[data-test-id="paginationSearchResult"] a[aria-label="Next page"]')?.href || null,
    articles
  };
}
"""


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch a Cambridge Core journal issue or continuous volume using headless Chrome."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--url",
        help="Cambridge issue/volume URL, or a TXT file containing one URL per line.",
    )
    source.add_argument(
        "--url-file", type=Path,
        help="TXT file containing one issue/volume URL per line.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Single URL: JSON file path. URL file: output directory (default: current directory).",
    )
    parser.add_argument(
        "--timeout",
        type=positive_int,
        default=90,
        help="Navigation/selector timeout in seconds. Default: 90.",
    )
    parser.add_argument(
        "--wait",
        type=positive_int,
        default=3,
        help="Extra wait after article cards appear, in seconds. Default: 3.",
    )
    parser.add_argument(
        "--chrome",
        type=Path,
        help="Chrome/Chromium executable. Default: auto-detect.",
    )
    return parser.parse_args()


def journal_slug_from_url(url: str) -> str:
    path = unquote(urlparse(url).path)
    match = re.search(r"/core/journals/([^/]+)/(?:issue|volume)/", path, re.I)
    if not match:
        raise ValueError(
            "URL must match /core/journals/<journal-name>/(issue|volume)/<id>"
        )
    return match.group(1)


def find_chrome(explicit: Path | None) -> Path:
    if explicit:
        if not explicit.is_file():
            raise FileNotFoundError(f"Chrome executable does not exist: {explicit}")
        return explicit
    for candidate in DEFAULT_CHROME_CANDIDATES:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("Could not find Google Chrome or Chromium")


def clean_filename_component(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", value)
    return re.sub(r"\s+", " ", value).strip()


def first_page_url(url: str) -> str:
    """Remove pageNum while preserving other query parameters."""
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key.lower() != "pagenum"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def validated_next_page(current_url: str, next_url: str) -> str:
    """Accept only an advancing page number on the same issue and host."""
    current, following = urlsplit(current_url), urlsplit(next_url)
    if (current.scheme.lower(), current.netloc.lower(), current.path.rstrip("/")) != (
        following.scheme.lower(), following.netloc.lower(), following.path.rstrip("/")
    ):
        raise RuntimeError(f"Unexpected pagination URL: {next_url}")
    current_values = [v for k, v in parse_qsl(current.query) if k.lower() == "pagenum"]
    next_values = [v for k, v in parse_qsl(following.query) if k.lower() == "pagenum"]
    if len(current_values) > 1 or len(next_values) != 1:
        raise RuntimeError(f"Invalid pagination URL: {next_url}")
    try:
        current_num = int(current_values[0]) if current_values else 1
        next_num = int(next_values[0])
    except ValueError as exc:
        raise RuntimeError(f"Invalid pagination URL: {next_url}") from exc
    if next_num != current_num + 1:
        raise RuntimeError(f"Pagination did not advance by one page: {next_url}")
    return next_url


async def fetch_issue(
    url: str,
    *,
    chrome: Path,
    timeout_seconds: int,
    wait_seconds: int,
) -> dict[str, Any]:
    try:
        from playwright.async_api import async_playwright
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Missing Playwright; install with python -m pip install -r requirements.txt"
        ) from exc

    all_articles: list[dict[str, Any]] = []
    seen: set[str] = set()
    first_extracted: dict[str, Any] | None = None
    next_url: str | None = first_page_url(url)
    visited: set[str] = set()
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            executable_path=str(chrome),
            headless=True,
            args=["--disable-gpu", "--no-sandbox"],
        )
        page = await browser.new_page()
        try:
            while next_url:
                if next_url in visited:
                    raise RuntimeError(f"Repeated pagination URL: {next_url}")
                visited.add(next_url)
                response = await page.goto(
                    next_url,
                    wait_until="domcontentloaded",
                    timeout=timeout_seconds * 1000,
                )
                if response and response.status >= 400:
                    raise RuntimeError(f"Cambridge returned HTTP {response.status} for {next_url}")
                await page.wait_for_selector(
                    "div.representation.overview.search", timeout=timeout_seconds * 1000,
                )
                await page.wait_for_timeout(wait_seconds * 1000)
                extracted = await page.evaluate(EXTRACT_ISSUE_SCRIPT)
                if not extracted["articles"]:
                    raise RuntimeError(f"No article cards found for {next_url}; the page may be blocked")
                if first_extracted is None:
                    first_extracted = extracted
                else:
                    first_path = urlsplit(first_extracted["finalUrl"])
                    current_path = urlsplit(extracted["finalUrl"])
                    if (first_path.netloc.lower(), first_path.path.rstrip("/")) != (
                        current_path.netloc.lower(), current_path.path.rstrip("/")
                    ):
                        raise RuntimeError(f"Pagination redirected to another issue: {extracted['finalUrl']}")
                for article in extracted["articles"]:
                    key = (article.get("doi") or article.get("link") or article.get("title") or "").strip().lower()
                    if key and key not in seen:
                        seen.add(key)
                        all_articles.append(article)
                print(f"Fetched page {len(visited)}: {len(extracted['articles'])} articles", file=sys.stderr)
                candidate = extracted.get("nextPageUrl")
                next_url = validated_next_page(extracted["finalUrl"], candidate) if candidate else None
        finally:
            await browser.close()

    if first_extracted is None:
        raise RuntimeError("No pages fetched")
    journal_slug = journal_slug_from_url(first_extracted["finalUrl"])
    return {
        "journal-title": first_extracted["journalTitle"] or journal_slug.replace("-", " ").title(),
        "document-title": first_extracted["documentTitle"],
        "volume-title": first_extracted["volumeTitle"],
        "url": first_extracted["finalUrl"],
        "article": all_articles,
    }


def volume_issue_filename(data: dict[str, Any], requested_url: str) -> str:
    """Name an issue <volume>-<issue>.json; continuous volumes use <volume>.json."""
    text = " ".join(str(data.get(key) or "") for key in ("volume-title", "document-title"))
    volume = re.search(r"\bvolume\s+(\d+[A-Za-z]?)\b", text, re.I)
    issue = re.search(r"\bissue\s+(\d+[A-Za-z]?)\b", text, re.I)
    if not volume:
        raise ValueError("Could not determine volume number from Cambridge page")
    if issue:
        return f"{volume.group(1)}-{issue.group(1)}.json"
    page_url = data.get("url") or requested_url
    if re.search(r"/volume/", urlparse(page_url).path, re.I):
        return f"{volume.group(1)}.json"
    raise ValueError("Could not determine issue number from Cambridge issue page")


def output_path(data: dict[str, Any], requested_url: str, explicit: Path | None) -> Path:
    if explicit:
        return explicit
    return Path(volume_issue_filename(data, requested_url))


def read_urls(args: argparse.Namespace) -> tuple[list[str], bool]:
    """Read a URL file, or preserve the original single-URL mode."""
    path = args.url_file
    if path is None and args.url and not args.url.lower().startswith(("http://", "https://")):
        path = Path(args.url)
    if path is None:
        return [args.url], False
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    urls = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    if not urls:
        raise ValueError(f"URL file is empty: {path}")
    return urls, True


def canonical_issue_url(url: str) -> str:
    """Identify the same issue irrespective of page, fragment or URL casing."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("http", "https") or host not in ("cambridge.org", "www.cambridge.org"):
        raise ValueError(f"Not a Cambridge URL: {url}")
    journal_slug_from_url(url)
    path = unquote(parts.path).rstrip("/")
    return "https://www.cambridge.org" + path.casefold()


def existing_issue_urls(output_dir: Path) -> set[str]:
    """Inspect JSON in the output directory immediately before each fetch."""
    known: set[str] = set()
    if not output_dir.exists():
        return known
    if not output_dir.is_dir():
        raise NotADirectoryError(f"Output directory is not a directory: {output_dir}")
    for path in output_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("url"), str):
                known.add(canonical_issue_url(data["url"]))
        except (OSError, UnicodeError, ValueError) as exc:
            print(f"Warning: cannot index {path}: {exc}", file=sys.stderr)
    return known


async def main() -> int:
    args = parse_args()
    try:
        urls, batch = read_urls(args)
        chrome = None
        if batch and args.output and args.output.exists() and not args.output.is_dir():
            raise ValueError("For a URL file, --output must be a directory")
    except Exception as exc:
        print(f"cambridge.py: {exc}", file=sys.stderr)
        return 1

    succeeded = 0
    failed = 0
    skipped = 0
    for index, url in enumerate(urls, 1):
        try:
            journal_slug_from_url(url)
            output_dir = (args.output or Path(".")) if batch else (args.output.parent if args.output else Path("."))
            if canonical_issue_url(url) in existing_issue_urls(output_dir):
                skipped += 1
                print(f"Skipping already fetched: {url}", file=sys.stderr)
                continue
            if chrome is None:
                chrome = find_chrome(args.chrome)
            if batch:
                print(f"[{index}/{len(urls)}] {url}", file=sys.stderr)
            data = await fetch_issue(
                url, chrome=chrome, timeout_seconds=args.timeout, wait_seconds=args.wait,
            )
            if batch:
                target = (args.output or Path(".")) / volume_issue_filename(data, url)
            else:
                target = output_path(data, url, args.output)
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(data, ensure_ascii=False, indent=4) + "\n"
            if batch:
                # Exclusive creation prevents duplicate URLs or concurrent runs
                # from silently overwriting previously fetched issue data.
                with target.open("x", encoding="utf-8") as handle:
                    handle.write(payload)
            else:
                target.write_text(payload, encoding="utf-8")
            succeeded += 1
            print(f"Wrote {target}", file=sys.stderr)
            print(f"Article count: {len(data['article'])}", file=sys.stderr)
        except Exception as exc:
            failed += 1
            print(f"cambridge.py: {url}: {exc}", file=sys.stderr)

    if batch:
        print(f"Completed: {succeeded} succeeded, {skipped} skipped, {failed} failed", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
