import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from utils import usage


class ToolUsageTests(unittest.TestCase):
    def test_record_tool_stores_non_sensitive_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "usage.db")
            with mock.patch.object(usage, "DB_PATH", path):
                usage.record_tool(
                    "open_url",
                    "success",
                    12.5,
                    123,
                    {"reference_id": "0"},
                )
            connection = sqlite3.connect(path)
            try:
                row = connection.execute(
                    """SELECT chat_id, name, status, latency_ms, metadata
                       FROM tool_calls"""
                ).fetchone()
            finally:
                connection.close()
        self.assertEqual(row[:4], ("123", "open_url", "success", 12.5))
        self.assertEqual(json.loads(row[4]), {"reference_id": "0"})
        self.assertNotIn("http", row[4])


if __name__ == "__main__":
    unittest.main()
