"""End-to-end tests for the KiCad IPC API Disable Pad / Enable Pad plugin.

Pure unit tests run directly in Python. Integration tests launch the real
**KiCad 11.0.0-rc1** ``kicad-cli api-server``, Gerber exporter, and DRC runner
inside the official ``kicad/kicad:11.0.0-rc1`` Docker container.
"""

from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import time

from kipy import KiCad
from kipy.board_types import (
    FootprintInstance,
    PadStackType,
    PadType,
)
from kipy.common_types import EmbeddedFile, EmbeddedFileType
from kipy.geometry import Angle, Vector2
from kipy.packaging.validate import validate_plugin
from kipy.proto.board.board_types_pb2 import BoardLayer
from kipy.proto.common.types import base_types_pb2
from kipy.util.board_layer import canonical_name
from PIL import Image
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from disable_pad import core  # noqa: E402

KICAD_11_IMAGE = "kicad/kicad:11.0.0-rc1"
HOST_IPC_SYMLINK_PATH = Path.home() / ".local/share/kicad/10.0/plugins/disable_pad"


def _docker_available() -> bool:
    """Return ``True`` when Docker is installed and has ``kicad/kicad:11.0.0-rc1`` pulled."""
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", "image", "inspect", KICAD_11_IMAGE],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0


def _host_uid_gid() -> str:
    """Return ``uid:gid`` so files written by Docker remain owned by the current user."""
    uid = subprocess.check_output(["id", "-u"]).decode("utf-8").strip()
    gid = subprocess.check_output(["id", "-g"]).decode("utf-8").strip()
    return f"{uid}:{gid}"


class KiCad11Server:
    """Context manager running ``kicad-cli api-server`` in ``kicad/kicad:11.0.0-rc1``."""

    def __init__(self, work_dir: Path, pcb_filename: str) -> None:
        self._work_dir = work_dir
        self._pcb_filename = pcb_filename
        self._socket_path = work_dir / "api.sock"
        self._process: subprocess.Popen[str] | None = None
        self.kicad: KiCad | None = None

    def __enter__(self) -> KiCad:
        if self._socket_path.exists():
            self._socket_path.unlink()

        command = [
            "docker",
            "run",
            "--rm",
            "-u",
            _host_uid_gid(),
            "-e",
            "HOME=/tmp",
            "-v",
            f"{self._work_dir}:/work",
            KICAD_11_IMAGE,
            "kicad-cli",
            "api-server",
            "--socket",
            "/work/api.sock",
            f"/work/{self._pcb_filename}",
        ]
        self._process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                stdout, stderr = self._process.communicate()
                raise RuntimeError(
                    f"KiCad 11 api-server exited ({self._process.returncode}):\n"
                    f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
                )
            if self._socket_path.exists():
                try:
                    client = KiCad(socket_path=f"ipc://{self._socket_path}", timeout_ms=5000)
                    client.ping()
                    self.kicad = client
                    return client
                except Exception:
                    pass
            time.sleep(0.15)

        self.__exit__(None, None, None)
        raise TimeoutError("Timed out waiting for KiCad 11.0.0-rc1 api-server.")

    def __exit__(self, _exc_type, _exc_val, _exc_tb) -> None:
        if self._process is not None and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(timeout=3.0)
        self._process = None


def _run_kicad11_cli(work_dir: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    """Execute ``kicad-cli`` inside ``kicad/kicad:11.0.0-rc1`` mounted at ``/work``."""
    command = [
        "docker",
        "run",
        "--rm",
        "-u",
        _host_uid_gid(),
        "-e",
        "HOME=/tmp",
        "-v",
        f"{work_dir}:/work",
        KICAD_11_IMAGE,
        "kicad-cli",
        *args,
    ]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def _layer_names(pad) -> set[str]:
    """Return canonical layer names of ``pad.padstack.layers`` as a set."""
    return set(core.layers_to_canonical_names(pad.padstack.layers))


def _embedded_file_names(board) -> list[str]:
    """Return the names of all embedded files currently stored on ``board``."""
    return [embedded_file.name for embedded_file in board.get_embedded_files().files]


def _make_rich_board_sexpr() -> str:
    """Return a valid 4-layer board containing SMD, back SMD, PTH, custom, PST_CUSTOM, and NPTH."""
    return """(kicad_pcb
	(version 20260206)
	(generator "pcbnew")
	(generator_version "10.0")
	(general
		(thickness 1.6)
		(legacy_teardrops no)
	)
	(paper "A4")
	(layers
		(0 "F.Cu" signal)
		(4 "In1.Cu" signal)
		(6 "In2.Cu" signal)
		(2 "B.Cu" signal)
		(9 "F.Adhes" user "F.Adhesive")
		(11 "B.Adhes" user "B.Adhesive")
		(13 "F.Paste" user)
		(15 "B.Paste" user)
		(5 "F.SilkS" user "F.Silkscreen")
		(7 "B.SilkS" user "B.Silkscreen")
		(1 "F.Mask" user)
		(3 "B.Mask" user)
		(17 "Dwgs.User" user "User.Drawings")
		(19 "Cmts.User" user "User.Comments")
		(21 "Eco1.User" user "User.Eco1")
		(23 "Eco2.User" user "User.Eco2")
		(25 "Edge.Cuts" user)
		(27 "Margin" user)
		(31 "F.CrtYd" user "F.Courtyard")
		(29 "B.CrtYd" user "B.Courtyard")
		(35 "F.Fab" user)
		(33 "B.Fab" user)
	)
	(setup
		(pad_to_mask_clearance 0)
	)
	(net 0 "")
	(net 1 "SIG_A")
	(gr_rect
		(start 0 0)
		(end 40 40)
		(stroke (width 0.1) (type solid))
		(fill no)
		(layer "Edge.Cuts")
		(uuid "00000000-0000-0000-0000-000000000099")
	)
	(footprint "Test:FP"
		(layer "F.Cu")
		(uuid "11111111-1111-1111-1111-111111111111")
		(at 15 15)
		(property "Reference" "U1"
			(at 0 -4 0)
			(layer "F.SilkS")
			(uuid "11111111-1111-1111-1111-111111111112")
			(effects (font (size 1 1) (thickness 0.15)))
		)
		(property "Value" "TEST"
			(at 0 4 0)
			(layer "F.Fab")
			(uuid "11111111-1111-1111-1111-111111111113")
			(effects (font (size 1 1) (thickness 0.15)))
		)
		(pad "1" smd rect
			(at 0 0)
			(size 1.6 1.0)
			(layers "F.Cu" "F.Mask" "F.Paste" "Eco1.User")
			(net 1 "SIG_A")
			(pinfunction "IO1")
			(pintype "bidirectional")
			(uuid "22222222-2222-2222-2222-222222222201")
		)
		(pad "2" smd rect
			(at 3 0)
			(size 1.6 1.0)
			(layers "B.Cu" "B.Mask" "B.Paste")
			(uuid "22222222-2222-2222-2222-222222222202")
		)
		(pad "3" thru_hole circle
			(at 6 0)
			(size 1.8 1.8)
			(drill 0.9)
			(layers "*.Cu" "*.Mask")
			(net 1 "SIG_A")
			(pinfunction "TH1")
			(pintype "passive")
			(uuid "22222222-2222-2222-2222-222222222203")
		)
		(pad "C1" smd custom
			(at 9 0)
			(size 0.8 0.8)
			(layers "F.Cu" "F.Mask" "F.Paste")
			(options (clearance outline) (anchor circle))
			(primitives
				(gr_line (start 0 0) (end 1.5 0) (width 0.25))
			)
			(uuid "22222222-2222-2222-2222-222222222204")
		)
		(pad "M1" thru_hole oval
			(at 12 0)
			(size 2.2 1.1)
			(drill oval 1.1 0.7)
			(layers "*.Cu" "*.Mask")
			(padstack
				(mode custom)
				(layer "F.Cu" (shape oval) (size 2.2 1.1))
				(layer "B.Cu" (shape rect) (size 1.6 1.6))
			)
			(uuid "22222222-2222-2222-2222-222222222205")
		)
		(pad "" np_thru_hole circle
			(at 16 0)
			(size 3.2 3.2)
			(drill 3.2)
			(layers)
			(uuid "22222222-2222-2222-2222-222222222206")
		)
	)
)
"""


def test_plugin_manifest_icons_no_swig_and_symlink() -> None:
    """Validate plugin.json, zero SWIG/wx imports, icons, entrypoints, and KiCad symlink."""
    plugin_dir = PROJECT_ROOT / "disable_pad"
    report = validate_plugin(plugin_dir)
    assert report.ok, f"Manifest validation errors: {report.errors}"
    assert not report.warnings, f"Manifest validation warnings: {report.warnings}"

    # Confirm zero legacy pcbnew or wx imports anywhere inside the plugin package.
    forbidden_modules = {"pcbnew", "wx"}
    for py_file in sorted(plugin_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_modules, (
                        f"Forbidden import {alias.name} in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden_modules, (
                    f"Forbidden import from {node.module} in {py_file}"
                )

    # Confirm all 4 PNG icons are valid 24x24 RGBA images.
    manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    for action in manifest["actions"]:
        for key in ("icons-light", "icons-dark"):
            for rel_icon in action[key]:
                icon_path = plugin_dir / rel_icon
                assert icon_path.is_file(), f"Missing icon: {icon_path}"
                with Image.open(icon_path) as image:
                    assert image.size == (24, 24)
                    assert image.mode == "RGBA"

    # Confirm entrypoints parse and compile cleanly.
    for entry_name in ("disable_pad_action.py", "enable_pad_action.py"):
        entry_path = plugin_dir / entry_name
        assert entry_path.is_file()
        compile(entry_path.read_text(encoding="utf-8"), str(entry_path), "exec")

    # Check host KiCad 10 IPC plugins symlink when installed on this machine.
    if HOST_IPC_SYMLINK_PATH.exists() or HOST_IPC_SYMLINK_PATH.is_symlink():
        assert HOST_IPC_SYMLINK_PATH.is_symlink()
        assert HOST_IPC_SYMLINK_PATH.resolve() == plugin_dir.resolve()
        assert (HOST_IPC_SYMLINK_PATH / "plugin.json").is_file()


def test_parse_pad_number_spec_and_sorting() -> None:
    """Verify pad-number list/range parsing, literal hyphen names, and natural sorting."""
    assert core.parse_pad_number_spec("") == []
    assert core.parse_pad_number_spec("   , ;  ") == []
    assert core.parse_pad_number_spec("1") == ["1"]
    assert core.parse_pad_number_spec("1, 3, 5") == ["1", "3", "5"]
    assert core.parse_pad_number_spec("1-4") == ["1", "2", "3", "4"]
    assert core.parse_pad_number_spec("1, 3-5, 8, 4") == ["1", "3", "4", "5", "8"]
    assert core.parse_pad_number_spec("A1, A2  GND") == ["A1", "A2", "GND"]
    assert core.parse_pad_number_spec("1-4, 2", known_pad_numbers={"1-4", "2"}) == ["1-4", "2"]
    assert core.parse_pad_number_spec("5-2") == ["5-2"]
    assert core.parse_pad_number_spec("1-5000") == ["1-5000"]

    labels = ["U10", "U2", "U1", "A10", "A2", "A1"]
    assert sorted(labels, key=core.natural_sort_key) == ["A1", "A2", "A10", "U1", "U2", "U10"]


def test_layer_helpers_and_relative_position_rotation() -> None:
    """Verify canonical layer round-tripping, front/back flip, and local coordinate invariance."""
    sample = [
        BoardLayer.BL_F_Cu,
        BoardLayer.BL_F_Mask,
        BoardLayer.BL_F_Paste,
        BoardLayer.BL_In1_Cu,
        BoardLayer.BL_Eco1_User,
    ]
    names = core.layers_to_canonical_names(sample)
    assert core.canonical_names_to_layers(names) == sample
    assert core.flip_standard_layers(sample) == [
        BoardLayer.BL_B_Cu,
        BoardLayer.BL_B_Mask,
        BoardLayer.BL_B_Paste,
        BoardLayer.BL_In1_Cu,
        BoardLayer.BL_Eco1_User,
    ]

    # Build a synthetic footprint rotated 45 degrees and verify pad local coordinates match.
    fp = FootprintInstance()
    fp.position = Vector2.from_xy_mm(20.0, 30.0)
    fp.orientation = Angle.from_degrees(0.0)
    from kipy.board_types import Pad

    pad = Pad()
    pad.position = Vector2.from_xy_mm(23.0, 28.0)  # local (3 mm, -2 mm)
    base_rel = core.compute_fp_relative_pos_nm(pad, fp)
    assert base_rel == (3_000_000, -2_000_000)

    # Rotate 45 degrees around footprint origin using KiCad's screen-coordinate convention.
    angle_rad = math.radians(45.0)
    cos_a, sin_a = math.cos(angle_rad), math.sin(angle_rad)
    dx, dy = 3_000_000, -2_000_000
    fp.orientation = Angle.from_degrees(45.0)
    pad.position = Vector2.from_xy(
        20_000_000 + round(dx * cos_a + dy * sin_a),
        30_000_000 + round(-dx * sin_a + dy * cos_a),
    )
    rotated_rel = core.compute_fp_relative_pos_nm(pad, fp)
    assert abs(rotated_rel[0] - base_rel[0]) <= 10
    assert abs(rotated_rel[1] - base_rel[1]) <= 10


@pytest.mark.skipif(not _docker_available(), reason=f"{KICAD_11_IMAGE} Docker image not available")
def test_kicad11_disable_enable_all_pad_types_and_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify full disable/save/reload/enable cycle against real KiCad 11.0.0-rc1."""
    pcb_path = tmp_path / "rich.kicad_pcb"
    pcb_path.write_text(_make_rich_board_sexpr(), encoding="utf-8")

    with KiCad11Server(tmp_path, "rich.kicad_pcb") as kicad:
        version = kicad.get_version()
        assert version.major == 11
        board = kicad.get_board()

        # Attach an unrelated user embedded file to verify plugin leaves it intact.
        user_file = EmbeddedFile.from_bytes(
            b"preserve-me-123",
            name="user_note.txt",
            type=EmbeddedFileType.EFT_OTHER,
        )
        board.set_embedded_files([user_file])

        pads_by_num = {pad.number: pad for pad in board.get_pads()}
        orig_pth_layers = _layer_names(pads_by_num["3"])
        orig_stack_layers = _layer_names(pads_by_num["M1"])
        pth_uuid = "22222222-2222-2222-2222-222222222203"
        smd1_uuid = "22222222-2222-2222-2222-222222222201"

        summary = core.disable_pads(
            board,
            [
                pads_by_num["1"],
                pads_by_num["2"],
                pads_by_num["3"],
                pads_by_num["C1"],
                pads_by_num["M1"],
                pads_by_num[""],
            ],
        )
        assert summary.changed_count == 5
        assert summary.skipped_count == 1
        assert "NPTH" in summary.skipped_pads[0]

        # Re-disabling already-disabled SMD and PTH pads must be safe no-ops.
        fresh_by_id = {pad.id.value: pad for pad in board.get_pads()}
        repeat_summary = core.disable_pads(
            board,
            [fresh_by_id[smd1_uuid], fresh_by_id[pth_uuid]],
        )
        assert repeat_summary.changed_count == 0
        assert repeat_summary.skipped_count == 2
        assert all("already disabled" in entry for entry in repeat_summary.skipped_pads)

        assert core.STATE_EMBEDDED_FILENAME in _embedded_file_names(board)
        assert "user_note.txt" in _embedded_file_names(board)
        board.save()

    # Restart a brand-new KiCad 11.0.0-rc1 api-server on the saved file.
    with KiCad11Server(tmp_path, "rich.kicad_pcb") as kicad_reloaded:
        board2 = kicad_reloaded.get_board()
        reloaded_by_id = {pad.id.value: pad for pad in board2.get_pads()}

        # KiCad 11 strips pad numbers to "" on reload for empty-layer pads.
        assert all(pad.number == "" for pad in reloaded_by_id.values())
        assert _layer_names(reloaded_by_id[smd1_uuid]) == {"Eco1.User"}
        assert _layer_names(reloaded_by_id[pth_uuid]) == set()
        assert reloaded_by_id[pth_uuid].pad_type == PadType.PT_NPTH
        assert reloaded_by_id["22222222-2222-2222-2222-222222222205"].pad_type == PadType.PT_NPTH

        resolved, _, _ = core.reconcile_disabled_pads(board2)
        assert [entry.pad_number for entry in resolved] == ["1", "2", "3", "C1", "M1"]

        # Exercise direct-selection fast path on the visible disabled PTH hole.
        # Headless api-server does not implement GUI selection mutations, so stub
        # get_selection() to return the reloaded disabled PTH pad.
        monkeypatch.setattr(board2, "get_selection", lambda: [reloaded_by_id[pth_uuid]])
        selected_pads, _ = core.get_selected_pads_and_footprints(board2)
        assert [pad.id.value for pad in selected_pads] == [pth_uuid]
        pth_enable = core.enable_pads(board2, selected_pads, allow_untracked=True)
        assert pth_enable.changed_count == 1
        assert not pth_enable.warnings

        # Restore remaining pads using pad-number ranges and names.
        rest_enable = core.enable_pads_by_number(board2, "1-2, C1, M1", footprint_refs=["U1"])
        assert rest_enable.changed_count == 4
        assert not rest_enable.warnings

        restored_by_num = {pad.number: pad for pad in board2.get_pads()}
        assert _layer_names(restored_by_num["1"]) == {"F.Cu", "F.Mask", "F.Paste", "Eco1.User"}
        assert restored_by_num["1"].net.name == "SIG_A"
        assert restored_by_num["1"].symbol_pin.name == "IO1"
        assert restored_by_num["1"].symbol_pin.type == base_types_pb2.ElectricalPinType.EPT_BIDIRECTIONAL
        assert _layer_names(restored_by_num["2"]) == {"B.Cu", "B.Mask", "B.Paste"}
        assert restored_by_num["3"].pad_type == PadType.PT_PTH
        assert _layer_names(restored_by_num["3"]) == orig_pth_layers
        assert restored_by_num["3"].net.name == "SIG_A"
        assert restored_by_num["3"].symbol_pin.name == "TH1"
        assert restored_by_num["3"].padstack.drill.diameter.x == 900_000
        assert _layer_names(restored_by_num["C1"]) == {"F.Cu", "F.Mask", "F.Paste"}
        stack_pad = restored_by_num["M1"]
        assert stack_pad.pad_type == PadType.PT_PTH
        assert _layer_names(stack_pad) == orig_stack_layers
        assert stack_pad.padstack.type == PadStackType.PST_CUSTOM
        stack_shapes = {
            canonical_name(cl.layer): (cl.shape, cl.size.x, cl.size.y)
            for cl in stack_pad.padstack.copper_layers
        }
        assert stack_shapes["F.Cu"] == (3, 2_200_000, 1_100_000)
        assert stack_shapes["B.Cu"] == (2, 1_600_000, 1_600_000)

        # Plugin embedded state file removed cleanly; unrelated user file preserved.
        final_names = _embedded_file_names(board2)
        assert core.STATE_EMBEDDED_FILENAME not in final_names
        assert final_names == ["user_note.txt"]

        board2.save()

    saved_sexpr = pcb_path.read_text(encoding="utf-8")
    assert "(primitives" in saved_sexpr and "(gr_line" in saved_sexpr
    assert core.STATE_EMBEDDED_FILENAME not in saved_sexpr


@pytest.mark.skipif(not _docker_available(), reason=f"{KICAD_11_IMAGE} Docker image not available")
def test_kicad11_duplicate_pads_and_footprint_flip(tmp_path: Path) -> None:
    """Verify duplicate GND pads and flipping a footprint while a pad is disabled."""
    board_sexpr = """(kicad_pcb
	(version 20260206)
	(generator "pcbnew")
	(generator_version "10.0")
	(general (thickness 1.6))
	(layers
		(0 "F.Cu" signal)
		(2 "B.Cu" signal)
		(13 "F.Paste" user)
		(15 "B.Paste" user)
		(1 "F.Mask" user)
		(3 "B.Mask" user)
		(25 "Edge.Cuts" user)
	)
	(net 0 "")
	(net 1 "GND")
	(footprint "Test:J1"
		(layer "F.Cu")
		(uuid "aaaa1111-1111-1111-1111-111111111111")
		(at 10 10)
		(property "Reference" "J1"
			(at 0 -3 0)
			(layer "F.SilkS")
			(uuid "aaaa1111-1111-1111-1111-111111111112")
			(effects (font (size 1 1)))
		)
		(pad "GND" smd rect (at 0 0) (size 1.5 1.0) (layers "F.Cu" "F.Mask" "F.Paste") (net 1 "GND") (uuid "bbbb1111-1111-1111-1111-111111111101"))
		(pad "GND" smd rect (at 4 0) (size 1.5 1.0) (layers "F.Cu" "F.Mask" "F.Paste") (net 1 "GND") (uuid "bbbb1111-1111-1111-1111-111111111102"))
	)
	(footprint "Test:R1"
		(layer "F.Cu")
		(uuid "cccc1111-1111-1111-1111-111111111111")
		(at 25 10)
		(property "Reference" "R1"
			(at 0 -3 0)
			(layer "F.SilkS")
			(uuid "cccc1111-1111-1111-1111-111111111112")
			(effects (font (size 1 1)))
		)
		(pad "1" smd rect (at 0 0) (size 1.2 0.8) (layers "F.Cu" "F.Mask" "F.Paste") (uuid "dddd1111-1111-1111-1111-111111111101"))
	)
)
"""
    (tmp_path / "dup_flip.kicad_pcb").write_text(board_sexpr, encoding="utf-8")

    with KiCad11Server(tmp_path, "dup_flip.kicad_pcb") as kicad:
        board = kicad.get_board()
        by_id = {pad.id.value: pad for pad in board.get_pads()}
        gnd_a = "bbbb1111-1111-1111-1111-111111111101"
        gnd_b = "bbbb1111-1111-1111-1111-111111111102"
        r1_p1 = "dddd1111-1111-1111-1111-111111111101"

        summary = core.disable_pads(board, [by_id[gnd_a], by_id[gnd_b], by_id[r1_p1]])
        assert summary.changed_count == 3

        # Flip R1 to the back side while pad 1 is disabled.
        fp_r1 = next(fp for fp in board.get_footprints() if fp.reference_field.text.value == "R1")
        board.flip_items([fp_r1])
        board.save()

    with KiCad11Server(tmp_path, "dup_flip.kicad_pcb") as kicad2:
        board2 = kicad2.get_board()
        resolved, _, _ = core.reconcile_disabled_pads(board2)
        assert len(resolved) == 3
        r1_entry = next(item for item in resolved if item.footprint_ref == "R1")
        assert r1_entry.footprint_was_flipped is True

        # Restore GND pad A independently by live reference.
        gnd_a_entry = next(item for item in resolved if item.pad.id.value == gnd_a)
        assert core.enable_pads(board2, [gnd_a_entry.pad]).changed_count == 1
        remaining, _, _ = core.reconcile_disabled_pads(board2)
        assert {item.pad.id.value for item in remaining} == {gnd_b, r1_p1}

        # Restore GND pad B by name, then R1 pad 1 (must land on B.Cu/B.Mask/B.Paste).
        assert core.enable_pads_by_number(board2, "GND", footprint_refs=["J1"]).changed_count == 1
        assert core.enable_pads_by_number(board2, "1", footprint_refs=["R1"]).changed_count == 1

        by_id_after = {pad.id.value: pad for pad in board2.get_pads()}
        assert by_id_after[r1_p1].number == "1"
        assert _layer_names(by_id_after[r1_p1]) == {"B.Cu", "B.Mask", "B.Paste"}
        assert by_id_after[gnd_b].number == "GND"
        assert by_id_after[gnd_b].net.name == "GND"
        assert core.STATE_EMBEDDED_FILENAME not in _embedded_file_names(board2)


@pytest.mark.skipif(not _docker_available(), reason=f"{KICAD_11_IMAGE} Docker image not available")
def test_kicad11_reconciliation_untracked_and_legacy_swig_migration(tmp_path: Path) -> None:
    """Verify stale pruning, re-annotation, untracked recovery, and legacy SWIG property load."""
    legacy_payload = {
        "schema_version": 1,
        "pads": {
            "22222222-2222-2222-2222-222222222201": {
                "pad_uuid": "22222222-2222-2222-2222-222222222201",
                "footprint_uuid": "11111111-1111-1111-1111-111111111111",
                "footprint_ref": "U1",
                "pad_number": "1",
                "footprint_flipped": False,
                "fp_rel_pos_nm": [0, 0],
                "pad_attribute": 1,
                "original_layers": ["F.Cu", "F.Mask", "F.Paste"],
                "removed_layers": ["F.Cu", "F.Mask", "F.Paste"],
                "net_name": "SIG_A",
                "pin_function": "IO1",
                "pin_type": "bidirectional",
            },
            "99999999-9999-9999-9999-999999999999": {
                "pad_uuid": "99999999-9999-9999-9999-999999999999",
                "footprint_uuid": "88888888-8888-8888-8888-888888888888",
                "footprint_ref": "U_DELETED",
                "pad_number": "1",
                "footprint_flipped": False,
                "fp_rel_pos_nm": [0, 0],
                "pad_attribute": 1,
                "original_layers": ["F.Cu", "F.Mask", "F.Paste"],
                "removed_layers": ["F.Cu", "F.Mask", "F.Paste"],
                "net_name": "",
                "pin_function": "",
                "pin_type": "",
            },
        },
    }
    escaped_json = json.dumps(legacy_payload, separators=(",", ":")).replace("\\", "\\\\").replace('"', '\\"')
    legacy_sexpr = f"""(kicad_pcb
	(version 20260206)
	(generator "pcbnew")
	(generator_version "10.0")
	(general (thickness 1.6))
	(layers
		(0 "F.Cu" signal)
		(2 "B.Cu" signal)
		(13 "F.Paste" user)
		(15 "B.Paste" user)
		(1 "F.Mask" user)
		(3 "B.Mask" user)
		(25 "Edge.Cuts" user)
	)
	(property "disable_pad.disabled_pads.v1" "{escaped_json}")
	(net 0 "")
	(net 1 "SIG_A")
	(footprint "Test:FP"
		(layer "F.Cu")
		(uuid "11111111-1111-1111-1111-111111111111")
		(at 10 10)
		(property "Reference" "U12"
			(at 0 -3 0)
			(layer "F.SilkS")
			(uuid "11111111-1111-1111-1111-111111111112")
			(effects (font (size 1 1)))
		)
		(pad "" smd rect (at 0 0) (size 1.2 0.8) (layers) (uuid "22222222-2222-2222-2222-222222222201"))
		(pad "" smd rect (at 4 0) (size 1.2 0.8) (layers) (uuid "22222222-2222-2222-2222-222222222202"))
		(pad "" np_thru_hole circle (at 8 0) (size 3.0 3.0) (drill 3.0) (layers) (uuid "22222222-2222-2222-2222-222222222203"))
	)
)
"""
    (tmp_path / "legacy.kicad_pcb").write_text(legacy_sexpr, encoding="utf-8")

    with KiCad11Server(tmp_path, "legacy.kicad_pcb") as kicad:
        board = kicad.get_board()
        # Re-annotated U1 -> U12 kept, deleted U_DELETED pruned, persisted to embedded file.
        resolved, active_records, did_change = core.reconcile_disabled_pads(board, persist_cleanup=True)
        assert did_change is True
        assert len(resolved) == 1
        assert resolved[0].footprint_ref == "U12"
        assert resolved[0].pad_number == "1"
        assert list(active_records.keys()) == ["22222222-2222-2222-2222-222222222201"]
        assert core.STATE_EMBEDDED_FILENAME in _embedded_file_names(board)

        # Untracked scan finds pad ...02 and ignores NPTH mounting hole ...03.
        untracked = core.find_untracked_disabled_pads(board, set(active_records.keys()))
        assert [entry.pad.id.value for entry in untracked] == ["22222222-2222-2222-2222-222222222202"]

        # Enable legacy pad + untracked pad.
        summary = core.enable_pads(board, [resolved[0].pad, untracked[0].pad], allow_untracked=True)
        assert summary.changed_count == 2
        by_id = {pad.id.value: pad for pad in board.get_pads()}
        assert by_id["22222222-2222-2222-2222-222222222201"].number == "1"
        assert by_id["22222222-2222-2222-2222-222222222201"].net.name == "SIG_A"
        assert (
            by_id["22222222-2222-2222-2222-222222222201"].symbol_pin.type
            == base_types_pb2.ElectricalPinType.EPT_BIDIRECTIONAL
        )
        assert _layer_names(by_id["22222222-2222-2222-2222-222222222202"]) == {
            "F.Cu",
            "F.Mask",
            "F.Paste",
        }


@pytest.mark.skipif(not _docker_available(), reason=f"{KICAD_11_IMAGE} Docker image not available")
def test_kicad11_gerbers_and_drc(tmp_path: Path) -> None:
    """Confirm disabled SMD/PTH pads vanish from all 6 Gerbers and DRC runs cleanly."""
    gerber_board_sexpr = """(kicad_pcb
	(version 20260206)
	(generator "pcbnew")
	(generator_version "10.0")
	(general (thickness 1.6))
	(layers
		(0 "F.Cu" signal)
		(2 "B.Cu" signal)
		(13 "F.Paste" user)
		(15 "B.Paste" user)
		(1 "F.Mask" user)
		(3 "B.Mask" user)
		(25 "Edge.Cuts" user)
	)
	(net 0 "")
	(net 1 "VCC")
	(gr_rect
		(start 0 0)
		(end 30 30)
		(stroke (width 0.1) (type solid))
		(fill no)
		(layer "Edge.Cuts")
		(uuid "00000000-0000-0000-0000-000000000077")
	)
	(footprint "Test:U1"
		(layer "F.Cu")
		(uuid "eeee1111-1111-1111-1111-111111111111")
		(at 15 15)
		(property "Reference" "U1"
			(at 0 -4 0)
			(layer "F.SilkS")
			(uuid "eeee1111-1111-1111-1111-111111111112")
			(effects (font (size 1 1)))
		)
		(pad "1" smd rect (at 0 0) (size 2.0 1.0) (layers "F.Cu" "F.Mask" "F.Paste") (net 1 "VCC") (uuid "ffff1111-1111-1111-1111-111111111101"))
		(pad "2" thru_hole circle (at 5 0) (size 2.0 2.0) (drill 0.9) (layers "*.Cu" "*.Mask") (net 1 "VCC") (uuid "ffff1111-1111-1111-1111-111111111102"))
	)
)
"""
    (tmp_path / "board_disabled.kicad_pcb").write_text(gerber_board_sexpr, encoding="utf-8")
    (tmp_path / "gerbers_disabled").mkdir()
    (tmp_path / "gerbers_enabled").mkdir()

    with KiCad11Server(tmp_path, "board_disabled.kicad_pcb") as kicad:
        board = kicad.get_board()
        summary = core.disable_pads(board, board.get_pads())
        assert summary.changed_count == 2
        board.save()

    # Copy saved disabled board and re-enable inside a fresh KiCad 11 server.
    shutil.copy2(tmp_path / "board_disabled.kicad_pcb", tmp_path / "board_enabled.kicad_pcb")
    with KiCad11Server(tmp_path, "board_enabled.kicad_pcb") as kicad2:
        board2 = kicad2.get_board()
        enable_summary = core.enable_pads_by_number(board2, "1-2", footprint_refs=["U1"])
        assert enable_summary.changed_count == 2
        board2.save()

    for pcb_name, out_name in (
        ("board_disabled.kicad_pcb", "gerbers_disabled"),
        ("board_enabled.kicad_pcb", "gerbers_enabled"),
    ):
        result = _run_kicad11_cli(
            tmp_path,
            [
                "pcb",
                "export",
                "gerbers",
                "--layers",
                "F.Cu,B.Cu,F.Mask,B.Mask,F.Paste,B.Paste",
                "--output",
                f"/work/{out_name}",
                f"/work/{pcb_name}",
            ],
        )
        assert result.returncode == 0, result.stderr

    expected_enabled_flash = {
        "F_Cu.gtl": True,
        "B_Cu.gbl": True,
        "F_Mask.gts": True,
        "B_Mask.gbs": True,
        "F_Paste.gtp": True,
        "B_Paste.gbp": False,
    }
    for suffix, expect_enabled in expected_enabled_flash.items():
        disabled_files = list((tmp_path / "gerbers_disabled").glob(f"*{suffix}"))
        enabled_files = list((tmp_path / "gerbers_enabled").glob(f"*{suffix}"))
        assert len(disabled_files) == 1
        assert len(enabled_files) == 1
        assert "D03*" not in disabled_files[0].read_text(encoding="utf-8"), (
            f"Unexpected flash in {disabled_files[0]}"
        )
        assert ("D03*" in enabled_files[0].read_text(encoding="utf-8")) is expect_enabled, (
            f"Unexpected flash state in {enabled_files[0]}"
        )

    drc_result = _run_kicad11_cli(
        tmp_path,
        [
            "pcb",
            "drc",
            "--format",
            "json",
            "--output",
            "/work/drc.json",
            "/work/board_disabled.kicad_pcb",
        ],
    )
    assert drc_result.returncode == 0, drc_result.stderr
    drc_report = json.loads((tmp_path / "drc.json").read_text(encoding="utf-8"))
    assert "violations" in drc_report
    assert "unconnected_items" in drc_report
