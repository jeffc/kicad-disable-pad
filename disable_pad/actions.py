"""KiCad ActionPlugin entry points for Disable Pad and Enable Pad."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import pcbnew
import wx

from .core import (
    disable_pads,
    enable_pads,
    find_untracked_disabled_pads,
    get_selected_pads_and_footprints,
    pad_has_removable_layers,
    reconcile_disabled_pads,
)
from .dialogs import DisablePadDialog, EnablePadDialog

_ICONS_DIR = Path(__file__).resolve().parent / "icons"


def _find_parent_window() -> Optional[wx.Window]:
    """Return KiCad's active PCB editor window if accessible, else ``None``."""
    try:
        top_window = wx.GetActiveWindow()
        if top_window is not None:
            return top_window
        for window in wx.GetTopLevelWindows():
            if window.IsShown():
                return window
    except Exception:
        pass
    return None


def _refresh_kicad_ui() -> None:
    """Ask KiCad's PCB editor to redraw the canvas and update selection/ratsnest panels."""
    try:
        pcbnew.Refresh()
    except Exception:
        pass
    try:
        pcbnew.UpdateUserInterface()
    except Exception:
        pass


def _show_message(title: str, message: str, style: int) -> None:
    """Display a modal message box parented cleanly to KiCad's active frame."""
    wx.MessageBox(message, title, style, parent=_find_parent_window())


class DisablePadAction(pcbnew.ActionPlugin):
    """KiCad toolbar/menu action to disable selected pad(s) reversibly."""

    def defaults(self) -> None:
        """Configure plugin metadata and light/dark toolbar icons."""
        self.name = "Disable Pad"
        self.category = "Modify PCB"
        self.description = (
            "Remove selected pad(s) from all copper, paste, and mask layers while "
            "saving their state so they can be re-enabled later"
        )
        self.show_toolbar_button = True
        self.icon_file_name = str(_ICONS_DIR / "disable_pad_light.png")
        self.dark_icon_file_name = str(_ICONS_DIR / "disable_pad_dark.png")

    def Run(self) -> None:
        """Disable directly selected pad(s), or prompt with a picker dialog."""
        try:
            board = pcbnew.GetBoard()
            if board is None:
                _show_message("Disable Pad", "No active PCB board is open.", wx.OK | wx.ICON_WARNING)
                return

            selected_pads, selected_footprints = get_selected_pads_and_footprints(board)
            if selected_pads:
                summary = disable_pads(board, selected_pads)
                _refresh_kicad_ui()
                if not summary.changed_pads:
                    details = "\n".join(summary.skipped_pads) if summary.skipped_pads else ""
                    message = (
                        "No selected pads were changed because they already have no "
                        "copper, paste, or mask layers (or are NPTH mounting holes)."
                    )
                    if details:
                        message = f"{message}\n\n{details}"
                    _show_message("Disable Pad", message, wx.OK | wx.ICON_INFORMATION)
                return

            dialog = DisablePadDialog(
                parent=_find_parent_window(),
                board=board,
                selected_footprints=selected_footprints,
            )
            try:
                if dialog.ShowModal() == wx.ID_OK:
                    chosen_pads = dialog.get_selected_pads()
                    if chosen_pads:
                        disable_pads(board, chosen_pads)
                        _refresh_kicad_ui()
            finally:
                dialog.Destroy()
        except Exception as error:
            _show_message(
                "Disable Pad Error",
                f"Failed to disable pad(s):\n\n{type(error).__name__}: {error}",
                wx.OK | wx.ICON_ERROR,
            )


class EnablePadAction(pcbnew.ActionPlugin):
    """KiCad toolbar/menu action to restore disabled pad(s) by selection or pad number."""

    def defaults(self) -> None:
        """Configure plugin metadata and light/dark toolbar icons."""
        self.name = "Enable Pad"
        self.category = "Modify PCB"
        self.description = (
            "Restore previously disabled pad(s) to their original copper, paste, and "
            "mask layers (for selected pad(s) or by footprint and pad number)"
        )
        self.show_toolbar_button = True
        self.icon_file_name = str(_ICONS_DIR / "enable_pad_light.png")
        self.dark_icon_file_name = str(_ICONS_DIR / "enable_pad_dark.png")

    def Run(self) -> None:
        """Restore selected disabled pad(s), or open the interactive recovery dialog."""
        try:
            board = pcbnew.GetBoard()
            if board is None:
                _show_message("Enable Pad", "No active PCB board is open.", wx.OK | wx.ICON_WARNING)
                return

            tracked_pads, active_records, _ = reconcile_disabled_pads(board, persist_cleanup=True)
            selected_pads, selected_footprints = get_selected_pads_and_footprints(board)

            # Fast path: user directly selected one or more disabled pads (e.g. PTH hole
            # or Search panel hit) and wants them restored immediately.
            selected_disabled_pads = [
                pad
                for pad in selected_pads
                if str(pad.m_Uuid.AsString()) in active_records
                or (
                    pad.GetAttribute() != pcbnew.PAD_ATTRIB_NPTH
                    and not pad_has_removable_layers(pad)
                )
            ]
            if selected_disabled_pads:
                summary = enable_pads(board, selected_disabled_pads, allow_untracked=True)
                _refresh_kicad_ui()
                if summary.warnings:
                    _show_message(
                        "Enable Pad",
                        "\n".join(summary.warnings),
                        wx.OK | wx.ICON_INFORMATION,
                    )
                return

            tracked_uuids = {str(entry.pad.m_Uuid.AsString()) for entry in tracked_pads}
            untracked_pads = find_untracked_disabled_pads(board, tracked_uuids)
            if not tracked_pads and not untracked_pads:
                _show_message(
                    "Enable Pad",
                    "No disabled pads were found on this board.",
                    wx.OK | wx.ICON_INFORMATION,
                )
                return

            dialog = EnablePadDialog(
                parent=_find_parent_window(),
                board=board,
                tracked_pads=tracked_pads,
                untracked_pads=untracked_pads,
                selected_footprints=selected_footprints,
            )
            try:
                if dialog.ShowModal() == wx.ID_OK:
                    chosen_pads = dialog.get_selected_pads()
                    if chosen_pads:
                        summary = enable_pads(board, chosen_pads, allow_untracked=True)
                        _refresh_kicad_ui()
                        if summary.warnings:
                            _show_message(
                                "Enable Pad",
                                "\n".join(summary.warnings),
                                wx.OK | wx.ICON_INFORMATION,
                            )
            finally:
                dialog.Destroy()
        except Exception as error:
            _show_message(
                "Enable Pad Error",
                f"Failed to enable pad(s):\n\n{type(error).__name__}: {error}",
                wx.OK | wx.ICON_ERROR,
            )
