from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from car_finder.storage import Inbox


def update(update_id, user_id, text="hello"):
    return {"update_id": update_id, "message": {
        "chat": {"id": user_id, "type": "private"}, "from": {"id": user_id}, "text": text,
    }}


class InboxTests(unittest.TestCase):
    def test_lower_id_does_not_overtake_inflight_work_in_same_conversation(self):
        with TemporaryDirectory() as directory:
            inbox = Inbox(Path(directory) / "bot.db")
            self.addCleanup(inbox.close)
            inbox.ingest([update(10, 1)])
            self.assertEqual(inbox.claim().update_id, 10)
            inbox.ingest([update(5, 1)])
            self.assertIsNone(inbox.claim())
            inbox.finish(10)
            self.assertEqual(inbox.claim().update_id, 5)

    def test_restart_recovers_inflight_work_without_losing_the_poll_offset(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "bot.db"
            inbox = Inbox(path)
            inbox.ingest([update(100, 1), update(101, 1), update(102, 2)])
            self.assertEqual(inbox.offset(), 103)
            first = inbox.claim()
            other_chat = inbox.claim()
            self.assertEqual((first.update_id, other_chat.update_id), (100, 102))
            self.assertIsNone(inbox.claim())
            inbox.prepare(100, "reply")
            sending = inbox.claim()
            self.assertEqual(sending.answer, "reply")
            inbox.part_sent(100, 1)
            inbox.close()

            inbox = Inbox(path)
            resumed = inbox.claim()
            self.assertEqual((resumed.update_id, resumed.answer, resumed.next_part), (100, "reply", 1))
            inbox.finish(100)
            next_for_chat = inbox.claim()
            self.assertEqual(next_for_chat.update_id, 101)
            inbox.ingest([update(100, 1)])
            self.assertEqual(inbox.offset(), 103)
            row = inbox.db.execute("SELECT state, payload, answer FROM telegram_inbox WHERE update_id=100").fetchone()
            self.assertEqual(tuple(row), ("done", None, None))
            inbox.close()
