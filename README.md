# KiCad Disable Pad / Enable Pad Plugin

> [!WARNING]
> This plugin was vibe-coded with minimal practical testing. Keep backups or version control of your `.kicad_pcb` files and carefully inspect generated Gerbers, drill files, and DRC output before sending boards to fabrication.

A **KiCad IPC API** plugin (`kicad-python` / `kipy` + `plugin.json`) that should work with **KiCad 11+** (and also works with KiCad 10.0.7+), with zero legacy SWIG (`pcbnew`) or `wxPython` dependencies. Interactive dialogs use Python's standard-library `tkinter`.

It provides two toolbar/menu actions:

- **Disable Pad** — removes selected pad(s) from every copper (`*.Cu`), solder paste (`F.Paste`, `B.Paste`), and solder mask (`F.Mask`, `B.Mask`) layer inside a native Undo commit while saving a reversible snapshot inside the board file.
- **Enable Pad** — restores previously disabled pad(s) to their exact original layers, pad type, pad number, net name, and symbol pin metadata, either immediately from the current selection or via an interactive dialog with footprint filtering, pad-number / range entry, and board highlighting.


https://github.com/user-attachments/assets/9a7391f3-0a6f-4eb2-973c-f7163aed91a8


## Compatibility

- Should work with **KiCad 11+** (verified end-to-end against **KiCad 11.0.0-rc1** via `kicad/kicad:11.0.0-rc1` `kicad-cli api-server`, Gerber export, and DRC). KiCad 10.0.7+ also supports the same IPC API features.
- Requires **Python 3.10+** (with standard-library `tkinter`) and `kicad-python>=0.9.0` (installed automatically by KiCad into the plugin's virtual environment from `disable_pad/requirements.txt`).
- Older boards containing legacy SWIG-plugin metadata (`(property "disable_pad.disabled_pads.v1" ...)`) are still read and restorable automatically.

## Installation

1. Enable the IPC API server in KiCad: **Preferences → Plugins → Enable KiCad API**.
2. Clone this repository and copy or symlink the `disable_pad/` directory into KiCad's IPC `plugins/` folder (note: `plugins/`, not the legacy `scripting/plugins/` folder):
   - **Linux:** `~/.local/share/kicad/<version>/plugins/disable_pad`
   - **macOS:** `~/Documents/KiCad/<version>/plugins/disable_pad`
   - **Windows:** `%USERPROFILE%\Documents\KiCad\<version>\plugins\disable_pad`

   Example (Linux symlink — replace `11.0` with your KiCad `<major.minor>` version):

   ```bash
   git clone https://github.com/jeffc/kicad-disable-pad.git
   ln -s "$(pwd)/kicad-disable-pad/disable_pad" ~/.local/share/kicad/11.0/plugins/disable_pad
   ```
3. In KiCad's PCB Editor, run **Tools → External Plugins → Refresh Plugins** (or restart KiCad). Both **Disable Pad** and **Enable Pad** appear under **Tools → External Plugins** and as toolbar buttons.
4. Optional: bind hotkeys under **Preferences → Preferences → Hotkeys** by searching for `Disable Pad` and `Enable Pad`.

## Usage

### Disabling pads

- **Direct selection:** Select one or more pads on the PCB and run **Disable Pad**. Their copper, paste, and mask layers are removed inside a single Undo (`Ctrl+Z`) step.
- **Footprint or no selection:** Run **Disable Pad** with a footprint (or nothing) selected to open a picker dialog supporting footprint filtering, pad-number lists/ranges (e.g., `1, 3-5, A3, GND`), multi-select, and **Locate**.
- Mechanical `NPTH` mounting holes are skipped automatically.

### Re-enabling pads

- **Direct selection:** If a disabled pad is selected (for example a disabled PTH pad whose unplated drill hole remains clickable, or any pad located via KiCad's Search panel), run **Enable Pad** to restore it immediately.
- **Dialog / by pad number:** Because disabled SMD pads have no visible canvas layers, running **Enable Pad** without a disabled pad selected opens the **Enable Disabled Pad(s)** dialog:
  - Filter by **Footprint** (pre-selected automatically if you selected a footprint first).
  - Type pad number(s) or ranges in **Pad number(s)** (e.g. `1`, `1, 3, 5`, `1-4`, `A3`) and press **Enter** to restore matching rows immediately.
  - Highlight rows and click **Locate** (or double-click) to select that pad (or parent footprint for invisible SMD pads) on the board.
  - If any non-NPTH pads were stripped of copper/paste/mask outside the plugin, toggle **Show untracked pad(s)** to restore inferred default layers.

## How State Persistence Works

KiCad clears `pad.number` to `""` when saving and reloading a pad with no copper layers, while preserving the pad's UUID, geometry, drill settings, custom primitives, and custom padstack definitions.

Because the IPC API does not expose arbitrary board-level `(property ...)` key/value pairs, this plugin stores a compact JSON snapshot as an embedded file named **`disable_pad_state.json`** (`EmbeddedFileType.EFT_OTHER`, base64-encoded zstd via `kipy.common_types.EmbeddedFile`):

- Survives full save/reload, footprint re-annotation, and major KiCad upgrades.
- Leaves all unrelated embedded files untouched and removes `disable_pad_state.json` cleanly once the last disabled pad is restored.
- Stores each pad's canonical layer names (`kipy.util.board_layer.canonical_name`), original `PadType`, outer-layer mask/paste modes, net name, and symbol pin metadata.
- Tracks whether the footprint was on `B.Cu` when disabled; if the footprint is later flipped to the opposite side before re-enabling, standard front/back layers are mirrored automatically.
- Updates pads through their parent `FootprintInstance` (working around KiCad 11.0.0-rc1's `api-server` silently dropping direct `update_items([pad])` calls on footprint pads) and groups changes inside `begin_commit()` / `push_commit()` so Undo (`Ctrl+Z`) works cleanly.
- Conservatively re-keys a record if a pad UUID changed and a single unambiguous empty-layer pad exists at the same unrotated footprint-relative position with a compatible pad type.
- Transparently reads legacy SWIG plugin metadata (`(property "disable_pad.disabled_pads.v1" ...)`) if present.

## Notes & Caveats

- **Through-hole (`PTH`) pads:** KiCad (verified on KiCad 11.0.0-rc1) forcibly re-populates copper layers on `PT_PTH` pads with empty layer lists during board load and Gerber export. Disabling a `PTH` pad strips all copper, paste, and mask layers and temporarily switches it to `np_thru_hole` (`PT_NPTH`), leaving drill geometry, shape, size, and `PST_CUSTOM` padstacks intact and keeping the unplated hole visible and selectable on canvas. Running **Enable Pad** restores `PT_PTH`, original layers, pad number, net, and symbol pin metadata. (If you also need to suppress the drill hole itself, edit or delete the drill manually.)
- **Update PCB from Schematic / Update Footprint from Library:** Updating footprints from library can overwrite pad layer definitions back to library defaults; stale metadata is pruned automatically on the next reconciliation.
- **Duplicate pad numbers:** Each disabled pad is keyed by its UUID, so multiple pads sharing a name (e.g., two `"GND"` pads) can be disabled and restored independently or together.
- **Undo note:** Pad edits are committed inside a single Undo step via `begin_commit()` / `push_commit()`; embedded-file metadata updates run immediately after the commit succeeds, and stale metadata is automatically reconciled if you undo a disable/enable action.

## Development & Tests

Regenerate toolbar icons (requires Pillow):

```bash
python3 scripts/generate_icons.py
```

Validate the IPC plugin manifest:

```bash
python3 -m kipy.packaging validate disable_pad
```

Run the test suite against real **KiCad 11.0.0-rc1** (requires Docker and `kicad/kicad:11.0.0-rc1`):

```bash
uv venv .venv
uv pip install --python .venv/bin/python "kicad-python>=0.9.0" pytest pillow
docker pull kicad/kicad:11.0.0-rc1
.venv/bin/pytest -v tests/test_disable_pad.py
```
