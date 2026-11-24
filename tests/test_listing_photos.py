import json
import logging
import unittest

import httpx2

from car_finder.app_logging import TRACE
from car_finder.listing_photos import MAX_PAGE_BYTES, ListingPhotoExtractor, image_from_listing_page


LISTING = "https://www.autotrader.co.za/car-for-sale/toyota/prius/hybrid/28606151"
OTHER = "https://www.autotrader.co.za/car-for-sale/toyota/prius/hybrid/12345"


class ListingPageParsingTests(unittest.TestCase):
    def test_uses_exact_products_image_before_open_graph_and_ignores_other_cars(self):
        data = {"@context": "https://schema.org", "@graph": [
            {"@type": "Car", "url": OTHER, "image": "https://cdn.example/wrong.jpg"},
            {"@type": ["Product", "Car"], "url": LISTING,
             "image": [{"@type": "ImageObject", "contentUrl": "https://cdn.example/right.jpg"}]},
        ]}
        html = (f'<link rel="canonical" href="{LISTING}">'
                '<meta property="og:image" content="https://cdn.example/preview.jpg">'
                f'<script type="application/ld+json">{json.dumps(data)}</script>')
        self.assertEqual(image_from_listing_page(html, LISTING), ("https://cdn.example/right.jpg", "json_ld"))

    def test_open_graph_and_relative_gallery_links_are_extracted_without_downloading_images(self):
        self.assertEqual(image_from_listing_page(
            '<meta property="og:image" content="/uploads/car.jpg?size=full&amp;view=1">', LISTING),
            ("https://www.autotrader.co.za/uploads/car.jpg?size=full&view=1", "og:image"))
        html = ('<div class="recommended-gallery"><img src="https://cdn.example/wrong.jpg"></div>'
                '<div class="listing-gallery"><img data-src="https://cdn.example/right.jpg"></div>')
        self.assertEqual(image_from_listing_page(html, LISTING), ("https://cdn.example/right.jpg", "listing_gallery"))

    def test_rejects_placeholders_unsafe_urls_and_different_canonical_listing(self):
        html = ('<meta property="og:image" content="https://cdn.example/logo.png">'
                '<meta name="twitter:image" content="https://127.0.0.1/private.jpg">'
                '<meta property="og:image:url" content="http://cdn.example/insecure.jpg">')
        self.assertEqual(image_from_listing_page(html, LISTING), (None, "no_usable_image_link"))
        self.assertEqual(image_from_listing_page(
            f'<link rel="canonical" href="{OTHER}"><meta property="og:image" content="https://cdn.example/wrong.jpg">',
            LISTING), (None, "different_listing_page"))
        conflicting = {"@type": "Car", "@id": "#vehicle", "url": OTHER,
                       "image": "https://cdn.example/wrong.jpg"}
        self.assertEqual(image_from_listing_page(
            f'<script type="application/ld+json">{json.dumps(conflicting)}</script>', LISTING),
            (None, "no_usable_image_link"))

    def test_does_not_use_multiple_anonymous_products_or_unrelated_images(self):
        data = [{"@type": "Product", "image": "https://cdn.example/a.jpg"},
                {"@type": "Product", "image": "https://cdn.example/b.jpg"}]
        html = (f'<script type="application/ld+json">{json.dumps(data)}</script>'
                '<img src="https://cdn.example/not-a-gallery.jpg">')
        self.assertEqual(image_from_listing_page(html, LISTING), (None, "no_usable_image_link"))


class ListingPhotoFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_only_the_verified_page_and_passes_the_link_through(self):
        requests = []

        async def resolve(host):
            self.assertEqual(host, "www.autotrader.co.za")
            return ["93.184.216.34"]

        def handle(request):
            requests.append(request)
            self.assertEqual(request.url.host, "93.184.216.34")
            self.assertEqual(request.headers["host"], "www.autotrader.co.za")
            self.assertEqual(request.extensions["sni_hostname"], "www.autotrader.co.za")
            self.assertEqual(request.url.path, "/car-for-sale/toyota/prius/hybrid/28606151")
            return httpx2.Response(200, headers={"content-type": "text/html"}, text=(
                '<meta property="og:image" content="https://cdn.example/car.jpg">'))

        extractor = ListingPhotoExtractor(resolver=resolve, transport=httpx2.MockTransport(handle))
        with self.assertLogs("car_finder.listing_photos", level=TRACE) as captured:
            photos = await extractor.extract([("2011 Toyota Prius", LISTING)])
        self.assertEqual(photos, [{"url": "https://cdn.example/car.jpg", "caption": "2011 Toyota Prius\n" + LISTING}])
        self.assertEqual(len(requests), 1)  # The photo itself is never downloaded.
        self.assertTrue(any(record.msg == "Listing photo candidate evaluated" for record in captured.records))
        self.assertTrue(any(record.msg == "Listing photo page parsed" and
                            record.details["candidate_count"] == 1 for record in captured.records))
        self.assertTrue(any(record.msg == "Listing photo lookup completed" and
                            record.details["reason"] == "og:image" for record in captured.records))

    async def test_blocked_page_is_logged_and_does_not_discard_other_photos(self):
        async def resolve(host):
            return ["93.184.216.34"]

        def handle(request):
            if request.url.path.endswith("28606151"):
                return httpx2.Response(403, text="Blocked")
            return httpx2.Response(200, text='<meta property="og:image" content="https://cdn.example/car.jpg">',
                                   headers={"content-type": "text/html"})

        extractor = ListingPhotoExtractor(resolver=resolve, transport=httpx2.MockTransport(handle))
        with self.assertLogs("car_finder.listing_photos", level=logging.DEBUG) as captured:
            photos = await extractor.extract([("First", LISTING), ("Second", OTHER)])
        self.assertEqual(len(photos), 1)
        self.assertIn(OTHER, photos[0]["caption"])
        self.assertTrue(any(record.msg == "Listing photo lookup completed" and
                            record.details["reason"] == "http_403" for record in captured.records))

    async def test_blocks_private_dns_and_redirects_to_different_listings(self):
        requests = []

        async def mixed_dns(host):
            return ["93.184.216.34", "127.0.0.1"]

        def redirect(request):
            requests.append(request)
            return httpx2.Response(302, headers={"location": OTHER})

        transport = httpx2.MockTransport(redirect)
        blocked = ListingPhotoExtractor(resolver=mixed_dns, transport=transport)
        self.assertEqual(await blocked.extract([("First", LISTING)]), [])
        self.assertEqual(requests, [])

        async def public_dns(host):
            return ["93.184.216.34"]

        extractor = ListingPhotoExtractor(resolver=public_dns, transport=transport)
        with self.assertLogs("car_finder.listing_photos", level=logging.DEBUG) as captured:
            self.assertEqual(await extractor.extract([("First", LISTING)]), [])
        self.assertEqual(len(requests), 1)
        self.assertTrue(any(record.msg == "Listing photo lookup completed" and
                            record.details["reason"] == "redirect_to_different_or_unsafe_page"
                            for record in captured.records))

    async def test_large_page_still_uses_its_initial_metadata(self):
        async def resolve(host):
            return ["93.184.216.34"]
        html = '<meta property="og:image" content="https://cdn.example/car.jpg">' + " " * MAX_PAGE_BYTES
        transport = httpx2.MockTransport(lambda request: httpx2.Response(
            200, headers={"content-type": "text/html"}, text=html))
        photos = await ListingPhotoExtractor(resolver=resolve, transport=transport).extract([("Prius", LISTING)])
        self.assertEqual(photos[0]["url"], "https://cdn.example/car.jpg")

if __name__ == "__main__":
    unittest.main()
