"""Failure modes of the background refresh that the service runs while nothing plays.

Costs on 0995d75: every Subscriptions visit after 15 minutes fetched every feed
(about 7 s for 200 channels), one failed feed forced a full refetch on every
visit, Live now probed every channel every 5 minutes inside the plugin call, and
the channel list kept fetching for up to 20 rounds after the list was shown.
"""
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))
import extras  # noqa: E402
import innertube  # noqa: E402
import library  # noqa: E402
import refresh  # noqa: E402

A = 'UC' + 'a' * 22
B = 'UC' + 'b' * 22
C = 'UC' + 'c' * 22


def upload(video_id, channel_id, date):
    return {'type': 'video', 'id': video_id, 'title': video_id, 'channel_id': channel_id,
            'date': date, 'published': date[:10], 'thumbnail': '', 'is_live': False}


class RefreshTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = library.Store(tmp.name)
        self.cache = library.Cache(tmp.name + '/cache')
        self.addCleanup(self.cache.close)
        self.refresher = refresh.Refresher(self.store, self.cache)
        self.stop = threading.Event()
        extras.reset_dearrow_breaker()
        self.addCleanup(extras.reset_dearrow_breaker)

    def follow(self, *channels):
        self.store.import_follows([{'id': cid, 'title': cid, 'thumbnail': 'art'} for cid in channels])

    def age(self, key, seconds, value):
        self.cache.set(key, value, refresh.FEED_KEEP, now=time.time() - seconds)


class FeedRefreshTests(RefreshTestCase):
    def test_nothing_is_fetched_for_a_section_the_user_does_not_open(self):
        self.follow(A)
        with patch.object(innertube, 'channel_feed', side_effect=AssertionError('network')):
            self.refresher.step(self.stop)

    def test_stale_feeds_refresh_and_the_merged_list_is_rebuilt_once(self):
        self.follow(A, B, C)
        refresh.mark_used(self.cache, refresh.USED_SUBSCRIPTIONS)
        self.age('feed:' + C, 3600, [upload('oldc0000001', C, '2026-10-01T00:00:00+00:00')])
        calls = []

        def feed(channel_id, deadline=None):
            calls.append((channel_id, deadline))
            if channel_id == A:
                return [upload('newa0000001', A, '2026-10-29T00:00:00+00:00')]
            if channel_id == B:
                raise urllib.error.HTTPError('u', 404, 'Not Found', {}, None)
            raise urllib.error.HTTPError('u', 503, 'Unavailable', {}, None)

        with patch.object(innertube, 'channel_feed', side_effect=feed):
            self.refresher.step(self.stop)
        self.assertEqual({A, B, C}, {cid for cid, _ in calls})
        self.assertTrue(all(deadline is not None for _, deadline in calls), 'every request is bounded')
        merged = self.cache.get_many([refresh.subscriptions_key([A, B, C])])
        # The feed of C failed: the stale uploads of C stay in the list.
        self.assertEqual(['newa0000001', 'oldc0000001'],
                         [item['id'] for item in merged[refresh.subscriptions_key([A, B, C])]])
        holds = self.cache.stored(['feedhold:' + B, 'feedhold:' + C])
        now = time.time()
        gone_left = self.cache_expiry('feedhold:' + B) - now
        retry_left = self.cache_expiry('feedhold:' + C) - now
        self.assertGreater(gone_left, 3600, 'a missing feed waits hours')
        self.assertLess(retry_left, 15 * 60, 'a server error retries soon')
        self.assertEqual(2, len(holds))
        self.assertEqual([], self.cache.get_many(['feed:' + B])['feed:' + B])

        calls.clear()
        with patch.object(innertube, 'channel_feed', side_effect=feed):
            self.refresher.step(self.stop)
        self.assertEqual([], calls, 'a fresh list needs no refresh')

    def cache_expiry(self, key):
        conn = self.cache._connect()
        return conn.execute('SELECT expires_at FROM cache WHERE key = ?', (key,)).fetchone()[0]

    def test_a_stop_ends_the_round_between_batches_without_a_rebuild(self):
        channels = ['UC' + str(n).zfill(22) for n in range(refresh.BACKGROUND_WORKERS * 3)]
        self.follow(*channels)
        refresh.mark_used(self.cache, refresh.USED_SUBSCRIPTIONS)
        calls = []

        def feed(channel_id, deadline=None):
            calls.append(channel_id)
            self.stop.set()  # playback starts during the first batch
            return []

        with patch.object(innertube, 'channel_feed', side_effect=feed):
            self.refresher.step(self.stop)
        self.assertEqual(refresh.BACKGROUND_WORKERS, len(calls))
        self.assertEqual({}, self.cache.get_many([refresh.subscriptions_key(channels)]))

    def test_feeds_refresh_in_small_batches_with_pauses(self):
        channels = ['UC' + str(n).zfill(22) for n in range(refresh.BACKGROUND_WORKERS * 2)]
        self.follow(*channels)
        refresh.mark_used(self.cache, refresh.USED_SUBSCRIPTIONS)
        running, peak = [0], [0]
        lock = threading.Lock()

        def feed(channel_id, deadline=None):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.02)
            with lock:
                running[0] -= 1
            return []

        with patch.object(innertube, 'channel_feed', side_effect=feed), \
                patch.object(refresh, 'BATCH_PAUSE', 0.01):
            self.refresher.step(self.stop)
        self.assertLessEqual(peak[0], refresh.BACKGROUND_WORKERS)


class LiveRefreshTests(RefreshTestCase):
    def test_live_rows_refresh_every_five_minutes_with_supplied_channels(self):
        self.follow(A)
        refresh.mark_used(self.cache, refresh.USED_LIVE, [B])
        probed = []

        def live(channel_id, hl='en', gl='US', opener=None, deadline=None):
            probed.append((channel_id, gl, deadline))
            return {'type': 'video', 'id': 'live' + channel_id[-3:], 'is_live': True} if channel_id == A else None

        with patch.object(innertube, 'channel_live', side_effect=live):
            self.refresher.step(self.stop, 'en', 'DE')
        self.assertEqual({A, B}, {cid for cid, _, _ in probed})
        self.assertTrue(all(gl == 'DE' and deadline for _, gl, deadline in probed))
        rows = self.cache.get_many(['live:' + A, 'live:' + B])
        self.assertEqual('liveaaa', rows['live:' + A]['id'])
        self.assertEqual(A, rows['live:' + A]['channel_id'])
        self.assertIsNone(rows['live:' + B])

        probed.clear()
        with patch.object(innertube, 'channel_live', side_effect=live):
            self.refresher.step(self.stop)
        self.assertEqual([], probed)
        with patch.object(innertube, 'channel_live', side_effect=live), \
                patch.object(time, 'time', return_value=time.time() + refresh.LIVE_TTL + 1):
            self.refresher.step(self.stop)
        self.assertEqual({A, B}, {cid for cid, _, _ in probed})

    def test_a_failed_probe_keeps_the_last_answer(self):
        self.follow(A)
        refresh.mark_used(self.cache, refresh.USED_LIVE)
        self.cache.set('live:' + A, {'id': 'kept', 'channel_id': A}, refresh.LIVE_KEEP,
                       now=time.time() - refresh.LIVE_TTL - 1)
        with patch.object(innertube, 'channel_live', side_effect=OSError('offline')):
            self.refresher.step(self.stop)
        self.assertEqual('kept', self.cache.get_many(['live:' + A])['live:' + A]['id'])


class HandOffTests(RefreshTestCase):
    def test_dearrow_lookups_the_plugin_left_are_filled(self):
        self.cache.enqueue(refresh.DEARROW_JOBS, ['v1', 'v2'])
        seen = []

        def branding(video_id, opener=None, timeout=None):
            seen.append((video_id, timeout))
            return 'Clean ' + video_id, None

        with patch.object(extras, 'fetch_branding', side_effect=branding):
            self.refresher.step(self.stop)
        self.assertEqual({'v1', 'v2'}, {video_id for video_id, _ in seen})
        self.assertEqual(['Clean v1', None], self.cache.get_many(['dearrow:v1'])['dearrow:v1'])
        self.assertEqual([], self.cache.take(refresh.DEARROW_JOBS, 10))

    def test_channel_names_and_pictures_fill_in_batches_and_failures_are_not_retried(self):
        total = refresh.CHANNEL_BATCH * 2 + 3
        self.store.import_follows([{'id': 'UC' + str(n).zfill(22), 'title': '', 'thumbnail': ''}
                                   for n in range(total)])
        calls = []

        def meta(channel_id, hl='en', gl='US', opener=None, deadline=None):
            calls.append(channel_id)
            if channel_id.endswith('0'):
                raise OSError('gone')
            return {'id': channel_id, 'title': 'T' + channel_id, 'thumbnail': 'https://example.test/x'}

        with patch.object(innertube, 'channel_metadata', side_effect=meta), \
                patch.object(refresh, 'BATCH_PAUSE', 0):
            self.refresher.step(self.stop)
            self.refresher.step(self.stop)
        self.assertEqual(total, len(calls))
        self.assertEqual(total, len(set(calls)), 'a failed channel is not fetched again')
        missing = [entry['id'] for entry in self.store.load('follows') if not entry['thumbnail']]
        self.assertEqual(sorted(cid for cid in calls if cid.endswith('0')), sorted(missing))

    def test_channel_backfill_stops_when_playback_starts(self):
        self.store.import_follows([{'id': 'UC' + str(n).zfill(22), 'title': '', 'thumbnail': ''}
                                   for n in range(refresh.CHANNEL_BATCH * 3)])
        self.stop.set()
        with patch.object(innertube, 'channel_metadata', side_effect=AssertionError('network')):
            self.refresher.step(self.stop)

    def test_no_thread_outlives_a_step(self):
        self.follow(A, B)
        refresh.mark_used(self.cache, refresh.USED_SUBSCRIPTIONS)
        before = set(threading.enumerate())
        with patch.object(innertube, 'channel_feed', return_value=[]):
            self.refresher.step(self.stop)
        self.assertEqual(set(), set(threading.enumerate()) - before)


class PluginSideTests(RefreshTestCase):
    def test_a_cold_start_keeps_partial_results_and_marks_them_stale(self):
        def fetch(channel_id, deadline=None):
            if channel_id == B:
                raise urllib.error.HTTPError('u', 503, 'Unavailable', {}, None)
            return [upload('newa0000001', A, '2026-10-29T00:00:00+00:00')]

        with patch.object(innertube, 'channel_feed', side_effect=fetch):
            items = refresh.subscriptions(self.cache, [A, B], time.monotonic() + 5)
        self.assertEqual(['newa0000001'], [item['id'] for item in items])
        key = refresh.subscriptions_key([A, B])
        (value, stored_at), = self.cache.stored([key]).values()
        self.assertEqual(items, value)
        self.assertGreaterEqual(time.time() - stored_at, refresh.FEED_TTL,
                                'the service refreshes an incomplete list at once')

    def test_nothing_readable_is_a_failure(self):
        with patch.object(innertube, 'channel_feed', side_effect=OSError('offline')):
            self.assertIsNone(refresh.subscriptions(self.cache, [A], time.monotonic() + 5))

    def test_requests_end_at_the_page_deadline(self):
        timeouts = []

        def get(url, timeout=10):
            timeouts.append(timeout)
            threading.Event().wait(timeout)
            raise TimeoutError('timed out')

        before = set(threading.enumerate())
        start = time.monotonic()
        channels = ['UC' + str(n).zfill(22) for n in range(40)]
        with patch.object(innertube, '_default_get', side_effect=get):
            self.assertIsNone(refresh.subscriptions(self.cache, channels, time.monotonic() + 0.3))
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertTrue(timeouts and max(timeouts) <= 0.3)
        self.assertEqual(set(), set(threading.enumerate()) - before)


if __name__ == '__main__':
    unittest.main()
