"""Mask fixer: hand-correct the automatic segmentation masks before training.

One window stays open for a whole run. Images are flipped through in place, with
the PREFETCH_N fields on each side of the current one held in RAM.

File naming: <Well>_<Excitation>ex_<session>_img.png pairs with the same base
name and _mask (the older L20GREENex_4 spelling without the separator is also
accepted). One well at one session is one field; its excitations are its slices.
They are registered upstream, so by default (FRAMES='all') all of them are one
frame for linked painting and the combined union - nothing is measured, and
nothing in this program ever shifts, warps or resamples your data.

A slice opens from the mask already exported for it when one exists, and from the
model's initial guess when it does not; the baseline panel always shows the guess.

README.md describes how to use it; CHANGES.md is the history of how it got here.

Run:  python Mask_fixer_app.py
"""
import tkinter as tk
from tkinter import messagebox, ttk
from PIL import Image, ImageTk, ImageDraw
import numpy as np
import os, re, time, json, torch, platform, cv2
from natsort import natsorted
from kornia.contrib import connected_components
from pathlib import Path

# Compute device for the "Isolate Largest" operation.
device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
if device.type == 'cpu' and torch.backends.mps.is_available():
    device = torch.device('mps')

# Run defaults (overridable through main()).
output_path = 'exported_masksF10-2'
path_to_images = 'Fluorescence_test_010-2'

# --- Cursor overlay: the brush footprint is drawn in the same colour on the
# --- editable panel and on the mask panel so the two always agree.
BRUSH_PREVIEW_COLOR = "red"     # circle = the footprint the brush will paint
CURSOR_CROSS_COLOR  = "cyan"    # crosshair = the exact pointer position
CURSOR_LINE_WIDTH   = 1
CURSOR_MIN_RADIUS   = 3         # keep small brushes visible on a shrunken panel

# --- The green wash on the middle (editable) panel. The bottom-left panel shows
# --- the raw binary mask. Set OVERLAY_BASE = "mod" to blend over the filtered
# --- image instead of the original.
OVERLAY_COLOR = (0, 255, 0, 255)
OVERLAY_ALPHA = 0.40               # 0.0 = image only, 1.0 = solid green mask
OVERLAY_BASE  = "unmod"            # "unmod" = Original Image, "mod" = Filtered Image

# --- Layout. Every panel is redrawn to fit whatever cell the grid gives it, so
# --- the window is responsive; only the mask's working resolution is fixed.
MASK_NATIVE_SIDE = 942    # exported masks are always 942x942
MIN_BIG_SIDE     = 360    # preferred smallest editable panel (a preference: on a
MIN_SMALL_SIDE   = 150    # preferred smallest side panel, screen too small for
                          # either, the panels shrink rather than clip the buttons)
MAX_UPSCALE      = 3      # never blow a 512 px source up by more than 3x
CHROME_H         = 170    # first guess at label rows + button row; _fit_window()
                          # measures the real height once the widgets exist
DECOR_H          = 40     # title bar + window borders (Tk geometry() excludes them)
EDGE             = 12     # slack kept clear at the edges of the usable screen

SMALL_BRUSH_SIZE = 25     # Black / White brush
LARGE_BRUSH_SIZE = 200    # "Large Black" brush

# --- Resume: a small JSON file remembers which image of which folder you were on.
STATE_FILENAME = '.mask_fixer_state.json'
JUMP_LIST_HEIGHT = 18     # rows shown in the jump-selector drop-down

# --- Shortcuts: plain letters, bound on the toplevel. Remove a line to disable
# --- one. 'q' is the black brush, not quit; Quit deliberately has no letter key.
HOTKEYS = {
    'q': 'black',        # black (erase) brush, small
    'e': 'white',        # white (add) brush, small
    'g': 'large_black',  # Large Black brush
    's': 'save',
    'a': 'prev',
    'd': 'next',         # "Finish" on the last image
    'r': 'reset',
    # multi-spectral only; harmless (and hidden) on a single-channel plate
    'Tab': 'next_channel',   # the next slice of this field
    'v': 'cycle_view',       # channel -> combined -> composite
    'l': 'toggle_linked',    # should one stroke write every slice of this frame?
    't': 'toggle_trust',     # measured mode only: override an inconclusive field
    '1': 'chan1',
    '2': 'chan2',
    '3': 'chan3',
}
HOTKEY_GUARD = 0.20             # seconds; swallows keyboard auto-repeat

# --- How many images to hold in RAM on each side of the current one.
# --- Each slot is a few hundred KB of PIL images plus its mask.
PREFETCH_N = 10

# ---------------------------------------------------------------------------
# Multi-spectral plates. A "field" is one physical spot imaged once per excitation:
#     A1_BLUEex_0_img.png / A1_UVex_0_img.png / A1_GREENex_0_img.png
# are the same specimen under BLUE, UV and GREEN. When (and only when) a folder
# holds more than one excitation for the same field, the editor groups those slices
# into one field: they are navigated as a unit, painted as a unit when they share a
# pixel frame, and a combined (union) mask is written alongside the per-slice masks.
# ---------------------------------------------------------------------------
MULTISPECTRAL = None       # None = detect from the folder; False/True force it
# Which slices of one well+session count as the same view. 'all' (the default) takes the
# acquisition at its word: these plates are registered upstream, before the files ever
# reach this app, so every excitation of a well+session is one frame - linked painting
# and the combined union cover all of them. Nothing is measured and, in either mode,
# nothing is ever resampled: the app can refuse to link two slices, it cannot move a
# pixel of one. Set 'measured' for a plate of unknown provenance, which runs the two
# tests below and only links (and only combines) pairs that pass them.
FRAMES = 'all'
# The two tests used by FRAMES = 'measured'. Neither works alone on these images: phase
# correlation is confident only when the channels carry similar structure, and the
# bright-field shape needs enough signal in both channels to find the field at all.
REG_RESPONSE = 0.50        # phase-correlation confidence needed on its own
REG_SHIFT_PX = 2.0         # ... with a shift no larger than this
REG_DISC_MIN_FRAC = 0.02   # the bright field must cover this fraction to be measurable
REG_DISC_DIST_PX = 12.0    # centres within this and ...
REG_AREA_RATIO = 1.8       # ... areas within this factor are the same view
REG_NEAR_DIST_PX = 30.0    # below this, and with REG_NEAR_RATIO, the pair is "uncertain"
REG_NEAR_RATIO = 2.5
LINKED_PAINT = True        # a stroke also writes the other slices of the same frame
SAVE_COMBINED = True       # also write "<field>_combined.png" (the union of the frame)
COMBINED_SUFFIX = '_combined'
CACHE_BUDGET_MB = 150      # pixel data the prefetch window may hold; PREFETCH_N shrinks
                           # to respect it on plates with many slices
GHOST_COLOR = (255, 0, 255)        # another slice's mask, shown for comparison only
CONTRIBUTED_COLOR = (0, 200, 255)  # what this slice gave to the combined mask

# <well>[_]<CHANNEL>ex_<session>. The underscore between the well and the excitation
# token is optional: this folder set uses L5_BLUEex_4 while older plates were recorded
# as L20GREENex_4 - both mean well L5 / L20, BLUE / GREEN excitation, session 4.
FIELD_RE = re.compile(r'^(?P<well>.+?)_?(?P<chan>[A-Z]{2,})ex_(?P<session>\d+)$')


def hotkey_hint(action):
    """The " (Q)" suffix for a button label, derived from HOTKEYS so the two
    cannot drift apart."""
    for key, value in HOTKEYS.items():
        if value == action:
            return " (%s)" % key.upper()
    return ""


def leave_only_largest_blob(binary_image, device='cpu', num_iterations=1000):
    """Return a 2D uint8 binary tensor with only the largest connected component.

    binary_image: 2D tensor/array of 0/1 values."""
    if not torch.is_tensor(binary_image):
        binary_image = torch.as_tensor(binary_image, dtype=torch.uint8)
    if binary_image.ndim != 2 or binary_image.dtype != torch.uint8:
        raise ValueError("binary_image must be a 2D binary tensor of type torch.uint8.")

    binary_image = binary_image.to(device)
    labels = connected_components(binary_image[None, None].float(),
                                  num_iterations=num_iterations).squeeze(0).squeeze(0)
    unique_labels, counts = torch.unique(labels, return_counts=True)
    counts[unique_labels == 0] = 0          # ignore background
    largest_label = unique_labels[torch.argmax(counts)]
    return (labels == largest_label).to(device)


def find_files(folder_path, file_extension='.png', filter1=None, filter2=None):
    """Recursively list *.png files under folder_path, keeping only paths that
    contain filter1 (if given) and filter2 (if given)."""
    ext = file_extension.lower()
    found = [os.path.join(root, f) for root, _, files in os.walk(folder_path)
             for f in files if f.lower().endswith(ext)]
    if filter1:
        found = [f for f in found if filter1 in f]
    if filter2:
        found = [f for f in found if filter2 in f]
    return found


def normalize(tensor, std_bound=3):
    """Scale a tensor into [0, 1] using mean +/- std_bound standard deviations."""
    mean = tensor.mean()
    std = tensor.std()
    lower = mean - std_bound * std
    if lower < 0:
        lower = 0
    upper = mean + std_bound * std
    return torch.clamp((tensor - lower) / (upper - lower), min=0.0, max=1.0)


def load_image_bundle(path2, path3):
    """Load one image/mask pair: path3 = original image, path2 = mask file.

    Returns the four PIL images the editor needs. They are shared by the prefetch
    cache, so treat them as read-only (the editor copies the mask before editing)."""
    inital_image = cv2.imread(path3)
    # unmod: the red channel, stretched by 5 standard deviations
    temp = normalize(torch.tensor(inital_image)[:, :, 2].to(torch.float32), std_bound=5)
    temp = np.asarray(temp * 255).astype(np.uint8)
    # mod: red + green summed, stretched to full range
    temp2 = torch.tensor(inital_image).to(torch.float32)
    temp2 = (temp2[:, :, 0]) + (temp2[:, :, 1])
    temp2 = np.asarray((temp2 / temp2.max()) * 255).astype(np.uint8)

    return {
        'mask_img': Image.open(path2).convert("L").resize(
            (MASK_NATIVE_SIDE, MASK_NATIVE_SIDE), resample=Image.Resampling.NEAREST),
        'unmod_full': Image.fromarray(temp).convert("RGBA"),
        'mod_full': Image.fromarray(temp2).convert("RGBA"),
        'base_full': Image.open(path2).convert("L"),     # baseline mask, native size
    }


# ---------------------------------------------------------------------------
# Multi-spectral plate model.
#
# A *field* is one physical spot imaged once per excitation, e.g.
#     A1_BLUEex_0_img.png   A1_UVex_0_img.png   A1_GREENex_0_img.png
# (same well, same index, different channel). A plate whose names carry no channel
# token has one field per image and all of this stays inert.
# ---------------------------------------------------------------------------
def parse_field_name(base):
    """'L5_BLUEex_4' or 'L20GREENex_4' -> ('L5', 'BLUE', 4) / ('L20', 'GREEN', 4).
    A plain plate name ('A1_123') -> None."""
    m = FIELD_RE.match(base)
    if not m:
        return None
    return m.group('well'), m.group('chan'), int(m.group('session'))


def base_name(path, kind):
    """The shared part of an image/mask pair: L5_BLUEex_4_mask -> L5_BLUEex_4."""
    stem = Path(path).stem
    suffix = '_' + kind
    return stem[:-len(suffix)] if stem.endswith(suffix) else stem


def pair_by_stem(img_paths, mask_paths):
    """Pair each image with the mask having the SAME base name.

    The old code zipped the two sorted lists by position, which goes wrong as soon
    as one half of a pair is missing: every later image then gets the next field's
    mask and a correction is saved under the wrong name. Returns
    ([(img, mask, base)], unpaired)."""
    by_base = {}
    for p in mask_paths:
        by_base.setdefault(base_name(p, 'mask'), []).append(p)
    pairs, unpaired = [], []
    for p in img_paths:
        hits = by_base.get(base_name(p, 'img'))
        if hits:
            pairs.append((p, hits[0], base_name(p, 'img')))
        else:
            unpaired.append(p)
    used = {m for _, m, _ in pairs}
    unpaired.extend(p for p in mask_paths if p not in used)
    return pairs, unpaired


def build_fields(pairs, multispectral=None):
    """Group pairs into fields and decide the mode.

    Returns (fields, mode); mode is 'spectral' when some field holds more than one
    excitation, else 'single'. A field is one well at one imaging session:

        {'name': 'L5_4', 'label': 'L5 s4', 'well': 'L5', 'session': 4,
         'channels': ['BLUE', 'GREEN', 'UV'], 'trusted': False,
         'files':  {'BLUE': (img_path, mask_path), ...},
         'stems':  {'BLUE': 'L5_BLUEex_4_mask', ...}}

    In 'single' mode each field has exactly one channel, keyed None, labelled with
    the mask-file stem - so the jump selector, the resume file and the exported file
    names behave exactly as they always did."""
    groups, order = {}, []
    for img, msk, base in pairs:
        parsed = parse_field_name(base)
        if parsed is None:
            key, well, chan, session = base, base, None, None
        else:
            well, chan, session = parsed
            key = '%s_%d' % (well, session)
        if key not in groups:
            groups[key] = {'name': key, 'well': well, 'session': session, 'trusted': False,
                           'channels': [], 'files': {}, 'stems': {}}
            order.append(key)
        f = groups[key]
        if chan not in f['channels']:
            f['channels'].append(chan)
        f['files'][chan] = (img, msk)
        f['stems'][chan] = Path(msk).stem
    # Order by the field key, naturally. Keeping insertion order would make the
    # numbering depend on which files happen to exist: if L5_BLUEex_1_mask.png is
    # missing, field L5 s1 first appears at its GREEN slice, which lands late in the
    # list and shifts every "position 4" reference in the title and jump box.
    fields = [groups[k] for k in natsorted(order)]
    spectral = any(len(f['channels']) > 1 for f in fields)
    if multispectral is False:
        spectral = False
    for f in fields:
        if not spectral:
            ch = f['channels'][0]
            f['files'] = {None: f['files'][ch]}
            f['stems'] = {None: f['stems'][ch]}
            f['channels'] = [None]
            # a plain plate keeps its old identity everywhere: the mask-file stem is
            # the name in the jump list and in the resume file, exactly as before
            f['name'] = f['label'] = f['stems'][None]
        else:
            # "<well> s<session>": the number is the imaging session, matching the
            # _N_ in the file names (L5_BLUEex_4 = well L5, BLUE, session 4)
            f['label'] = '%s s%d' % (f['well'], f['session'])
    return fields, ('spectral' if spectral else 'single')


def luminance(path):
    """Contrast-normalised grayscale, for the two registration tests."""
    g = cv2.cvtColor(cv2.imread(path, cv2.IMREAD_COLOR), cv2.COLOR_BGR2GRAY)
    return cv2.normalize(g, None, 0, 255, cv2.NORM_MINMAX).astype(np.float32)


def disc_stats(gray):
    """The bright field of one slice: its centre and area, or None when the channel has
    too little signal for the shape to mean anything (a dark GREEN frame, say)."""
    thr = max(np.percentile(gray, 55), float(gray.mean() + 1.5 * gray.std()))
    b = (gray > thr).astype(np.uint8)
    n, _, st, cents = cv2.connectedComponentsWithStats(b, 8)
    if n < 2:
        return None
    k = 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))
    area = int(st[k, cv2.CC_STAT_AREA])
    if area < REG_DISC_MIN_FRAC * gray.shape[0] * gray.shape[1]:
        return None
    return cents[k], area


def compare_slices(files, a, b):
    """One verdict for one pair of slices: 'yes', 'no' or 'uncertain', with the numbers
    behind it. Either test alone is enough to call the pair one frame; failing both but
    looking close is 'uncertain', which leaves the choice to the operator."""
    ga, gb = luminance(files[a][0]), luminance(files[b][0])
    out = {'phase': None, 'geometry': None, 'verdict': 'no'}
    if ga.shape == gb.shape:
        (dx, dy), conf = cv2.phaseCorrelate(ga, gb)
        out['phase'] = (float(dx), float(dy), float(conf))
        da, db = disc_stats(ga), disc_stats(gb)
        if da and db:
            dist = float(np.hypot(da[0][0] - db[0][0], da[0][1] - db[0][1]))
            ratio = max(da[1], db[1]) / float(min(da[1], db[1]))
            out['geometry'] = (dist, ratio)
            if dist <= REG_DISC_DIST_PX and ratio <= REG_AREA_RATIO:
                out['verdict'] = 'yes'
        if out['phase'] and out['phase'][2] >= REG_RESPONSE and \
                abs(out['phase'][0]) <= REG_SHIFT_PX and abs(out['phase'][1]) <= REG_SHIFT_PX:
            out['verdict'] = 'yes'
        if out['verdict'] == 'no':
            near_geom = out['geometry'] and out['geometry'][0] <= REG_NEAR_DIST_PX \
                and out['geometry'][1] <= REG_NEAR_RATIO
            near_phase = out['phase'] and abs(out['phase'][0]) <= REG_SHIFT_PX \
                and abs(out['phase'][1]) <= REG_SHIFT_PX and out['phase'][2] >= 0.05
            if near_geom or near_phase:
                out['verdict'] = 'uncertain'
    return out


def measure_registration(files):
    """Compare every slice of a field with every other.

    Returns {'pairs': {(a, b): verdict dict}, 'frames': [[ch, ...], ...],
             'uncertain': [(a, b), ...]} - 'frames' lists the groups proven to be the
    same view (largest first) and 'uncertain' lists the pairs that looked close but did
    not pass either test, so the operator can see what was left out and force it in."""
    chans = [c for c in files if c is not None]
    pairs, uncertain = {}, []
    for i in range(len(chans)):
        for j in range(i + 1, len(chans)):
            a, b = chans[i], chans[j]
            v = compare_slices(files, a, b)
            pairs[(a, b)] = v
            if v['verdict'] == 'uncertain':
                uncertain.append((a, b))
    adj = {c: set() for c in chans}
    for (a, b), v in pairs.items():
        if v['verdict'] == 'yes':
            adj[a].add(b)
            adj[b].add(a)
    seen, frames = set(), []
    for c in chans:
        if c in seen:
            continue
        comp, stack = set(), [c]
        while stack:
            x = stack.pop()
            if x in comp:
                continue
            comp.add(x)
            seen.add(x)
            stack.extend(adj[x] - comp)
        frames.append(sorted(comp))
    frames.sort(key=lambda f: (-len(f), f))
    return {'pairs': pairs, 'frames': frames, 'uncertain': uncertain}


def frame_of(reg, channel):
    """The channels sharing `channel`'s pixel frame, itself included."""
    for grp in reg['frames']:
        if channel in grp:
            return grp
    return [channel]


def combined_mask_np(masks):
    """Union of several working masks as one uint8 array (0 / 255)."""
    arrs = [np.asarray(m) for m in masks]
    if not arrs:
        return None
    acc = (arrs[0] > 0).astype(np.uint8) * 255
    for a in arrs[1:]:
        acc |= (a > 0).astype(np.uint8) * 255
    return acc


def mask_edges(mask_np):
    """One-pixel outline of a mask, used to show a *different* channel's mask on the
    panel you are editing without covering the mask you are editing."""
    m = mask_np > 0
    e = np.zeros(m.shape, dtype=bool)
    e[:-1, :] |= (m[:-1, :] != m[1:, :])
    e[1:, :] |= (m[1:, :] != m[:-1, :])
    e[:, :-1] |= (m[:, :-1] != m[:, 1:])
    e[:, 1:] |= (m[:, 1:] != m[:, :-1])
    return e


# ---------------------------------------------------------------------------
# Resume helpers. A run is identified by its image folder and each image by the
# name of its mask file without "_mask.png" (e.g. "A1_123"), which stays valid
# even if images are added or removed later - hence a NAME, not an index.
# ---------------------------------------------------------------------------
def image_names_from(images):
    """The label each image is known by in the jump selector."""
    return [Path(p[1]).stem for p in images]


def field_names(fields):
    """The same idea for a grouped plate: one name per field."""
    return [f['name'] for f in fields]


def saved_names(output_path):
    """Masks already in the export folder. Derived combined masks are excluded: a
    combined file must never make a slice look saved when it is not."""
    try:
        return {Path(f).stem for f in os.listdir(output_path)
                if not Path(f).stem.endswith(COMBINED_SUFFIX)}
    except OSError:
        return set()


def load_state(state_path=STATE_FILENAME):
    """Read the resume file. A missing, locked or corrupt file means "start fresh"."""
    try:
        with open(state_path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(folder, name, state_path=STATE_FILENAME, channel=None):
    """Remember which image of which folder the user was last on. Written through a
    temp file + os.replace so a crash mid-write cannot leave half a file. In
    multi-spectral mode `channel` adds which slice of that field was open."""
    try:
        state = load_state(state_path)
        entry = {'last': str(name),
                 'updated': time.strftime('%Y-%m-%d %H:%M:%S')}
        if channel is not None:
            entry['channel'] = str(channel)
        state[str(folder)] = entry
        tmp = str(state_path) + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
        os.replace(tmp, state_path)
        return True
    except OSError as exc:
        print('warning: could not write %s (%s)' % (state_path, exc))
        return False


def resolve_start_index(names, output_path, folder,
                        state_path=STATE_FILENAME, start_index=None):
    """Which image to open at startup: an explicit start_index, else the remembered
    image for this folder, else the first image without a saved mask, else the first."""
    if not names:
        return 0
    if start_index is not None:
        return max(0, min(int(start_index), len(names) - 1))
    remembered = load_state(state_path).get(str(folder), {}).get('last')
    if remembered in names:
        return names.index(remembered)
    done = saved_names(output_path)
    for k, name in enumerate(names):
        if name not in done:
            return k
    return 0


def resolve_start_slot(fields, output_path, folder,
                       state_path=STATE_FILENAME, start_index=None):
    """Like resolve_start_index but for a grouped plate: returns (slot, channel).

    A resume file written before grouping named a *slice* (A1_UVex_4_mask); that is
    still honoured by mapping the slice back to its field and opening that slice."""
    if not fields:
        return 0, None
    names = field_names(fields)
    remembered = load_state(state_path).get(str(folder), {})
    chan = None
    if start_index is not None:
        slot = max(0, min(int(start_index), len(fields) - 1))
    elif remembered.get('last') in names:
        slot = names.index(remembered['last'])
        chan = remembered.get('channel')
    else:
        last = remembered.get('last')
        slot = None
        for k, f in enumerate(fields):                    # old-style slice name
            if last in f['stems'].values():
                slot, chan = k, [c for c, s in f['stems'].items() if s == last][0]
                break
        if slot is None:
            done = saved_names(output_path)
            slot = next((k for k, f in enumerate(fields)
                         if any(s not in done for s in f['stems'].values())), 0)
    if chan not in fields[slot]['files']:
        chans = list(fields[slot]['files'])
        chan = next((c for c in chans
                     if fields[slot]['stems'][c] not in saved_names(output_path)),
                    chans[0])
    return slot, chan


class Panel:
    """A tk.Canvas plus the bookkeeping to always show an image *fitted* (square,
    centred) into whatever size the window currently gives that canvas."""

    def __init__(self, canvas, cap=0, resample=Image.Resampling.NEAREST):
        self.canvas = canvas
        self.cap = int(cap)              # largest square this panel may ever draw
        self.resample = resample         # how the source is scaled to fit the cell
        self.side = 0                    # side (px) of the square actually displayed
        self.offx = 0                    # left edge of that square inside the canvas
        self.offy = 0                    # top edge of that square inside the canvas
        self.item = None                 # the single canvas image item (never stacked)
        self.tk = None                   # the PhotoImage, kept alive so Tk shows it
        self._region = None              # scratch PhotoImage for partial updates

    def fit(self):
        """Largest square that fits the canvas as it is sized now; 0 if not mapped yet."""
        cw = self.canvas.winfo_width()
        ch = self.canvas.winfo_height()
        if cw <= 1 or ch <= 1:
            self.side = 0
            return 0
        side = min(cw, ch)
        if self.cap:
            side = min(side, self.cap)
        self.side = int(side)
        self.offx = int((cw - self.side) // 2)
        self.offy = int((ch - self.side) // 2)
        return self.side

    def show(self, img, already_sized=False):
        """Display `img` fitted to the canvas. `already_sized` means the caller built
        it at exactly self.side, so it must not be rescaled a second time.

        The PhotoImage is created against this canvas's own interpreter, so a second
        Tk window in the same process (the test harnesses do this) cannot steal it."""
        if self.fit() == 0:
            return False
        if not already_sized and img.size != (self.side, self.side):
            img = img.resize((self.side, self.side), resample=self.resample)
        if self.tk is not None and self.tk.width() == img.size[0] and self.tk.height() == img.size[1]:
            self.tk.paste(img)           # in-place refresh: no new PhotoImage
        else:
            self.tk = ImageTk.PhotoImage(img, master=self.canvas)
        try:
            if self.item is None:
                self.item = self.canvas.create_image(self.offx, self.offy, anchor=tk.NW, image=self.tk)
            else:
                self.canvas.itemconfig(self.item, image=self.tk)
                self.canvas.coords(self.item, self.offx, self.offy)
            self.canvas.tag_lower(self.item)   # markers drawn on top always stay visible
        except tk.TclError:
            return False                 # the window went away mid-render
        return True

    def refresh(self, arr):
        """Push a whole display-sized numpy buffer into the displayed PhotoImage."""
        if self.tk is None or self.side <= 0:
            return False
        self.tk.paste(Image.fromarray(arr))
        return True

    def put_region(self, img, x, y):
        """Blit a small rectangle into the displayed photo *inside Tk* (photo copy
        -to) instead of handing Tk the whole image again.

        A whole-photo push costs ~10 ms per brush dab at an 1102 px panel, which is
        what made painting feel laggy; copying only the brushed square costs under
        2 ms whatever the panel size. Returns False if Tk refused, so the caller can
        fall back to a full refresh."""
        if self.tk is None or self.side <= 0:
            return False
        try:
            w, h = img.size
            if (self._region is None or self._region.width() != w
                    or self._region.height() != h):
                self._region = ImageTk.PhotoImage(img, master=self.canvas)
            else:
                self._region.paste(img)
            self.canvas.tk.call(str(self.tk), 'copy', str(self._region), '-to', int(x), int(y))
            # Tk queues the redisplay as an idle task, and the event queue never goes
            # idle while a mouse button is held down - without this the stroke would
            # only appear when the drag ended.
            self.canvas.update_idletasks()
            return True
        except tk.TclError:
            return False

    # Coordinate mapping goes through normalised 0..1 values, so callers never have
    # to care about the difference between screen px, mask px and source px.
    def to_norm(self, x, y):
        if self.side <= 0:
            return None
        return ((x - self.offx) / float(self.side), (y - self.offy) / float(self.side))

    def from_norm(self, u, v):
        return (self.offx + u * self.side, self.offy + v * self.side)


class ImageEditor:
    """The single editor window.

    Passing `fields` (from `build_fields`) or `images` (the run's full
    [(img_path, mask_path)] list) puts it in persistent mode: Prev/Next/Go/close
    swap the image in place and never close the window. `fields` also enables
    multi-spectral mode when a field holds more than one excitation - a field is one
    navigation step holding one mask per slice, plus the combined (union) mask of the
    slices that share a pixel frame.

    With neither argument the editor shows one image and hands the requested
    direction back to the caller as self.action (probe-script behaviour)."""

    def __init__(self, root, path2, path3, i, export_path, total=None, restored_mask=None,
                 image_names=None, images=None, state_path=STATE_FILENAME, folder=None,
                 fields=None, channel=None, mode=None):
        self.folder = folder
        self.state_path = state_path
        self._bundles = {}                    # slot -> {channel: bundle}
        self._edited = {}                     # slot -> {channel: work-in-progress mask}
        self._dirty_map = {}                  # slot -> set of unsaved channels
        self._reg = {}                        # slot -> registration report

        if fields is not None:
            self.fields = list(fields)
            self.mode = mode or ('spectral' if any(len(f['channels']) > 1
                                                   for f in self.fields) else 'single')
        elif images is not None:
            # one slot per pair, exactly as before; names stay the mask-file stems
            self.fields = [{'name': Path(m).stem, 'label': Path(m).stem,
                            'well': None, 'index': None, 'channels': [None],
                            'files': {None: (img, m)}, 'stems': {None: Path(m).stem}}
                           for img, m in images]
            self.mode = 'single'
        else:
            self.fields = None                # no cache, no grouping: one window, one image
            self.mode = 'single'
        self.channel = channel                # active slice of the current field

        self.mask_size = (MASK_NATIVE_SIDE, MASK_NATIVE_SIDE)

        self.root = root
        self.root.focus_force()
        self._plan_layout()                   # first sizing pass, from the screen

        self.i = i
        self.total = total
        self.export_path = export_path
        self.path2 = path2
        self.path3 = path3
        self.export_name = Path(path2).stem
        # Names of every image in this run, for the jump selector. Without them the
        # selector just offers this one image.
        self.image_names = list(image_names) if image_names else [self.export_name]
        self.action = None                    # 'next' | 'prev' | 'goto' | 'quit' | None
        self.goto_index = None                # requested index for a jump
        self._dirty = False                   # something in this field not yet saved
        self._dirty_channels = set()          # which slices that includes
        self._cursor = None                   # pointer in working-mask px, or None
        self._cursor_from_panel = False       # pointer over the mask panel?
        # Buffers behind the editable panel, all at *display* resolution:
        self.disp_src = None                  # base image (Original / Filtered / composite)
        self.disp_mask = None                 # live mask sampled at display size
        self.disp_img = None                  # what is on screen (base + green wash)
        self._src_cache = None                # base image scaled to the panel size
        self._src_key = 0                     # bumped whenever that base must be rebuilt
        self._slice_cache = {}                # side-cell content for the other slices
        self._pending_render = set()          # one queued re-render per canvas
        self.source_side = 512                # replaced with the real source size below
        # Multi-spectral state: which slice, and what the big panel shows
        self.view = 'channel'                 # 'channel' | 'combined' | 'composite'
        self.linked_paint = LINKED_PAINT      # one stroke writes the whole frame
        self.masks = {}                       # channel -> working mask (PIL, 942)
        self._start = {}                      # channel -> what the slice opened with
        self._start_from = {}                 # export-file stem -> 'exported'/'initial guess'
        self.combined = None                  # union of the frame's masks (PIL, 942)

        self._load_data(i, restored_mask, channel)

        # ---- image panels -------------------------------------------------
        self.frame = tk.Frame(root)
        self.frame.pack(expand=True, fill=tk.BOTH)

        span = 5
        # The three left image rows and the middle column carry all the slack, so a
        # bigger window grows the editable panel most and keeps the thumbnails in step.
        self.frame.grid_columnconfigure(0, weight=0)
        for c in range(1, span + 1):
            self.frame.grid_columnconfigure(c, weight=1)
        self.frame.grid_columnconfigure(span + 1, weight=0)
        self.frame.grid_rowconfigure(0, weight=0)
        for r in range(1, span + 1):
            self.frame.grid_rowconfigure(r, weight=1 if r % 2 else 0)
        self.frame.grid_rowconfigure(span + 1, weight=0)

        # Middle: the base image with the live mask in green. This is the editing surface.
        self.label2 = tk.Label(self.frame, text="Editable Overlay (mask shown in green)")
        self.label2.grid(row=0, column=1, columnspan=span, sticky="nsew")
        self.canvas2 = tk.Canvas(self.frame, width=self.big_side, height=self.big_side,
                                 highlightthickness=0, bd=0)
        self.canvas2.grid(row=1, column=1, sticky="nsew", columnspan=span, rowspan=span)
        # cap keeps a 512 px source from being blown up to an unusable size.
        self.panel_big = Panel(self.canvas2, cap=int(self.source_side * MAX_UPSCALE))
        self.canvas2.bind("<Button-1>", self.paint)
        self.canvas2.bind("<B1-Motion>", self.paint)
        self.canvas2.bind("<ButtonRelease-1>", self.on_stroke_end)
        self.canvas2.bind("<Configure>", self.on_big_resize)
        self.canvas2.bind("<Motion>", self.on_big_motion)
        self.canvas2.bind("<Leave>", self.on_big_leave)

        # Left column: Filtered, Original, then the live mask (a view, not an editing
        # surface, but it mirrors the cursor onto the editable panel).
        self.label1 = tk.Label(self.frame, text="Filtered Image")
        self.label1.grid(row=0, column=0, sticky="nsew")
        self.canvas1 = tk.Canvas(self.frame, width=self.small_side, height=self.small_side,
                                 highlightthickness=0, bd=0)
        self.canvas1.grid(row=1, column=0, sticky="nsew")
        self.panel_filtered = Panel(self.canvas1, cap=self.source_side,
                                    resample=Image.Resampling.LANCZOS)
        self.canvas1.bind("<Configure>", lambda e: self._schedule_render('filtered'))

        self.label3 = tk.Label(self.frame, text="Original Image")
        self.label3.grid(row=2, column=0, sticky="nsew")
        self.canvas3 = tk.Canvas(self.frame, width=self.small_side, height=self.small_side,
                                 highlightthickness=0, bd=0)
        self.canvas3.grid(row=3, column=0, sticky="nsew")
        self.panel_original = Panel(self.canvas3, cap=self.source_side,
                                    resample=Image.Resampling.LANCZOS)
        self.canvas3.bind("<Configure>", lambda e: self._schedule_render('original'))

        self.label4 = tk.Label(self.frame, text="Updating Mask")
        self.label4.grid(row=4, column=0, sticky="nsew")
        self.canvas4 = tk.Canvas(self.frame, width=self.small_side, height=self.small_side,
                                 highlightthickness=0, bd=0)
        self.canvas4.grid(row=5, column=0, sticky="nsew")
        self.panel_mask = Panel(self.canvas4, cap=self.source_side)
        self.canvas4.bind("<Configure>", self.on_panel_resize)
        self.canvas4.bind("<Motion>", self.on_panel_motion)
        self.canvas4.bind("<Leave>", self.on_panel_leave)

        # Right column: the unedited starting point.
        self.label_base = tk.Label(self.frame, text="Baseline mask (initial guess)")
        self.label_base.grid(row=0, column=span + 1, sticky="nsew")
        self.canvas_base = tk.Canvas(self.frame, width=self.small_side, height=self.small_side,
                                     highlightthickness=0, bd=0)
        self.canvas_base.grid(row=1, column=span + 1, sticky="nsew")
        self.panel_base = Panel(self.canvas_base, cap=self.source_side)
        self.canvas_base.bind("<Configure>", lambda e: self._schedule_render('base'))

        # Keep the side columns in proportion to the window: without this a narrow
        # window squeezes the *editable* panel instead of the thumbnails. The
        # requested size only changes when the derived value really moves, so this
        # cannot oscillate.
        self._last_small_request = self.small_side
        self._last_big_request = self.big_side
        self._window_sync_pending = False
        self.root.bind("<Configure>", self.on_window_resize)

        # ---- controls -----------------------------------------------------
        self.control_frame = tk.Frame(root)
        self.control_frame.pack(fill=tk.X)

        # Jump selector, bottom right. Packed side=RIGHT *before* the buttons because
        # pack hands out space in order: the expand=True buttons packed first would
        # take the whole row. It is a combobox, not an OptionMenu, because a real plate
        # has >1000 images - typing "A1_7" beats scrolling a 1000-entry menu.
        self.jump_frame = tk.Frame(self.control_frame)
        self.jump_frame.pack(side=tk.RIGHT, padx=6)
        self.jump_label = tk.Label(self.jump_frame, text="Jump to image:")
        self.jump_label.pack(side=tk.LEFT)
        self.jump_var = tk.StringVar()
        self.jump_box = ttk.Combobox(self.jump_frame, textvariable=self.jump_var,
                                     width=24, height=JUMP_LIST_HEIGHT)
        self.jump_box.pack(side=tk.LEFT, padx=2)
        self.btn_jump = tk.Button(self.jump_frame, text="Go", width=4, command=self.on_jump)
        self.btn_jump.pack(side=tk.LEFT)
        self.jump_status = tk.Label(self.jump_frame, text='', width=9, anchor='w')
        self.jump_status.pack(side=tk.LEFT, padx=(4, 0))
        self.jump_box.bind("<Return>", lambda e: self.on_jump())
        self.jump_box.bind("<<ComboboxSelected>>", lambda e: self.on_jump())

        self.color = "black"
        self.brush_size = SMALL_BRUSH_SIZE

        # Each brush button fixes its own size, so a "Large Black" click cannot leave
        # the small buttons painting with the 200 px swatch.
        self.btn_large_black = tk.Button(self.control_frame,
                                         text="Large Black" + hotkey_hint('large_black'),
                                         command=self.set_large_black)
        self.btn_large_black.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.btn_black = tk.Button(self.control_frame, text="Black" + hotkey_hint('black'),
                                   command=lambda: self.set_color("black", brush_size=SMALL_BRUSH_SIZE))
        self.btn_black.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.btn_white = tk.Button(self.control_frame, text="White" + hotkey_hint('white'),
                                   command=lambda: self.set_color("white", brush_size=SMALL_BRUSH_SIZE))
        self.btn_white.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.btn_ISO = tk.Button(self.control_frame, text="Isolate Largest", command=self.isolate_large_blob)
        self.btn_ISO.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.btn_reset = tk.Button(self.control_frame, text="Reset" + hotkey_hint('reset'), command=self.reset_image)
        self.btn_reset.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.btn_save = tk.Button(self.control_frame, text="Save" + hotkey_hint('save'), command=self.save_image)
        self.btn_save.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.btn_prev = tk.Button(self.control_frame, text="Prev" + hotkey_hint('prev'), command=self.prev_image)
        self.btn_prev.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.btn_next = tk.Button(self.control_frame, text="Next" + hotkey_hint('next'), command=self.next_image)
        self.btn_next.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.btn_QUIT = tk.Button(self.control_frame, text="Quit", command=self.quit_app)
        self.btn_QUIT.pack(side=tk.LEFT, expand=True, fill=tk.X)
        # Multi-spectral controls. Disabled (and inert) on a single-slice plate.
        self.btn_slice = tk.Button(self.control_frame, text="Slice" + hotkey_hint('next_channel'),
                                   command=self.cycle_channel)
        self.btn_slice.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.btn_view = tk.Button(self.control_frame, text="View: slice" + hotkey_hint('cycle_view'),
                                  command=self.cycle_view)
        self.btn_view.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.btn_linked = tk.Button(self.control_frame,
                                    text="Linked: ON" + hotkey_hint('toggle_linked'),
                                    command=self.toggle_linked)
        self.btn_linked.pack(side=tk.LEFT, expand=True, fill=tk.X)

        # Shortcuts are bound on the toplevel, so they work wherever the mouse is.
        self._hotkey_last = {}     # last accepted press per action
        self._keys_held = set()    # keys currently held down
        for keysym, action in HOTKEYS.items():
            self.root.bind("<KeyPress-%s>" % keysym, self.make_hotkey(action))
            self.root.bind("<KeyRelease-%s>" % keysym, self.release_hotkey)
        self.root.bind("<Left>", self.make_hotkey('prev'))
        self.root.bind("<KeyRelease-Left>", self.release_hotkey)
        self.root.bind("<Right>", self.make_hotkey('next'))
        self.root.bind("<KeyRelease-Right>", self.release_hotkey)
        self.root.bind("<Control-s>", self.make_hotkey('save'))
        self._sync_tool_buttons()
        # The window-manager close button is treated like "Next", through the
        # unsaved-edits guard.
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        # Second sizing pass: fit the window inside the Windows work area using the
        # measured label-row and button-row heights, then paint every panel once.
        self._fit_window()
        # F11 re-fits, e.g. after dragging the window below the work area or moving it
        # to a monitor of a different size.
        self.root.bind("<F11>", self.refit_window)

        self._refresh_view()
        # Load the neighbourhood after the first paint, so the window shows up at once.
        self.root.after_idle(self._prefetch)

    # ------------------------------------------------------------------
    # image loading, prefetch and in-place navigation
    # ------------------------------------------------------------------
    def _files(self, k=None):
        """{channel: (img_path, mask_path)} for navigation slot k. A slot is a field
        in multi-spectral mode and a single image pair otherwise."""
        k = self.i if k is None else k
        if self.fields is None:
            return {None: (self.path3, self.path2)}
        return self.fields[k]['files']

    def _stems(self, k=None):
        """{channel: mask-file stem} - the names the exported masks keep."""
        k = self.i if k is None else k
        if self.fields is None:
            return {None: Path(self.path2).stem}
        return self.fields[k]['stems']

    def _window(self):
        """How many slots to keep on each side. PREFETCH_N counts FIELDS, and a
        3-slice plate costs three times as much per field, so on a wide plate the
        window is narrowed to stay inside CACHE_BUDGET_MB."""
        if self.fields is None:
            return 0
        n = PREFETCH_N
        sample = next(iter(self._bundles.values()), None)
        if sample:
            per_slot = sum(im.size[0] * im.size[1] * len(im.getbands())
                           for b in sample.values() for im in b.values())
            if per_slot:
                fit = int(CACHE_BUDGET_MB * 1e6 / per_slot / 2)
                n = max(1, min(n, fit))
        return n

    def _bundle(self, k, ch=None):
        """The cached bundle for slot k / channel ch, loaded on first use."""
        cache = self._bundles.setdefault(k, {})
        if ch not in cache:
            img, msk = self._files(k)[ch]
            cache[ch] = load_image_bundle(msk, img)
        return cache[ch]

    def _prefetch(self, i=None):
        """Keep the current slot, PREFETCH_N after it and PREFETCH_N before it in RAM,
        and evict whole slots outside that window - never half a field, so flipping to
        a neighbouring field is always instant for every slice of it."""
        if self.fields is None:
            return
        i = self.i if i is None else i
        n = self._window()
        lo = max(0, i - n)
        hi = min(len(self.fields) - 1, i + n)
        for k in range(lo, hi + 1):
            for ch in self._files(k):
                self._bundle(k, ch)
        for k in list(self._bundles):
            if k < lo or k > hi:
                del self._bundles[k]

    def _registration(self, k=None):
        """Which slices of a slot are one frame.

        With FRAMES = 'all' the answer comes from the file names alone (one well, one
        session = one frame), so no comparison is run at all. With FRAMES = 'measured'
        the two tests below are run once per slot; they read pixels, they never move
        them."""
        k = self.i if k is None else k
        if k not in self._reg:
            files = self._files(k)
            chans = [c for c in files if c is not None]
            if len(chans) < 2:
                self._reg[k] = {'pairs': {}, 'frames': [], 'uncertain': []}
            elif FRAMES != 'measured':
                self._reg[k] = {'pairs': {}, 'frames': [sorted(chans)], 'uncertain': []}
            else:
                self._reg[k] = measure_registration(files)
        return self._reg[k]

    def frame_channels(self):
        """The slices of the current field that share this slice's pixel frame: all of
        them when FRAMES = 'all', only the proven ones when it is 'measured'. Use `L` to
        paint one slice by itself; use `T` in measured mode to override an inconclusive
        result for this one field."""
        if self.mode != 'spectral' or self.channel is None:
            return [self.channel]
        if FRAMES != 'measured' or self.fields[self.i].get('trusted'):
            return [c for c in self.field_channels() if c is not None]
        return frame_of(self._registration(), self.channel)

    def uncertain_pairs(self):
        """Slice pairs of the current field that looked close but failed both tests."""
        if self.mode != 'spectral':
            return []
        return self._registration().get('uncertain', [])

    def toggle_trust(self):
        """Override an inconclusive measurement for this one field, or go back to it.
        Only meaningful with FRAMES = 'measured': with the default there is nothing to
        overrule, every slice of the field is already one frame."""
        if self.mode != 'spectral' or FRAMES != 'measured':
            return False
        f = self.fields[self.i]
        f['trusted'] = not f.get('trusted', False)
        self._rebuild_combined()
        self.mask = self._edited_mask(self.channel)
        self._src_key += 1
        self._refresh_view()
        return f['trusted']

    def field_channels(self):
        """Every slice of the current field, in plate order."""
        return list(self._files())

    def _rebuild_combined(self):
        """The combined mask is derived: union of the masks of the slices that share
        this slice's frame. A single-slice field has no combined mask."""
        chans = [c for c in self.frame_channels() if c in self.masks]
        if self.mode != 'spectral' or len(chans) < 2:
            self.combined = None
            return None
        self.combined = Image.fromarray(combined_mask_np([self.masks[c] for c in chans]))
        return self.combined

    def _edited_mask(self, ch):
        """The mask being edited right now: the union in combined view, otherwise this
        slice's own mask. Both are live PIL objects, so everything that draws or saves
        'self.mask' keeps working unchanged."""
        if self.view == 'combined' and self.combined is not None:
            return self.combined
        return self.masks[ch]

    def _start_mask(self, ch, i):
        """What this slice opens with.

        A mask already sitting in the export folder wins - that is the work a previous
        session finished, and reopening a plate should pick up from it rather than
        throw it away. Only when there is no exported file does the initial guess from
        the plate take its place. The initial guess is still shown in the baseline
        panel either way, and Reset returns to this same starting point."""
        stem = self._stems(i)[ch]
        exported = os.path.join(self.export_path, stem + '.png')
        if os.path.exists(exported):
            try:
                im = Image.open(exported).convert('L')
                if im.size != self.mask_size:
                    im = im.resize(self.mask_size, resample=Image.Resampling.NEAREST)
                self._start_from[stem] = 'exported'
                return im
            except (OSError, ValueError) as exc:
                print('warning: cannot read %s (%s) - falling back to the initial guess'
                      % (exported, exc))
        self._start_from[stem] = 'initial guess'
        return self._bundle(i, ch)['mask_img'].copy()

    def _load_data(self, i, restored_mask=None, channel=None):
        """Point the editor at slot i (and slice `channel` of it): paths, export names,
        the loaded images, one working mask per slice and the combined mask. Restored
        work-in-progress wins over everything, then the exported mask, then the
        baseline guess. Touches no widgets."""
        files = self._files(i)
        chans = list(files)
        if channel not in files:
            channel = self.channel if self.channel in files else chans[0]
        self.channel = channel
        self.i = i
        self.path3, self.path2 = files[channel]
        self.export_name = self._stems(i)[channel]

        for ch in chans:                       # every slice of the field, warm
            self._bundle(i, ch)

        b = self._bundle(i, channel)
        self.mod_full = b['mod_full']
        self.unmod_full = b['unmod_full']
        self.base_full = b['base_full']
        self.source_side = min(self.unmod_full.size)

        stash = self._edited.get(i, {})
        self._start = {}
        self.masks = {}
        for ch in chans:
            src = None
            if isinstance(restored_mask, dict):
                src = restored_mask.get(ch)
            elif restored_mask is not None and len(chans) == 1:
                src = restored_mask            # older callers pass one mask
            src = src if src is not None else stash.get(ch)
            if src is not None:
                self._start[ch] = src.copy()   # in-progress edits are the starting point
            else:
                self._start[ch] = self._start_mask(ch, i)
            self.masks[ch] = self._start[ch].copy()
        self._rebuild_combined()
        self.mask = self._edited_mask(channel)

        self.disp_src = None
        self.disp_mask = None
        self.disp_img = None
        self._src_cache = None
        self._src_key += 1
        self._slice_cache = {}
        self._pending_render = set()
        self._cursor = None
        self._cursor_from_panel = False
        self._dirty_channels = self._dirty_map.setdefault(i, set())
        self._dirty = bool(self._dirty_channels)

    def _refresh_view(self):
        """Re-label and re-draw everything after the image underneath changes."""
        title = "Image Editor --- Image " + str(self.i + 1)
        if self.total:
            title += " of " + str(self.total)
        if self.mode == 'spectral':
            frame = self.frame_channels()
            title += "  \u2022 %s  \u2022 %s" % (self.fields[self.i]['label'], self.channel)
            title += "  \u2022 %s" % ('combined' if self.view == 'combined' else
                                      'composite' if self.view == 'composite' else 'slice')
            title += "  \u2022 linked: %s" % ('+'.join(frame) if self.linked_paint else 'off')
            if self.fields[self.i].get('trusted'):
                title += "  \u2022 FORCED one frame (T)"
            elif self.uncertain_pairs():
                title += "  \u2022 undecided: %s (T)" % ', '.join(
                    '%s/%s' % ab for ab in self.uncertain_pairs())
        # where this slice's mask came from: previous exported work, or the model guess
        title += "  \u2022 from %s" % self._start_from.get(self.export_name, 'initial guess')
        self.root.title(title)
        # nowhere to go before the first slot; "Finish" marks the last one
        self.btn_prev.config(state=tk.DISABLED if self.i == 0 else tk.NORMAL)
        last = bool(self.total) and self.i == self.total - 1
        self.btn_next.config(text=("Finish" if last else "Next") + hotkey_hint('next'))
        self._refresh_labels()
        if hasattr(self, 'btn_view'):
            multi = self.mode == 'spectral' and len(self.field_channels()) > 1
            self.btn_slice.config(state=tk.NORMAL if multi else tk.DISABLED,
                                  text='Slice: %s%s' % (self.channel, hotkey_hint('next_channel')))
            self.btn_view.config(state=tk.NORMAL if multi else tk.DISABLED,
                                 text={'channel': 'View: slice', 'combined': 'View: COMBINED',
                                       'composite': 'View: composite'}[self.view]
                                 + hotkey_hint('cycle_view'))
            self.btn_linked.config(state=tk.NORMAL if multi else tk.DISABLED,
                                   text='Linked: %s' % ('ON' if self.linked_paint else 'off')
                                   + hotkey_hint('toggle_linked'))
        self._refresh_jump_values()
        self._render_all()

    def _refresh_labels(self):
        """Side cells show the other slices of the field when there are any, so all
        three channels are on screen at once; otherwise they keep their old meaning."""
        chans = self.field_channels()
        if self.mode != 'spectral' or len(chans) < 2:
            self.label1.config(text="Filtered Image")
            self.label3.config(text="Original Image")
            self.label_base.config(text="Baseline mask (initial guess)")
            self.label4.config(text="Updating Mask")
            self.label2.config(text="Editable Overlay (mask shown in green)")
            return
        others = [c for c in chans if c != self.channel]
        self.label1.config(text="Slice: %s" % (others[0] if others else self.channel))
        self.label3.config(text="Slice: %s" % (others[1] if len(others) > 1 else self.channel))
        self.label_base.config(text="Slice: %s" % (others[2] if len(others) > 2 else
                                                   "%s (baseline)" % self.channel))
        what = {'channel': 'this slice', 'combined': 'COMBINED mask',
                'composite': 'composite of the frame'}[self.view]
        self.label2.config(text="Editable Overlay (%s, mask in green, other slices outlined)" % what)
        self.label4.config(text="Mask being edited: %s" %
                           ('combined' if self.view == 'combined' else self.channel))

    def load_image(self, i, restored_mask=None, channel=None):
        """Swap the editor to slot i in place. Prefetches around the new index first
        so flipping back or forward is always instant."""
        self._prefetch(i)
        self._load_data(i, restored_mask, channel)
        self._refresh_view()

    def set_channel(self, ch):
        """Look at another slice of the same field - no reload, everything for this
        field is already in RAM."""
        if ch not in self._files() or ch == self.channel:
            return False
        self._edited[self.i] = dict(self.masks)      # carry unsaved work across slices
        self.channel = ch
        self._load_data(self.i, self._edited.get(self.i), ch)
        self._refresh_view()
        return True

    def cycle_channel(self, direction=1):
        chans = self.field_channels()
        if len(chans) < 2:
            return False
        k = chans.index(self.channel)
        return self.set_channel(chans[(k + direction) % len(chans)])

    def cycle_view(self):
        """slice -> combined -> composite -> slice (only when the field has slices)."""
        if self.mode != 'spectral' or len(self.field_channels()) < 2:
            return False
        order = ['channel', 'combined', 'composite']
        self.view = order[(order.index(self.view) + 1) % len(order)]
        if self.view == 'composite' and len(self.frame_channels()) < 2:
            self.view = 'channel'                    # a composite needs a registered frame
        self._load_data(self.i, self._edited.get(self.i), self.channel)
        self._refresh_view()
        return True

    def toggle_linked(self):
        self.linked_paint = not self.linked_paint
        self._refresh_view()
        return self.linked_paint

    def _navigate_to(self, new_i, channel=None):
        """Persistent navigation: ask about unsaved edits, stash this field's working
        masks, then swap the window to new_i without destroying anything."""
        slots = len(self.fields) if self.fields is not None else 1
        if not (0 <= new_i < slots):
            return False
        if new_i == self.i and channel in (None, self.channel):
            return True
        if not self._confirm_leave():
            return False
        self._edited[self.i] = dict(self.masks)
        self.load_image(new_i, restored_mask=self._edited.get(new_i),
                        channel=channel or self.channel)
        if self.folder is not None:
            save_state(self.folder, self.image_names[new_i], self.state_path,
                       channel=self.channel)
        return True

    # ------------------------------------------------------------------
    # window / panel sizing
    # ------------------------------------------------------------------
    def _work_area(self):
        """The part of the screen the taskbar does not occupy.

        winfo_screenheight() is the whole screen, so sizing the window from it can put
        the button row under the taskbar where it cannot be clicked. Windows publishes
        the usable rectangle through SystemParametersInfo(SPI_GETWORKAREA); ctypes is
        standard library, so this adds no dependency. The two APIs disagree about
        pixels when the display is scaled, so the work area is rescaled by comparing
        the full-screen size Windows reports with the one Tk reports. Off Windows, or
        if the call fails, fall back to the whole screen."""
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        if platform.system() != 'Windows':
            return 0, 0, sw, sh
        try:
            import ctypes
            import ctypes.wintypes
            user32 = ctypes.windll.user32
            rect = ctypes.wintypes.RECT()
            if not user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                raise OSError('SystemParametersInfo(SPI_GETWORKAREA) failed')
            full_w = user32.GetSystemMetrics(0) or sw      # SM_CXSCREEN
            full_h = user32.GetSystemMetrics(1) or sh      # SM_CYSCREEN
            fx, fy = sw / float(full_w), sh / float(full_h)
            left, top = int(rect.left * fx), int(rect.top * fy)
            right, bottom = int(round(rect.right * fx)), int(round(rect.bottom * fy))
            if right - left < 400 or bottom - top < 400:
                raise ValueError('work area does not make sense: %r'
                                 % ((left, top, right, bottom),))
            return left, top, right, bottom
        except Exception as exc:          # never let the sizing maths stop the program
            print('warning: no work area from Windows (%s) - using the whole screen' % exc)
            return 0, 0, sw, sh

    def _plan_layout(self):
        """First sizing pass, run before the widgets exist: pick a starting window size
        from the work area and derive the two sizes the widgets will ask the grid for -
        big_side (the editable square) and small_side (each of the four side squares).
        The middle square takes the vertical room the screen can give and each thumbnail
        about a third of it, which keeps the left column aligned with the middle panel.
        CHROME_H has to be guessed here; _fit_window() measures it and re-plans."""
        wl, wt, wr, wb = self._work_area()
        screen_w, screen_h = wr - wl, wb - wt      # usable, not the whole screen
        big = min(screen_h - DECOR_H - EDGE - CHROME_H,
                  screen_w - 2 * EDGE - 2 * (MIN_SMALL_SIDE + 20))
        small = (big - 40) // 3
        if small < MIN_SMALL_SIDE:       # very short screen: keep the thumbnails usable
            small = MIN_SMALL_SIDE
            big = small * 3 + 40
        self.big_side = max(int(big), MIN_BIG_SIDE)
        self.small_side = max(int(small), MIN_SMALL_SIDE)
        win_w = min(self.big_side + 2 * self.small_side + 40, screen_w - 2 * EDGE)
        win_h = min(self.big_side + CHROME_H, screen_h - DECOR_H - EDGE)
        # Placed at the top-left of the *usable* area, not of the whole screen.
        self.root.geometry("%dx%d+%d+%d" % (win_w, win_h, wl + EDGE, wt))

    def _fit_window(self):
        """Second sizing pass, run once every widget really exists.

        The guessed chrome height and the whole-screen measurement are replaced by
        facts: the usable height comes from the work area, and the space the label rows
        and the button row need is measured from the widgets, so it is right whatever
        the font size and display scaling are. The window is then set to exactly what
        the content asks for, so the content can never be taller than the window;
        finally the real on-screen position is checked and, if the bottom edge still
        lands below the work area, height is handed back until it does not. The middle
        panel takes whatever room is left, so the button row is always visible."""
        wl, wt, wr, wb = self._work_area()
        budget_h = (wb - wt) - DECOR_H - EDGE      # client height we are allowed to use
        budget_w = (wr - wl) - 2 * EDGE            # client width we are allowed to use
        thumbs = (self.canvas1, self.canvas3, self.canvas4, self.canvas_base)
        self.root.update_idletasks()               # make Tk compute the requested sizes
        label_h = max(w.winfo_reqheight() for w in
                      (self.label1, self.label2, self.label3, self.label4, self.label_base))
        # Remembered so the resize watcher can keep the same budget later on.
        self._label_h = int(label_h)
        self._ctrl_h = int(self.control_frame.winfo_reqheight())

        # The preferred minimums give way to the screen: the one thing that must never
        # be cut off is the button row, so on a too-small screen the pictures shrink
        # further instead (second round of the loop). The first round normally works.
        for floor_small, floor_big in ((MIN_SMALL_SIDE, MIN_BIG_SIDE), (60, 120)):
            for _ in range(4):
                # Everything but the middle square, measured: label rows + button row.
                chrome_h = self.root.winfo_reqheight() - self.canvas2.winfo_reqheight()
                room_h = budget_h - chrome_h          # rows 1..5 of the grid
                # Rows 1,3,5 are thumbnails and 2,4 their labels, so the left column is
                # 3 * small + 2 * label_h tall. Keeping it equal to the middle square is
                # what lines the columns up and stops the grid outgrowing the screen.
                small_by_h = (room_h - 2 * label_h) // 3
                # width budget: big + 2 thumbnails + gaps, with big = 3*small + 2 labels
                small_by_w = (budget_w - 2 * label_h - 40) // 5
                small = max(floor_small, min(small_by_h, small_by_w))
                big = min(room_h, small * 3 + 2 * label_h,
                          budget_w - 2 * small - 40,
                          int(self.source_side * MAX_UPSCALE))
                big = max(floor_big, int(big))
                if (big == self.canvas2.winfo_reqheight()
                        and small == self.canvas1.winfo_reqheight()):
                    break                          # already fitted, stop re-asking Tk
                self.big_side, self.small_side = big, small
                self.canvas2.configure(width=big, height=big)
                for cv in thumbs:
                    cv.configure(width=small, height=small)
                self._last_small_request = small   # keep the resize watcher honest
                self._last_big_request = big
                self.root.update_idletasks()
            if (self.root.winfo_reqheight() <= budget_h
                    and self.root.winfo_reqwidth() <= budget_w):
                break

        # Never narrower than the button row itself (it would be squeezed from the
        # right); never wider or taller than the work area allows.
        min_w = min(budget_w, max(MIN_SMALL_SIDE * 2 + MIN_BIG_SIDE + 40,
                                  self.control_frame.winfo_reqwidth() + 20))
        win_w = max(min_w, min(self.root.winfo_reqwidth(), budget_w))
        win_h = min(self.root.winfo_reqheight(), budget_h)
        gx, gy = wl + EDGE, wt
        self.root.geometry("%dx%d+%d%+d" % (win_w, win_h, gx, gy))
        self.root.update_idletasks()

        for _ in range(3):
            # The window manager has the last word about decorations, so check where
            # the bottom of the window *actually* landed. Pull it up first; only hand
            # back height as a last resort (that would clip, so it should not happen).
            over = (self.root.winfo_rooty() + self.root.winfo_height()) - wb
            if over <= 0:
                break
            shift = min(over, max(0, self.root.winfo_rooty() - wt))
            if shift > 0:
                gy -= shift
                self.root.geometry("%dx%d+%d%+d" % (win_w, win_h, gx, gy))
            else:
                win_h = max(120 + label_h + self.control_frame.winfo_reqheight(),
                            self.root.winfo_height() - over)
                self.root.geometry("%dx%d" % (win_w, win_h))
            self.root.update_idletasks()

        # The size limits come from the same measurements. Horizontally the window may
        # shrink to the width of the button row. Vertically to the preferred middle-panel
        # minimum plus the real label rows and button row; that is safe because the
        # window is never shorter than its own content (see _desired_big), so shrinking
        # cannot hide the buttons.
        min_h = min(win_h, MIN_BIG_SIDE + self._label_h + self._ctrl_h + label_h)
        self.root.minsize(min_w, min_h)
        # A maximum stops the window being dragged or maximised past the work area and
        # pushing the button row back off screen.
        self.root.maxsize(budget_w, budget_h)
        self._render_all()                         # repaint at the fitted sizes

    def refit_window(self, event=None):
        """F11: run the fit pass again."""
        self._fit_window()
        return "break"

    def _desired_small(self):
        """How big the four side squares should be *requested* right now: capped by the
        planned value, by the window width, and by the window height too. The height
        limit matters: without it a <Configure> could grow the thumbnails back after a
        fit pass had shrunk them and push the button row out of the window again."""
        w = self.root.winfo_width()
        h = self.root.winfo_height()
        if w <= 1 or h <= 1:
            return self.small_side
        label_h = getattr(self, '_label_h', 16)
        ctrl_h = getattr(self, '_ctrl_h', 24)
        by_width = int((w - 60) / 4)
        by_height = (h - 3 * label_h - ctrl_h) // 3        # 3 thumbs + 2 labels + rows
        small = min(self.small_side, by_width, by_height)
        # a small thumbnail is better than a button row you cannot reach
        floor = 60 if by_height < MIN_SMALL_SIDE else MIN_SMALL_SIDE
        return max(floor, int(small))

    def _desired_big(self):
        """How big the middle square should be *requested* right now: the window height
        minus the measured label rows and button row, also capped by the width and by
        MAX_UPSCALE (asking for more pixels than the file has buys nothing). This is
        what keeps the content from ever being taller than the window."""
        h = self.root.winfo_height()
        w = self.root.winfo_width()
        if h <= 1 or w <= 1:
            return self.big_side
        chrome_h = self.root.winfo_reqheight() - self.canvas2.winfo_reqheight()
        chrome_w = self.root.winfo_reqwidth() - self.canvas2.winfo_reqwidth()
        big = min(h - chrome_h, w - chrome_w, int(self.source_side * MAX_UPSCALE))
        floor = 120 if h - chrome_h < MIN_BIG_SIDE else MIN_BIG_SIDE
        return max(floor, int(big))

    def on_window_resize(self, event):
        """The window (not a panel) changed size: re-request the thumbnail *and* the
        middle square sizes so the content always fits and the button row is never
        pushed out. Queued with after_idle and skipped when the derived size did not
        change, so dragging an edge does not thrash the layout."""
        if event.widget is not self.root or self._window_sync_pending:
            return
        self._window_sync_pending = True

        def run():
            self._window_sync_pending = False
            small = self._desired_small()
            big = self._desired_big()
            if small == self._last_small_request and big == self._last_big_request:
                return
            self._last_small_request = small
            self._last_big_request = big
            self.big_side, self.small_side = big, small
            for cv in (self.canvas1, self.canvas3, self.canvas4, self.canvas_base):
                cv.configure(width=small, height=small)
            self.canvas2.configure(width=big, height=big)
            self._schedule_render('thumbs')
            self._schedule_render('mask')
            self._schedule_render('big')
        self.root.after_idle(run)

    def _schedule_render(self, which):
        """Ask for one re-render of a panel at the next idle moment. Dragging a window
        edge fires <Configure> hundreds of times; this coalesces them into one re-render
        per idle cycle instead of re-blending a 1000x1000 image every time."""
        if which in self._pending_render:
            return
        self._pending_render.add(which)

        def run():
            self._pending_render.discard(which)
            if which == 'big':
                self._render_big()
            elif which == 'mask':
                self._render_mask_panel()
            elif which in ('filtered', 'original', 'base'):
                self._render_thumbs()         # the side cells follow the active slice
            elif which == 'thumbs':
                self._render_thumbs()
            self.draw_cursor()
        self.root.after_idle(run)

    def _render_thumbs(self):
        """Filtered Image, Original Image and the baseline mask: these only change when
        the window is resized."""
        self.panel_filtered.show(self.mod_full)
        self.panel_original.show(self.unmod_full)
        self.panel_base.show(self.base_full)

    def _render_all(self):
        """Draw every panel in the window."""
        self._render_big()
        self._render_mask_panel()
        self._render_thumbs()
        self.draw_cursor()

    # ------------------------------------------------------------------
    # the two live panels
    # ------------------------------------------------------------------
    def _thumb_channels(self):
        """Which slice each side cell shows. A single-slice plate keeps the old three
        (Filtered / Original / baseline); a field with several slices uses those cells
        to show the other slices, so all channels are on screen at once."""
        chans = self.field_channels()
        if self.mode != 'spectral' or len(chans) < 2:
            return ('filtered', 'original', 'base')
        others = [c for c in chans if c != self.channel]
        return tuple(others[:3] + [None] * max(0, 3 - len(others)))

    def _slice_view(self, ch, size):
        """One slice of the current field, with its own mask as the green wash - the
        content of a side cell. Built at source size and cached until something is
        painted, which is what keeps three extra panels cheap to redraw."""
        key = (ch, size, self._src_key)
        if self._slice_cache.get('key') == key:
            return self._slice_cache['img']
        b = self._bundle(self.i, ch)
        base = b['mod_full'] if OVERLAY_BASE == "mod" else b['unmod_full']
        src = np.asarray(base.resize(size, resample=Image.Resampling.LANCZOS))
        m = np.asarray(self.masks[ch].resize(size, resample=Image.Resampling.NEAREST))
        img = Image.fromarray(self._blend(src, m))
        self._slice_cache = {'key': key, 'img': img}
        return img

    def _render_thumbs(self):
        """The three side cells. Single-slice: Filtered / Original / baseline mask.
        Multi-slice: the other slices of this field, each with its own mask."""
        slots = self._thumb_channels()
        for panel, ch in zip((self.panel_filtered, self.panel_original, self.panel_base), slots):
            if ch == 'filtered':
                panel.show(self.mod_full)
            elif ch == 'original':
                panel.show(self.unmod_full)
            elif ch == 'base':
                panel.show(self.base_full)
            elif ch is None:
                panel.show(self.base_full)         # spare cell: baseline of this slice
            else:
                side = min(self.source_side, panel.side or self.source_side)
                panel.show(self._slice_view(ch, (side, side)))

    def _render_all(self):
        """Draw every panel in the window."""
        self._render_big()
        self._render_mask_panel()
        self._render_thumbs()
        self.draw_cursor()

    def _composite_base(self, size):
        """A merged colour view of the slices that share this slice's pixel frame:
        slice 1 into red, slice 2 into green, slice 3 into blue. Only offered when
        registration says the frames match, because overlaying two different views
        would look like data and be nothing of the sort."""
        chans = [c for c in self.frame_channels()]
        planes = []
        for ch in chans:
            b = self._bundle(self.i, ch)
            base = b['mod_full'] if OVERLAY_BASE == "mod" else b['unmod_full']
            planes.append(np.asarray(base.resize(size, resample=Image.Resampling.LANCZOS))[:, :, 0])
        while len(planes) < 3:
            planes.append(planes[-1])
        merged = np.dstack(planes[:3])
        # keep the same RGBA layout the single-slice base uses, so every other part of
        # the render path (blending, blits, fromarray) sees one shape
        return np.dstack([merged[:, :, 0], merged[:, :, 1], merged[:, :, 2],
                          np.full(merged.shape[:2], 255, dtype=np.uint8)])

    def _bake_ghosts(self, arr, size):
        """Draw the *other* masks of the same frame into the base image as thin magenta
        outlines. Baking them into the base is deliberate: _blend_box() re-blends the
        base for every brush dab, so the outlines survive painting with no extra work.
        Slices that are NOT in this frame are never ghosted - their pixels are a
        different view and would be drawn in the wrong place."""
        if self.view == 'combined':
            # show which parts of the union this slice contributed
            e = mask_edges(np.asarray(self.masks[self.channel].resize(
                size, resample=Image.Resampling.NEAREST)))
            self._paint_pixels(arr, e, CONTRIBUTED_COLOR)
            return arr
        for ch in self.frame_channels():
            if ch == self.channel or ch not in self.masks:
                continue
            e = mask_edges(np.asarray(self.masks[ch].resize(
                size, resample=Image.Resampling.NEAREST)))
            self._paint_pixels(arr, e, GHOST_COLOR)
        return arr

    @staticmethod
    def _paint_pixels(arr, where, color):
        """Set the selected pixels of a display buffer to a colour, matching whatever
        channel count the buffer happens to have (the base image is RGBA, a composite
        is RGB)."""
        if where.any():
            arr[where] = (color + (255,))[:arr.shape[2]]

    def _scaled_source(self, size):
        """Base image for the editable panel: the slice (see OVERLAY_BASE), the merged
        composite, plus the ghost outlines of the other slices of this frame. Cached,
        because it does not change while you paint."""
        key = (size, self.view, self.channel, self._src_key)
        if self._src_cache is not None and self._src_cache[0] == key:
            return self._src_cache[1]
        if self.view == 'composite':
            arr = self._composite_base(size)
        else:
            base = self.mod_full if OVERLAY_BASE == "mod" else self.unmod_full
            arr = np.asarray(base.resize(size, resample=Image.Resampling.LANCZOS)).copy()
            arr = self._bake_ghosts(arr, size)
        self._src_cache = (key, arr)
        return arr

    @staticmethod
    def _blend(src, mask_np):
        """Green wash of the mask over the base image."""
        out = src.copy()
        m = mask_np > 0
        if m.any():
            out[m] = (1 - OVERLAY_ALPHA) * src[m] + OVERLAY_ALPHA * np.array(OVERLAY_COLOR, dtype=np.uint8)
        return out

    def _render_big(self):
        """Redraw the middle panel from scratch: base image + the live mask in green.
        Called at start-up, after a resize, on Reset / Isolate and at the end of every
        brush stroke."""
        p = self.panel_big
        if p.fit() == 0:                 # not mapped yet, <Configure> will call us again
            return
        size = (p.side, p.side)
        self.disp_src = self._scaled_source(size)
        # The mask is authoritative at its own working resolution; sample it at display
        # size. copy=True on purpose: an array taken straight from a PIL image is
        # read-only, and _blend_box() writes patches into this buffer while painting.
        self.disp_mask = np.array(self.mask.resize(size, resample=Image.Resampling.NEAREST),
                                  dtype=np.uint8, copy=True)
        self.disp_img = self._blend(self.disp_src, self.disp_mask)
        p.show(Image.fromarray(self.disp_img), already_sized=True)
        self.draw_cursor()

    def _render_mask_panel(self):
        """Redraw the bottom-left panel: the live binary mask."""
        self.panel_mask.show(self.mask)

    def _refresh_mask_views(self):
        """Both live panels after a non-stroke change (Isolate / Reset)."""
        self._render_big()
        self._render_mask_panel()

    def _blend_box(self, cl, ct, cr, cb):
        """Fast path for brush strokes: re-blend only the rectangle the brush just
        touched and copy that part of the authoritative mask into the display copy.
        A full blend measures ~30 ms, far too slow for every <B1-Motion>; this costs a
        fraction of a millisecond.

        The arguments are **canvas** coordinates (what a mouse event carries), while the
        display buffers and Tk's photo work in **photo** coordinates whose origin is the
        top-left of the displayed image, i.e. canvas (offx, offy) - so the letterbox
        margin is subtracted here. Skipping that put every mid-stroke patch one margin
        away from the brush."""
        p = self.panel_big
        s = p.side
        if s <= 0 or self.disp_img is None or self.disp_src is None or self.disp_mask is None:
            return
        # canvas -> photo
        l = cl - p.offx
        t = ct - p.offy
        r = cr - p.offx
        b = cb - p.offy
        l = max(0, min(s, int(l))); t = max(0, min(s, int(t)))
        r = max(0, min(s, int(r))); b = max(0, min(s, int(b)))
        if r <= l or b <= t:
            return
        # map the display rectangle back to the working mask and re-sample just that patch
        f = float(self.mask.size[0]) / s
        ml = max(0, int(l * f)); mt = max(0, int(t * f))
        mr = min(self.mask.size[0], int(r * f) + 1); mb = min(self.mask.size[1], int(b * f) + 1)
        if mr <= ml or mb <= mt:
            return
        patch = np.asarray(self.mask.crop((ml, mt, mr, mb)).resize((r - l, b - t),
                                                                  resample=Image.Resampling.NEAREST),
                           dtype=np.uint8)
        self.disp_mask[t:b, l:r] = patch
        self.disp_img[t:b, l:r] = self._blend(self.disp_src[t:b, l:r], self.disp_mask[t:b, l:r])
        # hand Tk only this rectangle, not the whole image
        region = Image.fromarray(np.ascontiguousarray(self.disp_img[t:b, l:r]))
        if not p.put_region(region, l, t):
            p.refresh(self.disp_img)         # fallback: something is better than nothing

    def isolate_large_blob(self):
        """Keep only the largest connected component of the mask being edited."""
        temp_mask_np = (np.asarray(self.mask) / 255).astype(np.uint8)
        temp_mask_torch = leave_only_largest_blob(temp_mask_np, device=device, num_iterations=500)
        temp_mask_np = temp_mask_torch.cpu().numpy().astype(np.uint8) * 255
        kept = Image.fromarray(temp_mask_np)
        if self.view == 'combined':
            # editing the union: the result becomes the frame's mask
            for ch in self._paint_targets():
                self.masks[ch] = kept.copy()
                self._dirty_channels.add(ch)
        else:
            self.masks[self.channel] = kept
            self._dirty_channels.add(self.channel)
        self._rebuild_combined()
        self.mask = self._edited_mask(self.channel)
        self._dirty = True
        self._src_key += 1
        self._refresh_mask_views()
        self._render_thumbs()

    # ------------------------------------------------------------------
    # keyboard shortcuts: each one calls exactly the same method as its button, so the
    # unsaved-edits guard and the panel refreshes still happen.
    # ------------------------------------------------------------------
    def _typing(self):
        """True when the keyboard focus is in a text entry (the jump box). Without this
        guard, typing "d" or "a" into the jump selector would also page images."""
        w = self.root.focus_get()
        if w is getattr(self, 'jump_box', None):
            return True
        if isinstance(w, (tk.Entry, ttk.Entry, tk.Text)):
            return True
        # ttk keeps the editable part of a combobox in an internal entry that tkinter
        # may not hand back as a Python widget, so ask Tcl what class has the focus.
        try:
            shown = self.root.tk.call('winfo', 'class', self.root.focus_displayof())
        except (tk.TclError, RuntimeError):
            return False
        if isinstance(shown, bytes):
            shown = shown.decode()
        return shown in ('Entry', 'Text', 'Combobox')

    def make_hotkey(self, action):
        """Build the callback for one shortcut (or arrow key)."""
        def on_key(event):
            if self._typing():
                return None
            # Windows keeps firing KeyPress while a key is held down; without this,
            # holding 'd' would walk through every image in the plate.
            if event.keysym in self._keys_held:
                return "break"
            now = time.monotonic()
            if now - self._hotkey_last.get(action, -HOTKEY_GUARD) < HOTKEY_GUARD:
                return "break"
            self._hotkey_last[action] = now
            self._keys_held.add(event.keysym)
            self.run_hotkey(action)
            return "break"                     # stop the key reaching any other binding
        return on_key

    def release_hotkey(self, event):
        """The key came back up, so the next press of it counts again."""
        self._keys_held.discard(event.keysym)
        return None

    def run_hotkey(self, action):
        """Do what the matching button would do."""
        if action == 'save':
            self.save_image()
        elif action == 'next':
            self.next_image()
        elif action == 'prev':
            self.prev_image()
        elif action == 'black':
            self.set_color("black", brush_size=SMALL_BRUSH_SIZE)
        elif action == 'white':
            self.set_color("white", brush_size=SMALL_BRUSH_SIZE)
        elif action == 'large_black':
            self.set_large_black()
        elif action == 'reset':
            self.reset_image()
        elif action == 'next_channel':
            self.cycle_channel()
        elif action == 'cycle_view':
            self.cycle_view()
        elif action == 'toggle_linked':
            self.toggle_linked()
        elif action == 'toggle_trust':
            self.toggle_trust()
        elif action in ('chan1', 'chan2', 'chan3'):
            chans = self.field_channels()
            k = int(action[-1]) - 1
            if 0 <= k < len(chans):
                self.set_channel(chans[k])

    def _sync_tool_buttons(self):
        """Sink the button of the active brush mode, so it is visible after using the
        keyboard."""
        if not hasattr(self, 'btn_black'):
            return
        if self.color == "black" and self.brush_size >= LARGE_BRUSH_SIZE:
            active = self.btn_large_black
        elif self.color == "black":
            active = self.btn_black
        else:
            active = self.btn_white
        for btn in (self.btn_large_black, self.btn_black, self.btn_white):
            btn.config(relief=tk.SUNKEN if btn is active else tk.RAISED)

    def set_large_black(self, event=None):
        """Same as clicking "Large Black": black, big swatch."""
        self.set_color("black", brush_size=LARGE_BRUSH_SIZE)

    def set_color(self, color, brush_size=None):
        """Set the brush colour and size (the buttons always pass the size)."""
        self.color = color
        self.brush_size = SMALL_BRUSH_SIZE if brush_size is None else int(brush_size)
        self.draw_cursor()             # reflect the new brush size straight away
        self._sync_tool_buttons()

    # ------------------------------------------------------------------
    # painting on the editable overlay panel. A click arrives in *display* pixels,
    # which are not 1:1 with the mask's working pixels because the panel resizes with
    # the window, so every coordinate goes through _big_to_mask() first. Mid-stroke only
    # the brushed square is re-blended; the exact full re-render happens on release.
    # ------------------------------------------------------------------
    def _paint_targets(self):
        """Which slices a stroke writes.

        Always the slice being looked at. When linked painting is on - or when you are
        editing the combined mask directly - also every other slice that shares this
        slice's pixel frame. Slices in another frame are never touched: their pixels
        are a different view, so the same brush position would mean something else."""
        if self.mode != 'spectral':
            return [self.channel]
        frame = self.frame_channels()
        if self.view == 'combined' or self.linked_paint:
            return list(frame)
        return [self.channel]

    def paint(self, event):
        """Draw on the mask: white adds, black removes. In a multi-spectral field the
        stroke is written to every slice of this frame when linked painting is on."""
        pos = self._big_to_mask(event.x, event.y)
        if pos is None:                 # click landed in the margin around the image
            return
        mx, my = pos
        color = 255 if self.color == "white" else 0
        r = self.brush_size // 2
        for ch in self._paint_targets():
            ImageDraw.Draw(self.masks[ch]).ellipse((mx - r, my - r, mx + r, my + r), fill=color)
            self._dirty_channels.add(ch)
        if self.view == 'combined' and self.combined is not None:
            # keep the union live without re-OR-ing every slice on each dab
            ImageDraw.Draw(self.combined).ellipse((mx - r, my - r, mx + r, my + r), fill=color)
        self.mask = self._edited_mask(self.channel)
        self._dirty = True

        self._render_mask_panel()
        self._cursor = (mx, my)
        self._cursor_from_panel = False
        p = self.panel_big
        f = p.side / float(self.mask.size[0])
        dx, dy = p.offx + mx * f, p.offy + my * f
        dr = max(1, int(r * f)) + 2
        self._blend_box(dx - dr, dy - dr, dx + dr, dy + dr)
        self.preview_brush(event)
        self.draw_cursor()

    def on_stroke_end(self, event):
        """The button came up: rebuild the union, then the overlay exactly from the
        masks, so what is on screen is pixel-for-pixel what the masks really hold. The
        ghost outlines of the other slices are part of the base image, so the base is
        rebuilt as well."""
        self._rebuild_combined()
        self.mask = self._edited_mask(self.channel)
        self._src_key += 1
        self._slice_cache = {}
        self._render_big()
        self._render_mask_panel()
        self._render_thumbs()

    def preview_brush(self, event):
        """Outline of the brush at the pointer (radius scaled by the panel size)."""
        self.canvas2.delete("brush_preview")
        r = self._big_brush_radius()
        if r <= 0:
            return
        self.canvas2.create_oval(event.x - r, event.y - r, event.x + r, event.y + r,
                                 outline=BRUSH_PREVIEW_COLOR, tags="brush_preview")

    # ------------------------------------------------------------------
    # mouse tracking. The marker is made of canvas items only, so moving the mouse never
    # rebuilds an image: it is cheap and follows the pointer immediately.
    # ------------------------------------------------------------------
    def _big_to_mask(self, x, y):
        """Editable-overlay panel px -> working-mask px, or None in the letterbox margin."""
        n = self.panel_big.to_norm(x, y)
        if n is None or not (0.0 <= n[0] < 1.0 and 0.0 <= n[1] < 1.0):
            return None
        return (n[0] * self.mask.size[0], n[1] * self.mask.size[1])

    def _mask_to_big(self, mx, my):
        """working-mask px -> editable-overlay panel px"""
        return self.panel_big.from_norm(mx / float(self.mask.size[0]), my / float(self.mask.size[1]))

    def _mask_to_panel(self, mx, my):
        """working-mask px -> bottom-left Updating Mask panel px"""
        p = self.panel_mask
        return p.from_norm(mx / float(self.mask.size[0]), my / float(self.mask.size[1]))

    def _panel_to_mask(self, x, y):
        """bottom-left Updating Mask panel px -> working-mask px"""
        p = self.panel_mask
        if p.side <= 0:
            return (None, None)
        n = p.to_norm(x, y)
        return (n[0] * self.mask.size[0], n[1] * self.mask.size[1])

    def _big_brush_radius(self):
        """The brush footprint radius in display px on the editable panel."""
        if self.panel_big.side <= 0:
            return 0
        return max(CURSOR_MIN_RADIUS,
                   self.brush_size * 0.5 * self.panel_big.side / float(self.mask.size[0]))

    def draw_cursor(self):
        """Draw the pointer marker (circle + crosshair) on the bottom-left Updating Mask
        panel, and a mirrored crosshair on the editable overlay when the pointer is on
        that mask panel."""
        if not hasattr(self, 'canvas4'):
            return
        self.canvas4.delete("cursor")
        self.canvas2.delete("mirror_cursor")
        if self._cursor is None:
            return
        mx, my = self._cursor
        # marker on the bottom-left Updating Mask panel
        p = self.panel_mask
        if p.side > 0:
            px, py = self._mask_to_panel(mx, my)
            f = p.side / float(self.mask.size[0])
            r = max(CURSOR_MIN_RADIUS, self.brush_size * 0.5 * f)
            self.canvas4.create_oval(px - r, py - r, px + r, py + r,
                                     outline=BRUSH_PREVIEW_COLOR, tags="cursor")
            x0, y0 = p.offx, p.offy
            x1, y1 = p.offx + p.side, p.offy + p.side
            self.canvas4.create_line(x0, py, x1, py, width=CURSOR_LINE_WIDTH,
                                     fill=CURSOR_CROSS_COLOR, tags="cursor")
            self.canvas4.create_line(px, y0, px, y1, width=CURSOR_LINE_WIDTH,
                                     fill=CURSOR_CROSS_COLOR, tags="cursor")
        # mirrored crosshair on the editable overlay panel
        b = self.panel_big
        if b.side > 0 and self._cursor_from_panel:
            bx, by = self._mask_to_big(mx, my)
            self.canvas2.create_line(b.offx, by, b.offx + b.side, by,
                                     width=CURSOR_LINE_WIDTH, fill=CURSOR_CROSS_COLOR,
                                     tags="mirror_cursor")
            self.canvas2.create_line(bx, b.offy, bx, b.offy + b.side,
                                     width=CURSOR_LINE_WIDTH, fill=CURSOR_CROSS_COLOR,
                                     tags="mirror_cursor")
            rb = self._big_brush_radius()
            self.canvas2.create_oval(bx - rb, by - rb, bx + rb, by + rb,
                                     outline=CURSOR_CROSS_COLOR, tags="mirror_cursor")

    def on_big_motion(self, event):
        """Pointer over the editable overlay: keep the brush circle there and push the
        same position onto the Updating Mask panel."""
        self._cursor = self._big_to_mask(event.x, event.y)
        self._cursor_from_panel = False
        self.preview_brush(event)
        self.draw_cursor()

    def on_big_leave(self, event):
        self._cursor = None
        self.canvas2.delete("brush_preview")
        self.canvas2.delete("mirror_cursor")
        self.canvas4.delete("cursor")

    def on_panel_motion(self, event):
        """Pointer over the Updating Mask panel: show where that lands on the editable
        overlay. This panel is a view, not an editing surface."""
        mx, my = self._panel_to_mask(event.x, event.y)
        if mx is not None and 0 <= mx < self.mask.size[0] and 0 <= my < self.mask.size[1]:
            self._cursor = (mx, my)
            self._cursor_from_panel = True
        else:
            self._cursor = None
        self.draw_cursor()

    def on_panel_leave(self, event):
        self._cursor = None
        self.canvas4.delete("cursor")
        self.canvas2.delete("mirror_cursor")

    def on_panel_resize(self, event):
        self._schedule_render('mask')

    def on_big_resize(self, event):
        self._schedule_render('big')

    def reset_image(self):
        """Throw this session's edits away and go back to the starting mask - the
        exported one if the plate already had one, otherwise the initial guess.

        It undoes exactly what a stroke would do: the slice under the cursor, or the
        whole frame when linked painting is on. Resetting one slice of a linked frame
        and leaving the others edited is how you'd end up saving a half-reverted field."""
        targets = self._paint_targets()
        for ch in targets:
            self.masks[ch] = self._start[ch].copy()
            self._dirty_channels.discard(ch)
        self._rebuild_combined()
        self.mask = self._edited_mask(self.channel)
        self._dirty = bool(self._dirty_channels)
        self._src_key += 1
        self._refresh_mask_views()
        self._render_thumbs()

    def combined_names(self):
        """Where each derived union mask belongs: one per group of slices that share a
        pixel frame and number more than one. The main frame gets
        '<field>_combined.png'; a second frame in the same field gets its channel names
        in the file name. The suffix is deliberately NOT '_mask', so a combined file can
        never be scanned back in as if it were another slice."""
        if self.mode != 'spectral':
            return []
        if self.fields[self.i].get('trusted'):
            # a frame the operator forced with `T` still deserves its combined mask
            frames = [[c for c in self.field_channels() if c is not None]]
        else:
            frames = self._registration()['frames']
        if not frames:
            return []
        biggest = max(frames, key=len)
        out = []
        for grp in frames:
            if len(grp) < 2:
                continue
            tag = '' if grp == biggest else '_' + '_'.join(grp)
            out.append((self.fields[self.i]['name'] + tag + COMBINED_SUFFIX, grp))
        return out

    def save_image(self):
        """Write every slice of this field that has unsaved edits - each under its own
        unchanged mask-file name - plus the combined (union) mask of every frame that
        holds more than one slice. A single-slice plate writes exactly one file, named
        and sized exactly as it always was."""
        written = []
        chans = [ch for ch in self.masks if ch in self._dirty_channels] or [self.channel]
        for ch in chans:
            name = self._stems()[ch] + '.png'
            self.masks[ch].save(os.path.join(self.export_path, name))
            written.append(name)
        for name, grp in self.combined_names():
            acc = combined_mask_np([self.masks[c] for c in grp if c in self.masks])
            if acc is None:
                continue
            Image.fromarray(acc).save(os.path.join(self.export_path, name + '.png'))
            written.append(name + '.png')
        self._dirty_channels.clear()
        self._dirty = False
        self._refresh_jump_values()         # so they now show as [saved]
        print('Mask saved as %s' % ', '.join(os.path.join(self.export_path, w)
                                             for w in written))

    # ------------------------------------------------------------------
    # the jump-to-image selector (bottom right)
    # ------------------------------------------------------------------
    def jump_display_name(self, name):
        """Files come in triplets (A1_123_img / _mod / _mask), so the selector shows the
        shared part - A1_123 - while the internal key stays the full mask-file stem,
        which is also the name the exported mask is saved under."""
        return name[:-5] if name.endswith('_mask') else name

    def _refresh_jump_values(self):
        """Fill the drop-down and build the lookup table behind it.

        Single-slice plates list the old names with the old '[saved]' mark. A field
        with slices lists the field once, with the state of every slice, and the table
        additionally accepts a slice's own name:

            A1 #0  BLUE+ GREEN- UV+        <- typing that, or A1_UVex_0, lands here
        """
        if not hasattr(self, 'jump_box'):
            return
        done = saved_names(self.export_path)
        values, keys = [], []
        if self.mode != 'spectral':
            for k, n in enumerate(self.image_names):
                values.append(self.jump_display_name(n) + ('  [saved]' if n in done else ''))
                keys.append((k, None, n.lower()))
                keys.append((k, None, self.jump_display_name(n).lower()))
            self.jump_var.set(self.jump_display_name(self.image_names[self.i])
                              if 0 <= self.i < len(self.image_names) else '')
        else:
            for k, f in enumerate(self.fields):
                marks = ' '.join('%s%s' % (c, '+' if f['stems'][c] in done else '-')
                                 for c in f['channels'])
                values.append('%s  %s' % (f['label'], marks))
                keys.append((k, None, f['name'].lower()))
                keys.append((k, None, f['label'].lower()))
                for c in f['channels']:
                    keys.append((k, c, f['stems'][c].lower()))
                    keys.append((k, c, self.jump_display_name(f['stems'][c]).lower()))
            self.jump_var.set(self.fields[self.i]['label'] if 0 <= self.i < len(self.fields) else '')
        self.jump_box['values'] = values
        self._jump_keys = keys

    def _jump_status(self, text):
        """Short note next to the box - quieter than a dialog for a typing slip."""
        if hasattr(self, 'jump_status'):
            self.jump_status.config(text=text)

    def _resolve_jump(self, text):
        """Slot index for what the user typed or picked. See _resolve_jump_target."""
        return self._resolve_jump_target(text)[0]

    def _resolve_jump_target(self, text):
        """Turn what the user typed into (slot, channel or None).

        Accepts, in order: an exact field name / label / slice name (with or without
        the '_mask' tail, and carrying the '[saved]' or slice-state markers); a 1-based
        position matching the title bar, optionally with a # prefix; or a unique
        fragment of any of those names. Returns (None, None) and says why when the
        input is ambiguous or unknown."""
        t = (text or '').strip()
        if not t:
            return None, None
        for marker in ('  [saved]',):
            t = t.split(marker)[0].strip()
        keys = getattr(self, '_jump_keys', [])
        exact = [k for k in keys if k[2] == t.lower()]
        if len(exact) == 1:
            self._jump_status('')
            return exact[0][0], exact[0][1]
        slots = self.image_names
        digits = t[1:] if t.startswith('#') else (t if t.isdigit() else None)
        if digits is not None and digits.isdigit():
            n = int(digits)
            if 1 <= n <= len(slots):
                self._jump_status('')
                return n - 1, None               # 1-based, to match the window title
            self._jump_status('no. %d?' % n)
            return None, None
        if exact:                                # same text for a field and a slice
            self._jump_status('several')
            return None, None
        hits = {}
        for slot, ch, key in keys:
            if t.lower() in key:
                hits[(slot, ch)] = (slot, ch)
        if len(hits) == 1:
            self._jump_status('')
            return list(hits.values())[0]
        # a fragment naming one field (several slices of it matched) is unambiguous
        field_hits = sorted({s for s, _ in hits})
        if len(field_hits) == 1:
            self._jump_status('')
            return field_hits[0], None
        if len(field_hits) > 1:
            self._jump_status('several')
            print('jump: "%s" matches %d fields - be more specific' % (t, len(field_hits)))
            return None, None
        self._jump_status('not found')
        return None, None
        return None

    def on_jump(self):
        """Jump to the chosen field (and slice), through the same unsaved-edits guard
        as Prev/Next."""
        slot, ch = self._resolve_jump_target(self.jump_var.get())
        if slot is None:
            return
        if slot == self.i and (ch is None or ch == self.channel):
            self._jump_status('current')
            return
        if self.fields is not None:
            self._navigate_to(slot, channel=ch)
            return
        # legacy mode: record the request and close the window for the caller's loop
        self.goto_index = slot
        if not self._leave('goto'):
            self.goto_index = None

    # ------------------------------------------------------------------
    # navigation. A navigation step is one FIELD in multi-spectral mode, so Prev/Next
    # walk the plate one specimen at a time and the slices are switched with Tab / 1-2-3.
    # ------------------------------------------------------------------
    def _slots(self):
        return len(self.fields) if self.fields is not None else 1

    def _confirm_leave(self):
        """Never lose work silently. Returns False when the user backs out."""
        if not self._dirty:
            return True
        which = ''
        if self.mode == 'spectral' and self._dirty_channels:
            which = ' (%s)' % ', '.join(str(c) for c in self._dirty_channels)
        answer = messagebox.askyesnocancel(
            "Unsaved edits",
            "Image %d%s has edits that have not been saved yet.\n\n"
            "Yes    - save and continue\n"
            "No     - continue without saving\n"
            "Cancel - stay on this image" % (self.i + 1, which))
        if answer is None:
            return False
        if answer:
            self.save_image()
        return True

    def _leave(self, action):
        """Legacy mode: close the window for the caller's loop, unless the user backs out
        of unsaved edits. Returns whether it actually left, so a cancelled jump can undo
        whatever state it had prepared."""
        if not self._confirm_leave():
            return False
        self.action = action
        self.root.destroy()
        return True

    def next_image(self):
        """Advance in place. On the last field, "Finish" ends the run."""
        if self.fields is not None:
            if self.i < self._slots() - 1:
                self._navigate_to(self.i + 1)
            else:
                self.quit_app()
            return
        self._leave('next')

    def prev_image(self):
        """Go back to the previous field, keeping unsaved edits in memory."""
        if self.i == 0:
            return
        if self.fields is not None:
            self._navigate_to(self.i - 1)
            return
        self._leave('prev')

    def on_close(self):
        """The window-manager close button behaves like "Next"."""
        if self.fields is not None:
            if self.i < self._slots() - 1:
                self._navigate_to(self.i + 1)
            else:
                self.quit_app()
            return
        self._leave('next')

    def quit_app(self):
        """End the program: ask about unsaved edits, remember where we stopped, close."""
        if not self._confirm_leave():
            return
        if self.folder is not None:
            save_state(self.folder, self.image_names[self.i], self.state_path,
                       channel=self.channel)
        self.action = 'quit'
        self.root.destroy()


def plate_report(fields, output_path, unpaired, sample=12):
    """Say, once at startup, what kind of plate this is and how the slices group.
    Grouping is automatic, so it has to be visible: an operator who cannot see which
    slices the app decided are one frame cannot trust the combined mask.

    Only a spread of fields is measured here (and only that many masks are opened to
    look for empty ones) - a plate can hold thousands of files and startup has to stay
    instant. The current field is always measured exactly, at load."""
    done = saved_names(output_path)
    slices = sum(len(f['channels']) for f in fields)
    print('%d slices in %d fields' % (slices, len(fields)))
    if unpaired:
        print('  WARNING: %d file(s) had no counterpart and were skipped: %s'
              % (len(unpaired), ', '.join(os.path.basename(p) for p in unpaired[:6])))
    saved = sum(1 for f in fields for c in f['channels'] if f['stems'][c] in done)
    print('  %d of %d slices already have an exported mask (they will open from that)'
          % (saved, slices))
    step = max(1, len(fields) // sample)
    look = fields[::step][:sample]
    yes = no = unknown = 0
    print('  frames: %s' % ('all excitations of a well+session are one frame '
                            '(registered upstream; nothing is measured or resampled)'
                            if FRAMES != 'measured'
                            else 'measured per field (FRAMES = measured)'))
    for f in look:
        chans = ','.join(str(c) for c in f['channels'])
        if len(f['channels']) < 2:
            print('  %-10s %-22s single slice' % (f['label'], chans))
            continue
        if FRAMES != 'measured':
            print('  %-10s %-22s one frame: %s'
                  % (f['label'], chans, '+'.join(str(c) for c in f['channels'])))
            continue
        reg = measure_registration(f['files'])
        frames = ['+'.join(g) for g in reg['frames'] if len(g) > 1]
        for v in reg['pairs'].values():
            if v['verdict'] == 'yes':
                yes += 1
            elif v['verdict'] == 'uncertain':
                unknown += 1
            else:
                no += 1
        bits = []
        for (a, b), v in reg['pairs'].items():
            ph, ge = v['phase'], v['geometry']
            phase_txt = ('phase %.0f,%0.f conf %.2f' % ph) if ph else 'phase n/a (sizes differ)'
            shape_txt = ('field %.0f px apart, area x%.2f' % ge) if ge else 'field shape not measurable'
            bits.append('%s/%s %-9s (%s; %s)' % (a, b, v['verdict'], phase_txt, shape_txt))
        print('  %-10s %-22s frame: %s%s'
              % (f['label'], ','.join(str(c) for c in f['channels']),
                 ', '.join(frames) if frames else 'none proven',
                 '  |  UNDECIDED: ' + ', '.join('%s/%s' % ab for ab in reg['uncertain'])
                 if reg['uncertain'] else ''))
        for b in bits:
            print('      ' + b)
    if FRAMES == 'measured' and len(fields) > sample:
        print('  ... measured on %d of %d fields: %d pairs one frame, %d not, %d undecided'
              % (len(look), len(fields), yes, no, unknown))


def export_folder_for(plate_folder, default=None):
    """The export folder that belongs to a plate, by the naming convention:
    the experiment folder names where the data came from, and its number picks the
    output folder.

        Fluorescent_markers_006-1  ->  exported_masksF6
        Fluorescent_markers_008-1  ->  exported_masksF8
        Fluorescent_test_010-1     ->  exported_masksF10

    Only returns a derived name when that folder actually exists, so an unrecognised
    folder falls back to the default rather than inventing an empty output directory."""
    name = str(plate_folder).replace('\\', '/').rstrip('/')
    base = name.rsplit('/', 1)[-1]
    m = re.search(r'(\d+)', base)
    if m:
        guess = 'exported_masksF%d' % int(m.group(1))
        if os.path.isdir(guess):
            return guess
    return default


def main(path_to_images=path_to_images,
         output_path=output_path,
         start_index=None,
         state_path=STATE_FILENAME,
         multispectral=None):
    """Run the editor over one folder. Returns the navigation slot it ended on: a
    field when the plate groups, an image otherwise.

    start_index=None means "wherever you left off": the remembered spot for this
    folder, or failing that the first slice that has no saved mask yet. Pass
    output_path=None to pick the export folder from the plate name (`export_folder_for`).
    """
    if output_path is None:
        output_path = export_folder_for(path_to_images, output_path)
    os.makedirs(output_path, exist_ok=True)

    unmod_imgs = natsorted(find_files(path_to_images, '.png', '_img'))
    mask_imgs = natsorted(find_files(path_to_images, '.png', '_mask'))
    pairs, unpaired = pair_by_stem(unmod_imgs, mask_imgs)
    if not pairs:
        print('no _img / _mask image pairs found in %s' % path_to_images)
        return 0

    fields, mode = build_fields(pairs, multispectral)
    names = field_names(fields)
    slot, channel = resolve_start_slot(fields, output_path, path_to_images,
                                       state_path, start_index)
    print('folder %s (%s mode):' % (path_to_images, mode))
    plate_report(fields, output_path, unpaired)
    label = fields[slot]['label']
    print('starting at %s%s' % (label, ' / %s' % channel if channel else ''))

    # One window, one editor, one mainloop for the whole run: navigation swaps the
    # field in place, so nothing is torn down and rebuilt between images and the
    # prefetched neighbours (every slice of them) are reused.
    root = tk.Tk()
    app = ImageEditor(root, path2=fields[slot]['files'][channel][1],
                      path3=fields[slot]['files'][channel][0], i=slot,
                      export_path=output_path, total=len(fields),
                      image_names=names, fields=fields, channel=channel, mode=mode,
                      state_path=state_path, folder=path_to_images)
    root.mainloop()

    print('Quit requested')
    return app.i


if __name__ == "__main__":
    main()
