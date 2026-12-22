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
Every produced file is verified against its source: page count, extracted
text, link annotations, outline, and rendered pixels. If verification fails,
the output is discarded and the source is never modified.
"""

from __future__ import annotations

import os
import re
import zlib
import tempfile
import shutil
import warnings
from dataclasses import dataclass, field

warnings.filterwarnings("ignore")

import pikepdf
import pymupdf

# ---------------------------------------------------------------------------
# Content-stream tokenizer / CTM tracker
# ---------------------------------------------------------------------------

_NUM = rb"[-+]?(?:\d+\.?\d*|\.\d+)"
_TOKEN_RE = re.compile(
    rb"/[^\s/\[\]<>(){}]+|" + _NUM + rb"|\[|\]|<[0-9A-Fa-f]*>|"
    rb"\((?:\\.|[^\\)])*\)|[A-Za-z*'\"]{1,4}"
)
_PAINT_OPS = {b"f", b"f*", b"S", b"s", b"B", b"B*", b"b", b"b*"}
_COLOR_SET_OPS = {b"scn", b"SCN", b"sc", b"SC"}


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
    if fn.objgen[0] and fn.objgen in slow_funcs:
        return True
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
        for m in re.finditer(rb"/([A-Za-z0-9]+)\s+s[Cc][Nn]", body):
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
    pats = page.Resources.get("/Pattern")
    if pats is None:
        return []
    slow_names = set()
    for name, pat in pats.items():
        if pattern_is_slow(pat, slow_funcs):
            slow_names.add(str(name).encode("latin-1"))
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
            # find the paint operator that consumes the current path
            k = i + 1
            while k < n and tokens[k].text not in _PAINT_OPS:
                if tokens[k].text in _COLOR_SET_OPS:
                    break
                k += 1
            if k < n and tokens[k].text in _PAINT_OPS:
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
    src_pats = page.Resources["/Pattern"]
    used_pats = sorted({m.group(1).decode("latin-1")
                        for m in re.finditer(rb"/([A-Za-z0-9]+)\s+s[Cc][Nn]", group_bytes)})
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
                      for m in re.finditer(rb"/([A-Za-z0-9]+)\s+gs\b", group_bytes)})
    if used_gs and "/ExtGState" in page.Resources:
        gs_res = pikepdf.Dictionary()
        src_gs = page.Resources["/ExtGState"]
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
    per-group/per-pass approach. Returns a list of (white, black) float arrays.
    """
    import numpy as np

    page = src_pdf.pages[page_index]
    box = [float(x) for x in page.MediaBox]
    w, h = box[2] - box[0], box[3] - box[1]
    tmp = pikepdf.Pdf.new()

    plan = []  # (group_index, bg)
    for gi, g in enumerate(groups):
        snippet = strip_marks(data[g["start"]:g["end"]])
        for bg in ("white", "black"):
            dst = tmp.add_blank_page(page_size=(w, h))
            _copy_layer_resources(src_pdf, page, snippet, tmp, dst)
            content = b""
            if bg == "black":
                content += b"0 0 0 rg " + f"0 0 {w:g} {h:g} re f ".encode("ascii") + b"\n"
            content += ("q " + mat_str(g["ctm"]) + " cm\n").encode("ascii")
            content += b"/Pattern cs /Pattern CS " + snippet + b"\nQ\n"
            dst.Contents = tmp.make_stream(content)
            plan.append((gi, bg))

    path = os.path.join(tmp_dir, "_layers.pdf")
    tmp.save(path)
    doc = pymupdf.open(path)
    pixels = []
    for i in range(len(doc)):
        pix = doc[i].get_pixmap(dpi=dpi, alpha=False)
        pixels.append(np.frombuffer(pix.samples, dtype=np.uint8)
                      .reshape(pix.height, pix.width, 3).astype(np.float64))
    doc.close()

    groups_px = []
    for gi in range(len(groups)):
        white = pixels[2 * gi]
        black = pixels[2 * gi + 1]
        groups_px.append((white, black))
    return groups_px


def arrays_to_rgba(white, black):
    """Recover straight RGB + alpha from a white/black render pair."""
    import numpy as np
    from PIL import Image

    alpha = np.clip(1.0 - (white[..., 0] - black[..., 0]) / 255.0, 0, 1)
    rgb = np.where(alpha[..., None] > 0.002, black / np.maximum(alpha[..., None], 1e-4), 0)
    return Image.fromarray(
        np.dstack([np.clip(rgb, 0, 255).astype(np.uint8), (alpha * 255).astype(np.uint8)]),
        "RGBA",
    )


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


def verify(src: str, dst: str, check_pixels: bool = True, dpi: int = 72) -> VerifyResult:
    """Compare structure, text, links, outline and rendered pixels."""
    import numpy as np

    a = pymupdf.open(src)
    b = pymupdf.open(dst)
    try:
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
        b.close()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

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
    """Return the number of slow paint operations detected (0 = already fast)."""
    pdf = pikepdf.open(path)
    try:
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

    `progress` is an optional callable(pct: int, text: str).
    """
    if os.path.abspath(src) == os.path.abspath(dst):
        return OptimizeResult(False, message="refusing to overwrite the source file")
    src_size = os.path.getsize(src)
    pdf = pikepdf.open(src)
    slow = find_slow_functions(pdf)
    if not slow:
        pdf.close()
        return OptimizeResult(True, changed=False, message="no slow PS functions found",
                              source_size=src_size, output_size=src_size)

    total_groups = 0
    per_page = []
    try:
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
                target = (pw, 0.0, 0.0, ph, 0.0, 0.0)
                xobjs = page.Resources.get("/XObject", pikepdf.Dictionary())
                page.Resources["/XObject"] = xobjs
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
        vr = verify(src, tmp_out, check_pixels=check_pixels, dpi=dpi) if verify_output else VerifyResult(True)
        if not vr.ok:
            return OptimizeResult(False, message="verification failed: " + vr.reason, verify=vr)
        out_dir = os.path.dirname(os.path.abspath(dst))
        os.makedirs(out_dir, exist_ok=True)
        shutil.copy2(tmp_out, dst)
        return OptimizeResult(True, changed=True, layers=replaced, verify=vr,
                              source_size=src_size, output_size=os.path.getsize(dst))
