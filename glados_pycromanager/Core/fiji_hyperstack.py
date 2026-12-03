"""Make an NDTiff dataset open in Fiji as an ImageJ hyperstack (in place, reversible).

NDTiff keeps the axes of every image (``r1``, ``z``, ``time`` ...) only in
``NDTiff.index``. Fiji reads the ``.tif`` as a plain TIFF and shows one flat stack in
acquisition order. This module makes each ``.tif`` itself an ImageJ hyperstack:

    fastest-varying index axis -> ImageJ "channels" (c)
    next                       -> "slices"   (z)
    slowest                    -> "frames"   (t)

ImageJ's order is always c fastest, then z, then t. Mapping by *nesting* rather than by
name keeps the new IFD chain running forwards through the file (``r1 > z > time`` gives
c = time, z = z, t = r1).

Port of SIMController's ``+gladosacq/fiji_hyperstack.m``; the file format is shared and
MATLAB reads and undoes it, so do not change it:

- Pixels, per-image metadata and ``NDTiff.index`` stay byte-identical. Appended to each
  ``.tif``: the ImageJ description, two RATIONALs (pixels per micron) and a *new* chain
  of IFDs (copies of the original ones, pointing at the same pixels) in ImageJ order.
  TIFF header bytes 4-7 then point at the new chain.
- The description (tag 270 on the first new IFD) has **no** ``images=`` key: with it,
  ImageJ assumes contiguous images and reads garbage, because NDTiff puts an IFD and
  metadata between images. Without it, ImageJ follows the IFD chain.
- ``ndtiff_ifd0`` / ``ndtiff_length`` in the description make it undoable byte-exact:
  restore bytes 4-7, truncate (`undo_dataset`).
- Images are ordered by index *coordinate*, so a snake z loop shows z bottom -> top in
  every repeat. ImageJ's File > Open needs strictly increasing pixel offsets along the
  chain and stops at the first backwards one ("Unexpected image offset"); File > Import >
  TIFF Virtual Stack follows any order. ``order`` in the result says which applies.

Pure file I/O: no Qt, no napari, no hardware.
"""
from __future__ import annotations

import json
import logging
import os
import re
import struct

logger = logging.getLogger(__name__)

INDEX_NAME = "NDTiff.index"
IMAGEJ_VERSION = "1.54p"
TAG_DESCRIPTION = 270
TAG_STRIP_OFFSETS = 273
TAG_X_RESOLUTION = 282
TAG_Y_RESOLUTION = 283
TAG_RESOLUTION_UNIT = 296
TAG_MM_METADATA = 51123
TYPE_ASCII, TYPE_SHORT, TYPE_LONG, TYPE_RATIONAL = 2, 3, 4, 5
MAX_CLASSIC_TIFF = 2 ** 32

ORDER_FILE = "file"
ORDER_VIRTUAL = "index (virtual stack)"
VIRTUAL_STACK_HINT = ("the images are not in file order here (e.g. a snake loop): open with "
                      "Fiji File > Import > TIFF Virtual Stack. File > Open reads the file "
                      "front to back and stops at the first earlier frame "
                      "(\"Unexpected image offset\").")


class FijiHyperstackError(RuntimeError):
    pass


# --------------------------------------------------------------------------- index


def read_index(folder):
    """Entries of ``NDTiff.index`` in acquisition order (file, then pixel offset).

    Each entry: ``{"axes": dict, "file": str, "offset": int}`` (offset = pixel offset).
    """
    path = os.path.join(folder, INDEX_NAME)
    with open(path, "rb") as handle:
        raw = handle.read()
    entries, pos = [], 0
    while pos + 4 <= len(raw):
        (n,) = struct.unpack_from("<I", raw, pos)
        pos += 4
        if pos + n > len(raw):
            break
        axes = json.loads(raw[pos:pos + n].decode("utf-8"))
        pos += n
        if pos + 4 > len(raw):
            break
        (n,) = struct.unpack_from("<I", raw, pos)
        pos += 4
        if pos + n + 32 > len(raw):
            break
        name = raw[pos:pos + n].decode("utf-8")
        pos += n
        (offset,) = struct.unpack_from("<I", raw, pos)
        pos += 32
        entries.append({"axes": axes, "file": name, "offset": offset})
    if not entries:
        raise FijiHyperstackError(f"no images in {path}")
    file_no = {}
    for e in entries:
        file_no.setdefault(e["file"], len(file_no))
    entries.sort(key=lambda e: (file_no[e["file"]], e["offset"]))
    return entries


def grid_axes(entries):
    """Varying axes fastest -> slowest, ``[c, z, t]`` dims and each image's 0-based
    position in ImageJ (c fastest) order. Returns ``(names, dims, pos, why)``; names is
    empty (and `why` says why) when the dataset cannot be a hyperstack."""
    keys = sorted({k for e in entries for k in e["axes"]})
    n = len(entries)
    columns = []
    for key in keys:
        values, labels = [], {}
        for e in entries:
            v = e["axes"].get(key)
            if isinstance(v, bool) or v is None:
                return [], [1, 1, 1], [], "axes are missing or not numeric in NDTiff.index"
            if isinstance(v, str):  # a channel name: its order of first appearance
                v = labels.setdefault(v, len(labels))
            elif isinstance(v, (int, float)) and float(v).is_integer():
                v = int(v)
            else:
                return [], [1, 1, 1], [], "axes are missing or not numeric in NDTiff.index"
            values.append(v)
        columns.append(values)
    changes = [sum(1 for a, b in zip(col, col[1:]) if a != b) for col in columns]
    varying = [i for i, c in enumerate(changes) if c > 0]
    if not varying:
        return [], [1, 1, 1], [], "only one axis position"
    if len(varying) > 3:
        return [], [1, 1, 1], [], f"{len(varying)} varying axes (ImageJ has 3)"
    if len(varying) == 1:
        return [], [1, 1, 1], [], f"only one axis ({keys[varying[0]]}): already a plain stack"
    varying.sort(key=lambda i: -changes[i])  # most changes = fastest; stable
    names = [keys[i] for i in varying]
    cols = []
    for i in varying:
        low = min(columns[i])
        cols.append([v - low for v in columns[i]])
    sizes = [max(c) + 1 for c in cols]
    total = 1
    for s in sizes:
        total *= s
    rows = list(zip(*cols))
    if total != n or len(set(rows)) != n:
        return [], [1, 1, 1], [], (f"{n} images do not fill the "
                                   f"{' x '.join(str(s) for s in sizes)} grid of the axes "
                                   "once each")
    strides = [1]
    for s in sizes[:-1]:
        strides.append(strides[-1] * s)
    pos = [sum(r[j] * strides[j] for j in range(len(r))) for r in rows]
    dims = (sizes + [1, 1, 1])[:3]
    return names, dims, pos, ""


# --------------------------------------------------------------------------- TIFF


def _read_header(handle, fn):
    handle.seek(0)
    head = handle.read(8)
    if len(head) < 8 or head[:4] != b"II*\x00":
        raise FijiHyperstackError(f"{fn} is not a little-endian classic TIFF")
    return struct.unpack_from("<I", head, 4)[0]


def _read_ifd(handle, offset):
    handle.seek(offset)
    (count,) = struct.unpack("<H", handle.read(2))
    raw = handle.read(12 * count + 4)
    entries = [raw[12 * i:12 * i + 12] for i in range(count)]
    (next_offset,) = struct.unpack_from("<I", raw, 12 * count)
    return entries, next_offset


def _tag(entry):
    return struct.unpack_from("<H", entry, 0)[0]


def _count_value(entry):
    return struct.unpack_from("<II", entry, 4)


def _entry(tag, type_, count, value):
    if type_ == TYPE_SHORT:
        return struct.pack("<HHIHH", tag, type_, count, value, 0)
    return struct.pack("<HHII", tag, type_, count, value)


def _set_entry(entries, new):
    tag = _tag(new)
    out = [e for e in entries if _tag(e) != tag] + [new]
    out.sort(key=_tag)
    return out


def _read_description(handle, entries):
    for e in entries:
        if _tag(e) == TAG_DESCRIPTION:
            count, offset = _count_value(e)
            if 4 < count < 1_000_000:
                handle.seek(offset)
                return handle.read(count).split(b"\x00", 1)[0].decode("latin-1")
    return ""


def first_description(fn):
    """ImageDescription of the file's current first IFD ('' when none)."""
    with open(fn, "rb") as handle:
        entries, _ = _read_ifd(handle, _read_header(handle, fn))
        return _read_description(handle, entries)


def is_hyperstack_description(desc):
    return desc.startswith("ImageJ=") and "hyperstack=true" in desc


def _description_int(desc, key):
    m = re.search(rf"(?m)^{re.escape(key)}=(\d+)\s*$", desc)
    return int(m.group(1)) if m else None


def undo_file(fn):
    """Restore the original header and length if the first IFD carries our keys."""
    desc = first_description(fn)
    ifd0 = _description_int(desc, "ndtiff_ifd0")
    length = _description_int(desc, "ndtiff_length")
    if ifd0 is None or length is None:
        return "not patched"
    with open(fn, "r+b") as handle:
        handle.seek(4)
        handle.write(struct.pack("<I", ifd0))
        handle.truncate(length)
        handle.flush()
        os.fsync(handle.fileno())
    return "undone"


def _metadata_pixel_size(handle, entries):
    """``pixel_size_um`` / ``PixelSizeUm`` from an image's NDTiff metadata JSON."""
    for e in entries:
        if _tag(e) != TAG_MM_METADATA:
            continue
        count, offset = _count_value(e)
        if count <= 4 or count > 1_000_000:
            return None
        handle.seek(offset)
        text = handle.read(count).decode("utf-8", "replace")
        m = re.search(r'"(?:pixel_size_um|PixelSizeUm)"\s*:\s*"?([0-9.eE+-]+)', text)
        if m:
            try:
                value = float(m.group(1))
            except ValueError:
                return None
            if value > 0 and value == value and value != float("inf"):
                return value
    return None


def build_description(dims, names, ifd0, length, *, z_spacing_um=None, unit=False,
                      writer="Gladoscopy"):
    names = (list(names) + ["", "", ""])[:3]
    s = (f"ImageJ={IMAGEJ_VERSION}\nchannels={dims[0]}\nslices={dims[1]}\n"
         f"frames={dims[2]}\nhyperstack=true\nmode=grayscale\nloop=false\n")
    if unit or z_spacing_um:
        s += "unit=micron\n"
    if z_spacing_um and dims[1] > 1:
        s += f"spacing={z_spacing_um:.6g}\n"
    s += (f"ndtiff_axes={names[0]},{names[1]},{names[2]}\nndtiff_ifd0={ifd0}\n"
          f"ndtiff_length={length}\nndtiff_writer={writer}\n")
    return s


def patch_file(fn, offsets, dims, names, *, z_spacing_um=None, pixel_size_um=None,
               writer="Gladoscopy"):
    """Append the description and a new IFD chain (images at `offsets`, in that order)
    and point the header at it. Starts from the original (undoes a previous patch)."""
    undo_file(fn)
    with open(fn, "r+b") as handle:
        ifd0 = _read_header(handle, fn)
        handle.seek(0, os.SEEK_END)
        length = handle.tell()

        by_strip, seen, at = {}, set(), ifd0
        while 0 < at < length and at not in seen:
            seen.add(at)
            entries, nxt = _read_ifd(handle, at)
            strip = [e for e in entries if _tag(e) == TAG_STRIP_OFFSETS]
            if not strip or _count_value(strip[0])[0] != 1:
                raise FijiHyperstackError(f"{fn}: an IFD without a single strip")
            by_strip[_count_value(strip[0])[1]] = [e for e in entries
                                                  if _tag(e) != TAG_DESCRIPTION]
            at = nxt
        missing = [o for o in offsets if o not in by_strip]
        if missing:
            raise FijiHyperstackError(f"{fn}: {len(missing)} indexed images have no IFD")
        ifds = [list(by_strip[o]) for o in offsets]
        if pixel_size_um is None:
            pixel_size_um = _metadata_pixel_size(handle, ifds[0])

        text = build_description(dims, names, ifd0, length, z_spacing_um=z_spacing_um,
                                 unit=pixel_size_um is not None, writer=writer)
        desc = text.encode("ascii", "replace") + b"\x00"
        desc_block = desc + b"\x00" * (len(desc) % 2)  # keep IFDs word aligned
        pad = b"\x00" * (length % 2)
        desc_offset = length + len(pad)
        ifds[0] = _set_entry(ifds[0], _entry(TAG_DESCRIPTION, TYPE_ASCII, len(desc),
                                             desc_offset))
        rationals = b""
        if pixel_size_um is not None:
            # XY calibration on the first IFD (ImageJ reads it there): pixels per micron
            # as a new rational; ResolutionUnit none, the unit is "unit=micron".
            r_offset = desc_offset + len(desc_block)
            den = 1_000_000
            num = int(round(den / pixel_size_um))
            rationals = struct.pack("<IIII", num, den, num, den)
            ifds[0] = _set_entry(ifds[0], _entry(TAG_X_RESOLUTION, TYPE_RATIONAL, 1, r_offset))
            ifds[0] = _set_entry(ifds[0], _entry(TAG_Y_RESOLUTION, TYPE_RATIONAL, 1,
                                                 r_offset + 8))
            ifds[0] = _set_entry(ifds[0], _entry(TAG_RESOLUTION_UNIT, TYPE_SHORT, 1, 1))

        start = desc_offset + len(desc_block) + len(rationals)
        positions, cursor = [], start
        for entries in ifds:
            positions.append(cursor)
            cursor += 2 + 12 * len(entries) + 4
        if cursor >= MAX_CLASSIC_TIFF:
            raise FijiHyperstackError(f"{fn} would exceed 4 GB")
        blocks = []
        for k, entries in enumerate(ifds):
            nxt = positions[k + 1] if k + 1 < len(ifds) else 0
            blocks.append(struct.pack("<H", len(entries)) + b"".join(entries)
                          + struct.pack("<I", nxt))
        handle.seek(length)
        handle.write(pad + desc_block + rationals + b"".join(blocks))
        handle.flush()
        handle.seek(4)
        handle.write(struct.pack("<I", positions[0]))
        handle.flush()
        os.fsync(handle.fileno())
    return "patched"


# --------------------------------------------------------------------------- dataset


def default_writer():
    """``Gladoscopy <version> (<commit>)``, as recorded in ``ndtiff_writer=``."""
    from glados_pycromanager.Core.acquisition_metadata import _glados_version, glados_commit
    version = _glados_version() or "unknown"
    commit = glados_commit()
    return f"Gladoscopy {version}" + (f" ({commit[:12]})" if commit else "")


def is_ndtiff_folder(path):
    return bool(path) and os.path.isfile(os.path.join(str(path), INDEX_NAME))


def patch_dataset(folder, *, z_spacing_um=None, pixel_size_um=None, writer=None,
                  log=None):
    """Patch every ``.tif`` of the NDTiff dataset in `folder`. Never raises for a dataset
    that cannot be a hyperstack: the result says why (``status``).

    Returns ``{"status", "dims" [c, z, t], "axes" [c, z, t axis names], "order",
    "files": [{"file", "status", "dims"}]}``. ``order`` is ``"file"`` when File > Open
    works and ``"index (virtual stack)"`` when Fiji needs File > Import > TIFF Virtual
    Stack (index order is not file order).
    """
    log = log or logger.info
    folder = str(folder)
    writer = writer or default_writer()
    entries = read_index(folder)
    files = list(dict.fromkeys(e["file"] for e in entries))
    names, dims, pos, why = grid_axes(entries)
    info = {"status": "", "dims": list(dims), "axes": (names + ["", "", ""])[:3],
            "order": None, "files": []}
    if not names:
        info["status"] = f"skipped: {why}"
        info["files"] = [{"file": f, "status": info["status"], "dims": None} for f in files]
        log(f"fiji_hyperstack: {folder} left as is ({why}).")
        return info
    # spacing= is the z step, so only when the ImageJ slice axis is the z axis
    if names[1:2] != ["z"]:
        z_spacing_um = None
    c, z = dims[0], dims[1]
    backwards = False
    for fname in files:
        own = sorted(((pos[i], e["offset"]) for i, e in enumerate(entries)
                      if e["file"] == fname))
        pk = [p for p, _ in own]
        offsets = [o for _, o in own]
        n, p0 = len(pk), pk[0]
        d = None
        if pk == list(range(p0, p0 + n)):  # a contiguous run in ImageJ order
            if len(files) == 1:
                d = list(dims)
            elif p0 % (c * z) == 0 and n % (c * z) == 0:
                d = [c, z, n // (c * z)]
            elif p0 % c == 0 and n % c == 0:
                d = [c, n // c, 1]
        path = os.path.join(folder, fname)
        prev = first_description(path)
        if d is None:
            status = "skipped: this file does not hold whole planes"
        elif is_hyperstack_description(prev) and _description_int(prev, "ndtiff_ifd0") is None:
            status = "already a hyperstack (not ndtiff-undoable); not rewritten"
            d = [_description_int(prev, k) for k in ("channels", "slices", "frames")]
        else:
            status = patch_file(path, offsets, d, names, z_spacing_um=z_spacing_um,
                                pixel_size_um=pixel_size_um, writer=writer)
            if any(b < a for a, b in zip(offsets, offsets[1:])):
                backwards = True
                status = "patched (open as virtual stack)"
        info["files"].append({"file": fname, "status": status, "dims": d})
        dstr = "-" if d is None else f"c={d[0]}, z={d[1]}, t={d[2]}"
        log(f"fiji_hyperstack: {fname}: {status} ({dstr}; {' / '.join(names)})")
    patched = [f for f in info["files"] if f["status"].startswith("patched")]
    info["status"] = "patched" if patched else "skipped: no file could be patched"
    info["order"] = ORDER_VIRTUAL if backwards else ORDER_FILE
    if backwards:
        log("fiji_hyperstack: " + VIRTUAL_STACK_HINT)
    return info


def undo_dataset(folder):
    """Undo the patch on every ``.tif`` of the dataset (byte-exact)."""
    files = list(dict.fromkeys(e["file"] for e in read_index(str(folder))))
    return {f: undo_file(os.path.join(str(folder), f)) for f in files}


# --------------------------------------------------------------------------- Glados


def z_step_um(plan):
    """|z step| of an `MDASequence` / `MDAPlan`, or None."""
    sequence = getattr(plan, "sequence", plan)  # MDAPlan wraps the MDASequence
    z_plan = getattr(sequence, "z_plan", None)
    if z_plan is None:
        return None
    try:
        positions = list(z_plan)
        if len(positions) >= 2:
            step = abs(float(positions[1]) - float(positions[0]))
            return step or None
    except Exception:  # noqa: BLE001
        pass
    step = getattr(z_plan, "step", None)
    return abs(float(step)) if step else None


def apply_after_mda(shared_data, dataset_path, recorder=None):
    """Patch a finished MDA's NDTiff dataset if the setting is on. Never raises.

    Called by the acquisition worker after the files are closed and before the MDA
    reports done (MATLAB clients check the files right after ``mda.finished``). The
    result goes to ``shared_data.mdaFijiHyperstack`` and, with Store metadata on, to
    ``<name>_metadata.json`` as ``fiji_hyperstack``.
    """
    try:
        cfg = getattr(getattr(shared_data, "config", None), "mda_config", None)
        enabled = getattr(cfg, "fiji_hyperstack", True)
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() in ("true", "1", "yes")
        if not enabled or not is_ndtiff_folder(dataset_path):
            return None
        plan = getattr(shared_data, "_mdaModeParams_useq", None)
        pixel = getattr(shared_data, "hw_pixel_size_um", None)
        result = patch_dataset(dataset_path, z_spacing_um=z_step_um(plan),
                               pixel_size_um=pixel if pixel and pixel > 0 else None)
    except Exception as exc:  # noqa: BLE001 -- never fail the run over this
        logger.exception("fiji_hyperstack: could not patch %s", dataset_path)
        result = {"status": f"failed: {exc}", "dims": None, "axes": None, "order": None,
                  "files": []}
    try:
        shared_data.mdaFijiHyperstack = result
    except Exception:  # noqa: BLE001
        pass
    if recorder is not None and getattr(recorder, "summary", None) is not None:
        recorder.summary["fiji_hyperstack"] = result
    return result
