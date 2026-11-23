"""Check usage queries against PyMySQL's parameter formatter without a server."""

from contextlib import contextmanager
import unittest

import pymysql

from car_finder.database import Query
from car_finder.usage_tracking import UsageTracking


class FormattingCursor:
    def __init__(self):
        connection = pymysql.connect(user="test", defer_connect=True)
        connection.server_status = 0
        self.cursor = pymysql.cursors.Cursor(connection)
        self.rendered = None

    def execute(self, sql, parameters):
        self.rendered = self.cursor.mogrify(sql, parameters)

    def fetchall(self):
        return []


class FormattingConnection:
    def __init__(self):
        self.last_cursor = None

    def cursor(self):
        self.last_cursor = FormattingCursor()
        return self.last_cursor


class FormattingDatabase:
    def __init__(self):
        self.connection = FormattingConnection()

    @contextmanager
    def transaction(self):
        yield Query(self.connection, mysql=True)


class MySQLUsageQueryTests(unittest.TestCase):
    def test_usage_breakdown_formats_for_mysql_with_and_without_user_filter(self):
        tracking = UsageTracking.__new__(UsageTracking)
        tracking.db = FormattingDatabase()

        for user_id in (None, 42):
            with self.subTest(user_id=user_id):
                self.assertEqual(tracking.breakdown(user_id), [])
                sql = tracking.db.connection.last_cursor.rendered
                self.assertEqual(sql.count("LIKE 'telegram:-%'"), 2)
                self.assertIn("LIMIT 500", sql)
                if user_id is not None:
                    self.assertIn("WHERE e.user_id=42", sql)


if __name__ == "__main__":
    unittest.main()
