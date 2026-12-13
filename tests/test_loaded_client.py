import unittest

import aiohttp
from yarl import URL

import loaded_client as lc

IN_STOCK_HTML = """
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Product","name":"Bodycam PC",
 "offers":{"@type":"Offer","priceCurrency":"GBP","price":23.29,
           "availability":"https://schema.org/InStock"}}
</script>
"""

OUT_OF_STOCK_HTML = """
<script type="application/ld+json">
{"@context":"https:\\/\\/schema.org","@type":"Product","name":"Bodycam PC",
 "offers":[{"@type":"Offer","priceCurrency":"GBP","price":"23.29",
            "availability":"https:\\/\\/schema.org\\/OutOfStock"}]}
</script>
"""

VISIBLE_OUT_OF_STOCK = """
<div class="add-to-form"><span class="bg-red">Sold Out</span>
<span id="notify-me">Notify me when this product is back in stock</span></div>
"""

VISIBLE_IN_STOCK = """
<form id="product_addtocart_form"><button id="product-addtocart-button">Add</button></form>
"""

FALLBACK_PRICE = """
<div itemprop="offers" itemscope itemtype="http://schema.org/Offer">
  <meta itemprop="price" content="19.99">
  <meta itemprop="priceCurrency" content="GBP">
</div>
"""


class ParsingTests(unittest.TestCase):
    def test_in_stock_jsonld(self) -> None:
        product = lc.parse_product(IN_STOCK_HTML)
        self.assertEqual(product["name"], "Bodycam PC")
        self.assertEqual(lc.availability_state(IN_STOCK_HTML), lc.IN_STOCK)
        self.assertEqual(lc.extract_price(IN_STOCK_HTML), ("23.29", "GBP"))

    def test_out_of_stock_with_escaped_slashes(self) -> None:
        product = lc.parse_product(OUT_OF_STOCK_HTML)
        self.assertEqual(product["name"], "Bodycam PC")
        self.assertEqual(lc.availability_state(OUT_OF_STOCK_HTML), lc.OUT_OF_STOCK)
        self.assertEqual(lc.extract_price(OUT_OF_STOCK_HTML), ("23.29", "GBP"))

    def test_visible_markers(self) -> None:
        self.assertEqual(lc.availability_state(VISIBLE_OUT_OF_STOCK), lc.OUT_OF_STOCK)
        self.assertEqual(lc.availability_state(VISIBLE_IN_STOCK), lc.IN_STOCK)

    def test_price_fallback(self) -> None:
        self.assertEqual(lc.extract_price(FALLBACK_PRICE), ("19.99", "GBP"))

    def test_unknown_page(self) -> None:
        self.assertEqual(lc.availability_state("<html><body>hello</body></html>"), lc.UNKNOWN)


class CookieTests(unittest.TestCase):
    def test_cookie_header(self) -> None:
        parsed = lc.normalize_cookies("Cookie: cf_clearance=abc; geoipcountrycode=GB")
        self.assertEqual(parsed, {"cf_clearance": "abc", "geoipcountrycode": "GB"})

    def test_mapping(self) -> None:
        self.assertEqual(lc.normalize_cookies({"a": "1"}), {"a": "1"})

    def test_playwright_objects(self) -> None:
        parsed = lc.normalize_cookies(
            [
                {"name": "a", "value": "1", "domain": ".loaded.com"},
                {"name": "b", "value": "2", "domain": "www.loaded.com"},
            ]
        )
        self.assertEqual(parsed, {"a": "1", "b": "2"})

    def test_invalid_type(self) -> None:
        with self.assertRaises(TypeError):
            lc.normalize_cookies(123)  # type: ignore[arg-type]


class HeaderTests(unittest.TestCase):
    def test_client_hints_match_user_agent(self) -> None:
        headers = lc.browser_headers(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
        )
        self.assertIn('v="159"', headers["sec-ch-ua"])
        self.assertEqual(headers["sec-ch-ua-platform"], '"Windows"')
        self.assertEqual(headers["Referer"], "https://www.loaded.com/")
        self.assertTrue(headers["Accept-Encoding"].startswith("gzip"))


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_equip_with_provided_cookies(self) -> None:
        async with aiohttp.ClientSession() as session:
            info = await lc.equip_session(
                session,
                cookies="cf_clearance=abc; geoipcountrycode=GB",
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
                ),
                harvest=False,
                cache_file=None,
            )

            self.assertEqual(info.source, "provided")
            self.assertEqual(info.cookie_count, 2)
            self.assertGreaterEqual(session._max_field_size, lc.MIN_HEADER_BYTES)
            self.assertGreaterEqual(session._max_line_size, lc.MIN_HEADER_BYTES)
            self.assertIn("Chrome/159", session.headers["User-Agent"])

            jar = session.cookie_jar.filter_cookies(URL("https://www.loaded.com/"))
            self.assertEqual(jar["cf_clearance"].value, "abc")
            self.assertEqual(jar["geoipcountrycode"].value, "GB")

    async def test_missing_cookies_raises(self) -> None:
        async with aiohttp.ClientSession() as session:
            with self.assertRaises(ValueError):
                await lc.equip_session(session, harvest=False, cache_file=None)

    async def test_wrong_session_type(self) -> None:
        with self.assertRaises(TypeError):
            await lc.equip_session(object())  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
