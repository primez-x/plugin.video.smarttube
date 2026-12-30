# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - module refresh after an add-on update, and fast playback.

    Kodi keeps the plugin interpreter across an update (reuselanguageinvoker),
    so sys.modules would serve the previous version until Kodi restarts.

    A click on a video can start a cold interpreter. The imports of plugin.py
    take most of a second there, so fast_play() asks the running service for
    the stream and imports only C modules.

    SPDX-License-Identifier: GPL-2.0-only
"""

import sys

import xbmcaddon

_version = None


def drop_old_modules():
    """Remove the modules of an older version; return False when this module is old too."""
    global _version
    version = xbmcaddon.Addon().getAddonInfo('version')
    current = _version in (None, version)
    if not current:
        import os
        lib_dir = os.path.dirname(os.path.abspath(__file__)) + os.sep
        for name, module in list(sys.modules.items()):
            path = getattr(module, '__file__', None) or ''
            if name not in ('__main__', __name__) and path.startswith(lib_dir):
                del sys.modules[name]
    _version = version
    return current


class _JsonOptions(object):
    """The attributes that the C scanner of the json package reads."""

    strict = True
    object_hook = object_pairs_hook = parse_constant = None
    parse_float = float
    parse_int = int


def _ask_service(port, token, target, while_waiting=None):
    """Return the answer of the service to one play URL, or None."""
    try:
        import _json
        import _socket
        sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        try:
            sock.settimeout(20)
            sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_NODELAY, 1)
            sock.connect(('127.0.0.1', int(port)))
            sock.sendall(('GET /resolve/%s HTTP/1.1\r\nHost: 127.0.0.1\r\nX-SmartTube-Token: %s\r\n'
                          'Connection: close\r\n\r\n' % (target, token)).encode('ascii'))
            if while_waiting is not None:
                while_waiting()
            answer = b''
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                answer += chunk
        finally:
            sock.close()
        head, _, body = answer.partition(b'\r\n\r\n')
        if head.split(b' ', 2)[1] != b'200':
            return None
        return _json.make_scanner(_JsonOptions)(body.decode('ascii'), 0)[0]
    except (ImportError, OSError, ValueError, IndexError, StopIteration):
        return None  # plugin.py plays the video without the service.


def fast_play():
    """Play the video of this call through the service; return False to run plugin.py."""
    parts = sys.argv[0].split('/', 3)
    path = parts[3] if len(parts) > 3 else ''
    query = sys.argv[2] if len(sys.argv) > 2 else ''
    names = [name for name in path.split('/') if name]
    if not (names[:1] == ['play'] or (names[:1] == ['channel'] and names[2:3] == ['live'])
            or (names[:1] == ['trailer'] and 'mode=lookup' not in query)):
        return False
    target = path + query
    if ' ' in target or not (target.isascii() and target.isprintable()):
        return False
    import xbmcgui
    home = xbmcgui.Window(10000)
    port, token = home.getProperty('SmartTube.ManifestPort'), home.getProperty('SmartTube.ServerToken')
    if not port or not token:
        return False
    loaded = []

    def load_plugin():
        import xbmcplugin
        loaded.append(xbmcplugin)

    answer = _ask_service(port, token, target, while_waiting=load_plugin)
    if answer is None:
        return False
    xbmcplugin = loaded[0]
    handle = int(sys.argv[1])
    if not answer['ok']:
        addon = xbmcaddon.Addon()
        xbmcgui.Dialog().notification(
            addon.getAddonInfo('name'), answer['reason'], addon.getAddonInfo('icon'), 4000)
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(path='', offscreen=True))
        return True
    item = xbmcgui.ListItem(path=answer['url'], offscreen=True)
    live = 'true' if answer['is_live'] else 'false'
    item.setProperty('Starlight.Source', 'YouTube')
    item.setProperty('IsLive', live)
    item.setProperty('Starlight.IsLive', live)
    info = item.getVideoInfoTag()
    info.setTitle(answer['title'])
    if answer['author']:
        info.setWriters([answer['author']])
    if answer['duration']:
        info.setDuration(answer['duration'])
    if answer['plot']:
        info.setPlot(answer['plot'])
    if answer['kind'] in ('dash', 'hls'):
        is_dash = answer['kind'] == 'dash'
        item.setProperty('inputstream', 'inputstream.adaptive')
        item.setProperty('inputstream.adaptive.manifest_type', 'mpd' if is_dash else 'hls')
        item.setMimeType('application/dash+xml' if is_dash else 'application/vnd.apple.mpegurl')
    if answer['subtitles']:
        item.setSubtitles(answer['subtitles'])
    xbmcplugin.setResolvedUrl(handle, True, item)
    return True
