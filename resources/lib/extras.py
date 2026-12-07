# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - SponsorBlock, DeArrow and Return YouTube Dislike.

    All parsers are pure functions; fetchers take an injectable opener
    (callable(url) -> bytes) so tests need no network and no Kodi.

    SPDX-License-Identifier: GPL-2.0-only
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import math
import json
import threading
import time
import urllib.error
import urllib.parse

import net


SPONSORBLOCK_API = 'https://sponsor.ajay.app/api/skipSegments/{prefix}'
DEARROW_API = 'https://sponsor.ajay.app/api/branding?videoID={video_id}'
DEARROW_THUMBNAIL = ('https://dearrow-thumb.ajay.app/api/v1/getThumbnail'
                     '?videoID={video_id}&time={time}')
RYD_API = 'https://returnyoutubedislikeapi.com/votes?videoId={video_id}'

# Every SponsorBlock category SmartTube exposes.
ALL_CATEGORIES = (
    'sponsor', 'selfpromo', 'interaction', 'intro', 'outro', 'preview',
    'hook', 'music_offtopic', 'filler', 'poi_highlight',
)

_USER_AGENT = 'SmartTube-Kodi/0.5.4'
BRANDING_TIMEOUT = 2
RYD_TIMEOUT = 2
SPONSORBLOCK_TIMEOUT = 5
SPONSORBLOCK_TTL = 2 * 3600
# 60 new videos at about 250 ms each finish in about 1 s.
DEARROW_WORKERS = 16
DEARROW_DEADLINE = 1.5
DEARROW_TTL = 86400
DEARROW_ERROR_TTL = 10 * 60
# Cache keys of DeArrow lookups that the background service fills.
DEARROW_JOBS = 'job:dearrow:'
_BREAKER_THRESHOLD = 3
_BREAKER_COOLDOWN = 60.0

_dearrow_lock = threading.Lock()
_dearrow_failures = 0
_dearrow_open_until = 0.0


def reset_dearrow_breaker():
    """Reset DeArrow circuit-breaker counters."""
    global _dearrow_failures, _dearrow_open_until
    with _dearrow_lock:
        _dearrow_failures = 0
        _dearrow_open_until = 0.0


def _breaker_open(now=None):
    current = time.monotonic() if now is None else now
    with _dearrow_lock:
        return current < _dearrow_open_until


def _breaker_success():
    global _dearrow_failures, _dearrow_open_until
    with _dearrow_lock:
        _dearrow_failures = 0
        _dearrow_open_until = 0.0


def _breaker_failure(now=None):
    global _dearrow_failures, _dearrow_open_until
    current = time.monotonic() if now is None else now
    with _dearrow_lock:
        _dearrow_failures += 1
        if _dearrow_failures >= _BREAKER_THRESHOLD:
            _dearrow_open_until = current + _BREAKER_COOLDOWN
            _dearrow_failures = 0


def _is_breaker_error(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(exc, (TimeoutError, urllib.error.URLError, OSError))


def _default_get(url, timeout=10):
    return net.request(
        'GET', url, headers={'User-Agent': _USER_AGENT}, timeout=timeout)


def _get_json(url, opener=None):
    raw = (opener or _default_get)(url)
    return json.loads(raw.decode('utf-8'))


def parse_segments(data, video_id):
    """Extract sorted skip segments for video_id from a SponsorBlock
    hash-prefix response (a list of per-video objects)."""
    segments = []
    if not isinstance(data, list):
        return segments
    for entry in data:
        if not isinstance(entry, dict) or entry.get('videoID') != video_id:
            continue
        for segment in entry.get('segments') or []:
            if not isinstance(segment, dict):
                continue
            span = segment.get('segment')
            if (not isinstance(span, (list, tuple)) or len(span) != 2
                    or segment.get('actionType') not in (None, 'skip')):
                continue
            try:
                start, end = float(span[0]), float(span[1])
            except (TypeError, ValueError, OverflowError):
                continue
            if 0 <= start < end < math.inf:
                segments.append({
                    'category': segment.get('category') or '',
                    'start': start,
                    'end': end,
                    'uuid': segment.get('UUID') or '',
                })
    segments.sort(key=lambda item: item['start'])
    return segments


def sb_cache_key(video_id, categories):
    """Cache key of the segments of video_id for a set of categories."""
    digest = hashlib.sha1(','.join(sorted(categories)).encode('utf-8')).hexdigest()[:12]
    return 'sb:%s:%s' % (video_id, digest)


def fetch_segments(video_id, categories=ALL_CATEGORIES, opener=None,
                   timeout=SPONSORBLOCK_TIMEOUT):
    """Fetch SponsorBlock segments using the privacy hash-prefix API."""
    prefix = hashlib.sha256(video_id.encode('utf-8')).hexdigest()[:4]
    query = urllib.parse.urlencode({
        'categories': json.dumps(list(categories)),
        'actionTypes': json.dumps(['skip']),
    })
    url = SPONSORBLOCK_API.format(prefix=prefix) + '?' + query
    try:
        data = _get_json(url, opener or (
            lambda request_url: _default_get(request_url, timeout=timeout)))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:  # No segments known for this hash prefix.
            return []
        raise
    return parse_segments(data, video_id)


class SegmentSkips(object):
    """Decide SponsorBlock skips for one playing file.

    Each segment skips once. A seek on an adaptive stream resumes at the
    chunk start before the target, which can still lie inside the segment,
    so a segment re-arms only after playback leaves the segment.
    """

    def __init__(self, segments):
        self._segments = segments or []
        self._skipped = set()

    def check(self, position):
        """Return the segment to skip at position (seconds), else None."""
        target = None
        for index, segment in enumerate(self._segments):
            # A small tolerance past the end counts as past the segment.
            if not segment['start'] <= position < segment['end'] - 0.5:
                self._skipped.discard(index)
            elif index not in self._skipped:
                self._skipped.add(index)
                if target is None or segment['end'] > target['end']:
                    target = segment
        return target


# The service samples the position once per second.
MAX_STEP = 3.0


def steady(previous, position):
    """True when position continues playback from the previous sample.

    While a seek or a stall recovery runs, Kodi can report a position far
    from the real one (the end of the video, or a point minutes ahead). A
    jump, a stall or a pause gives no trusted position until the next
    sample continues it.
    """
    return (previous is not None and position is not None
            and 0 < position - previous <= MAX_STEP)


def ends_video(segment, total_time):
    """True when segment runs to the end of a video of total_time seconds."""
    return total_time > 0 and segment['end'] >= total_time - 1.0


def parse_branding(data, video_id=''):
    """Pick a DeArrow replacement (title, thumbnail) or (None, None).

    A candidate wins when it is locked or has a non-negative vote score;
    original entries never replace anything.
    """
    if not isinstance(data, dict):
        return None, None
    title = None
    for candidate in data.get('titles') or []:
        if not isinstance(candidate, dict) or candidate.get('original'):
            continue
        if candidate.get('locked') or (candidate.get('votes') or 0) >= 0:
            title = candidate.get('title') or None
            break
    thumbnail = None
    for candidate in data.get('thumbnails') or []:
        if not isinstance(candidate, dict) or candidate.get('original'):
            continue
        if candidate.get('locked') or (candidate.get('votes') or 0) >= 0:
            # DeArrow submits a frame time; the thumbnail service renders the frame.
            timestamp = candidate.get('timestamp')
            if isinstance(timestamp, (int, float)) and video_id:
                thumbnail = DEARROW_THUMBNAIL.format(
                    video_id=urllib.parse.quote(video_id), time=timestamp)
            break
    return title, thumbnail


def fetch_branding(video_id, opener=None, timeout=BRANDING_TIMEOUT):
    url = DEARROW_API.format(video_id=urllib.parse.quote(video_id))
    try:
        # Titles are cosmetic: a slow answer must not hold up the listing.
        data = _get_json(url, opener or (
            lambda request_url: _default_get(request_url, timeout=timeout)))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:  # No DeArrow submissions for this video.
            return None, None
        raise
    return parse_branding(data, video_id)


def apply_dearrow(items, fetch=None, cache=None, ttl=DEARROW_TTL,
                  error_ttl=DEARROW_ERROR_TTL, deadline=DEARROW_DEADLINE,
                  workers=DEARROW_WORKERS):
    """Return copies of video items with DeArrow title and thumbnail applied.

    Reads cached entries first and fetches only misses, with a bounded worker
    pool. fetch(video_id, timeout) gets the time left before the page
    deadline as the timeout, so every worker ends by the deadline and no
    thread outlives the call. Lookups that the deadline cuts off or never
    starts go to the cache queue DEARROW_JOBS for the background service.
    Errors are cached for a short TTL; DeArrow outages open a circuit breaker.
    """
    items = list(items or [])
    if not items:
        return []
    video_ids = list(dict.fromkeys(
        item['id'] for item in items
        if item.get('type') == 'video' and item.get('id')))
    if not video_ids:
        return items

    branding = {}
    if cache is not None:
        cached = cache.get_many(['dearrow:' + vid for vid in video_ids])
        for vid in video_ids:
            key = 'dearrow:' + vid
            if key in cached:
                val = cached[key]
                if isinstance(val, (list, tuple)) and len(val) == 2:
                    branding[vid] = (val[0], val[1])
                else:
                    branding[vid] = (None, None)

    misses = [vid for vid in video_ids if vid not in branding]
    if misses and not _breaker_open():
        fetcher = fetch or fetch_branding
        ends_at = time.monotonic() + deadline

        def run(video_id):
            # Return (status, value); status 'late' means the deadline cut the lookup.
            if _breaker_open():
                return 'skip', None
            try:
                timeout = net.time_left(ends_at, BRANDING_TIMEOUT)
            except TimeoutError:
                return 'late', None
            try:
                return 'ok', fetcher(video_id, timeout=timeout)
            except Exception as exc:  # DeArrow must never break a listing.
                if isinstance(exc, TimeoutError) and timeout < BRANDING_TIMEOUT:
                    return 'late', None  # The page deadline, not DeArrow, set this limit.
                return ('err-breaker' if _is_breaker_error(exc) else 'err'), None

        with ThreadPoolExecutor(max_workers=min(workers, len(misses))) as pool:
            results = dict(zip(misses, pool.map(run, misses)))

        to_cache_ok = {}
        to_cache_err = {}
        late = []
        for vid, (status, value) in results.items():
            if status == 'ok':
                branding[vid] = value
                to_cache_ok['dearrow:' + vid] = [value[0], value[1]]
            elif status == 'late':
                late.append(vid)
            elif status != 'skip':
                to_cache_err['dearrow:' + vid] = [None, None]
                if status == 'err-breaker':
                    _breaker_failure()
        if to_cache_ok:
            _breaker_success()
        elif late:
            # Nothing answered before the deadline: DeArrow is slow or down.
            for _ in late:
                _breaker_failure()

        if cache is not None:
            if to_cache_ok:
                cache.set_many(to_cache_ok, ttl)
            if to_cache_err:
                cache.set_many(to_cache_err, error_ttl)
            if late:
                cache.enqueue(DEARROW_JOBS, late)

    result = []
    for item in items:
        if item.get('type') != 'video':
            result.append(item)
            continue
        title, thumbnail = branding.get(item.get('id'), (None, None))
        if title or thumbnail:
            updated = dict(item)
            if title:
                updated['title'] = title
            if thumbnail:
                updated['thumbnail'] = thumbnail
            result.append(updated)
        else:
            result.append(item)
    return result


def parse_votes(data):
    if not isinstance(data, dict):
        return None
    return {
        'likes': data.get('likes') or 0,
        'dislikes': data.get('dislikes') or 0,
        'rating': data.get('rating') or 0,
    }


def fetch_votes(video_id, opener=None, timeout=RYD_TIMEOUT):
    url = RYD_API.format(video_id=urllib.parse.quote(video_id))
    return parse_votes(_get_json(url, opener or (
        lambda request_url: _default_get(request_url, timeout=timeout))))


_CATEGORY_GROUPS = {
    'sponsorblock_sponsor': ('sponsor', 'selfpromo'),
    'sponsorblock_intro_outro': ('intro', 'outro', 'preview', 'hook'),
    'sponsorblock_interaction': ('interaction',),
    'sponsorblock_filler': ('filler', 'music_offtopic', 'poi_highlight'),
}
# The boolean settings that categories_for reads.
CATEGORY_SETTINGS = ('sponsorblock',) + tuple(_CATEGORY_GROUPS)


def categories_for(settings):
    """Map add-on SponsorBlock toggle settings to API categories.

    settings is a plain dict so the service and tests share this logic;
    an empty list means SponsorBlock is effectively off.
    """
    if not settings.get('sponsorblock', True):
        return []
    categories = []
    for setting_id, group in _CATEGORY_GROUPS.items():
        if settings.get(setting_id, True):
            categories.extend(group)
    return categories
