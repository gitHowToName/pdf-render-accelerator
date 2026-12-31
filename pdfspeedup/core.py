"""PDF rendering accelerator for Skia/Chrome-generated PDFs.

Problem
-------
HeadlessChrome / Skia prints radial-gradient decorations as PatternType 2
shadings whose colour is a 2-input PostScript calculator function
(FunctionType 4). PDFium (Edge, Chrome, many viewers) interprets that
function per pixel, which can take tens of seconds per page.

Solution
--------
All page text, fonts, vector artwork, annotations, bookmarks and the tagged
structure tree are left untouched. Only the slow shading-based decorative
fills are rendered once into lossless RGB+alpha images and drawn back at the
exact same location (using the page's current transformation matrix).

Safety
------
The source file is only ever opened for reading. Output is written to a
temporary file and moved into place atomically, and only after the whole
document was processed. With verify_output=True the produced file is compared
against its source first (page count, extracted text, link annotations,
outline and rendered pixels); if verification fails nothing is written.
Encrypted or digitally signed PDFs are left untouched.
"""

from __future__ import annotations

import os
import re
import zlib
import tempfile
import shutil
from dataclasses import dataclass, field

try:
    import pikepdf
    try:
        import pymupdf
    except ImportError:  # PyMuPDF < 1.24.3 only ships the legacy "fitz" module
        import fitz as pymupdf
except ImportError as exc:  # pragma: no cover - dependency hint
    raise ImportError(
        "pdfspeedup requires pikepdf, PyMuPDF, numpy and Pillow; "
        "run: pip install -r requirements.txt"
    ) from exc

# ---------------------------------------------------------------------------
# Content-stream tokenizer / CTM tracker
# ---------------------------------------------------------------------------

_NUM = rb"[-+]?(?:\d+\.?\d*|\.\d+)"
_NAME = rb"/[^\s/\[\]<>(){}%]+"
_TOKEN_RE = re.compile(
    rb"%[^\r\n]*|" + _NAME + rb"|" + _NUM + rb"|\[|\]|<[0-9A-Fa-f]*>|"
    rb"\((?:\\.|[^\\)])*\)|[A-Za-z*'\"]{1,4}"
)
_FILL_PAINT_OPS = {b"f", b"f*", b"F", b"B", b"B*", b"b", b"b*"}
_STROKE_PAINT_OPS = {b"S", b"s", b"B", b"B*", b"b", b"b*"}
_PAINT_OPS = _FILL_PAINT_OPS | _STROKE_PAINT_OPS
_COLOR_SET_OPS = {b"scn", b"SCN", b"sc", b"SC"}
# Operators that end the reach of a colour set without painting with it (or
# that restore the graphics state / change the CTM). A slow colour set followed
# by one of these does not describe a self-contained fill; the forward scan
# stops instead of running on into a later, unrelated paint operator (which
# could otherwise pull an XObject / shading / inline image into the replaced
# range and drop it from the page).
_PAINT_STOP_OPS = {b"q", b"Q", b"cm", b"Do", b"sh", b"BI", b"EI", b"BT", b"ET",
                   # A plain colour / colourspace setter between "scn" and the
                   # paint operator replaces the pattern colour, so the paint
                   # does not consume the pattern any more. Stopping also keeps
                   # these state setters alive for the content that follows
                   # (replacing the range would silently delete them).
                   b"rg", b"RG", b"g", b"G", b"k", b"K", b"cs", b"CS"}


def mat_mul(m1, m2):
    """Compose two PDF matrices (row-vector convention): m1 followed by m2."""
    a, b, c, d, e, f = m1
    A, B, C, D, E, F = m2
    return (a * A + b * C, a * B + b * D,
            c * A + d * C, c * B + d * D,
            e * A + f * C + E, e * B + f * D + F)


def mat_inv(m):
    """Invert a PDF 2D affine matrix."""
    a, b, c, d, e, f = m
    det = a * d - b * c
    if abs(det) < 1e-12:
        raise ValueError("singular transformation matrix")
    ia, ib, ic, id_ = d / det, -b / det, -c / det, a / det
    return (ia, ib, ic, id_, -(e * ia + f * ic), -(e * ib + f * id_))


def mat_str(m):
    return " ".join(f"{v:.8g}" for v in m)


@dataclass
class Token:
    text: bytes
    start: int
    end: int
    kind: str  # 'name', 'num', 'op', 'other'
    ctm: tuple = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def tokenize_content(data: bytes) -> list[Token]:
    """Tokenize a PDF content stream while tracking the CTM at each token.

    Kept lightweight: only the handful of fields find_slow_groups() needs are
    stored, and numbers are detected by their first byte instead of a full
    regex match on every token (the old version spent ~12s here on 29 pages).
    """
    tokens = []
    append = tokens.append
    operands = []
    stack = []
    ctm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    for m in _TOKEN_RE.finditer(data):
        tok = m.group(0)
        first = tok[0:1]
        if first == b"%":  # comment: never part of the drawing state
            continue
        if first == b"/":
            kind = "name"
        elif first.isdigit() or first in (b"+", b"-", b"."):
            kind = "num"
            operands.append(float(tok))
        else:
            kind = "op"
        if tok == b"q":
            stack.append(ctm)
        elif tok == b"Q":
            if stack:
                ctm = stack.pop()
        elif tok == b"cm" and len(operands) >= 6:
            ctm = mat_mul(tuple(operands[-6:]), ctm)
        append(Token(tok, m.start(), m.end(), kind, ctm))
        if kind == "op" and tok not in (b"q", b"Q", b"cm"):
            operands = []
    return tokens


def read_page_content(page) -> bytes:
    """Read page content whether /Contents is a single stream or an array."""
    contents = page.get("/Contents")
    if contents is None:
        return b""
    if isinstance(contents, pikepdf.Array):
        return b"\n".join(item.read_bytes() for item in contents)
    return contents.read_bytes()


def page_resources(page):
    """Return a page's /Resources dictionary (honouring inheritance), or None.

    ``pikepdf.Page.Resources`` raises AttributeError when a page has no
    /Resources at all (valid PDF: the dictionary is optional and inheritable),
    so callers must tolerate None.
    """
    try:
        obj = page.obj
    except AttributeError:
        obj = page
    for _ in range(32):
        if obj is None:
            break
        try:
            res = obj.get("/Resources")
            parent = obj.get("/Parent")
        except AttributeError:
            break
        if res is not None:
            return res
        obj = parent
    return None


def strip_marks(data: bytes) -> bytes:
    """Remove tagged-PDF BDC/EMC markers from an isolated layer snippet."""
    pattern = rb"(?:/[A-Za-z0-9]+)?\s*(?:<</[^>]*>>\s*)?\bBDC\b|\bEMC\b"
    return re.sub(pattern, b" ", data)


# ---------------------------------------------------------------------------
# Slow-function / slow-pattern detection
# ---------------------------------------------------------------------------

def find_slow_functions(pdf) -> set[tuple[int, int]]:
    """Find PostScript calculator functions with 2 or more inputs."""
    slow = set()
    for obj in pdf.objects:
        if isinstance(obj, pikepdf.Stream) and int(obj.get("/FunctionType", -1)) == 4:
            if len(obj.get("/Domain", [])) >= 4:
                slow.add(obj.objgen)
    return slow


def _shading_is_slow(shading, slow_funcs, seen=None) -> bool:
    if shading is None:
        return False
    if seen is None:
        seen = set()
    if shading.objgen[0] and shading.objgen in seen:
        return False
    if shading.objgen[0]:
        seen.add(shading.objgen)
    fn = shading.get("/Function")
    if fn is not None:
        fobj = fn.objgen if fn.objgen[0] else None
        if fobj in slow_funcs:
            return True
        if int(fn.get("/FunctionType", -1)) == 3:
            for sub in fn.get("/Functions", []):
                if _function_is_slow(sub, slow_funcs, seen):
                    return True
    return False


def _function_is_slow(fn, slow_funcs, seen=None) -> bool:
    if fn is None:
        return False
    if seen is None:
        seen = set()
    if fn.objgen[0]:
        if fn.objgen in slow_funcs:
            return True
        if fn.objgen in seen:  # guard against malformed cyclic function trees
            return False
        seen.add(fn.objgen)
    if int(fn.get("/FunctionType", -1)) == 3:
        for sub in fn.get("/Functions", []):
            if _function_is_slow(sub, slow_funcs, seen):
                return True
    return False


def pattern_is_slow(pattern, slow_funcs, seen=None) -> bool:
    """Recursively check whether a Pattern draws a slow PS-function shading."""
    if pattern is None:
        return False
    if seen is None:
        seen = set()
    if pattern.objgen[0]:
        if pattern.objgen in seen:
            return False
        seen.add(pattern.objgen)
    ptype = int(pattern.get("/PatternType", -1))
    if ptype == 2:
        return _shading_is_slow(pattern.get("/Shading"), slow_funcs, seen)
    if ptype == 1 and pattern._type_name == "stream":
        res = pattern.get("/Resources")
        if res is None:
            return False
        sub_patterns = res.get("/Pattern", {})
        try:
            body = pattern.read_bytes()
        except Exception:
            return False
        for m in re.finditer(rb"/(" + _NAME[1:] + rb")\s+s[Cc][Nn]", body):
            key = pikepdf.Name("/" + m.group(1).decode("latin-1"))
            if key in sub_patterns and pattern_is_slow(sub_patterns[key], slow_funcs, seen):
                return True
        # Shading directly referenced through a colour space is uncommon;
        # check shading patterns nested in the resource dictionary as well.
        for sub in sub_patterns.values():
            if int(sub.get("/PatternType", -1)) == 2 and _shading_is_slow(sub.get("/Shading"), slow_funcs, seen):
                return True
    return False


def find_slow_groups(page, page_index, tokens, slow_funcs):
    """Locate every slow-pattern paint operation in a page content stream."""
    res = page_resources(page)
    if res is None:
        return []
    pats = res.get("/Pattern")
    if pats is None:
        return []
    slow_names = set()
    try:
        pat_items = list(pats.items())
    except AttributeError:
        return []
    for name, pat in pat_items:
        if pattern_is_slow(pat, slow_funcs):
            try:
                slow_names.add(name.encode("latin-1") if isinstance(name, str) else bytes(name))
            except UnicodeEncodeError:
                continue
    if not slow_names:
        return []

    groups = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind == "op" and tok.text in _COLOR_SET_OPS:
            # operands of scn/SCN: ... /Name c/m/y/k ... scn  (pattern: last operand is /Name)
            j = i - 1
            while j >= 0 and tokens[j].kind != "op":
                j -= 1
            operands = tokens[j + 1:i]
            pattern_name = None
            for op in operands:
                if op.kind == "name" and op.text in slow_names:
                    pattern_name = op.text
            if pattern_name is None:
                i += 1
                continue
            # find the paint operator that consumes the current path. Only a
            # fill operator uses a non-stroking colour (scn/sc); a stroke
            # operator only uses a stroking colour (SCN/SC).
            allowed = _FILL_PAINT_OPS if tok.text in (b"scn", b"sc") else _STROKE_PAINT_OPS
            k = i + 1
            while k < n:
                t = tokens[k].text
                if t in allowed or t in _COLOR_SET_OPS or t in _PAINT_STOP_OPS or t in _PAINT_OPS:
                    break
                k += 1
            if k < n and tokens[k].text in allowed:
                start = tokens[j + 1].start
                end = tokens[k].end
                groups.append(dict(
                    page=page_index,
                    start=start,
                    end=end,
                    ctm=tok.ctm,
                    name=pattern_name,
                ))
                i = k + 1
                continue
        i += 1
    return groups


def _is_neutral_gap(gap: bytes) -> bool:
    """True if the bytes between two slow fills only set colour space / marks."""
    cleaned = strip_marks(gap)
    cleaned = re.sub(rb"/Pattern\s+c[sS]", b"", cleaned)
    cleaned = re.sub(rb"\s+", b"", cleaned)
    return cleaned == b""


def merge_adjacent_groups(data: bytes, groups: list[dict]) -> list[dict]:
    """Merge consecutive slow fills sharing the same CTM into one layer."""
    merged = []
    for g in groups:
        if merged:
            prev = merged[-1]
            if prev["ctm"] == g["ctm"] and _is_neutral_gap(data[prev["end"]:g["start"]]):
                prev["end"] = g["end"]
                continue
        merged.append(dict(g))
    return merged


# ---------------------------------------------------------------------------
# Layer rendering
# ---------------------------------------------------------------------------

def _copy_layer_resources(src_pdf, page, group_bytes, out_pdf, dst_page):
    """Copy the exact pattern / ExtGState entries a snippet references."""
    res = pikepdf.Dictionary()
    page_res = page_resources(page)
    if page_res is None:
        page_res = {}
    src_pats = page_res.get("/Pattern", {})
    used_pats = sorted({m.group(1).decode("latin-1")
                        for m in re.finditer(rb"/(" + _NAME[1:] + rb")\s+s[Cc][Nn]", group_bytes)})
    pat_res = pikepdf.Dictionary()
    for name in used_pats:
        key = "/" + name
        if key in src_pats:
            entry = src_pats[key]
            if entry.objgen[0] == 0:
                entry = src_pdf.make_indirect(entry)
            pat_res[key] = out_pdf.copy_foreign(entry)
    res["/Pattern"] = pat_res

    used_gs = sorted({m.group(1).decode("latin-1")
                      for m in re.finditer(rb"/(" + _NAME[1:] + rb")\s+gs\b", group_bytes)})
    if used_gs and "/ExtGState" in page_res:
        gs_res = pikepdf.Dictionary()
        src_gs = page_res["/ExtGState"]
        for name in used_gs:
            key = "/" + name
            if key in src_gs:
                entry = src_gs[key]
                if entry.objgen[0] == 0:
                    entry = src_pdf.make_indirect(entry)
                gs_res[key] = out_pdf.copy_foreign(entry)
        res["/ExtGState"] = gs_res
    dst_page.Resources = res


def render_group_pair(src_pdf, page_index, groups, data, tmp_dir, dpi):
    """Render all groups of one page in a single temp PDF.

    For each group two pages are added (over white and over black). Everything
    is saved and opened once, which removes the dominant I/O cost of the old
    per-group/per-pass approach. Returns a list of (white, black) uint8 arrays
    of shape (height, width, 3); conversion to float happens one pair at a time
    in arrays_to_rgba() to keep peak memory low.
    """
    import numpy as np

    page = src_pdf.pages[page_index]
    box = [float(x) for x in page.MediaBox]
    x0, y0 = box[0], box[1]
    w, h = box[2] - x0, box[3] - y0
    if w <= 0 or h <= 0:
        raise ValueError("page has an empty MediaBox")
    tmp = pikepdf.Pdf.new()
    path = os.path.join(tmp_dir, "_layers.pdf")
    try:
        for g in groups:
            snippet = strip_marks(data[g["start"]:g["end"]])
            for bg in ("white", "black"):
                dst = tmp.add_blank_page(page_size=(w, h))
                _copy_layer_resources(src_pdf, page, snippet, tmp, dst)
                content = b""
                if bg == "black":
                    content += b"0 0 0 rg " + f"0 0 {w:g} {h:g} re f ".encode("ascii") + b"\n"
                # The temp page always starts at (0, 0), so shift the snippet by
                # the negated MediaBox origin. Without this, content of pages
                # whose MediaBox does not start at 0/0 would be clipped wrong.
                shift = f"1 0 0 1 {-x0:g} {-y0:g} cm\n" if (x0 or y0) else ""
                content += ("q " + shift + mat_str(g["ctm"]) + " cm\n").encode("ascii")
                content += b"/Pattern cs /Pattern CS " + snippet + b"\nQ\n"
                dst.Contents = tmp.make_stream(content)
        tmp.save(path)
    finally:
        tmp.close()

    doc = pymupdf.open(path)
    try:
        pixels = []
        for i in range(len(doc)):
            pix = doc[i].get_pixmap(dpi=dpi, alpha=False)
            pixels.append(np.frombuffer(pix.samples, dtype=np.uint8)
                          .reshape(pix.height, pix.width, 3).copy())
    finally:
        doc.close()

    groups_px = []
    for gi in range(len(groups)):
        groups_px.append((pixels[2 * gi], pixels[2 * gi + 1]))
    return groups_px


def arrays_to_rgba(white, black):
    """Recover straight RGB + alpha from a white/black render pair."""
    import numpy as np
    from PIL import Image

    white = np.asarray(white, dtype=np.float64)
    black = np.asarray(black, dtype=np.float64)
    alpha = np.clip(1.0 - (white[..., 0] - black[..., 0]) / 255.0, 0, 1)
    rgb = np.where(alpha[..., None] > 0.002, black / np.maximum(alpha[..., None], 1e-4), 0.0)
    rgba = np.dstack([
        np.clip(rgb + 0.5, 0, 255).astype(np.uint8),
        np.clip(alpha * 255.0 + 0.5, 0, 255).astype(np.uint8),
    ])
    return Image.fromarray(rgba)


def add_image(pdf, img):
    """Embed a straight-RGB image with an 8-bit alpha soft mask."""
    import numpy as np
    from PIL import Image

    rgba = np.asarray(img)
    alpha = Image.fromarray(rgba[:, :, 3]).tobytes()
    rgb = rgba[:, :, :3].tobytes()
    # level 6 keeps the image lossless while being ~3x faster than level 9
    smask = pdf.make_stream(
        zlib.compress(alpha, 6),
        Width=img.width, Height=img.height,
        ColorSpace=pikepdf.Name("/DeviceGray"), BitsPerComponent=8,
        Filter=pikepdf.Name("/FlateDecode"),
        Type=pikepdf.Name("/XObject"), Subtype=pikepdf.Name("/Image"),
    )
    return pdf.make_stream(
        zlib.compress(rgb, 6),
        Width=img.width, Height=img.height,
        ColorSpace=pikepdf.Name("/DeviceRGB"), BitsPerComponent=8,
        Filter=pikepdf.Name("/FlateDecode"), SMask=smask,
        Type=pikepdf.Name("/XObject"), Subtype=pikepdf.Name("/Image"),
    )


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

@dataclass
class VerifyResult:
    ok: bool = True
    reason: str = ""
    mean_diff: float = 0.0
    max_diff: int = 0
    performed: bool = True  # False = verification was not requested


def verify(src: str, dst: str, check_pixels: bool = True, dpi: int = 72) -> VerifyResult:
    """Compare structure, text, links, outline and rendered pixels."""
    import numpy as np

    a = pymupdf.open(src)
    b = None
    try:
        b = pymupdf.open(dst)
        if len(a) != len(b):
            return VerifyResult(False, "page count changed")
        if a.get_toc() != b.get_toc():
            return VerifyResult(False, "outline changed")
        worst_mean = 0.0
        worst_max = 0
        for i in range(len(a)):
            if a[i].get_text("text") != b[i].get_text("text"):
                return VerifyResult(False, f"page {i+1}: text changed")
            la = [{k: v for k, v in d.items() if k not in ("xref", "id")}
                  for d in a[i].get_links()]
            lb = [{k: v for k, v in d.items() if k not in ("xref", "id")}
                  for d in b[i].get_links()]
            if la != lb:
                return VerifyResult(False, f"page {i+1}: links changed")
            if check_pixels:
                pa = a[i].get_pixmap(dpi=dpi, alpha=False)
                pb = b[i].get_pixmap(dpi=dpi, alpha=False)
                if pa.width != pb.width or pa.height != pb.height:
                    return VerifyResult(False, f"page {i+1}: size changed")
                aa = np.frombuffer(pa.samples, dtype=np.uint8)
                bb = np.frombuffer(pb.samples, dtype=np.uint8)
                diff = np.abs(aa.astype(np.int16) - bb.astype(np.int16))
                m = float(diff.mean())
                worst_mean = max(worst_mean, m)
                worst_max = max(worst_max, int(diff.max()))
                p999 = float(np.percentile(diff, 99.9))
                if m > 1.0 or p999 > 24 or int(diff.max()) > 90:
                    return VerifyResult(False, f"page {i+1}: visual mismatch (mean {m:.2f})", m, int(diff.max()))
        return VerifyResult(True, "", worst_mean, worst_max)
    finally:
        a.close()
        if b is not None:
            b.close()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def same_file(a: str, b: str) -> bool:
    """True if two paths refer to the same file.

    Covers case-insensitive file systems, symlinks, hard links and 8.3 short
    names, which a plain abspath() comparison misses on Windows.
    """
    try:
        if os.path.exists(a) and os.path.exists(b) and os.path.samefile(a, b):
            return True
    except OSError:
        pass
    try:
        ka = os.path.normcase(os.path.realpath(os.path.abspath(a)))
        kb = os.path.normcase(os.path.realpath(os.path.abspath(b)))
    except OSError:
        return False
    return ka == kb


def unique_path(path: str) -> str:
    """Return a non-existing path by appending " (1)", " (2)", ..."""
    base, ext = os.path.splitext(path)
    i = 1
    while True:
        candidate = f"{base} ({i}){ext}"
        if not os.path.exists(candidate):
            return candidate
        i += 1


def atomic_copy(src: str, dst: str) -> None:
    """Copy ``src`` over ``dst`` without ever exposing a half-written ``dst``.

    The data is written to a temporary file in the destination directory and
    then moved into place with os.replace(). If anything fails (disk full,
    permission denied, target locked by another program) the temporary file is
    removed and a pre-existing ``dst`` is left untouched.
    """
    out_dir = os.path.dirname(os.path.abspath(dst))
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".pdfspeedup_", suffix=".part", dir=out_dir)
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        try:
            with open(tmp, "r+b") as fh:
                os.fsync(fh.fileno())
        except OSError:
            pass
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def iter_pdf_files(folder: str, exclude_dirs=()):
    """Yield PDF files below ``folder`` (sorted, recursive).

    Our own output folders named "_optimized" are never descended into, so a
    second run over a parent folder cannot re-feed earlier outputs into the
    batch. Directories listed in ``exclude_dirs`` (e.g. a custom -o folder
    inside the input tree) are skipped as well.
    """
    excluded = set()
    for d in exclude_dirs:
        if d:
            try:
                excluded.add(os.path.normcase(os.path.realpath(os.path.abspath(d))))
            except OSError:
                pass
    for base, dirs, names in os.walk(folder):
        kept = []
        for d in sorted(dirs):
            if d.lower() == "_optimized":
                continue
            if excluded:
                full = os.path.join(base, d)
                try:
                    if os.path.normcase(os.path.realpath(os.path.abspath(full))) in excluded:
                        continue
                except OSError:
                    pass
            kept.append(d)
        dirs[:] = kept
        for n in sorted(names):
            if n.lower().endswith(".pdf"):
                yield os.path.join(base, n)


def _has_signature(pdf) -> bool:
    """True if the document carries a digital / certifying signature."""
    try:
        root = pdf.Root
        acro = root.get("/AcroForm")
        if acro is not None:
            try:
                if int(acro.get("/SigFlags", 0)) & 1:
                    return True
            except (TypeError, ValueError):
                pass
            stack = list(acro.get("/Fields", []))
            visited = 0
            while stack and visited < 10000:
                visited += 1
                field = stack.pop()
                if field is None:
                    continue
                try:
                    if str(field.get("/FT", "")) == "/Sig":
                        return True
                except Exception:
                    pass
                try:
                    stack.extend(field.get("/Kids", []))
                except Exception:
                    pass
        perms = root.get("/Perms")
        if perms is not None and ("/DocMDP" in perms or "/UR3" in perms):
            return True
    except Exception:
        # If the document structure cannot be inspected, do not modify it.
        return True
    return False


@dataclass
class OptimizeResult:
    ok: bool
    changed: bool = False
    layers: int = 0
    message: str = ""
    verify: VerifyResult = field(default_factory=VerifyResult)
    source_size: int = 0
    output_size: int = 0


def inspect_pdf(path: str) -> int:
    """Return the number of slow paint operations detected (0 = already fast).

    Encrypted and digitally signed PDFs are reported as 0 because they are
    never modified.
    """
    pdf = pikepdf.open(path)
    try:
        if pdf.is_encrypted or _has_signature(pdf):
            return 0
        slow = find_slow_functions(pdf)
        if not slow:
            return 0
        total = 0
        for i, page in enumerate(pdf.pages):
            data = read_page_content(page)
            tokens = tokenize_content(data)
            total += len(merge_adjacent_groups(data, find_slow_groups(page, i, tokens, slow)))
        return total
    finally:
        pdf.close()


def optimize_pdf(src: str, dst: str, *, verify_output: bool = False,
                 check_pixels: bool = True, dpi: int = 72,
                 layer_dpi: int = 144, progress=None) -> OptimizeResult:
    """Optimize one PDF without ever modifying the source.

    ``progress`` is an optional callable(pct: int, text: str).
    ``dst`` is only written after everything succeeded (and, with
    ``verify_output=True``, after verification passed), and is replaced
    atomically through a temporary file in the destination directory.
    """
    if same_file(src, dst):
        return OptimizeResult(False, message="refusing to overwrite the source file")
    if not 0 < layer_dpi <= 1200:
        raise ValueError("layer_dpi must be between 1 and 1200")
    if verify_output and dpi <= 0:
        raise ValueError("dpi must be positive")
    src_size = os.path.getsize(src)
    pdf = pikepdf.open(src)
    try:
        # Never touch encrypted/permission-protected or signed documents:
        # saving them would drop encryption (and its permissions) or invalidate
        # the signature.
        if pdf.is_encrypted:
            return OptimizeResult(True, changed=False, message="encrypted PDF left untouched",
                                  source_size=src_size, output_size=src_size)
        if _has_signature(pdf):
            return OptimizeResult(True, changed=False, message="digitally signed PDF left untouched",
                                  source_size=src_size, output_size=src_size)
        slow = find_slow_functions(pdf)
        if not slow:
            return OptimizeResult(True, changed=False, message="no slow PS functions found",
                                  source_size=src_size, output_size=src_size)

        total_groups = 0
        per_page = []
        for i, page in enumerate(pdf.pages):
            data = read_page_content(page)
            tokens = tokenize_content(data)
            groups = merge_adjacent_groups(data, find_slow_groups(page, i, tokens, slow))
            per_page.append((data, groups))
            total_groups += len(groups)
    finally:
        pdf.close()

    if total_groups == 0:
        return OptimizeResult(True, changed=False, message="no slow gradient fills found",
                              source_size=src_size, output_size=src_size)

    with tempfile.TemporaryDirectory(prefix="pdfspeedup_") as tmp_dir:
        pdf = pikepdf.open(src)
        replaced = 0
        try:
            for pi, (data, groups) in enumerate(per_page):
                if not groups:
                    continue
                page = pdf.pages[pi]
                box = [float(x) for x in page.MediaBox]
                pw, ph = box[2] - box[0], box[3] - box[1]
                if pw <= 0 or ph <= 0:
                    raise ValueError("page has an empty MediaBox")
                # Maps the unit image square onto the page's MediaBox in
                # default user space (including a non-zero MediaBox origin).
                target = (pw, 0.0, 0.0, ph, box[0], box[1])
                res = page_resources(page)
                if res is None:
                    res = pikepdf.Dictionary()
                    page.obj[pikepdf.Name("/Resources")] = res
                xobjs = res.get("/XObject")
                if xobjs is None:
                    xobjs = pikepdf.Dictionary()
                    res[pikepdf.Name("/XObject")] = xobjs
                # Render every gradient group of this page in one pass.
                pairs = render_group_pair(pdf, pi, groups, data, tmp_dir, dpi=layer_dpi)
                replacements = []
                for gi, g in enumerate(groups):
                    img = arrays_to_rgba(*pairs[gi])
                    im = add_image(pdf, img)
                    name = f"/SpdL{pi}_{gi}"
                    xobjs[name] = im
                    matrix = mat_mul(target, mat_inv(g["ctm"]))
                    draw = (" q " + mat_str(matrix) + f" cm {name} Do Q ").encode("ascii")
                    replacements.append((g["start"], g["end"], draw))
                    replaced += 1
                    if progress:
                        pct = int(10 + 80 * replaced / total_groups)
                        progress(pct, f"replacing gradient {replaced}/{total_groups}")
                for start, end, draw in reversed(replacements):
                    data = data[:start] + draw + data[end:]
                page.Contents = pikepdf.Stream(pdf, data)
                if progress:
                    progress(int(10 + 80 * (pi + 1) / len(per_page)), f"page {pi+1}/{len(per_page)}")
            tmp_out = os.path.join(tmp_dir, "output.pdf")
            pdf.save(tmp_out, compress_streams=True,
                     object_stream_mode=pikepdf.ObjectStreamMode.disable)
        finally:
            pdf.close()

        if progress:
            progress(92, "verifying output")
        if verify_output:
            vr = verify(src, tmp_out, check_pixels=check_pixels, dpi=dpi)
        else:
            vr = VerifyResult(ok=True, performed=False)
        if not vr.ok:
            # Nothing has been written to dst yet, so the source, any previous
            # output and the folder stay exactly as they were.
            return OptimizeResult(False, message="verification failed: " + vr.reason, verify=vr)
        atomic_copy(tmp_out, dst)
        return OptimizeResult(True, changed=True, layers=replaced, verify=vr,
                              source_size=src_size, output_size=os.path.getsize(dst))
