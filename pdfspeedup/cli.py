"""Command-line / automation entry point."""

from __future__ import annotations

import argparse
import os
import sys
import time

from .core import optimize_pdf, inspect_pdf


def main(argv=None):
    ap = argparse.ArgumentParser(description="Accelerate Chrome/Skia-generated PDFs without changing content")
    ap.add_argument("inputs", nargs="+", help="PDF files or folders (folders are scanned recursively)")
    ap.add_argument("-o", "--output", default=None, help="output folder (default: <source>/_optimized)")
    ap.add_argument("--dpi", type=int, default=144, help="gradient layer DPI (default: 144)")
    ap.add_argument("--verify", action="store_true", help="verify output after generation (slower; aborts on mismatch)")
    ap.add_argument("--skip-clean", action="store_true", help="skip files that need no optimization")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    targets = []
    for item in args.inputs:
        if os.path.isdir(item):
            for base, _, names in os.walk(item):
                for n in sorted(names):
                    if n.lower().endswith(".pdf"):
                        targets.append(os.path.join(base, n))
        elif os.path.isfile(item) and item.lower().endswith(".pdf"):
            targets.append(item)
    targets = sorted(set(os.path.abspath(p) for p in targets))

    ok = changed = failed = 0
    print(f"共发现 {len(targets)} 个 PDF，开始处理...", flush=True)
    for src in targets:
        name = os.path.basename(src)
        if args.skip_clean and inspect_pdf(src) == 0:
            ok += 1
            if not args.quiet:
                print(f"[跳过] {name}：无需优化", flush=True)
            continue
        dst = (os.path.join(args.output, name) if args.output
               else os.path.join(os.path.dirname(src), "_optimized", name))
        t0 = time.perf_counter()
        try:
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
                if not args.quiet:
                    print(f"[完成] {name}：{res.layers} 处渐变，"
                          f"{res.source_size/1e6:.2f} -> {res.output_size/1e6:.2f} MB，"
                          f"差异 {res.verify.mean_diff:.3f}/255，{time.perf_counter()-t0:.1f}s", flush=True)
            elif not args.quiet:
                print(f"[跳过] {name}：未发现慢速渐变", flush=True)
        else:
            failed += 1
            print(f"[失败] {name}：{res.message}", file=sys.stderr, flush=True)
    if not args.quiet:
        print(f"结束：成功 {ok}（实际优化 {changed}），失败 {failed}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
