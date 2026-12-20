#!/usr/bin/env python3

import asyncio
import base64
import re
from functools import partial
from urllib.parse import urljoin
from datetime import datetime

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

# Sport categories (paths matching the new site)
SPORT_URLS = {
    sport: urljoin(BASE_URL, sport.lower())
    for sport in [
        "Soccer",
        "NBA",
        "NFL",
        "NHL",
        "MLB",
        "UFC",
        "Boxing",
        "F1",
    ]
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
}


def decode_stream_url(encoded_b64: str) -> str | None:
    """
    Decode the player source code's Base64 string:
    1. Base64 decode
    2. Reverse the string
    Returns the correct m3u8 URL.
    """
    try:
        # Base64 decode
        decoded = base64.b64decode(encoded_b64).decode("utf-8", errors="ignore")
        # Reverse the string
        reversed_url = decoded[::-1]
        # Validate it's an http(s) URL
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
    """Process a single event page, return (event_name, iframe_src, stream_url)."""
    nones = None, None

    try:
        resp = await page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=15_000,
        )

        if not resp or resp.status != 200:
            log.error(f"URL {url_num}) Status Code: {resp.status if resp else 'None'}")
            return (event_name, *nones)

        # Wait a moment for JS to execute and player source code to be inserted
        await asyncio.sleep(2)

        # Get full page source code (including dynamically inserted script content)
        page_source = await page.content()

        # Strategy 1: Find atob("...") pattern directly
        atob_pattern = re.compile(r'atob\(["\']([A-Za-z0-9+/=]+)["\']\)')
        matches = atob_pattern.findall(page_source)

        for encoded in matches:
            stream_url = decode_stream_url(encoded)
            if stream_url:
                log.info(f"URL {url_num}) Decoded stream: {stream_url[:80]}")
                return (event_name, url, stream_url)

        # Strategy 2: Find STREAM_URL = ... atob(...) pattern (as in the sample)
        stream_url_pattern = re.compile(
            r'STREAM_URL\s*=\s*atob\(["\']([A-Za-z0-9+/=]+)["\']\)'
        )
        matches = stream_url_pattern.findall(page_source)

        for encoded in matches:
            stream_url = decode_stream_url(encoded)
            if stream_url:
                log.info(f"URL {url_num}) Decoded stream (STREAM_URL): {stream_url[:80]}")
                return (event_name, url, stream_url)

        # Strategy 3: Find any Base64-like long string, attempt decode
        b64_pattern = re.compile(r'["\']([A-Za-z0-9+/=]{40,})["\']')
        for encoded in b64_pattern.findall(page_source):
            stream_url = decode_stream_url(encoded)
            if stream_url and ".m3u8" in stream_url:
                log.info(f"URL {url_num}) Decoded stream (fallback): {stream_url[:80]}")
                return (event_name, url, stream_url)

        log.warning(f"URL {url_num}) No decodable stream URL found")
        return (event_name, url, None)

    except Exception as e:
        log.warning(f"URL {url_num}) Error: {str(e)[:100]}")
        return (event_name, *nones)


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


async def get_events(cached_links: set[str]) -> list[Event]:
    """Fetch all sport category pages, parse events from data-spn / data-q / href."""
    now = Time.rn()

    tasks = [network.request(url, log=log) for url in SPORT_URLS.values()]
    results = await asyncio.gather(*tasks)

    events: list[Event] = []

    if not (
        soups := [(HTMLParser(html.content), html.url) for html in results if html]
    ):
        return events

    # Time window: 6 hours before to 12 hours after
    start_dt = now.delta(hours=-6)
    end_dt = now.delta(hours=12)

    for soup, url in soups:
        # Determine sport category: prefer data-spn, fallback to URL
        default_sport = next(
            (k for k, v in SPORT_URLS.items() if v == url), "Live Event"
        )

        # New site structure: <a class="gm ..." href="/match/..." data-spn="..." data-q="...">
        # Also try generic a[href^="/match/"]
        for event in soup.css('a[href^="/match/"]'):
            href = event.attributes.get("href")
            if not href:
                continue

            link = urljoin(BASE_URL, href)
            if link in cached_links:
                continue

            # Get sport from data-spn
            spn = (event.attributes.get("data-spn") or "").lower().strip()
            sport = SPN_TO_SPORT.get(spn, default_sport)

            # Get event name from data-q, fallback to title or text
            event_name = (
                event.attributes.get("data-q")
                or event.attributes.get("title")
                or event.text(strip=True)
            )
            event_name = clean_event_name(event_name)

            if not event_name or len(event_name) < 3:
                continue

            # Try to get timestamp from data-ts attribute
            data_ts = event.attributes.get("data-ts")
            if data_ts and data_ts.isdigit():
                event_dt = datetime.fromtimestamp(int(data_ts))
            else:
                # No timestamp: use current time as fallback (include it)
                event_dt = now

            # Time filter (only if timestamp is available)
            if data_ts and data_ts.isdigit():
                if not start_dt <= event_dt <= end_dt:
                    continue

            events.append(
                Event(
                    sport=sport,
                    link=link,
                    timestamp=event_dt.timestamp(),
                    name=event_name,  # Store name for later use
                )
            )

    # Deduplicate
    seen_links = set()
    unique_events = []
    for ev in events:
        if ev.link not in seen_links:
            seen_links.add(ev.link)
            unique_events.append(ev)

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
                    # Use event name stored during get_events
                    event_name = getattr(ev, "name", f"Event {i}")

                    handler = partial(
                        process_event,
                        url=ev.link,
                        url_num=i,
                        page=page,
                        sport=ev.sport,
                        event_name=event_name,
                    )

                    name, ifr_src, source = await network.safe_process(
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
                        "refer": ifr_src,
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

    ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    header = (
        f'#EXTM3U x-tvg-url="https://epgshare01.online/epgshare01/epg_ripper_ALL_SOURCES1.xml.gz"\n'
        f"# Last Updated: {ts}\n"
        f"# Total Streams: {len(urls)}\n\n"
    )

    # Generate VLC playlist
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

    # Generate TiviMate playlist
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
    """Main function to run the scraper and generate playlists."""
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
