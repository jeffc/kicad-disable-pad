"""Zero-dependency standard-library tkinter dialogs for Disable Pad / Enable Pad."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk
from typing import Optional

from kipy.board import Board
from kipy.board_types import FootprintInstance, Pad, PadType

from .core import (
    ResolvedDisabledPad,
    filter_resolved_pads,
    layers_to_display_names,
    natural_sort_key,
    pad_has_removable_layers,
    parse_pad_number_spec,
)

# Labels used in the footprint dropdown selector.
_ALL_FOOTPRINTS_LABEL = "All footprints"
_SELECTED_FOOTPRINTS_PREFIX = "Selected footprints: "


def _pad_type_label(pad_type: int) -> str:
    """Return a concise readable name for a KiCad IPC ``PadType`` constant."""
    type_names = {
        PadType.PT_PTH: "PTH",
        PadType.PT_SMD: "SMD",
        PadType.PT_EDGE_CONNECTOR: "CONN",
        PadType.PT_NPTH: "NPTH",
    }
    return type_names.get(pad_type, str(pad_type))


def _highlight_on_board(board: Board, target: Optional[Pad | FootprintInstance]) -> None:
    """Select ``target`` on the open KiCad board so the user can spot it immediately."""
    if target is None:
        return
    try:
        board.clear_selection()
        board.add_to_selection(target)
    except Exception:
        # Ignore selection failures if running headless without a GUI editor.
        pass


def _build_footprint_choices(
    available_refs: list[str],
    selected_footprints: list[FootprintInstance],
) -> tuple[list[tuple[str, Optional[set[str]]]], int]:
    """Build dropdown ``(label, allowed_ref_set)`` entries and initial selection index."""
    sorted_refs = sorted(set(available_refs), key=natural_sort_key)
    selected_refs = sorted(
        {
            str(footprint.reference_field.text.value)
            for footprint in selected_footprints
            if str(footprint.reference_field.text.value) in sorted_refs
        },
        key=natural_sort_key,
    )

    choices: list[tuple[str, Optional[set[str]]]] = [(_ALL_FOOTPRINTS_LABEL, None)]
    default_index = 0

    if len(selected_refs) > 1:
        multi_label = f"{_SELECTED_FOOTPRINTS_PREFIX}{', '.join(selected_refs)}"
        choices.append((multi_label, set(selected_refs)))
        default_index = 1

    for footprint_ref in sorted_refs:
        choices.append((footprint_ref, {footprint_ref}))
        if len(selected_refs) == 1 and footprint_ref == selected_refs[0]:
            default_index = len(choices) - 1

    return choices, default_index


def _run_messagebox(kind: str, title: str, message: str) -> None:
    """Display a modal tkinter message box using a temporary hidden root window."""
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        if kind == "error":
            messagebox.showerror(title, message, parent=root)
        elif kind == "warning":
            messagebox.showwarning(title, message, parent=root)
        else:
            messagebox.showinfo(title, message, parent=root)
    finally:
        root.destroy()


def show_info(title: str, message: str) -> None:
    """Display an informational message dialog."""
    _run_messagebox("info", title, message)


def show_warning(title: str, message: str) -> None:
    """Display a warning message dialog."""
    _run_messagebox("warning", title, message)


def show_error(title: str, message: str) -> None:
    """Display an error message dialog."""
    _run_messagebox("error", title, message)


class EnablePadDialog:
    """Interactive picker for restoring disabled pads when they cannot be selected."""

    def __init__(
        self,
        board: Board,
        tracked_pads: list[ResolvedDisabledPad],
        untracked_pads: list[ResolvedDisabledPad],
        selected_footprints: Optional[list[FootprintInstance]] = None,
    ) -> None:
        """Prepare dialog state without blocking until ``show()`` is called."""
        self._board = board
        self._tracked_pads = tracked_pads
        self._untracked_pads = untracked_pads
        self._selected_footprints = selected_footprints or []
        self._footprint_choices: list[tuple[str, Optional[set[str]]]] = []
        self._visible_entries: list[ResolvedDisabledPad] = []
        self._result_pads: list[Pad] = []

        self._root = tk.Tk()
        self._root.title("Enable Disabled Pad(s)")
        self._root.geometry("820x460")
        self._root.minsize(640, 320)

        self._footprint_var = tk.StringVar()
        self._pad_number_var = tk.StringVar()
        self._show_untracked_var = tk.BooleanVar(value=not bool(self._tracked_pads))

        self._build_controls()
        self._rebuild_footprint_choices()
        self._refresh_list()

    def _build_controls(self) -> None:
        """Create ttk widgets, layout grid, and keyboard/mouse bindings."""
        outer = ttk.Frame(self._root, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        intro_label = ttk.Label(
            outer,
            text=(
                "Select disabled pad(s) to restore, or enter pad number(s) / ranges "
                "(e.g. 1, 3-5, A3) and press Enter."
            ),
            wraplength=780,
            justify=tk.LEFT,
        )
        intro_label.grid(row=0, column=0, sticky="w", pady=(0, 8))

        filter_frame = ttk.Frame(outer)
        filter_frame.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        filter_frame.columnconfigure(3, weight=1)

        ttk.Label(filter_frame, text="Footprint:").grid(row=0, column=0, padx=(0, 6))
        self._footprint_combo = ttk.Combobox(
            filter_frame,
            textvariable=self._footprint_var,
            state="readonly",
            width=26,
        )
        self._footprint_combo.grid(row=0, column=1, padx=(0, 12))
        self._footprint_combo.bind("<<ComboboxSelected>>", lambda _evt: self._refresh_list())

        ttk.Label(filter_frame, text="Pad number(s):").grid(row=0, column=2, padx=(0, 6))
        self._pad_entry = ttk.Entry(filter_frame, textvariable=self._pad_number_var)
        self._pad_entry.grid(row=0, column=3, sticky="ew")
        self._pad_number_var.trace_add("write", lambda *_args: self._refresh_list())
        self._pad_entry.bind("<Return>", lambda _evt: self._on_confirm())

        tree_frame = ttk.Frame(outer)
        tree_frame.grid(row=2, column=0, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)

        columns = ("footprint", "pad", "net", "layers", "position", "status")
        self._tree = ttk.Treeview(tree_frame, columns=columns, show="headings", selectmode="extended")
        column_specs = (
            ("footprint", "Footprint", 90),
            ("pad", "Pad #", 75),
            ("net", "Net", 130),
            ("layers", "Removed Layers", 210),
            ("position", "Position (mm)", 130),
            ("status", "Status", 140),
        )
        for col_id, heading_text, width in column_specs:
            self._tree.heading(col_id, text=heading_text)
            self._tree.column(col_id, width=width, anchor=tk.W)

        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=scrollbar.set)
        self._tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self._tree.bind("<<TreeviewSelect>>", lambda _evt: self._update_action_buttons())
        self._tree.bind("<Double-1>", lambda _evt: self._on_locate())

        next_row = 3
        if self._untracked_pads:
            untracked_count = len(self._untracked_pads)
            untracked_checkbox = ttk.Checkbutton(
                outer,
                text=(
                    f"Show {untracked_count} untracked pad(s) with no copper/paste/mask "
                    "(restores inferred defaults)"
                ),
                variable=self._show_untracked_var,
                command=self._on_untracked_toggled,
            )
            untracked_checkbox.grid(row=next_row, column=0, sticky="w", pady=(8, 0))
            next_row += 1

        button_frame = ttk.Frame(outer)
        button_frame.grid(row=next_row, column=0, sticky="ew", pady=(10, 0))

        self._locate_button = ttk.Button(button_frame, text="Locate", command=self._on_locate)
        self._locate_button.pack(side=tk.LEFT, padx=(0, 6))
        self._select_all_button = ttk.Button(
            button_frame,
            text="Select All",
            command=self._on_select_all,
        )
        self._select_all_button.pack(side=tk.LEFT)

        cancel_button = ttk.Button(button_frame, text="Cancel", command=self._on_cancel)
        cancel_button.pack(side=tk.RIGHT)
        self._confirm_button = ttk.Button(
            button_frame,
            text="Enable Selected",
            command=self._on_confirm,
        )
        self._confirm_button.pack(side=tk.RIGHT, padx=(0, 6))

        self._root.bind("<Escape>", lambda _evt: self._on_cancel())
        self._root.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self._pad_entry.focus_set()

    def _active_pool(self) -> list[ResolvedDisabledPad]:
        """Return tracked disabled pads plus untracked pads when toggled on."""
        if self._untracked_pads and self._show_untracked_var.get():
            return list(self._tracked_pads) + list(self._untracked_pads)
        return list(self._tracked_pads)

    def _rebuild_footprint_choices(self) -> None:
        """Populate the footprint dropdown from the current candidate pool."""
        pool = self._active_pool()
        available_refs = [entry.footprint_ref for entry in pool if entry.footprint_ref]
        self._footprint_choices, default_index = _build_footprint_choices(
            available_refs=available_refs,
            selected_footprints=self._selected_footprints,
        )
        self._footprint_combo["values"] = [label for label, _ in self._footprint_choices]
        if self._footprint_choices:
            self._footprint_combo.current(default_index)

    def _selected_footprint_refs(self) -> Optional[set[str]]:
        """Return the active footprint filter set, or ``None`` for all footprints."""
        selection_index = self._footprint_combo.current()
        if selection_index < 0 or selection_index >= len(self._footprint_choices):
            return None
        return self._footprint_choices[selection_index][1]

    def _refresh_list(self) -> None:
        """Re-filter and repopulate the table from current controls."""
        pool = self._active_pool()
        self._visible_entries = filter_resolved_pads(
            pool,
            pad_number_spec=self._pad_number_var.get(),
            footprint_refs=self._selected_footprint_refs(),
        )

        self._tree.delete(*self._tree.get_children())
        for row_index, entry in enumerate(self._visible_entries):
            pos_x, pos_y = entry.position_mm
            if not entry.is_tracked:
                status_text = "Untracked"
            elif entry.footprint_was_flipped:
                status_text = "Disabled (FP flipped)"
            else:
                status_text = "Disabled"

            self._tree.insert(
                "",
                tk.END,
                iid=str(row_index),
                values=(
                    entry.footprint_ref or "<none>",
                    entry.pad_number or "<unnamed>",
                    entry.net_name or "<no net>",
                    entry.removed_layers_display,
                    f"({pos_x:.2f}, {pos_y:.2f})",
                    status_text,
                ),
            )

        if len(self._visible_entries) == 1:
            self._tree.selection_set("0")

        self._update_action_buttons()

    def _selected_row_indices(self) -> list[int]:
        """Return integer row indices currently selected in the Treeview."""
        return [int(item_id) for item_id in self._tree.selection()]

    def _update_action_buttons(self) -> None:
        """Keep confirm/locate/select-all labels and states synchronized."""
        selected_indices = self._selected_row_indices()
        has_pad_filter = bool(self._pad_number_var.get().strip())
        visible_count = len(self._visible_entries)

        if selected_indices:
            self._confirm_button.configure(
                text=f"Enable Selected ({len(selected_indices)})",
                state=tk.NORMAL,
            )
        elif has_pad_filter and visible_count > 0:
            self._confirm_button.configure(
                text=f"Enable Matching ({visible_count})",
                state=tk.NORMAL,
            )
        else:
            self._confirm_button.configure(text="Enable Selected", state=tk.DISABLED)

        self._locate_button.configure(
            state=tk.NORMAL if (selected_indices or visible_count == 1) else tk.DISABLED
        )
        self._select_all_button.configure(state=tk.NORMAL if visible_count > 0 else tk.DISABLED)

    def _on_untracked_toggled(self) -> None:
        """Rebuild footprint filter options and rows when untracked toggle changes."""
        self._rebuild_footprint_choices()
        self._refresh_list()

    def _on_select_all(self) -> None:
        """Select every visible row."""
        all_ids = self._tree.get_children()
        if all_ids:
            self._tree.selection_set(all_ids)
        self._update_action_buttons()

    def _on_locate(self) -> None:
        """Highlight the selected pad (or parent footprint for invisible SMD pads)."""
        selected_indices = self._selected_row_indices()
        if selected_indices:
            entry = self._visible_entries[selected_indices[0]]
        elif len(self._visible_entries) == 1:
            entry = self._visible_entries[0]
        else:
            return

        # Disabled SMD pads have no visible canvas layers, so select the parent footprint.
        target: Optional[Pad | FootprintInstance]
        if entry.pad.pad_type == PadType.PT_NPTH or entry.footprint is None:
            target = entry.pad
        else:
            target = entry.footprint
        _highlight_on_board(self._board, target)

    def _on_confirm(self) -> None:
        """Store chosen pads and close the dialog."""
        selected_indices = self._selected_row_indices()
        if selected_indices:
            self._result_pads = [self._visible_entries[index].pad for index in selected_indices]
        elif self._pad_number_var.get().strip() and self._visible_entries:
            self._result_pads = [entry.pad for entry in self._visible_entries]
        else:
            messagebox.showinfo(
                "Enable Pad",
                "Select one or more pads from the list, or enter a matching pad number.",
                parent=self._root,
            )
            return
        self._root.destroy()

    def _on_cancel(self) -> None:
        """Close the dialog without returning any pads."""
        self._result_pads = []
        self._root.destroy()

    def show(self) -> list[Pad]:
        """Run the modal dialog loop and return the confirmed ``Pad`` list."""
        self._root.mainloop()
        return list(self._result_pads)


class DisablePadDialog:
    """Interactive picker shown when Disable Pad runs with no individual pads selected."""

    def __init__(
        self,
        board: Board,
        selected_footprints: Optional[list[FootprintInstance]] = None,
    ) -> None:
        """Prepare enabled non-NPTH pad candidates and build the dialog."""
        self._board = board
        self._selected_footprints = selected_footprints or []
        self._all_candidates: list[tuple[Pad, FootprintInstance, str, str]] = []
        self._visible_candidates: list[tuple[Pad, FootprintInstance, str, str]] = []
        self._result_pads: list[Pad] = []

        self._enabled_layers = set(board.get_enabled_layers())
        self._layer_name_cache: dict[int, str] = {}
        self._collect_candidates()

        self._root = tk.Tk()
        self._root.title("Disable Pad(s)")
        self._root.geometry("820x460")
        self._root.minsize(640, 320)

        self._footprint_var = tk.StringVar()
        self._pad_number_var = tk.StringVar()

        self._build_controls()
        self._refresh_list()

    def _collect_candidates(self) -> None:
        """Gather all non-NPTH pads that still occupy copper, paste, or mask layers."""
        for footprint in self._board.get_footprints():
            footprint_ref = str(footprint.reference_field.text.value)
            for pad in footprint.definition.pads:
                if pad.pad_type == PadType.PT_NPTH:
                    continue
                if not pad_has_removable_layers(pad):
                    continue
                self._all_candidates.append((pad, footprint, footprint_ref, str(pad.number)))

        self._all_candidates.sort(
            key=lambda item: (
                natural_sort_key(item[2]),
                natural_sort_key(item[3]),
                int(item[0].position.x),
                int(item[0].position.y),
            )
        )

    def _build_controls(self) -> None:
        """Create ttk widgets, layout grid, and keyboard/mouse bindings."""
        outer = ttk.Frame(self._root, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)

        intro_label = ttk.Label(
            outer,
            text=(
                "No pads are directly selected. Choose footprint and pad(s) to remove "
                "from all copper, paste, and mask layers."
            ),
            wraplength=780,
            justify=tk.LEFT,
        )
        intro_label.grid(row=0, column=0, sticky="w", pady=(0, 8))

        available_refs = [item[2] for item in self._all_candidates if item[2]]
        self._footprint_choices, default_index = _build_footprint_choices(
            available_refs=available_refs,
            selected_footprints=self._selected_footprints,
        )

        filter_frame = ttk.Frame(outer)
        filter_frame.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        filter_frame.columnconfigure(3, weight=1)

        ttk.Label(filter_frame, text="Footprint:").grid(row=0, column=0, padx=(0, 6))
        self._footprint_combo = ttk.Combobox(
            filter_frame,
            textvariable=self._footprint_var,
            values=[label for label, _ in self._footprint_choices],
            state="readonly",
            width=26,
        )
        if self._footprint_choices:
            self._footprint_combo.current(default_index)
        self._footprint_combo.grid(row=0, column=1, padx=(0, 12))
        self._footprint_combo.bind("<<ComboboxSelected>>", lambda _evt: self._refresh_list())

        ttk.Label(filter_frame, text="Pad number(s):").grid(row=0, column=2, padx=(0, 6))
        self._pad_entry = ttk.Entry(filter_frame, textvariable=self._pad_number_var)
        self._pad_entry.grid(row=0, column=3, sticky="ew")
        self._pad_number_var.trace_add("write", lambda *_args: self._refresh_list())
        self._pad_entry.bind("<Return>", lambda _evt: self._on_confirm())

        tree_frame = ttk.Frame(outer)
        tree_frame.grid(row=2, column=0, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)

        columns = ("footprint", "pad", "net", "type", "layers", "position")
        self._tree = ttk.Treeview(tree_frame, columns=columns, show="headings", selectmode="extended")
        column_specs = (
            ("footprint", "Footprint", 90),
            ("pad", "Pad #", 75),
            ("net", "Net", 130),
            ("type", "Type", 65),
            ("layers", "Current Layers", 250),
            ("position", "Position (mm)", 140),
        )
        for col_id, heading_text, width in column_specs:
            self._tree.heading(col_id, text=heading_text)
            self._tree.column(col_id, width=width, anchor=tk.W)

        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=scrollbar.set)
        self._tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self._tree.bind("<<TreeviewSelect>>", lambda _evt: self._update_action_buttons())
        self._tree.bind("<Double-1>", lambda _evt: self._on_locate())

        button_frame = ttk.Frame(outer)
        button_frame.grid(row=3, column=0, sticky="ew", pady=(10, 0))

        self._locate_button = ttk.Button(button_frame, text="Locate", command=self._on_locate)
        self._locate_button.pack(side=tk.LEFT, padx=(0, 6))
        self._select_all_button = ttk.Button(
            button_frame,
            text="Select All",
            command=self._on_select_all,
        )
        self._select_all_button.pack(side=tk.LEFT)

        cancel_button = ttk.Button(button_frame, text="Cancel", command=self._on_cancel)
        cancel_button.pack(side=tk.RIGHT)
        self._confirm_button = ttk.Button(
            button_frame,
            text="Disable Selected",
            command=self._on_confirm,
        )
        self._confirm_button.pack(side=tk.RIGHT, padx=(0, 6))

        self._root.bind("<Escape>", lambda _evt: self._on_cancel())
        self._root.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self._pad_entry.focus_set()

    def _selected_footprint_refs(self) -> Optional[set[str]]:
        """Return the active footprint filter set, or ``None`` for all footprints."""
        selection_index = self._footprint_combo.current()
        if selection_index < 0 or selection_index >= len(self._footprint_choices):
            return None
        return self._footprint_choices[selection_index][1]

    def _refresh_list(self) -> None:
        """Re-filter enabled pads using the footprint selector and pad-number input."""
        allowed_refs = self._selected_footprint_refs()
        pool = [
            item
            for item in self._all_candidates
            if allowed_refs is None or item[2] in allowed_refs
        ]

        spec_text = self._pad_number_var.get().strip()
        if not spec_text:
            self._visible_candidates = pool
        else:
            known_numbers = {item[3] for item in pool if item[3]}
            requested_tokens = parse_pad_number_spec(spec_text, known_pad_numbers=known_numbers)
            matched_uuids: set[str] = set()
            filtered_items: list[tuple[Pad, FootprintInstance, str, str]] = []
            for token in requested_tokens:
                exact_matches = [item for item in pool if item[3] == token]
                if exact_matches:
                    chosen_matches = exact_matches
                else:
                    token_lower = token.lower()
                    chosen_matches = [item for item in pool if item[3].lower() == token_lower]

                for item in chosen_matches:
                    pad_uuid = str(item[0].id.value)
                    if pad_uuid not in matched_uuids:
                        matched_uuids.add(pad_uuid)
                        filtered_items.append(item)
            self._visible_candidates = filtered_items

        self._tree.delete(*self._tree.get_children())
        for row_index, (pad, _fp, fp_ref, pad_number) in enumerate(self._visible_candidates):
            layer_names = layers_to_display_names(
                self._board,
                pad.padstack.layers,
                enabled_layers=self._enabled_layers,
                layer_name_cache=self._layer_name_cache,
            )
            pos_x = float(pad.position.x) / 1_000_000.0
            pos_y = float(pad.position.y) / 1_000_000.0
            self._tree.insert(
                "",
                tk.END,
                iid=str(row_index),
                values=(
                    fp_ref or "<none>",
                    pad_number or "<unnamed>",
                    str(pad.net.name) or "<no net>",
                    _pad_type_label(pad.pad_type),
                    ", ".join(layer_names),
                    f"({pos_x:.2f}, {pos_y:.2f})",
                ),
            )

        if len(self._visible_candidates) == 1:
            self._tree.selection_set("0")

        self._update_action_buttons()

    def _selected_row_indices(self) -> list[int]:
        """Return integer row indices currently selected in the Treeview."""
        return [int(item_id) for item_id in self._tree.selection()]

    def _update_action_buttons(self) -> None:
        """Keep button labels and states synchronized with selection."""
        selected_indices = self._selected_row_indices()
        has_pad_filter = bool(self._pad_number_var.get().strip())
        visible_count = len(self._visible_candidates)

        if selected_indices:
            self._confirm_button.configure(
                text=f"Disable Selected ({len(selected_indices)})",
                state=tk.NORMAL,
            )
        elif has_pad_filter and visible_count > 0:
            self._confirm_button.configure(
                text=f"Disable Matching ({visible_count})",
                state=tk.NORMAL,
            )
        else:
            self._confirm_button.configure(text="Disable Selected", state=tk.DISABLED)

        self._locate_button.configure(
            state=tk.NORMAL if (selected_indices or visible_count == 1) else tk.DISABLED
        )
        self._select_all_button.configure(state=tk.NORMAL if visible_count > 0 else tk.DISABLED)

    def _on_select_all(self) -> None:
        """Select every visible row."""
        all_ids = self._tree.get_children()
        if all_ids:
            self._tree.selection_set(all_ids)
        self._update_action_buttons()

    def _on_locate(self) -> None:
        """Highlight the selected pad on the open KiCad board."""
        selected_indices = self._selected_row_indices()
        if selected_indices:
            target_pad = self._visible_candidates[selected_indices[0]][0]
        elif len(self._visible_candidates) == 1:
            target_pad = self._visible_candidates[0][0]
        else:
            return
        _highlight_on_board(self._board, target_pad)

    def _on_confirm(self) -> None:
        """Store chosen pads and close the dialog."""
        selected_indices = self._selected_row_indices()
        if selected_indices:
            self._result_pads = [self._visible_candidates[index][0] for index in selected_indices]
        elif self._pad_number_var.get().strip() and self._visible_candidates:
            self._result_pads = [item[0] for item in self._visible_candidates]
        else:
            messagebox.showinfo(
                "Disable Pad",
                "Select one or more pads from the list, or enter a matching pad number.",
                parent=self._root,
            )
            return
        self._root.destroy()

    def _on_cancel(self) -> None:
        """Close the dialog without returning any pads."""
        self._result_pads = []
        self._root.destroy()

    def show(self) -> list[Pad]:
        """Run the modal dialog loop and return the confirmed ``Pad`` list."""
        self._root.mainloop()
        return list(self._result_pads)
