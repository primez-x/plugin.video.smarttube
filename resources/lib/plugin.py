# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - plugin entry point.

    Browsing, search and playback with no API key and no sign-in.
    See innertube.py for the network layer, library.py for the local
    subscriptions, history and saved lists, and routes.py for the
    plugin.video.youtube-compatible URL shapes.

    SPDX-License-Identifier: GPL-2.0-only
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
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
import routes  # noqa: E402

CHANNEL_VIDEOS_PARAMS = 'EgZ2aWRlb3M%3D'
STORE = library.Store(PROFILE)
CACHE = library.Cache(os.path.join(PROFILE, 'cache'))
PAGE_SIZE = 60
FEED_TTL = 15 * 60
LIVE_TTL = 5 * 60
RELATED_TTL = 6 * 3600
CHART_TTL = 6 * 3600
CHANNEL_TTL = 7 * 86400
DEARROW_TTL = 86400
EXPLORE_TTL = 20 * 60
TRENDING_TTL = 20 * 60
LISTING_TTL = 5 * 60
RYD_TTL = 6 * 3600
CHANNEL_BACKFILL_LIMIT = 12
# Batches fetched after the channel list is shown (about 240 channels).
CHANNEL_BACKFILL_ROUNDS = 20
# Fields kept for saved videos, channels and playlists.
_ITEM_FIELDS = ('type', 'id', 'title', 'author', 'thumbnail', 'duration',
                'channel_id', 'views', 'published', 'is_live')
_CONTEXT_LABEL_IDS = (32017, 32018, 32070, 32071, 32072, 32073, 32076, 32077)
_STATE = threading.local()

# (string, path, icon) for the main menu; hubs and widgets use the same paths.
SECTIONS = (
    (32050, 'subscriptions', 'DefaultRecentlyAddedEpisodes.png'),
    (32051, 'continue', 'DefaultInProgressShows.png'),
    (32052, 'recommended', 'DefaultFavourites.png'),
    (32053, 'trending', 'DefaultMusicTop100.png'),
    (32016, 'live_now', 'DefaultAddonPVRClient.png'),
    (32054, 'history', 'DefaultMusicRecentlyPlayed.png'),
    (32055, 'watch_later', 'DefaultVideoPlaylists.png'),
    (32056, 'channels', 'DefaultUser.png'),
    (32057, 'playlists', 'DefaultPlaylist.png'),
    (32010, 'search', 'DefaultAddonsSearch.png'),
    (32059, 'explore/music', 'DefaultMusicVideos.png'),
    (32060, 'explore/gaming', 'DefaultGameAddons.png'),
    (32061, 'explore/news', 'DefaultGenre.png'),
    (32062, 'explore/sports', 'DefaultGenre.png'),
    (32063, 'explore/live', 'DefaultAddonPVRClient.png'),
    (32064, 'explore/learning', 'DefaultGenre.png'),
    (32065, 'explore/fashion', 'DefaultGenre.png'),
)


def _addon():
    addon = getattr(_STATE, 'addon', None)
    return addon if addon is not None else xbmcaddon.Addon()


def _log(message, level=xbmc.LOGINFO):
    xbmc.log('[%s] %s' % (ADDON_ID, message), level)


def _notify(message):
    addon = _addon()
    xbmcgui.Dialog().notification(
        addon.getAddonInfo('name'), message,
        addon.getAddonInfo('icon'), 4000)


def _setting_bool(setting_id, default=False):
    try:
        return _addon().getSettingBool(setting_id)
    except Exception:
        return default


def _locale():
    addon = _addon()
    language = addon.getSetting('language') or 'en'
    region = addon.getSetting('region') or 'US'
    return language, region


def _context_labels():
    addon = _addon()
    return {string_id: addon.getLocalizedString(string_id)
            for string_id in _CONTEXT_LABEL_IDS}


class _Saved(object):
    """IDs in the local lists, loaded lazily once per listing."""

    def __init__(self, follows=None, watch_later=None, playlists=None, history=None):
        self._follows = None if follows is None else {e['id'] for e in follows}
        self._watch_later = None if watch_later is None else {e['id'] for e in watch_later}
        self._playlists = None if playlists is None else {e['id'] for e in playlists}
        self._resume = None if history is None else library.resume_points(history)

    @property
    def follows(self):
        if self._follows is None:
            self._follows = {entry['id'] for entry in STORE.load('follows')}
        return self._follows

    @property
    def watch_later(self):
        if self._watch_later is None:
            self._watch_later = {entry['id'] for entry in STORE.load('watch_later')}
        return self._watch_later

    @property
    def playlists(self):
        if self._playlists is None:
            self._playlists = {entry['id'] for entry in STORE.load('playlists')}
        return self._playlists

    @property
    def resume(self):
        if self._resume is None:
            self._resume = library.resume_points(STORE.load('history'))
        return self._resume


def _manage_url(root, op, list_name, item):
    if op == 'add':
        saved = dict((key, item[key]) for key in _ITEM_FIELDS if item.get(key))
        return routes.build_url(root, 'manage', op=op, list=list_name,
                                item=json.dumps(saved, ensure_ascii=False))
    return routes.build_url(root, 'manage', op=op, list=list_name, id=item['id'])


def _toggle(root, labels, label_add, label_remove, list_name, item, saved):
    op = 'remove' if saved else 'add'
    return (labels[label_remove if saved else label_add],
            'RunPlugin(%s)' % _manage_url(root, op, list_name, item))


def _open(root, path, **params):
    return 'ActivateWindow(Videos,%s,return)' % routes.build_url(root, path, **params)


def _context_menu(root, item, saved, labels, extra):
    menu = []
    channel_id = item['id'] if item['type'] == 'channel' else item.get('channel_id')
    if item['type'] == 'video':
        if channel_id:
            menu.append((labels[32070], _open(root, 'channel/' + channel_id)))
        menu.append((labels[32071], _open(root, 'related', video_id=item['id'])))
        menu.append(_toggle(root, labels, 32072, 32073, 'watch_later', item,
                            item['id'] in saved.watch_later))
    elif item['type'] == 'playlist':
        menu.append(_toggle(root, labels, 32076, 32077, 'playlists', item,
                            item['id'] in saved.playlists))
    if channel_id:
        channel = {'type': 'channel', 'id': channel_id,
                   'title': item['title'] if item['type'] == 'channel' else item.get('author'),
                   'thumbnail': item.get('thumbnail') if item['type'] == 'channel' else ''}
        menu.append(_toggle(root, labels, 32017, 32018, 'follows', channel,
                            channel_id in saved.follows))
    if extra:
        menu.extend(extra)
    return menu


def _make_item(root, item, saved, labels, extra=(), history=True):
    if item['type'] == 'video':
        if item.get('is_live') and item.get('channel_id'):
            url = routes.build_url(root, 'play', channel_id=item['channel_id'], live=1)
        else:
            url = routes.build_url(root, 'play', video_id=item['id'],
                                   history=1 if history else '')
        is_folder = False
    elif item['type'] == 'channel':
        url = routes.build_url(root, 'channel/' + item['id'])
        is_folder = True
    else:
        url = routes.build_url(root, 'playlist/' + item['id'])
        is_folder = True
    list_item = xbmcgui.ListItem(label=item.get('title') or item['id'], offscreen=True)
    if item.get('thumbnail'):
        list_item.setArt({'thumb': item['thumbnail'],
                          'icon': item['thumbnail'],
                          'landscape': item['thumbnail'],
                          'fanart': item['thumbnail']})
    info = list_item.getVideoInfoTag()
    info.setTitle(item.get('title') or item['id'])
    if item.get('author'):
        info.setWriters([item['author']])
    plot_parts = [part for part in (item.get('author'), item.get('views'),
                                    item.get('published')) if part]
    if plot_parts:
        info.setPlot(' • '.join(plot_parts))
    if item.get('duration'):
        info.setDuration(item['duration'])
    if item['type'] == 'video' and item['id'] in saved.resume:
        info.setResumePoint(*saved.resume[item['id']])
    list_item.setProperty('Starlight.Source', 'YouTube')
    list_item.setProperty('IsLive', 'true' if item.get('is_live') else 'false')
    list_item.setProperty('Starlight.IsLive', 'true' if item.get('is_live') else 'false')
    list_item.setProperty('IsPlayable', 'false' if is_folder else 'true')
    channel_id = item['id'] if item['type'] == 'channel' else item.get('channel_id')
    if channel_id:
        list_item.setProperty('SmartTube.ChannelId', channel_id)
    list_item.addContextMenuItems(_context_menu(root, item, saved, labels, extra))
    return url, list_item, is_folder


def _make_folder(url, label, icon='DefaultFolder.png', context=()):
    list_item = xbmcgui.ListItem(label=label, offscreen=True)
    list_item.setArt({'icon': icon, 'thumb': icon})
    list_item.addContextMenuItems(list(context))
    return url, list_item, True


def _add_entries(handle, entries):
    if entries:
        xbmcplugin.addDirectoryItems(handle, entries, len(entries))


def _finish_listing(handle, succeeded=True):
    xbmcplugin.setContent(handle, 'videos')
    if succeeded:
        xbmcplugin.endOfDirectory(handle)
    else:
        xbmcplugin.endOfDirectory(handle, succeeded=False)


def _next_url(root, route, continuation):
    if route.action == 'search':
        return routes.build_url(root, 'search', q=route.query, continuation=continuation)
    if route.action == 'channel':
        return routes.build_url(root, 'channel/' + route.channel_id, continuation=continuation)
    if route.action == 'playlist':
        return routes.build_url(root, 'playlist/' + route.playlist_id, continuation=continuation)
    return routes.build_url(root, 'browse/' + route.browse_id, continuation=continuation)


def _show_items(handle, base, items, next_url='', extra=None, saved=None):
    """List items; extra(item) adds section-specific context menu entries."""
    if _setting_bool('dearrow', True) and any(item.get('type') == 'video' for item in items):
        items = extras.apply_dearrow(items, cache=CACHE, ttl=DEARROW_TTL)
    root = routes.base_root(base)
    saved = saved if saved is not None else _Saved()
    labels = _context_labels()
    entries = [_make_item(root, item, saved, labels, extra(item) if extra else ())
               for item in items]
    if next_url:
        entries.append(_make_folder(next_url, _addon().getLocalizedString(32012)))
    _add_entries(handle, entries)
    _finish_listing(handle)


def _has_listing_items(listing):
    return bool(listing[0])


def _show_listing(handle, base, route, listing):
    """List one InnerTube page with a link to the next one."""
    items, continuation = listing
    root = routes.base_root(base)
    _show_items(handle, root, items,
                _next_url(root, route, continuation) if continuation else '')


def _page_path(route):
    return 'explore/' + route.category if route.action == 'explore' else route.action


def _show_page(handle, base, items, route, extra=None, saved=None):
    """List one page of a local list."""
    start = (route.page - 1) * PAGE_SIZE
    more = len(items) > start + PAGE_SIZE
    root = routes.base_root(base)
    _show_items(handle, root, items[start:start + PAGE_SIZE],
                routes.build_url(root, _page_path(route), page=route.page + 1) if more else '',
                extra, saved=saved)


def _home(handle, base):
    addon = _addon()
    root = routes.base_root(base)
    entries = [_make_folder(routes.build_url(root, path),
                            addon.getLocalizedString(string_id), icon)
               for string_id, path, icon in SECTIONS]
    _add_entries(handle, entries)
    _finish_listing(handle)


def _hdr_output():
    """True when Kodi can show HDR video from an inputstream add-on.

    Kodi 21 passes the colour data of add-on streams but never sets the HDR
    type, so the display shows HDR video as SDR with wrong colours. Kodi 22
    sets the type (xbmc commit 085c4d3, "[InputStreamAddon] Implemented HDR
    types"). A Kodi 21 build with that commit still reports 21, so the hdr
    setting 'on' skips the version check.
    """
    mode = _addon().getSetting('hdr') or 'auto'
    if mode == 'off' or not xbmc.getInfoLabel('System.SupportedHDRTypes'):
        return False
    major = xbmc.getInfoLabel('System.BuildVersion').partition('.')[0]
    return mode == 'on' or (major.isdigit() and int(major) >= 22)


def _dash_manifest(video_id, info, port, manifest_dir=None):
    """Write the MPD of a video that is not live; return (url, 'dash') or ('', '').

    The service serves the manifest directory on port.
    """
    if info.get('is_live') or not port:
        return '', ''
    manifest = dash.manifest(info.get('adaptive'), hdr=_hdr_output())
    if not manifest:
        return '', ''
    # One file per video: the service treats a new URL as a new video.
    name = dash.manifest_name(video_id)
    if not name:
        return '', ''
    directory = manifest_dir or CACHE.directory
    try:
        library.write_text(os.path.join(directory, name), manifest)
    except OSError as exc:
        _log('Cannot write the DASH manifest of %s: %s' % (video_id, exc), xbmc.LOGWARNING)
        return '', ''
    return 'http://127.0.0.1:%s/%s' % (port, name), 'dash'


def _playback(video_id, language=None, region=None, prefer_live=False):
    """Return (url, kind, info, client_name) of the best stream; url is '' without one.

    DASH from the adaptive formats of any client wins, then the first manifest,
    then the first progressive file. Each client is asked once, in order. A
    manifest stops the search when no DASH can follow: for a live video, or
    while the service serves no manifests.
    """
    if language is None or region is None:
        language, region = _locale()
    home = xbmcgui.Window(10000)
    port = home.getProperty('SmartTube.ManifestPort')
    port = port if port.isdigit() else ''
    manifest_dir = home.getProperty('SmartTube.ManifestDir') or CACHE.directory
    # Without a stream, the first playable response gives the reason, else the last one.
    best, shown = None, (None, '')
    try:
        for info, client_name in innertube.player_responses(
                video_id, hl=language, gl=region, prefer_live=prefer_live):
            if not (shown[0] and shown[0]['playable']):
                shown = (info, client_name)
            if not info['playable']:
                continue
            url, kind = _dash_manifest(video_id, info, port, manifest_dir=manifest_dir)
            if url:
                return url, kind, info, client_name
            url, kind = innertube.choose_stream(info)
            manifest = kind in ('dash', 'hls')
            if manifest and (info.get('is_live') or not port):
                return url, kind, info, client_name
            if url and (best is None or (manifest and best[1] == 'progressive')):
                best = (url, kind, info, client_name)
    except innertube.InnertubeError as exc:
        _log('Playback failed for %s: %s' % (video_id, exc), xbmc.LOGWARNING)
    return best or ('', '') + shown


def _resolve_play(handle, video_id, history=False, prefer_live=False):
    want_dislikes = _setting_bool('dislikes', False)
    votes = None
    votes_pool = None
    votes_future = None
    votes_started = 0.0
    if want_dislikes:
        cached = CACHE.get_many(['ryd:' + video_id])
        if ('ryd:' + video_id) in cached:
            votes = cached['ryd:' + video_id]
        else:
            votes_started = time.monotonic()
            votes_pool = ThreadPoolExecutor(max_workers=1)
            votes_future = votes_pool.submit(extras.fetch_votes, video_id)
    try:
        url, kind, info, client_name = _playback(video_id, prefer_live=prefer_live)
        if not url:
            reason = (info or {}).get('reason') or 'No playable streams'
            _notify(reason)
            xbmcplugin.setResolvedUrl(
                handle, False, xbmcgui.ListItem(path=''))
            return
        if votes_future is not None:
            remaining = max(0.0, extras.RYD_TIMEOUT - (time.monotonic() - votes_started))
            try:
                votes = votes_future.result(timeout=remaining)
            except Exception:
                votes = None
            else:
                if votes is not None:
                    CACHE.set('ryd:' + video_id, votes, RYD_TTL)
    finally:
        if votes_pool is not None:
            votes_pool.shutdown(wait=False)
    _log('Playing %s via %s (%s)' % (video_id, client_name, kind))
    # The service skips SponsorBlock segments and records the watch history
    # only while Kodi plays this stream.
    home = xbmcgui.Window(10000)
    home.setProperty('SmartTube.VideoId', video_id)
    home.setProperty('SmartTube.StreamUrl', url)
    home.setProperty('SmartTube.Item', json.dumps({
        'type': 'video', 'id': video_id, 'title': info.get('title') or video_id,
        'author': info.get('author') or '', 'channel_id': info.get('channel_id') or '',
        'thumbnail': 'https://i.ytimg.com/vi/%s/hqdefault.jpg' % video_id,
        'duration': info.get('length_seconds') or 0, 'is_live': info.get('is_live'),
    }) if history else '')
    list_item = xbmcgui.ListItem(path=url)
    list_item.setProperty('Starlight.Source', 'YouTube')
    list_item.setProperty('IsLive', 'true' if info.get('is_live') else 'false')
    list_item.setProperty('Starlight.IsLive', 'true' if info.get('is_live') else 'false')
    video_info = list_item.getVideoInfoTag()
    video_info.setTitle(info.get('title') or video_id)
    if info.get('author'):
        video_info.setWriters([info['author']])
    if info.get('length_seconds'):
        video_info.setDuration(info['length_seconds'])
    if votes:
        video_info.setPlot('Likes %s · Dislikes %s' % (
            votes['likes'], votes['dislikes']))
    if kind in ('dash', 'hls'):
        list_item.setProperty('inputstream', 'inputstream.adaptive')
        list_item.setProperty(
            'inputstream.adaptive.manifest_type',
            'mpd' if kind == 'dash' else 'hls')
        list_item.setMimeType(
            'application/dash+xml' if kind == 'dash'
            else 'application/vnd.apple.mpegurl')
    subtitles = [track['url'] + '&fmt=vtt' if '?' in track['url']
                 else track['url'] + '?fmt=vtt'
                 for track in info.get('captions') or []]
    if subtitles:
        list_item.setSubtitles(subtitles)
    xbmcplugin.setResolvedUrl(handle, True, list_item)


def _play_channel_live(handle, channel_id, language=None, region=None):
    if language is None or region is None:
        language, region = _locale()
    try:
        live = innertube.channel_live(channel_id, hl=language, gl=region)
    except (innertube.InnertubeError, OSError, ValueError):
        _log('Live channel lookup failed', xbmc.LOGWARNING)
        live = None
    if not live:
        _notify(_addon().getLocalizedString(32013))
        xbmcplugin.setResolvedUrl(
            handle, False, xbmcgui.ListItem(path=''))
        return
    _resolve_play(handle, live['id'], prefer_live=True)


def _trailer(handle, base, route, language=None, region=None):
    if language is None or region is None:
        language, region = _locale()
    items = innertube.find_trailers(
        route.title, route.year, route.media_type, hl=language, gl=region)
    if route.mode == 'lookup':
        # Preserve the original title and art used by the trailer rank.
        root = routes.base_root(base)
        saved = _Saved()
        labels = _context_labels()
        entries = [_make_item(root, item, saved, labels, history=False) for item in items]
        _add_entries(handle, entries)
        _finish_listing(handle)
    elif items:
        _resolve_play(handle, items[0]['id'])
    else:
        _notify(_addon().getLocalizedString(32019))
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(path=''))


def _followed_ids():
    return [entry['id'] for entry in STORE.load('follows')]


def _live_now(handle, base, route, language=None, region=None):
    if language is None or region is None:
        language, region = _locale()
    follows = STORE.load('follows')
    channels = innertube.channel_ids(
        [entry['id'] for entry in follows] + innertube.channel_ids(route.channel_ids))
    cached = CACHE.get_many(['live:' + cid for cid in channels])
    missing = [cid for cid in channels if ('live:' + cid) not in cached]
    fetched_items = []
    failures = []
    if missing:
        fetched_items, failures = innertube.live_now(
            missing,
            lookup=lambda cid: innertube.channel_live(cid, hl=language, gl=region))
        live_by_channel = {item['channel_id']: item for item in fetched_items}
        failed_set = set(failures)
        to_cache = {'live:' + cid: live_by_channel.get(cid)
                    for cid in missing if cid not in failed_set}
        if to_cache:
            CACHE.set_many(to_cache, LIVE_TTL)
    items = [cached['live:' + cid] for cid in channels
             if ('live:' + cid) in cached and cached['live:' + cid]]
    items.extend(fetched_items)
    items.sort(key=lambda item: (
        item.get('author', '').casefold(), item['channel_id']))
    root = routes.base_root(base)
    saved = _Saved(follows=follows)
    labels = _context_labels()
    entries = [_make_item(root, item, saved, labels) for item in items]
    _add_entries(handle, entries)
    if failures:
        _notify(_addon().getLocalizedString(32023))
    _finish_listing(handle, not failures or len(failures) < len(channels))


def _subscriptions(handle, base, route):
    follows = STORE.load('follows')
    channels = [entry['id'] for entry in follows]
    if not channels:
        _show_page(handle, base, [], route, saved=_Saved(follows=follows))
        return
    subs_key = 'subs:' + hashlib.sha1(','.join(channels).encode('utf-8')).hexdigest()
    cached_subs = CACHE.get_many([subs_key])
    if subs_key in cached_subs:
        _show_page(handle, base, cached_subs[subs_key], route, saved=_Saved(follows=follows))
        return
    cached_feeds = CACHE.get_many(['feed:' + cid for cid in channels])
    missing = [cid for cid in channels if ('feed:' + cid) not in cached_feeds]
    fetched, failures = innertube._parallel(innertube.channel_feed, missing)
    if fetched:
        CACHE.set_many({'feed:' + cid: uploads for cid, uploads in fetched.items()}, FEED_TTL)
    if failures:
        _log('Feeds failed for %s' % ', '.join(failures), xbmc.LOGWARNING)
    if failures and len(failures) == len(channels):
        _notify(_addon().getLocalizedString(32084))
        _finish_listing(handle, False)
        return
    items = []
    for cid in channels:
        uploads = fetched.get(cid) if cid in fetched else cached_feeds.get('feed:' + cid)
        if uploads:
            items.extend(uploads)
    items.sort(key=lambda item: item['id'])
    items.sort(key=lambda item: item.get('date', ''), reverse=True)
    if not failures:
        CACHE.set(subs_key, items, FEED_TTL)
    _show_page(handle, base, items, route, saved=_Saved(follows=follows))


def _history_context(base):
    addon = _addon()
    root = routes.base_root(base)
    remove_label = addon.getLocalizedString(32074)
    clear = (addon.getLocalizedString(32075), 'RunPlugin(%s)' % routes.build_url(
        root, 'manage', op='clear', list='history'))
    return lambda item: [(remove_label, 'RunPlugin(%s)' % _manage_url(
        root, 'remove', 'history', item)), clear]


def _backfill_channels(follows, limit, tried, language=None, region=None):
    """Fetch the missing title or thumbnail of up to limit followed channels.

    Return (follows, more). tried holds the channels that an earlier call
    fetched, so a channel that fails is not fetched again. more is true when
    this call used the whole limit and so more channels may need a fetch.
    """
    missing = [entry['id'] for entry in follows
               if (not entry.get('title') or not entry.get('thumbnail'))
               and entry['id'] not in tried]
    if not missing:
        return follows, False
    cached = CACHE.get_many(['channel:' + cid for cid in missing])
    found = {cid: cached['channel:' + cid]
             for cid in missing if ('channel:' + cid) in cached}
    uncached = [cid for cid in missing if cid not in found][:limit]
    tried.update(uncached)
    if uncached:
        if language is None or region is None:
            language, region = _locale()
        fetched, _ = innertube._parallel(
            lambda cid: innertube.channel_metadata(cid, hl=language, gl=region),
            uncached)
        if fetched:
            CACHE.set_many(
                {'channel:' + cid: meta for cid, meta in fetched.items()}, CHANNEL_TTL)
            found.update(fetched)
    if found:
        STORE.update('follows', found)
        follows = [dict(entry, **found[entry['id']])
                   if entry['id'] in found else entry
                   for entry in follows]
    return follows, len(uncached) == limit


def _channels(handle, base, language=None, region=None):
    # The first batch comes before the list; the rest follows after the list is shown.
    tried = set()
    follows, more = _backfill_channels(
        STORE.load('follows'), CHANNEL_BACKFILL_LIMIT, tried, language, region)
    root = routes.base_root(base)
    entries = [_make_folder(routes.build_url(root, 'import_subscriptions'),
                            _addon().getLocalizedString(32081), 'DefaultAddSource.png')]
    channels = sorted((dict(entry, type='channel') for entry in follows),
                      key=lambda entry: (entry.get('title') or entry['id']).casefold())
    saved = _Saved(follows=follows)
    labels = _context_labels()
    entries.extend(_make_item(root, channel, saved, labels) for channel in channels)
    _add_entries(handle, entries)
    _finish_listing(handle)
    monitor = xbmc.Monitor()
    for _ in range(CHANNEL_BACKFILL_ROUNDS):
        if not more or monitor.abortRequested():
            break
        follows, more = _backfill_channels(
            follows, CHANNEL_BACKFILL_LIMIT, tried, language, region)


def _search_menu(handle, base):
    addon = _addon()
    root = routes.base_root(base)
    entries = [_make_folder(routes.build_url(root, 'search/new'),
                            addon.getLocalizedString(32058), 'DefaultAddonsSearch.png')]
    remove_label = addon.getLocalizedString(32078)
    clear = (addon.getLocalizedString(32079), 'RunPlugin(%s)' % routes.build_url(
        root, 'manage', op='clear', list='searches'))
    for entry in STORE.load('searches'):
        entries.append(_make_folder(
            routes.build_url(root, 'search', q=entry['id']),
            entry['id'], 'DefaultAddonsSearch.png', context=[
                (remove_label, 'RunPlugin(%s)' % routes.build_url(
                    root, 'manage', op='remove', list='searches', id=entry['id'])),
                clear]))
    _add_entries(handle, entries)
    _finish_listing(handle)


def _search_prompt(handle, base):
    query = xbmcgui.Dialog().input(_addon().getLocalizedString(32010)).strip()
    _finish_listing(handle, False)
    if query:
        STORE.add('searches', {'id': query})
        xbmc.executebuiltin('Container.Update(%s)' % routes.build_url(
            base, 'search', q=query))


def _import_subscriptions(handle):
    addon = _addon()
    path = xbmcgui.Dialog().browseSingle(1, addon.getLocalizedString(32082), 'files', '.csv')
    if handle >= 0:
        _finish_listing(handle, False)
    if not path:
        return
    handle_file = xbmcvfs.File(path)
    try:
        text = handle_file.read()
    finally:
        handle_file.close()
    added = STORE.import_follows(library.parse_takeout_csv(text))
    _notify(addon.getLocalizedString(32083) % added)
    xbmc.executebuiltin('Container.Refresh')


def _manage(route):
    addon = _addon()
    if route.op == 'clear' and not xbmcgui.Dialog().yesno(
            addon.getAddonInfo('name'), addon.getLocalizedString(32086)):
        return
    if route.op == 'add':
        if route.list_name == 'follows':
            innertube.channel_ids([route.item['id']])
        STORE.add(route.list_name, route.item)
    elif route.op == 'remove':
        STORE.remove(route.list_name, route.item['id'])
    else:
        STORE.clear(route.list_name)
    xbmc.executebuiltin('Container.Refresh')


def _listing_key(kind, language, region, *parts):
    digest = hashlib.sha1('\0'.join(parts).encode('utf-8')).hexdigest()
    return '%s:%s:%s:%s' % (kind, language, region, digest)


def _section(handle, base, route, language=None, region=None):
    """List one app section; return False when the route is not a section."""
    if language is None or region is None:
        language, region = _locale()
    if route.action == 'subscriptions':
        _subscriptions(handle, base, route)
    elif route.action == 'continue':
        history = STORE.load('history')
        _show_items(handle, base, library.continue_items(history),
                    extra=_history_context(base), saved=_Saved(history=history))
    elif route.action == 'history':
        history = STORE.load('history')
        _show_page(handle, base, history, route,
                   extra=_history_context(base), saved=_Saved(history=history))
    elif route.action == 'watch_later':
        watch_later = STORE.load('watch_later')
        _show_page(handle, base, watch_later, route,
                   saved=_Saved(watch_later=watch_later))
    elif route.action == 'playlists':
        playlists = STORE.load('playlists')
        _show_page(handle, base, [dict(entry, type='playlist') for entry in playlists],
                   route, saved=_Saved(playlists=playlists))
    elif route.action == 'channels':
        _channels(handle, base, language=language, region=region)
    elif route.action == 'trending':
        def fetch_trending():
            chart = CACHE.get('chart:' + region, CHART_TTL, lambda: innertube.trending_chart(
                hl=language, gl=region))
            return innertube.trending(hl=language, gl=region, chart=chart)[0]
        items = CACHE.get('trending:%s:%s' % (region, language), TRENDING_TTL,
                          fetch_trending, store=bool)
        _show_items(handle, base, items)
    elif route.action == 'recommended':
        history = STORE.load('history')
        items = library.recommended(history, lambda video_id: CACHE.get(
            'related:%s:%s:%s' % (video_id, language, region), RELATED_TTL,
            lambda: innertube.related(video_id, hl=language, gl=region), store=bool))
        if not items:
            # New installs have no history yet; show what is popular instead.
            return _section(handle, base, routes.Route('trending'),
                            language=language, region=region)
        _show_items(handle, base, items, saved=_Saved(history=history))
    elif route.action == 'related':
        items = CACHE.get(
            'related:%s:%s:%s' % (route.video_id, language, region), RELATED_TTL,
            lambda: innertube.related(route.video_id, hl=language, gl=region), store=bool)
        _show_items(handle, base, items)
    elif route.action == 'explore':
        # Category pages return up to a few hundred videos in one response.
        items = CACHE.get(
            'explore:%s:%s:%s' % (route.category, language, region), EXPLORE_TTL,
            lambda: innertube.explore(route.category, hl=language, gl=region)[0], store=bool)
        _show_page(handle, base, items, route)
    elif route.action == 'live_now':
        _live_now(handle, base, route, language=language, region=region)
    elif route.action == 'search_menu':
        _search_menu(handle, base)
    else:
        return False
    return True


def main(argv=None):
    _STATE.addon = xbmcaddon.Addon()
    argv = argv if argv is not None else sys.argv
    base = argv[0]
    handle = int(argv[1]) if len(argv) > 1 else -1
    query_string = argv[2][1:] if len(argv) > 2 else ''
    path = urlparse(base).path
    route = None
    try:
        route = routes.parse_route(path, query_string)
        STORE.migrate_follows(lambda: library.legacy_setting(PROFILE, 'followed_channels'))
        language, region = _locale()
        if route.action == 'home':
            _home(handle, base)
        elif _section(handle, base, route, language=language, region=region):
            pass
        elif route.action == 'trailer':
            _trailer(handle, base, route, language=language, region=region)
        elif route.action == 'manage':
            _manage(route)
        elif route.action == 'import_subscriptions':
            _import_subscriptions(handle)
        elif route.action == 'search_prompt':
            _search_prompt(handle, base)
        elif route.action == 'search':
            listing = CACHE.get(
                _listing_key('search', language, region, route.query, route.continuation),
                LISTING_TTL,
                lambda: list(innertube.search(
                    route.query, continuation=route.continuation,
                    hl=language, gl=region)),
                store=_has_listing_items)
            _show_listing(handle, base, route, listing)
        elif route.action == 'browse':
            listing = CACHE.get(
                _listing_key('browse', language, region, route.browse_id, route.continuation),
                LISTING_TTL,
                lambda: list(innertube.browse(
                    route.browse_id, continuation=route.continuation,
                    hl=language, gl=region)),
                store=_has_listing_items)
            _show_listing(handle, base, route, listing)
        elif route.action == 'channel':
            listing = CACHE.get(
                _listing_key('channel_list', language, region, route.channel_id, route.continuation),
                LISTING_TTL,
                lambda: list(innertube.browse(
                    route.channel_id, params=CHANNEL_VIDEOS_PARAMS,
                    continuation=route.continuation,
                    hl=language, gl=region)),
                store=_has_listing_items)
            _show_listing(handle, base, route, listing)
        elif route.action == 'playlist':
            browse_id = route.playlist_id
            if not browse_id.startswith('VL'):
                browse_id = 'VL' + browse_id
            listing = CACHE.get(
                _listing_key('playlist', language, region, browse_id, route.continuation),
                LISTING_TTL,
                lambda: list(innertube.browse(
                    browse_id, continuation=route.continuation,
                    hl=language, gl=region)),
                store=_has_listing_items)
            _show_listing(handle, base, route, listing)
        elif route.action == 'play_channel':
            _play_channel_live(handle, route.channel_id, language=language, region=region)
        elif route.action == 'play':
            if route.video_id:
                _resolve_play(handle, route.video_id, route.history)
            else:
                _notify(_addon().getLocalizedString(32014))
                xbmcplugin.setResolvedUrl(
                    handle, False, xbmcgui.ListItem(path=''))
        else:
            _home(handle, base)
    except Exception as exc:  # Never leave Kodi spinning on an error.
        _log('Failed %s: %s' % (route, exc), xbmc.LOGERROR)
        _notify(str(exc))
        if (route and (route.action in ('play', 'play_channel')
                       or (route.action == 'trailer' and route.mode == 'play'))) or (
                route is None and path.strip('/') == 'trailer'
                and parse_qs(query_string).get('mode') != ['lookup']):
            xbmcplugin.setResolvedUrl(
                handle, False, xbmcgui.ListItem(path=''))
        elif handle >= 0 and not (route and route.action in (
                'manage', 'import_subscriptions', 'search_prompt')):
            _finish_listing(handle, succeeded=False)


if __name__ == '__main__':
    main()
