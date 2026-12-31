"""Generate an RSS 2.0 feed of Paul Graham's essays (standard library only).

The existing feed.xml doubles as state: essays already in it keep their date
and excerpt, so a normal daily run fetches only the index page.
"""

import html
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from http.client import HTTPResponse
from pathlib import Path
from typing import NamedTuple, cast
from urllib.parse import urljoin

INDEX_URL = "https://www.paulgraham.com/articles.html"
FEED_PATH = Path(__file__).with_name("feed.xml")
ATOM = "http://www.w3.org/2005/Atom"

MIN_ESSAYS = 100  # Fewer than this means the page layout changed.
EXCERPT_CHARS = 400
DATE_SEARCH_CHARS = 350  # Later dates belong to the prose.
RECENT = timedelta(days=62)  # This month or the previous one.

BODY_START = '<font size="2" face="verdana">'
LINK_RE = re.compile(BODY_START + r'<a href="([^"]+)">(.*?)</a>', re.DOTALL)
MONTH_YEAR = (
    r"(?:January|February|March|April|May|June|July|August"
    r"|September|October|November|December)\s+\d{4}\b"
)
DATE_RE = re.compile(rf"\b{MONTH_YEAR}")
REVISED_RE = re.compile(rf"^[\s,;(]*rev(?:ised|\.)?\s+{MONTH_YEAR}\)?")


class Essay(NamedTuple):
    url: str
    title: str
    published: datetime
    excerpt: str


def month_start(month_year: str) -> datetime:
    """Parse e.g. "July 2023". Midday keeps the month right in every time zone."""
    return datetime.strptime(month_year, "%B %Y").replace(hour=12, tzinfo=UTC)


# Approximate dates for old entries that don't state a month and year.
UNDATED = {
    "fix.html": month_start("May 2002"),
    "noop.html": month_start("February 2002"),
    "acl1.txt": month_start("November 1995"),
    "acl2.txt": month_start("November 1995"),
    "progbot.html": month_start("January 1993"),
}


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "essay-rss-generator/1.0"})
    # The standard library stubs type urlopen's result as Any.
    with cast(HTTPResponse, urllib.request.urlopen(request, timeout=30)) as response:
        return response.read()


def fetch(url: str) -> str:
    for delay in (1, 2):
        try:
            data = download(url)
            break
        except OSError:
            time.sleep(delay)
    else:
        data = download(url)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:  # Some of the pages are Windows-1252.
        return data.decode("cp1252", "replace")


def try_fetch(url: str) -> str | None:
    try:
        return fetch(url)
    except OSError as error:
        print(f"warning: skipped {url}: {error}", file=sys.stderr)
        return None


def to_text(markup: str) -> str:
    markup = re.sub(r"<!--.*?-->|<(script|style)\b.*?</\1>", "", markup, flags=re.DOTALL | re.IGNORECASE)
    markup = re.sub(r"<(?:br|p|/?t[drh]|/?table|/?div|li)\b[^>]*>", " ", markup, flags=re.IGNORECASE)
    text = html.unescape(re.sub(r"<[^>]+>", "", markup))
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", text)  # Illegal in XML.
    return " ".join(text.split())


def parse_index(page: str) -> dict[str, str]:
    """Return {url: title} in page order, newest first."""
    titles: dict[str, str] = {}
    for link in LINK_RE.finditer(page):
        # Drop the query: it holds a changing timestamp, which would break GUIDs.
        url = urljoin(INDEX_URL, html.unescape(link[1])).split("?")[0]
        titles[url] = to_text(link[2])
    if len(titles) < MIN_ESSAYS:
        raise RuntimeError(f"found only {len(titles)} essays; did the page layout change?")
    return titles


def parse_essay(page: str) -> tuple[datetime | None, str]:
    """Return the stated month, if any, and an excerpt."""
    _, _, body = page.partition(BODY_START)
    text = to_text(body)
    stated = None
    if match := DATE_RE.search(text[:DATE_SEARCH_CHARS]):
        stated = month_start(match[0])
        text = REVISED_RE.sub("", text[match.end() :]).strip()
    if len(text) > EXCERPT_CHARS:
        text = text[:EXCERPT_CHARS].rsplit(" ", 1)[0] + "…"
    return stated, text


def load_feed(path: Path) -> dict[str, Essay]:
    if not path.exists():
        return {}
    essays = (
        Essay(
            url=item.findtext("guid", ""),
            title=item.findtext("title", ""),
            published=parsedate_to_datetime(item.findtext("pubDate", "")),
            excerpt=html.unescape(item.findtext("description", "")),
        )
        for item in ET.parse(path).iter("item")
    )
    return {essay.url: essay for essay in essays}


def update_essays(titles: dict[str, str], known: dict[str, Essay], now: datetime) -> list[Essay]:
    """Reuse known essays and fetch the rest. Failed fetches are retried next run."""
    new_urls = [url for url in titles if url not in known]
    with ThreadPoolExecutor(max_workers=4) as pool:
        pages = dict(zip(new_urls, pool.map(try_fetch, new_urls)))

    essays: list[Essay] = []
    for position, (url, title) in enumerate(titles.items()):
        if url in known:
            essays.append(known[url]._replace(title=title))
            continue
        page = pages[url]
        if page is None:
            continue
        stated, excerpt = parse_essay(page)
        published = stated or UNDATED.get(url.rsplit("/", 1)[-1], now)
        if known and now - published < RECENT:
            published = now  # Just released, so the time we found it beats the 1st.
        # The offset keeps list order among essays with the same date.
        published -= timedelta(seconds=position)
        essays.append(Essay(url, title, published, excerpt))
        print(f"new: {title}")
    return essays


def add(parent: ET.Element, tag: str, text: str | None = None, **attributes: str) -> None:
    ET.SubElement(parent, tag, attributes).text = text


def build_feed(essays: list[Essay], feed_url: str, now: datetime) -> str:
    ET.register_namespace("atom", ATOM)
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    add(channel, "title", "Paul Graham: Essays")
    add(channel, "link", INDEX_URL)
    add(channel, "description", "Essays by Paul Graham (unofficial feed)")
    add(channel, "language", "en")
    add(channel, "lastBuildDate", format_datetime(now, usegmt=True))
    add(channel, "ttl", "720")
    if feed_url:
        add(channel, f"{{{ATOM}}}link", href=feed_url, rel="self", type="application/rss+xml")
    for essay in essays:
        item = ET.SubElement(channel, "item")
        add(item, "title", essay.title)
        add(item, "link", essay.url)
        add(item, "guid", essay.url, isPermaLink="true")
        add(item, "pubDate", format_datetime(essay.published, usegmt=True))
        # Readers treat descriptions as HTML, so escape the plain text once more.
        add(item, "description", html.escape(essay.excerpt, quote=False))
    ET.indent(rss)
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{ET.tostring(rss, encoding="unicode")}\n'


def without_build_date(feed: str) -> str:
    return re.sub(r"<lastBuildDate>.*?</lastBuildDate>", "", feed)


def main() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    titles = parse_index(fetch(INDEX_URL))
    essays = update_essays(titles, load_feed(FEED_PATH), now)
    feed = build_feed(essays, os.environ.get("FEED_URL", ""), now)

    old = FEED_PATH.read_text(encoding="utf-8") if FEED_PATH.exists() else ""
    if without_build_date(old) == without_build_date(feed):
        print("No changes.")
        return
    _ = FEED_PATH.write_text(feed, encoding="utf-8")
    print(f"Wrote {len(essays)} essays to {FEED_PATH.name}")


if __name__ == "__main__":
    main()
