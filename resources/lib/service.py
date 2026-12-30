# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - SponsorBlock skip and watch history service.

    The plugin resolver stores the video id and the stream URL in the Home
    window properties SmartTube.VideoId and SmartTube.StreamUrl. This service
    acts only while Kodi plays that exact stream: the service fetches and
    caches SponsorBlock segments off the main loop and seeks past each
    segment. When the resolver also stores SmartTube.Item, the service is the
    only writer of the watch history and saves VOD playback positions. The
    service also serves the DASH manifests that the resolver writes. For a
    click, the entry script asks the service first (/resolve): the service
    keeps warm connections to YouTube, starts the video download at once and
    returns the stream. While nothing plays, a background thread refreshes Subscriptions, Live now,
    channel names and pictures and DeArrow lookups (see refresh.py).

    SPDX-License-Identifier: GPL-2.0-only
"""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import json
import os
import shutil
import sys
import threading
import time

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

_init_addon = xbmcaddon.Addon()
ADDON_ID = _init_addon.getAddonInfo('id')
PROFILE = xbmcvfs.translatePath(_init_addon.getAddonInfo('profile'))
_LIB_DIR = os.path.join(_init_addon.getAddonInfo('path'), 'resources', 'lib')
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
del _init_addon

import dash  # noqa: E402
import extras  # noqa: E402
import innertube  # noqa: E402
import library  # noqa: E402
import net  # noqa: E402
import refresh  # noqa: E402
import routes  # noqa: E402

STORE = library.Store(PROFILE)
SAVE_INTERVAL = 30
# Longer than the longest plugin cache lifetime (channel metadata, 7 days).
CACHE_MAX_AGE = 8 * 86400
PRUNE_INTERVAL = 6 * 3600
PRUNE_BOOT_DELAY = 60
MANIFEST_MAX_AGE = 3600
ACTIVE_POLL_INTERVAL = 1
IDLE_POLL_INTERVAL = 5
# Kodi runs Player and Monitor callbacks only inside waitForAbort, so a wait
# that a playback start can end early uses slices of this length.
WAKE_CHECK_INTERVAL = 0.25
WARM_INTERVAL = 30
RYD_TTL = 6 * 3600

_SETTING_IDS = extras.CATEGORY_SETTINGS + ('sponsorblock_notify',)


def _settings():
    addon = xbmcaddon.Addon()
    values = {}
    for setting_id in _SETTING_IDS:
        try:
            values[setting_id] = addon.getSettingBool(setting_id)
        except Exception:
            values[setting_id] = True
    try:
        values['dislikes'] = addon.getSettingBool('dislikes')
    except Exception:
        values['dislikes'] = False
    values['hdr'] = addon.getSetting('hdr') or 'auto'
    values['language'] = addon.getSetting('language') or 'en'
    values['region'] = addon.getSetting('region') or 'US'
    try:
        resp = json.loads(xbmc.executeJSONRPC(
            '{"jsonrpc":"2.0","id":1,"method":"Settings.GetSettingValue",'
            '"params":{"setting":"videoplayer.adjustrefreshrate"}}') or '{}')
        values['adjust_refresh'] = bool((resp.get('result') or {}).get('value'))
    except Exception:
        values['adjust_refresh'] = False
    return values


def _playing_file(player):
    try:
        return player.getPlayingFile() if player.isPlayingVideo() else ''
    except RuntimeError:
        return ''


def _end_playback(player):
    """Leave the video as a natural end would: next queued video, else stop."""
    position = xbmc.getInfoLabel('VideoPlayer.PlaylistPosition')
    length = xbmc.getInfoLabel('VideoPlayer.PlaylistLength')
    if position.isdigit() and length.isdigit() and int(position) < int(length):
        player.playnext()
    else:
        player.stop()


def _history_item(home, video_id):
    try:
        item = json.loads(home.getProperty('SmartTube.Item') or 'null')
    except ValueError:
        return None
    return item if isinstance(item, dict) and item.get('id') == video_id else None


def _record(item, position=None, total=None, create=False):
    """Save progress; later saves never re-add a video the user removed."""
    try:
        STORE.record_progress(item, position, total, create=create)
    except (OSError, ValueError) as exc:
        xbmc.log('[%s] Watch history not saved: %s' % (ADDON_ID, exc),
                 xbmc.LOGWARNING)


def _wait(monitor, wake, seconds):
    """Wait up to seconds and return True on abort.

    A set wake event ends the wait after the current slice, so a new video gets
    SponsorBlock segments before an intro or a sponsor plays.
    """
    deadline = time.monotonic() + seconds
    while not wake.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if monitor.waitForAbort(min(remaining, WAKE_CHECK_INTERVAL)):
            return True
    return monitor.abortRequested()


def _make_monitor(on_settings):
    if isinstance(xbmc.Monitor, type):
        class _Monitor(xbmc.Monitor):
            def onSettingsChanged(self):
                on_settings()
        return _Monitor()
    return xbmc.Monitor()


def _make_player(on_flush, on_start, on_stop):
    if isinstance(xbmc.Player, type):
        class _Player(xbmc.Player):
            def onAVStarted(self):
                on_start()

            def onPlayBackStarted(self):
                on_start()

            def onPlayBackPaused(self):
                on_flush()

            def onPlayBackSeek(self, seek_time, seek_offset):
                on_flush()

            def onPlayBackSeekChapter(self, chapter):
                on_flush()

            def onPlayBackStopped(self):
                on_stop()

            def onPlayBackEnded(self):
                on_stop()

            def onPlayBackError(self):
                on_stop()
        return _Player()
    return xbmc.Player()


class _Resolver(object):
    """Answer the /resolve and /warm requests of the entry script."""

    def __init__(self, home, cache, settings):
        self._home = home
        self._cache = cache
        self._settings = settings
        self.manifests = None
        self._stopping = threading.Event()
        self._warmed_at = None
        self._warm_pool = ThreadPoolExecutor(max_workers=1)
        # library.Cache keeps one SQLite connection per thread, so a fixed pool resolves.
        self._resolve_pool = ThreadPoolExecutor(max_workers=2)
        # SponsorBlock and dislike counts: a separate pool, because a resolve waits for the counts.
        self._extras_pool = ThreadPoolExecutor(max_workers=3)
        self._lock = threading.Lock()
        self._inflight = {}
        self._active_conns = set()
        self._build_version = None

    def warm(self):
        now = time.monotonic()
        with self._lock:
            if self._stopping.is_set():
                return
            if self._warmed_at is not None and now - self._warmed_at < WARM_INTERVAL:
                return
            self._warmed_at = now
            self._warm_pool.submit(net.warm, innertube.BASE_URL)

    def segments(self, video_id, categories):
        """Return (cached segments or None, future or None); one lookup runs per video."""
        key = extras.sb_cache_key(video_id, categories)
        with self._lock:
            future = self._inflight.get(key)
        if future is not None:
            return None, future
        cached = self._cache.get_many([key])
        if key in cached:
            return cached[key], None

        def store(done):
            # The cache gets the segments before the entry ends, so no second lookup starts.
            if not done.cancelled() and done.exception() is None:
                self._cache.set(key, done.result(), extras.SPONSORBLOCK_TTL)
            with self._lock:
                self._inflight.pop(key, None)

        with self._lock:
            future = self._inflight.get(key)
            if future is not None:
                return None, future
            future = self._inflight[key] = self._extras_pool.submit(
                extras.fetch_segments, video_id, categories)
        future.add_done_callback(store)
        return None, future

    def resolve(self, path, query, gone):
        """Return the answer for one play URL, or None when the plugin must handle the URL."""
        cancelled = threading.Event()
        req_conns = set()
        future = self._resolve_pool.submit(self._resolve, path, query, gone, cancelled, req_conns)
        while True:
            try:
                return future.result(timeout=dash._CLIENT_CHECK)
            except FutureTimeout:
                if gone() or self._stopping.is_set():
                    with self._lock:
                        cancelled.set()
                        to_abort = list(req_conns)
                        req_conns.clear()
                        self._active_conns.difference_update(to_abort)
                    for conn in to_abort:
                        conn.abort()
                    return None

    def _resolve(self, path, query, gone, cancelled, req_conns):
        is_gone = lambda: cancelled.is_set() or self._stopping.is_set() or gone()
        opener = self._make_opener(cancelled, req_conns)
        try:
            route = routes.parse_route(path, query)
            if route.action == 'play' and route.video_id:
                return self._play(route.video_id, is_gone, opener, history=route.history)
            if route.action == 'play_channel':
                return self._play_channel(route.channel_id, is_gone, opener)
            if route.action == 'trailer' and route.mode == 'play':
                items = innertube.find_trailers(
                    route.title, route.year, route.media_type, opener=opener, **self._locale())
                if is_gone():
                    return None
                return self._play(items[0]['id'], is_gone, opener) if items else self._failure(32019)
        except Exception as exc:  # The plugin tries again and reports the error to the user.
            if not is_gone():
                xbmc.log('[%s] Resolve failed: %s' % (ADDON_ID, exc), xbmc.LOGWARNING)
        return None

    def _make_opener(self, cancelled, req_conns):
        def post(url, data, headers, timeout):
            if self._stopping.is_set() or cancelled.is_set():
                raise innertube.InnertubeError('Resolve cancelled')
            if innertube._default_opener.__module__ != 'innertube':
                return innertube._default_opener(url, data, headers, timeout)

            def attach(conn):
                with self._lock:
                    if not (self._stopping.is_set() or cancelled.is_set()):
                        req_conns.add(conn)
                        self._active_conns.add(conn)
                        return
                conn.abort()

            def detach(conn):
                with self._lock:
                    req_conns.discard(conn)
                    self._active_conns.discard(conn)

            return net.request('POST', url, data=data, headers=headers, timeout=timeout,
                               idempotent=True, on_connection=attach, on_release=detach)
        return post

    def _locale(self):
        settings = self._settings()
        return {'hl': settings['language'], 'gl': settings['region']}

    @staticmethod
    def _failure(string_id):
        return {'ok': False, 'reason': xbmcaddon.Addon().getLocalizedString(string_id)}

    def _play_channel(self, channel_id, is_gone, opener):
        # Live now stored the stream of the channel; play the stream while the stream is live.
        listed = self._cache.get_many(['live:' + channel_id]).get('live:' + channel_id)
        if listed and listed.get('id'):
            result = self._play(listed['id'], is_gone, opener, live_only=True)
            if result is not None or is_gone():
                return result
        live = innertube.channel_live(channel_id, opener=opener, **self._locale())
        if is_gone():
            return None
        return self._play(live['id'], is_gone, opener, prefer_live=True) if live else self._failure(32013)

    def _votes(self, video_id):
        """Return a function that returns the dislike counts, or None after RYD_TIMEOUT."""
        key = 'ryd:' + video_id
        if not self._settings()['dislikes']:
            return lambda: None
        cached = self._cache.get_many([key])
        if key in cached:
            return lambda: cached[key]
        future = self._extras_pool.submit(extras.fetch_votes, video_id)
        deadline = time.monotonic() + extras.RYD_TIMEOUT

        def result():
            try:
                votes = future.result(timeout=max(0.0, deadline - time.monotonic()))
            except Exception:  # Dislike counts are optional.
                return None
            if votes is not None:
                self._cache.set(key, votes, RYD_TTL)
            return votes
        return result

    def _session(self, video_id, info):
        def pixels(label):
            value = xbmc.getInfoLabel(label)
            return int(value) if value.isdecimal() else 0

        settings = self._settings()
        if settings.get('adjust_refresh'):
            max_width = max_height = 0
        else:
            max_width, max_height = pixels('System.ScreenWidth'), pixels('System.ScreenHeight')
        mode = settings['hdr']
        if mode == 'off':
            hdr = False
        else:
            hdr_types = xbmc.getInfoLabel('System.SupportedHDRTypes')
            if mode == 'auto' and self._build_version is None:
                self._build_version = xbmc.getInfoLabel('System.BuildVersion')
            hdr = dash.hdr_output(mode, hdr_types, self._build_version or '')
        return dash.build_prefetch_session(
            video_id, info.get('adaptive'), self.manifests.port,
            hdr=hdr, max_width=max_width, max_height=max_height,
            captions=info.get('captions') or [], preferred_lang=settings['language'])

    def _play(self, video_id, is_gone, opener, history=False, prefer_live=False, live_only=False):
        """Return the answer for video_id; None when live_only is set and the stream ended."""
        prefer_live = prefer_live or live_only
        categories = [] if prefer_live else extras.categories_for(self._settings())
        if categories:
            self.segments(video_id, categories)
        votes = self._votes(video_id)
        sessions = []

        def make_dash(info):
            if live_only or is_gone():
                return 'none'  # No DASH here, and no other client can help: end the search.
            session = self._session(video_id, info)
            if session is None:
                return ''
            sessions.append(session)
            return session.url

        url, kind, info, client_name = dash.best_stream(
            innertube.player_responses(video_id, opener=opener, prefer_live=prefer_live, **self._locale()),
            make_dash, innertube.choose_stream)
        if is_gone():
            # Kodi cancelled the click: keep the properties of the video that plays.
            for session in sessions:
                session.cancel()
            return None
        if live_only and not (url and info.get('is_live')):  # The listed stream ended.
            return None
        if not url:
            return {'ok': False, 'reason': (info or {}).get('reason') or 'No playable streams'}
        votes = votes()
        if is_gone():
            for session in sessions:
                session.cancel()
            return None
        if sessions:
            self.manifests.register(sessions[0])
            subtitles = sessions[0].subtitles
        else:
            subtitles = [dash.caption_vtt_url(track['url']) for track in info.get('captions') or []]
        title, author = info.get('title') or video_id, info.get('author') or ''
        duration, is_live = info.get('length_seconds') or 0, bool(info.get('is_live'))
        self._home.setProperty('SmartTube.VideoId', video_id)
        self._home.setProperty('SmartTube.StreamUrl', url)
        self._home.setProperty('SmartTube.Item', json.dumps({
            'type': 'video', 'id': video_id, 'title': title, 'author': author,
            'channel_id': info.get('channel_id') or '',
            'thumbnail': 'https://i.ytimg.com/vi/%s/hqdefault.jpg' % video_id,
            'duration': duration, 'is_live': is_live,
        }) if history else '')
        xbmc.log('[%s] Playing %s via %s (%s)' % (ADDON_ID, video_id, client_name, kind), xbmc.LOGINFO)
        return {'ok': True, 'url': url, 'kind': kind, 'title': title, 'author': author,
                'duration': duration, 'is_live': is_live, 'subtitles': subtitles, 'reason': '',
                'plot': 'Likes %s · Dislikes %s' % (votes['likes'], votes['dislikes']) if votes else ''}

    def close(self):
        """End every worker; abort active resolve requests so shutdown does not stall."""
        with self._lock:
            self._stopping.set()
            conns = list(self._active_conns)
            self._active_conns.clear()
        for conn in conns:
            conn.abort()
        for pool in (self._resolve_pool, self._warm_pool, self._extras_pool):
            pool.shutdown(wait=True)


def main():
    settings_dirty = threading.Event()
    flush_requested = threading.Event()
    playback_started = threading.Event()
    manifests = None
    resolver = None

    def on_stop():
        flush_requested.set()
        if manifests is not None:
            manifests.cancel_sessions()
        if resolver is not None:
            resolver.warm()

    def on_start():
        playback_started.set()
        if manifests is not None:
            manifests.mark_playing(_playing_file(player))

    monitor = _make_monitor(settings_dirty.set)
    player = _make_player(flush_requested.set, on_start, on_stop)
    home = xbmcgui.Window(10000)

    cache_dir = os.path.join(PROFILE, 'cache')
    cache = library.Cache(cache_dir)
    cached_settings = _settings()
    # The loop can take seconds to read changed settings; a click needs the new values at once.
    resolver = _Resolver(home, cache, lambda: (
        _settings() if settings_dirty.is_set() else cached_settings))
    manifest_dir = ''
    manifest_is_temp = False
    try:
        manifest_dir, manifest_is_temp = dash.create_manifest_dir(cache_dir)
        server_token = os.urandom(16).hex()
        manifests = resolver.manifests = dash.ManifestServer(
            manifest_dir, server_token=server_token,
            on_resolve=resolver.resolve, on_warm=resolver.warm)
        home.setProperty('SmartTube.ManifestDir', manifest_dir)
        home.setProperty('SmartTube.ServerToken', server_token)
        home.setProperty('SmartTube.ManifestPort', str(manifests.port))
    except OSError as exc:
        # Without the port the resolver plays YouTube's HLS stream.
        home.clearProperty('SmartTube.ManifestDir')
        home.clearProperty('SmartTube.ManifestPort')
        home.clearProperty('SmartTube.ServerToken')
        if manifest_is_temp and manifest_dir:
            shutil.rmtree(manifest_dir, ignore_errors=True)
        manifest_dir = ''
        manifest_is_temp = False
        xbmc.log('[%s] DASH manifests not served: %s' % (ADDON_ID, exc),
                 xbmc.LOGWARNING)
    resolver.warm()

    try:
        STORE.migrate_follows(lambda: library.legacy_setting(PROFILE, 'followed_channels'))
    except OSError as exc:
        xbmc.log('[%s] Followed channels not migrated: %s' % (ADDON_ID, exc),
                 xbmc.LOGWARNING)

    next_prune = time.time() + PRUNE_BOOT_DELAY
    refresher = refresh.Refresher(STORE, cache, log=lambda message: xbmc.log(
        '[%s] %s' % (ADDON_ID, message), xbmc.LOGWARNING))
    refresh_pool = ThreadPoolExecutor(max_workers=1)
    refresh_stop = threading.Event()
    refresh_future = None

    loaded_for = ''
    skips = None
    pending_sb = None
    watched = None
    position = total = None
    dirty_position = False
    sample = None
    saved_at = 0

    def _finish_pending_sb(video_id, future, timeout=None):
        try:
            segments = future.result(timeout=timeout)
        except FutureTimeout:
            return None, True
        except Exception as exc:
            xbmc.log('[%s] SponsorBlock lookup failed: %s' % (ADDON_ID, exc),
                     xbmc.LOGWARNING)
            return None, False
        xbmc.log('[%s] %d SponsorBlock segment(s) for %s'
                 % (ADDON_ID, len(segments), video_id), xbmc.LOGINFO)
        return extras.SegmentSkips(segments), False

    xbmc.log('[%s] SponsorBlock service started' % ADDON_ID, xbmc.LOGINFO)
    try:
        while not monitor.abortRequested():
            if settings_dirty.is_set():
                settings_dirty.clear()
                cached_settings = _settings()
            playback_started.clear()

            playing_file = _playing_file(player)
            if playing_file:
                # Playback comes first: a running refresh ends after the current batch.
                refresh_stop.set()
            elif refresh_future is None or refresh_future.done():
                refresh_stop.clear()
                refresh_future = refresh_pool.submit(
                    refresher.step, refresh_stop,
                    cached_settings['language'], cached_settings['region'])
            if playing_file != loaded_for:
                if (watched is not None and not watched.get('is_live')
                        and position is not None and dirty_position):
                    _record(watched, position, total)
                loaded_for = playing_file
                skips = None
                pending_sb = None
                watched = None
                position = total = None
                dirty_position = False
                sample = None
                flush_requested.clear()
                video_id = home.getProperty('SmartTube.VideoId')
                if (playing_file and video_id
                        and playing_file == home.getProperty('SmartTube.StreamUrl')):
                    watched = _history_item(home, video_id)
                    if watched is not None:
                        # Keep a stored resume point until Kodi reports a position.
                        _record(watched, create=True)
                        saved_at = time.time()
                    is_live = bool(watched and watched.get('is_live'))
                    categories = extras.categories_for(cached_settings)
                    if categories and not is_live:
                        segments, future = resolver.segments(video_id, categories)
                        if future is None:
                            xbmc.log('[%s] %d SponsorBlock segment(s) for %s (cached)'
                                     % (ADDON_ID, len(segments), video_id), xbmc.LOGINFO)
                            skips = extras.SegmentSkips(segments)
                        else:
                            loaded_skips, still_pending = _finish_pending_sb(
                                video_id, future, timeout=0.05)
                            if still_pending:
                                pending_sb = (video_id, future)
                            else:
                                skips = loaded_skips

            if pending_sb is not None and pending_sb[1].done():
                video_id, future = pending_sb
                pending_sb = None
                skips, _ = _finish_pending_sb(video_id, future, timeout=0)

            track_vod = watched is not None and not watched.get('is_live')
            previous, sample = sample, None
            total_time = 0
            if track_vod or skips is not None:
                try:
                    sample, total_time = player.getTime(), player.getTotalTime()
                except RuntimeError:
                    pass
            # Act only on a position that continues the previous sample.
            if extras.steady(previous, sample):
                if track_vod:
                    position, total = sample, total_time or total
                    dirty_position = True
                    if time.time() - saved_at >= SAVE_INTERVAL:
                        _record(watched, position, total)
                        saved_at = time.time()
                        dirty_position = False
                segment = skips.check(sample) if skips is not None else None
                if segment is not None:
                    if extras.ends_video(segment, total_time):
                        _end_playback(player)
                    else:
                        player.seekTime(segment['end'])
                    if cached_settings.get('sponsorblock_notify', True):
                        addon = xbmcaddon.Addon()
                        xbmcgui.Dialog().notification(
                            addon.getAddonInfo('name'),
                            addon.getLocalizedString(32015),
                            addon.getAddonInfo('icon'), 2500)

            if flush_requested.is_set():
                flush_requested.clear()
                if track_vod and position is not None and dirty_position:
                    _record(watched, position, total)
                    saved_at = time.time()
                    dirty_position = False

            if not playing_file and time.time() >= next_prune:
                cache.prune(CACHE_MAX_AGE)
                # Version 0.5.3 left manifests in the persistent cache directory.
                for directory in {cache_dir, manifest_dir}:
                    if directory:
                        dash.prune_manifests(directory, MANIFEST_MAX_AGE)
                next_prune = time.time() + PRUNE_INTERVAL

            active = track_vod or skips is not None or pending_sb is not None
            wait_seconds = ACTIVE_POLL_INTERVAL if active else IDLE_POLL_INTERVAL
            if _wait(monitor, playback_started, wait_seconds):
                break
    finally:
        if (watched is not None and not watched.get('is_live')
                and position is not None and dirty_position):
            _record(watched, position, total)
        refresh_stop.set()
        if manifests is not None:
            home.clearProperty('SmartTube.ManifestPort')
            home.clearProperty('SmartTube.ManifestDir')
            home.clearProperty('SmartTube.ServerToken')
            manifests.close()
        resolver.close()
        # Requests of the refresh end within refresh.BACKGROUND_TIMEOUT.
        refresh_pool.shutdown(wait=True)
        cache.close()
        net.close_all()
        if manifest_is_temp and manifest_dir:
            shutil.rmtree(manifest_dir, ignore_errors=True)
        xbmc.log('[%s] SponsorBlock service stopped' % ADDON_ID, xbmc.LOGINFO)


if __name__ == '__main__':
    main()
