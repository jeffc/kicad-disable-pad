"""IPC API action handlers for Disable Pad and Enable Pad."""

from __future__ import annotations

from typing import Optional

from kipy import KiCad
from kipy.board_types import PadType
from kipy.errors import ApiError, ConnectionError as KipyConnectionError

from .core import (
    disable_pads,
    enable_pads,
    find_untracked_disabled_pads,
    get_selected_pads_and_footprints,
    pad_has_removable_layers,
    reconcile_disabled_pads,
)
from .dialogs import DisablePadDialog, EnablePadDialog, show_error, show_info, show_warning


def _connect_board(kicad: Optional[KiCad] = None):
    """Connect to the active KiCad IPC API server and return its open PCB board."""
    client = kicad if kicad is not None else KiCad()
    return client.get_board()


def run_disable_pad(kicad: Optional[KiCad] = None) -> None:
    """Disable directly selected pad(s), or prompt with a picker dialog."""
    try:
        board = _connect_board(kicad)
    except (KipyConnectionError, ApiError) as error:
        show_warning(
            "Disable Pad",
            "Could not connect to an open KiCad PCB via the IPC API.\n"
            "Make sure a board is open and Preferences -> Plugins -> Enable KiCad API is enabled.\n\n"
            f"Details: {error}",
        )
        return

    try:
        selected_pads, selected_footprints = get_selected_pads_and_footprints(board)
        if selected_pads:
            summary = disable_pads(board, selected_pads)
            if not summary.changed_pads:
                details = "\n".join(summary.skipped_pads)
                message = (
                    "No selected pads were changed because they already have no "
                    "copper, paste, or mask layers (or are NPTH mounting holes)."
                )
                if details:
                    message = f"{message}\n\n{details}"
                show_info("Disable Pad", message)
            return

        dialog = DisablePadDialog(board=board, selected_footprints=selected_footprints)
        chosen_pads = dialog.show()
        if chosen_pads:
            disable_pads(board, chosen_pads)
    except Exception as error:
        show_error(
            "Disable Pad Error",
            f"Failed to disable pad(s):\n\n{type(error).__name__}: {error}",
        )


def run_enable_pad(kicad: Optional[KiCad] = None) -> None:
    """Restore selected disabled pad(s), or open the interactive recovery dialog."""
    try:
        board = _connect_board(kicad)
    except (KipyConnectionError, ApiError) as error:
        show_warning(
            "Enable Pad",
            "Could not connect to an open KiCad PCB via the IPC API.\n"
            "Make sure a board is open and Preferences -> Plugins -> Enable KiCad API is enabled.\n\n"
            f"Details: {error}",
        )
        return

    try:
        tracked_pads, active_records, _ = reconcile_disabled_pads(board, persist_cleanup=True)
        selected_pads, selected_footprints = get_selected_pads_and_footprints(board)

        # Fast path: immediately restore any disabled pad(s) directly selected on canvas
        # (including disabled PTH pads whose unplated hole remains clickable, or pads
        # located via KiCad's Search panel).
        selected_disabled_pads = [
            pad
            for pad in selected_pads
            if str(pad.id.value) in active_records
            or (pad.pad_type != PadType.PT_NPTH and not pad_has_removable_layers(pad))
        ]
        if selected_disabled_pads:
            summary = enable_pads(board, selected_disabled_pads, allow_untracked=True)
            if summary.warnings:
                show_info("Enable Pad", "\n".join(summary.warnings))
            return

        tracked_uuids = {str(entry.pad.id.value) for entry in tracked_pads}
        untracked_pads = find_untracked_disabled_pads(board, tracked_uuids)
        if not tracked_pads and not untracked_pads:
            show_info("Enable Pad", "No disabled pads were found on this board.")
            return

        dialog = EnablePadDialog(
            board=board,
            tracked_pads=tracked_pads,
            untracked_pads=untracked_pads,
            selected_footprints=selected_footprints,
        )
        chosen_pads = dialog.show()
        if chosen_pads:
            summary = enable_pads(board, chosen_pads, allow_untracked=True)
            if summary.warnings:
                show_info("Enable Pad", "\n".join(summary.warnings))
    except Exception as error:
        show_error(
            "Enable Pad Error",
            f"Failed to enable pad(s):\n\n{type(error).__name__}: {error}",
        )
