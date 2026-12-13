"""
aiohttp helpers for loaded.com.

The main entry point is ``equip_session``: give it an ``aiohttp.ClientSession``
and it adds the browser-style headers, cookies and response-header limits needed
to request loaded.com product pages.

Example
-------
    import asyncio
    import aiohttp
    from loaded_client import equip_session, fetch_product

    async def main():
        async with aiohttp.ClientSession() as session:
            await equip_session(session)
            snapshot = await fetch_product(session)
            print(snapshot.state, snapshot.price)

    asyncio.run(main())

Cookies are harvested once from a headless Chrome session and cached, so later
runs do not need to launch a browser. Pass ``cookies=...`` to skip the browser
entirely (for example with a Cookie header copied from your own browser).
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Union

import aiohttp
from yarl import URL

__all__ = [
    "DEFAULT_PRODUCT_URL",
    "IN_STOCK",
    "OUT_OF_STOCK",
    "UNKNOWN",
    "HarvestedSession",
    "LoadedChallengeError",
    "LoadedClientError",
    "LoadedHTTPError",
    "LoadedSessionInfo",
    "ProductSnapshot",
    "availability_state",
    "browser_headers",
    "default_user_agent",
    "equip_session",
    "extract_price",
    "fetch_product",
    "harvest_cookies",
    "normalize_cookies",
    "parse_product",
]

BASE_URL = "https://www.loaded.com"
DEFAULT_PRODUCT_URL = f"{BASE_URL}/bodycam-pc-steam"
DEFAULT_REFERER = f"{BASE_URL}/"

IN_STOCK = "in_stock"
OUT_OF_STOCK = "out_of_stock"
UNKNOWN = "unknown"

# loaded.com sends a Content-Security-Policy header over aiohttp's 8 KB default
# limit, so equip_session raises the limit on the session it is given.
MIN_HEADER_BYTES = 256 * 1024
DEFAULT_CACHE_MAX_AGE = 15 * 60


def _app_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.cache")
    return Path(base) / "loaded-stock-checker"


DEFAULT_PROFILE_DIR = _app_data_dir() / "aiohttp-profile"
DEFAULT_CACHE_FILE = _app_data_dir() / "aiohttp_session.json"

CookieInput = Union[str, Mapping[str, str], Iterable[Mapping[str, Any]]]


@dataclass(frozen=True)
class HarvestedSession:
    cookies: dict[str, str]
    user_agent: str
    harvested_at: float


@dataclass(frozen=True)
class LoadedSessionInfo:
    user_agent: str
    cookie_count: int
    source: str
    harvested_at: Optional[float] = None


@dataclass(frozen=True)
class ProductSnapshot:
    url: str
    name: str
    state: str
    price: Optional[float]
    currency: Optional[str]
    http_status: int
    cf_cache: Optional[str]
    stale: bool
    fetched_at: str


class LoadedClientError(RuntimeError):
    """Base error for the loaded.com client helpers."""


class LoadedChallengeError(LoadedClientError):
    """Cloudflare did not serve the real page."""


class LoadedHTTPError(LoadedClientError):
    def __init__(self, status: int, url: str, body_snippet: str = "") -> None:
        self.status = status
        self.url = url
        self.body_snippet = body_snippet
        super().__init__(f"loaded.com returned HTTP {status} for {url}")


# --------------------------------------------------------------------- cookies
def normalize_cookies(cookies: CookieInput) -> dict[str, str]:
    """Accept a Cookie header, a mapping, or Playwright-style cookie objects."""
    if isinstance(cookies, str):
        header = cookies.strip()
        if not header:
            return {}
        if header.lower().startswith("cookie:"):
            header = header.split(":", 1)[1]
        result: dict[str, str] = {}
        for part in header.split(";"):
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip()
            if name:
                result[name] = value.strip()
        return result

    if isinstance(cookies, Mapping):
        return {str(name): str(value) for name, value in cookies.items()}

    if isinstance(cookies, Iterable):
        result = {}
        for item in cookies:
            if not isinstance(item, Mapping):
                continue
            name = item.get("name")
            if not name:
                continue
            result[str(name)] = str(item.get("value", ""))
        return result

    raise TypeError(
        "cookies must be a Cookie header string, a mapping, or a list of "
        "{name, value} objects"
    )


def _cookie_is_relevant(cookie: Mapping[str, Any]) -> bool:
    domain = str(cookie.get("domain") or "").lstrip(".")
    return not domain or domain.endswith("loaded.com")


def _read_cookie_cache(
    path: Optional[Union[str, Path]],
    max_age: Optional[float],
) -> Optional[dict[str, Any]]:
    if path is None:
        return None
    cache_path = Path(path).expanduser()
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        cookies = data["cookies"]
        user_agent = data["user_agent"]
        saved_at = float(data["saved_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(cookies, dict) or not cookies or not isinstance(user_agent, str):
        return None
    if max_age is not None and time.time() - saved_at > max_age:
        return None
    return {"cookies": {str(k): str(v) for k, v in cookies.items()}, "user_agent": user_agent, "saved_at": saved_at}


def _write_cookie_cache(path: Optional[Union[str, Path]], harvested: HarvestedSession) -> None:
    if path is None:
        return
    cache_path = Path(path).expanduser()
    payload = {
        "saved_at": harvested.harvested_at,
        "user_agent": harvested.user_agent,
        "cookies": harvested.cookies,
    }
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = cache_path.with_name(cache_path.name + ".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(temporary, cache_path)
    except OSError:
        pass


# --------------------------------------------------------------------- headers
def _chrome_candidates() -> list[Path]:
    return [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]


def _find_chrome() -> Optional[Path]:
    for candidate in _chrome_candidates():
        if candidate.is_file():
            return candidate
    return None


def _chrome_version() -> str:
    chrome = _find_chrome()
    if chrome:
        versions = [
            p.name
            for p in chrome.parent.iterdir()
            if p.is_dir() and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", p.name)
        ]
        if versions:
            return sorted(versions, key=lambda v: tuple(map(int, v.split("."))))[-1]
    return "159.0.0.0"


def default_user_agent() -> str:
    """A desktop Chrome user agent matching the installed Chrome version."""
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{_chrome_version()} Safari/537.36"
    )


def _brotli_available() -> bool:
    for module in ("brotli", "brotlicffi"):
        try:
            __import__(module)
            return True
        except ImportError:
            continue
    return False


def browser_headers(user_agent: str) -> dict[str, str]:
    """Browser-like headers for a loaded.com product page request."""
    headers = {
        "User-Agent": user_agent,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,image/apng,*/*;q=0.8"
        ),
        "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate, br" if _brotli_available() else "gzip, deflate",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-User": "?1",
        "Referer": DEFAULT_REFERER,
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Priority": "u=0, i",
    }
    match = re.search(r"Chrome/(\d+)", user_agent)
    if match:
        major = match.group(1)
        headers["sec-ch-ua"] = f'"Chromium";v="{major}", "Not-A.Brand";v="99"'
        headers["sec-ch-ua-mobile"] = "?0"
        headers["sec-ch-ua-platform"] = '"Windows"'
    return headers


def _raise_header_limits(session: aiohttp.ClientSession) -> None:
    # These are the attributes aiohttp reads when building each response; the
    # site's CSP header is larger than the default 8 KB limit. aiohttp exposes
    # no public setter after the session has been created.
    for attribute in ("_max_field_size", "_max_line_size"):
        current = getattr(session, attribute, None)
        if not isinstance(current, int) or current < MIN_HEADER_BYTES:
            setattr(session, attribute, MIN_HEADER_BYTES)


# --------------------------------------------------------------------- harvest
async def harvest_cookies(
    *,
    profile_dir: Optional[Union[str, Path]] = None,
    headless: bool = True,
    start_url: str = DEFAULT_PRODUCT_URL,
    timeout: float = 60.0,
) -> HarvestedSession:
    """Load a page in Chrome and return the cookies set for loaded.com."""
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise LoadedClientError(
            "Playwright is required to harvest cookies. Install it with "
            "'python -m pip install playwright', or pass cookies=... directly."
        ) from exc

    profile = Path(profile_dir or DEFAULT_PROFILE_DIR).expanduser()
    profile.mkdir(parents=True, exist_ok=True)
    user_agent = default_user_agent()

    try:
        async with async_playwright() as playwright:
            launch_options: dict[str, Any] = {
                "user_data_dir": str(profile),
                "headless": headless,
                "user_agent": user_agent,
                "viewport": {"width": 1366, "height": 900},
                "locale": "en-GB",
                "timezone_id": "Europe/London",
                "args": ["--disable-blink-features=AutomationControlled"],
            }
            if _find_chrome():
                launch_options["channel"] = "chrome"
            context = await playwright.chromium.launch_persistent_context(**launch_options)
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(start_url, wait_until="domcontentloaded", timeout=timeout * 1000)
                deadline = time.monotonic() + 30
                while True:
                    title = ((await page.title()) or "").lower()
                    if not any(
                        marker in title
                        for marker in ("just a moment", "attention required", "checking your browser")
                    ):
                        break
                    if time.monotonic() >= deadline:
                        raise LoadedChallengeError(
                            "Cloudflare did not clear while harvesting cookies. "
                            "Try harvest_cookies(headless=False)."
                        )
                    await page.wait_for_timeout(1000)
                cookies = await context.cookies()
            finally:
                await context.close()
    except PlaywrightError as exc:
        if "executable" in str(exc).lower():
            raise LoadedClientError(
                "Chrome was not found. Install Google Chrome, or run "
                "'python -m playwright install chromium'."
            ) from exc
        raise

    cookie_map = {
        str(cookie["name"]): str(cookie.get("value", ""))
        for cookie in cookies
        if _cookie_is_relevant(cookie)
    }
    if not cookie_map:
        raise LoadedClientError("The browser session returned no loaded.com cookies.")

    return HarvestedSession(
        cookies=cookie_map,
        user_agent=user_agent,
        harvested_at=time.time(),
    )


# --------------------------------------------------------------------- session
async def equip_session(
    session: aiohttp.ClientSession,
    *,
    cookies: Optional[CookieInput] = None,
    user_agent: Optional[str] = None,
    harvest: bool = True,
    cache_file: Optional[Union[str, Path]] = DEFAULT_CACHE_FILE,
    cache_max_age: float = DEFAULT_CACHE_MAX_AGE,
    force_refresh: bool = False,
    profile_dir: Optional[Union[str, Path]] = None,
    headless: bool = True,
    start_url: str = DEFAULT_PRODUCT_URL,
    timeout: float = 60.0,
) -> LoadedSessionInfo:
    """
    Equip an aiohttp ClientSession with loaded.com cookies and headers.

    If ``cookies`` is omitted, a cached browser session is reused when it is
    younger than ``cache_max_age``; otherwise a headless Chrome session harvests
    fresh cookies. Pass ``cookies`` as a Cookie header string or mapping to skip
    browser automation completely.
    """
    if not isinstance(session, aiohttp.ClientSession):
        raise TypeError("equip_session() expects an aiohttp.ClientSession")

    source = "provided"
    harvested_at: Optional[float] = None
    cookie_input: Optional[CookieInput] = cookies

    if cookie_input is None:
        if not harvest:
            raise ValueError(
                "No cookies given. Pass cookies=... or allow harvest=True "
                "to fetch them from a browser."
            )

        cached = None if force_refresh else _read_cookie_cache(cache_file, cache_max_age)
        if cached is not None:
            cookie_input = cached["cookies"]
            source = "cache"
            harvested_at = cached["saved_at"]
            if user_agent is None:
                user_agent = cached["user_agent"]
        else:
            harvested = await harvest_cookies(
                profile_dir=profile_dir,
                headless=headless,
                start_url=start_url,
                timeout=timeout,
            )
            cookie_input = harvested.cookies
            source = "browser"
            harvested_at = harvested.harvested_at
            if user_agent is None:
                user_agent = harvested.user_agent
            _write_cookie_cache(cache_file, harvested)

    cookie_map = normalize_cookies(cookie_input)
    if not cookie_map:
        raise ValueError("No usable cookies were provided.")

    if user_agent is None:
        user_agent = default_user_agent()

    session.headers.update(browser_headers(user_agent))
    session.cookie_jar.update_cookies(
        cookie_map,
        response_url=URL(DEFAULT_REFERER),
    )
    _raise_header_limits(session)

    return LoadedSessionInfo(
        user_agent=user_agent,
        cookie_count=len(cookie_map),
        source=source,
        harvested_at=harvested_at,
    )


# --------------------------------------------------------------------- parsing
def parse_product(html: str) -> dict[str, Any]:
    """Extract the schema.org Product block from a product page."""
    normalized = html.replace("\\/", "/")
    pattern = re.compile(
        r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>',
        re.S | re.I,
    )
    for match in pattern.finditer(normalized):
        raw = match.group(1).strip()
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        objects = data if isinstance(data, list) else [data]
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            obj_type = obj.get("@type")
            types = obj_type if isinstance(obj_type, list) else [obj_type]
            if "Product" in types:
                return obj
    return {}


def availability_state(html: str, product: Optional[dict[str, Any]] = None) -> str:
    """Map the page's schema.org availability (or visible markers) to a state."""
    if product is None:
        product = parse_product(html)

    offers = product.get("offers")
    if isinstance(offers, dict):
        offers = [offers]
    if isinstance(offers, list):
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            availability = str(offer.get("availability") or "")
            if availability:
                kind = availability.rstrip("/").rsplit("/", 1)[-1].lower()
                if kind in {"instock", "limitedavailability", "onlineonly", "preorder"}:
                    return IN_STOCK
                if kind in {"outofstock", "soldout", "discontinued"}:
                    return OUT_OF_STOCK

    match = re.search(
        r'"availability"\s*:\s*"https?://schema\.org/([A-Za-z]+)"',
        html.replace("\\/", "/"),
    )
    if match:
        kind = match.group(1).lower()
        if kind in {"instock", "limitedavailability", "preorder"}:
            return IN_STOCK
        if kind in {"outofstock", "soldout", "discontinued"}:
            return OUT_OF_STOCK

    lowered = html.lower()
    if 'id="notify-me"' in lowered or ">sold out<" in lowered:
        return OUT_OF_STOCK
    if 'id="product-addtocart-button"' in lowered and 'id="notify-me"' not in lowered:
        return IN_STOCK
    return UNKNOWN


def extract_price(
    html: str,
    product: Optional[dict[str, Any]] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Return ``(price, currency)`` from the page's structured data."""
    if product is None:
        product = parse_product(html)

    offers = product.get("offers")
    if isinstance(offers, dict):
        offers = [offers]
    if isinstance(offers, list) and offers and isinstance(offers[0], dict):
        price = offers[0].get("price")
        currency = offers[0].get("priceCurrency")
        if price is not None:
            return str(price), str(currency or "GBP")

    match = re.search(r'itemprop="price"\s+content="([^"]+)"', html)
    if match:
        currency_match = re.search(r'itemprop="priceCurrency"\s+content="([^"]+)"', html)
        return match.group(1), currency_match.group(1) if currency_match else "GBP"
    return None, None


def _to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


# --------------------------------------------------------------------- fetching
async def fetch_product(
    session: aiohttp.ClientSession,
    url: str = DEFAULT_PRODUCT_URL,
    *,
    timeout: float = 60.0,
    cache_bust: bool = True,
) -> ProductSnapshot:
    """
    GET a product page through an equipped session and parse its stock status.

    Raises ``LoadedChallengeError`` when Cloudflare rejects the request; call
    ``equip_session(session, force_refresh=True)`` and try again in that case.
    """
    request_url = url
    if cache_bust:
        separator = "&" if "?" in url else "?"
        request_url = f"{url}{separator}cb={int(time.time() * 1000)}"

    try:
        async with session.get(
            request_url,
            timeout=aiohttp.ClientTimeout(total=timeout),
            allow_redirects=True,
        ) as response:
            status = response.status
            headers = response.headers
            body = await response.text()
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise LoadedClientError(f"Request to {url} failed: {exc}") from exc

    cf_cache = headers.get("cf-cache-status")
    stale = (cf_cache or "").upper() == "HIT"

    if (
        status in {403, 503}
        or headers.get("cf-mitigated", "").lower() == "challenge"
        or "just a moment" in body[:8000].lower()
    ):
        raise LoadedChallengeError(
            f"Cloudflare did not serve {url} (HTTP {status}). Refresh the session "
            "with equip_session(session, force_refresh=True) or pass fresh cookies."
        )
    if status != 200:
        raise LoadedHTTPError(status, url, body[:400])

    product = parse_product(body)
    state = availability_state(body, product)
    price_text, currency = extract_price(body, product)
    name = str(product.get("name") or "").strip()
    if not name:
        name = url.rstrip("/").rsplit("/", 1)[-1]

    return ProductSnapshot(
        url=url,
        name=name,
        state=state,
        price=_to_float(price_text),
        currency=currency,
        http_status=status,
        cf_cache=cf_cache,
        stale=stale,
        fetched_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )
