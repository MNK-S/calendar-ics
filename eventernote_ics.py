#!/usr/bin/env python3
"""Build an iCalendar (.ics) feed from Eventernote actor pages.

Data source: https://www.eventernote.com/actors/<id>/events
  - sorted by date descending, 20 entries per page
  - each entry: date, title, venue, optional 開場/開演/終演, performers

Configuration files:
  - targets.json:   watched actors/groups (name + Eventernote numeric ID)
  - groups.json:    group -> member/character mappings and parent->subunit hierarchy
  - timezones.json: overseas venue/city/state/country -> IANA timezone rules

Usage:
  python eventernote_ics.py                  # normal run
  python eventernote_ics.py --no-details     # skip official-link fetching
  python eventernote_ics.py --validate-only  # validate JSON configs and exit
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BASE = "https://www.eventernote.com"
JST = ZoneInfo("Asia/Tokyo")
BJT = ZoneInfo("Asia/Shanghai")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 eventernote-ics/2.0"
)

CALENDAR_NAME = "推し活"
CALENDAR_DESC = "Eventernote 艺人日程（自动生成）"
DEFAULT_DURATION = timedelta(hours=2)
DEFAULT_KEEP_DAYS = 7
DEFAULT_MAX_PAGES = 10
REQUEST_DELAY = 0.8  # seconds between HTTP requests
EMPTY_LINKS_TTL_DAYS = 3
RETRYABLE_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})

ROOT = Path(__file__).resolve().parent
FEED_PATH = ROOT / "feed.ics"
LINKS_CACHE_PATH = ROOT / "links_cache.json"
GROUPS_PATH = ROOT / "groups.json"
TIMEZONES_PATH = ROOT / "timezones.json"
PLACES_CACHE_PATH = ROOT / "places_cache.json"
ACTORS_CACHE_PATH = ROOT / "actors_cache.json"
TARGETS_PATH = ROOT / "targets.json"

logger = logging.getLogger("eventernote_ics")


class ConfigError(ValueError):
    """Raised when a user-maintained JSON configuration file is missing or invalid."""


class LayoutChangedError(RuntimeError):
    """Raised when an Eventernote page no longer matches expected HTML structure."""


def _warn_ci(message: str) -> None:
    logger.warning("%s", message)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::{message}", file=sys.stderr)


# ---------------------------------------------------------------- time model

@dataclass(frozen=True, order=True)
class ClockTime:
    """Wall-clock time supporting Japanese late-night notation (00:00..35:59)."""

    hour: int
    minute: int

    def __post_init__(self) -> None:
        if not (0 <= self.hour <= 35 and 0 <= self.minute <= 59):
            raise ValueError(f"invalid clock time: {self.hour:02d}:{self.minute:02d}")

    @classmethod
    def from_any(cls, value: ClockTime | dtime | str | None) -> ClockTime | None:
        if value is None or isinstance(value, cls):
            return value
        if isinstance(value, dtime):
            return cls(value.hour, value.minute)
        if isinstance(value, str):
            match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", value)
            if not match:
                raise ValueError(f"invalid clock string: {value!r}")
            return cls(int(match.group(1)), int(match.group(2)))
        raise TypeError(f"unsupported clock value: {type(value).__name__}")

    def format_hhmm(self) -> str:
        return f"{self.hour:02d}:{self.minute:02d}"

    def to_datetime(self, day: date, tzinfo: ZoneInfo) -> datetime:
        extra_days, normalized_hour = divmod(self.hour, 24)
        return datetime.combine(
            day + timedelta(days=extra_days),
            dtime(normalized_hour, self.minute),
            tzinfo=tzinfo,
        )


@dataclass
class Event:
    id: str
    title: str
    day: date
    url: str
    venue: str = ""
    open_time: ClockTime | dtime | None = None
    start_time: ClockTime | dtime | None = None
    end_time: ClockTime | dtime | None = None
    place_id: str = ""
    tz_name: str = "Asia/Tokyo"
    tz_note: str = ""
    performers: list[str] = field(default_factory=list)
    official_links: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.open_time = ClockTime.from_any(self.open_time)
        self.start_time = ClockTime.from_any(self.start_time)
        self.end_time = ClockTime.from_any(self.end_time)

    def to_cache_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "day": self.day.isoformat(),
            "url": self.url,
            "venue": self.venue,
            "open_time": self.open_time.format_hhmm() if isinstance(self.open_time, ClockTime) else None,
            "start_time": self.start_time.format_hhmm() if isinstance(self.start_time, ClockTime) else None,
            "end_time": self.end_time.format_hhmm() if isinstance(self.end_time, ClockTime) else None,
            "place_id": self.place_id,
            "performers": list(self.performers),
        }

    @classmethod
    def from_cache_dict(cls, raw: dict[str, Any]) -> Event:
        return cls(
            id=str(raw["id"]),
            title=str(raw["title"]),
            day=date.fromisoformat(str(raw["day"])),
            url=str(raw["url"]),
            venue=str(raw.get("venue", "")),
            open_time=ClockTime.from_any(raw.get("open_time")),
            start_time=ClockTime.from_any(raw.get("start_time")),
            end_time=ClockTime.from_any(raw.get("end_time")),
            place_id=str(raw.get("place_id", "")),
            performers=[str(p) for p in raw.get("performers", [])],
        )


# ---------------------------------------------------------------- minimal HTML DOM

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img",
    "input", "link", "meta", "param", "source", "track", "wbr",
})
_IGNORED_TEXT_TAGS = frozenset({"script", "style"})
_AUTO_CLOSE_PARENTS: dict[str, frozenset[str]] = {
    "li": frozenset({"li"}),
    "p": frozenset({"p"}),
    "td": frozenset({"td", "th"}),
    "th": frozenset({"td", "th"}),
    "tr": frozenset({"tr", "td", "th"}),
}


class HTMLNode:
    """Lightweight HTML element node built from Python's stdlib html.parser."""

    __slots__ = ("tag", "attrs", "children", "_class_set")

    def __init__(self, tag: str, attrs: dict[str, str] | None = None) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list[HTMLNode | str] = []
        self._class_set: frozenset[str] | None = None

    def attr(self, name: str, default: str = "") -> str:
        return self.attrs.get(name, default)

    def classes(self) -> frozenset[str]:
        if self._class_set is None:
            raw = self.attrs.get("class", "")
            self._class_set = frozenset(raw.split()) if raw else frozenset()
        return self._class_set

    def has_class(self, cls: str) -> bool:
        return cls in self.classes()

    def elements(self, tag: str | None = None) -> list[HTMLNode]:
        if tag is None:
            return [c for c in self.children if isinstance(c, HTMLNode)]
        return [c for c in self.children if isinstance(c, HTMLNode) and c.tag == tag]

    def iter_elements(self) -> list[HTMLNode]:
        out: list[HTMLNode] = []
        stack: list[HTMLNode] = [self]
        while stack:
            node = stack.pop()
            out.append(node)
            for child in reversed(node.children):
                if isinstance(child, HTMLNode):
                    stack.append(child)
        return out

    def find_all(self, predicate: Callable[[HTMLNode], bool]) -> list[HTMLNode]:
        return [node for node in self.iter_elements() if predicate(node)]

    def find(self, predicate: Callable[[HTMLNode], bool]) -> HTMLNode | None:
        stack: list[HTMLNode] = [self]
        while stack:
            node = stack.pop()
            if predicate(node):
                return node
            for child in reversed(node.children):
                if isinstance(child, HTMLNode):
                    stack.append(child)
        return None

    def text_content(self) -> str:
        if self.tag in _IGNORED_TEXT_TAGS:
            return ""
        parts: list[str] = []
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            else:
                parts.append(child.text_content())
        return "".join(parts)


class _DOMBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = HTMLNode("document")
        self._stack: list[HTMLNode] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        close_targets = _AUTO_CLOSE_PARENTS.get(tag)
        if close_targets:
            while len(self._stack) > 1 and self._stack[-1].tag in close_targets:
                self._stack.pop()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        node = HTMLNode(tag, attr_map)
        self._stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        self._stack[-1].children.append(HTMLNode(tag, attr_map))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == tag:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if data:
            self._stack[-1].children.append(data)


def parse_html(page: str) -> HTMLNode:
    builder = _DOMBuilder()
    builder.feed(page)
    builder.close()
    return builder.root


def _norm_text(node: HTMLNode) -> str:
    return " ".join(node.text_content().split())


# ---------------------------------------------------------------- HTTP

class HttpClient:
    """Rate-limited HTTP client with selective retries for transient failures."""

    def __init__(self, *, delay: float = REQUEST_DELAY, timeout: int = 30, retries: int = 3) -> None:
        self.delay = delay
        self.timeout = timeout
        self.retries = retries
        self._last_request_at: float | None = None
        self._ssl_ctx: ssl.SSLContext | None = None

    def _context(self) -> ssl.SSLContext:
        if self._ssl_ctx is None:
            if os.environ.get("EVENTERNOTE_INSECURE") == "1":
                # Local debugging only (TLS-intercepting sandbox). Never set this in CI.
                self._ssl_ctx = ssl._create_unverified_context()
            else:
                self._ssl_ctx = ssl.create_default_context()
        return self._ssl_ctx

    def _throttle(self) -> None:
        if self._last_request_at is not None and self.delay > 0:
            elapsed = time.monotonic() - self._last_request_at
            if elapsed < self.delay:
                time.sleep(self.delay - elapsed)
        self._last_request_at = time.monotonic()

    @staticmethod
    def _retry_wait(exc: Exception, attempt: int) -> float:
        if isinstance(exc, urllib.error.HTTPError):
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if retry_after and retry_after.strip().isdigit():
                return min(float(retry_after.strip()), 60.0)
        return float(2 * attempt)

    def get(self, url: str) -> str:
        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            self._throttle()
            try:
                req = urllib.request.Request(
                    url,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept-Language": "ja,en;q=0.8",
                        "Accept": "text/html,application/xhtml+xml",
                    },
                )
                with urllib.request.urlopen(req, timeout=self.timeout, context=self._context()) as resp:
                    raw = resp.read()
                    charset = resp.headers.get_content_charset() or "utf-8"
                    return raw.decode(charset, errors="replace")
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code not in RETRYABLE_HTTP_STATUS or attempt >= self.retries:
                    break
                time.sleep(self._retry_wait(exc, attempt))
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt >= self.retries:
                    break
                time.sleep(self._retry_wait(exc, attempt))
        raise RuntimeError(f"GET failed: {url}: {last_error}")


_default_client = HttpClient()


def http_get(url: str) -> str:
    return _default_client.get(url)


# ---------------------------------------------------------------- parsing

_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_EVENT_ID_RE = re.compile(r"/events/(\d+)")
_PLACE_ID_RE = re.compile(r"/places/(\d+)")
_JP_POSTAL_RE = re.compile(r"〒\s*\d{3}-\d{4}")
_TIME_RE = {key: re.compile(key + r"\s*(\d{1,2}):(\d{2})") for key in ("開場", "開演", "終演")}


def _parse_clock(text: str, key: str) -> ClockTime | None:
    match = _TIME_RE[key].search(text)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 35 or minute > 59:
        return None
    return ClockTime(hour, minute)


def parse_actor_page(page: str, *, strict_layout: bool = False) -> list[Event]:
    tree = parse_html(page)
    event_lists = tree.find_all(lambda n: n.tag == "div" and n.has_class("gb_event_list"))
    events: list[Event] = []

    for container in event_lists:
        for ul in container.elements("ul"):
            for item in ul.elements("li"):
                date_div = item.find(lambda n: n.tag == "div" and n.has_class("date"))
                event_div = item.find(lambda n: n.tag == "div" and n.has_class("event"))
                if not date_div or not event_div:
                    continue

                date_ps = date_div.elements("p")
                h4 = next(iter(event_div.elements("h4")), None)
                title_a = next(iter(h4.elements("a")), None) if h4 else None
                if not date_ps or not title_a:
                    continue

                date_match = _DATE_RE.search(_norm_text(date_ps[0]))
                id_match = _EVENT_ID_RE.search(title_a.attr("href"))
                if not date_match or not id_match:
                    continue

                year, month, day = (int(x) for x in date_match.groups())
                try:
                    event_day = date(year, month, day)
                except ValueError:
                    continue

                venue = ""
                place_id = ""
                time_text = ""
                for place_div in (d for d in event_div.elements("div") if d.has_class("place")):
                    if not venue:
                        place_a = place_div.find(lambda n: n.tag == "a")
                        if place_a is not None:
                            venue = _norm_text(place_a)
                            place_match = _PLACE_ID_RE.search(place_a.attr("href"))
                            place_id = place_match.group(1) if place_match else ""
                    if not time_text:
                        spans = place_div.find_all(lambda n: n.tag == "span")
                        timed = next(
                            (_norm_text(s) for s in spans if any(k in _norm_text(s) for k in ("開場", "開演", "終演"))),
                            "",
                        )
                        if timed:
                            time_text = timed
                        else:
                            direct_spans = place_div.elements("span")
                            if direct_spans:
                                time_text = _norm_text(direct_spans[0])

                performers: list[str] = []
                actor_div = next(
                    (d for d in event_div.elements("div") if d.has_class("actor")),
                    None,
                )
                if actor_div is not None:
                    for li in actor_div.find_all(lambda n: n.tag == "li"):
                        for a in li.elements("a"):
                            name = _norm_text(a)
                            if name:
                                performers.append(name)

                event_id = id_match.group(1)
                events.append(
                    Event(
                        id=event_id,
                        title=_norm_text(title_a),
                        day=event_day,
                        url=f"{BASE}/events/{event_id}",
                        venue=venue,
                        open_time=_parse_clock(time_text, "開場"),
                        start_time=_parse_clock(time_text, "開演"),
                        end_time=_parse_clock(time_text, "終演"),
                        place_id=place_id,
                        performers=performers,
                    )
                )

    if strict_layout and not events:
        breadcrumb = tree.find(lambda n: n.tag == "ul" and n.has_class("breadcrumb"))
        breadcrumb_ok = bool(
            breadcrumb
            and (
                "/actors" in " ".join(a.attr("href") for a in breadcrumb.find_all(lambda n: n.tag == "a"))
                or "イベント" in _norm_text(breadcrumb)
            )
        )
        if not event_lists and not breadcrumb_ok:
            raise LayoutChangedError("expected Eventernote event list / breadcrumb not found")

    return events


def collect_actor(
    actor_label: str,
    actor_id: str,
    cutoff: date,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    fetch: Callable[[str], str] = http_get,
) -> list[Event]:
    collected: list[Event] = []
    reached_cutoff = False

    for page_no in range(1, max_pages + 1):
        url = f"{BASE}/actors/{actor_id}/events?actor_id={actor_id}&limit=20&page={page_no}"
        events = parse_actor_page(fetch(url), strict_layout=(page_no == 1))
        if not events:
            reached_cutoff = True
            break
        collected.extend(events)
        if min(e.day for e in events) < cutoff:
            reached_cutoff = True
            break

    if not reached_cutoff and collected:
        _warn_ci(
            f"{actor_label} ({actor_id}) reached max_pages={max_pages} before cutoff {cutoff.isoformat()}; "
            "near-term events may be truncated"
        )

    kept = [e for e in collected if e.day >= cutoff]
    logger.info("  %s (%s): %d parsed, %d kept (>= %s)", actor_label, actor_id, len(collected), len(kept), cutoff)
    return kept


def _is_host(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _prioritize_links(links: list[str]) -> list[str]:
    """Filter Eventernote links and return up to 2 links: official sites first, X/Twitter fallback."""
    websites: list[str] = []
    social: list[str] = []
    seen: set[str] = set()

    for raw in links:
        link = raw.strip()
        if not link or link in seen:
            continue
        parsed = urllib.parse.urlparse(link)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        host = parsed.hostname.lower()
        if _is_host(host, "eventernote.com"):
            continue
        seen.add(link)
        if _is_host(host, "twitter.com") or _is_host(host, "x.com"):
            social.append(link)
        else:
            websites.append(link)

    return (websites + social)[:2]


def _find_table_value_cell(tree: HTMLNode, label: str) -> HTMLNode | None:
    for tr in tree.find_all(lambda n: n.tag == "tr"):
        cells = [c for c in tr.elements() if c.tag in {"td", "th"}]
        for idx, cell in enumerate(cells):
            if _norm_text(cell) == label and idx + 1 < len(cells):
                return cells[idx + 1]
    return None


def parse_official_links(page: str) -> list[str]:
    tree = parse_html(page)
    cell = _find_table_value_cell(tree, "関連リンク")
    if cell is None:
        return []
    raw_links = [a.attr("href") for a in cell.find_all(lambda n: n.tag == "a") if a.attr("href")]
    return _prioritize_links(raw_links)


def fetch_official_links(event_id: str, *, fetch: Callable[[str], str] = http_get) -> list[str]:
    return parse_official_links(fetch(f"{BASE}/events/{event_id}"))


# ---------------------------------------------------------------- JSON helpers

def load_cache_json(path: Path, default: Any) -> Any:
    """Load a machine-managed cache file; fall back to default on missing/corrupt file."""
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Failed to load cache %s (%s); starting fresh", path.name, exc)
        return default


def save_json(path: Path, data: Any) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _load_strict_json(path: Path) -> Any:
    if not path.exists():
        raise ConfigError(f"missing required config file: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"invalid JSON in {path.name}: {exc}") from exc


# ---------------------------------------------------------------- timezones

def load_timezones(path: Path = TIMEZONES_PATH) -> dict[str, dict[str, str]]:
    data = _load_strict_json(path)
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name} must be a JSON object")

    sections = ("venues", "cities", "us_states", "countries")
    validated: dict[str, dict[str, str]] = {}
    for section in sections:
        raw_map = data.get(section, {})
        if not isinstance(raw_map, dict):
            raise ConfigError(f"{path.name}.{section} must be a JSON object")
        clean_map: dict[str, str] = {}
        for key, tz_name in raw_map.items():
            if not isinstance(key, str) or not key.strip():
                raise ConfigError(f"{path.name}.{section} has empty key")
            if not isinstance(tz_name, str) or not tz_name.strip():
                raise ConfigError(f"{path.name}.{section}[{key!r}] must be an IANA timezone string")
            try:
                ZoneInfo(tz_name)
            except ZoneInfoNotFoundError as exc:
                raise ConfigError(f"{path.name}.{section}[{key!r}] invalid timezone: {tz_name!r}") from exc
            clean_map[key] = tz_name
        validated[section] = clean_map
    return validated


def parse_place_info(page: str) -> dict[str, Any]:
    tree = parse_html(page)
    addr_cell = _find_table_value_cell(tree, "所在地")
    address = _norm_text(addr_cell) if addr_cell is not None else ""

    breadcrumb = tree.find(lambda n: n.tag == "ul" and n.has_class("breadcrumb"))
    if breadcrumb is not None:
        crumb_text = _norm_text(breadcrumb)
        crumb_hrefs = [a.attr("href") for a in breadcrumb.find_all(lambda n: n.tag == "a")]
        overseas = (
            "海外の会場一覧" in crumb_text
            or "海外" in crumb_text
            or any("/places/overseas" in href for href in crumb_hrefs)
        )
    else:
        overseas = "海外の会場一覧" in page and not _JP_POSTAL_RE.search(address)

    return {"address": address, "overseas": overseas}


def fetch_place_info(place_id: str, *, fetch: Callable[[str], str] = http_get) -> dict[str, Any]:
    return parse_place_info(fetch(f"{BASE}/places/{place_id}"))


def _match_mapping(haystack_lower: str, mapping: dict[str, str]) -> str | None:
    for needle, tz_name in mapping.items():
        if needle.lower() in haystack_lower:
            return tz_name
    return None


def resolve_timezone(
    event: Event,
    table: dict[str, dict[str, str]],
    cache: dict[str, dict[str, Any]],
    *,
    fetch_place: Callable[[str], dict[str, Any]] = fetch_place_info,
) -> None:
    """Fill event.tz_name from timezones.json / the venue page address.

    Never caches failed network lookups so transient failures are retried next run.
    """
    if not event.place_id:
        return

    venues = table.get("venues", {})
    if event.place_id in venues:
        event.tz_name = venues[event.place_id]
        return

    info = cache.get(event.place_id)
    if info is None:
        try:
            info = fetch_place(event.place_id)
        except Exception as exc:  # noqa: BLE001 - best effort; do not poison cache
            _warn_ci(f"place lookup failed for {event.place_id} ({event.venue or event.title}): {exc}")
            event.tz_name = "Asia/Tokyo"
            return
        cache[event.place_id] = info

    if not info.get("overseas"):
        event.tz_name = "Asia/Tokyo"
        return

    address = str(info.get("address", ""))
    primary_haystack = f"{address} {event.venue}".lower()

    tz = _match_mapping(primary_haystack, table.get("cities", {}))
    if tz:
        event.tz_name = tz
        return

    state_match = re.search(r"\b([A-Z]{2})\s+\d{5}\b", address)
    if state_match:
        tz = table.get("us_states", {}).get(state_match.group(1))
        if tz:
            event.tz_name = tz
            return

    tz = _match_mapping(primary_haystack, table.get("countries", {}))
    if tz:
        event.tz_name = tz
        return

    # Fallback: check event title only when address/venue had no match.
    title_haystack = event.title.lower()
    tz = _match_mapping(title_haystack, table.get("cities", {})) or _match_mapping(
        title_haystack, table.get("countries", {})
    )
    if tz:
        event.tz_name = tz
        return

    event.tz_name = "Asia/Tokyo"
    event.tz_note = "时区未识别（按 JST 写入）"
    _warn_ci(f"unresolved overseas timezone for place {event.place_id} ({event.venue}, addr={address!r})")


# ---------------------------------------------------------------- targets & groups

def norm_name(value: str) -> str:
    return re.sub(r"\s+", "", value)


@dataclass(frozen=True)
class Member:
    cv: str
    cv_key: str
    char: str | None = None
    char_key: str | None = None


@dataclass(frozen=True)
class Group:
    name: str
    key: str
    members: tuple[Member, ...]


@dataclass(frozen=True)
class GroupRegistry:
    groups: tuple[Group, ...]
    overall_subunits: dict[str, frozenset[str]]


def load_targets(path: Path = TARGETS_PATH) -> list[tuple[str, str]]:
    data = _load_strict_json(path)
    if not isinstance(data, list) or not data:
        raise ConfigError(f"{path.name} must be a non-empty JSON array")

    targets: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ConfigError(f"{path.name}[{idx}] must be an object")
        name = str(item.get("name", "")).strip()
        actor_id = str(item.get("id", "")).strip()
        if not name:
            raise ConfigError(f"{path.name}[{idx}] missing non-empty 'name'")
        if not actor_id.isdigit():
            raise ConfigError(f"{path.name}[{idx}] 'id' must be numeric, got {actor_id!r}")
        if actor_id in seen_ids:
            logger.warning("Duplicate target id %s (%s) in %s; skipping duplicate", actor_id, name, path.name)
            continue
        seen_ids.add(actor_id)
        targets.append((name, actor_id))
    return targets


def load_groups(path: Path = GROUPS_PATH) -> GroupRegistry:
    raw = _load_strict_json(path)
    if not isinstance(raw, dict):
        raise ConfigError(f"{path.name} must be a JSON object")

    if "groups" in raw and isinstance(raw["groups"], dict):
        raw_groups = raw["groups"]
        raw_overall = raw.get("overall_subunits", {})
        if not isinstance(raw_overall, dict):
            raise ConfigError(f"{path.name}.overall_subunits must be a JSON object")
    else:
        # Backward compatibility with flat {group_name: members} format.
        raw_groups = raw
        raw_overall = {}

    groups: list[Group] = []
    known_keys: dict[str, str] = {}
    for name, members in raw_groups.items():
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{path.name} contains an empty group name")
        if not isinstance(members, list):
            raise ConfigError(f"{path.name}[{name!r}] must be a list of members")
        g_key = norm_name(name)
        if g_key in known_keys:
            raise ConfigError(f"{path.name} has duplicate normalized group name: {name!r} vs {known_keys[g_key]!r}")
        known_keys[g_key] = name

        parsed_members: list[Member] = []
        for idx, item in enumerate(members):
            if isinstance(item, str):
                cv, char = item.strip(), None
            elif isinstance(item, list) and 1 <= len(item) <= 2 and all(isinstance(x, str) for x in item):
                cv = item[0].strip()
                char = item[1].strip() if len(item) > 1 and item[1].strip() else None
            else:
                raise ConfigError(f"{path.name}[{name!r}][{idx}] must be a string or [cv, char]")
            if not cv:
                raise ConfigError(f"{path.name}[{name!r}][{idx}] has empty CV name")
            parsed_members.append(
                Member(
                    cv=cv,
                    cv_key=norm_name(cv),
                    char=char,
                    char_key=norm_name(char) if char else None,
                )
            )
        groups.append(Group(name=name, key=g_key, members=tuple(parsed_members)))

    overall_subunits: dict[str, frozenset[str]] = {}
    for parent_name, unit_names in raw_overall.items():
        parent_key = norm_name(parent_name)
        if parent_key not in known_keys:
            raise ConfigError(f"{path.name}.overall_subunits parent {parent_name!r} not found in groups")
        if not isinstance(unit_names, list) or not unit_names:
            raise ConfigError(f"{path.name}.overall_subunits[{parent_name!r}] must be a non-empty list")
        unit_keys: set[str] = set()
        for unit_name in unit_names:
            if not isinstance(unit_name, str) or norm_name(unit_name) not in known_keys:
                raise ConfigError(
                    f"{path.name}.overall_subunits[{parent_name!r}] subunit {unit_name!r} not found in groups"
                )
            unit_keys.add(norm_name(unit_name))
        overall_subunits[parent_key] = frozenset(unit_keys)

    return GroupRegistry(groups=tuple(groups), overall_subunits=overall_subunits)


def _render_group(group: Group, present: set[str], originals: dict[str, str]) -> str:
    # Track CVs that are already paired with at least one character in this group
    # (prevents e.g. a CV voicing twin characters from appearing both paired and bare).
    paired_cvs = {
        m.cv_key
        for m in group.members
        if m.cv_key in present and m.char_key and m.char_key in present
    }

    shown: list[str] = []
    seen_display: set[str] = set()

    for member in group.members:
        cv_in = member.cv_key in present
        char_in = bool(member.char_key and member.char_key in present)
        if not cv_in and not char_in:
            continue

        if char_in and cv_in:
            display = f"{member.char}/{member.cv}"
        elif char_in:
            display = member.char  # type: ignore[assignment]
        else:
            if member.cv_key in paired_cvs:
                continue
            display = originals.get(member.cv_key, member.cv)

        display_key = norm_name(display)
        if display_key not in seen_display:
            seen_display.add(display_key)
            shown.append(display)

    if not shown:
        return f"・{group.name}"
    return f"・{group.name}（" + "、".join(shown) + "）"


def build_performer_lines(performers: list[str], registry: GroupRegistry) -> list[str]:
    if not performers:
        return []

    originals: dict[str, str] = {}
    for name in performers:
        key = norm_name(name)
        if key not in originals:
            originals[key] = name

    present = set(originals)
    present_groups = [g for g in registry.groups if g.key in present]

    # 有小团就不写大团：仅当某总团自身的子团同时出现时，才隐藏该总团。
    present_group_keys = {g.key for g in present_groups}
    suppressed: set[str] = set()
    for parent_key, subunit_keys in registry.overall_subunits.items():
        if parent_key in present_group_keys and (present_group_keys & subunit_keys):
            suppressed.add(parent_key)
    if suppressed:
        present_groups = [g for g in present_groups if g.key not in suppressed]

    member_keys: set[str] = set()
    for group in present_groups:
        for member in group.members:
            member_keys.add(member.cv_key)
            if member.char_key:
                member_keys.add(member.char_key)

    group_by_key = {g.key: g for g in present_groups}
    lines: list[str] = []
    emitted_groups: set[str] = set()
    for name in performers:
        key = norm_name(name)
        group = group_by_key.get(key)
        if group is not None and key not in emitted_groups:
            emitted_groups.add(key)
            lines.append(_render_group(group, present, originals))

    individuals: list[str] = []
    seen_individual_keys: set[str] = set()
    for name in performers:
        key = norm_name(name)
        if key in member_keys or key in emitted_groups or key in suppressed or key in seen_individual_keys:
            continue
        seen_individual_keys.add(key)
        individuals.append(originals[key])
    if individuals:
        lines.append("・" + "、".join(individuals))

    return lines


# ---------------------------------------------------------------- ics helpers

def ics_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\r", "\\n")
        .replace("\n", "\\n")
    )


def fold(line: str) -> str:
    """Fold a content line to 75 octets per RFC 5545 (UTF-8 safe)."""
    if len(line.encode("utf-8")) <= 75:
        return line
    chunks: list[str] = []
    current = bytearray()
    limit = 75
    for char in line:
        raw = char.encode("utf-8")
        if len(current) + len(raw) > limit:
            chunks.append(current.decode("utf-8"))
            current = bytearray()
            limit = 74  # continuation lines start with a space
        current.extend(raw)
    if current:
        chunks.append(current.decode("utf-8"))
    return "\r\n ".join(chunks)


def _resolve_event_datetimes(event: Event) -> tuple[datetime | None, datetime | None, datetime | None]:
    tzinfo = ZoneInfo(event.tz_name)
    open_dt = event.open_time.to_datetime(event.day, tzinfo) if isinstance(event.open_time, ClockTime) else None
    start_dt = event.start_time.to_datetime(event.day, tzinfo) if isinstance(event.start_time, ClockTime) else None
    end_dt: datetime | None = None
    if isinstance(event.end_time, ClockTime):
        end_dt = event.end_time.to_datetime(event.day, tzinfo)
        if start_dt is not None and end_dt <= start_dt:
            end_dt += timedelta(days=1)
    return open_dt, start_dt, end_dt


def _fmt_moment(event_day: date, clock: ClockTime, moment: datetime, tz_name: str) -> str:
    if tz_name != "Asia/Tokyo":
        return f"当地{clock.format_hhmm()}"
    bjt = moment.astimezone(BJT)
    if bjt.date() < event_day:
        prefix = "前日"
    elif bjt.date() > event_day:
        prefix = "次日"
    else:
        prefix = ""
    return f"J{clock.format_hhmm()}（B{prefix}{bjt.strftime('%H:%M')}）"


def build_description(event: Event, registry: GroupRegistry) -> str:
    lines: list[str] = []
    open_dt, start_dt, end_dt = _resolve_event_datetimes(event)

    if isinstance(event.start_time, ClockTime) and start_dt is not None:
        if isinstance(event.open_time, ClockTime) and open_dt is not None:
            lines.append(f"开场 {_fmt_moment(event.day, event.open_time, open_dt, event.tz_name)}")
        lines.append(f"开演 {_fmt_moment(event.day, event.start_time, start_dt, event.tz_name)}")
        if isinstance(event.end_time, ClockTime) and end_dt is not None:
            lines.append(f"终演 {_fmt_moment(event.day, event.end_time, end_dt, event.tz_name)}")
    else:
        lines.append("时间未定（eventernote 未收录）")
        if isinstance(event.open_time, ClockTime) and open_dt is not None:
            lines.append(f"开场 {_fmt_moment(event.day, event.open_time, open_dt, event.tz_name)}")

    if event.tz_note:
        lines.append(event.tz_note)

    performer_lines = build_performer_lines(event.performers, registry)
    if performer_lines:
        lines.append("出演：")
        lines.extend(performer_lines)

    lines.append("")
    lines.append("")
    links = list(event.official_links) + [event.url]
    for index, link in enumerate(links):
        if index:
            lines.append("")
        lines.append(link)
    return "\n".join(lines)


def _extract_previous_vevents(existing_ics: str) -> dict[str, tuple[tuple[str, ...], str]]:
    """Map UID -> (unfolded lines without DTSTAMP, DTSTAMP value) from an existing ICS file."""
    unfolded = re.sub(r"\r?\n[ \t]", "", existing_ics)
    previous: dict[str, tuple[tuple[str, ...], str]] = {}
    in_event = False
    uid = ""
    dtstamp = ""
    body: list[str] = []

    for line in unfolded.splitlines():
        if line == "BEGIN:VEVENT":
            in_event = True
            uid = ""
            dtstamp = ""
            body = []
        elif line == "END:VEVENT" and in_event:
            if uid and dtstamp:
                previous[uid] = (tuple(body), dtstamp)
            in_event = False
        elif in_event:
            if line.startswith("UID:"):
                uid = line[4:]
                body.append(line)
            elif line.startswith("DTSTAMP:"):
                dtstamp = line[8:]
            else:
                body.append(line)
    return previous


def _build_vevent_body(event: Event, registry: GroupRegistry) -> list[str]:
    uid = f"eventernote-{event.id}@eventernote-ics"
    lines: list[str] = [f"UID:{uid}"]

    _, start_dt, end_dt = _resolve_event_datetimes(event)
    if start_dt is not None:
        ics_end = end_dt if end_dt is not None else start_dt + DEFAULT_DURATION
        if event.tz_name == "Asia/Tokyo":
            lines.append(f"DTSTART;TZID=Asia/Tokyo:{start_dt.strftime('%Y%m%dT%H%M%S')}")
            lines.append(f"DTEND;TZID=Asia/Tokyo:{ics_end.strftime('%Y%m%dT%H%M%S')}")
        else:
            lines.append(f"DTSTART:{start_dt.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
            lines.append(f"DTEND:{ics_end.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
    else:
        lines.append(f"DTSTART;VALUE=DATE:{event.day.strftime('%Y%m%d')}")
        lines.append(f"DTEND;VALUE=DATE:{(event.day + timedelta(days=1)).strftime('%Y%m%d')}")

    lines.append(f"SUMMARY:{ics_escape(event.title)}")
    if event.venue:
        lines.append(f"LOCATION:{ics_escape(event.venue)}")
    lines.append(f"URL:{event.url}")
    lines.append(f"DESCRIPTION:{ics_escape(build_description(event, registry))}")
    lines.append("STATUS:CONFIRMED")
    lines.append("TRANSP:OPAQUE")
    return lines


def build_ics(
    events: list[Event],
    registry: GroupRegistry,
    generated_at: datetime,
    *,
    existing_ics: str | None = None,
) -> str:
    default_stamp = generated_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    previous = _extract_previous_vevents(existing_ics) if existing_ics else {}

    out: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//eventernote-ics//JA",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{ics_escape(CALENDAR_NAME)}",
        "X-WR-TIMEZONE:Asia/Tokyo",
        f"X-WR-CALDESC:{ics_escape(CALENDAR_DESC)}",
        "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
        "X-PUBLISHED-TTL:PT12H",
        "BEGIN:VTIMEZONE",
        "TZID:Asia/Tokyo",
        "X-LIC-LOCATION:Asia/Tokyo",
        "BEGIN:STANDARD",
        "DTSTART:19700101T000000",
        "TZOFFSETFROM:+0900",
        "TZOFFSETTO:+0900",
        "TZNAME:JST",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]

    for event in events:
        body = _build_vevent_body(event, registry)
        uid = f"eventernote-{event.id}@eventernote-ics"
        prev = previous.get(uid)
        stamp = prev[1] if prev is not None and prev[0] == tuple(body) else default_stamp

        out.append("BEGIN:VEVENT")
        out.append(body[0])  # UID
        out.append(f"DTSTAMP:{stamp}")
        out.extend(body[1:])
        out.append("END:VEVENT")

    out.append("END:VCALENDAR")
    return "\r\n".join(fold(line) for line in out) + "\r\n"


# ---------------------------------------------------------------- links cache

def _lookup_links_cache(cache: dict[str, Any], event_id: str, today: date) -> list[str] | None:
    """Return cached links if still fresh, or None if a fetch is needed."""
    if event_id not in cache:
        return None
    entry = cache[event_id]
    if isinstance(entry, list):
        cleaned = _prioritize_links([str(u) for u in entry])
        return cleaned if cleaned else None  # legacy empty list -> recheck with TTL
    if isinstance(entry, dict):
        raw_links = entry.get("links", [])
        if isinstance(raw_links, list) and raw_links:
            return _prioritize_links([str(u) for u in raw_links])
        checked_at = entry.get("checked_at")
        if isinstance(checked_at, str):
            try:
                age = (today - date.fromisoformat(checked_at)).days
                if age < EMPTY_LINKS_TTL_DAYS:
                    return []
            except ValueError:
                pass
    return None


def _store_links_cache(cache: dict[str, Any], event_id: str, links: list[str], today: date) -> None:
    if links:
        cache[event_id] = links
    else:
        cache[event_id] = {"links": [], "checked_at": today.isoformat()}


def populate_official_links(
    events: list[Event],
    cache: dict[str, Any],
    today: date,
    *,
    fetch_links: Callable[[str], list[str]] = fetch_official_links,
) -> int:
    """Populate event.official_links using cache; never cache failed fetches."""
    fetched = 0
    for event in events:
        cached = _lookup_links_cache(cache, event.id, today)
        if cached is not None:
            event.official_links = cached
            if cached and cache.get(event.id) != cached:
                cache[event.id] = cached
            continue

        try:
            links = fetch_links(event.id)
        except Exception as exc:  # noqa: BLE001 - best effort; do not poison cache
            _warn_ci(f"detail fetch failed for event {event.id}: {exc}")
            event.official_links = []
            continue

        event.official_links = links
        _store_links_cache(cache, event.id, links, today)
        fetched += 1
    return fetched


# ---------------------------------------------------------------- actor snapshots

def collect_all_targets(
    targets: list[tuple[str, str]],
    cutoff: date,
    now: datetime,
    actors_cache: dict[str, Any],
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    collect_fn: Callable[..., list[Event]] = collect_actor,
) -> tuple[list[Event], dict[str, Any], int]:
    """Fetch all targets, falling back to per-actor snapshots on individual failures."""
    merged: dict[str, Event] = {}
    new_actors_cache: dict[str, Any] = {}
    succeeded = 0
    failed = 0

    for label, actor_id in targets:
        actor_events: list[Event]
        try:
            actor_events = collect_fn(label, actor_id, cutoff, max_pages=max_pages)
            succeeded += 1
            new_actors_cache[actor_id] = {
                "name": label,
                "updated_at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "events": [e.to_cache_dict() for e in actor_events],
            }
        except Exception as exc:  # noqa: BLE001 - fallback to per-actor snapshot
            failed += 1
            snapshot = actors_cache.get(actor_id)
            if isinstance(snapshot, dict) and isinstance(snapshot.get("events"), list):
                restored: list[Event] = []
                for raw_event in snapshot["events"]:
                    try:
                        ev = Event.from_cache_dict(raw_event)
                    except (KeyError, ValueError, TypeError):
                        continue
                    if ev.day >= cutoff:
                        restored.append(ev)
                actor_events = restored
                new_actors_cache[actor_id] = snapshot
                _warn_ci(
                    f"fetch failed for {label} ({actor_id}): {exc}; "
                    f"using cached snapshot ({len(restored)} events)"
                )
            else:
                actor_events = []
                _warn_ci(f"fetch failed for {label} ({actor_id}) with no cached snapshot: {exc}")

        for event in actor_events:
            existing = merged.get(event.id)
            if existing:
                seen_perf = {norm_name(p) for p in existing.performers}
                for name in event.performers:
                    if norm_name(name) not in seen_perf:
                        seen_perf.add(norm_name(name))
                        existing.performers.append(name)
                if not existing.venue and event.venue:
                    existing.venue = event.venue
                if not existing.place_id and event.place_id:
                    existing.place_id = event.place_id
                if existing.open_time is None and event.open_time is not None:
                    existing.open_time = event.open_time
                if existing.start_time is None and event.start_time is not None:
                    existing.start_time = event.start_time
                if existing.end_time is None and event.end_time is not None:
                    existing.end_time = event.end_time
            else:
                merged[event.id] = event

    if targets and succeeded == 0:
        raise RuntimeError(f"all {len(targets)} targets failed to fetch; aborting to preserve existing feed")

    events = sorted(
        merged.values(),
        key=lambda e: (
            e.day,
            e.start_time if isinstance(e.start_time, ClockTime) else ClockTime(0, 0),
            int(e.id) if e.id.isdigit() else 0,
            e.id,
        ),
    )
    return events, new_actors_cache, failed


# ---------------------------------------------------------------- main

def validate_configs(
    *,
    targets_path: Path = TARGETS_PATH,
    groups_path: Path = GROUPS_PATH,
    timezones_path: Path = TIMEZONES_PATH,
) -> tuple[list[tuple[str, str]], GroupRegistry, dict[str, dict[str, str]]]:
    targets = load_targets(targets_path)
    registry = load_groups(groups_path)
    tz_table = load_timezones(timezones_path)
    return targets, registry, tz_table


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Eventernote iCalendar feed.")
    parser.add_argument("--no-details", action="store_true", help="skip official link fetching")
    parser.add_argument(
        "--keep-days",
        type=int,
        default=DEFAULT_KEEP_DAYS,
        help=f"keep past events within N days before today JST (default: {DEFAULT_KEEP_DAYS})",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=DEFAULT_MAX_PAGES,
        help=f"maximum pages to fetch per actor (default: {DEFAULT_MAX_PAGES})",
    )
    parser.add_argument("--validate-only", action="store_true", help="validate config JSON files and exit")
    parser.add_argument("-v", "--verbose", action="store_true", help="enable debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    if args.keep_days < 0:
        raise SystemExit("--keep-days must be >= 0")
    if args.max_pages < 1:
        raise SystemExit("--max-pages must be >= 1")

    try:
        targets, registry, tz_table = validate_configs()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    if args.validate_only:
        logger.info(
            "Config validation OK: %d targets, %d groups (%d overall), %d venue overrides",
            len(targets),
            len(registry.groups),
            len(registry.overall_subunits),
            len(tz_table.get("venues", {})),
        )
        return 0

    now = datetime.now(JST)
    today = now.date()
    cutoff = today - timedelta(days=args.keep_days)
    logger.info(
        "Building feed for %s (JST, cutoff %s), %d groups, %d targets",
        today.isoformat(),
        cutoff.isoformat(),
        len(registry.groups),
        len(targets),
    )

    actors_cache = load_cache_json(ACTORS_CACHE_PATH, {})
    if not isinstance(actors_cache, dict):
        actors_cache = {}
    events, new_actors_cache, failed_targets = collect_all_targets(
        targets,
        cutoff,
        now,
        actors_cache,
        max_pages=args.max_pages,
    )
    save_json(ACTORS_CACHE_PATH, new_actors_cache)
    logger.info("Merged: %d unique events (%d target fallback/failures)", len(events), failed_targets)

    places_cache = load_cache_json(PLACES_CACHE_PATH, {})
    if not isinstance(places_cache, dict):
        places_cache = {}
    for event in events:
        resolve_timezone(event, tz_table, places_cache)
    save_json(PLACES_CACHE_PATH, places_cache)
    non_jst = sum(1 for e in events if e.tz_name != "Asia/Tokyo")
    logger.info("Timezones: %d venues cached, %d non-JST events", len(places_cache), non_jst)

    if not args.no_details:
        links_cache = load_cache_json(LINKS_CACHE_PATH, {})
        if not isinstance(links_cache, dict):
            links_cache = {}
        fetched = populate_official_links(events, links_cache, today)
        active_ids = {e.id for e in events}
        pruned_links_cache = {eid: val for eid, val in links_cache.items() if eid in active_ids}
        pruned_count = len(links_cache) - len(pruned_links_cache)
        save_json(LINKS_CACHE_PATH, pruned_links_cache)
        logger.info(
            "Official links: %d cached, %d fetched now, %d expired pruned",
            len(pruned_links_cache),
            fetched,
            pruned_count,
        )

    existing_ics = FEED_PATH.read_bytes().decode("utf-8") if FEED_PATH.exists() else None
    new_ics = build_ics(events, registry, now, existing_ics=existing_ics)
    if existing_ics == new_ics:
        logger.info("No substantive changes in %s; skipped write", FEED_PATH.name)
    else:
        FEED_PATH.write_text(new_ics, encoding="utf-8", newline="")
        missing_time = sum(1 for e in events if not e.start_time)
        missing_venue = sum(1 for e in events if not e.venue)
        logger.info(
            "Wrote %s: %d events, %d without time, %d without venue",
            FEED_PATH.name,
            len(events),
            missing_time,
            missing_venue,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
