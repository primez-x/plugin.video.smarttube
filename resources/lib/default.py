# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - plugin entry script.

    Kodi compiles this script on every call. The reused interpreter keeps the
    imported plugin module, so plugin.py compiles and loads once per version.

    SPDX-License-Identifier: GPL-2.0-only
"""

import invoker

invoker.drop_old_modules()

import plugin  # noqa: E402

plugin.main()
