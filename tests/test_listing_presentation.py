import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx2

from car_finder.accounts import Accounts
from car_finder.agent import Listing, SearchAnswer, render_answer
from car_finder.database import Database
from car_finder.delivery import Delivery, legacy_listing_urls
from car_finder.telegram import TelegramClient, listing_message
from car_finder.website_store import WebsiteStore


URL = "https://jiji.ng/ha/ogba/cars/mercedes-benz-gle-2022.html"
OTHER = "https://dealer.example/car/another"
SEARCH = {"output": [{"type": "web_search_call", "status": "completed"}]}


class ListingPresentationTests(unittest.TestCase):
    def test_render_removes_repeated_citations_but_keeps_details_and_other_links(self):
        listing = Listing(title="2022 Mercedes GLE", url=URL, price="₦79,000,000", mileage="35,464 km",
                          location="Lagos", condition="Foreign used", transmission="Automatic",
                          details=[f"Panoramic roof. ([jiji.ng]({URL}))",
                                   f"360 camera. ([jiji.ng]\\({URL}\\))",
                                   f"Head-up display. ([jiji.ng]\\([{URL}]({URL})\\))",
                                   f"Another source: {OTHER}"],
                          missing_details=["VIN", "Confirm service history"])
        text = render_answer(SearchAnswer(kind="results", message="", listings=[listing]), [SEARCH])
        self.assertEqual(text.count(URL), 1)
        self.assertIn("Panoramic roof.", text)
        self.assertIn("360 camera.", text)
        self.assertIn("Head-up display.", text)
        self.assertIn(OTHER, text)
        self.assertIn("Check: Confirm service history", text)
        self.assertNotIn("[jiji.ng]", text)
        self.assertNotIn("Check: VIN", text)

    def test_saved_results_are_cleaned_for_display_without_changing_stored_history(self):
        original = (f"Found: 1 listing\n\nHere are the listings I found:\n\n1. GLE\n"
                    f"Panoramic roof. ([jiji.ng]({URL}))\n{URL}")
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "chat.db")
            Accounts(database)
            store = WebsiteStore(database)
            _, user_id = store.sign_in_verified("driver@example.com")
            with database.transaction(write=True) as query:
                query.execute("INSERT INTO website_messages(message_id,user_id,role,content,created_at) "
                              "VALUES (?, ?, ?, ?, ?)",
                              ("reply:1", user_id, "assistant", Delivery(original, listings=[{"url": URL}]).serialize(), "2026"))
                query.execute("INSERT INTO website_messages(message_id,user_id,role,content,created_at) "
                              "VALUES (?, ?, ?, ?, ?)", ("reply:2", user_id, "assistant", original, "2027"))
            messages, _ = store.messages(user_id)
            for message in messages:
                self.assertEqual(message["listing_urls"], [URL])
                self.assertEqual(message["text"].count(URL), 1)
                self.assertIn("Panoramic roof.", message["text"])
                self.assertNotIn("[jiji.ng]", message["text"])
            with database.transaction() as query:
                stored = query.execute("SELECT content FROM website_messages WHERE message_id=?", ("reply:1",)).fetchone()
            self.assertEqual(Delivery.deserialize(stored["content"]).text, original)
        self.assertEqual(legacy_listing_urls("A normal message\n" + URL), [])

    def test_telegram_links_use_utf16_offsets_and_copy_buttons_match_listings(self):
        long_url = "https://dealer.example/car/" + "a" * 260
        text = (f"🚘 Cars\n1. GLE\nPanoramic roof ([jiji.ng]({URL}))\n{URL}"
                f"\n\n2. Another\n{long_url}")
        displayed, entities, keyboard = listing_message(text, [{"url": URL}, {"url": long_url}])
        self.assertNotIn(URL, displayed)
        self.assertNotIn("[jiji.ng]", displayed)
        self.assertIn("Panoramic roof", displayed)
        self.assertEqual([entity["url"] for entity in entities], [URL, long_url])
        encoded = displayed.encode("utf-16-le")
        for entity in entities:
            start, end = entity["offset"] * 2, (entity["offset"] + entity["length"]) * 2
            self.assertTrue(encoded[start:end].decode("utf-16-le").startswith("View listing on "))
        # Telegram's copy-text buttons accept no more than 256 characters.
        self.assertEqual(keyboard["inline_keyboard"][0][0]["copy_text"]["text"], URL)
        self.assertEqual(len(keyboard["inline_keyboard"]), 1)


class ListingTelegramAPITests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_sends_link_entities_and_copy_keyboard(self):
        requests = []
        def handle(request):
            requests.append(json.loads(request.content))
            return httpx2.Response(200, json={"ok": True, "result": {}})
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
            client = TelegramClient("test", http)
            text, entities, keyboard = listing_message(f"1. GLE\n{URL}", [{"url": URL}])
            await client.send_message(42, text, entities=entities, reply_markup=keyboard)
        self.assertEqual(requests[0]["text"], "1. GLE\nView listing on jiji.ng")
        self.assertEqual(requests[0]["entities"][0]["url"], URL)
        self.assertEqual(requests[0]["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"], URL)
