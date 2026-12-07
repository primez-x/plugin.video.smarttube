# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - Subscriptions, Live now and channel data kept fresh
    in the background.

    The plugin shows cached lists at once and fetches only what has no
    cached answer, within a page deadline. The service runs Refresher.step
    while nothing plays: the step refreshes the feeds and live streams of the
    sections that the user opened recently, fills in channel names and
    pictures, and does the DeArrow lookups that a page deadline cut off.
    Every request ends by a deadline, and every worker thread ends before a
    call returns.

    SPDX-License-Identifier: GPL-2.0-only
"""

import hashlib
import time
import urllib.error

import extras
import innertube


# The service refreshes a feed after FEED_TTL; lists stay usable for FEED_KEEP.
FEED_TTL = 15 * 60
FEED_KEEP = 2 * 86400
# A channel without a feed (HTTP 404) is asked again after hours, a server error soon.
FEED_GONE_TTL = 3 * 3600
FEED_RETRY_TTL = 5 * 60
FEED_DEADLINE = 6.0
# The service checks live streams every LIVE_TTL; older answers are not shown.
LIVE_TTL = 5 * 60
LIVE_KEEP = 3600
LIVE_DEADLINE = 5.0
CHANNEL_TTL = 7 * 86400
CHANNEL_BATCH = 12
CHANNEL_DEADLINE = 4.0
# The service refreshes a section only while the user opened the section recently.
USED_TTL = 2 * 86400
USED_REWRITE = 3600
USED_SUBSCRIPTIONS = 'used:subscriptions'
USED_LIVE = 'used:live_now'
LIVE_ROUND = 'round:live'
DEARROW_JOBS = extras.DEARROW_JOBS
# Background work runs in small batches with pauses, so plugin calls that
# share the Python GIL stay responsive.
BACKGROUND_WORKERS = 4
BACKGROUND_TIMEOUT = 5.0
BATCH_PAUSE = 0.5
DEARROW_BATCH = 16


def subscriptions_key(channels):
    return 'subs:' + hashlib.sha1(','.join(channels).encode('utf-8')).hexdigest()


def mark_used(cache, key, value=None):
    """Record that the user opened a section, so the service keeps the section fresh.

    A given value replaces the stored value; without one the stored value
    stays. An unchanged record is written at most once per USED_REWRITE.
    """
    row = cache.stored([key]).get(key)
    if row is not None:
        if value is None:
            value = row[0]
        if value == row[0] and time.time() - row[1] < USED_REWRITE:
            return
    cache.set(key, value, USED_TTL)


def fetch_feed(channel_id, deadline):
    """Return (status, uploads): 'ok', 'gone' (HTTP 404), 'error' (other HTTP
    status) or 'failed' (no answer, for example a timeout)."""
    try:
        return 'ok', innertube.channel_feed(channel_id, deadline=deadline)
    except urllib.error.HTTPError as exc:
        return ('gone' if exc.code == 404 else 'error'), None
    except (innertube.InnertubeError, OSError, ValueError):
        return 'failed', None


def _store_feeds(cache, outcomes, known):
    """Cache fetched feeds and hold channels that answered with an error.

    known holds the cached feed keys: a channel that has uploads keeps them
    when the feed answers 404, which YouTube also sends for a short time.
    """
    feeds, gone, errors = {}, {}, {}
    for channel_id, (status, uploads) in outcomes.items():
        if status == 'ok':
            feeds['feed:' + channel_id] = uploads
        elif status == 'gone':
            gone['feedhold:' + channel_id] = True
            if ('feed:' + channel_id) not in known:
                feeds['feed:' + channel_id] = []
        elif status == 'error':
            errors['feedhold:' + channel_id] = True
    cache.set_many(feeds, FEED_KEEP)
    cache.set_many(gone, FEED_GONE_TTL)
    cache.set_many(errors, FEED_RETRY_TTL)


def merge(channels, feeds):
    """Merge the uploads of channels ({channel: uploads}), newest first."""
    items = [item for channel_id in channels for item in feeds.get(channel_id) or []]
    items.sort(key=lambda item: item['id'])
    items.sort(key=lambda item: item.get('date', ''), reverse=True)
    return items


def subscriptions(cache, channels, deadline):
    """Return the uploads of channels, newest first; None when no channel is readable.

    A cached list comes back at once at any age; the service refreshes the
    list. Without one, cached feeds of any age are used, and only channels
    without a cached feed or a hold are fetched, until deadline.
    """
    mark_used(cache, USED_SUBSCRIPTIONS)
    key = subscriptions_key(channels)
    cached = cache.get_many([key])
    if key in cached:
        return cached[key]
    known = cache.get_many(['feed:' + cid for cid in channels]
                           + ['feedhold:' + cid for cid in channels])
    missing = [cid for cid in channels
               if ('feed:' + cid) not in known and ('feedhold:' + cid) not in known]
    outcomes, _ = innertube._parallel(
        lambda cid: fetch_feed(cid, deadline), missing, deadline=deadline)
    _store_feeds(cache, outcomes, known)
    feeds = {cid: known['feed:' + cid] for cid in channels if ('feed:' + cid) in known}
    feeds.update((cid, uploads) for cid, (status, uploads) in outcomes.items()
                 if status in ('ok', 'gone'))
    if not feeds:
        return None
    items = merge(channels, feeds)
    # An incomplete list is stored as already stale, so the service completes the list at once.
    complete = len(feeds) == len(channels)
    cache.set(key, items, FEED_KEEP, now=None if complete else time.time() - FEED_TTL)
    return items


def backfill_channels(store, cache, follows, limit, hl, gl, deadline, skip=(),
                      workers=innertube._WORKERS):
    """Fill missing channel names and pictures: every one from the cache, up to limit by fetch.

    Return (follows, IDs fetched). Channels in skip are not fetched.
    """
    missing = [entry['id'] for entry in follows
               if not entry.get('title') or not entry.get('thumbnail')]
    if not missing:
        return follows, []
    cached = cache.get_many(['channel:' + cid for cid in missing])
    found = {cid: cached['channel:' + cid] for cid in missing if ('channel:' + cid) in cached}
    uncached = [cid for cid in missing if cid not in found and cid not in skip][:limit]
    if uncached:
        fetched, _ = innertube._parallel(
            lambda cid: innertube.channel_metadata(cid, hl=hl, gl=gl, deadline=deadline),
            uncached, deadline=deadline, workers=workers)
        if fetched:
            cache.set_many({'channel:' + cid: meta for cid, meta in fetched.items()}, CHANNEL_TTL)
            found.update(fetched)
    if found:
        store.update('follows', found)
        follows = [dict(entry, **found[entry['id']]) if entry['id'] in found else entry
                   for entry in follows]
    return follows, uncached


def _batches(keys):
    for start in range(0, len(keys), BACKGROUND_WORKERS):
        yield keys[start:start + BACKGROUND_WORKERS], time.monotonic() + BACKGROUND_TIMEOUT


class Refresher(object):
    """Background refresh work; the service calls step while nothing plays."""

    def __init__(self, store, cache, log=None):
        self.store = store
        self.cache = cache
        self._log = log or (lambda message: None)
        # Channels whose metadata this service run fetched, so a failure is not fetched again.
        self._tried = set()

    def step(self, stop, hl='en', gl='US'):
        """Do the due work in small batches; return soon after stop is set."""
        for task in (self._dearrow, self._channels, self._feeds, self._live):
            if stop.is_set():
                return
            try:
                task(stop, hl, gl)
            except Exception as exc:  # One failed task must not stop the others.
                self._log('Background refresh failed: %r' % (exc,))

    def _dearrow(self, stop, hl, gl):
        while not stop.is_set():
            video_ids = self.cache.take(DEARROW_JOBS, DEARROW_BATCH)
            if not video_ids:
                return
            # Lookups that miss the deadline go back to the queue.
            extras.apply_dearrow([{'type': 'video', 'id': video_id} for video_id in video_ids],
                                 cache=self.cache, deadline=BACKGROUND_TIMEOUT,
                                 workers=BACKGROUND_WORKERS)
            if stop.wait(BATCH_PAUSE):
                return

    def _channels(self, stop, hl, gl):
        follows = self.store.load('follows')
        while not stop.is_set():
            follows, fetched = backfill_channels(
                self.store, self.cache, follows, CHANNEL_BATCH, hl, gl,
                time.monotonic() + BACKGROUND_TIMEOUT, skip=self._tried,
                workers=BACKGROUND_WORKERS)
            if not fetched:
                return
            self._tried.update(fetched)
            if stop.wait(BATCH_PAUSE):
                return

    def _feeds(self, stop, hl, gl):
        channels = [entry['id'] for entry in self.store.load('follows')]
        if not channels:
            return
        key = subscriptions_key(channels)
        state = self.cache.stored([USED_SUBSCRIPTIONS, key])
        if USED_SUBSCRIPTIONS not in state or (
                key in state and time.time() - state[key][1] < FEED_TTL):
            return
        known = self.cache.stored(['feed:' + cid for cid in channels])
        holds = self.cache.get_many(['feedhold:' + cid for cid in channels])
        now = time.time()
        # Feeds that the plugin fetched in the last minutes need no new request.
        due = [cid for cid in channels if ('feedhold:' + cid) not in holds
               and (('feed:' + cid) not in known
                    or now - known['feed:' + cid][1] >= FEED_TTL / 2)]
        for batch, deadline in _batches(due):
            if stop.is_set():
                return
            outcomes, _ = innertube._parallel(
                lambda cid: fetch_feed(cid, deadline), batch, deadline=deadline,
                workers=BACKGROUND_WORKERS)
            _store_feeds(self.cache, outcomes, known)
            if stop.wait(BATCH_PAUSE):
                return
        feeds = self.cache.get_many(['feed:' + cid for cid in channels])
        self.cache.set(key, merge(channels, {cid: feeds['feed:' + cid] for cid in channels
                                             if ('feed:' + cid) in feeds}), FEED_KEEP)

    def _live(self, stop, hl, gl):
        state = self.cache.stored([USED_LIVE, LIVE_ROUND])
        if USED_LIVE not in state or (
                LIVE_ROUND in state and time.time() - state[LIVE_ROUND][1] < LIVE_TTL):
            return
        supplied = state[USED_LIVE][0] or []
        channels = list(dict.fromkeys(
            [entry['id'] for entry in self.store.load('follows')] + list(supplied)))
        channels = channels[:innertube.MAX_CHANNELS]
        known = self.cache.stored(['live:' + cid for cid in channels])
        now = time.time()
        # Rows of the previous round are due by the time this round starts.
        due = [cid for cid in channels if ('live:' + cid) not in known
               or now - known['live:' + cid][1] >= LIVE_TTL * 0.8]
        for batch, deadline in _batches(due):
            if stop.is_set():
                return
            found, _ = innertube._parallel(
                lambda cid: innertube.channel_live(cid, hl=hl, gl=gl, deadline=deadline),
                batch, deadline=deadline, workers=BACKGROUND_WORKERS)
            # A failed lookup keeps the last answer.
            self.cache.set_many({'live:' + cid: dict(item, channel_id=cid) if item else None
                                 for cid, item in found.items()}, LIVE_KEEP)
            if stop.wait(BATCH_PAUSE):
                return
        self.cache.set(LIVE_ROUND, True, LIVE_KEEP)
