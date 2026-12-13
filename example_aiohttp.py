"""Check Bodycam PC through a plain aiohttp session."""

import asyncio

import aiohttp

from loaded_client import LoadedChallengeError, equip_session, fetch_product


async def main() -> None:
    async with aiohttp.ClientSession() as session:
        info = await equip_session(session)
        print(f"equipped session: {info.cookie_count} cookies from {info.source}")
        print(f"user agent      : {info.user_agent}")

        try:
            snapshot = await fetch_product(session)
        except LoadedChallengeError:
            print("Cloudflare rejected the cached session; refreshing it...")
            await equip_session(session, force_refresh=True)
            snapshot = await fetch_product(session)

        print()
        print(f"product : {snapshot.name}")
        print(f"state   : {snapshot.state}")
        print(f"price   : {snapshot.currency} {snapshot.price}")
        print(f"http    : {snapshot.http_status}, cache {snapshot.cf_cache}, stale={snapshot.stale}")
        print(f"fetched : {snapshot.fetched_at}")


if __name__ == "__main__":
    asyncio.run(main())
