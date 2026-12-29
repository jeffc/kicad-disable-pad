# KiCad Disable Pad / Enable Pad Plugin

> [!WARNING]
> This plugin was vibe-coded with minimal practical testing. Keep backups or version control of your `.kicad_pcb` files and carefully inspect generated Gerbers, drill files, and DRC output before sending boards to fabrication.

A KiCad 10 ActionPlugin that provides two toolbar/menu actions:

- **Disable Pad** — removes selected pad(s) from every copper (`*.Cu`), solder paste (`F.Paste`, `B.Paste`), and solder mask (`F.Mask`, `B.Mask`) layer while saving a reversible snapshot inside the board file.
- **Enable Pad** — restores previously disabled pad(s) to their exact original layers, pad number, net name, pin function, and pin type, either immediately from the current selection or via an interactive dialog with footprint filtering, pad-number / range entry, and viewport focusing.



https://github.com/user-attachments/assets/49493c69-72af-453d-aa35-a0e945111024


## Installation (KiCad 10)

Clone this repository and copy or symlink the `disable_pad/` directory into KiCad 10's user scripting plugins folder:

- **Linux:** `~/.local/share/kicad/10.0/scripting/plugins/disable_pad`
- **macOS:** `~/Documents/KiCad/10.0/scripting/plugins/disable_pad`
- **Windows:** `%USERPROFILE%\Documents\KiCad\10.0\scripting\plugins\disable_pad`

Example (Linux symlink):

```bash
git clone https://github.com/jeffc/kicad-disable-pad.git
ln -s "$(pwd)/kicad-disable-pad/disable_pad" ~/.local/share/kicad/10.0/scripting/plugins/disable_pad
```

To activate it in a running KiCad PCB Editor:

1. Open **Tools → External Plugins → Refresh Plugins**.
2. Both **Disable Pad** and **Enable Pad** appear under **Tools → External Plugins** and as toolbar buttons (if plugin toolbar buttons are enabled).
3. Optional: bind hotkeys under **Preferences → Preferences → Hotkeys** by searching for `Disable Pad` and `Enable Pad`.

## Usage

### Disabling pads

- **Direct selection:** Select one or more pads on the PCB and run **Disable Pad**. Their copper, paste, and mask layers are removed immediately and connectivity/ratsnest is rebuilt.
- **Footprint or no selection:** Run **Disable Pad** with a footprint (or nothing) selected to open a picker dialog supporting footprint filtering, pad-number lists/ranges (e.g., `1, 3-5, A3, GND`), multi-select, and **Locate**.
- Mechanical `NPTH` mounting holes are skipped automatically.

### Re-enabling pads

- **Direct selection:** If a disabled pad is selected (for example a PTH pad whose drill hole is still clickable, or any pad located via KiCad's Search panel), run **Enable Pad** to restore it immediately.
- **Dialog / by pad number:** Because disabled SMD pads have no visible GAL layers on canvas, running **Enable Pad** without a disabled pad selected opens the **Enable Disabled Pad(s)** dialog:
  - Filter by **Footprint** (pre-selected automatically if you selected a footprint first).
  - Type pad number(s) or ranges in **Pad number(s)** (e.g. `1`, `1, 3, 5`, `1-4`, `A3`) and press **Enter** to restore matching rows immediately.
  - Highlight rows and click **Locate** (or double-click) to pan KiCad's view to that pad's footprint/hole.
  - If any non-NPTH pads were stripped of copper/paste/mask outside the plugin, toggle **Show untracked pad(s)** to restore inferred default layers.

## How State Persistence Works

KiCad 10 clears `pad.GetNumber()` to `""` when saving and reloading a pad that has no copper layers (`pad.CanHaveNumber() == False`), while keeping `pad.m_Uuid`, geometry, drill hole, custom primitives, padstack definitions, net, pin function, and pin type intact.

This plugin stores a compact JSON snapshot under the board property `"disable_pad.disabled_pads.v1"` inside the `.kicad_pcb` file:

- Survives full save/reload and footprint re-annotation.
- Stores each pad's canonical `LSET.Name()` layer list plus `FmtHex()` fallback.
- Tracks whether the footprint was flipped when the pad was disabled; if the footprint is later flipped to the opposite side before re-enabling, standard front/back layers are mirrored automatically.
- Restores `SetLayerSet(...)` **before** calling `SetNumber(...)` so KiCad accepts the restored pad number.
- Re-keying conservatively matches an unambiguous empty-layer pad at the same footprint-relative position and pad attribute if a pad UUID changed.
- Deletes stale entries when pads are removed or manually restored, and removes the `"disable_pad.disabled_pads.v1"` property completely when no disabled pads remain.

## Notes & Caveats

- **Through-hole (`PTH`) pads:** Disabling a `PTH` pad strips all copper, paste, and mask layers and temporarily switches the pad attribute to `np_thru_hole` (`PAD_ATTRIB_NPTH`). This prevents KiCad 10 from automatically re-populating copper layers on reload or Gerber export. Its drill geometry, offset, and custom padstack definitions stay intact, the unplated hole remains visible and clickable on canvas, and running **Enable Pad** restores `PAD_ATTRIB_PTH`, the original layers, pad number, and net. (If you also need to suppress the drill hole itself, delete or edit the drill size manually.)
- **Update PCB from Schematic / Update Footprint from Library:** Updating footprints from library can overwrite pad layer definitions back to the library defaults; stale metadata is pruned automatically on the next reconciliation.
- **Duplicate pad numbers:** Each disabled pad is keyed by its UUID, so multiple pads sharing a name (e.g., two `"GND"` pads) can be disabled and restored independently or together.

## Development & Tests

Regenerate toolbar icons (requires Pillow):

```bash
python3 scripts/generate_icons.py
```

Run the test suite (includes real KiCad 10 `pcbnew` save/reload round-trips and `kicad-cli` Gerber/DRC verification):

```bash
pytest -v tests/test_disable_pad.py
```
