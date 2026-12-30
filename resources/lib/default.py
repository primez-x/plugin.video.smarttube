# -*- coding: utf-8 -*-
#
# SmartTube for Kodi - plugin entry script.
#
# Kodi compiles this script on every call. The reused interpreter keeps the
# imported modules, so each module compiles and loads once per version.
# A click on a video skips plugin.py: see invoker.fast_play().
#
# SPDX-License-Identifier: GPL-2.0-only

import sys

import invoker

if not invoker.drop_old_modules():
    # An add-on update left the old invoker module in this interpreter.
    del sys.modules['invoker']
    import invoker
    invoker.drop_old_modules()
if not invoker.fast_play():
    import plugin
    plugin.main()
