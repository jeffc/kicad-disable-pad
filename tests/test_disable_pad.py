"""End-to-end tests for the KiCad Disable Pad / Enable Pad plugin.

Tests exercise pure core helpers, full ``pcbnew.SaveBoard`` -> ``pcbnew.LoadBoard``
disk round-trips, real ``kicad-cli`` Gerber and DRC runs, ActionPlugin metadata,
toolbar icon assets, and the installed KiCad 10 symlink.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pcbnew
from PIL import Image
import pytest

# Prevent ActionPlugin.register() from firing KiCad's C++ PgmOrNull assert during tests.
os.environ["DISABLE_PAD_NO_AUTO_REGISTER"] = "1"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from disable_pad import actions, core  # noqa: E402

KICAD_SYMLINK_PATH = Path.home() / ".local/share/kicad/10.0/scripting/plugins/disable_pad"


def _make_board_with_net(net_name: str = "SIG_A") -> tuple[pcbnew.BOARD, pcbnew.NETINFO_ITEM]:
    """Create a minimal empty board with one named net and standard copper layers."""
    board = pcbnew.BOARD()
    board.SetCopperLayerCount(4)
    net_info = pcbnew.NETINFO_ITEM(board, net_name)
    board.Add(net_info)
    return board, net_info


def _make_footprint(
    board: pcbnew.BOARD,
    reference: str,
    position_mm: tuple[float, float] = (10.0, 10.0),
) -> pcbnew.FOOTPRINT:
    """Create and attach a footprint at ``position_mm`` on ``board``."""
    footprint = pcbnew.FOOTPRINT(board)
    footprint.SetReference(reference)
    footprint.SetPosition(
        pcbnew.VECTOR2I(pcbnew.FromMM(position_mm[0]), pcbnew.FromMM(position_mm[1]))
    )
    board.Add(footprint)
    return footprint


def _add_smd_pad(
    footprint: pcbnew.FOOTPRINT,
    pad_number: str,
    rel_pos_mm: tuple[float, float],
    size_mm: tuple[float, float] = (1.2, 0.8),
    net_info: pcbnew.NETINFO_ITEM | None = None,
    extra_layers: tuple[int, ...] = (),
    pin_function: str = "",
    pin_type: str = "",
    flipped_pad_layers: bool = False,
) -> pcbnew.PAD:
    """Add an SMD pad with optional extra non-copper layers and pin metadata."""
    pad = pcbnew.PAD(footprint)
    pad.SetNumber(pad_number)
    pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
    pad.SetShape(pcbnew.PAD_SHAPE_RECT)
    pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(size_mm[0]), pcbnew.FromMM(size_mm[1])))
    pad.SetFPRelativePosition(
        pcbnew.VECTOR2I(pcbnew.FromMM(rel_pos_mm[0]), pcbnew.FromMM(rel_pos_mm[1]))
    )

    layer_set = pcbnew.LSET(pad.SMDMask())
    if flipped_pad_layers:
        layer_set.FlipStandardLayers()
    for layer_id in extra_layers:
        layer_set.AddLayer(layer_id)
    pad.SetLayerSet(layer_set)

    if net_info is not None:
        pad.SetNet(net_info)
    if pin_function:
        pad.SetPinFunction(pin_function)
    if pin_type:
        pad.SetPinType(pin_type)

    footprint.Add(pad)
    return pad


def _add_pth_pad(
    footprint: pcbnew.FOOTPRINT,
    pad_number: str,
    rel_pos_mm: tuple[float, float],
    size_mm: tuple[float, float] = (1.8, 1.8),
    drill_mm: float = 0.9,
    net_info: pcbnew.NETINFO_ITEM | None = None,
) -> pcbnew.PAD:
    """Add a standard plated through-hole pad."""
    pad = pcbnew.PAD(footprint)
    pad.SetNumber(pad_number)
    pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
    pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(size_mm[0]), pcbnew.FromMM(size_mm[1])))
    pad.SetDrillSize(pcbnew.VECTOR2I(pcbnew.FromMM(drill_mm), pcbnew.FromMM(drill_mm)))
    pad.SetFPRelativePosition(
        pcbnew.VECTOR2I(pcbnew.FromMM(rel_pos_mm[0]), pcbnew.FromMM(rel_pos_mm[1]))
    )
    pad.SetLayerSet(pcbnew.LSET(pad.PTHMask()))
    if net_info is not None:
        pad.SetNet(net_info)
    footprint.Add(pad)
    return pad


def _add_npth_pad(
    footprint: pcbnew.FOOTPRINT,
    rel_pos_mm: tuple[float, float],
    drill_mm: float = 3.2,
) -> pcbnew.PAD:
    """Add an unplated mechanical mounting hole pad."""
    pad = pcbnew.PAD(footprint)
    pad.SetNumber("")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
    pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(drill_mm), pcbnew.FromMM(drill_mm)))
    pad.SetDrillSize(pcbnew.VECTOR2I(pcbnew.FromMM(drill_mm), pcbnew.FromMM(drill_mm)))
    pad.SetFPRelativePosition(
        pcbnew.VECTOR2I(pcbnew.FromMM(rel_pos_mm[0]), pcbnew.FromMM(rel_pos_mm[1]))
    )
    pad.SetLayerSet(pcbnew.LSET(pad.UnplatedHoleMask()))
    footprint.Add(pad)
    return pad


def _layer_names(layer_set: pcbnew.LSET) -> set[str]:
    """Return canonical layer names as a Python set for concise assertions."""
    return set(core.layer_set_to_canonical_names(layer_set))


def _save_and_reload(board: pcbnew.BOARD, pcb_path: Path) -> pcbnew.BOARD:
    """Save a board to disk and load it back using KiCad's native S-expr IO."""
    pcbnew.SaveBoard(str(pcb_path), board)
    return pcbnew.LoadBoard(str(pcb_path))


def _add_board_outline(board: pcbnew.BOARD, width_mm: float = 40.0, height_mm: float = 40.0) -> None:
    """Add a simple rectangular Edge.Cuts outline so DRC/Gerber exports have a board area."""
    outline = pcbnew.PCB_SHAPE(board)
    outline.SetShape(pcbnew.SHAPE_T_RECT)
    outline.SetLayer(pcbnew.Edge_Cuts)
    outline.SetStart(pcbnew.VECTOR2I(0, 0))
    outline.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(width_mm), pcbnew.FromMM(height_mm)))
    outline.SetWidth(pcbnew.FromMM(0.1))
    board.Add(outline)


def test_parse_pad_number_spec_cases() -> None:
    """Verify single, list, range, alphanumeric, literal hyphenated, and empty specs."""
    assert core.parse_pad_number_spec("") == []
    assert core.parse_pad_number_spec("   , ;  ") == []
    assert core.parse_pad_number_spec("1") == ["1"]
    assert core.parse_pad_number_spec("1, 3, 5") == ["1", "3", "5"]
    assert core.parse_pad_number_spec("1-4") == ["1", "2", "3", "4"]
    assert core.parse_pad_number_spec("1, 3-5, 8, 4") == ["1", "3", "4", "5", "8"]
    assert core.parse_pad_number_spec("A1, A2  GND") == ["A1", "A2", "GND"]
    # Literal hyphenated pad name should be preserved instead of expanded when known.
    assert core.parse_pad_number_spec("1-4, 2", known_pad_numbers={"1-4", "2"}) == ["1-4", "2"]
    # Reversed numeric ranges stay literal rather than silently dropping input.
    assert core.parse_pad_number_spec("5-2") == ["5-2"]
    # Overly large ranges are not expanded.
    assert core.parse_pad_number_spec("1-5000") == ["1-5000"]


def test_layer_name_canonical_round_trip() -> None:
    """Ensure every KiCad layer ID round-trips cleanly via LSET.Name / NameToLayer."""
    all_layer_set = pcbnew.LSET.AllLayersMask()
    names = core.layer_set_to_canonical_names(all_layer_set)
    restored = core.canonical_names_to_layer_set(names)
    assert list(all_layer_set.Seq()) == list(restored.Seq())

    # Fallback hex string should restore layers when names are empty.
    sample_set = pcbnew.LSET(pcbnew.PAD.SMDMask())
    sample_set.AddLayer(pcbnew.Eco1_User)
    restored_from_hex = core.canonical_names_to_layer_set([], fallback_hex=sample_set.FmtHex())
    assert _layer_names(restored_from_hex) == _layer_names(sample_set)


def test_disable_enable_smd_pth_custom_and_npth(tmp_path: Path) -> None:
    """Verify disabling/enabling SMD, flipped SMD, PTH, custom-shape, custom-padstack, and NPTH."""
    board, net_sig = _make_board_with_net("SIG_A")
    # Verify unrelated user board properties are preserved intact.
    user_props = board.GetProperties()
    user_props["user.note"] = "keep-me"
    board.SetProperties(user_props)

    footprint = _make_footprint(board, "U1", (15.0, 15.0))

    # 1. Standard SMD pad with an extra Eco1.User layer that must remain intact.
    pad_smd = _add_smd_pad(
        footprint,
        "1",
        (0.0, 0.0),
        net_info=net_sig,
        extra_layers=(pcbnew.Eco1_User,),
        pin_function="IO1",
        pin_type="bidirectional",
    )
    # 2. Flipped SMD pad on B.Cu.
    pad_back = _add_smd_pad(footprint, "2", (3.0, 0.0), flipped_pad_layers=True)
    # 3. Standard PTH pad with drill hole.
    pad_pth = _add_pth_pad(footprint, "3", (6.0, 0.0), drill_mm=0.9, net_info=net_sig)
    # 4. Custom-shape SMD pad with a graphic primitive.
    pad_custom = _add_smd_pad(footprint, "C1", (9.0, 0.0))
    pad_custom.SetShape(pcbnew.PAD_SHAPE_CUSTOM)
    custom_seg = pcbnew.PCB_SHAPE()
    custom_seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
    custom_seg.SetStart(pcbnew.VECTOR2I(0, 0))
    custom_seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(1.5), 0))
    custom_seg.SetWidth(pcbnew.FromMM(0.25))
    pad_custom.AddPrimitiveShape(pcbnew.F_Cu, custom_seg)
    # 5. PTH pad with MODE_CUSTOM padstack (different F.Cu vs B.Cu shapes/sizes).
    pad_stack = _add_pth_pad(footprint, "M1", (12.0, 0.0), drill_mm=0.8)
    padstack = pad_stack.Padstack()
    padstack.SetMode(pcbnew.PADSTACK.MODE_CUSTOM)
    padstack.SetShape(pcbnew.PAD_SHAPE_OVAL, pcbnew.F_Cu)
    padstack.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(2.2), pcbnew.FromMM(1.1)), pcbnew.F_Cu)
    padstack.SetShape(pcbnew.PAD_SHAPE_RECT, pcbnew.B_Cu)
    padstack.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(1.6), pcbnew.FromMM(1.6)), pcbnew.B_Cu)
    # 6. Mechanical NPTH mounting hole (must be skipped cleanly).
    pad_npth = _add_npth_pad(footprint, (16.0, 0.0), drill_mm=3.2)

    orig_pth_layers = _layer_names(pad_pth.GetLayerSet())
    orig_stack_layers = _layer_names(pad_stack.GetLayerSet())
    pth_uuid = str(pad_pth.m_Uuid.AsString())

    summary = core.disable_pads(
        board,
        [pad_smd, pad_back, pad_pth, pad_custom, pad_stack, pad_npth],
    )
    assert summary.changed_count == 5
    assert summary.skipped_count == 1
    assert "NPTH" in summary.skipped_pads[0]

    # Copper, paste, and mask layers are gone; Eco1.User on pad 1 remains.
    # Disabled PTH pads temporarily switch to PAD_ATTRIB_NPTH so KiCad 10 keeps
    # their layers empty across LoadBoard and Gerber export.
    assert _layer_names(pad_smd.GetLayerSet()) == {"Eco1.User"}
    assert _layer_names(pad_back.GetLayerSet()) == set()
    assert _layer_names(pad_pth.GetLayerSet()) == set()
    assert pad_pth.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH
    assert pad_pth.HasHole() is True
    assert pad_pth.GetDrillSize() == pcbnew.VECTOR2I(pcbnew.FromMM(0.9), pcbnew.FromMM(0.9))
    assert _layer_names(pad_custom.GetLayerSet()) == set()
    assert _layer_names(pad_stack.GetLayerSet()) == set()
    assert pad_stack.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH

    # Disabling an already-disabled SMD or PTH pad is a safe no-op and must not
    # overwrite saved metadata or misreport the disabled PTH pad as a mounting hole.
    saved_before = core.load_state_records(board)
    repeat_summary = core.disable_pads(board, [pad_smd, pad_pth])
    assert repeat_summary.changed_count == 0
    assert repeat_summary.skipped_count == 2
    assert all("already disabled" in msg for msg in repeat_summary.skipped_pads)
    assert core.load_state_records(board)[str(pad_smd.m_Uuid.AsString())].original_layers == (
        saved_before[str(pad_smd.m_Uuid.AsString())].original_layers
    )

    # Full disk save + reload round-trip.
    pcb_path = tmp_path / "roundtrip.kicad_pcb"
    reloaded = _save_and_reload(board, pcb_path)
    reloaded_fp = list(reloaded.GetFootprints())[0]

    # Confirm KiCad 10 actually stripped pad numbers from empty-layer pads upon reload,
    # and kept the disabled PTH pad as PAD_ATTRIB_NPTH with empty layers.
    assert all(str(pad.GetNumber()) == "" for pad in reloaded_fp.Pads())
    reloaded_pth = next(
        pad for pad in reloaded_fp.Pads() if str(pad.m_Uuid.AsString()) == pth_uuid
    )
    assert reloaded_pth.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH
    assert _layer_names(reloaded_pth.GetLayerSet()) == set()

    # Confirm plugin still resolves every disabled pad with original numbers and metadata.
    resolved, _, _ = core.reconcile_disabled_pads(reloaded)
    assert [entry.pad_number for entry in resolved] == ["1", "2", "3", "C1", "M1"]

    # Exercise direct-selection fast path on the visible disabled PTH hole first.
    reloaded_pth.SetSelected()
    selected_pads, _ = core.get_selected_pads_and_footprints(reloaded)
    assert [str(pad.m_Uuid.AsString()) for pad in selected_pads] == [pth_uuid]
    pth_enable_summary = core.enable_pads(reloaded, selected_pads, allow_untracked=True)
    assert pth_enable_summary.changed_count == 1
    assert not pth_enable_summary.warnings

    # Re-enable remaining disabled pads by pad number spec.
    enable_summary = core.enable_pads_by_number(reloaded, "1-2, C1, M1", footprint_refs=["U1"])
    assert enable_summary.changed_count == 4
    assert not enable_summary.warnings

    # Verify restored attributes, layers, pad numbers, net, pin metadata, primitives, and padstack.
    pads_by_num = {str(pad.GetNumber()): pad for pad in reloaded_fp.Pads()}
    assert _layer_names(pads_by_num["1"].GetLayerSet()) == {"F.Cu", "F.Mask", "F.Paste", "Eco1.User"}
    assert str(pads_by_num["1"].GetNetname()) == "SIG_A"
    assert str(pads_by_num["1"].GetPinFunction()) == "IO1"
    assert str(pads_by_num["1"].GetPinType()) == "bidirectional"
    assert _layer_names(pads_by_num["2"].GetLayerSet()) == {"B.Cu", "B.Mask", "B.Paste"}
    assert pads_by_num["3"].GetAttribute() == pcbnew.PAD_ATTRIB_PTH
    assert _layer_names(pads_by_num["3"].GetLayerSet()) == orig_pth_layers
    assert pads_by_num["3"].GetDrillSize() == pcbnew.VECTOR2I(pcbnew.FromMM(0.9), pcbnew.FromMM(0.9))
    assert str(pads_by_num["3"].GetNetname()) == "SIG_A"
    assert pads_by_num["C1"].GetShape() == pcbnew.PAD_SHAPE_CUSTOM
    assert _layer_names(pads_by_num["C1"].GetLayerSet()) == {"F.Cu", "F.Mask", "F.Paste"}
    restored_stack_pad = pads_by_num["M1"]
    assert restored_stack_pad.GetAttribute() == pcbnew.PAD_ATTRIB_PTH
    assert _layer_names(restored_stack_pad.GetLayerSet()) == orig_stack_layers
    assert restored_stack_pad.Padstack().Mode() == pcbnew.PADSTACK.MODE_CUSTOM
    assert restored_stack_pad.Padstack().Shape(pcbnew.F_Cu) == pcbnew.PAD_SHAPE_OVAL
    assert restored_stack_pad.Padstack().Shape(pcbnew.B_Cu) == pcbnew.PAD_SHAPE_RECT

    # Confirm custom segment primitive survived disabled save/reload.
    sf = pcbnew.STRING_FORMATTER()
    io = pcbnew.PCB_IO_KICAD_SEXPR()
    io.FormatBoardToFormatter(sf, reloaded)
    assert "(primitives" in sf.GetString() and "(gr_line" in sf.GetString()

    # Property key removed once the final disabled pad is restored; user property preserved.
    final_props = {str(k): str(v) for k, v in reloaded.GetProperties().items()}
    assert core.STATE_PROPERTY_KEY not in final_props
    assert final_props["user.note"] == "keep-me"


def test_duplicate_pad_numbers_independent_and_together(tmp_path: Path) -> None:
    """Verify duplicate pad numbers on one footprint are keyed safely by UUID."""
    board, net_gnd = _make_board_with_net("GND")
    footprint = _make_footprint(board, "J1", (20.0, 20.0))
    pad_gnd_a = _add_smd_pad(footprint, "GND", (0.0, 0.0), net_info=net_gnd)
    pad_gnd_b = _add_smd_pad(footprint, "GND", (5.0, 0.0), net_info=net_gnd)
    uuid_a = str(pad_gnd_a.m_Uuid.AsString())
    uuid_b = str(pad_gnd_b.m_Uuid.AsString())

    core.disable_pads(board, [pad_gnd_a, pad_gnd_b])
    reloaded = _save_and_reload(board, tmp_path / "dup_gnd.kicad_pcb")

    # Restore only the first GND pad individually by live reference.
    resolved, _, _ = core.reconcile_disabled_pads(reloaded)
    assert len(resolved) == 2
    first_entry = next(item for item in resolved if str(item.pad.m_Uuid.AsString()) == uuid_a)
    core.enable_pads(reloaded, [first_entry.pad])

    remaining, _, _ = core.reconcile_disabled_pads(reloaded)
    assert len(remaining) == 1
    assert str(remaining[0].pad.m_Uuid.AsString()) == uuid_b

    # Now restore the second GND pad by pad number.
    summary = core.enable_pads_by_number(reloaded, "GND", footprint_refs=["J1"])
    assert summary.changed_count == 1
    assert core.STATE_PROPERTY_KEY not in {str(k) for k in reloaded.GetProperties()}


def test_footprint_flipped_while_pad_disabled(tmp_path: Path) -> None:
    """Verify restoring a pad after flipping its footprint mirrors front/back layers."""
    board, _ = _make_board_with_net("SIG")
    footprint = _make_footprint(board, "R1", (12.0, 12.0))
    pad = _add_smd_pad(footprint, "1", (0.0, 0.0))

    assert _layer_names(pad.GetLayerSet()) == {"F.Cu", "F.Mask", "F.Paste"}
    core.disable_pads(board, [pad])

    # Flip the footprint to the bottom side while pad 1 is disabled.
    footprint.Flip(footprint.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
    assert footprint.IsFlipped() is True

    reloaded = _save_and_reload(board, tmp_path / "flipped.kicad_pcb")
    resolved, _, _ = core.reconcile_disabled_pads(reloaded)
    assert len(resolved) == 1
    assert resolved[0].footprint_was_flipped is True

    summary = core.enable_pads_by_number(reloaded, "1", footprint_refs=["R1"])
    assert summary.changed_count == 1
    reloaded_pad = list(list(reloaded.GetFootprints())[0].Pads())[0]
    assert str(reloaded_pad.GetNumber()) == "1"
    assert _layer_names(reloaded_pad.GetLayerSet()) == {"B.Cu", "B.Mask", "B.Paste"}


def test_reconciliation_prunes_stale_and_untracked_recovery() -> None:
    """Verify stale records are pruned, re-annotation updates refs, and untracked pads recover."""
    board, _ = _make_board_with_net("NET1")
    fp_keep = _make_footprint(board, "U1", (10.0, 10.0))
    fp_delete = _make_footprint(board, "U2", (20.0, 10.0))
    pad_keep = _add_smd_pad(fp_keep, "1", (0.0, 0.0))
    pad_manual_restore = _add_smd_pad(fp_keep, "2", (2.0, 0.0))
    pad_deleted = _add_smd_pad(fp_delete, "1", (0.0, 0.0))
    pad_untracked = _add_smd_pad(fp_keep, "9", (4.0, 0.0))
    _add_npth_pad(fp_keep, (8.0, 0.0))

    core.disable_pads(board, [pad_keep, pad_manual_restore, pad_deleted])
    # Re-annotate U1 -> U12, manually restore pad 2, and remove U2.
    fp_keep.SetReference("U12")
    pad_manual_restore.SetLayerSet(pcbnew.LSET(pad_manual_restore.SMDMask()))
    board.Remove(fp_delete)
    # Strip pad 9 manually without plugin metadata.
    pad_untracked.SetLayerSet(pcbnew.LSET())

    resolved, active_records, did_change = core.reconcile_disabled_pads(board, persist_cleanup=True)
    assert did_change is True
    assert len(resolved) == 1
    assert resolved[0].footprint_ref == "U12"
    assert resolved[0].pad_number == "1"
    assert set(active_records.keys()) == {str(pad_keep.m_Uuid.AsString())}

    # Untracked discovery finds pad 9 and ignores the NPTH mounting hole.
    untracked = core.find_untracked_disabled_pads(board, set(active_records.keys()))
    assert [str(entry.pad.m_Uuid.AsString()) for entry in untracked] == [
        str(pad_untracked.m_Uuid.AsString())
    ]

    summary = core.enable_pads(board, [untracked[0].pad], allow_untracked=True)
    assert summary.changed_count == 1
    assert _layer_names(pad_untracked.GetLayerSet()) == {"F.Cu", "F.Mask", "F.Paste"}


def test_rekey_fallback_after_pad_uuid_change() -> None:
    """Verify conservative fallback re-keys a record if a pad UUID changed on the same footprint."""
    board, _ = _make_board_with_net("SIG")
    footprint = _make_footprint(board, "U5", (5.0, 5.0))
    pad = _add_smd_pad(footprint, "4", (1.25, -0.5))
    old_uuid = str(pad.m_Uuid.AsString())

    core.disable_pads(board, [pad])
    # Simulate a footprint update replacing the pad's UUID while keeping position/layers empty.
    pad.ResetUuid()
    new_uuid = str(pad.m_Uuid.AsString())
    assert new_uuid != old_uuid

    resolved, active_records, did_change = core.reconcile_disabled_pads(board, persist_cleanup=True)
    assert did_change is True
    assert len(resolved) == 1
    assert list(active_records.keys()) == [new_uuid]
    assert resolved[0].pad_number == "4"


def test_kicad_cli_gerbers_and_drc(tmp_path: Path) -> None:
    """Confirm disabled SMD/PTH pads vanish from all Cu/Mask/Paste Gerbers and DRC runs cleanly."""
    board, net_vcc = _make_board_with_net("VCC")
    _add_board_outline(board, 30.0, 30.0)
    footprint = _make_footprint(board, "U1", (15.0, 15.0))
    pad_smd = _add_smd_pad(footprint, "1", (0.0, 0.0), size_mm=(2.0, 1.0), net_info=net_vcc)
    pad_pth = _add_pth_pad(footprint, "2", (5.0, 0.0), size_mm=(2.0, 2.0), drill_mm=0.9, net_info=net_vcc)

    disabled_pcb = tmp_path / "board_disabled.kicad_pcb"
    enabled_pcb = tmp_path / "board_enabled.kicad_pcb"
    disabled_gerbers = tmp_path / "gerbers_disabled"
    enabled_gerbers = tmp_path / "gerbers_enabled"
    disabled_gerbers.mkdir()
    enabled_gerbers.mkdir()

    # Save board with both SMD and PTH pads disabled.
    disable_summary = core.disable_pads(board, [pad_smd, pad_pth])
    assert disable_summary.changed_count == 2
    pcbnew.SaveBoard(str(disabled_pcb), board)

    # Reload, re-enable both pads, and save enabled board.
    reloaded = pcbnew.LoadBoard(str(disabled_pcb))
    enable_summary = core.enable_pads_by_number(reloaded, "1-2", footprint_refs=["U1"])
    assert enable_summary.changed_count == 2
    pcbnew.SaveBoard(str(enabled_pcb), reloaded)

    for pcb_file, out_dir in (
        (disabled_pcb, disabled_gerbers),
        (enabled_pcb, enabled_gerbers),
    ):
        gerber_result = subprocess.run(
            [
                "kicad-cli",
                "pcb",
                "export",
                "gerbers",
                "--layers",
                "F.Cu,B.Cu,F.Mask,B.Mask,F.Paste,B.Paste",
                "--output",
                str(out_dir),
                str(pcb_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert gerber_result.returncode == 0, gerber_result.stderr

    # On Gerber files, a flashed pad emits a D03 command ("D03*").
    expected_enabled_flash = {
        "F_Cu.gtl": True,
        "B_Cu.gbl": True,
        "F_Mask.gts": True,
        "B_Mask.gbs": True,
        "F_Paste.gtp": True,
        "B_Paste.gbp": False,
    }
    for suffix, expect_enabled in expected_enabled_flash.items():
        disabled_matches = list(disabled_gerbers.glob(f"*{suffix}"))
        enabled_matches = list(enabled_gerbers.glob(f"*{suffix}"))
        assert len(disabled_matches) == 1
        assert len(enabled_matches) == 1
        disabled_text = disabled_matches[0].read_text(encoding="utf-8")
        enabled_text = enabled_matches[0].read_text(encoding="utf-8")
        assert "D03*" not in disabled_text, f"Unexpected flash in {disabled_matches[0]}"
        assert ("D03*" in enabled_text) is expect_enabled, f"Unexpected flash state in {enabled_matches[0]}"

    # Run kicad-cli DRC on the disabled-pad board and confirm valid JSON report.
    drc_json_path = tmp_path / "drc.json"
    drc_result = subprocess.run(
        [
            "kicad-cli",
            "pcb",
            "drc",
            "--format",
            "json",
            "--output",
            str(drc_json_path),
            str(disabled_pcb),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert drc_result.returncode == 0, drc_result.stderr
    drc_report = json.loads(drc_json_path.read_text(encoding="utf-8"))
    assert "violations" in drc_report
    assert "unconnected_items" in drc_report


def test_action_plugins_icons_and_kicad_symlink() -> None:
    """Verify ActionPlugin metadata, 24x24 RGBA PNG icons, and KiCad 10 symlink."""
    disable_plugin = actions.DisablePadAction()
    enable_plugin = actions.EnablePadAction()

    assert disable_plugin.GetName() == "Disable Pad"
    assert enable_plugin.GetName() == "Enable Pad"
    assert disable_plugin.GetShowToolbarButton() is True
    assert enable_plugin.GetShowToolbarButton() is True

    icon_paths = [
        Path(disable_plugin.GetIconFileName(False)),
        Path(disable_plugin.GetIconFileName(True)),
        Path(enable_plugin.GetIconFileName(False)),
        Path(enable_plugin.GetIconFileName(True)),
    ]
    for icon_path in icon_paths:
        assert icon_path.is_file(), f"Missing icon: {icon_path}"
        with Image.open(icon_path) as image:
            assert image.size == (24, 24)
            assert image.mode == "RGBA"

    # Verify the KiCad plugins symlink only when present on the current machine,
    # so fresh clones on other systems can still run the full test suite cleanly.
    if KICAD_SYMLINK_PATH.exists() or KICAD_SYMLINK_PATH.is_symlink():
        assert KICAD_SYMLINK_PATH.is_symlink()
        assert KICAD_SYMLINK_PATH.resolve() == (PROJECT_ROOT / "disable_pad").resolve()
        assert (KICAD_SYMLINK_PATH / "__init__.py").is_file()
