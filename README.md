# Mask fixer

A small desktop tool for correcting **segmentation masks by hand** before they are used to train
a model. It opens a folder of microscopy images with their auto-generated masks, lets you paint
over the mistakes, and writes the corrected mask out next to the rest of the plate.

The point of the tool is **flow**: one window stays open for the whole plate, and the images
around the one you are on are already in memory, so moving to the next well is a keystroke
rather than a reload.

![The Mask fixer window on one well of a plate](docs/mask_fixer_window.png)

---

## Background: what this is for

The work downstream of this app is a model that finds fluorescent marker regions in images of
multi-well plates. Each field of view is stored as a pair of PNGs:

```
Fluorescent_markers_008-1/
├── A1_UVex_0_img.png      the raw image (512 x 512)
├── A1_UVex_0_mask.png     the model's initial guess (the thing you fix here)
├── A1_UVex_1_img.png
├── A1_UVex_1_mask.png
└── ...
```

The initial guess is usually close but not trustworthy. In the sample plate that ships in this
folder, **three of the fifteen masks are completely empty** and the rest pick up blobs in the
wrong places. Training on those masks teaches the model the wrong thing, so a human has to walk
the plate well by well and fix each mask.

That is a repetitive job, and the version this tool grew out of made it slower than it needed to
be: it opened a fresh window per image and tore the whole thing down again on *Next*. Mask fixer
keeps the window, the layout and the neighbouring images warm instead.

What a correction looks like — the model's guess on the left, after a few brush strokes on the
right:

![Initial guess and the same well after painting](docs/before_after.png)

---

## Running it

```bash
python Mask_fixer_app.py
```

That uses the two paths at the top of the script:

```python
output_path = 'exported_masksF8'            # corrected masks are written here
path_to_images = 'Fluorescent_markers_008-1'  # the plate to work through
```

To point it somewhere else without editing the file:

```bash
python -c "import Mask_fixer_app as M; M.main('Fluorescent_markers_008-1', 'exported_masksF8')"
```

Requirements: Python 3 with `tkinter`, plus `Pillow`, `numpy`, `torch`, `kornia`, `natsort` and
`opencv-python`. `Isolate Largest` runs through torch, so a GPU is used if one is present but is
not required.

### Where it starts

On launch it opens at **where you left off**, decided in this order:

1. the image remembered for this folder in `.mask_fixer_state.json` (a few lines next to the
   script),
2. otherwise the first image that has no corrected mask in the export folder yet,
3. otherwise the first image.

The resume file stores the image *name*, not a number, so adding or removing images from a plate
does not send you to the wrong well. Delete the file to start clean. It may also hold entries for
folders that are no longer here — those are ignored.

---

## The window

| Panel | What it is |
|---|---|
| **Editable Overlay** (middle, large) | the image with your mask painted over it in green. **This is where you draw.** |
| **Updating Mask** (bottom left) | the raw black-and-white mask as it currently stands. A view, not an editing surface. |
| **Original Image** (middle left) | the unmodified input. |
| **Filtered Image** (top left) | the same field with the red and green channels summed and stretched to the full range — the contrast the masks were originally drawn against. |
| **Baseline mask (initial guess)** (top right) | the untouched mask from disk, so you can see what you changed. |

The green wash is blended over the original image. Set `OVERLAY_BASE = "mod"` at the top of the
script to blend it over the filtered image instead.

Hovering either panel shows the same pointer position on both: a red circle is the footprint the
brush will actually paint, a cyan crosshair is the exact point, and the crosshair is mirrored onto
the other panel so you always know where a small brush is landing on the full-size image.

---

## Editing

![The control row, with its shortcuts on the labels](docs/button_row.png)

| Key | Button | Effect |
|---|---|---|
| `Q` | Black | erase, 25 px brush |
| `G` | Large Black | erase, 200 px brush |
| `E` | White | add, 25 px brush |
| — | Isolate Largest | keep only the largest connected blob (throw away specks) |
| `R` | Reset | discard the edits and go back to the baseline mask |
| `S` | Save | write this mask to the export folder |
| `A` / `←` | Prev | previous image |
| `D` / `→` | Next | next image; on the last one the button reads **Finish** |
| `Ctrl+S` | — | same as `S` |
| `F11` | — | re-fit the window to the screen |

Shortcuts are plain letters bound on the whole window, listed in the `HOTKEYS` dict at the top of
the script — delete a line to switch one off. They are ignored while you are typing in the jump
box. Quit deliberately has no letter key.

The button of the brush you are currently holding is drawn sunken, so the active tool is visible
after using the keyboard.

**Nothing is lost silently.** Leaving an image with unsaved edits — by Next, Prev, Jump or the
window's own close button — asks *Yes* (save and continue), *No* (continue without saving) or
*Cancel* (stay). Unsaved edits also survive a round trip through memory, so you can jump away and
back without losing work.

---

## Flipping through a plate: prefetching

The one setting that controls this is at the top of the script:

```python
PREFETCH_N = 10
```

The current image, the 10 images after it and the 10 before it are held in RAM (up to 21 at a
time); anything further out is dropped. So the previous 10 wells stay available for reference and
the next 10 are already loaded when you ask for them. Raising the number costs only memory: each
slot is a few MB of decoded image data (the files themselves are a few hundred KB), so a full
window of 21 is roughly 40–70 MB.

Measured on this machine with a 1167 px panel: a hop with the cache warm takes a **median of
68 ms**, the same hop with the cache emptied (files re-read from disk) takes **178 ms**.

You can also jump straight to any well with the **Jump to image** box in the bottom right. It
accepts the well name (`A1_UVex_0`), a 1-based position (`11` or `#11`), or any unique fragment of
a name (`UVex_0`). Names that already have a saved mask are marked `[saved]`. An ambiguous
fragment is refused rather than guessed.

---

## Output

Saving writes one grayscale PNG per image into the export folder, named after the mask file:

```
exported_masksF8/A1_UVex_0_mask.png
```

255 is marker, 0 is background. This is the mask that was saved from the screenshot above — the
erased notch at the top and the five added dots are all there:

![A corrected mask as it leaves the app](docs/saved_mask.png)

One thing to know: masks are saved at **942 x 942**, the tool's working resolution, while the
source images in this plate are **512 x 512**. That size is deliberate — it is what earlier
versions produced, so old exports and new ones line up — but downstream code must resize one or
the other before comparing them.

---

## Layout behaviour

The window sizes itself from the screen rather than from fixed pixel sizes, and it is fitted
inside the Windows **work area**, so the button row is never hidden under the taskbar. The window
cannot be dragged wider or taller than the usable screen, and on a screen too small for the
comfortable panel sizes the pictures shrink instead of the buttons disappearing. `F11` re-runs the
fit, which is useful after moving the window to a different monitor.

The right-hand column holds only the baseline mask, which is why there is empty space below it in
the screenshot above.

---

## Repository layout

| Path | What it is |
|---|---|
| `Mask_fixer_app.py` | the whole application: loader, panel/widget code, run loop |
| `CHANGES.md` | the history of every change made to it, with the reasoning |
| `docs/` | the screenshots used on this page (regenerated by `_dev/capture_readme.py`) |
| `Fluorescent_markers_008-1/` | a sample plate: 15 `_img` / `_mask` pairs |
| `exported_masksF8/` | the default export folder — corrected masks land here |
| `exported_masks/` | masks saved by earlier runs, kept for reference |
| `.mask_fixer_state.json` | the resume file (where you left off, per folder) |
| `_dev/` | test harnesses and probes, described below |

### Checks

Everything under `_dev/` drives the real app with a real window; none of them touch your export
folder or your resume file, because they use throwaway copies under `_dev/`.

```bash
python _dev/smoke_features.py      # 48 checks: painting, cursor, isolate, reset, save,
                                   # jump parsing, hotkeys, resize, navigation, quit
python _dev/smoke_run_round6.py    # walks a plate in ONE window, checking nothing is clipped
python _dev/smoke_persistent.py    # the navigation loop itself: one window, cache window, quit
python _dev/smoke_finish.py        # "Finish" on the last image ends the run cleanly
python _dev/smoke_round6.py        # 74 layout checks, including fake laptop and 4K screens
python _dev/negative_control_round6.py  # puts the old sizing code back and confirms the checks
                                       # catch the bugs it used to have
python _dev/capture_readme.py      # regenerates the images on this page
python _dev/probe_screen.py        # how Tk's screen size relates to the Windows work area
python _dev/probe_layout.py        # where the button row actually ends up
python _dev/probe_panels.py        # whether every panel really was drawn
python _dev/wincap_round6.py       # live window capture used for the round-6 evidence
```

---

## Known limitations

- **PNG only**, and the pairing is by filename convention: files containing `_img` are matched
  with files containing `_mask`, both `natsorted`, and the two lists are then paired **by
  position**. That means a well missing one half of its pair is not skipped — it shifts every
  later pairing, so image B gets shown with mask C and a correction saved under the wrong name.
  Keep the folder to complete pairs (verified: removing one `_mask` from a four-field plate
  mis-pairs the remaining fields).
- Masks come out at 942 x 942 even when the input is smaller (see [Output](#output)).
- `Isolate Largest` keeps exactly one blob; if a well genuinely holds two markers you have to fix
  it with the brushes.
- The empty space in the right-hand column is a layout leftover, not a bug — the panel is one
  grid row tall while the middle panel spans five.
- Only one plate can be open at a time (`main()` runs one folder); start a second process for a
  second plate.
