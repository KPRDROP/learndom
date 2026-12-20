#!/usr/bin/env python3

import asyncio
import base64
import re
from functools import partial
from urllib.parse import urljoin
from datetime import datetime, timezone

from playwright.async_api import Browser, Page, TimeoutError, async_playwright
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from utils import Cache, Event, Time, get_logger, leagues, network

log = get_logger(__name__)

urls: dict[str, dict[str, str | float]] = {}

TAG = "SPFIT"

CACHE_FILE = Cache(TAG, exp=28_800)

BASE_URL = "https://streamseast.team"

# Output files
VLC_OUTPUT = "spfit_vlc.m3u8"
TIVIMATE_OUTPUT = "spfit_tivimate.m3u8"

# Headers
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
USER_AGENT_ENCODED = "Mozilla%2F5.0%20(Windows%20NT%2010.0%3B%20Win64%3B%20x64)%20AppleWebKit%2F537.36%20(KHTML%2C%20like%20Gecko)%20Chrome%2F120.0.0.0%20Safari%2F537.36"
REFERER = "https://sportsembed.store/"
ORIGIN = "https://sportsembed.store"

# Sport categories (paths matching the new site).
# Provide fallback paths so a missing category doesn't kill the scrape.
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

# Map data-spn values to sport categories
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


def decode_stream_url(encoded_b64: str) -> str | None:
    try:
        decoded = base64.b64decode(encoded_b64).decode("utf-8", errors="ignore")
        reversed_url = decoded[::-1].strip()
        if reversed_url.startswith("http://") or reversed_url.startswith("https://"):
            return reversed_url
        return None
    except Exception:
        return None


async def process_event(
    url: str,
    url_num: int,
    page: Page,
    sport: str,
    event_name: str,
) -> tuple[str | None, str | None, str | None]:
    """Process a single event page, return (event_name, referer, stream_url)."""
    try:
        resp = await page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=15_000,
        )

        if not resp or resp.status != 200:
            log.error(f"URL {url_num}) Status Code: {resp.status if resp else 'None'}")
            return (event_name, None, None)

        # Give the player script time to execute and inject STREAM_URL
        await asyncio.sleep(1.5)

        # Get full DOM source (includes inline <script> content)
        page_source = await page.content()

        # Primary pattern: STREAM_URL = atob("...")
        primary = re.compile(
            r'STREAM_URL\s*=\s*atob\(\s*["\']([A-Za-z0-9+/=]+)["\']\s*\)'
        )
        for encoded in primary.findall(page_source):
            stream_url = decode_stream_url(encoded)
            if stream_url:
                log.info(f"URL {url_num}) Decoded STREAM_URL: {stream_url}")
                return (event_name, url, stream_url)

        # Fallback: any atob("...") on the page
        fallback = re.compile(r'atob\(\s*["\']([A-Za-z0-9+/=]+)["\']\s*\)')
        for encoded in fallback.findall(page_source):
            stream_url = decode_stream_url(encoded)
            if stream_url and ".m3u8" in stream_url:
                log.info(f"URL {url_num}) Decoded atob(): {stream_url}")
                return (event_name, url, stream_url)

        # Last-resort: scan for a base64 blob that decodes to a URL
        b64_blob = re.compile(r'["\']([A-Za-z0-9+/=]{40,})["\']')
        for encoded in b64_blob.findall(page_source):
            stream_url = decode_stream_url(encoded)
            if stream_url and ".m3u8" in stream_url:
                log.info(f"URL {url_num}) Decoded fallback blob: {stream_url}")
                return (event_name, url, stream_url)

        log.warning(f"URL {url_num}) No decodable stream URL found")
        return (event_name, url, None)

    except Exception as e:
        log.warning(f"URL {url_num}) Error: {str(e)[:100]}")
        return (event_name, None, None)


def clean_event_name(event_name: str) -> str:
    """Clean event name."""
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
    """Ensure a datetime is timezone-aware (UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


async def _fetch_category(urls_list: list[str]) -> tuple[object | None, str | None]:
    """Try each fallback URL in order; return (html_response, resolved_url)."""
    for u in urls_list:
        try:
            html = await network.request(u, log=log)
            if html and html.content:
                return html, u
        except Exception as e:
            log.debug(f"Category fetch failed for {u}: {e}")
            continue
    return None, None


async def get_events(cached_links: set[str]) -> list[Event]:
    """Fetch all sport category pages, parse events from data-spn / data-q / href."""
    now = _to_aware(Time.rn().to_pydatetime() if hasattr(Time.rn(), "to_pydatetime") else Time.rn())

    # Fetch all categories concurrently (each category may have fallbacks)
    cat_tasks = [
        _fetch_category(urls_list)
        for urls_list in SPORT_URLS.values()
    ]
    cat_results = await asyncio.gather(*cat_tasks, return_exceptions=True)

    soups: list[tuple[HTMLParser, str, str]] = []  # (soup, url, sport)
    for sport, result in zip(SPORT_URLS.keys(), cat_results):
        if isinstance(result, Exception) or result is None:
            continue
        html, resolved_url = result
        if not html or not resolved_url:
            log.warning(f"Category '{sport}' unavailable (all URLs failed)")
            continue
        try:
            soups.append((HTMLParser(html.content), resolved_url, sport))
        except Exception as e:
            log.warning(f"Category '{sport}' parse error: {e}")

    events: list[Event] = []

    if not soups:
        return events

    # Time window: 6h before → 12h after (all timezone-aware UTC)
    start_dt = now.replace(microsecond=0) + __import__("datetime").timedelta(hours=-6)
    end_dt = now.replace(microsecond=0) + __import__("datetime").timedelta(hours=12)

    for soup, url, default_sport in soups:
        # Event links: <a href="/match/..." data-spn="..." data-q="...">
        for event in soup.css('a[href*="/match/"]'):
            href = event.attributes.get("href")
            if not href:
                continue

            link = urljoin(BASE_URL, href)
            if link in cached_links:
                continue

            # Sport from data-spn (fallback to category default)
            spn = (event.attributes.get("data-spn") or "").lower().strip()
            sport = SPN_TO_SPORT.get(spn, default_sport)

            # Event name from data-q, fallback to title / text
            raw_name = (
                event.attributes.get("data-q")
                or event.attributes.get("title")
                or event.text(strip=True)
            )
            event_name = clean_event_name(raw_name)
            if not event_name or len(event_name) < 3:
                continue

            # Timestamp from data-ts (Unix seconds), else now
            data_ts = event.attributes.get("data-ts")
            has_ts = bool(data_ts and data_ts.lstrip("-").isdigit())
            if has_ts:
                event_dt = datetime.fromtimestamp(int(data_ts), tz=timezone.utc)
            else:
                event_dt = now

            # Time filter (only apply if a real timestamp existed)
            if has_ts and not (start_dt <= event_dt <= end_dt):
                continue

            events.append(
                Event(
                    sport=sport,
                    link=link,
                    timestamp=event_dt.timestamp(),
                )
            )
            # Stash the name on the Event instance so scrape() can reuse it
            try:
                setattr(events[-1], "name", event_name)
            except Exception:
                pass

    # Deduplicate by link, preferring entries with a name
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

                    key = f"[{ev.sport}] {name} ({TAG})"

                    entry = {
                        "source": source,
                        "logo": logo,
                        "refer": referer,
                        "timestamp": ev.timestamp,
                        "tvg-id": tvg_id or "Live.Event.us",
                        "link": ev.link,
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
    """Generate VLC and TiviMate playlist files from collected events."""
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
            for event_name, event_data in urls.items():
                url = event_data.get("source")
                logo = event_data.get(
                    "logo",
                    "https://i.gyazo.com/1c4aa937f5ea01b0f29bb27adb59884c.png",
                )
                tvg_id = event_data.get("tvg-id", "Live.Event.us")
                if not url:
                    continue

                clean_name = clean_event_name(event_name)

                f.write(
                    f'#EXTINF:-1 tvg-chno="{ch_no}" tvg-id="{tvg_id}" tvg-name="{clean_name}" '
                    f'tvg-logo="{logo}" group-title="Live Events",{clean_name}\n'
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
            for event_name, event_data in urls.items():
                url = event_data.get("source")
                logo = event_data.get(
                    "logo",
                    "https://i.gyazo.com/1c4aa937f5ea01b0f29bb27adb59884c.png",
                )
                tvg_id = event_data.get("tvg-id", "Live.Event.us")
                if not url:
                    continue

                clean_name = clean_event_name(event_name)

                f.write(
                    f'#EXTINF:-1 tvg-chno="{ch_no}" tvg-id="{tvg_id}" tvg-name="{clean_name}" '
                    f'tvg-logo="{logo}" group-title="Live Events",{clean_name}\n'
                )
                f.write(
                    f"{url}|referer={REFERER}|origin={ORIGIN}|user-agent={USER_AGENT_ENCODED}\n\n"
                )

                ch_no += 1

        log.info(f"Generated TiviMate playlist: {TIVIMATE_OUTPUT} with {ch_no - 1} streams")
    except Exception as e:
        log.error(f"Error generating TiviMate playlist: {e}")


async def main() -> None:
    """Main entry point."""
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
