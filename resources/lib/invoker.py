# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - module refresh after an add-on update.

    Kodi keeps the plugin interpreter across an update (reuselanguageinvoker),
    so sys.modules would serve the previous version until Kodi restarts.

    SPDX-License-Identifier: GPL-2.0-only
"""

import os
import sys

import xbmcaddon

_LIB_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep
_version = None


def drop_old_modules():
    global _version
    version = xbmcaddon.Addon().getAddonInfo('version')
    if version != _version and 'plugin' in sys.modules:
        for name, module in list(sys.modules.items()):
            path = getattr(module, '__file__', None) or ''
            if name not in ('__main__', __name__) and path.startswith(_LIB_DIR):
                del sys.modules[name]
    _version = version
