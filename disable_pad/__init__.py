"""Disable Pad / Enable Pad ActionPlugin package for KiCad 10."""

from __future__ import annotations

import os
import sys

_REGISTERED_PLUGINS: list[object] = []


def register_plugins() -> list[object]:
    """Instantiate and register both ActionPlugins with KiCad's plugin manager."""
    if _REGISTERED_PLUGINS:
        return list(_REGISTERED_PLUGINS)

    from .actions import DisablePadAction, EnablePadAction

    disable_plugin = DisablePadAction()
    disable_plugin.register()

    enable_plugin = EnablePadAction()
    enable_plugin.register()

    _REGISTERED_PLUGINS.extend([disable_plugin, enable_plugin])
    return list(_REGISTERED_PLUGINS)


# Auto-register when KiCad loads this package as a plugin. Guarding on
# DISABLE_PAD_NO_AUTO_REGISTER keeps standalone imports and pytest free of KiCad's
# C++ ``assert "PgmOrNull()"`` log message. We intentionally do NOT check
# ``wx.GetApp() is not None`` because KiCad's embedded C++ wxApp may not yet be
# exposed through wxPython at plugin-discovery time.
if (
    os.environ.get("DISABLE_PAD_NO_AUTO_REGISTER") != "1"
    and "pcbnew" in sys.modules
    and __name__ != "__main__"
):
    register_plugins()
