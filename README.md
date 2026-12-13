# Loaded stock checker

Tracks stock and prices for a list of products on [loaded.com](https://www.loaded.com)
and saves everything to SQLite.

It loads each real product page in Chrome (headless by default), so the shop's
Cloudflare checks are handled the same way a normal browser would. Stock is read
from the page's own `schema.org` product data (`InStock` / `OutOfStock`), with the
visible "Sold Out" / "Notify me" block as a fallback. When an item is in stock,
its price is written to a `price_history` table.

## Requirements

- Windows
- Python 3.10+
- Google Chrome installed
- Install the dependencies:

```powershell
python -m pip install -r requirements.txt
```

No browser download is needed — the script uses your installed Chrome.

## The product list

Edit `items.txt`, which sits next to `bodycam_stock.py`:

```
# One product per line.
# Full URLs or loaded.com slugs both work.
https://www.loaded.com/bodycam-pc-steam
bonefield-bodycam-horror-pc-steam
```

Blank lines and lines starting with `#` are ignored. Duplicates are removed.

If `items.txt` does not exist, running the program creates it with the Bodycam
product as a starting example.

## Run

```powershell
cd "$env:USERPROFILE\Desktop\bodycam-stock-checker"
python bodycam_stock.py
```

Or double-click `run.bat`.

With no arguments it reads `items.txt`, checks every item, and repeats every 60
seconds. Each check is stored in `stock.db`. When an item flips to in stock it:

- prints a banner,
- beeps,
- shows a Windows notification,
- opens that product page in your default browser.

Press `Ctrl+C` to stop.

### Common options

| Option | Meaning |
| --- | --- |
| `--once` | One pass over the list, then exit. |
| `--count 5` | Stop after 5 full passes over the list. |
| `--interval 120` | Seconds between passes (minimum 20). |
| `--exit-on-stock` | Stop as soon as any listed item is in stock. |
| `--url URL` | Track this URL instead of `items.txt` (repeatable). |
| `--items FILE` | Use a different product list file. |
| `--db FILE` | Use a different SQLite database file. |
| `--headed` | Show the Chrome window instead of running hidden. |
| `--no-open` | Don't open the browser on an alert. |
| `--no-sound` | Don't beep. |
| `--no-toast` | Don't show the desktop notification. |
| `--test-alert` | Fire the alert once so you can test notification/sound. |

Examples:

```powershell
# Check the whole list once
python bodycam_stock.py --once

# Quiet monitor: no popup, no sound, every 2 minutes
python bodycam_stock.py --interval 120 --no-open --no-sound

# One-off check of a specific product
python bodycam_stock.py --url https://www.loaded.com/bodycam-pc-steam --once
```

## Library use (aiohttp)

`loaded_client.py` is a small async library for using loaded.com from your own
code. Its main function takes an `aiohttp.ClientSession` and equips it with the
browser-style headers, loaded.com cookies, and response-header limit the site
needs:

```python
import asyncio

import aiohttp

from loaded_client import LoadedChallengeError, equip_session, fetch_product


async def main():
    async with aiohttp.ClientSession() as session:
        info = await equip_session(session)
        print(f"equipped with {info.cookie_count} cookies from {info.source}")

        try:
            snapshot = await fetch_product(session)
        except LoadedChallengeError:
            await equip_session(session, force_refresh=True)
            snapshot = await fetch_product(session)

        print(snapshot.name, snapshot.state, snapshot.currency, snapshot.price)


asyncio.run(main())
```

How it fits together:

- `equip_session(session)` adds the User-Agent, Accept/Sec-Fetch headers, client
  hints and cookies. On first use it harvests cookies from a short headless
  Chrome session and caches them in
  `%LOCALAPPDATA%\loaded-stock-checker\aiohttp_session.json`; later calls reuse
  the cache for 15 minutes. The cache holds session cookies, so keep it private.
- It also raises aiohttp's 8 KB response-header limit. The site's
  `Content-Security-Policy` header is larger than that, so a default session
  would fail with a header-size error.
- `fetch_product(session, url)` appends a cache-busting parameter, checks for
  Cloudflare/HTTP errors, and returns a `ProductSnapshot` with `state`, `price`,
  `currency`, `http_status` and `cf_cache`.
- If you already have cookies, pass them directly and no browser is launched:

```python
await equip_session(
    session,
    cookies="cf_clearance=...; geoipcountrycode=GB",
    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) ... Chrome/159.0.0.0 Safari/537.36",
)
```

Use the same User-Agent the cookies came from — Cloudflare clearance is tied to
it.

Run the bundled example:

```powershell
python example_aiohttp.py
```

Run the unit tests:

```powershell
python -m unittest discover -s tests -v
```

## SQLite database

By default the data lives in `stock.db` next to the script. Tables:

- `products` — id, url, name, first_seen, last_seen
- `checks` — every check: product_id, checked_at, state, price, currency,
  http_status, cf_cache, latency_seconds
- `price_history` — one row per in-stock observation: product_id, observed_at,
  price, currency

Because `price_history` is only written when the item is in stock, it is the
table to query for a price series.

Useful queries (run with `sqlite3 stock.db`, DB Browser for SQLite, etc.):

```sql
-- Latest known status for each product
SELECT p.name, c.checked_at, c.state, c.price, c.currency
FROM checks c
JOIN products p ON p.id = c.product_id
WHERE c.id IN (SELECT MAX(id) FROM checks GROUP BY product_id);

-- Every recorded in-stock price
SELECT p.name, h.observed_at, h.price, h.currency
FROM price_history h
JOIN products p ON p.id = h.product_id
ORDER BY h.observed_at DESC;

-- Price history for one product
SELECT h.observed_at, h.price, h.currency
FROM price_history h
JOIN products p ON p.id = h.product_id
WHERE p.url = 'https://www.loaded.com/bodycam-pc-steam'
ORDER BY h.observed_at;
```

## Sample output

```
Loaded stock checker
Items   : 2 from C:\Users\you\Desktop\bodycam-stock-checker\items.txt
          https://www.loaded.com/bodycam-pc-steam
          https://www.loaded.com/bonefield-bodycam-horror-pc-steam
Interval: 60s   Mode: headless   Profile: C:\Users\you\AppData\Local\bodycam-stock-checker\chrome-profile
Database: C:\Users\you\Desktop\bodycam-stock-checker\stock.db
Press Ctrl+C to stop.

--- pass 1 (2 items) ---
[2026-12-13 15:51:53] OUT OF STOCK  1/2 Bodycam PC  GBP 23.29  (2.5s, cache MISS)
[2026-12-13 15:51:58] IN STOCK      2/2 BoneField: Bodycam Horror PC  GBP 3.79  (2.3s, cache MISS)

========================================================================
  ***  BoneField: Bodycam Horror PC is IN STOCK for GBP 3.79 at Loaded.
     https://www.loaded.com/bonefield-bodycam-horror-pc-steam
========================================================================

pass 1: 1 in stock, 1 out of stock, 0 unknown (7.7s)
```

## How it avoids stale data

Each request appends a unique `cb=` query parameter and sends no-cache headers,
so Cloudflare's edge cache is bypassed (`cache MISS`) and the status comes from
the shop's live page rather than a cached copy.

## Notes

- The Chrome profile is kept in
  `%LOCALAPPDATA%\bodycam-stock-checker\chrome-profile` so Cloudflare clearance and
  the shop's cookies persist between runs.
- If Cloudflare refuses to clear in headless mode, the script automatically
  reopens Chrome visibly for that session. If that still fails, run once with
  `--headed`, solve the check manually, then restart normally.
- A 60 second interval between passes is plenty and keeps the load on the shop
  negligible. Please don't hammer the site.
- The database is ignored by Git; it contains your local check history.
- Status at the time of writing (13 Dec 2026): Bodycam PC is **out of stock**.
