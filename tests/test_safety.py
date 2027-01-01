"""Safety self-tests for pdfspeedup.

Uses only the dependencies already listed in requirements.txt. Run from the
repository root:

    python tests/test_safety.py
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import pikepdf
import pymupdf
from pikepdf import Array, Dictionary, Name

import pdfspeedup.core as core
from pdfspeedup.core import (atomic_copy, inspect_pdf, iter_pdf_files,
                             optimize_pdf, same_file, unique_path, verify)


# ---------------------------------------------------------------------------
# PDF fixtures
# ---------------------------------------------------------------------------

def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def make_text_pdf(path: str, pages: int = 2, with_link: bool = True, with_toc: bool = True) -> str:
    """A small PDF with CJK text, links and an outline (built with PyMuPDF)."""
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page(width=200, height=200)
        page.insert_text((15, 180), f"Hello 中文测试 {i + 1}", fontname="china-s", fontsize=12)
        if with_link:
            page.insert_link({"kind": pymupdf.LINK_URI,
                              "from": pymupdf.Rect(15, 165, 120, 185),
                              "uri": f"https://example.com/{i + 1}"})
    if with_toc and pages:
        doc.set_toc([[1, "Chapter 1", 1]])
    doc.save(path)
    doc.close()
    return path


def add_slow_pattern(src: str, dst: str, groups: int = 2, page_index: int = 0,
                     origin_shift=None, fill=(25, 25, 70, 70),
                     shading_coords=(20, 20, 120, 120), extra_content: bytes = b"") -> str:
    """Save dst = src with `groups` slow axial shadings painted as pattern fills."""
    pdf = pikepdf.open(src)
    try:
        page = pdf.pages[page_index]
        if origin_shift:
            mb = [float(v) for v in page.MediaBox]
            page.obj[Name.MediaBox] = Array([mb[0] + origin_shift[0], mb[1] + origin_shift[1],
                                             mb[2] + origin_shift[0], mb[3] + origin_shift[1]])
        x0, y0 = [float(v) for v in page.MediaBox][:2]
        fn = pdf.make_stream(b"{ pop pop 0.2 0.6 1 }", FunctionType=4,
                             Domain=Array([0, 1, 0, 1]), Range=Array([0, 1, 0, 1, 0, 1]))
        shading = pdf.make_indirect(Dictionary(
            ShadingType=2, ColorSpace=Name.DeviceRGB,
            Coords=Array([x0 + shading_coords[0], y0 + shading_coords[1],
                          x0 + shading_coords[2], y0 + shading_coords[3]]),
            Function=fn, Extend=Array([True, True])))
        pats = page.obj.Resources.get("/Pattern")
        if pats is None:
            pats = Dictionary()
            page.obj.Resources[Name.Pattern] = pats
        content = b""
        for gi in range(groups):
            pats[Name(f"/P{gi}")] = pdf.make_indirect(Dictionary(PatternType=2, Shading=shading))
            ox = gi * 18
            content += (f"q /Pattern cs /Pattern CS /P{gi} scn "
                        f"{x0 + fill[0] + ox} {y0 + fill[1] + ox} {fill[2]} {fill[3]} re f Q\n").encode("ascii")
        old = page.obj.Contents
        if isinstance(old, pikepdf.Array):
            old_data = b"\n".join(s.read_bytes() for s in old)
        else:
            old_data = old.read_bytes()
        page.obj[Name.Contents] = pdf.make_stream(content + extra_content + old_data)
        pdf.save(dst)
    finally:
        pdf.close()
    return dst


# ---------------------------------------------------------------------------
# Core safety tests
# ---------------------------------------------------------------------------

class CoreSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="pdfspeedup_selftest_")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.tmp = cls._tmp.name
        cls.base = make_text_pdf(os.path.join(cls.tmp, "base.pdf"), pages=2)
        cls.slow = add_slow_pattern(cls.base, os.path.join(cls.tmp, "slow.pdf"), groups=2)
        cls.slow_sha = sha256(cls.slow)

    def tearDown(self):
        # The source must survive every single test byte-for-byte.
        self.assertEqual(sha256(self.slow), self.slow_sha, "source PDF was modified!")

    def test_optimize_and_verify(self):
        dst = os.path.join(self.tmp, "out_ok.pdf")
        r = optimize_pdf(self.slow, dst, verify_output=True, check_pixels=True, dpi=72, layer_dpi=144)
        self.assertTrue(r.ok, r.message)
        self.assertTrue(r.changed)
        self.assertEqual(r.layers, 2)
        self.assertTrue(r.verify.ok and r.verify.performed)
        self.assertEqual(sha256(self.slow), self.slow_sha)
        v = verify(self.slow, dst, check_pixels=True, dpi=72)
        self.assertTrue(v.ok, v.reason)
        with pymupdf.open(dst) as doc:
            self.assertEqual(len(doc), 2)
            self.assertIn("Hello 中文测试 1", doc[0].get_text())
            self.assertEqual(len(doc[0].get_links()), 1)
            self.assertEqual(doc.get_toc()[0][1], "Chapter 1")
        pdf = pikepdf.open(dst)
        try:
            self.assertEqual(len(pdf.pages), 2)
        finally:
            pdf.close()
        # inspection says the output no longer needs work
        self.assertEqual(inspect_pdf(dst), 0)

    def test_without_verify_is_marked_not_performed(self):
        dst = os.path.join(self.tmp, "out_noverify.pdf")
        r = optimize_pdf(self.slow, dst)
        self.assertTrue(r.ok and r.changed)
        self.assertFalse(r.verify.performed)
        self.assertTrue(os.path.exists(dst))

    def test_refuses_same_file_spellings(self):
        upper = os.path.join(self.tmp, "SLOW.PDF")
        if not (os.path.exists(upper) and os.path.samefile(self.slow, upper)):
            self.skipTest("needs a case-insensitive file system")
        self.assertTrue(same_file(self.slow, upper))
        for dst in (upper, os.path.join(self.tmp, "sub", "..", "SLOW.PDF")):
            r = optimize_pdf(self.slow, dst, verify_output=False)
            self.assertFalse(r.ok)
            self.assertIn("refusing to overwrite the source file", r.message)
        link = os.path.join(self.tmp, "hardlink.pdf")
        os.link(self.slow, link)
        try:
            self.assertTrue(same_file(self.slow, link))
            r = optimize_pdf(self.slow, link, verify_output=False)
            self.assertFalse(r.ok)
        finally:
            os.unlink(link)
        self.assertEqual(sha256(self.slow), self.slow_sha)

    def test_nonzero_mediabox_origin(self):
        base = make_text_pdf(os.path.join(self.tmp, "origin_base.pdf"), pages=1,
                             with_link=False, with_toc=False)
        # MediaBox origin (40, 30); the fill deliberately extends past x = 200
        # in user space (the old code clipped that part away and failed verify).
        src = add_slow_pattern(base, os.path.join(self.tmp, "origin_slow.pdf"), groups=1,
                               origin_shift=(40, 30), fill=(30, 30, 190, 180),
                               shading_coords=(60, 50, 220, 210))
        dst = os.path.join(self.tmp, "origin_out.pdf")
        r = optimize_pdf(src, dst, verify_output=True)
        self.assertTrue(r.ok, r.message)
        self.assertTrue(r.verify.ok, r.verify.reason)
        self.assertEqual(r.layers, 1)

    def test_verify_failure_writes_nothing(self):
        dst = os.path.join(self.tmp, "existing_target.pdf")
        with open(dst, "wb") as fh:
            fh.write(b"PREVIOUS GOOD OUTPUT")
        original = core.verify
        core.verify = lambda *a, **k: core.VerifyResult(False, "simulated mismatch")
        try:
            r = optimize_pdf(self.slow, dst, verify_output=True)
            self.assertFalse(r.ok)
            self.assertIn("verification failed", r.message)
            with open(dst, "rb") as fh:
                self.assertEqual(fh.read(), b"PREVIOUS GOOD OUTPUT")
            fresh = os.path.join(self.tmp, "verify_failed_new.pdf")
            r = optimize_pdf(self.slow, fresh, verify_output=True)
            self.assertFalse(r.ok)
            self.assertFalse(os.path.exists(fresh))
        finally:
            core.verify = original
        self.assertEqual([n for n in os.listdir(self.tmp) if n.endswith(".part")], [])

    def test_atomic_copy_failure_keeps_target(self):
        src = os.path.join(self.tmp, "copy_src.bin")
        dst = os.path.join(self.tmp, "copy_dst.bin")
        with open(src, "wb") as fh:
            fh.write(b"NEW" * 1000)
        with open(dst, "wb") as fh:
            fh.write(b"OLD")
        original = core.shutil.copy2

        def boom(a, b, *args, **kw):
            with open(b, "wb") as fh:
                fh.write(b"HALF")  # simulate a partially written temp file
            raise OSError(28, "simulated disk full")

        core.shutil.copy2 = boom
        try:
            with self.assertRaises(OSError):
                atomic_copy(src, dst)
        finally:
            core.shutil.copy2 = original
        with open(dst, "rb") as fh:
            self.assertEqual(fh.read(), b"OLD")
        self.assertEqual([n for n in os.listdir(self.tmp) if n.startswith(".pdfspeedup_")], [])
        atomic_copy(src, dst)
        with open(dst, "rb") as fh:
            self.assertEqual(fh.read(), b"NEW" * 1000)

    def test_encrypted_and_signed_left_untouched(self):
        enc_user = os.path.join(self.tmp, "enc_user.pdf")
        with pikepdf.open(self.slow) as pdf:
            pdf.save(enc_user, encryption=pikepdf.Encryption(user="pw", owner="owner"))
        enc_owner = os.path.join(self.tmp, "enc_owner.pdf")
        with pikepdf.open(self.slow) as pdf:
            pdf.save(enc_owner, encryption=pikepdf.Encryption(
                user="", owner="owner",
                allow=pikepdf.Permissions(extract=False, modify_other=False)))
        self.assertEqual(inspect_pdf(enc_owner), 0)
        dst = os.path.join(self.tmp, "enc_out.pdf")
        r = optimize_pdf(enc_owner, dst)
        self.assertTrue(r.ok)
        self.assertFalse(r.changed)
        self.assertIn("encrypted", r.message)
        self.assertFalse(os.path.exists(dst))
        with self.assertRaises(Exception):
            inspect_pdf(enc_user)

        signed = os.path.join(self.tmp, "signed.pdf")
        with pikepdf.open(self.slow) as pdf:
            pdf.Root[Name.AcroForm] = Dictionary(
                Fields=Array([pdf.make_indirect(Dictionary(
                    Type=Name.Annot, Subtype=Name.Widget, FT=Name.Sig, T="Signature1"))]),
                SigFlags=3)
            pdf.save(signed)
        self.assertEqual(inspect_pdf(signed), 0)
        dst = os.path.join(self.tmp, "signed_out.pdf")
        r = optimize_pdf(signed, dst)
        self.assertTrue(r.ok)
        self.assertFalse(r.changed)
        self.assertIn("signed", r.message)
        self.assertFalse(os.path.exists(dst))

    def test_pages_without_resources_and_zero_page_documents(self):
        zero = os.path.join(self.tmp, "zero.pdf")
        pdf = pikepdf.Pdf.new()
        pdf.save(zero)
        pdf.close()
        self.assertEqual(inspect_pdf(zero), 0)
        r = optimize_pdf(zero, os.path.join(self.tmp, "zero_out.pdf"))
        self.assertTrue(r.ok)
        self.assertFalse(r.changed)

        mixed = os.path.join(self.tmp, "mixed.pdf")
        pdf = pikepdf.open(self.slow)
        try:
            raw = pdf.make_indirect(Dictionary(
                Type=Name.Page, MediaBox=Array([0, 0, 100, 100]),
                Contents=pdf.make_stream(b"q Q")))  # no /Resources at all
            pdf.Root.Pages.Kids.append(raw)
            pdf.Root.Pages.Count = len(pdf.Root.Pages.Kids)
            pdf.save(mixed)
        finally:
            pdf.close()
        self.assertEqual(inspect_pdf(mixed), 2)
        dst = os.path.join(self.tmp, "mixed_out.pdf")
        r = optimize_pdf(mixed, dst, verify_output=True)
        self.assertTrue(r.ok, r.message)
        self.assertTrue(r.verify.ok, r.verify.reason)

    def test_paint_scan_does_not_cross_xobject_draw(self):
        # A slow colour is set, then a Form XObject is drawn, then an unrelated
        # plain fill follows. Replacing from "scn" to the later "f" would delete
        # the XObject from the page, so nothing must be detected here.
        base = make_text_pdf(os.path.join(self.tmp, "form_base.pdf"), pages=1,
                             with_link=False, with_toc=False)
        src = os.path.join(self.tmp, "form_src.pdf")
        pdf = pikepdf.open(base)
        try:
            page = pdf.pages[0]
            xobj = pdf.make_stream(b"0 1 0 rg 10 10 30 30 re f", Type=Name.XObject,
                                   Subtype=Name.Form, BBox=Array([0, 0, 200, 200]),
                                   Resources=Dictionary())
            page.obj.Resources[Name.XObject] = Dictionary(Fm0=xobj)
            fn = pdf.make_stream(b"{ pop pop 0.2 0.6 1 }", FunctionType=4,
                                 Domain=Array([0, 1, 0, 1]), Range=Array([0, 1, 0, 1, 0, 1]))
            shading = pdf.make_indirect(Dictionary(
                ShadingType=2, ColorSpace=Name.DeviceRGB, Coords=Array([20, 20, 120, 120]),
                Function=fn, Extend=Array([True, True])))
            page.obj.Resources[Name.Pattern] = Dictionary(
                P0=pdf.make_indirect(Dictionary(PatternType=2, Shading=shading)))
            old = page.obj.Contents
            old_data = old.read_bytes() if not isinstance(old, pikepdf.Array) else b"\n".join(
                s.read_bytes() for s in old)
            tricky = (b"/Pattern cs /Pattern CS /P0 scn /Fm0 Do\n"
                      b"/DeviceRGB cs 0 0 1 scn 120 120 40 40 re f\n")
            page.obj[Name.Contents] = pdf.make_stream(tricky + old_data)
            pdf.save(src)
        finally:
            pdf.close()
        dst = os.path.join(self.tmp, "form_out.pdf")
        r = optimize_pdf(src, dst, verify_output=False)
        self.assertTrue(r.ok, r.message)
        self.assertFalse(r.changed, "paint scan crossed a Do operator")

    def test_paint_scan_stops_on_plain_colour_set(self):
        # A plain colour / colourspace setter between the pattern colour and
        # the paint operator means the fill does NOT use the slow pattern any
        # more. Replacing the range anyway would rasterize a plain fill and
        # delete colour state that the following content may rely on, so no
        # group must be formed here.
        base = make_text_pdf(os.path.join(self.tmp, "plain_base.pdf"), pages=1,
                             with_link=False, with_toc=False)
        pdf = pikepdf.open(base)
        try:
            page = pdf.pages[0]
            fn = pdf.make_stream(b"{ pop pop 0.2 0.6 1 }", FunctionType=4,
                                 Domain=Array([0, 1, 0, 1]), Range=Array([0, 1, 0, 1, 0, 1]))
            shading = pdf.make_indirect(Dictionary(
                ShadingType=2, ColorSpace=Name.DeviceRGB, Coords=Array([20, 20, 120, 120]),
                Function=fn, Extend=Array([True, True])))
            page.obj.Resources[Name.Pattern] = Dictionary(
                P0=pdf.make_indirect(Dictionary(PatternType=2, Shading=shading)))
            old = page.obj.Contents
            old_data = old.read_bytes() if not isinstance(old, pikepdf.Array) else b"\n".join(
                s.read_bytes() for s in old)
            variants = (
                b"/Pattern cs /Pattern CS /P0 scn\n"
                b"/DeviceRGB cs 0.9 0.2 0.2 rg 20 20 70 70 re f\n",   # cs + rg
                b"/Pattern cs /Pattern CS /P0 scn\n"
                b"0.5 g 20 100 70 70 re f\n",                          # g
            )
            for i, v in enumerate(variants):
                page.obj[Name.Contents] = pdf.make_stream(v + old_data)
                out = os.path.join(self.tmp, f"plain_src_{i}.pdf")
                pdf.save(out)
                r = optimize_pdf(out, os.path.join(self.tmp, f"plain_out_{i}.pdf"),
                                 verify_output=False)
                self.assertTrue(r.ok, r.message)
                self.assertFalse(r.changed, f"paint scan crossed a plain colour setter (variant {i})")
        finally:
            pdf.close()

    def test_iter_pdf_files_skips_outputs(self):
        tree = os.path.join(self.tmp, "tree")
        files = [
            os.path.join(tree, "a.pdf"),
            os.path.join(tree, "notes.txt"),
            os.path.join(tree, "sub", "b.pdf"),
            os.path.join(tree, "_optimized", "a.pdf"),
            os.path.join(tree, "_optimized", "nested", "c.pdf"),
            os.path.join(tree, "_OPTIMIZED", "d.pdf"),
            os.path.join(tree, "out", "e.pdf"),
        ]
        for f in files:
            os.makedirs(os.path.dirname(f), exist_ok=True)
            with open(f, "wb") as fh:
                fh.write(b"%PDF-1.4\n")
        found = sorted(os.path.relpath(p, tree) for p in iter_pdf_files(tree))
        self.assertEqual(found, ["a.pdf", os.path.join("out", "e.pdf"), os.path.join("sub", "b.pdf")])
        found = sorted(os.path.relpath(p, tree)
                       for p in iter_pdf_files(tree, exclude_dirs=[os.path.join(tree, "out")]))
        self.assertEqual(found, ["a.pdf", os.path.join("sub", "b.pdf")])

    def test_tokenizer_matrices_and_alpha_recovery(self):
        data = b"q 1 0 0 1 10 20 cm /P0 scn 0 0 5 5 re f Q % /P0 scn q cm\n"
        toks = core.tokenize_content(data)
        scn = [t for t in toks if t.text == b"scn"]
        self.assertEqual(len(scn), 1, "comment content must be ignored")
        self.assertEqual(scn[0].ctm, (1.0, 0.0, 0.0, 1.0, 10.0, 20.0))
        f = [t for t in toks if t.text == b"f"][0]
        self.assertEqual(f.ctm, (1.0, 0.0, 0.0, 1.0, 10.0, 20.0))

        # row-vector convention: mat_mul(m1, m2) applies m1 first, then m2
        self.assertEqual(core.mat_mul((2, 0, 0, 2, 0, 0), (1, 0, 0, 1, 5, 5)), (2, 0, 0, 2, 5, 5))
        self.assertEqual(core.mat_mul((1, 0, 0, 1, 5, 5), (2, 0, 0, 2, 0, 0)), (2, 0, 0, 2, 10, 10))
        m = (2.0, 0.0, 0.0, 2.0, 5.0, 5.0)
        ident = core.mat_mul(m, core.mat_inv(m))
        for got, want in zip(ident, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)):
            self.assertAlmostEqual(got, want, places=9)
        with self.assertRaises(ValueError):
            core.mat_inv((0, 0, 0, 0, 0, 0))

        # straight RGB + alpha recovery from a white / black render pair
        import numpy as np
        colour = np.array([200, 100, 50], dtype=np.float64)
        for a in (0.0, 0.25, 0.5, 1.0):
            white = np.full((4, 4, 3), (255.0 * (1 - a) + colour * a), dtype=np.float64)
            black = np.full((4, 4, 3), (colour * a), dtype=np.float64)
            img = core.arrays_to_rgba(white, black)
            rgba = np.asarray(img)
            self.assertEqual(img.mode, "RGBA")
            self.assertAlmostEqual(rgba[0, 0, 3], round(a * 255), delta=1)
            if a >= 0.25:
                self.assertTrue(np.allclose(rgba[0, 0, :3], colour, atol=2))

        absent = os.path.join(self.tmp, "absent.pdf")
        self.assertEqual(unique_path(absent), os.path.join(self.tmp, "absent (1).pdf"))
        with open(os.path.join(self.tmp, "absent (1).pdf"), "wb") as fh:
            fh.write(b"%PDF-1.4\n")
        self.assertEqual(unique_path(absent), os.path.join(self.tmp, "absent (2).pdf"))


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------

class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="pdfspeedup_selftest_cli_")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.tmp = cls._tmp.name
        base = make_text_pdf(os.path.join(cls.tmp, "base.pdf"), pages=2)
        cls.slow = add_slow_pattern(base, os.path.join(cls.tmp, "slow.pdf"), groups=2)
        cls.base = base

    def run_cli(self, *args):
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run([sys.executable, "-m", "pdfspeedup.cli", *args],
                              capture_output=True, text=True, encoding="utf-8",
                              env=env, cwd=REPO_ROOT, timeout=180)

    def test_help(self):
        p = self.run_cli("--help")
        self.assertEqual(p.returncode, 0)
        self.assertIn("--verify", p.stdout)
        self.assertIn("--skip-clean", p.stdout)

    def test_default_output_skips_optimized_and_keeps_source(self):
        root = os.path.join(self.tmp, "case_default")
        os.makedirs(os.path.join(root, "_optimized"))
        shutil.copyfile(self.slow, os.path.join(root, "doc.pdf"))
        shutil.copyfile(self.base, os.path.join(root, "plain.pdf"))
        # a stale output inside _optimized must not be picked up as input
        shutil.copyfile(self.slow, os.path.join(root, "_optimized", "doc.pdf"))
        before = sha256(os.path.join(root, "doc.pdf"))
        p = self.run_cli(root)
        self.assertEqual(p.returncode, 0, p.stderr)
        out_dir = os.path.join(root, "_optimized")
        self.assertEqual(sorted(os.listdir(out_dir)), ["doc.pdf"])
        self.assertEqual(sha256(os.path.join(root, "doc.pdf")), before)
        self.assertTrue(os.path.exists(os.path.join(root, "plain.pdf")))
        self.assertFalse(os.path.exists(os.path.join(out_dir, "plain.pdf")))
        self.assertFalse(os.path.exists(os.path.join(out_dir, "_optimized")))
        self.assertEqual(p.stdout.count("共发现 2 个 PDF"), 1)
        self.assertIn("未校验", p.stdout)  # no --verify: never claim a 0.000 diff
        with pymupdf.open(os.path.join(out_dir, "doc.pdf")) as doc:
            self.assertEqual(len(doc), 2)

    def test_shared_output_dir_duplicate_names_and_verify(self):
        in1 = os.path.join(self.tmp, "case_dup", "in1")
        in2 = os.path.join(self.tmp, "case_dup", "in2")
        out = os.path.join(self.tmp, "case_dup", "out")
        os.makedirs(in1)
        os.makedirs(in2)
        shutil.copyfile(self.slow, os.path.join(in1, "doc.pdf"))
        shutil.copyfile(self.slow, os.path.join(in2, "doc.pdf"))
        shutil.copyfile(self.base, os.path.join(in1, "plain.pdf"))
        src_sha = sha256(os.path.join(in1, "doc.pdf"))
        p = self.run_cli(in1, in2, "-o", out, "--verify")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(os.listdir(out)), ["doc (1).pdf", "doc.pdf"])
        self.assertIn("差异 ", p.stdout)
        self.assertEqual(sha256(os.path.join(in1, "doc.pdf")), src_sha)
        self.assertEqual(sha256(os.path.join(in2, "doc.pdf")), src_sha)
        # second run over the same output folder must still keep both results
        p = self.run_cli(in1, in2, "-o", out, "--quiet")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len([n for n in os.listdir(out) if n.endswith(".pdf")]), 2)

    def test_output_dir_equal_to_input_dir_is_refused(self):
        ind = os.path.join(self.tmp, "case_same")
        os.makedirs(ind)
        shutil.copyfile(self.slow, os.path.join(ind, "doc.pdf"))
        before = sha256(os.path.join(ind, "doc.pdf"))
        p = self.run_cli(ind, "-o", ind)
        self.assertEqual(p.returncode, 1)
        self.assertIn("拒绝覆盖", p.stderr + p.stdout)
        self.assertEqual(sha256(os.path.join(ind, "doc.pdf")), before)
        self.assertEqual(sorted(os.listdir(ind)), ["doc.pdf"])

    def test_invalid_inputs_and_bad_dpi(self):
        p = self.run_cli(os.path.join(self.tmp, "does-not-exist.pdf"))
        self.assertEqual(p.returncode, 1)
        self.assertIn("不是 PDF 文件或文件夹", p.stderr)
        p = self.run_cli(self.slow, "--dpi", "5")
        self.assertEqual(p.returncode, 2)
        # corrupt and password-protected files fail per file, without a traceback
        broken = os.path.join(self.tmp, "broken.pdf")
        with open(broken, "wb") as fh:
            fh.write(b"%PDF-1.4 this is not a pdf")
        secret = os.path.join(self.tmp, "secret.pdf")
        with pikepdf.open(self.slow) as pdf:
            pdf.save(secret, encryption=pikepdf.Encryption(user="pw", owner="owner"))
        p = self.run_cli(broken, secret, "--skip-clean")
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.stderr.count("[失败]"), 2)
        # --skip-clean on a folder that only holds a clean PDF: success, no output
        clean_dir = os.path.join(self.tmp, "case_skip")
        os.makedirs(clean_dir)
        shutil.copyfile(self.base, os.path.join(clean_dir, "plain.pdf"))
        p = self.run_cli(clean_dir, "-o", os.path.join(self.tmp, "case_skip_out"),
                         "--skip-clean", "--quiet")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "case_skip_out")))


# ---------------------------------------------------------------------------
# GUI logic tests (headless: the window is withdrawn and never shown)
# ---------------------------------------------------------------------------

class GuiHeadlessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="pdfspeedup_selftest_gui_")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.tmp = cls._tmp.name
        base = make_text_pdf(os.path.join(cls.tmp, "base.pdf"), pages=2)
        cls.base = base
        cls.slow = add_slow_pattern(base, os.path.join(cls.tmp, "slow.pdf"), groups=2)

    def setUp(self):
        try:
            import tkinter as tk
            import pdfspeedup.gui as gui
        except Exception as exc:  # pragma: no cover - environment without Tk
            self.skipTest(f"Tk unavailable: {exc}")
        self.gui = gui
        root = None
        if gui.TkinterDnD is not None:
            try:
                root = gui.TkinterDnD.Tk()
            except Exception:
                root = None
        if root is None:
            try:
                root = tk.Tk()
            except Exception as exc:
                self.skipTest(f"Tk root unavailable: {exc}")
        root.withdraw()
        self.root = root
        self.addCleanup(self._destroy_root)

    def _destroy_root(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def test_worker_collision_apply_all_and_clean_copy(self):
        gui = self.gui
        calls = []

        class FakeDialog:
            def __init__(self, parent, filename, on_decision):
                calls.append(filename)
                on_decision("keepboth", True)  # "保留两个文件" + apply to all

        original_dialog = gui.ConflictDialog
        gui.ConflictDialog = FakeDialog
        self.addCleanup(setattr, gui, "ConflictDialog", original_dialog)

        app = gui.App(self.root)
        self.root.update()
        work = os.path.join(self.tmp, "guiwork")
        shutil.rmtree(work, ignore_errors=True)
        for sub in ("a", "b", "out"):
            os.makedirs(os.path.join(work, sub))
        shutil.copyfile(self.slow, os.path.join(work, "a", "doc.pdf"))
        shutil.copyfile(self.slow, os.path.join(work, "b", "doc.pdf"))
        shutil.copyfile(self.base, os.path.join(work, "a", "plain.pdf"))
        out = os.path.join(work, "out")
        with open(os.path.join(out, "doc.pdf"), "wb") as fh:
            fh.write(b"OLD")
        slow_sha = sha256(os.path.join(work, "a", "doc.pdf"))

        app.out_var.set(out)
        app.verify_var.set(True)
        app._add([os.path.join(work, "a", "doc.pdf"), os.path.join(work, "b", "doc.pdf"),
                  os.path.join(work, "a", "plain.pdf"), os.path.join(work, "a", "DOC.PDF")])
        self.assertEqual(len(app.files), 3, "duplicate path spellings must be de-duplicated")
        app.start()
        deadline = time.time() + 120
        while app.running and time.time() < deadline:
            self.root.update()
            app._poll()
            time.sleep(0.03)
        self.root.update()
        app._poll()
        self.assertFalse(app.running, "worker did not finish in time")
        self.assertEqual(sorted(os.listdir(out)), ["doc (1).pdf", "doc (2).pdf", "doc.pdf", "plain.pdf"])
        with open(os.path.join(out, "doc.pdf"), "rb") as fh:
            self.assertEqual(fh.read(), b"OLD", "existing target was overwritten without consent")
        self.assertEqual(calls, ["doc.pdf"])
        self.assertEqual(sha256(os.path.join(work, "a", "doc.pdf")), slow_sha)
        log = app.log.get("1.0", "end")
        self.assertIn("结束：成功 3（实际优化 2），失败 0", log)

    def test_same_output_dir_as_source_is_refused(self):
        gui = self.gui
        app = gui.App(self.root)
        self.root.update()
        work = os.path.join(self.tmp, "guisame")
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work)
        src = os.path.join(work, "doc.pdf")
        shutil.copyfile(self.slow, src)
        before = sha256(src)
        app.out_var.set(work)
        app.skip_var.set(True)
        app.copy_plain_var.set(False)
        app._add([src])
        app.start()
        deadline = time.time() + 60
        while app.running and time.time() < deadline:
            self.root.update()
            app._poll()
            time.sleep(0.03)
        self.root.update()
        app._poll()
        self.assertFalse(app.running)
        self.assertEqual(sha256(src), before)
        self.assertEqual(os.listdir(work), ["doc.pdf"])
        log = app.log.get("1.0", "end")
        self.assertIn("输出路径与源文件相同", log)
        self.assertIn("失败 1", log)

    def test_gui_dedup_realpath_and_hardlink(self):
        gui = self.gui
        app = gui.App(self.root)
        work = os.path.join(self.tmp, "gui_dedup")
        os.makedirs(os.path.join(work, "sub"), exist_ok=True)
        src = os.path.join(work, "doc.pdf")
        shutil.copyfile(self.slow, src)
        app._add([src, src])
        self.assertEqual(len(app.files), 1)
        variant = os.path.join(work, "sub", "..", "DOC.PDF")
        if os.path.exists(variant) and os.path.samefile(src, variant):
            app._add([variant])
            self.assertEqual(len(app.files), 1, "different spelling must dedup")
        link = os.path.join(work, "hardlink.pdf")
        try:
            os.link(src, link)
        except OSError:
            link = None
        if link:
            app._add([link])
            self.assertEqual(len(app.files), 1, "hardlink must dedup via same_file")
        sym = os.path.join(work, "symlink.pdf")
        try:
            os.symlink(src, sym)
        except OSError:
            sym = None
        if sym:
            app._add([sym])
            self.assertEqual(len(app.files), 1, "symlink must dedup via realpath")


if __name__ == "__main__":
    unittest.main(verbosity=2)
