"""Headless IPC API core logic for disabling and re-enabling KiCad PCB pads.

This module uses KiCad's official ``kicad-python`` (``kipy``) IPC API and has
ZERO ``pcbnew`` (SWIG) or GUI imports, so it works on KiCad 10.0.7+ and KiCad 11+
and can be tested headlessly against ``kicad-cli api-server``.

Verified KiCad 10/11 IPC behaviors handled by this module:
1. **Mutate pads through their parent ``FootprintInstance``**: Calling
   ``board.update_items([pad])`` silently drops changes to footprint pads in
   KiCad 11.0.0-rc1's ``api-server`` (even though the RPC echoes the edited
   proto). Editing pads inside ``footprint.definition.pads`` and passing the
   parent ``FootprintInstance`` objects to ``board.update_items(...)`` persists
   reliably across reloads and Gerber exports.
2. **Pad numbers are cleared on reload when copper layers are absent**: Saving
   and reloading a pad without copper layers clears ``pad.number`` to ``""`` in
   both KiCad 10 and KiCad 11. Pad UUIDs, geometry, custom primitives, drill
   settings, and custom padstacks remain intact.
3. **PTH pads are refilled on reload unless switched to ``PT_NPTH``**: KiCad 10
   and KiCad 11.0.0-rc1 forcibly re-populate all copper layers on ``PT_PTH``
   pads with empty layer lists during load/Gerber export. Disabling a ``PT_PTH``
   pad temporarily switches it to ``PT_NPTH`` while leaving its drill, shape,
   size, and ``PST_CUSTOM`` padstack intact (and keeping the unplated hole
   visible and selectable on canvas). Enabling switches it back to ``PT_PTH``
   alongside its restored layers, pad number, net, and symbol pin metadata.
4. **State persistence via board embedded files**: Because the IPC API does
   not expose arbitrary ``(property ...)`` pairs on ``BOARD``, reversible state
   is stored as a compact JSON file named ``disable_pad_state.json`` inside the
   board's embedded files (``board.get_embedded_files()`` /
   ``board.set_embedded_files()``), encoded with ``EmbeddedFile.from_bytes``
   (base64-encoded zstd). When no disabled pads remain, that file is removed
   while leaving all unrelated embedded files untouched. Boards created by the
   earlier SWIG version storing ``(property "disable_pad.disabled_pads.v1" ...)``
   are detected and read transparently as a legacy fallback.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import json
import math
import re
from typing import Iterable, Optional

from kipy.board import Board
from kipy.board_types import (
    FootprintInstance,
    Net,
    Pad,
    PadType,
    SolderMaskMode,
    SolderPasteMode,
)
from kipy.common_types import EmbeddedFile, EmbeddedFileType
from kipy.proto.board.board_types_pb2 import BoardLayer
from kipy.proto.common.types import base_types_pb2
from kipy.util.board_layer import (
    COPPER_LAYERS,
    canonical_name,
    layer_from_canonical_name,
)
import zstandard

# Embedded file name stored inside `.kicad_pcb` for reversible disabled-pad state.
STATE_EMBEDDED_FILENAME = "disable_pad_state.json"
STATE_SCHEMA_VERSION = 1

# Legacy SWIG board property name supported for seamless read-only migration.
LEGACY_SWIG_PROPERTY_KEY = "disable_pad.disabled_pads.v1"

# Safety cap for numeric range expansion (e.g. "1-1000").
MAX_PAD_RANGE_SPAN = 1000

# Rounding tolerance (nanometers) for matching footprint-relative pad coordinates
# after rotation/translation trig operations.
REL_POS_MATCH_TOLERANCE_NM = 100

# Every layer stripped when a pad is disabled: all copper, paste, and mask layers.
REMOVED_LAYERS: frozenset[BoardLayer.ValueType] = frozenset(COPPER_LAYERS) | frozenset(
    (
        BoardLayer.BL_F_Paste,
        BoardLayer.BL_B_Paste,
        BoardLayer.BL_F_Mask,
        BoardLayer.BL_B_Mask,
    )
)

# Symmetric front/back swap table used when a footprint is flipped while disabled.
FRONT_BACK_LAYER_SWAP: dict[BoardLayer.ValueType, BoardLayer.ValueType] = {
    BoardLayer.BL_F_Cu: BoardLayer.BL_B_Cu,
    BoardLayer.BL_B_Cu: BoardLayer.BL_F_Cu,
    BoardLayer.BL_F_Mask: BoardLayer.BL_B_Mask,
    BoardLayer.BL_B_Mask: BoardLayer.BL_F_Mask,
    BoardLayer.BL_F_Paste: BoardLayer.BL_B_Paste,
    BoardLayer.BL_B_Paste: BoardLayer.BL_F_Paste,
    BoardLayer.BL_F_SilkS: BoardLayer.BL_B_SilkS,
    BoardLayer.BL_B_SilkS: BoardLayer.BL_F_SilkS,
    BoardLayer.BL_F_Adhes: BoardLayer.BL_B_Adhes,
    BoardLayer.BL_B_Adhes: BoardLayer.BL_F_Adhes,
    BoardLayer.BL_F_CrtYd: BoardLayer.BL_B_CrtYd,
    BoardLayer.BL_B_CrtYd: BoardLayer.BL_F_CrtYd,
    BoardLayer.BL_F_Fab: BoardLayer.BL_B_Fab,
    BoardLayer.BL_B_Fab: BoardLayer.BL_F_Fab,
}

# Legacy SWIG PAD_ATTRIB_* integer values -> IPC PadType enum names.
_LEGACY_PAD_ATTR_TO_TYPE: dict[int, str] = {
    0: "PT_PTH",
    1: "PT_SMD",
    2: "PT_EDGE_CONNECTOR",
    3: "PT_NPTH",
}

# Legacy KiCad string pin types -> IPC ElectricalPinType enum names.
_LEGACY_PIN_TYPE_TO_ENUM: dict[str, str] = {
    "input": "EPT_INPUT",
    "output": "EPT_OUTPUT",
    "bidirectional": "EPT_BIDIRECTIONAL",
    "tri_state": "EPT_TRISTATE",
    "tristate": "EPT_TRISTATE",
    "passive": "EPT_PASSIVE",
    "free": "EPT_FREE",
    "unspecified": "EPT_UNSPECIFIED",
    "power_in": "EPT_POWER_IN",
    "power_out": "EPT_POWER_OUT",
    "open_collector": "EPT_OPEN_COLLECTOR",
    "open_emitter": "EPT_OPEN_EMITTER",
    "unconnected": "EPT_UNCONNECTED",
    "no_connect": "EPT_UNCONNECTED",
}

_NATURAL_TOKEN_RE = re.compile(r"(\d+)")
_SPLIT_SPEC_RE = re.compile(r"[\s,;]+")
_NUMERIC_RANGE_RE = re.compile(r"^(\d+)-(\d+)$")
_LEGACY_PROPERTY_PREFIX_RE = re.compile(
    r'\(\s*property\s+"' + re.escape(LEGACY_SWIG_PROPERTY_KEY) + r'"\s+"',
)


@dataclass
class DisabledPadRecord:
    """Serializable snapshot of a pad captured immediately before disabling it."""

    pad_uuid: str
    footprint_uuid: str
    footprint_ref: str
    pad_number: str
    footprint_flipped: bool
    fp_rel_pos_nm: tuple[int, int]
    pad_type: str
    original_layers: list[str]
    removed_layers: list[str]
    front_mask_mode: str = "SMM_UNKNOWN"
    front_paste_mode: str = "SPM_UNKNOWN"
    back_mask_mode: str = "SMM_UNKNOWN"
    back_paste_mode: str = "SPM_UNKNOWN"
    net_name: str = ""
    pin_name: str = ""
    pin_type: str = "EPT_UNKNOWN"
    pin_no_connect: bool = False

    def to_dict(self) -> dict[str, object]:
        """Convert this record into a JSON-serializable dictionary."""
        return {
            "pad_uuid": self.pad_uuid,
            "footprint_uuid": self.footprint_uuid,
            "footprint_ref": self.footprint_ref,
            "pad_number": self.pad_number,
            "footprint_flipped": bool(self.footprint_flipped),
            "fp_rel_pos_nm": [int(self.fp_rel_pos_nm[0]), int(self.fp_rel_pos_nm[1])],
            "pad_type": self.pad_type,
            "original_layers": list(self.original_layers),
            "removed_layers": list(self.removed_layers),
            "front_mask_mode": self.front_mask_mode,
            "front_paste_mode": self.front_paste_mode,
            "back_mask_mode": self.back_mask_mode,
            "back_paste_mode": self.back_paste_mode,
            "net_name": self.net_name,
            "pin_name": self.pin_name,
            "pin_type": self.pin_type,
            "pin_no_connect": bool(self.pin_no_connect),
        }

    @classmethod
    def from_dict(cls, raw_data: dict[str, object]) -> "DisabledPadRecord":
        """Reconstruct a record from either IPC v1 JSON or legacy SWIG v1 JSON."""
        raw_pos = raw_data.get("fp_rel_pos_nm", [0, 0])
        if isinstance(raw_pos, (list, tuple)) and len(raw_pos) == 2:
            rel_pos_nm = (int(raw_pos[0]), int(raw_pos[1]))
        else:
            rel_pos_nm = (0, 0)

        # Support both IPC string pad_type and legacy SWIG integer pad_attribute.
        if "pad_type" in raw_data:
            pad_type_name = str(raw_data.get("pad_type", "PT_SMD"))
        else:
            legacy_attr = int(raw_data.get("pad_attribute", 1))
            pad_type_name = _LEGACY_PAD_ATTR_TO_TYPE.get(legacy_attr, "PT_SMD")

        # Support both IPC symbol_pin fields and legacy SWIG pin_function/pin_type.
        pin_name = str(raw_data.get("pin_name", raw_data.get("pin_function", "")))
        raw_pin_type = raw_data.get("pin_type", "EPT_UNKNOWN")
        if isinstance(raw_pin_type, int):
            pin_type_name = _electrical_pin_type_to_name(raw_pin_type)
        else:
            pin_type_text = str(raw_pin_type)
            if pin_type_text.startswith("EPT_"):
                pin_type_name = pin_type_text
            else:
                pin_type_name = _LEGACY_PIN_TYPE_TO_ENUM.get(pin_type_text.lower(), "EPT_UNKNOWN")

        return cls(
            pad_uuid=str(raw_data.get("pad_uuid", "")),
            footprint_uuid=str(raw_data.get("footprint_uuid", "")),
            footprint_ref=str(raw_data.get("footprint_ref", "")),
            pad_number=str(raw_data.get("pad_number", "")),
            footprint_flipped=bool(raw_data.get("footprint_flipped", False)),
            fp_rel_pos_nm=rel_pos_nm,
            pad_type=pad_type_name,
            original_layers=[str(name) for name in raw_data.get("original_layers", [])],
            removed_layers=[str(name) for name in raw_data.get("removed_layers", [])],
            front_mask_mode=str(raw_data.get("front_mask_mode", "SMM_UNKNOWN")),
            front_paste_mode=str(raw_data.get("front_paste_mode", "SPM_UNKNOWN")),
            back_mask_mode=str(raw_data.get("back_mask_mode", "SMM_UNKNOWN")),
            back_paste_mode=str(raw_data.get("back_paste_mode", "SPM_UNKNOWN")),
            net_name=str(raw_data.get("net_name", "")),
            pin_name=pin_name,
            pin_type=pin_type_name,
            pin_no_connect=bool(raw_data.get("pin_no_connect", False)),
        )


@dataclass
class ResolvedDisabledPad:
    """Live board pad paired with its parent footprint and saved metadata."""

    pad: Pad
    footprint: Optional[FootprintInstance]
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


def _pad_type_to_name(pad_type_value: int) -> str:
    """Convert a ``PadType`` enum integer to its stable proto name."""
    try:
        return str(PadType.Name(pad_type_value))
    except ValueError:
        return "PT_UNKNOWN"


def _name_to_pad_type(pad_type_name: str) -> PadType.ValueType:
    """Convert a ``PadType`` proto name back to its enum integer."""
    try:
        return PadType.Value(pad_type_name)
    except ValueError:
        return PadType.PT_SMD


def _solder_mask_mode_to_name(mode_value: int) -> str:
    """Convert a ``SolderMaskMode`` enum integer to its stable proto name."""
    try:
        return str(SolderMaskMode.Name(mode_value))
    except ValueError:
        return "SMM_UNKNOWN"


def _name_to_solder_mask_mode(mode_name: str) -> SolderMaskMode.ValueType:
    """Convert a ``SolderMaskMode`` proto name back to its enum integer."""
    try:
        return SolderMaskMode.Value(mode_name)
    except ValueError:
        return SolderMaskMode.SMM_UNKNOWN


def _solder_paste_mode_to_name(mode_value: int) -> str:
    """Convert a ``SolderPasteMode`` enum integer to its stable proto name."""
    try:
        return str(SolderPasteMode.Name(mode_value))
    except ValueError:
        return "SPM_UNKNOWN"


def _name_to_solder_paste_mode(mode_name: str) -> SolderPasteMode.ValueType:
    """Convert a ``SolderPasteMode`` proto name back to its enum integer."""
    try:
        return SolderPasteMode.Value(mode_name)
    except ValueError:
        return SolderPasteMode.SPM_UNKNOWN


def _electrical_pin_type_to_name(pin_type_value: int) -> str:
    """Convert an ``ElectricalPinType`` enum integer to its stable proto name."""
    try:
        return str(base_types_pb2.ElectricalPinType.Name(pin_type_value))
    except ValueError:
        return "EPT_UNKNOWN"


def _name_to_electrical_pin_type(pin_type_name: str) -> base_types_pb2.ElectricalPinType.ValueType:
    """Convert an ``ElectricalPinType`` proto name back to its enum integer."""
    try:
        return base_types_pb2.ElectricalPinType.Value(pin_type_name)
    except ValueError:
        return base_types_pb2.ElectricalPinType.EPT_UNKNOWN


def layers_to_canonical_names(layers: Iterable[BoardLayer.ValueType]) -> list[str]:
    """Serialize ``BoardLayer`` enum values into canonical KiCad layer names."""
    names: list[str] = []
    for layer_id in layers:
        name = canonical_name(layer_id)
        if name != "Unknown":
            names.append(name)
    return names


def canonical_names_to_layers(layer_names: Iterable[str]) -> list[BoardLayer.ValueType]:
    """Deserialize canonical KiCad layer names into ``BoardLayer`` enum values."""
    layer_ids: list[BoardLayer.ValueType] = []
    for layer_name in layer_names:
        layer_id = layer_from_canonical_name(str(layer_name))
        if layer_id != BoardLayer.BL_UNKNOWN:
            layer_ids.append(layer_id)
    return layer_ids


def flip_standard_layers(
    layers: Iterable[BoardLayer.ValueType],
) -> list[BoardLayer.ValueType]:
    """Mirror front/back standard layers while leaving inner and user layers unchanged."""
    return [FRONT_BACK_LAYER_SWAP.get(layer_id, layer_id) for layer_id in layers]


def layers_to_display_names(
    board: Optional[Board],
    layers: Iterable[BoardLayer.ValueType],
    enabled_layers: Optional[set[BoardLayer.ValueType]] = None,
    layer_name_cache: Optional[dict[BoardLayer.ValueType, str]] = None,
) -> list[str]:
    """Format a sequence of ``BoardLayer`` values into concise UI display labels."""
    layer_list = list(layers)
    if not layer_list:
        return []

    layer_set = set(layer_list)
    copper_set = set(COPPER_LAYERS)

    if enabled_layers is None and board is not None:
        enabled_layers = set(board.get_enabled_layers())
    enabled_copper = [layer_id for layer_id in COPPER_LAYERS if enabled_layers and layer_id in enabled_layers]

    collapse_copper = False
    if copper_set.issubset(layer_set):
        collapse_copper = True
    elif len(enabled_copper) > 2 and set(enabled_copper).issubset(layer_set):
        collapse_copper = True

    display_names: list[str] = []
    if collapse_copper:
        display_names.append("*.Cu")

    for layer_id in layer_list:
        if collapse_copper and layer_id in copper_set:
            continue
        if layer_name_cache is not None and layer_id in layer_name_cache:
            label = layer_name_cache[layer_id]
        elif board is not None:
            try:
                label = str(board.get_layer_name(layer_id)) or canonical_name(layer_id)
            except Exception:
                label = canonical_name(layer_id)
            if layer_name_cache is not None:
                layer_name_cache[layer_id] = label
        else:
            label = canonical_name(layer_id)
        display_names.append(label)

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
    - ``"1-4"`` -> ``["1", "2", "3", "4"]`` (unless ``"1-4"`` exists literally)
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

        # Preserve literal hyphenated pad numbers (e.g. "1-2") when present on the board.
        if token in known_set:
            _append_unique(token)
            continue

        range_match = _NUMERIC_RANGE_RE.match(token)
        if range_match:
            start_value = int(range_match.group(1))
            end_value = int(range_match.group(2))
            if start_value <= end_value and (end_value - start_value) <= MAX_PAD_RANGE_SPAN:
                for pad_index in range(start_value, end_value + 1):
                    _append_unique(str(pad_index))
                continue

        _append_unique(token)

    return expanded_numbers


def compute_fp_relative_pos_nm(pad: Pad, footprint: Optional[FootprintInstance]) -> tuple[int, int]:
    """Compute a pad's position in its footprint's unrotated local frame (nanometers).

    Translates by ``-footprint.position`` and rotates by ``-footprint.orientation``
    so the coordinates stay stable even when the footprint is moved or rotated.
    """
    if footprint is None:
        return (int(pad.position.x), int(pad.position.y))

    delta_x = int(pad.position.x) - int(footprint.position.x)
    delta_y = int(pad.position.y) - int(footprint.position.y)
    # Negate orientation angle in KiCad's screen-coordinate convention (Y increases downward).
    angle_rad = -math.radians(float(footprint.orientation.degrees))
    cos_angle = math.cos(angle_rad)
    sin_angle = math.sin(angle_rad)
    local_x = round(delta_x * cos_angle + delta_y * sin_angle)
    local_y = round(-delta_x * sin_angle + delta_y * cos_angle)
    return (int(local_x), int(local_y))


def _relative_positions_match(
    first_nm: tuple[int, int],
    second_nm: tuple[int, int],
    tolerance_nm: int = REL_POS_MATCH_TOLERANCE_NM,
) -> bool:
    """Return ``True`` when two local positions match within ``tolerance_nm``."""
    return (
        abs(first_nm[0] - second_nm[0]) <= tolerance_nm
        and abs(first_nm[1] - second_nm[1]) <= tolerance_nm
    )


def _footprint_reference(footprint: Optional[FootprintInstance]) -> str:
    """Return a footprint's reference string (e.g. ``"U1"``), or ``""`` if absent."""
    if footprint is None:
        return ""
    return str(footprint.reference_field.text.value)


def _footprint_is_flipped(footprint: Optional[FootprintInstance]) -> bool:
    """Return ``True`` when the footprint is placed on the bottom copper side."""
    return bool(footprint is not None and footprint.layer == BoardLayer.BL_B_Cu)


def _pad_position_mm(pad: Pad) -> tuple[float, float]:
    """Convert a pad's absolute board position from nanometers to millimeters."""
    return (float(pad.position.x) / 1_000_000.0, float(pad.position.y) / 1_000_000.0)


def _format_pad_label(
    footprint_ref: str,
    pad_number: str,
    pad: Optional[Pad] = None,
) -> str:
    """Build a friendly human-readable pad label such as ``U1 pad 3``."""
    display_ref = footprint_ref or "<no footprint>"
    if pad_number:
        return f"{display_ref} pad {pad_number}"
    if pad is not None:
        pos_x, pos_y = _pad_position_mm(pad)
        return f"{display_ref} pad @ ({pos_x:.2f}, {pos_y:.2f} mm)"
    return f"{display_ref} pad <unnamed>"


def decode_embedded_file_bytes(embedded_file: EmbeddedFile) -> bytes:
    """Decode ``EmbeddedFile.data`` (base64-encoded zstd) back to raw file bytes.

    Falls back to treating ``data`` as raw bytes if it is already plain UTF-8 JSON.
    """
    raw_data = embedded_file.data
    if not raw_data:
        return b""

    try:
        compressed = base64.b64decode(raw_data, validate=False)
        return zstandard.decompress(compressed)
    except Exception:
        return bytes(raw_data)


def _parse_records_json(raw_json_bytes: bytes) -> dict[str, DisabledPadRecord]:
    """Parse serialized disabled-pad JSON into a dict keyed by pad UUID."""
    if not raw_json_bytes:
        return {}

    try:
        parsed_payload = json.loads(raw_json_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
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


def _extract_legacy_swig_property_json(board_sexpr: str) -> Optional[bytes]:
    """Extract and unescape ``disable_pad.disabled_pads.v1`` from a KiCad S-expression."""
    match = _LEGACY_PROPERTY_PREFIX_RE.search(board_sexpr)
    if match is None:
        return None

    cursor = match.end()
    chars: list[str] = []
    escape_map = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}

    while cursor < len(board_sexpr):
        current_char = board_sexpr[cursor]
        if current_char == "\\" and cursor + 1 < len(board_sexpr):
            next_char = board_sexpr[cursor + 1]
            chars.append(escape_map.get(next_char, next_char))
            cursor += 2
            continue
        if current_char == '"':
            return "".join(chars).encode("utf-8")
        chars.append(current_char)
        cursor += 1

    return None


def load_state_records(board: Board) -> dict[str, DisabledPadRecord]:
    """Load disabled-pad metadata from the board's embedded file (or legacy property)."""
    embedded_files = board.get_embedded_files()
    for embedded_file in embedded_files.files:
        if embedded_file.name == STATE_EMBEDDED_FILENAME:
            return _parse_records_json(decode_embedded_file_bytes(embedded_file))

    # Seamless fallback for boards originally modified by the legacy SWIG plugin.
    try:
        board_sexpr = board.get_as_string()
    except Exception:
        return {}

    legacy_bytes = _extract_legacy_swig_property_json(board_sexpr)
    if legacy_bytes is None:
        return {}
    return _parse_records_json(legacy_bytes)


def save_state_records(board: Board, records: dict[str, DisabledPadRecord]) -> None:
    """Persist disabled-pad metadata inside ``disable_pad_state.json`` embedded in the board.

    Preserves all unrelated embedded files untouched. Removes ``disable_pad_state.json``
    when ``records`` is empty so restored boards carry no plugin state.
    """
    existing_files = [
        embedded_file
        for embedded_file in board.get_embedded_files().files
        if embedded_file.name != STATE_EMBEDDED_FILENAME
    ]

    if records:
        payload = {
            "schema_version": STATE_SCHEMA_VERSION,
            "pads": {
                pad_uuid: record.to_dict()
                for pad_uuid, record in sorted(records.items(), key=lambda entry: entry[0])
            },
        }
        encoded_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        state_file = EmbeddedFile.from_bytes(
            encoded_bytes,
            name=STATE_EMBEDDED_FILENAME,
            type=EmbeddedFileType.EFT_OTHER,
        )
        existing_files.append(state_file)

    board.set_embedded_files(existing_files)


def pad_has_removable_layers(pad: Pad) -> bool:
    """Return ``True`` if ``pad`` currently occupies any copper, paste, or mask layer."""
    return any(layer_id in REMOVED_LAYERS for layer_id in pad.padstack.layers)


def index_board_pads(
    board: Board,
) -> tuple[
    dict[str, tuple[Pad, FootprintInstance]],
    dict[str, FootprintInstance],
    dict[str, list[FootprintInstance]],
]:
    """Index all live pads by UUID using live ``FootprintInstance`` wrappers.

    Every ``Pad`` returned in ``pads_by_uuid`` comes directly from
    ``footprint.definition.pads`` so mutating it updates the parent
    ``FootprintInstance`` protobuf in place, ready for ``board.update_items([fp])``.
    """
    pads_by_uuid: dict[str, tuple[Pad, FootprintInstance]] = {}
    footprints_by_uuid: dict[str, FootprintInstance] = {}
    footprints_by_ref: dict[str, list[FootprintInstance]] = {}

    for footprint in board.get_footprints():
        fp_uuid = str(footprint.id.value)
        fp_ref = _footprint_reference(footprint)
        footprints_by_uuid[fp_uuid] = footprint
        footprints_by_ref.setdefault(fp_ref, []).append(footprint)
        for pad in footprint.definition.pads:
            pad_uuid = str(pad.id.value)
            pads_by_uuid[pad_uuid] = (pad, footprint)

    return pads_by_uuid, footprints_by_uuid, footprints_by_ref


def _make_resolved_pad(
    board: Board,
    pad: Pad,
    footprint: Optional[FootprintInstance],
    record: Optional[DisabledPadRecord],
    enabled_layers: set[BoardLayer.ValueType],
    layer_name_cache: dict[BoardLayer.ValueType, str],
) -> ResolvedDisabledPad:
    """Build a ``ResolvedDisabledPad`` view object for UI display and filtering."""
    fp_ref = _footprint_reference(footprint) or (record.footprint_ref if record is not None else "")
    live_pad_number = str(pad.number)
    pad_number = record.pad_number if (record is not None and record.pad_number) else live_pad_number
    live_net_name = str(pad.net.name)
    net_name = live_net_name or (record.net_name if record is not None else "")

    if record is not None:
        removed_layer_ids = canonical_names_to_layers(record.removed_layers)
        display_names = layers_to_display_names(
            board,
            removed_layer_ids,
            enabled_layers=enabled_layers,
            layer_name_cache=layer_name_cache,
        )
        removed_layers_display = ", ".join(display_names) if display_names else ", ".join(record.removed_layers)
        footprint_was_flipped = bool(
            footprint is not None and _footprint_is_flipped(footprint) != record.footprint_flipped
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
    board: Board,
    persist_cleanup: bool = False,
) -> tuple[list[ResolvedDisabledPad], dict[str, DisabledPadRecord], bool]:
    """Match stored disabled-pad records against live pads and prune stale entries.

    Returns ``(resolved_pads, active_records, did_change)``.

    A record whose UUID changed is conservatively re-keyed only when there is a
    single unambiguous empty-layer pad on the same footprint with matching local
    coordinates and compatible pad type (allowing ``PT_NPTH`` for disabled PTH pads).
    Records whose pads were deleted or already have copper/paste/mask layers restored
    are pruned from ``active_records``.
    """
    stored_records = load_state_records(board)
    if not stored_records:
        return [], {}, False

    pads_by_uuid, footprints_by_uuid, footprints_by_ref = index_board_pads(board)
    enabled_layers = set(board.get_enabled_layers())
    layer_name_cache: dict[BoardLayer.ValueType, str] = {}

    active_records: dict[str, DisabledPadRecord] = {}
    resolved_pads: list[ResolvedDisabledPad] = []
    did_change = False

    directly_matched_uuids = {
        pad_uuid for pad_uuid in stored_records if pad_uuid in pads_by_uuid
    }
    claimed_uuids: set[str] = set()

    for original_uuid, record in stored_records.items():
        live_match = pads_by_uuid.get(original_uuid)
        matched_uuid = original_uuid

        if live_match is None:
            target_footprint = footprints_by_uuid.get(record.footprint_uuid)
            if target_footprint is None:
                same_ref_footprints = footprints_by_ref.get(record.footprint_ref, [])
                if len(same_ref_footprints) == 1:
                    target_footprint = same_ref_footprints[0]

            if target_footprint is not None:
                expected_pad_type = _name_to_pad_type(record.pad_type)
                allowed_types = {expected_pad_type}
                if expected_pad_type == PadType.PT_PTH:
                    allowed_types.add(PadType.PT_NPTH)

                candidates: list[tuple[str, Pad, FootprintInstance]] = []
                for candidate_pad in target_footprint.definition.pads:
                    candidate_uuid = str(candidate_pad.id.value)
                    if candidate_uuid in directly_matched_uuids or candidate_uuid in claimed_uuids:
                        continue
                    if candidate_pad.pad_type not in allowed_types:
                        continue
                    if pad_has_removable_layers(candidate_pad):
                        continue
                    candidate_rel_pos = compute_fp_relative_pos_nm(candidate_pad, target_footprint)
                    if not _relative_positions_match(candidate_rel_pos, record.fp_rel_pos_nm):
                        continue
                    candidates.append((candidate_uuid, candidate_pad, target_footprint))

                if len(candidates) == 1:
                    matched_uuid, matched_pad, matched_fp = candidates[0]
                    live_match = (matched_pad, matched_fp)
                    record.pad_uuid = matched_uuid
                    record.footprint_uuid = str(matched_fp.id.value)
                    did_change = True

        if live_match is None:
            did_change = True
            continue

        live_pad, live_footprint = live_match
        if pad_has_removable_layers(live_pad):
            did_change = True
            continue

        live_fp_ref = _footprint_reference(live_footprint)
        live_fp_uuid = str(live_footprint.id.value)
        if record.footprint_ref != live_fp_ref or record.footprint_uuid != live_fp_uuid:
            record.footprint_ref = live_fp_ref
            record.footprint_uuid = live_fp_uuid
            did_change = True

        claimed_uuids.add(matched_uuid)
        active_records[matched_uuid] = record
        resolved_pads.append(
            _make_resolved_pad(
                board,
                live_pad,
                live_footprint,
                record,
                enabled_layers=enabled_layers,
                layer_name_cache=layer_name_cache,
            )
        )

    if did_change and persist_cleanup:
        save_state_records(board, active_records)

    return _sort_resolved_pads(resolved_pads), active_records, did_change


def find_untracked_disabled_pads(
    board: Board,
    tracked_uuids: set[str],
) -> list[ResolvedDisabledPad]:
    """Find non-NPTH pads with no copper/paste/mask layers that lack saved metadata.

    Native ``PT_NPTH`` mechanical mounting holes are ignored so they are never
    misclassified as disabled electrical pads.
    """
    enabled_layers = set(board.get_enabled_layers())
    layer_name_cache: dict[BoardLayer.ValueType, str] = {}
    untracked_pads: list[ResolvedDisabledPad] = []

    for footprint in board.get_footprints():
        for pad in footprint.definition.pads:
            pad_uuid = str(pad.id.value)
            if pad_uuid in tracked_uuids:
                continue
            if pad.pad_type == PadType.PT_NPTH:
                continue
            if pad_has_removable_layers(pad):
                continue
            untracked_pads.append(
                _make_resolved_pad(
                    board,
                    pad,
                    footprint,
                    None,
                    enabled_layers=enabled_layers,
                    layer_name_cache=layer_name_cache,
                )
            )

    return _sort_resolved_pads(untracked_pads)


def infer_default_layers_for_untracked_pad(
    pad: Pad,
    footprint: Optional[FootprintInstance],
) -> list[BoardLayer.ValueType]:
    """Infer sensible default layers when recovering a pad with no saved metadata."""
    if pad.pad_type == PadType.PT_PTH:
        return list(COPPER_LAYERS) + [BoardLayer.BL_F_Mask, BoardLayer.BL_B_Mask]

    if pad.pad_type == PadType.PT_EDGE_CONNECTOR:
        defaults = [BoardLayer.BL_F_Cu, BoardLayer.BL_F_Mask]
    else:
        defaults = [BoardLayer.BL_F_Cu, BoardLayer.BL_F_Mask, BoardLayer.BL_F_Paste]

    if _footprint_is_flipped(footprint):
        return flip_standard_layers(defaults)
    return defaults


def _commit_footprint_updates(
    board: Board,
    modified_footprints: list[FootprintInstance],
    commit_message: str,
) -> None:
    """Apply modified ``FootprintInstance`` updates inside a single undo commit."""
    commit = board.begin_commit()
    try:
        board.update_items(modified_footprints)
        board.push_commit(commit, commit_message)
    except Exception:
        board.drop_commit(commit)
        raise


def disable_pads(
    board: Board,
    pads: Iterable[Pad],
) -> OperationSummary:
    """Remove all copper, paste, and mask layers from ``pads`` and record their state."""
    _, active_records, did_change = reconcile_disabled_pads(board, persist_cleanup=False)
    pads_by_uuid, _, _ = index_board_pads(board)

    summary = OperationSummary()
    seen_uuids: set[str] = set()
    modified_footprints: dict[str, FootprintInstance] = {}
    pads_to_deselect: list[Pad] = []

    for requested_pad in pads:
        pad_uuid = str(requested_pad.id.value)
        if pad_uuid in seen_uuids:
            continue
        seen_uuids.add(pad_uuid)

        live_entry = pads_by_uuid.get(pad_uuid)
        if live_entry is None:
            summary.warnings.append(f"Pad {pad_uuid} no longer exists on the board.")
            continue

        # Mutate the pad living inside its parent FootprintInstance so update_items persists it.
        live_pad, footprint = live_entry
        footprint_ref = _footprint_reference(footprint)
        footprint_uuid = str(footprint.id.value)
        pad_number = str(live_pad.number)
        pad_label = _format_pad_label(footprint_ref, pad_number, live_pad)

        # Check tracked disabled state BEFORE checking PT_NPTH because disabled PTH
        # pads are temporarily switched to PT_NPTH so KiCad does not refill copper.
        if pad_uuid in active_records and not pad_has_removable_layers(live_pad):
            existing_record = active_records[pad_uuid]
            existing_label = _format_pad_label(
                footprint_ref or existing_record.footprint_ref,
                existing_record.pad_number or pad_number,
                live_pad,
            )
            summary.skipped_pads.append(f"{existing_label} (already disabled)")
            continue

        if live_pad.pad_type == PadType.PT_NPTH:
            summary.skipped_pads.append(f"{pad_label} (NPTH mounting hole)")
            continue

        original_layers = list(live_pad.padstack.layers)
        disabled_layers = [layer_id for layer_id in original_layers if layer_id not in REMOVED_LAYERS]
        removed_layers = [layer_id for layer_id in original_layers if layer_id in REMOVED_LAYERS]

        if not removed_layers:
            summary.skipped_pads.append(f"{pad_label} (already disabled)")
            continue

        record = DisabledPadRecord(
            pad_uuid=pad_uuid,
            footprint_uuid=footprint_uuid,
            footprint_ref=footprint_ref,
            pad_number=pad_number,
            footprint_flipped=_footprint_is_flipped(footprint),
            fp_rel_pos_nm=compute_fp_relative_pos_nm(live_pad, footprint),
            pad_type=_pad_type_to_name(live_pad.pad_type),
            original_layers=layers_to_canonical_names(original_layers),
            removed_layers=layers_to_canonical_names(removed_layers),
            front_mask_mode=_solder_mask_mode_to_name(
                live_pad.padstack.front_outer_layers.solder_mask_mode
            ),
            front_paste_mode=_solder_paste_mode_to_name(
                live_pad.padstack.front_outer_layers.solder_paste_mode
            ),
            back_mask_mode=_solder_mask_mode_to_name(
                live_pad.padstack.back_outer_layers.solder_mask_mode
            ),
            back_paste_mode=_solder_paste_mode_to_name(
                live_pad.padstack.back_outer_layers.solder_paste_mode
            ),
            net_name=str(live_pad.net.name),
            pin_name=str(live_pad.symbol_pin.name),
            pin_type=_electrical_pin_type_to_name(live_pad.symbol_pin.type),
            pin_no_connect=bool(live_pad.symbol_pin.no_connect),
        )

        # KiCad 10 and KiCad 11.0.0-rc1 forcibly refill copper layers on PT_PTH pads
        # with empty layer lists during LoadBoard and Gerber export. Switching to
        # PT_NPTH keeps layers empty while preserving drill, shape, size, and custom
        # padstack definitions and keeping the unplated hole visible/selectable.
        if live_pad.pad_type == PadType.PT_PTH:
            live_pad.pad_type = PadType.PT_NPTH
        live_pad.padstack.layers = disabled_layers

        if not disabled_layers and live_pad.pad_type != PadType.PT_NPTH:
            # Avoid leaving an invisible pad selected with a stale ghost highlight.
            pads_to_deselect.append(live_pad)

        active_records[pad_uuid] = record
        modified_footprints[footprint_uuid] = footprint
        summary.changed_pads.append(pad_label)

    if modified_footprints:
        _commit_footprint_updates(
            board,
            list(modified_footprints.values()),
            commit_message=f"Disable {summary.changed_count} pad(s)",
        )
        if pads_to_deselect:
            try:
                board.remove_from_selection(pads_to_deselect)
            except Exception:
                # Ignore selection errors on headless servers with no active GUI selection.
                pass

    if modified_footprints or did_change:
        save_state_records(board, active_records)

    return summary


def enable_pads(
    board: Board,
    target_pads: Iterable[Pad],
    allow_untracked: bool = True,
) -> OperationSummary:
    """Restore previously disabled pads back to their original layers and metadata."""
    _, active_records, did_change = reconcile_disabled_pads(board, persist_cleanup=False)
    pads_by_uuid, _, _ = index_board_pads(board)
    nets_by_name = {str(net.name): net for net in board.get_nets()}

    summary = OperationSummary()
    seen_uuids: set[str] = set()
    modified_footprints: dict[str, FootprintInstance] = {}

    for requested_pad in target_pads:
        pad_uuid = str(requested_pad.id.value)
        if pad_uuid in seen_uuids:
            continue
        seen_uuids.add(pad_uuid)

        live_entry = pads_by_uuid.get(pad_uuid)
        if live_entry is None:
            summary.warnings.append(f"Pad {pad_uuid} no longer exists on the board.")
            continue

        live_pad, footprint = live_entry
        footprint_ref = _footprint_reference(footprint)
        footprint_uuid = str(footprint.id.value)
        record = active_records.get(pad_uuid)

        if record is not None:
            pad_label = _format_pad_label(
                footprint_ref or record.footprint_ref,
                record.pad_number or str(live_pad.number),
                live_pad,
            )
            restored_layers = canonical_names_to_layers(record.original_layers)
            if not restored_layers:
                summary.warnings.append(
                    f"{pad_label}: saved layer list was empty; inferred default layers instead."
                )
                restored_pad_type = _name_to_pad_type(record.pad_type)
                live_pad.pad_type = restored_pad_type
                restored_layers = infer_default_layers_for_untracked_pad(live_pad, footprint)
            else:
                restored_pad_type = _name_to_pad_type(record.pad_type)
                if _footprint_is_flipped(footprint) != record.footprint_flipped:
                    # Mirror standard front/back layers if the footprint changed sides.
                    restored_layers = flip_standard_layers(restored_layers)
                live_pad.pad_type = restored_pad_type

            # Restore layers and pad type alongside pad number, outer layer modes,
            # symbol pin info, and net; KiCad 11 applies all fields in one footprint update.
            live_pad.padstack.layers = restored_layers
            live_pad.padstack.front_outer_layers.solder_mask_mode = _name_to_solder_mask_mode(
                record.front_mask_mode
            )
            live_pad.padstack.front_outer_layers.solder_paste_mode = _name_to_solder_paste_mode(
                record.front_paste_mode
            )
            live_pad.padstack.back_outer_layers.solder_mask_mode = _name_to_solder_mask_mode(
                record.back_mask_mode
            )
            live_pad.padstack.back_outer_layers.solder_paste_mode = _name_to_solder_paste_mode(
                record.back_paste_mode
            )

            if record.pad_number and not str(live_pad.number):
                live_pad.number = record.pad_number

            if record.pin_name and not str(live_pad.symbol_pin.name):
                live_pad.symbol_pin.name = record.pin_name
            if record.pin_type != "EPT_UNKNOWN" and live_pad.symbol_pin.type == 0:
                live_pad.symbol_pin.type = _name_to_electrical_pin_type(record.pin_type)
            if record.pin_no_connect and not live_pad.symbol_pin.no_connect:
                live_pad.symbol_pin.no_connect = True

            if record.net_name and not str(live_pad.net.name):
                target_net: Optional[Net] = nets_by_name.get(record.net_name)
                if target_net is not None:
                    live_pad.net = target_net
                else:
                    summary.warnings.append(
                        f"{pad_label}: saved net '{record.net_name}' no longer exists on board."
                    )

            del active_records[pad_uuid]
            modified_footprints[footprint_uuid] = footprint
            summary.changed_pads.append(pad_label)
        elif (
            allow_untracked
            and live_pad.pad_type != PadType.PT_NPTH
            and not pad_has_removable_layers(live_pad)
        ):
            pad_label = _format_pad_label(footprint_ref, str(live_pad.number), live_pad)
            live_pad.padstack.layers = infer_default_layers_for_untracked_pad(live_pad, footprint)
            modified_footprints[footprint_uuid] = footprint
            summary.changed_pads.append(f"{pad_label} (inferred defaults)")
            summary.warnings.append(
                f"{pad_label}: had no saved metadata, so default pad layers were restored."
            )
        else:
            pad_label = _format_pad_label(footprint_ref, str(live_pad.number), live_pad)
            summary.skipped_pads.append(f"{pad_label} (not disabled)")

    if modified_footprints:
        _commit_footprint_updates(
            board,
            list(modified_footprints.values()),
            commit_message=f"Enable {summary.changed_count} pad(s)",
        )

    if modified_footprints or did_change:
        save_state_records(board, active_records)

    return summary


def filter_resolved_pads(
    resolved_pads: list[ResolvedDisabledPad],
    pad_number_spec: str = "",
    footprint_refs: Optional[Iterable[str]] = None,
) -> list[ResolvedDisabledPad]:
    """Filter ``resolved_pads`` by optional footprint references and pad-number spec."""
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

    matched_uuids: set[str] = set()
    matched_pads: list[ResolvedDisabledPad] = []

    for token in requested_tokens:
        exact_matches = [entry for entry in pool if entry.pad_number == token]
        if exact_matches:
            selected_matches = exact_matches
        else:
            token_lower = token.lower()
            selected_matches = [entry for entry in pool if entry.pad_number.lower() == token_lower]

        for entry in selected_matches:
            entry_uuid = str(entry.pad.id.value)
            if entry_uuid not in matched_uuids:
                matched_uuids.add(entry_uuid)
                matched_pads.append(entry)

    return _sort_resolved_pads(matched_pads)


def enable_pads_by_number(
    board: Board,
    pad_number_spec: str,
    footprint_refs: Optional[Iterable[str]] = None,
    include_untracked: bool = False,
) -> OperationSummary:
    """Re-enable disabled pads selected by pad number (or range) and optional footprints."""
    tracked_pads, _, _ = reconcile_disabled_pads(board, persist_cleanup=True)
    candidates = list(tracked_pads)
    if include_untracked:
        tracked_uuids = {str(entry.pad.id.value) for entry in tracked_pads}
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
    board: Board,
) -> tuple[list[Pad], list[FootprintInstance]]:
    """Return currently selected pads and footprints, deduplicated by UUID."""
    selected_pads: list[Pad] = []
    selected_footprints: list[FootprintInstance] = []
    seen_pad_uuids: set[str] = set()
    seen_fp_uuids: set[str] = set()

    for item in board.get_selection():
        if isinstance(item, Pad):
            pad_uuid = str(item.id.value)
            if pad_uuid not in seen_pad_uuids:
                seen_pad_uuids.add(pad_uuid)
                selected_pads.append(item)
        elif isinstance(item, FootprintInstance):
            fp_uuid = str(item.id.value)
            if fp_uuid not in seen_fp_uuids:
                seen_fp_uuids.add(fp_uuid)
                selected_footprints.append(item)

    return selected_pads, selected_footprints
