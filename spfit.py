#!/usr/bin/env python3

import asyncio
import base64
import re
from functools import partial
from urllib.parse import urljoin
from datetime import datetime, timezone, timedelta

from playwright.async_api import Browser, Page, TimeoutError, async_playwright
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from utils import Cache, Event, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "SPFIT"

CACHE_FILE = Cache(TAG, exp=28_800)

BASE_URL = "https://streamseast.team"

VLC_OUTPUT = "spfit_vlc.m3u8"
TIVIMATE_OUTPUT = "spfit_tivimate.m3u8"

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
USER_AGENT_ENCODED = "Mozilla%2F5.0%20(Windows%20NT%2010.0%3B%20Win64%3B%20x64)%20AppleWebKit%2F537.36%20(KHTML%2C%20like%20Gecko)%20Chrome%2F120.0.0.0%20Safari%2F537.36"
REFERER = "https://sportsembed.store/"
ORIGIN = "https://sportsembed.store"

SPORT_URLS: dict[str, list[str]] = {
    "Soccer":  ["https://streamseast.team/soccer"],
    "NBA":     ["https://streamseast.team/nba"],
    "NFL":     ["https://streamseast.team/nfl"],
    "NHL":     ["https://streamseast.team/nhl"],
    "MLB":     ["https://streamseast.team/mlb"],
    "UFC":     ["https://streamseast.team/ufc", "https://streamseast.team/mma"],
    "Boxing":  ["https://streamseast.team/boxing"],
    "F1":      ["https://streamseast.team/f1", "https://streamseast.team/formula1"],
}

SPN_TO_SPORT = {
    "basketball": "NBA",
    "american football": "NFL",
    "ice hockey": "NHL",
    "baseball": "MLB",
    "soccer": "Soccer",
    "fighting": "UFC",
    "boxing": "Boxing",
    "formula 1": "F1",
    "motorsport": "F1",
    "motorsports": "F1",
}

# Acronyms to keep uppercase when capitalizing event names
ACRONYMS = {
    "nba", "nfl", "nhl", "mlb", "ufc", "f1", "wwe", "ncaa", "ncaaf", "ncaab",
    "mls", "fifa", "uefa", "fiba", "wnba", "nascar", "indycar", "motogp",
    "wbc", "wba", "ibf", "wbo", "bellator", "pfl", "one", "ksw",
}
# Words to keep lowercase (except at the start of the string)
LOWERCASE = {"vs", "v", "at", "and", "of", "the", "in", "on", "for", "to", "a", "an"}


def capitalize_event_name(name: str) -> str:
    if not name:
        return name
    words = name.split()
    result = []
    for i, w in enumerate(words):
        # Strip trailing punctuation for matching, but keep original for output
        core = w.strip(".,!?;:").lower()
        trailing = w[len(w.rstrip(".,!?;:")):]  # punctuation at end
        if core in ACRONYMS:
            result.append(w.upper())
        elif core in LOWERCASE and i > 0:
            result.append(core + trailing.lower())
        else:
            # Capitalize first letter, keep rest as-is (preserve mixed case like 'McGregor')
            if w and w[0].isalpha():
                result.append(w[0].upper() + w[1:])
            else:
                result.append(w)
    return " ".join(result)


def format_event_date(ts: float | int) -> str:
    """Format Unix timestamp as 'Tue Dec 22 2026 · 07:00 +04' in +04 timezone."""
    tz = timezone(timedelta(hours=4))
    dt = datetime.fromtimestamp(int(ts), tz=tz)
    tz_str = dt.strftime("%z")  # e.g. '+0400'
    if len(tz_str) == 5 and tz_str.endswith("00"):
        tz_str = tz_str[:3]  # '+04'
    return dt.strftime("%a %b %d %Y · %H:%M ") + tz_str


def decode_stream_url(encoded_b64: str) -> str | None:
    """Base64 decode + reverse string -> m3u8 URL."""
    try:
        decoded = base64.b64decode(encoded_b64).decode("utf-8", errors="ignore")
        reversed_url = decoded[::-1].strip()
        if reversed_url.startswith("http://") or reversed_url.startswith("https://"):
            return reversed_url
        return None
    except Exception:
        return None


def _extract_stream_from_source(page_source: str) -> str | None:
    """从页面源码中提取 atob() 编码的 m3u8 URL（多级 fallback）。"""
    patterns = [
        r'STREAM_URL\s*=\s*atob\(\s*["\']([A-Za-z0-9+/=]+)["\']\s*\)',
        r'atob\(\s*["\']([A-Za-z0-9+/=]+)["\']\s*\)',
    ]
    for pat in patterns:
        for encoded in re.findall(pat, page_source):
            url = decode_stream_url(encoded)
            if url and ".m3u8" in url:
                return url
    for encoded in re.findall(r'["\']([A-Za-z0-9+/=]{40,})["\']', page_source):
        url = decode_stream_url(encoded)
        if url and ".m3u8" in url:
            return url
    return None


async def process_event(
    url: str,
    url_num: int,
    page: Page,
    sport: str,
    event_name: str,
) -> tuple[str | None, str | None, str | None]:
    """处理单个事件页，优先拦截 m3u8 网络请求，fallback 解析源码。"""
    captured_m3u8: list[str] = []

    def on_response(response):
        if ".m3u8" in response.url:
            captured_m3u8.append(response.url)

    page.on("response", on_response)

    try:
        resp = await page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=20_000,
        )

        if not resp or resp.status != 200:
            log.error(f"URL {url_num}) Status Code: {resp.status if resp else 'None'}")
            return (event_name, None, None)

        try:
            await page.wait_for_selector("video", timeout=8_000)
        except TimeoutError:
            log.debug(f"URL {url_num}) No <video> element found")

        await asyncio.sleep(3)

        if captured_m3u8:
            preferred = next(
                (u for u in captured_m3u8 if "master" in u.lower() or "index" in u.lower()),
                captured_m3u8[0],
            )
            log.info(f"URL {url_num}) Intercepted m3u8: {preferred}")
            return (event_name, url, preferred)

        page_source = await page.content()
        stream_url = _extract_stream_from_source(page_source)
        if stream_url:
            log.info(f"URL {url_num}) Decoded from source: {stream_url}")
            return (event_name, url, stream_url)

        log.warning(f"URL {url_num}) No m3u8 found (intercept + source both failed)")
        return (event_name, url, None)

    except Exception as e:
        log.warning(f"URL {url_num}) Error: {str(e)[:120]}")
        return (event_name, None, None)

    finally:
        page.remove_listener("response", on_response)


def clean_event_name(event_name: str) -> str:
    if not event_name:
        return "Sporting Event"
    cleaned = event_name.replace(",", "")
    cleaned = re.sub(r'\s+', ' ', cleaned)
    cleaned = re.sub(
        r'\s*-\s*(?:Live|Stream|Watch|SPFIT)\s*$',
        '',
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r'\s*\|.*$', '', cleaned)
    return cleaned.strip() or "Sporting Event"


def _to_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


async def _fetch_category(urls_list: list[str]) -> tuple[object | None, str | None]:
    for u in urls_list:
        try:
            html = await network.request(u, log=log)
            if html and html.content:
                return html, u
        except Exception:
            continue
    return None, None


async def get_events(cached_links: set[str]) -> list[Event]:
    now = _to_aware(Time.rn().to_pydatetime() if hasattr(Time.rn(), "to_pydatetime") else Time.rn())

    cat_tasks = [_fetch_category(urls_list) for urls_list in SPORT_URLS.values()]
    cat_results = await asyncio.gather(*cat_tasks, return_exceptions=True)

    soups: list[tuple[HTMLParser, str, str]] = []
    for sport, result in zip(SPORT_URLS.keys(), cat_results):
        if isinstance(result, Exception) or result is None:
            continue
        html, resolved_url = result
        if not html or not resolved_url:
            log.warning(f"Category '{sport}' unavailable")
            continue
        try:
            soups.append((HTMLParser(html.content), resolved_url, sport))
        except Exception as e:
            log.warning(f"Category '{sport}' parse error: {e}")

    events: list[Event] = []
    if not soups:
        return events

    start_dt = now + timedelta(hours=-6)
    end_dt = now + timedelta(hours=12)

    for soup, url, default_sport in soups:
        for event in soup.css('a[href*="/match/"]'):
            href = event.attributes.get("href")
            if not href:
                continue

            link = urljoin(BASE_URL, href)
            if link in cached_links:
                continue

            spn = (event.attributes.get("data-spn") or "").lower().strip()
            sport = SPN_TO_SPORT.get(spn, default_sport)

            raw_name = (
                event.attributes.get("data-q")
                or event.attributes.get("title")
                or event.text(strip=True)
            )
            event_name = clean_event_name(raw_name)
            if not event_name or len(event_name) < 3:
                continue

            data_ts = event.attributes.get("data-ts")
            has_ts = bool(data_ts and data_ts.lstrip("-").isdigit())
            if has_ts:
                event_dt = datetime.fromtimestamp(int(data_ts), tz=timezone.utc)
                ts_val = int(data_ts)
            else:
                event_dt = now
                ts_val = now.timestamp()

            if has_ts and not (start_dt <= event_dt <= end_dt):
                continue

            ev = Event(sport=sport, link=link, timestamp=event_dt.timestamp())
            # Attach formatted metadata
            try:
                setattr(ev, "name", capitalize_event_name(event_name))
                setattr(ev, "event_date", format_event_date(ts_val))
                setattr(ev, "sport_label", sport)
            except Exception:
                pass
            events.append(ev)

    seen: dict[str, Event] = {}
    for ev in events:
        if ev.link not in seen:
            seen[ev.link] = ev
        elif getattr(ev, "name", None) and not getattr(seen[ev.link], "name", None):
            seen[ev.link] = ev

    unique_events = list(seen.values())
    log.info(f"Found {len(unique_events)} unique events (after deduplication)")
    return unique_events


async def scrape(browser: Browser) -> None:
    cached_urls = CACHE_FILE.load()
    cached_links = {entry["link"] for entry in cached_urls.values() if entry.get("link")}
    valid_urls = {k: v for k, v in cached_urls.items() if v.get("source")}
    valid_count = cached_count = len(valid_urls)
    urls.update(valid_urls)

    log.info(f"Loaded {cached_count} event(s) from cache")
    log.info(f'Scraping from "{BASE_URL}"')

    if events := await get_events(cached_links):
        log.info(f"Processing {len(events)} URL(s)")

        async with network.event_context(browser) as context:
            for i, ev in enumerate(events, start=1):
                async with network.event_page(context) as page:
                    event_name = getattr(ev, "name", f"Event {i}")
                    event_date = getattr(ev, "event_date", "")
                    sport_label = getattr(ev, "sport_label", ev.sport)

                    handler = partial(
                        process_event,
                        url=ev.link,
                        url_num=i,
                        page=page,
                        sport=ev.sport,
                        event_name=event_name,
                    )

                    name, referer, source = await network.safe_process(
                        handler,
                        url_num=i,
                        timeout_return=(event_name, None, None),
                        semaphore=network.PW_S,
                        log=log,
                    )

                    if not name:
                        name = event_name or f"Event {i}"

                    tvg_id, logo = leagues.get_tvg_info(ev.sport, name)

                    # Key includes event name + date
                    key = f"[{sport_label}] {name} - {event_date} ({TAG})"

                    entry = {
                        "source": source,
                        "logo": logo,
                        "refer": referer,
                        "timestamp": ev.timestamp,
                        "tvg-id": tvg_id or "Live.Event.us",
                        "link": ev.link,
                        "event_name": name,        # capitalized event name
                        "event_date": event_date,  # 'Tue Dec 22 2026 · 07:00 +04'
                        "sport": sport_label,
                    }
                    cached_urls[key] = entry

                    if source:
                        valid_count += 1
                        urls[key] = entry

        log.info(f"Collected and cached {valid_count - cached_count} new event(s)")
    else:
        log.info("No new events found")

    CACHE_FILE.write(cached_urls)


def generate_playlists() -> None:
    if not urls:
        log.warning("No events to generate playlists")
        with open(VLC_OUTPUT, "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n# No events available\n")
        with open(TIVIMATE_OUTPUT, "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n# No events available\n")
        return

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    header = (
        f'#EXTM3U x-tvg-url="https://epgshare01.online/epgshare01/epg_ripper_ALL_SOURCES1.xml.gz"\n'
        f"# Last Updated: {ts}\n"
        f"# Total Streams: {len(urls)}\n\n"
    )

    # VLC playlist
    try:
        with open(VLC_OUTPUT, "w", encoding="utf-8") as f:
            f.write(header)
            ch_no = 1
            for key, event_data in urls.items():
                url = event_data.get("source")
                logo = event_data.get("logo", "https://i.gyazo.com/1c4aa937f5ea01b0f29bb27adb59884c.png")
                tvg_id = event_data.get("tvg-id", "Live.Event.us")
                sport_label = event_data.get("sport", "")
                event_name = event_data.get("event_name", "")
                event_date = event_data.get("event_date", "")

                if not url:
                    continue

                event_name = clean_event_name(event_name)
                # Full tvg-name: '[NBA] Wizards vs Toronto Raptors NBA - Tue Dec 22 2026 · 07:00 +04 (SPFIT)'
                tvg_name = f"[{sport_label}] {event_name} - {event_date} ({TAG})" if event_name else f"[{sport_label}] {event_date} ({TAG})"
                # Display name: '[NBA] Tue Dec 22 2026 · 07:00 +04 (SPFIT)'
                display_name = f"[{sport_label}] {event_date} ({TAG})"

                f.write(
                    f'#EXTINF:-1 tvg-chno="{ch_no}" tvg-id="{tvg_id}" tvg-name="{tvg_name}" '
                    f'tvg-logo="{logo}" group-title="Live Events",{display_name}\n'
                )
                f.write(f"#EXTVLCOPT:http-referrer={REFERER}\n")
                f.write(f"#EXTVLCOPT:http-origin={ORIGIN}\n")
                f.write(f"#EXTVLCOPT:http-user-agent={USER_AGENT}\n")
                f.write(f"{url}\n\n")
                ch_no += 1
        log.info(f"Generated VLC playlist: {VLC_OUTPUT} with {ch_no - 1} streams")
    except Exception as e:
        log.error(f"Error generating VLC playlist: {e}")

    # TiviMate playlist
    try:
        with open(TIVIMATE_OUTPUT, "w", encoding="utf-8") as f:
            f.write(header)
            ch_no = 1
            for key, event_data in urls.items():
                url = event_data.get("source")
                logo = event_data.get("logo", "https://i.gyazo.com/1c4aa937f5ea01b0f29bb27adb59884c.png")
                tvg_id = event_data.get("tvg-id", "Live.Event.us")
                sport_label = event_data.get("sport", "")
                event_name = event_data.get("event_name", "")
                event_date = event_data.get("event_date", "")

                if not url:
                    continue

                event_name = clean_event_name(event_name)
                tvg_name = f"[{sport_label}] {event_name} - {event_date} ({TAG})" if event_name else f"[{sport_label}] {event_date} ({TAG})"
                display_name = f"[{sport_label}] {event_date} ({TAG})"

                f.write(
                    f'#EXTINF:-1 tvg-chno="{ch_no}" tvg-id="{tvg_id}" tvg-name="{tvg_name}" '
                    f'tvg-logo="{logo}" group-title="Live Events",{display_name}\n'
                )
                f.write(
                    f"{url}|referer={REFERER}|origin={ORIGIN}|user-agent={USER_AGENT_ENCODED}\n\n"
                )
                ch_no += 1
        log.info(f"Generated TiviMate playlist: {TIVIMATE_OUTPUT} with {ch_no - 1} streams")
    except Exception as e:
        log.error(f"Error generating TiviMate playlist: {e}")


async def main() -> None:
    log.info("Starting SPFIT scraper")
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ],
            )
            try:
                await scrape(browser)
            finally:
                await browser.close()

        generate_playlists()
        log.info("Playlist generation completed")
        print("\n SPFIT Playlists generated successfully!")
        print(f"    VLC: {VLC_OUTPUT}")
        print(f"    TiviMate: {TIVIMATE_OUTPUT}")
        print(f"    Total streams: {len(urls)}")
    except Exception as e:
        log.error(f"Error in main execution: {e}")
        print(f"\n Error: {e}")
        raise


if __name__ == "__main__":
    asyncio.run(main())
