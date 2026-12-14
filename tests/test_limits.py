"""Tests for limits.TokenBucket (Qais)."""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from limits import TokenBucket


class TokenBucketTests(unittest.TestCase):
    def test_burst_allowed_then_rejected(self):
        """With burst 3, the first 3 try_take() calls succeed and the 4th fails."""
        bucket = TokenBucket(rate=0.001, burst=3)   # refill so slow it is irrelevant here
        self.assertTrue(bucket.try_take())
        self.assertTrue(bucket.try_take())
        self.assertTrue(bucket.try_take())
        self.assertFalse(bucket.try_take())

    def test_refills_over_time(self):
        """After the bucket is empty, a token comes back after about 1/rate seconds."""
        bucket = TokenBucket(rate=20, burst=1)       # 1 token every 50 ms
        self.assertTrue(bucket.try_take())
        self.assertFalse(bucket.try_take())
        time.sleep(0.15)
        self.assertTrue(bucket.try_take())

    def test_never_holds_more_than_burst(self):
        """A long idle time does not save up more than `burst` tokens."""
        bucket = TokenBucket(rate=1000, burst=2)
        time.sleep(0.05)                             # would refill 50 tokens if uncapped
        self.assertTrue(bucket.try_take())
        self.assertTrue(bucket.try_take())
        self.assertFalse(bucket.try_take())

    def test_wait_time_ms_for_retry_after(self):
        """An empty bucket reports a positive wait of about 1/rate seconds."""
        bucket = TokenBucket(rate=10, burst=1)       # 1 token per 100 ms
        self.assertTrue(bucket.try_take())
        self.assertFalse(bucket.try_take())
        wait = bucket.wait_time_ms()
        self.assertGreater(wait, 0)
        self.assertLessEqual(wait, 101)


if __name__ == "__main__":
    unittest.main()
