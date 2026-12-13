#!/usr/bin/env python3
"""
Loaded stock checker.

Reads product URLs from items.txt (next to this script), loads each product
page in Chrome, and records the stock status in an SQLite database. Whenever an
item is in stock its price is stored too.

Usage:
    python bodycam_stock.py                       # track everything in items.txt
    python bodycam_stock.py --once                # one pass over the list
    python bodycam_stock.py --interval 120        # check every 2 minutes
    python bodycam_stock.py --url <product-url>   # track a single URL instead
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

try:
    import winsound
except ImportError:  # non-Windows
    winsound = None

from playwright.sync_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ITEMS_FILE = SCRIPT_DIR / "items.txt"
DEFAULT_DB_FILE = SCRIPT_DIR / "stock.db"
DEFAULT_PRODUCT_URL = "https://www.loaded.com/bodycam-pc-steam"

IN_STOCK = "in_stock"
OUT_OF_STOCK = "out_of_stock"
UNKNOWN = "unknown"

ITEMS_TEMPLATE = """# One product per line.
# Full URLs or loaded.com slugs both work, e.g.:
#   https://www.loaded.com/bodycam-pc-steam
#   bodycam-pc-steam
# Lines starting with # are ignored.

https://www.loaded.com/bodycam-pc-steam
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    checked_at TEXT NOT NULL,
    state TEXT NOT NULL,
    price REAL,
    currency TEXT,
    http_status INTEGER,
    cf_cache TEXT,
    latency_seconds REAL
);

CREATE INDEX IF NOT EXISTS idx_checks_product_time
    ON checks(product_id, checked_at);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    observed_at TEXT NOT NULL,
    price REAL NOT NULL,
    currency TEXT
);

CREATE INDEX IF NOT EXISTS idx_price_history_product_time
    ON price_history(product_id, observed_at);
"""

COLOR = {
    "green": "\033[92m",
    "red": "\033[91m",
    "yellow": "\033[93m",
    "grey": "\033[90m",
    "bold": "\033[1m",
    "reset": "\033[0m",
}


@dataclass
class CheckResult:
    state: str
    name: str
    price: Optional[str]
    currency: Optional[str]
    http_status: Optional[int]
    cf_cache: Optional[str]
    latency: float
    stale: bool
    url: str


class ChallengeError(RuntimeError):
    """Cloudflare's interstitial did not clear."""


class WaitingRoomError(RuntimeError):
    """The shop put us in a queue instead of serving the product page."""


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=15)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self._product_ids: dict[str, int] = {}
        for product_id, url in self.conn.execute("SELECT id, url FROM products"):
            self._product_ids[url] = product_id

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def record(self, result: CheckResult) -> None:
        observed = datetime.now().astimezone().isoformat(timespec="seconds")
        price = to_float(result.price)
        with self.conn:
            product_id = self._upsert_product(result.url, result.name, observed)
            self.conn.execute(
                """
                INSERT INTO checks
                    (product_id, checked_at, state, price, currency,
                     http_status, cf_cache, latency_seconds)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    product_id,
                    observed,
                    result.state,
                    price,
                    result.currency,
                    result.http_status,
                    result.cf_cache,
                    round(result.latency, 3),
                ),
            )
            if result.state == IN_STOCK and price is not None:
                self.conn.execute(
                    """
                    INSERT INTO price_history (product_id, observed_at, price, currency)
                    VALUES (?, ?, ?, ?)
                    """,
                    (product_id, observed, price, result.currency),
                )

    def _upsert_product(self, url: str, name: str, seen_at: str) -> int:
        product_id = self._product_ids.get(url)
        if product_id is None:
            cursor = self.conn.execute(
                """
                INSERT INTO products (url, name, first_seen, last_seen)
                VALUES (?, ?, ?, ?)
                """,
                (url, name, seen_at, seen_at),
            )
            product_id = int(cursor.lastrowid)
            self._product_ids[url] = product_id
        else:
            self.conn.execute(
                """
                UPDATE products
                   SET name = CASE WHEN ? <> '' THEN ? ELSE name END,
                       last_seen = ?
                 WHERE id = ?
                """,
                (name, name, seen_at, product_id),
            )
        return product_id


def to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def enable_ansi() -> None:
    if os.name != "nt" or not sys.stdout.isatty():
        return
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def paint(text: str, color: str, enabled: bool) -> str:
    if not enabled:
        return text
    return f"{COLOR.get(color, '')}{text}{COLOR['reset']}"


def find_chrome() -> Optional[str]:
    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def chrome_user_agent(chrome_exe: Optional[str]) -> str:
    """Build a normal desktop UA that matches the installed Chrome version."""
    version = "159.0.0.0"
    if chrome_exe:
        app_dir = Path(chrome_exe).parent
        versions = [
            p.name
            for p in app_dir.iterdir()
            if p.is_dir() and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", p.name)
        ]
        if versions:
            version = sorted(versions, key=lambda v: tuple(map(int, v.split("."))))[-1]
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{version} Safari/537.36"
    )


def default_profile_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(base) / "bodycam-stock-checker" / "chrome-profile"


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_item(raw: str) -> Optional[str]:
    """Turn a line from items.txt into a full product URL."""
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    if re.match(r"^https?://", line, re.I):
        return line
    line = line.lstrip("/")
    if line.lower().startswith("www."):
        return f"https://{line}"
    if line.lower().startswith("loaded.com/"):
        return f"https://www.{line}"
    return f"https://www.loaded.com/{line}"


def unique_items(raw_items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in raw_items:
        url = normalize_item(raw)
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


def load_items(path: Path) -> list[str]:
    if not path.exists():
        path.write_text(ITEMS_TEMPLATE, encoding="utf-8")
        print(f"Created {path.name} with the default product; edit it to add more items.")
    text = path.read_text(encoding="utf-8-sig")
    return unique_items(text.splitlines())


def parse_product(html: str) -> dict[str, Any]:
    """Extract the schema.org Product block from the page."""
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


def availability_state(html: str, product: dict[str, Any]) -> str:
    # 1. Best signal: schema.org availability in the Product JSON-LD.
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

    # 2. Regex fallback for malformed / HTML-mangled JSON-LD.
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

    # 3. Visible page markers.
    lowered = html.lower()
    if 'id="notify-me"' in lowered or ">sold out<" in lowered:
        return OUT_OF_STOCK
    if 'id="product-addtocart-button"' in lowered and 'id="notify-me"' not in lowered:
        return IN_STOCK
    return UNKNOWN


def extract_price(html: str, product: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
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


def is_challenge(page) -> bool:
    title = (page.title() or "").lower()
    return (
        "just a moment" in title
        or "attention required" in title
        or "checking your browser" in title
    )


def is_waiting_room(page, html: str) -> bool:
    title = (page.title() or "").lower()
    if "waiting room" in title or "waitingroom" in page.url.lower():
        return True
    head = html[:6000].lower()
    return "cf-waiting-room" in head or "you are now in line" in head


class Monitor:
    def __init__(
        self,
        args: argparse.Namespace,
        items: list[str],
        db: Database,
        source_label: str,
    ) -> None:
        self.args = args
        self.items = items
        self.db = db
        self.source_label = source_label
        self.profile = Path(args.profile).expanduser()
        self.profile.mkdir(parents=True, exist_ok=True)
        self.ua = chrome_user_agent(find_chrome())
        self.color = args.color and sys.stdout.isatty()
        self.headless = not args.headed
        self._pw = None
        self._ctx = None
        self._page = None
        self._challenge_failures = 0
        self._db_warning_shown = False

    # ------------------------------------------------------------------ browser
    def start(self) -> None:
        self.stop()
        if self.args.verbose:
            print(f"starting Chrome ({'headless' if self.headless else 'visible'}) ...")
        self._pw = sync_playwright().start()
        kwargs: dict[str, Any] = {
            "user_data_dir": str(self.profile),
            "headless": self.headless,
            "user_agent": self.ua,
            "viewport": {"width": 1366, "height": 900},
            "locale": "en-GB",
            "timezone_id": "Europe/London",
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        chrome = find_chrome()
        if chrome:
            kwargs["channel"] = "chrome"
        try:
            self._ctx = self._pw.chromium.launch_persistent_context(**kwargs)
        except PlaywrightError as exc:
            if "Executable doesn't exist" in str(exc) or "executable" in str(exc).lower():
                raise SystemExit(
                    "Chrome was not found. Install Google Chrome, or run:\n"
                    "    python -m playwright install chromium\n"
                    "and re-run the checker."
                ) from exc
            raise
        self._ctx.set_default_timeout(self.args.timeout * 1000)
        self._ctx.route("**/*", self._route)
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._page.set_extra_http_headers(
            {"Cache-Control": "no-cache", "Pragma": "no-cache"}
        )

    def _route(self, route) -> None:
        """Skip images/media/fonts; they are irrelevant to stock status."""
        try:
            if route.request.resource_type in {"image", "media", "font"}:
                route.abort()
            else:
                route.continue_()
        except PlaywrightError:
            pass

    def stop(self) -> None:
        for closer in (lambda: self._ctx.close(), lambda: self._pw.stop()):
            try:
                closer()
            except Exception:
                pass
        self._ctx = None
        self._page = None
        self._pw = None

    def ensure_browser(self) -> None:
        if self._ctx is None or self._page is None or self._page.is_closed():
            self.start()

        # Cloudflare sometimes wants a visible browser to clear its challenge.
        if self.headless and self._challenge_failures >= 2:
            print(
                paint(
                    "Cloudflare is not clearing in headless mode; switching to a visible "
                    "browser window for this session.",
                    "yellow",
                    self.color,
                )
            )
            self.headless = False
            self.start()

    # ------------------------------------------------------------------ checking
    def fetch(self, product_url: str) -> CheckResult:
        assert self._page is not None
        page = self._page
        separator = "&" if "?" in product_url else "?"
        checked_url = f"{product_url}{separator}cb={int(time.time() * 1000)}"

        started = time.time()
        response = page.goto(
            checked_url,
            wait_until="domcontentloaded",
            timeout=self.args.timeout * 1000,
        )

        deadline = time.time() + 30
        while is_challenge(page):
            if time.time() >= deadline:
                raise ChallengeError("Cloudflare challenge did not clear")
            page.wait_for_timeout(1000)

        html = page.content()
        if is_waiting_room(page, html):
            raise WaitingRoomError("site is showing its waiting room")

        latency = time.time() - started
        status = response.status if response else None
        headers = response.headers if response else {}
        cf_cache = headers.get("cf-cache-status")
        stale = (cf_cache or "").upper() == "HIT"

        product = parse_product(html)
        state = availability_state(html, product)
        price, currency = extract_price(html, product)
        name = str(product.get("name") or "").strip()
        if not name:
            title = (page.title() or "").strip()
            name = re.sub(r"\s*\|\s*Loaded\s*$", "", title, flags=re.I).strip()
        if not name:
            name = product_url.rstrip("/").rsplit("/", 1)[-1]

        return CheckResult(
            state=state,
            name=name,
            price=price,
            currency=currency,
            http_status=status,
            cf_cache=cf_cache,
            latency=latency,
            stale=stale,
            url=product_url,
        )

    # ------------------------------------------------------------------ reporting
    def describe(self, result: CheckResult, index: int, total: int) -> str:
        if result.state == IN_STOCK:
            label = paint("IN STOCK", "green", self.color)
        elif result.state == OUT_OF_STOCK:
            label = paint("OUT OF STOCK", "red", self.color)
        else:
            label = paint("UNKNOWN", "yellow", self.color)

        price = ""
        if result.price:
            price = f"  {result.currency or ''} {result.price}".rstrip()

        meta = f"{result.latency:.1f}s"
        if result.http_status and result.http_status != 200:
            meta += f", HTTP {result.http_status}"
        if result.cf_cache:
            meta += f", cache {result.cf_cache}"
        if result.stale:
            meta += ", STALE CACHE"

        prefix = f"{index}/{total} " if total > 1 else ""
        return (
            f"[{now_text()}] {label:<12}  {prefix}{result.name}{price}  "
            f"{paint(f'({meta})', 'grey', self.color)}"
        )

    def save(self, result: CheckResult) -> None:
        try:
            self.db.record(result)
        except sqlite3.Error as exc:
            if not self._db_warning_shown:
                self._db_warning_shown = True
                print(
                    paint(
                        f"warning: could not write to the database: {exc}",
                        "yellow",
                        self.color,
                    )
                )

    # ------------------------------------------------------------------ alerts
    def alert(self, result: CheckResult) -> None:
        price = ""
        if result.price:
            price = f" for {result.currency or 'GBP'} {result.price}"
        message = f"{result.name} is IN STOCK{price} at Loaded."

        banner = "=" * 72
        print()
        print(paint(banner, "green", self.color))
        print(paint(f"  ***  {message}", "bold", self.color))
        print(paint(f"     {result.url}", "green", self.color))
        print(paint(banner, "green", self.color))
        print()

        if not self.args.no_sound:
            self.play_sound()
        if not self.args.no_toast and os.name == "nt":
            self.show_toast(message)
        if not self.args.no_open:
            try:
                webbrowser.open(result.url, new=2)
            except Exception:
                pass

    def play_sound(self) -> None:
        if not winsound:
            return
        try:
            for _ in range(3):
                winsound.Beep(1200, 250)
                winsound.Beep(1600, 250)
        except Exception:
            pass

    def show_toast(self, message: str) -> None:
        script = f"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$notify = New-Object System.Windows.Forms.NotifyIcon
$notify.Icon = [System.Drawing.SystemIcons]::Information
$notify.Visible = $true
$notify.ShowBalloonTip(15000, 'Loaded stock checker', {json.dumps(message)}, [System.Windows.Forms.ToolTipIcon]::Info)
Start-Sleep -Seconds 8
$notify.Dispose()
"""
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        try:
            subprocess.Popen(
                [
                    "powershell",
                    "-NoProfile",
                    "-WindowStyle",
                    "Hidden",
                    "-EncodedCommand",
                    encoded,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    # ------------------------------------------------------------------ loop
    def run(self) -> int:
        print(paint("Loaded stock checker", "bold", self.color))
        print(f"Items   : {len(self.items)} from {self.source_label}")
        for url in self.items:
            print(f"          {url}")
        print(
            f"Interval: {self.args.interval}s   "
            f"Mode: {'headless' if self.headless else 'visible'}   Profile: {self.profile}"
        )
        print(f"Database: {self.db.path}")
        print("Press Ctrl+C to stop.\n")

        previous: dict[str, str] = {}
        consecutive_errors = 0
        passes = 0

        while True:
            passes += 1
            pass_started = time.time()
            counts = {IN_STOCK: 0, OUT_OF_STOCK: 0, UNKNOWN: 0}
            pass_success = 0
            waiting_room = False

            if len(self.items) > 1:
                print(paint(f"--- pass {passes} ({len(self.items)} items) ---", "grey", self.color))

            for index, url in enumerate(self.items, 1):
                try:
                    self.ensure_browser()
                    result = self.fetch(url)
                    print(self.describe(result, index, len(self.items)))
                    self.save(result)

                    counts[result.state] += 1
                    pass_success += 1
                    consecutive_errors = 0
                    self._challenge_failures = 0

                    if result.state == IN_STOCK and previous.get(url) != IN_STOCK:
                        self.alert(result)
                    previous[url] = result.state

                    if self.args.exit_on_stock and result.state == IN_STOCK:
                        return 0

                except KeyboardInterrupt:
                    raise
                except ChallengeError as exc:
                    self._challenge_failures += 1
                    consecutive_errors += 1
                    print(
                        paint(
                            f"[{now_text()}] {url} - Cloudflare challenge not cleared "
                            f"(attempt {self._challenge_failures}): {exc}",
                            "yellow",
                            self.color,
                        )
                    )
                    if self._challenge_failures >= 4:
                        self.stop()
                        time.sleep(30)

                except WaitingRoomError:
                    consecutive_errors += 1
                    waiting_room = True
                    print(
                        paint(
                            f"[{now_text()}] {url} - site is showing its waiting room; "
                            "skipping the rest of this pass.",
                            "yellow",
                            self.color,
                        )
                    )
                    break

                except PlaywrightTimeoutError as exc:
                    consecutive_errors += 1
                    print(
                        paint(
                            f"[{now_text()}] {url} - page load timed out: {exc}",
                            "yellow",
                            self.color,
                        )
                    )
                    if consecutive_errors >= 3:
                        self.stop()

                except PlaywrightError as exc:
                    consecutive_errors += 1
                    print(
                        paint(
                            f"[{now_text()}] {url} - browser error: {exc}",
                            "yellow",
                            self.color,
                        )
                    )
                    self.stop()

                except Exception as exc:  # keep the monitor alive
                    consecutive_errors += 1
                    print(paint(f"[{now_text()}] {url} - error: {exc}", "yellow", self.color))
                    if self.args.verbose:
                        import traceback

                        traceback.print_exc()

                if index < len(self.items):
                    time.sleep(random.uniform(2, 4))

            if len(self.items) > 1:
                duration = time.time() - pass_started
                summary = (
                    f"pass {passes}: {counts[IN_STOCK]} in stock, "
                    f"{counts[OUT_OF_STOCK]} out of stock, "
                    f"{counts[UNKNOWN]} unknown ({duration:.1f}s)"
                )
                print(paint(summary, "grey", self.color))

            if self.args.once:
                if pass_success:
                    return 0
                if consecutive_errors >= 5:
                    print("Giving up after repeated errors.")
                    return 1
                time.sleep(5)
                continue

            if self.args.count and passes >= self.args.count:
                return 0

            delay = max(10.0, self.args.interval + random.uniform(-3, 3))
            if waiting_room:
                delay = max(delay, 30.0)
            if pass_success == 0:
                delay = min(300.0, max(delay, 30.0 * max(1, consecutive_errors)))
            time.sleep(delay)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Track stock and prices for products listed in items.txt "
            "(or URLs given with --url) and save them to SQLite."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--url",
        action="append",
        metavar="URL",
        help="track this product instead of items.txt (repeatable)",
    )
    parser.add_argument(
        "--items",
        default=str(DEFAULT_ITEMS_FILE),
        metavar="FILE",
        help="product list used when --url is not given",
    )
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB_FILE),
        metavar="FILE",
        help="SQLite database file",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=60,
        help="seconds between full passes over the list (20 minimum)",
    )
    parser.add_argument("--once", action="store_true", help="one pass over the list, then exit")
    parser.add_argument(
        "--count",
        type=int,
        default=0,
        help="stop after this many full passes (0 = keep going)",
    )
    parser.add_argument(
        "--exit-on-stock",
        action="store_true",
        help="stop as soon as any item is found in stock",
    )
    parser.add_argument("--headed", action="store_true", help="open a visible Chrome window")
    parser.add_argument("--profile", default=str(default_profile_dir()), help="Chrome profile directory")
    parser.add_argument("--timeout", type=int, default=60, help="page load timeout in seconds")
    parser.add_argument("--no-open", action="store_true", help="do not open a product page on alert")
    parser.add_argument("--no-sound", action="store_true", help="do not beep on alert")
    parser.add_argument("--no-toast", action="store_true", help="do not show a desktop notification")
    parser.add_argument("--no-color", dest="color", action="store_false", help="disable colored output")
    parser.add_argument("--test-alert", action="store_true", help="fire the alert once, then exit")
    parser.add_argument("--verbose", action="store_true", help="extra diagnostic output")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    if args.interval < 20:
        print("Polling faster than every 20 seconds is impolite; using 20 seconds.")
        args.interval = 20
    enable_ansi()

    if args.test_alert:
        first_url = unique_items(args.url or []) or [DEFAULT_PRODUCT_URL]
        db = Database(Path(args.db).expanduser())
        try:
            Monitor(args, [], db, "test").alert(
                CheckResult(
                    state=IN_STOCK,
                    name="Bodycam PC",
                    price="23.29",
                    currency="GBP",
                    http_status=200,
                    cf_cache="MISS",
                    latency=1.0,
                    stale=False,
                    url=first_url[0],
                )
            )
        finally:
            db.close()
        return 0

    if args.url:
        items = unique_items(args.url)
        source_label = "command line"
    else:
        items_path = Path(args.items).expanduser()
        try:
            items = load_items(items_path)
        except OSError as exc:
            print(f"Could not read {items_path}: {exc}")
            return 2
        source_label = str(items_path)
        if not items:
            print(f"No products found in {items_path}. Add one product URL per line.")
            return 2

    db_path = Path(args.db).expanduser()
    try:
        db = Database(db_path)
    except sqlite3.Error as exc:
        print(f"Could not open database {db_path}: {exc}")
        return 2

    monitor = Monitor(args, items, db, source_label)
    try:
        return monitor.run()
    except KeyboardInterrupt:
        print("\nStopped.")
        return 0
    finally:
        monitor.stop()
        db.close()


if __name__ == "__main__":
    sys.exit(main())
