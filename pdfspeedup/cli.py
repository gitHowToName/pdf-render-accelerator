"""Command-line / automation entry point."""

from __future__ import annotations

import argparse
import os
import sys
import time

from .core import inspect_pdf, iter_pdf_files, optimize_pdf, same_file


def _key(path: str) -> str:
    """Normalised identity of a path (case-insensitive on Windows)."""
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _collect_targets(inputs, output_dir):
    """Return (pdf_files, invalid_inputs)."""
    targets = []
    invalid = []
    for item in inputs:
        if os.path.isdir(item):
            targets.extend(iter_pdf_files(item, exclude_dirs=[output_dir] if output_dir else ()))
        elif os.path.isfile(item) and item.lower().endswith(".pdf"):
            targets.append(item)
        else:
            invalid.append(item)
    unique = []
    seen = set()
    for p in sorted(targets):
        ap = os.path.abspath(p)
        k = _key(ap)
        if k not in seen:
            seen.add(k)
            unique.append(ap)
    return unique, invalid


def main(argv=None):
    ap = argparse.ArgumentParser(description="Accelerate Chrome/Skia-generated PDFs without changing content")
    ap.add_argument("inputs", nargs="+", help="PDF files or folders (folders are scanned recursively; "
                                              "'_optimized' subfolders are skipped)")
    ap.add_argument("-o", "--output", default=None, help="output folder (default: <source>/_optimized)")
    ap.add_argument("--dpi", type=int, default=144, help="gradient layer DPI, 36-600 (default: 144)")
    ap.add_argument("--verify", action="store_true", help="verify output after generation (slower; aborts on mismatch)")
    ap.add_argument("--skip-clean", action="store_true", help="skip files that need no optimization")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    if not 36 <= args.dpi <= 600:
        ap.error("--dpi must be between 36 and 600")

    targets, invalid = _collect_targets(args.inputs, args.output)
    out_dir = os.path.abspath(args.output) if args.output else None
    ok = changed = failed = 0
    for item in invalid:
        failed += 1
        print(f"[失败] {item}：不是 PDF 文件或文件夹", file=sys.stderr, flush=True)

    src_keys = {_key(p) for p in targets}
    written = set()  # destinations produced in this run (duplicate base names)
    if not args.quiet:
        print(f"共发现 {len(targets)} 个 PDF，开始处理...", flush=True)
    try:
        for src in targets:
            name = os.path.basename(src)
            t0 = time.perf_counter()
            try:
                if args.skip_clean and inspect_pdf(src) == 0:
                    ok += 1
                    if not args.quiet:
                        print(f"[跳过] {name}：无需优化", flush=True)
                    continue
                dst_dir = out_dir if out_dir else os.path.join(os.path.dirname(src), "_optimized")
                dst = os.path.join(dst_dir, name)
                if same_file(src, dst) or _key(dst) in src_keys:
                    failed += 1
                    print(f"[失败] {name}：输出路径与输入文件相同，拒绝覆盖", file=sys.stderr, flush=True)
                    continue
                # Different inputs with the same file name must not overwrite
                # each other inside the shared output folder (and the renamed
                # target must not hit one of the input files either).
                candidate = dst
                if _key(candidate) in written or _key(candidate) in src_keys:
                    base, ext = os.path.splitext(dst)
                    i = 1
                    candidate = f"{base} ({i}){ext}"
                    while _key(candidate) in written or _key(candidate) in src_keys:
                        i += 1
                        candidate = f"{base} ({i}){ext}"
                if candidate != dst and not args.quiet:
                    print(f"[提示] {name}：输出目录中已有同名输出，改存为 {os.path.basename(candidate)}", flush=True)
                dst = candidate
                res = optimize_pdf(src, dst, verify_output=args.verify,
                                   check_pixels=args.verify, dpi=72,
                                   layer_dpi=args.dpi)
            except Exception as exc:
                failed += 1
                print(f"[失败] {name}：{exc}（原件未改动）", file=sys.stderr, flush=True)
                continue
            if res.ok:
                ok += 1
                if res.changed:
                    changed += 1
                    written.add(_key(dst))
                    if not args.quiet:
                        diff = (f"差异 {res.verify.mean_diff:.3f}/255，" if res.verify.performed
                                else "未校验，")
                        print(f"[完成] {name}：{res.layers} 处渐变，"
                              f"{res.source_size/1e6:.2f} -> {res.output_size/1e6:.2f} MB，"
                              f"{diff}{time.perf_counter()-t0:.1f}s", flush=True)
                elif not args.quiet:
                    print(f"[跳过] {name}：{res.message or '未发现慢速渐变'}", flush=True)
            else:
                failed += 1
                print(f"[失败] {name}：{res.message}", file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr, flush=True)
        return 130
    if not args.quiet:
        print(f"结束：成功 {ok}（实际优化 {changed}），失败 {failed}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
