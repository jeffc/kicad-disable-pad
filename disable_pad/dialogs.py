"""wxPython dialogs for choosing disabled or enabled KiCad pads interactively."""

from __future__ import annotations

from typing import Optional

import pcbnew
import wx

from .core import (
    ResolvedDisabledPad,
    filter_resolved_pads,
    layer_set_to_display_names,
    natural_sort_key,
    pad_has_removable_layers,
    parse_pad_number_spec,
)

# Label constants used in the footprint dropdown selector.
_ALL_FOOTPRINTS_LABEL = "All footprints"
_SELECTED_FOOTPRINTS_PREFIX = "Selected footprints: "


def _pad_attribute_label(pad_attribute: int) -> str:
    """Return a concise readable name for a KiCad ``PAD_ATTRIB_*`` constant."""
    attribute_names = {
        pcbnew.PAD_ATTRIB_PTH: "PTH",
        pcbnew.PAD_ATTRIB_SMD: "SMD",
        pcbnew.PAD_ATTRIB_CONN: "CONN",
        pcbnew.PAD_ATTRIB_NPTH: "NPTH",
    }
    return attribute_names.get(pad_attribute, str(pad_attribute))


def _focus_item_on_board(item: Optional[pcbnew.BOARD_ITEM]) -> None:
    """Best-effort viewport focus onto a pad or footprint inside KiCad's PCB editor."""
    if item is None:
        return
    try:
        pcbnew.FocusOnItem(item)
        pcbnew.Refresh()
    except Exception:
        # Ignore focus errors when running outside an active PCB canvas frame.
        pass


def _build_footprint_choices(
    available_refs: list[str],
    selected_footprints: list[pcbnew.FOOTPRINT],
) -> tuple[list[tuple[str, Optional[set[str]]]], int]:
    """Build dropdown ``(label, allowed_ref_set)`` entries and initial selection index."""
    sorted_refs = sorted(set(available_refs), key=natural_sort_key)
    selected_refs = sorted(
        {
            str(footprint.GetReference())
            for footprint in selected_footprints
            if str(footprint.GetReference()) in sorted_refs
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


class EnablePadDialog(wx.Dialog):
    """Dialog for restoring disabled pads when they cannot be selected on canvas."""

    def __init__(
        self,
        parent: Optional[wx.Window],
        board: pcbnew.BOARD,
        tracked_pads: list[ResolvedDisabledPad],
        untracked_pads: list[ResolvedDisabledPad],
        selected_footprints: Optional[list[pcbnew.FOOTPRINT]] = None,
    ) -> None:
        """Create the Enable Pad dialog pre-filtered to selected footprints if any."""
        super().__init__(
            parent,
            title="Enable Disabled Pad(s)",
            size=wx.Size(760, 440),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self._board = board
        self._tracked_pads = tracked_pads
        self._untracked_pads = untracked_pads
        self._selected_footprints = selected_footprints or []
        self._visible_entries: list[ResolvedDisabledPad] = []
        self._result_pads: list[pcbnew.PAD] = []

        self._build_controls()
        self._rebuild_footprint_choices()
        self._refresh_list()
        self.CentreOnParent()

    def _build_controls(self) -> None:
        """Construct dialog widgets, sizers, and event bindings."""
        outer_sizer = wx.BoxSizer(wx.VERTICAL)

        intro_label = wx.StaticText(
            self,
            label=(
                "Select disabled pad(s) to restore, or enter pad number(s) / ranges "
                "(e.g. 1, 3-5, A3) and press Enter."
            ),
        )
        outer_sizer.Add(intro_label, 0, wx.ALL | wx.EXPAND, 10)

        filter_sizer = wx.FlexGridSizer(rows=1, cols=4, vgap=6, hgap=8)
        filter_sizer.AddGrowableCol(3, 1)

        fp_label = wx.StaticText(self, label="Footprint:")
        self._footprint_choice = wx.Choice(self)
        self._footprint_choice.Bind(wx.EVT_CHOICE, self._on_filter_changed)

        pad_label = wx.StaticText(self, label="Pad number(s):")
        self._pad_number_ctrl = wx.TextCtrl(self, style=wx.TE_PROCESS_ENTER)
        self._pad_number_ctrl.SetHint("e.g. 1, 3-5, A3 (blank = list selection)")
        self._pad_number_ctrl.Bind(wx.EVT_TEXT, self._on_filter_changed)
        self._pad_number_ctrl.Bind(wx.EVT_TEXT_ENTER, self._on_confirm_clicked)

        filter_sizer.Add(fp_label, 0, wx.ALIGN_CENTER_VERTICAL)
        filter_sizer.Add(self._footprint_choice, 0, wx.ALIGN_CENTER_VERTICAL)
        filter_sizer.Add(pad_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        filter_sizer.Add(self._pad_number_ctrl, 1, wx.EXPAND | wx.ALIGN_CENTER_VERTICAL)
        outer_sizer.Add(filter_sizer, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)

        # Multi-select report list displaying every currently matching disabled pad.
        self._pad_list = wx.ListCtrl(
            self,
            style=wx.LC_REPORT | wx.BORDER_SUNKEN,
        )
        self._pad_list.InsertColumn(0, "Footprint", width=95)
        self._pad_list.InsertColumn(1, "Pad #", width=75)
        self._pad_list.InsertColumn(2, "Net", width=130)
        self._pad_list.InsertColumn(3, "Removed Layers", width=185)
        self._pad_list.InsertColumn(4, "Position (mm)", width=125)
        self._pad_list.InsertColumn(5, "Status", width=125)
        self._pad_list.Bind(wx.EVT_LIST_ITEM_SELECTED, self._on_selection_changed)
        self._pad_list.Bind(wx.EVT_LIST_ITEM_DESELECTED, self._on_selection_changed)
        self._pad_list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._on_locate_clicked)
        outer_sizer.Add(self._pad_list, 1, wx.LEFT | wx.RIGHT | wx.EXPAND, 10)

        # Only show the untracked toggle when orphaned non-NPTH empty-layer pads exist.
        self._show_untracked_checkbox: Optional[wx.CheckBox] = None
        if self._untracked_pads:
            untracked_count = len(self._untracked_pads)
            self._show_untracked_checkbox = wx.CheckBox(
                self,
                label=(
                    f"Show {untracked_count} untracked pad(s) with no copper/paste/mask "
                    "(restores inferred defaults)"
                ),
            )
            self._show_untracked_checkbox.SetValue(not bool(self._tracked_pads))
            self._show_untracked_checkbox.Bind(wx.EVT_CHECKBOX, self._on_untracked_toggled)
            outer_sizer.Add(
                self._show_untracked_checkbox,
                0,
                wx.LEFT | wx.RIGHT | wx.TOP,
                10,
            )

        button_sizer = wx.BoxSizer(wx.HORIZONTAL)
        self._locate_button = wx.Button(self, label="Locate")
        self._locate_button.Bind(wx.EVT_BUTTON, self._on_locate_clicked)
        self._select_all_button = wx.Button(self, label="Select All")
        self._select_all_button.Bind(wx.EVT_BUTTON, self._on_select_all_clicked)

        self._enable_button = wx.Button(self, wx.ID_OK, label="Enable Selected")
        self._enable_button.SetDefault()
        self._enable_button.Bind(wx.EVT_BUTTON, self._on_confirm_clicked)
        cancel_button = wx.Button(self, wx.ID_CANCEL, label="Cancel")

        button_sizer.Add(self._locate_button, 0, wx.RIGHT, 6)
        button_sizer.Add(self._select_all_button, 0)
        button_sizer.AddStretchSpacer(1)
        button_sizer.Add(self._enable_button, 0, wx.RIGHT, 6)
        button_sizer.Add(cancel_button, 0)
        outer_sizer.Add(button_sizer, 0, wx.ALL | wx.EXPAND, 10)

        self.SetSizer(outer_sizer)
        self.SetMinSize(wx.Size(640, 320))
        self._pad_number_ctrl.SetFocus()

    def _active_pool(self) -> list[ResolvedDisabledPad]:
        """Return tracked disabled pads plus untracked pads when toggled on."""
        include_untracked = (
            self._show_untracked_checkbox is not None
            and self._show_untracked_checkbox.GetValue()
        )
        if include_untracked:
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
        self._footprint_choice.Clear()
        for label, _ in self._footprint_choices:
            self._footprint_choice.Append(label)
        if self._footprint_choices:
            self._footprint_choice.SetSelection(default_index)

    def _selected_footprint_refs(self) -> Optional[set[str]]:
        """Return the active footprint filter set, or ``None`` for all footprints."""
        selection_index = self._footprint_choice.GetSelection()
        if selection_index < 0 or selection_index >= len(self._footprint_choices):
            return None
        return self._footprint_choices[selection_index][1]

    def _refresh_list(self) -> None:
        """Re-filter and repopulate the report list based on current controls."""
        pool = self._active_pool()
        self._visible_entries = filter_resolved_pads(
            pool,
            pad_number_spec=self._pad_number_ctrl.GetValue(),
            footprint_refs=self._selected_footprint_refs(),
        )

        self._pad_list.Freeze()
        try:
            self._pad_list.DeleteAllItems()
            for row_index, entry in enumerate(self._visible_entries):
                pos_x, pos_y = entry.position_mm
                if not entry.is_tracked:
                    status_text = "Untracked"
                elif entry.footprint_was_flipped:
                    status_text = "Disabled (FP flipped)"
                else:
                    status_text = "Disabled"

                self._pad_list.InsertItem(row_index, entry.footprint_ref or "<none>")
                self._pad_list.SetItem(row_index, 1, entry.pad_number or "<unnamed>")
                self._pad_list.SetItem(row_index, 2, entry.net_name or "<no net>")
                self._pad_list.SetItem(row_index, 3, entry.removed_layers_display)
                self._pad_list.SetItem(row_index, 4, f"({pos_x:.2f}, {pos_y:.2f})")
                self._pad_list.SetItem(row_index, 5, status_text)

            # Pre-select the sole remaining row so clicking OK works effortlessly.
            if len(self._visible_entries) == 1:
                self._pad_list.Select(0)
        finally:
            self._pad_list.Thaw()

        self._update_action_buttons()

    def _selected_row_indices(self) -> list[int]:
        """Return every highlighted row index in ``self._pad_list``."""
        selected_indices: list[int] = []
        row_index = self._pad_list.GetFirstSelected()
        while row_index != wx.NOT_FOUND:
            selected_indices.append(row_index)
            row_index = self._pad_list.GetNextSelected(row_index)
        return selected_indices

    def _resolve_target_entries(self) -> list[ResolvedDisabledPad]:
        """Determine which rows the confirm button will enable right now."""
        selected_indices = self._selected_row_indices()
        if selected_indices:
            return [self._visible_entries[index] for index in selected_indices]
        if self._pad_number_ctrl.GetValue().strip():
            return list(self._visible_entries)
        return []

    def _update_action_buttons(self) -> None:
        """Update button labels and enabled states to match current list state."""
        selected_indices = self._selected_row_indices()
        has_pad_filter = bool(self._pad_number_ctrl.GetValue().strip())
        visible_count = len(self._visible_entries)

        if selected_indices:
            self._enable_button.SetLabel(f"Enable Selected ({len(selected_indices)})")
            self._enable_button.Enable(True)
        elif has_pad_filter and visible_count > 0:
            self._enable_button.SetLabel(f"Enable Matching ({visible_count})")
            self._enable_button.Enable(True)
        else:
            self._enable_button.SetLabel("Enable Selected")
            self._enable_button.Enable(False)

        self._locate_button.Enable(bool(selected_indices) or visible_count == 1)
        self._select_all_button.Enable(visible_count > 0)

    def _on_filter_changed(self, _event: wx.Event) -> None:
        """Refresh rows whenever the footprint choice or pad-number text changes."""
        self._refresh_list()

    def _on_untracked_toggled(self, _event: wx.Event) -> None:
        """Rebuild footprint choices and list when untracked recovery is toggled."""
        self._rebuild_footprint_choices()
        self._refresh_list()

    def _on_selection_changed(self, _event: wx.Event) -> None:
        """Keep button labels synchronized with list selection."""
        self._update_action_buttons()

    def _on_select_all_clicked(self, _event: wx.Event) -> None:
        """Highlight every visible row in the list."""
        for row_index in range(len(self._visible_entries)):
            self._pad_list.Select(row_index)
        self._update_action_buttons()

    def _on_locate_clicked(self, _event: wx.Event) -> None:
        """Focus KiCad's viewport on the first selected (or sole visible) disabled pad."""
        selected_indices = self._selected_row_indices()
        if selected_indices:
            entry = self._visible_entries[selected_indices[0]]
        elif len(self._visible_entries) == 1:
            entry = self._visible_entries[0]
        else:
            return

        # Invisible SMD pads have no GAL view layers, so focus their parent footprint instead.
        has_visible_layers = bool(list(entry.pad.ViewGetLayers()))
        target_item = entry.pad if has_visible_layers or entry.footprint is None else entry.footprint
        _focus_item_on_board(target_item)

    def _on_confirm_clicked(self, _event: wx.Event) -> None:
        """Validate chosen entries and close the dialog with ``wx.ID_OK``."""
        targets = self._resolve_target_entries()
        if not targets:
            wx.MessageBox(
                "Select one or more pads from the list, or enter a matching pad number.",
                "Enable Pad",
                wx.OK | wx.ICON_INFORMATION,
                parent=self,
            )
            return

        self._result_pads = [entry.pad for entry in targets]
        self.EndModal(wx.ID_OK)

    def get_selected_pads(self) -> list[pcbnew.PAD]:
        """Return the ``pcbnew.PAD`` objects confirmed by the user."""
        return list(self._result_pads)


class DisablePadDialog(wx.Dialog):
    """Dialog shown when Disable Pad is invoked without specific pads selected."""

    def __init__(
        self,
        parent: Optional[wx.Window],
        board: pcbnew.BOARD,
        selected_footprints: Optional[list[pcbnew.FOOTPRINT]] = None,
    ) -> None:
        """Create the Disable Pad dialog populated with enabled non-NPTH pads."""
        super().__init__(
            parent,
            title="Disable Pad(s)",
            size=wx.Size(760, 440),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self._board = board
        self._selected_footprints = selected_footprints or []
        self._all_candidates: list[tuple[pcbnew.PAD, pcbnew.FOOTPRINT, str, str]] = []
        self._visible_candidates: list[tuple[pcbnew.PAD, pcbnew.FOOTPRINT, str, str]] = []
        self._result_pads: list[pcbnew.PAD] = []

        self._collect_candidates()
        self._build_controls()
        self._refresh_list()
        self.CentreOnParent()

    def _collect_candidates(self) -> None:
        """Collect all non-NPTH pads that still have copper, paste, or mask layers."""
        for footprint in self._board.GetFootprints():
            footprint_ref = str(footprint.GetReference())
            for pad in footprint.Pads():
                if pad.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH:
                    continue
                if not pad_has_removable_layers(pad):
                    continue
                pad_number = str(pad.GetNumber())
                self._all_candidates.append((pad, footprint, footprint_ref, pad_number))

        self._all_candidates.sort(
            key=lambda item: (
                natural_sort_key(item[2]),
                natural_sort_key(item[3]),
                int(item[0].GetPosition().x),
                int(item[0].GetPosition().y),
            )
        )

    def _build_controls(self) -> None:
        """Construct dialog widgets, sizers, and event bindings."""
        outer_sizer = wx.BoxSizer(wx.VERTICAL)

        intro_label = wx.StaticText(
            self,
            label=(
                "No pads are directly selected. Choose footprint and pad(s) to remove "
                "from all copper, paste, and mask layers."
            ),
        )
        outer_sizer.Add(intro_label, 0, wx.ALL | wx.EXPAND, 10)

        available_refs = [item[2] for item in self._all_candidates if item[2]]
        self._footprint_choices, default_index = _build_footprint_choices(
            available_refs=available_refs,
            selected_footprints=self._selected_footprints,
        )

        filter_sizer = wx.FlexGridSizer(rows=1, cols=4, vgap=6, hgap=8)
        filter_sizer.AddGrowableCol(3, 1)

        fp_label = wx.StaticText(self, label="Footprint:")
        self._footprint_choice = wx.Choice(
            self,
            choices=[label for label, _ in self._footprint_choices],
        )
        if self._footprint_choices:
            self._footprint_choice.SetSelection(default_index)
        self._footprint_choice.Bind(wx.EVT_CHOICE, self._on_filter_changed)

        pad_label = wx.StaticText(self, label="Pad number(s):")
        self._pad_number_ctrl = wx.TextCtrl(self, style=wx.TE_PROCESS_ENTER)
        self._pad_number_ctrl.SetHint("e.g. 1, 3-5, GND (blank = list selection)")
        self._pad_number_ctrl.Bind(wx.EVT_TEXT, self._on_filter_changed)
        self._pad_number_ctrl.Bind(wx.EVT_TEXT_ENTER, self._on_confirm_clicked)

        filter_sizer.Add(fp_label, 0, wx.ALIGN_CENTER_VERTICAL)
        filter_sizer.Add(self._footprint_choice, 0, wx.ALIGN_CENTER_VERTICAL)
        filter_sizer.Add(pad_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        filter_sizer.Add(self._pad_number_ctrl, 1, wx.EXPAND | wx.ALIGN_CENTER_VERTICAL)
        outer_sizer.Add(filter_sizer, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.EXPAND, 10)

        self._pad_list = wx.ListCtrl(
            self,
            style=wx.LC_REPORT | wx.BORDER_SUNKEN,
        )
        self._pad_list.InsertColumn(0, "Footprint", width=95)
        self._pad_list.InsertColumn(1, "Pad #", width=75)
        self._pad_list.InsertColumn(2, "Net", width=130)
        self._pad_list.InsertColumn(3, "Type", width=65)
        self._pad_list.InsertColumn(4, "Current Layers", width=220)
        self._pad_list.InsertColumn(5, "Position (mm)", width=135)
        self._pad_list.Bind(wx.EVT_LIST_ITEM_SELECTED, self._on_selection_changed)
        self._pad_list.Bind(wx.EVT_LIST_ITEM_DESELECTED, self._on_selection_changed)
        self._pad_list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._on_locate_clicked)
        outer_sizer.Add(self._pad_list, 1, wx.LEFT | wx.RIGHT | wx.EXPAND, 10)

        button_sizer = wx.BoxSizer(wx.HORIZONTAL)
        self._locate_button = wx.Button(self, label="Locate")
        self._locate_button.Bind(wx.EVT_BUTTON, self._on_locate_clicked)
        self._select_all_button = wx.Button(self, label="Select All")
        self._select_all_button.Bind(wx.EVT_BUTTON, self._on_select_all_clicked)

        self._disable_button = wx.Button(self, wx.ID_OK, label="Disable Selected")
        self._disable_button.SetDefault()
        self._disable_button.Bind(wx.EVT_BUTTON, self._on_confirm_clicked)
        cancel_button = wx.Button(self, wx.ID_CANCEL, label="Cancel")

        button_sizer.Add(self._locate_button, 0, wx.RIGHT, 6)
        button_sizer.Add(self._select_all_button, 0)
        button_sizer.AddStretchSpacer(1)
        button_sizer.Add(self._disable_button, 0, wx.RIGHT, 6)
        button_sizer.Add(cancel_button, 0)
        outer_sizer.Add(button_sizer, 0, wx.ALL | wx.EXPAND, 10)

        self.SetSizer(outer_sizer)
        self.SetMinSize(wx.Size(640, 320))
        self._pad_number_ctrl.SetFocus()

    def _selected_footprint_refs(self) -> Optional[set[str]]:
        """Return the active footprint filter set, or ``None`` for all footprints."""
        selection_index = self._footprint_choice.GetSelection()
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

        spec_text = self._pad_number_ctrl.GetValue().strip()
        if not spec_text:
            self._visible_candidates = pool
        else:
            known_numbers = {item[3] for item in pool if item[3]}
            requested_tokens = parse_pad_number_spec(spec_text, known_pad_numbers=known_numbers)
            matched_uuids: set[str] = set()
            filtered_items: list[tuple[pcbnew.PAD, pcbnew.FOOTPRINT, str, str]] = []
            for token in requested_tokens:
                exact_matches = [item for item in pool if item[3] == token]
                if exact_matches:
                    chosen_matches = exact_matches
                else:
                    token_lower = token.lower()
                    chosen_matches = [item for item in pool if item[3].lower() == token_lower]

                for item in chosen_matches:
                    pad_uuid = str(item[0].m_Uuid.AsString())
                    if pad_uuid not in matched_uuids:
                        matched_uuids.add(pad_uuid)
                        filtered_items.append(item)
            self._visible_candidates = filtered_items

        self._pad_list.Freeze()
        try:
            self._pad_list.DeleteAllItems()
            for row_index, (pad, _fp, fp_ref, pad_number) in enumerate(self._visible_candidates):
                abs_pos = pad.GetPosition()
                layer_names = layer_set_to_display_names(self._board, pad.GetLayerSet())
                self._pad_list.InsertItem(row_index, fp_ref or "<none>")
                self._pad_list.SetItem(row_index, 1, pad_number or "<unnamed>")
                self._pad_list.SetItem(row_index, 2, str(pad.GetNetname()) or "<no net>")
                self._pad_list.SetItem(row_index, 3, _pad_attribute_label(pad.GetAttribute()))
                self._pad_list.SetItem(row_index, 4, ", ".join(layer_names))
                self._pad_list.SetItem(
                    row_index,
                    5,
                    f"({pcbnew.ToMM(abs_pos.x):.2f}, {pcbnew.ToMM(abs_pos.y):.2f})",
                )

            if len(self._visible_candidates) == 1:
                self._pad_list.Select(0)
        finally:
            self._pad_list.Thaw()

        self._update_action_buttons()

    def _selected_row_indices(self) -> list[int]:
        """Return every highlighted row index in ``self._pad_list``."""
        selected_indices: list[int] = []
        row_index = self._pad_list.GetFirstSelected()
        while row_index != wx.NOT_FOUND:
            selected_indices.append(row_index)
            row_index = self._pad_list.GetNextSelected(row_index)
        return selected_indices

    def _update_action_buttons(self) -> None:
        """Update button labels and enabled states to reflect current selection."""
        selected_indices = self._selected_row_indices()
        has_pad_filter = bool(self._pad_number_ctrl.GetValue().strip())
        visible_count = len(self._visible_candidates)

        if selected_indices:
            self._disable_button.SetLabel(f"Disable Selected ({len(selected_indices)})")
            self._disable_button.Enable(True)
        elif has_pad_filter and visible_count > 0:
            self._disable_button.SetLabel(f"Disable Matching ({visible_count})")
            self._disable_button.Enable(True)
        else:
            self._disable_button.SetLabel("Disable Selected")
            self._disable_button.Enable(False)

        self._locate_button.Enable(bool(selected_indices) or visible_count == 1)
        self._select_all_button.Enable(visible_count > 0)

    def _on_filter_changed(self, _event: wx.Event) -> None:
        """Refresh list rows whenever the footprint choice or pad-number text changes."""
        self._refresh_list()

    def _on_selection_changed(self, _event: wx.Event) -> None:
        """Keep button labels synchronized with list selection."""
        self._update_action_buttons()

    def _on_select_all_clicked(self, _event: wx.Event) -> None:
        """Highlight every visible row in the list."""
        for row_index in range(len(self._visible_candidates)):
            self._pad_list.Select(row_index)
        self._update_action_buttons()

    def _on_locate_clicked(self, _event: wx.Event) -> None:
        """Focus KiCad's viewport on the first selected (or sole visible) pad."""
        selected_indices = self._selected_row_indices()
        if selected_indices:
            target_pad = self._visible_candidates[selected_indices[0]][0]
        elif len(self._visible_candidates) == 1:
            target_pad = self._visible_candidates[0][0]
        else:
            return
        _focus_item_on_board(target_pad)

    def _on_confirm_clicked(self, _event: wx.Event) -> None:
        """Validate chosen pads and close the dialog with ``wx.ID_OK``."""
        selected_indices = self._selected_row_indices()
        if selected_indices:
            self._result_pads = [self._visible_candidates[index][0] for index in selected_indices]
        elif self._pad_number_ctrl.GetValue().strip() and self._visible_candidates:
            self._result_pads = [item[0] for item in self._visible_candidates]
        else:
            wx.MessageBox(
                "Select one or more pads from the list, or enter a matching pad number.",
                "Disable Pad",
                wx.OK | wx.ICON_INFORMATION,
                parent=self,
            )
            return

        self.EndModal(wx.ID_OK)

    def get_selected_pads(self) -> list[pcbnew.PAD]:
        """Return the ``pcbnew.PAD`` objects confirmed by the user."""
        return list(self._result_pads)
