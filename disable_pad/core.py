"""Headless core logic for disabling and re-enabling KiCad PCB pads.

This module intentionally does NOT import ``wx`` so it can be exercised directly
inside unit tests, CLI scripts, and KiCad's embedded Python runtime alike.

Key KiCad 10 persistence details handled here:
1. When all copper, paste, and mask layers are removed from a pad, KiCad 10 sets
   ``pad.CanHaveNumber()`` to ``False``. The pad number stays visible in memory
   until the file is reloaded, at which point KiCad clears ``pad.GetNumber()`` to
   ``""``. However, ``pad.m_Uuid``, geometry, custom primitives, padstack modes,
   drill size, net, pin function, and pin type are preserved.
2. Disabled pad metadata is therefore stored inside the board's own S-expression
   properties table (``board.GetProperties()`` / ``board.SetProperties()``) under
   ``STATE_PROPERTY_KEY``, serialized as compact JSON. When the last disabled pad
   is restored, that property key is deleted so the ``.kicad_pcb`` stays clean.
3. On re-enable, ``pad.SetLayerSet(restored_layers)`` MUST be called BEFORE
   ``pad.SetNumber(saved_pad_number)``, otherwise KiCad ignores the pad number
   while ``CanHaveNumber()`` is still ``False``.
4. Layer names are serialized via ``pcbnew.LSET.Name(layer_id)`` and restored via
   ``pcbnew.LSET.NameToLayer(layer_name)`` (unlike ``BOARD.GetStandardLayerName``,
   which returns UI labels such as ``"F.Silkscreen"`` that ``NameToLayer`` rejects).
5. KiCad 10 forcibly re-populates all copper layers on ``PAD_ATTRIB_PTH`` pads
   whose layer set is empty during ``LoadBoard`` and Gerber export. Disabled PTH
   pads are therefore temporarily switched to ``PAD_ATTRIB_NPTH`` while their
   layers are empty—preserving drill geometry, offset, primitives, and custom
   padstacks verbatim and keeping the unplated hole visible/selectable—and
   switched back to ``PAD_ATTRIB_PTH`` before restoring layers and pad number.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Iterable, Optional

import pcbnew

# Board property key used inside `.kicad_pcb` to store reversible disabled pad state.
STATE_PROPERTY_KEY = "disable_pad.disabled_pads.v1"
STATE_SCHEMA_VERSION = 1

# Safety cap for numeric range expansion (e.g., "1-1000") so typos cannot allocate huge lists.
MAX_PAD_RANGE_SPAN = 1000

# Regular expressions used by natural sorting and pad-number range parsing.
_NATURAL_TOKEN_RE = re.compile(r"(\d+)")
_SPLIT_SPEC_RE = re.compile(r"[\s,;]+")
_NUMERIC_RANGE_RE = re.compile(r"^(\d+)-(\d+)$")


@dataclass
class DisabledPadRecord:
    """Serializable snapshot of a pad captured immediately before disabling it."""

    pad_uuid: str
    footprint_uuid: str
    footprint_ref: str
    pad_number: str
    footprint_flipped: bool
    fp_rel_pos_nm: tuple[int, int]
    pad_attribute: int
    original_layers: list[str]
    original_layers_hex: str
    removed_layers: list[str]
    net_name: str
    pin_function: str
    pin_type: str

    def to_dict(self) -> dict[str, object]:
        """Convert this record into a JSON-serializable dictionary."""
        return {
            "pad_uuid": self.pad_uuid,
            "footprint_uuid": self.footprint_uuid,
            "footprint_ref": self.footprint_ref,
            "pad_number": self.pad_number,
            "footprint_flipped": bool(self.footprint_flipped),
            "fp_rel_pos_nm": [int(self.fp_rel_pos_nm[0]), int(self.fp_rel_pos_nm[1])],
            "pad_attribute": int(self.pad_attribute),
            "original_layers": list(self.original_layers),
            "original_layers_hex": self.original_layers_hex,
            "removed_layers": list(self.removed_layers),
            "net_name": self.net_name,
            "pin_function": self.pin_function,
            "pin_type": self.pin_type,
        }

    @classmethod
    def from_dict(cls, raw_data: dict[str, object]) -> "DisabledPadRecord":
        """Reconstruct a record from a parsed JSON dictionary."""
        raw_pos = raw_data.get("fp_rel_pos_nm", [0, 0])
        if isinstance(raw_pos, (list, tuple)) and len(raw_pos) == 2:
            rel_pos_nm = (int(raw_pos[0]), int(raw_pos[1]))
        else:
            rel_pos_nm = (0, 0)

        return cls(
            pad_uuid=str(raw_data.get("pad_uuid", "")),
            footprint_uuid=str(raw_data.get("footprint_uuid", "")),
            footprint_ref=str(raw_data.get("footprint_ref", "")),
            pad_number=str(raw_data.get("pad_number", "")),
            footprint_flipped=bool(raw_data.get("footprint_flipped", False)),
            fp_rel_pos_nm=rel_pos_nm,
            pad_attribute=int(raw_data.get("pad_attribute", pcbnew.PAD_ATTRIB_SMD)),
            original_layers=[str(name) for name in raw_data.get("original_layers", [])],
            original_layers_hex=str(raw_data.get("original_layers_hex", "")),
            removed_layers=[str(name) for name in raw_data.get("removed_layers", [])],
            net_name=str(raw_data.get("net_name", "")),
            pin_function=str(raw_data.get("pin_function", "")),
            pin_type=str(raw_data.get("pin_type", "")),
        )


@dataclass
class ResolvedDisabledPad:
    """Live board pad paired with its metadata (or untracked fallback information)."""

    pad: pcbnew.PAD
    footprint: Optional[pcbnew.FOOTPRINT]
    record: Optional[DisabledPadRecord]
    is_tracked: bool
    footprint_ref: str
    pad_number: str
    net_name: str
    position_mm: tuple[float, float]
    removed_layers_display: str
    footprint_was_flipped: bool


@dataclass
class OperationSummary:
    """Human-readable result summary returned by disable and enable operations."""

    changed_pads: list[str] = field(default_factory=list)
    skipped_pads: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def changed_count(self) -> int:
        """Number of pads actually modified."""
        return len(self.changed_pads)

    @property
    def skipped_count(self) -> int:
        """Number of pads skipped without modification."""
        return len(self.skipped_pads)


def build_removed_layers_mask() -> pcbnew.LSET:
    """Return an ``LSET`` containing every copper, solder-paste, and solder-mask layer."""
    removed_mask = pcbnew.LSET()
    removed_mask.AddLayerSet(pcbnew.LSET.AllCuMask())
    for layer_id in (pcbnew.F_Paste, pcbnew.B_Paste, pcbnew.F_Mask, pcbnew.B_Mask):
        removed_mask.AddLayer(layer_id)
    return removed_mask


def layer_set_to_canonical_names(layer_set: pcbnew.LSET) -> list[str]:
    """Serialize an ``LSET`` to canonical KiCad layer names using ``LSET.Name``."""
    return [str(pcbnew.LSET.Name(layer_id)) for layer_id in layer_set.Seq()]


def canonical_names_to_layer_set(
    layer_names: Iterable[str],
    fallback_hex: str = "",
) -> pcbnew.LSET:
    """Restore an ``LSET`` from canonical layer names, falling back to a hex bitmask.

    ``pcbnew.LSET.ParseHex`` takes exactly one argument (the hex string) in KiCad 10.
    """
    restored_set = pcbnew.LSET()
    for layer_name in layer_names:
        layer_id = pcbnew.LSET.NameToLayer(str(layer_name))
        if layer_id >= 0:
            restored_set.AddLayer(layer_id)

    if not list(restored_set.Seq()) and fallback_hex:
        fallback_set = pcbnew.LSET()
        fallback_set.ParseHex(str(fallback_hex))
        return fallback_set

    return restored_set


def layer_set_to_display_names(board: pcbnew.BOARD, layer_set: pcbnew.LSET) -> list[str]:
    """Format an ``LSET`` into concise, human-readable layer names for dialogs."""
    layer_ids = list(layer_set.Seq())
    if not layer_ids:
        return []

    layer_id_set = set(layer_ids)
    # Determine all copper layers enabled on this board (or fall back to AllCuMask).
    enabled_copper_ids = [
        layer_id
        for layer_id in pcbnew.LSET.AllCuMask().Seq()
        if board.IsLayerEnabled(layer_id)
    ]
    all_copper_ids = set(pcbnew.LSET.AllCuMask().Seq())

    display_names: list[str] = []
    collapse_copper = False
    if len(all_copper_ids.intersection(layer_id_set)) == len(all_copper_ids):
        collapse_copper = True
    elif len(enabled_copper_ids) > 2 and set(enabled_copper_ids).issubset(layer_id_set):
        collapse_copper = True

    if collapse_copper:
        display_names.append("*.Cu")

    for layer_id in layer_ids:
        if collapse_copper and layer_id in all_copper_ids:
            continue
        display_name = str(board.GetLayerName(layer_id)) or str(pcbnew.LSET.Name(layer_id))
        display_names.append(display_name)

    return display_names


def natural_sort_key(text: str) -> list[tuple[int, int | str]]:
    """Build a sort key so labels like ``U1, U2, U10`` and ``A1, A2, A10`` sort naturally."""
    parts = _NATURAL_TOKEN_RE.split(str(text))
    sort_key: list[tuple[int, int | str]] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            sort_key.append((0, int(part)))
        else:
            sort_key.append((1, part.lower()))
    return sort_key


def parse_pad_number_spec(
    spec_text: str,
    known_pad_numbers: Optional[Iterable[str]] = None,
) -> list[str]:
    """Parse a comma/whitespace-separated pad-number specification into unique tokens.

    Examples:
    - ``"1"`` -> ``["1"]``
    - ``"1, 3, 5"`` -> ``["1", "3", "5"]``
    - ``"1-4"`` -> ``["1", "2", "3", "4"]`` (unless ``"1-4"`` is literally in ``known_pad_numbers``)
    - ``"A1, A2 GND"`` -> ``["A1", "A2", "GND"]``
    """
    cleaned_spec = str(spec_text).strip()
    if not cleaned_spec:
        return []

    known_set = {str(pad_number) for pad_number in known_pad_numbers} if known_pad_numbers else set()
    expanded_numbers: list[str] = []
    seen_numbers: set[str] = set()

    def _append_unique(token: str) -> None:
        if token and token not in seen_numbers:
            seen_numbers.add(token)
            expanded_numbers.append(token)

    for raw_token in _SPLIT_SPEC_RE.split(cleaned_spec):
        token = raw_token.strip()
        if not token:
            continue

        # Preserve literal hyphenated pad names (e.g., "1-2") when they actually exist.
        if token in known_set:
            _append_unique(token)
            continue

        range_match = _NUMERIC_RANGE_RE.match(token)
        if range_match:
            start_text, end_text = range_match.group(1), range_match.group(2)
            start_value = int(start_text)
            end_value = int(end_text)
            if start_value <= end_value and (end_value - start_value) <= MAX_PAD_RANGE_SPAN:
                for pad_index in range(start_value, end_value + 1):
                    _append_unique(str(pad_index))
                continue

        _append_unique(token)

    return expanded_numbers


def _read_board_properties(board: pcbnew.BOARD) -> dict[str, str]:
    """Read ``board.GetProperties()`` and normalize ``wxString`` keys/values to ``str``."""
    raw_properties = board.GetProperties()
    return {str(key): str(value) for key, value in raw_properties.items()}


def _write_board_properties(board: pcbnew.BOARD, properties: dict[str, str]) -> None:
    """Replace board properties from a plain Python ``dict[str, str]``."""
    property_map = pcbnew.MAP_STRING_STRING()
    for key, value in properties.items():
        property_map[str(key)] = str(value)
    board.SetProperties(property_map)


def load_state_records(board: pcbnew.BOARD) -> dict[str, DisabledPadRecord]:
    """Load persisted disabled-pad records from the board's property dictionary."""
    properties = _read_board_properties(board)
    raw_payload = properties.get(STATE_PROPERTY_KEY)
    if not raw_payload:
        return {}

    try:
        parsed_payload = json.loads(raw_payload)
    except json.JSONDecodeError:
        return {}

    if not isinstance(parsed_payload, dict):
        return {}

    raw_records = parsed_payload.get("pads", {})
    if not isinstance(raw_records, dict):
        return {}

    records: dict[str, DisabledPadRecord] = {}
    for record_key, raw_record in raw_records.items():
        if not isinstance(raw_record, dict):
            continue
        record = DisabledPadRecord.from_dict(raw_record)
        effective_uuid = record.pad_uuid or str(record_key)
        record.pad_uuid = effective_uuid
        records[effective_uuid] = record

    return records


def save_state_records(
    board: pcbnew.BOARD,
    records: dict[str, DisabledPadRecord],
) -> None:
    """Persist disabled-pad records inside ``.kicad_pcb`` board properties.

    Preserves every unrelated board property. Deletes ``STATE_PROPERTY_KEY`` when
    ``records`` is empty so clean boards carry no plugin metadata.
    """
    properties = _read_board_properties(board)
    if not records:
        if STATE_PROPERTY_KEY in properties:
            del properties[STATE_PROPERTY_KEY]
            _write_board_properties(board, properties)
        return

    payload = {
        "schema_version": STATE_SCHEMA_VERSION,
        "pads": {
            pad_uuid: record.to_dict()
            for pad_uuid, record in sorted(records.items(), key=lambda entry: entry[0])
        },
    }
    properties[STATE_PROPERTY_KEY] = json.dumps(payload, separators=(",", ":"))
    _write_board_properties(board, properties)


def pad_has_removable_layers(pad: pcbnew.PAD) -> bool:
    """Return ``True`` if ``pad`` currently occupies any copper, paste, or mask layer."""
    removed_mask = build_removed_layers_mask()
    current_layers = pad.GetLayerSet()
    for layer_id in removed_mask.Seq():
        if current_layers.Contains(layer_id):
            return True
    return False


def _format_pad_label(footprint_ref: str, pad_number: str, pad: Optional[pcbnew.PAD] = None) -> str:
    """Build a friendly human-readable pad identifier such as ``U1 pad 3``."""
    display_ref = footprint_ref or "<no footprint>"
    if pad_number:
        return f"{display_ref} pad {pad_number}"
    if pad is not None:
        pos = pad.GetPosition()
        return f"{display_ref} pad @ ({pcbnew.ToMM(pos.x):.2f}, {pcbnew.ToMM(pos.y):.2f} mm)"
    return f"{display_ref} pad <unnamed>"


def _get_parent_footprint(pad: pcbnew.PAD) -> Optional[pcbnew.FOOTPRINT]:
    """Safely retrieve the parent ``FOOTPRINT`` of a pad, or ``None`` if unavailable."""
    parent_fp = pad.GetParentFootprint()
    if parent_fp is not None:
        return parent_fp
    parent_item = pad.GetParent()
    if parent_item is None:
        return None
    try:
        return pcbnew.Cast_to_FOOTPRINT(parent_item)
    except Exception:
        return None


def _index_board_pads(
    board: pcbnew.BOARD,
) -> tuple[
    dict[str, tuple[pcbnew.PAD, pcbnew.FOOTPRINT]],
    dict[str, pcbnew.FOOTPRINT],
    dict[str, list[pcbnew.FOOTPRINT]],
]:
    """Index all live pads by UUID, footprints by UUID, and footprints by reference."""
    pads_by_uuid: dict[str, tuple[pcbnew.PAD, pcbnew.FOOTPRINT]] = {}
    footprints_by_uuid: dict[str, pcbnew.FOOTPRINT] = {}
    footprints_by_ref: dict[str, list[pcbnew.FOOTPRINT]] = {}

    for footprint in board.GetFootprints():
        fp_uuid = str(footprint.m_Uuid.AsString())
        fp_ref = str(footprint.GetReference())
        footprints_by_uuid[fp_uuid] = footprint
        footprints_by_ref.setdefault(fp_ref, []).append(footprint)
        for pad in footprint.Pads():
            pad_uuid = str(pad.m_Uuid.AsString())
            pads_by_uuid[pad_uuid] = (pad, footprint)

    return pads_by_uuid, footprints_by_uuid, footprints_by_ref


def _pad_relative_position_nm(pad: pcbnew.PAD) -> tuple[int, int]:
    """Return a pad's footprint-relative position in nanometers as an ``(x, y)`` tuple."""
    rel_pos = pad.GetFPRelativePosition()
    return (int(rel_pos.x), int(rel_pos.y))


def _pad_position_mm(pad: pcbnew.PAD) -> tuple[float, float]:
    """Return a pad's absolute board position in millimeters as an ``(x, y)`` tuple."""
    abs_pos = pad.GetPosition()
    return (float(pcbnew.ToMM(abs_pos.x)), float(pcbnew.ToMM(abs_pos.y)))


def _make_resolved_pad(
    board: pcbnew.BOARD,
    pad: pcbnew.PAD,
    footprint: Optional[pcbnew.FOOTPRINT],
    record: Optional[DisabledPadRecord],
) -> ResolvedDisabledPad:
    """Build a ``ResolvedDisabledPad`` view object for UI display and filtering."""
    fp_ref = str(footprint.GetReference()) if footprint is not None else (
        record.footprint_ref if record is not None else ""
    )
    live_pad_number = str(pad.GetNumber())
    pad_number = record.pad_number if (record is not None and record.pad_number) else live_pad_number
    live_net_name = str(pad.GetNetname())
    net_name = live_net_name or (record.net_name if record is not None else "")

    if record is not None:
        removed_lset = canonical_names_to_layer_set(record.removed_layers)
        removed_display_list = layer_set_to_display_names(board, removed_lset)
        removed_layers_display = ", ".join(removed_display_list) if removed_display_list else (
            ", ".join(record.removed_layers)
        )
        footprint_was_flipped = bool(
            footprint is not None and footprint.IsFlipped() != record.footprint_flipped
        )
        is_tracked = True
    else:
        removed_layers_display = "Unknown (untracked)"
        footprint_was_flipped = False
        is_tracked = False

    return ResolvedDisabledPad(
        pad=pad,
        footprint=footprint,
        record=record,
        is_tracked=is_tracked,
        footprint_ref=fp_ref,
        pad_number=pad_number,
        net_name=net_name,
        position_mm=_pad_position_mm(pad),
        removed_layers_display=removed_layers_display,
        footprint_was_flipped=footprint_was_flipped,
    )


def _sort_resolved_pads(resolved_pads: list[ResolvedDisabledPad]) -> list[ResolvedDisabledPad]:
    """Sort resolved disabled pads naturally by footprint ref, pad number, then position."""
    return sorted(
        resolved_pads,
        key=lambda entry: (
            natural_sort_key(entry.footprint_ref),
            natural_sort_key(entry.pad_number),
            entry.position_mm[0],
            entry.position_mm[1],
        ),
    )


def reconcile_disabled_pads(
    board: pcbnew.BOARD,
    persist_cleanup: bool = False,
) -> tuple[list[ResolvedDisabledPad], dict[str, DisabledPadRecord], bool]:
    """Match stored disabled-pad records against live pads and prune stale entries.

    Returns ``(resolved_pads, active_records, did_change)``.

    A record is re-keyed conservatively if its pad UUID changed (for example after a
    footprint replacement) and there is a single unambiguous empty-layer pad on the
    same footprint with the exact same relative position and pad attribute.
    Records whose pads were deleted or already have copper/paste/mask layers restored
    are pruned from ``active_records``.
    """
    stored_records = load_state_records(board)
    if not stored_records:
        return [], {}, False

    pads_by_uuid, footprints_by_uuid, footprints_by_ref = _index_board_pads(board)
    active_records: dict[str, DisabledPadRecord] = {}
    resolved_pads: list[ResolvedDisabledPad] = []
    did_change = False

    # First reserve every UUID matched directly so fallback matching never steals one.
    directly_matched_uuids: set[str] = {
        pad_uuid for pad_uuid in stored_records if pad_uuid in pads_by_uuid
    }
    claimed_uuids: set[str] = set()

    for original_uuid, record in stored_records.items():
        live_match = pads_by_uuid.get(original_uuid)
        matched_uuid = original_uuid

        if live_match is None:
            # Conservative fallback: locate an unambiguous pad on the same footprint
            # whose relative coordinates and pad attribute match and which is disabled.
            target_footprint = footprints_by_uuid.get(record.footprint_uuid)
            if target_footprint is None:
                same_ref_footprints = footprints_by_ref.get(record.footprint_ref, [])
                if len(same_ref_footprints) == 1:
                    target_footprint = same_ref_footprints[0]

            if target_footprint is not None:
                candidates: list[tuple[str, pcbnew.PAD, pcbnew.FOOTPRINT]] = []
                for candidate_pad in target_footprint.Pads():
                    candidate_uuid = str(candidate_pad.m_Uuid.AsString())
                    if candidate_uuid in directly_matched_uuids or candidate_uuid in claimed_uuids:
                        continue
                    expected_disabled_attr = (
                        pcbnew.PAD_ATTRIB_NPTH
                        if record.pad_attribute == pcbnew.PAD_ATTRIB_PTH
                        else record.pad_attribute
                    )
                    if candidate_pad.GetAttribute() not in {
                        record.pad_attribute,
                        expected_disabled_attr,
                    }:
                        continue
                    if pad_has_removable_layers(candidate_pad):
                        continue
                    if _pad_relative_position_nm(candidate_pad) != record.fp_rel_pos_nm:
                        continue
                    candidates.append((candidate_uuid, candidate_pad, target_footprint))

                if len(candidates) == 1:
                    matched_uuid, matched_pad, matched_fp = candidates[0]
                    live_match = (matched_pad, matched_fp)
                    record.pad_uuid = matched_uuid
                    record.footprint_uuid = str(matched_fp.m_Uuid.AsString())
                    did_change = True

        if live_match is None:
            # Pad or footprint no longer exists on the board; prune stale metadata.
            did_change = True
            continue

        live_pad, live_footprint = live_match
        if pad_has_removable_layers(live_pad):
            # User manually restored layers, updated footprint from library, or undid.
            did_change = True
            continue

        live_fp_ref = str(live_footprint.GetReference())
        live_fp_uuid = str(live_footprint.m_Uuid.AsString())
        if record.footprint_ref != live_fp_ref or record.footprint_uuid != live_fp_uuid:
            record.footprint_ref = live_fp_ref
            record.footprint_uuid = live_fp_uuid
            did_change = True

        claimed_uuids.add(matched_uuid)
        active_records[matched_uuid] = record
        resolved_pads.append(_make_resolved_pad(board, live_pad, live_footprint, record))

    if did_change and persist_cleanup:
        save_state_records(board, active_records)

    return _sort_resolved_pads(resolved_pads), active_records, did_change


def find_untracked_disabled_pads(
    board: pcbnew.BOARD,
    tracked_uuids: set[str],
) -> list[ResolvedDisabledPad]:
    """Find non-NPTH pads with no copper/paste/mask layers that lack plugin metadata.

    Mechanical ``PAD_ATTRIB_NPTH`` mounting holes are intentionally ignored because
    they normally have no copper, paste, or solder-mask layers.
    """
    untracked_pads: list[ResolvedDisabledPad] = []
    for footprint in board.GetFootprints():
        for pad in footprint.Pads():
            pad_uuid = str(pad.m_Uuid.AsString())
            if pad_uuid in tracked_uuids:
                continue
            if pad.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH:
                continue
            if pad_has_removable_layers(pad):
                continue
            untracked_pads.append(_make_resolved_pad(board, pad, footprint, None))

    return _sort_resolved_pads(untracked_pads)


def infer_default_layers_for_untracked_pad(
    pad: pcbnew.PAD,
    footprint: Optional[pcbnew.FOOTPRINT],
) -> pcbnew.LSET:
    """Infer sensible default layers when recovering a pad without stored metadata."""
    pad_attribute = pad.GetAttribute()
    if pad_attribute == pcbnew.PAD_ATTRIB_PTH:
        return pcbnew.LSET(pad.PTHMask())

    if pad_attribute == pcbnew.PAD_ATTRIB_CONN:
        default_layers = pcbnew.LSET(pad.ConnSMDMask())
    else:
        default_layers = pcbnew.LSET(pad.SMDMask())

    if footprint is not None and footprint.IsFlipped():
        default_layers.FlipStandardLayers()
    return default_layers


def disable_pads(
    board: pcbnew.BOARD,
    pads: Iterable[pcbnew.PAD],
) -> OperationSummary:
    """Remove all copper, paste, and mask layers from ``pads`` and record their state."""
    _, active_records, did_change = reconcile_disabled_pads(board, persist_cleanup=False)
    removed_layers_mask = build_removed_layers_mask()
    summary = OperationSummary()
    seen_uuids: set[str] = set()
    modified_any = False

    for pad in pads:
        pad_uuid = str(pad.m_Uuid.AsString())
        if pad_uuid in seen_uuids:
            continue
        seen_uuids.add(pad_uuid)

        footprint = _get_parent_footprint(pad)
        footprint_ref = str(footprint.GetReference()) if footprint is not None else ""
        footprint_uuid = str(footprint.m_Uuid.AsString()) if footprint is not None else ""
        pad_number = str(pad.GetNumber())
        pad_label = _format_pad_label(footprint_ref, pad_number, pad)

        # Check tracked disabled state before checking for PAD_ATTRIB_NPTH because
        # disabled PTH pads are temporarily converted to PAD_ATTRIB_NPTH so KiCad 10
        # does not refill their copper layers on reload.
        if pad_uuid in active_records and not pad_has_removable_layers(pad):
            existing_record = active_records[pad_uuid]
            existing_label = _format_pad_label(
                footprint_ref or existing_record.footprint_ref,
                existing_record.pad_number or pad_number,
                pad,
            )
            summary.skipped_pads.append(f"{existing_label} (already disabled)")
            continue

        # Skip mechanical NPTH mounting holes rather than stripping their pad definition.
        original_attribute = int(pad.GetAttribute())
        if original_attribute == pcbnew.PAD_ATTRIB_NPTH:
            summary.skipped_pads.append(f"{pad_label} (NPTH mounting hole)")
            continue

        original_layer_set = pcbnew.LSET(pad.GetLayerSet())
        disabled_layer_set = pcbnew.LSET(original_layer_set)
        disabled_layer_set.RemoveLayerSet(removed_layers_mask)

        removed_layer_set = pcbnew.LSET(original_layer_set)
        removed_layer_set.RemoveLayerSet(disabled_layer_set)

        if not list(removed_layer_set.Seq()):
            # Already has no copper/paste/mask layers; never overwrite an existing snapshot.
            summary.skipped_pads.append(f"{pad_label} (already disabled)")
            continue

        record = DisabledPadRecord(
            pad_uuid=pad_uuid,
            footprint_uuid=footprint_uuid,
            footprint_ref=footprint_ref,
            pad_number=pad_number,
            footprint_flipped=bool(footprint.IsFlipped()) if footprint is not None else False,
            fp_rel_pos_nm=_pad_relative_position_nm(pad),
            pad_attribute=original_attribute,
            original_layers=layer_set_to_canonical_names(original_layer_set),
            original_layers_hex=str(original_layer_set.FmtHex()),
            removed_layers=layer_set_to_canonical_names(removed_layer_set),
            net_name=str(pad.GetNetname()),
            pin_function=str(pad.GetPinFunction()),
            pin_type=str(pad.GetPinType()),
        )

        # KiCad 10 forcibly re-populates all copper layers on PAD_ATTRIB_PTH pads
        # with empty layer sets during LoadBoard and Gerber export. Temporarily
        # switching a disabled PTH pad to PAD_ATTRIB_NPTH keeps its layers empty
        # and its drill/padstack/offset intact while leaving the unplated hole
        # visible and selectable on canvas until Enable Pad restores PAD_ATTRIB_PTH.
        if original_attribute == pcbnew.PAD_ATTRIB_PTH:
            pad.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
        # Apply layer stripping while leaving drill, shape, primitives, padstack, and net intact.
        pad.SetLayerSet(disabled_layer_set)
        if not list(pad.ViewGetLayers()):
            # Avoid leaving an invisible pad selected with a stale ghost selection highlight.
            pad.ClearSelected()
        pad.SetModified()

        active_records[pad_uuid] = record
        summary.changed_pads.append(pad_label)
        modified_any = True

    if modified_any or did_change:
        save_state_records(board, active_records)

    if modified_any:
        board.SetModified()
        board.BuildConnectivity()

    return summary


def enable_pads(
    board: pcbnew.BOARD,
    target_pads: Iterable[pcbnew.PAD],
    allow_untracked: bool = True,
) -> OperationSummary:
    """Restore previously disabled pads back to their original copper, paste, and mask layers."""
    _, active_records, did_change = reconcile_disabled_pads(board, persist_cleanup=False)
    summary = OperationSummary()
    seen_uuids: set[str] = set()
    modified_any = False

    for pad in target_pads:
        pad_uuid = str(pad.m_Uuid.AsString())
        if pad_uuid in seen_uuids:
            continue
        seen_uuids.add(pad_uuid)

        footprint = _get_parent_footprint(pad)
        footprint_ref = str(footprint.GetReference()) if footprint is not None else ""
        record = active_records.get(pad_uuid)

        if record is not None:
            pad_label = _format_pad_label(
                footprint_ref or record.footprint_ref,
                record.pad_number or str(pad.GetNumber()),
                pad,
            )
            restored_layer_set = canonical_names_to_layer_set(
                record.original_layers,
                fallback_hex=record.original_layers_hex,
            )

            if not list(restored_layer_set.Seq()):
                summary.warnings.append(
                    f"{pad_label}: stored layer list was empty; inferred default layers instead."
                )
                restored_layer_set = infer_default_layers_for_untracked_pad(pad, footprint)
            elif footprint is not None and footprint.IsFlipped() != record.footprint_flipped:
                # Mirror standard front/back layers if the footprint changed sides while disabled.
                restored_layer_set.FlipStandardLayers()

            # Critical KiCad 10 ordering: restore the original pad attribute (e.g.,
            # PAD_ATTRIB_NPTH -> PAD_ATTRIB_PTH) and layers FIRST so CanHaveNumber()
            # becomes True before restoring the pad number string.
            if int(pad.GetAttribute()) != record.pad_attribute:
                pad.SetAttribute(record.pad_attribute)
            pad.SetLayerSet(restored_layer_set)

            if record.pad_number and not str(pad.GetNumber()):
                pad.SetNumber(record.pad_number)
            if record.pin_function and not str(pad.GetPinFunction()):
                pad.SetPinFunction(record.pin_function)
            if record.pin_type and not str(pad.GetPinType()):
                pad.SetPinType(record.pin_type)
            if record.net_name and pad.GetNetCode() == 0:
                net_info = board.FindNet(record.net_name)
                if net_info is not None:
                    pad.SetNet(net_info)
                else:
                    summary.warnings.append(
                        f"{pad_label}: saved net '{record.net_name}' no longer exists on board."
                    )

            del active_records[pad_uuid]
            pad.SetModified()
            summary.changed_pads.append(pad_label)
            modified_any = True
        elif (
            allow_untracked
            and pad.GetAttribute() != pcbnew.PAD_ATTRIB_NPTH
            and not pad_has_removable_layers(pad)
        ):
            pad_label = _format_pad_label(footprint_ref, str(pad.GetNumber()), pad)
            restored_layer_set = infer_default_layers_for_untracked_pad(pad, footprint)
            pad.SetLayerSet(restored_layer_set)
            pad.SetModified()
            summary.changed_pads.append(f"{pad_label} (inferred defaults)")
            summary.warnings.append(
                f"{pad_label}: had no saved metadata, so default pad layers were restored."
            )
            modified_any = True
        else:
            pad_label = _format_pad_label(footprint_ref, str(pad.GetNumber()), pad)
            summary.skipped_pads.append(f"{pad_label} (not disabled)")

    if modified_any or did_change:
        save_state_records(board, active_records)

    if modified_any:
        board.SetModified()
        board.BuildConnectivity()

    return summary


def filter_resolved_pads(
    resolved_pads: list[ResolvedDisabledPad],
    pad_number_spec: str = "",
    footprint_refs: Optional[Iterable[str]] = None,
) -> list[ResolvedDisabledPad]:
    """Filter ``resolved_pads`` by optional footprint references and pad-number spec.

    Exact pad-number matches take precedence per token; if a token has no exact
    match in the candidate pool, case-insensitive matching is used as a fallback.
    """
    allowed_refs = {str(ref) for ref in footprint_refs} if footprint_refs is not None else None
    pool = [
        entry
        for entry in resolved_pads
        if allowed_refs is None or entry.footprint_ref in allowed_refs
    ]

    cleaned_spec = str(pad_number_spec).strip()
    if not cleaned_spec:
        return pool

    known_numbers = {entry.pad_number for entry in pool if entry.pad_number}
    requested_tokens = parse_pad_number_spec(cleaned_spec, known_pad_numbers=known_numbers)
    if not requested_tokens:
        return []

    exact_matched_uuids: set[str] = set()
    matched_pads: list[ResolvedDisabledPad] = []

    for token in requested_tokens:
        exact_matches = [entry for entry in pool if entry.pad_number == token]
        if exact_matches:
            selected_matches = exact_matches
        else:
            token_lower = token.lower()
            selected_matches = [entry for entry in pool if entry.pad_number.lower() == token_lower]

        for entry in selected_matches:
            entry_uuid = str(entry.pad.m_Uuid.AsString())
            if entry_uuid not in exact_matched_uuids:
                exact_matched_uuids.add(entry_uuid)
                matched_pads.append(entry)

    return _sort_resolved_pads(matched_pads)


def enable_pads_by_number(
    board: pcbnew.BOARD,
    pad_number_spec: str,
    footprint_refs: Optional[Iterable[str]] = None,
    include_untracked: bool = False,
) -> OperationSummary:
    """Re-enable disabled pads selected by pad number (or range) and optional footprints."""
    tracked_pads, _, _ = reconcile_disabled_pads(board, persist_cleanup=True)
    candidates = list(tracked_pads)
    if include_untracked:
        tracked_uuids = {str(entry.pad.m_Uuid.AsString()) for entry in tracked_pads}
        candidates.extend(find_untracked_disabled_pads(board, tracked_uuids))

    matched_entries = filter_resolved_pads(
        candidates,
        pad_number_spec=pad_number_spec,
        footprint_refs=footprint_refs,
    )
    if not matched_entries:
        summary = OperationSummary()
        summary.warnings.append(
            f"No disabled pads matched '{pad_number_spec.strip()}'"
            + (f" on {', '.join(footprint_refs)}." if footprint_refs else ".")
        )
        return summary

    return enable_pads(
        board,
        [entry.pad for entry in matched_entries],
        allow_untracked=include_untracked,
    )


def get_selected_pads_and_footprints(
    board: pcbnew.BOARD,
) -> tuple[list[pcbnew.PAD], list[pcbnew.FOOTPRINT]]:
    """Collect currently selected pads and footprints, deduplicated by UUID.

    Uses ``pcbnew.GetCurrentSelection()`` inside KiCad's GUI and falls back to
    scanning ``IsSelected()`` flags on ``board`` when ``GetCurrentSelection()``
    returns empty (such as in headless tests or programmatic selections).
    """
    selected_pads: list[pcbnew.PAD] = []
    selected_footprints: list[pcbnew.FOOTPRINT] = []
    seen_pad_uuids: set[str] = set()
    seen_fp_uuids: set[str] = set()

    raw_selection = []
    try:
        raw_selection = list(pcbnew.GetCurrentSelection())
    except Exception:
        raw_selection = []

    for item in raw_selection:
        item_class = str(item.GetClass())
        if item_class == "PAD":
            pad = pcbnew.Cast_to_PAD(item)
            pad_uuid = str(pad.m_Uuid.AsString())
            if pad_uuid not in seen_pad_uuids:
                seen_pad_uuids.add(pad_uuid)
                selected_pads.append(pad)
        elif item_class == "FOOTPRINT":
            footprint = pcbnew.Cast_to_FOOTPRINT(item)
            fp_uuid = str(footprint.m_Uuid.AsString())
            if fp_uuid not in seen_fp_uuids:
                seen_fp_uuids.add(fp_uuid)
                selected_footprints.append(footprint)

    if not selected_pads and not selected_footprints:
        for footprint in board.GetFootprints():
            if footprint.IsSelected():
                fp_uuid = str(footprint.m_Uuid.AsString())
                if fp_uuid not in seen_fp_uuids:
                    seen_fp_uuids.add(fp_uuid)
                    selected_footprints.append(footprint)
            for pad in footprint.Pads():
                if pad.IsSelected():
                    pad_uuid = str(pad.m_Uuid.AsString())
                    if pad_uuid not in seen_pad_uuids:
                        seen_pad_uuids.add(pad_uuid)
                        selected_pads.append(pad)

    return selected_pads, selected_footprints
