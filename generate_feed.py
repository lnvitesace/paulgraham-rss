"""Generate an RSS 2.0 feed of Paul Graham's essays (standard library only).

The existing feed.xml doubles as state: essays already in it keep their date
and text, so a normal daily run fetches only the index page.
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
from html.parser import HTMLParser
from http.client import HTTPResponse
from pathlib import Path
from typing import NamedTuple, cast, override
from urllib.parse import urljoin

INDEX_URL = "https://www.paulgraham.com/articles.html"
FEED_PATH = Path(__file__).with_name("feed.xml")
ATOM = "http://www.w3.org/2005/Atom"

MIN_ESSAYS = 100  # Fewer than this means the page layout changed.
DATE_SEARCH_CHARS = 350  # Later dates belong to the prose.
RECENT = timedelta(days=62)  # This month or the previous one.

BODY_START = '<font size="2" face="verdana">'
LINK_RE = re.compile(BODY_START + r'<a href="([^"]+)">(.*?)</a>', re.DOTALL)
# The site generator closes the essay's table, then opens another for the footer.
BODY_END_RE = re.compile(
    r'</td></tr></table>(?:\s|<br[^>]*>)*<table border="0" cellspacing="0" cellpadding="0" width="435">'
    + r"|<script|</body>"
)
COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
XMP_RE = re.compile(r"<xmp>(.*?)</xmp>", re.DOTALL | re.IGNORECASE)
BANNER_RE = re.compile(r"<table[^>]*>\s*<tr><td bgcolor=#ff9922>.*?</table>", re.DOTALL)
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")  # Illegal in XML.
MONTH_YEAR = (
    r"(?:January|February|March|April|May|June|July|August"
    r"|September|October|November|December)\s+\d{4}\b"
)
DATE_RE = re.compile(rf"\b({MONTH_YEAR})(?:[\s,;(]*rev(?:ised|\.)?\s+{MONTH_YEAR}\)?)?")
BREAKS_RE = re.compile(r"(?:\s*<br>){3,}")
LEADING_BREAKS_RE = re.compile(r"^(?:\s|<br>|<p>|</p>)+")

KEPT_TAGS = {"a", "b", "blockquote", "br", "center", "div", "i", "img", "li", "ol", "p", "pre", "s", "small", "sup", "table", "td", "tr", "tt", "u", "ul"}
VOID_TAGS = {"br", "img"}
MIN_IMAGE_SIZE = 20  # Smaller images are bullets and spacers.


class Essay(NamedTuple):
    url: str
    title: str
    published: datetime
    content: str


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


class Cleaner(HTMLParser):
    """Keep an essay's text, links and images; drop the site's styling."""

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url: str = base_url
        self.parts: list[str] = []
        self.open_tags: list[str] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in KEPT_TAGS:
            return
        values = {name: value for name, value in attrs if value}
        if tag == "img" and is_decoration(values):
            return
        kept = {name: values[name] for name in ("name", "alt") if name in values}
        for name in ("href", "src"):
            if name in values:
                # In-page links (footnotes) must stay relative to work in a reader.
                link = values[name].strip()
                kept[name] = link if link.startswith("#") else urljoin(self.base_url, link)
        attributes = "".join(f' {name}="{html.escape(value)}"' for name, value in kept.items())
        self.parts.append(f"<{tag}{attributes}>")
        if tag not in VOID_TAGS:
            self.open_tags.append(tag)

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag in self.open_tags:
            while (closed := self.open_tags.pop()) != tag:
                self.parts.append(f"</{closed}>")
            self.parts.append(f"</{tag}>")

    @override
    def handle_data(self, data: str) -> None:
        self.parts.append(html.escape(data, quote=False))

    def result(self) -> str:
        self.close()
        while self.open_tags:
            self.parts.append(f"</{self.open_tags.pop()}>")
        return "".join(self.parts)


def is_decoration(image: dict[str, str]) -> bool:
    sizes = (image.get("width", ""), image.get("height", ""))
    return any(size.isdigit() and int(size) <= MIN_IMAGE_SIZE for size in sizes)


def parse_index(page: str) -> dict[str, str]:
    """Return {url: title} in page order, newest first."""
    titles: dict[str, str] = {}
    for link in LINK_RE.finditer(page):
        # Drop the query: it holds a changing timestamp, which would break GUIDs.
        url = urljoin(INDEX_URL, html.unescape(link[1])).split("?")[0]
        titles[url] = " ".join(html.unescape(link[2]).split())
    if len(titles) < MIN_ESSAYS:
        raise RuntimeError(f"found only {len(titles)} essays; did the page layout change?")
    return titles


def parse_essay(url: str, page: str) -> tuple[datetime | None, str]:
    """Return the stated month, if any, and the essay as clean HTML."""
    page = CONTROL_RE.sub("", page).replace("\r\n", "\n")
    if url.endswith(".txt"):
        return None, f"<pre>{html.escape(page, quote=False)}</pre>"

    _, _, body = COMMENT_RE.sub("", page).partition(BODY_START)
    body = BODY_END_RE.split(body, maxsplit=1)[0]
    body = BANNER_RE.sub("", body)
    body = XMP_RE.sub(lambda xmp: f"<pre>{html.escape(xmp[1])}</pre>", body)
    cleaner = Cleaner(url)
    cleaner.feed(body)
    content = cleaner.result()

    stated = None
    if match := DATE_RE.search(content[:DATE_SEARCH_CHARS]):
        stated = month_start(match[1])
        # The feed has its own date field.
        content = content[: match.start()] + content[match.end() :]
    content = BREAKS_RE.sub("<br><br>", content)
    return stated, LEADING_BREAKS_RE.sub("", content).rstrip()


def load_feed(path: Path) -> dict[str, Essay]:
    if not path.exists():
        return {}
    essays = (
        Essay(
            url=item.findtext("guid", ""),
            title=item.findtext("title", ""),
            published=parsedate_to_datetime(item.findtext("pubDate", "")),
            content=item.findtext("description", ""),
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
        stated, content = parse_essay(url, page)
        published = stated or UNDATED.get(url.rsplit("/", 1)[-1], now)
        if known and now - published < RECENT:
            published = now  # Just released, so the time we found it beats the 1st.
        # The offset keeps list order among essays with the same date.
        published -= timedelta(seconds=position)
        essays.append(Essay(url, title, published, content))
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
        add(item, "description", essay.content)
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
