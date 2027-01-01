"""Desktop GUI for the PDF rendering accelerator."""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:
    TkinterDnD = None
    DND_FILES = None

try:
    import pymupdf
except ImportError:  # PyMuPDF < 1.24.3 only ships the legacy "fitz" module
    import fitz as pymupdf

from .core import (atomic_copy, inspect_pdf, iter_pdf_files, optimize_pdf,
                   same_file, unique_path)

APP_TITLE = "PDF 渲染加速工具"


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / 1024 / 1024:.2f} MB"


def _file_key(path: str) -> str:
    """Canonical key for GUI dedup: resolves symlinks, junctions and case."""
    try:
        return os.path.normcase(os.path.realpath(os.path.abspath(path)))
    except OSError:
        return os.path.normcase(os.path.abspath(path))


def human_time(sec: float) -> str:
    if sec < 60:
        return f"约 {sec:.0f} 秒"
    return f"约 {sec / 60:.1f} 分"


class ConflictDialog(tk.Toplevel):
    """Windows-Explorer-style dialog for an output filename collision."""

    def __init__(self, parent, filename: str, on_decision):
        super().__init__(parent)
        self.title("替换或跳过文件")
        self.resizable(False, False)
        self.transient(parent)
        self.on_decision = on_decision
        self.result_var = tk.StringVar(value="skip")

        ttk.Label(self, text=f"目标已包含一个名为“{filename}”的文件",
                  wraplength=430, justify="left").pack(anchor="w", padx=16, pady=(14, 10))

        frame = ttk.Frame(self)
        frame.pack(fill="x", padx=16, pady=2)
        opts = [
            ("keepboth", "保留两个文件（为新文件加标号）"),
            ("replace", "替换目标中的文件"),
            ("skip", "跳过这个文件"),
        ]
        for value, text in opts:
            ttk.Radiobutton(frame, text=text, value=value,
                            variable=self.result_var).pack(anchor="w", pady=3)

        ttk.Separator(self, orient="horizontal").pack(fill="x", padx=16, pady=10)
        self.all_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(self, text="对之后的所有同名文件都执行此操作",
                        variable=self.all_var).pack(anchor="w", padx=16)

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=16, pady=(12, 14))
        ttk.Button(btns, text="确定", command=self._confirm, width=12).pack(side="right")
        ttk.Button(btns, text="取消", command=self._cancel, width=12).pack(side="right", padx=(0, 8))

        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.grab_set()
        self.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, x)}+{max(0, y)}")
        self.wait_window(self)

    def _confirm(self):
        self.on_decision(self.result_var.get(), self.all_var.get())
        self.destroy()

    def _cancel(self):
        self.on_decision("cancel", False)
        self.destroy()


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1000x660")
        self.root.minsize(880, 560)
        self.files: list[str] = []
        self.meta: dict[str, dict] = {}
        self.q: queue.Queue = queue.Queue()
        self.running = False
        self._closing = False
        self._polling = False
        self.apply_all_action: str | None = None  # remembered collision choice

        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # Register the whole window (and its children) as a drop target using
        # tkinterdnd2/tkdnd. This works reliably on Windows and preserves
        # Unicode paths; windnd hooks the wrong HWND for TkAqua/Windows.
        # tkinterdnd2 is optional: without it the buttons below still work.
        if TkinterDnD is not None and hasattr(self.root, "drop_target_register"):
            try:
                if self._register_drop_target(self.root):
                    self.root.after(50, lambda: self._register_children(self.root))
                else:
                    self._log("[提示] 拖放功能不可用，请使用“添加 PDF 文件/文件夹”按钮")
            except Exception as exc:
                self._log(f"[提示] 拖放功能不可用：{exc}")
        self.root.after(100, self._poll)

    def _register_drop_target(self, widget) -> bool:
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self._on_dnd_event)
            return True
        except Exception:
            return False

    def _register_children(self, widget):
        for child in widget.winfo_children():
            self._register_drop_target(child)
            self._register_children(child)

    def _on_close(self):
        if self.running and not messagebox.askyesno(
                APP_TITLE,
                "正在处理中。现在退出会中止当前文件的处理；\n"
                "原件不会被修改，已完成的输出会保留。\n\n确定要退出吗？",
                parent=self.root):
            return
        self._closing = True
        self.root.destroy()

    def _on_dnd_event(self, event):
        # tkdnd returns strings, with paths containing spaces wrapped in {}.
        try:
            paths = list(self.root.tk.splitlist(event.data))
        except Exception:
            paths = [event.data]
        self._on_drop(paths)

    def _build(self):
        pad = dict(padx=10, pady=6)
        top = ttk.Frame(self.root)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="把 PDF 文件或文件夹拖进本窗口即可加入，或点击下面的按钮添加",
                  font=("Segoe UI", 10)).pack(anchor="w")

        btn_row = ttk.Frame(top)
        btn_row.pack(fill="x", pady=(8, 0))
        self.btn_start = ttk.Button(btn_row, text="开始自动优化", command=self.start)
        self.btn_files = ttk.Button(btn_row, text="添加 PDF 文件", command=self.add_files)
        self.btn_dir = ttk.Button(btn_row, text="添加文件夹（递归）", command=self.add_folder)
        self.btn_clear = ttk.Button(btn_row, text="清空列表", command=self.clear_files)
        self.btn_start.pack(side="left", padx=(0, 12))
        for b in (self.btn_files, self.btn_dir, self.btn_clear):
            b.pack(side="left", padx=(0, 8))

        list_frame = ttk.Frame(self.root)
        list_frame.pack(fill="both", expand=True, padx=10, pady=4)
        cols = ("name", "size", "est", "path", "status")
        self.tree = ttk.Treeview(list_frame, columns=cols, show="headings", height=9)
        self.tree.heading("name", text="文件名")
        self.tree.heading("size", text="大小")
        self.tree.heading("est", text="预估用时")
        self.tree.heading("path", text="所在目录")
        self.tree.heading("status", text="状态")
        self.tree.column("name", width=240, anchor="w")
        self.tree.column("size", width=90, anchor="w")
        self.tree.column("est", width=90, anchor="w")
        self.tree.column("path", width=320, anchor="w")
        self.tree.column("status", width=110, anchor="w")
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        opt = ttk.LabelFrame(self.root, text="输出与选项")
        opt.pack(fill="x", padx=10, pady=6)
        row1 = ttk.Frame(opt)
        row1.pack(fill="x", padx=8, pady=4)
        ttk.Label(row1, text="输出目录：").pack(side="left")
        self.out_var = tk.StringVar(value="")
        ttk.Entry(row1, textvariable=self.out_var, width=62).pack(side="left", padx=(0, 6), fill="x", expand=True)
        ttk.Button(row1, text="浏览…", command=self.choose_out).pack(side="left")
        ttk.Label(opt, text="留空时自动在每份文件的同目录下创建 _optimized 文件夹，绝不覆盖原件",
                  foreground="#666").pack(anchor="w", padx=8)

        row2 = ttk.Frame(opt)
        row2.pack(fill="x", padx=8, pady=(4, 2))
        ttk.Label(row2, text="图层精度：").pack(side="left")
        self.quality_var = tk.StringVar(value="标准（推荐）")
        ttk.Combobox(row2, textvariable=self.quality_var, state="readonly", width=20,
                     values=["快速", "标准（推荐）", "高清"]).pack(side="left", padx=(0, 16))
        self.verify_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(row2, text="优化后校验（较慢，失败自动放弃；不勾选则不校验）",
                        variable=self.verify_var).pack(side="left")
        self.skip_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row2, text="自动跳过无需优化的 PDF", variable=self.skip_var).pack(side="left", padx=(12, 0))

        row3 = ttk.Frame(opt)
        row3.pack(fill="x", padx=8, pady=(2, 8))
        self.copy_plain_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row3, text="无需优化的文件也复制到输出目录",
                        variable=self.copy_plain_var).pack(side="left")

        prog = ttk.Frame(self.root)
        prog.pack(fill="x", padx=10, pady=(4, 2))
        self.pbar = ttk.Progressbar(prog, mode="determinate", maximum=100)
        self.pbar.pack(fill="x")
        self.status = ttk.Label(prog, text="就绪")
        self.status.pack(anchor="w", pady=(3, 0))

        log_frame = ttk.LabelFrame(self.root, text="运行日志")
        log_frame.pack(fill="both", expand=True, padx=10, pady=6)
        self.log = tk.Text(log_frame, height=8, wrap="word")
        self.log.pack(fill="both", expand=True, padx=6, pady=6)

        foot = ttk.Frame(self.root)
        foot.pack(fill="x", padx=10, pady=(0, 8))
        ttk.Label(foot, text="仅替换慢速渐变装饰，文字 / 矢量 / 链接 / 书签均保持原样",
                  foreground="#666").pack(side="left")

    # -------- file list --------
    def _on_drop(self, dropped):
        """Accept PDF files/folders dragged onto the window (Windows only)."""
        paths = []
        for item in dropped:
            path = item if isinstance(item, str) else os.fsdecode(item)
            if os.path.isdir(path):
                paths.extend(iter_pdf_files(path))
            elif os.path.isfile(path) and path.lower().endswith(".pdf"):
                paths.append(path)
        if paths:
            self.root.after(0, lambda: self._add(paths))

    def add_files(self):
        paths = filedialog.askopenfilenames(title="选择 PDF 文件", filetypes=[("PDF 文件", "*.pdf")])
        self._add(paths)

    def add_folder(self):
        d = filedialog.askdirectory(title="选择文件夹")
        if not d:
            return
        self._add(list(iter_pdf_files(d)))

    def _add(self, paths):
        known = {_file_key(p) for p in self.files}
        new = []
        for p in paths:
            ap = os.path.abspath(p)
            key = _file_key(ap)
            if key in known or any(same_file(ap, existing) for existing in self.files):
                continue
            try:
                if not os.path.isfile(ap):
                    continue
                size = os.path.getsize(ap)
            except OSError:
                continue
            known.add(key)
            self.files.append(ap)
            self.meta[ap] = {"size": size, "groups": None, "est": None}
            row = self.tree.insert("", "end", values=(
                os.path.basename(ap), human_size(size), "计算中…",
                os.path.dirname(ap), "待处理"))
            self.meta[ap]["row"] = row
            new.append(ap)
        if not new:
            return
        self._log(f"已添加 {len(new)} 个文件，当前共 {len(self.files)} 个")
        # Estimate cost in the background so the UI stays responsive.
        # Snapshot the Tk variable on the main thread (Tk vars are not thread-safe).
        verify = self.verify_var.get()
        threading.Thread(target=self._estimate, args=(new, verify), daemon=True).start()

    def _estimate(self, paths, verify):
        for p in paths:
            try:
                groups = inspect_pdf(p)
                with pymupdf.open(p) as doc:
                    pages = len(doc)
                est = 0.5 if groups == 0 else 1.5 + groups * 1.2
                if verify and groups:
                    est += pages * 0.7
            except Exception:
                groups, est = 0, 1.0
            m = self.meta.get(p)
            if m is None:  # file list was cleared while estimating
                continue
            m["groups"] = groups
            m["est"] = est
            self.q.put(("estimate", p, groups, est))

    def clear_files(self):
        self.files.clear()
        self.meta.clear()
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.pbar["value"] = 0
        self.status.config(text="就绪")

    def choose_out(self):
        d = filedialog.askdirectory(title="选择输出目录（可取消以使用默认）")
        if d:
            self.out_var.set(os.path.abspath(d))

    def _log(self, text):
        self.log.insert("end", text + "\n")
        self.log.see("end")

    # -------- collision handling --------
    def _ask_collision(self, src, dst):
        """Called from the worker thread; blocks until the user decides.

        Never touch Tk from the worker: send a request through the queue and
        let _poll() (main thread) show the dialog, then wake us via an Event.
        """
        state = {"event": threading.Event(), "action": None, "apply_all": False}
        if self.apply_all_action is not None:
            state["action"] = self.apply_all_action
            state["event"].set()
            return state
        self.q.put(("conflict", dst, state))
        # Wait in small slices so a closed window cannot hang the worker forever.
        while not state["event"].wait(0.2):
            if self._closing or not self.running:
                state["action"] = "cancel"
                break
        return state

    def _resolve_dst(self, src, dst):
        """Return final output path, or None if the user chose skip/cancel."""
        if not os.path.exists(dst):
            return dst
        state = self._ask_collision(src, dst)
        action = state["action"]
        if action == "replace":
            return dst
        if action == "keepboth":
            return unique_path(dst)
        return None  # skip or cancel

    # -------- worker --------
    def start(self):
        if self.running:
            return
        targets = list(self.files)
        if not targets:
            messagebox.showinfo(APP_TITLE, "请先添加 PDF 文件或文件夹")
            return
        out_dir = self.out_var.get().strip() or None
        layer_dpi = {"快速": 96, "标准（推荐）": 144, "高清": 216}[self.quality_var.get()]
        # Snapshot all Tk state on the main thread (never read Tk vars in worker).
        settings = dict(
            verify=self.verify_var.get(),
            skip=self.skip_var.get(),
            copy_plain=self.copy_plain_var.get(),
        )
        self.running = True
        self.apply_all_action = None
        rows = []
        ests = []
        for p in targets:
            m = self.meta.get(p) or {}
            rows.append(m.get("row"))
            ests.append(m.get("est"))
        for b in (self.btn_start, self.btn_files, self.btn_dir, self.btn_clear):
            b.config(state="disabled")
        self.pbar["value"] = 0
        self._log(f"=== 开始处理 {len(targets)} 个文件 ===")
        args = (targets, rows, ests, out_dir, layer_dpi, settings)
        threading.Thread(target=self._worker, args=args, daemon=True).start()

    def _worker(self, targets, rows, ests, out_dir, layer_dpi, settings):
        ok_count = changed_count = fail_count = 0
        try:
            for idx, src in enumerate(targets):
                if self._closing:
                    break
                name = os.path.basename(src)
                row = rows[idx] if idx < len(rows) else None
                est = ests[idx] if idx < len(ests) else None
                prefix = f"({idx+1}/{len(targets)}) {name}"
                self.q.put(("status", prefix + (f"  预估 {human_time(est)}" if est else "")))
                self.q.put(("progress", int(100 * idx / len(targets))))
                t0 = time.perf_counter()
                try:
                    need = inspect_pdf(src) > 0
                    dst = (os.path.join(out_dir, name) if out_dir else
                           os.path.join(os.path.dirname(src), "_optimized", name))
                    if same_file(src, dst):
                        fail_count += 1
                        self.q.put(("row", row, "失败"))
                        self.q.put(("log", f"[失败] {name}：输出路径与源文件相同，"
                                           f"请更换输出目录（原件未改动）"))
                        continue
                    if not need and settings["skip"]:
                        if settings["copy_plain"]:
                            final = self._resolve_dst(src, dst)
                            if final:
                                atomic_copy(src, final)
                                self.q.put(("row", row, "已复制(原样)"))
                                self.q.put(("log", f"[复制] {name}：无需优化，原样复制"))
                            else:
                                self.q.put(("row", row, "已跳过"))
                                self.q.put(("log", f"[跳过] {name}：已按你的选择跳过"))
                        else:
                            self.q.put(("row", row, "已跳过"))
                            self.q.put(("log", f"[跳过] {name}：无需优化"))
                        ok_count += 1
                        continue

                    final = self._resolve_dst(src, dst)
                    if final is None:
                        self.q.put(("row", row, "已跳过"))
                        self.q.put(("log", f"[跳过] {name}：目标文件已存在，已按你的选择跳过"))
                        continue

                    res = optimize_pdf(
                        src, final,
                        verify_output=settings["verify"],
                        check_pixels=settings["verify"],
                        dpi=72, layer_dpi=layer_dpi,
                        progress=lambda pct, txt: self.q.put(("progress", int(
                            100 * (idx + pct / 100) / len(targets)))),
                    )
                    dt = time.perf_counter() - t0
                    if res.ok:
                        ok_count += 1
                        if res.changed:
                            changed_count += 1
                            actual = f" 实际 {dt:.1f}s"
                            msg = (f"[完成] {name}：替换 {res.layers} 处渐变，"
                                   f"{res.source_size/1e6:.2f} → {res.output_size/1e6:.2f} MB，用时 {dt:.1f}s")
                            self.q.put(("row", row, f"已优化{actual}"))
                        else:
                            if settings["copy_plain"]:
                                atomic_copy(src, final)
                                self.q.put(("row", row, "已复制(原样)"))
                                msg = f"[复制] {name}：{res.message}，原样复制，用时 {dt:.1f}s"
                            else:
                                self.q.put(("row", row, "无需优化"))
                                msg = f"[跳过] {name}：{res.message}，用时 {dt:.1f}s"
                    else:
                        fail_count += 1
                        msg = f"[失败] {name}：{res.message}（原件未改动）"
                        self.q.put(("row", row, "失败"))
                    self.q.put(("log", msg))
                    self.q.put(("status", f"{prefix}  实际 {dt:.1f}s"))
                except Exception as exc:
                    fail_count += 1
                    self.q.put(("row", row, "失败"))
                    self.q.put(("log", f"[失败] {name}：{exc}（原件未改动）"))
        finally:
            self.q.put(("progress", 100))
            self.q.put(("status", f"结束：成功 {ok_count}（实际优化 {changed_count}），失败 {fail_count}"))
            self.q.put(("log", f"=== 结束：成功 {ok_count}（实际优化 {changed_count}），失败 {fail_count} ==="))
            self.q.put(("done", None))

    def _poll(self):
        if self._polling:
            return
        self._polling = True
        try:
            while True:
                kind, *args = self.q.get_nowait()
                if kind == "log":
                    self._log(args[0])
                elif kind == "status":
                    self.status.config(text=args[0])
                elif kind == "progress":
                    self.pbar["value"] = args[0]
                elif kind == "row":
                    row, val = args
                    if row and self.tree.exists(row):
                        self.tree.set(row, "status", val)
                elif kind == "estimate":
                    path, groups, est = args
                    m = self.meta.get(path)
                    if m:
                        row = m.get("row")
                        if row and self.tree.exists(row):
                            self.tree.set(row, "est", human_time(est))
                elif kind == "conflict":
                    dst, state = args
                    def decide(action, apply_all, state=state):
                        state["action"] = action
                        state["apply_all"] = apply_all
                        if apply_all and action in ("keepboth", "replace", "skip"):
                            self.apply_all_action = action
                        state["event"].set()
                    ConflictDialog(self.root, os.path.basename(dst), decide)
                elif kind == "done":
                    self.running = False
                    for b in (self.btn_start, self.btn_files, self.btn_dir, self.btn_clear):
                        b.config(state="normal")
        except queue.Empty:
            pass
        finally:
            self._polling = False
            if not self._closing:
                try:
                    self.root.after(100, self._poll)
                except tk.TclError:
                    pass


def _enable_dpi_awareness():
    """Make the window crisp on high-DPI Windows displays (no-op elsewhere)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # system DPI aware
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def main():
    _enable_dpi_awareness()
    root = None
    if TkinterDnD is not None:
        try:
            root = TkinterDnD.Tk()
        except Exception:
            root = None  # tkdnd library missing/incompatible: fall back to plain Tk
    if root is None:
        root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
