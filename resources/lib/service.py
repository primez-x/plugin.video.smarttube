# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - SponsorBlock skip and watch history service.

    The plugin resolver stores the video id and the stream URL in the Home
    window properties SmartTube.VideoId and SmartTube.StreamUrl. This service
    acts only while Kodi plays that exact stream: the service fetches and
    caches SponsorBlock segments off the main loop and seeks past each
    segment. When the resolver also stores SmartTube.Item, the service is the
    only writer of the watch history and saves VOD playback positions. The
    service also serves the DASH manifests that the resolver writes. While
    nothing plays, a background thread refreshes Subscriptions, Live now,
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
import library  # noqa: E402
import refresh  # noqa: E402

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

_SETTING_IDS = extras.CATEGORY_SETTINGS + ('sponsorblock_notify',)


def _settings():
    addon = xbmcaddon.Addon()
    values = {}
    for setting_id in _SETTING_IDS:
        try:
            values[setting_id] = addon.getSettingBool(setting_id)
        except Exception:
            values[setting_id] = True
    values['language'] = addon.getSetting('language') or 'en'
    values['region'] = addon.getSetting('region') or 'US'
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


def _make_player(on_flush, on_start):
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
                on_flush()

            def onPlayBackEnded(self):
                on_flush()

            def onPlayBackError(self):
                on_flush()
        return _Player()
    return xbmc.Player()


def main():
    settings_dirty = threading.Event()
    flush_requested = threading.Event()
    playback_started = threading.Event()

    monitor = _make_monitor(settings_dirty.set)
    player = _make_player(flush_requested.set, playback_started.set)
    home = xbmcgui.Window(10000)

    cache_dir = os.path.join(PROFILE, 'cache')
    manifests = None
    manifest_dir = ''
    manifest_is_temp = False
    try:
        manifest_dir, manifest_is_temp = dash.create_manifest_dir(cache_dir)
        manifests = dash.ManifestServer(manifest_dir)
        home.setProperty('SmartTube.ManifestDir', manifest_dir)
        home.setProperty('SmartTube.ManifestPort', str(manifests.port))
    except OSError as exc:
        # Without the port the resolver plays YouTube's HLS stream.
        home.clearProperty('SmartTube.ManifestDir')
        home.clearProperty('SmartTube.ManifestPort')
        if manifest_is_temp and manifest_dir:
            shutil.rmtree(manifest_dir, ignore_errors=True)
        manifest_dir = ''
        manifest_is_temp = False
        xbmc.log('[%s] DASH manifests not served: %s' % (ADDON_ID, exc),
                 xbmc.LOGWARNING)

    try:
        STORE.migrate_follows(lambda: library.legacy_setting(PROFILE, 'followed_channels'))
    except OSError as exc:
        xbmc.log('[%s] Followed channels not migrated: %s' % (ADDON_ID, exc),
                 xbmc.LOGWARNING)

    cache = library.Cache(cache_dir)
    cached_settings = _settings()
    sb_pool = ThreadPoolExecutor(max_workers=1)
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

    def _finish_pending_sb(video_id, sb_key, future, timeout=None):
        try:
            segments = future.result(timeout=timeout)
        except FutureTimeout:
            return None, True
        except Exception as exc:
            xbmc.log('[%s] SponsorBlock lookup failed: %s' % (ADDON_ID, exc),
                     xbmc.LOGWARNING)
            return None, False
        cache.set(sb_key, segments, extras.SPONSORBLOCK_TTL)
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
                        sb_key = extras.sb_cache_key(video_id, categories)
                        cached_sb = cache.get_many([sb_key])
                        if sb_key in cached_sb:
                            segments = cached_sb[sb_key]
                            xbmc.log('[%s] %d SponsorBlock segment(s) for %s (cached)'
                                     % (ADDON_ID, len(segments), video_id), xbmc.LOGINFO)
                            skips = extras.SegmentSkips(segments)
                        else:
                            future = sb_pool.submit(
                                extras.fetch_segments, video_id, categories)
                            loaded_skips, still_pending = _finish_pending_sb(
                                video_id, sb_key, future, timeout=0.05)
                            if still_pending:
                                pending_sb = (video_id, sb_key, future)
                            else:
                                skips = loaded_skips

            if pending_sb is not None and pending_sb[2].done():
                video_id, sb_key, future = pending_sb
                pending_sb = None
                skips, _ = _finish_pending_sb(video_id, sb_key, future, timeout=0)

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
        sb_pool.shutdown(wait=False)
        refresh_stop.set()
        # Requests of the refresh end within refresh.BACKGROUND_TIMEOUT.
        refresh_pool.shutdown(wait=True)
        cache.close()
        if manifests is not None:
            home.clearProperty('SmartTube.ManifestPort')
            home.clearProperty('SmartTube.ManifestDir')
            manifests.close()
        if manifest_is_temp and manifest_dir:
            shutil.rmtree(manifest_dir, ignore_errors=True)
        xbmc.log('[%s] SponsorBlock service stopped' % ADDON_ID, xbmc.LOGINFO)


if __name__ == '__main__':
    main()
