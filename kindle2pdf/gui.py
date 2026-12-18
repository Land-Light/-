"""A small Tkinter control panel for the capture pipeline.

Lets the user pick the region, tweak the important knobs, run the capture on
a background thread (so the UI stays responsive and Stop works), and see live
progress. Everything display-related is imported lazily inside ``launch``.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from .config import CaptureConfig, Region
from .capture import ScreenCapturer
from .controller import CaptureController
from .page_turn import make_turner
from .region_picker import pick_region


def _enable_dpi_awareness() -> None:
    """On Windows, make the process DPI-aware before any Tk window exists.

    Without this, on a scaled display (e.g. 150%) Tk reports logical pixels
    while ``mss`` grabs physical pixels, so the selected region would be
    offset and the wrong size. Making the process DPI-aware puts both on the
    same physical-pixel coordinate system. No-op on other platforms.
    """
    import sys
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def launch(config: CaptureConfig | None = None) -> None:
    _enable_dpi_awareness()
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    cfg = config or CaptureConfig()

    root = tk.Tk()
    root.title("Kindle → PDF  (auto-scroll capture)")
    root.resizable(False, False)
    # Float above everything — including a full-screen Kindle — so the Start
    # button stays clickable. It is minimised during capture, so it never
    # appears in the shot.
    try:
        root.attributes("-topmost", True)
    except tk.TclError:
        pass
    pad = {"padx": 8, "pady": 4}

    region_var = tk.StringVar(value="(not set)")
    key_var = tk.StringVar(value=cfg.turn_key)
    pages_var = tk.IntVar(value=cfg.max_pages)
    settle_var = tk.DoubleVar(value=cfg.page_settle)
    delay_var = tk.DoubleVar(value=cfg.start_delay)
    autocrop_var = tk.BooleanVar(value=cfg.autocrop)
    ocr_var = tk.BooleanVar(value=cfg.ocr)
    out_var = tk.StringVar(value=cfg.output_pdf)
    target_var = tk.StringVar(value=cfg.target_window)
    topmost_var = tk.BooleanVar(value=True)
    timestamp_var = tk.BooleanVar(value=cfg.timestamp_output)
    status_var = tk.StringVar(value="Kindleを開いてStartを押すだけ。")

    controller_box: dict = {"ctrl": None, "thread": None}

    def set_region_label():
        r = cfg.region
        region_var.set(f"{r.width}×{r.height} @ ({r.left},{r.top})"
                       if r.is_valid else "(not set)")

    def on_pick():
        # Hide the panel so it isn't captured, but keep the same Tk
        # interpreter: the overlay is a modal child of ``root`` (a second
        # tk.Tk() here crashes on Windows). Any failure is reported instead
        # of taking the whole app down.
        root.withdraw()
        root.update_idletasks()
        try:
            r = pick_region(parent=root)
        except Exception as e:
            r = None
            messagebox.showerror("Region selection failed", str(e))
        finally:
            root.deiconify()
            root.lift()
        if r is not None:
            cfg.region = r
            set_region_label()
            status_var.set("Region set. Focus your Kindle window, then Start.")

    def on_browse():
        p = filedialog.asksaveasfilename(
            defaultextension=".pdf", filetypes=[("PDF", "*.pdf")],
            initialfile=out_var.get())
        if p:
            out_var.set(p)

    def progress(page_index, note):
        status_var.set(f"Page {page_index}: {note}")

    def worker():
        cfg.turn_key = key_var.get()
        cfg.max_pages = int(pages_var.get())
        cfg.page_settle = float(settle_var.get())
        cfg.start_delay = float(delay_var.get())
        cfg.autocrop = bool(autocrop_var.get())
        cfg.ocr = bool(ocr_var.get())
        cfg.output_pdf = out_var.get()
        cfg.timestamp_output = bool(timestamp_var.get())
        cfg.target_window = target_var.get().strip()

        def fail(title, err):
            root.after(0, root.deiconify)
            root.after(0, lambda: messagebox.showerror(title, str(err)))
            root.after(0, lambda: _set_running(False))

        # Hide our own control panel so it never appears in the capture, then
        # resolve the capture region as late as possible (after we're hidden).
        root.after(0, root.iconify)
        time.sleep(0.4)

        region_source = "region"
        try:
            if cfg.capture_target_window and cfg.target_window:
                from .window_focus import focus_and_bounds
                r = focus_and_bounds(cfg.target_window, exclude_title=root.title())
                if r is not None and r.is_valid:
                    cfg.region = r
                    region_source = f"'{cfg.target_window}' ウィンドウ"
            if not cfg.region.is_valid:
                from .capture import primary_monitor_region
                cfg.region = primary_monitor_region()
                region_source = "全画面"
        except Exception as e:
            fail("準備に失敗しました", e)
            return

        try:
            cfg.validate()
        except ValueError as e:
            fail("設定が不正です", e)
            return

        root.after(0, lambda: status_var.set(f"撮影対象: {region_source}"))
        # Resolve the output name now so each run lands in its own file.
        cfg.output_pdf = cfg.resolved_output()
        ctrl = CaptureController(
            cfg, ScreenCapturer(cfg.region), make_turner(cfg), progress=progress)
        controller_box["ctrl"] = ctrl
        try:
            result = ctrl.run()
        except Exception as e:  # surface any runtime failure to the user
            fail("キャプチャに失敗しました", e)
            return

        root.after(0, root.deiconify)
        msg = f"完了: {result.pages_captured} ページ → {result.output_pdf}"
        if result.pages_captured <= 1:
            msg += ("\n\n⚠ 1ページしか撮れていません。Kindleが前面・全画面に"
                    "なっていない可能性があります。Kindleを全画面表示にして"
                    "もう一度お試しください。")
        if result.reached_end:
            msg += "（最終ページを自動検知）"
        if result.stopped_early:
            msg += "（停止）"
        if result.message:
            msg += f"\n{result.message}"
        root.after(0, lambda: status_var.set(msg))
        root.after(0, lambda: messagebox.showinfo("終了", msg))
        root.after(0, lambda: _set_running(False))

    def _set_running(running: bool):
        start_btn.config(state="disabled" if running else "normal")
        stop_btn.config(state="normal" if running else "disabled")

    def on_start():
        # The worker resolves the region itself (Kindle window, else full
        # screen), so there is nothing to set up here — just go.
        _set_running(True)
        status_var.set("開始します…")
        t = threading.Thread(target=worker, daemon=True)
        controller_box["thread"] = t
        t.start()

    def on_stop():
        ctrl = controller_box.get("ctrl")
        if ctrl is not None:
            ctrl.request_stop()
            status_var.set("Stopping after current page…")

    def on_toggle_topmost():
        try:
            root.attributes("-topmost", bool(topmost_var.get()))
        except tk.TclError:
            pass

    # -- layout -----------------------------------------------------------
    frm = ttk.Frame(root, padding=12)
    frm.grid()
    row = 0
    ttk.Label(frm, text="① Kindleを開いて全画面にする", foreground="#333").grid(
        row=row, column=0, columnspan=3, sticky="w", **pad)
    row += 1
    ttk.Label(frm, text="② ▶ Start を押すだけ", foreground="#333").grid(
        row=row, column=0, columnspan=3, sticky="w", **pad)
    row += 1
    ttk.Separator(frm, orient="horizontal").grid(
        row=row, column=0, columnspan=3, sticky="we", pady=6)
    row += 1
    ttk.Label(frm, text="対象ウィンドウ名").grid(row=row, column=0, sticky="w", **pad)
    ttk.Entry(frm, textvariable=target_var, width=16).grid(
        row=row, column=1, sticky="w", **pad)
    ttk.Label(frm, text="（この名前の窓を自動で前面化）").grid(
        row=row, column=2, sticky="w")
    row += 1
    ttk.Label(frm, text="ページ送りキー").grid(row=row, column=0, sticky="w", **pad)
    ttk.Combobox(frm, textvariable=key_var, width=12,
                 values=["right", "left", "pagedown", "pageup", "space"]).grid(
        row=row, column=1, sticky="w", **pad)
    row += 1
    ttk.Label(frm, text="最大ページ数").grid(row=row, column=0, sticky="w", **pad)
    ttk.Entry(frm, textvariable=pages_var, width=10).grid(
        row=row, column=1, sticky="w", **pad)
    row += 1
    ttk.Label(frm, text="ページ送り後の待機(秒)").grid(row=row, column=0, sticky="w", **pad)
    ttk.Entry(frm, textvariable=settle_var, width=10).grid(
        row=row, column=1, sticky="w", **pad)
    row += 1
    ttk.Label(frm, text="開始までの待機(秒)").grid(row=row, column=0, sticky="w", **pad)
    ttk.Entry(frm, textvariable=delay_var, width=10).grid(
        row=row, column=1, sticky="w", **pad)
    row += 1
    ttk.Checkbutton(frm, text="余白を自動トリミング", variable=autocrop_var).grid(
        row=row, column=0, columnspan=2, sticky="w", **pad)
    row += 1
    ttk.Checkbutton(frm, text="検索可能OCR層を付与 (要 ocrmypdf)",
                    variable=ocr_var).grid(row=row, column=0, columnspan=2,
                                           sticky="w", **pad)
    row += 1
    ttk.Checkbutton(frm, text="このパネルを常に最前面に表示",
                    variable=topmost_var, command=on_toggle_topmost).grid(
        row=row, column=0, columnspan=2, sticky="w", **pad)
    row += 1
    ttk.Label(frm, text="出力PDF").grid(row=row, column=0, sticky="w", **pad)
    ttk.Entry(frm, textvariable=out_var, width=28).grid(
        row=row, column=1, sticky="w", **pad)
    ttk.Button(frm, text="…", width=3, command=on_browse).grid(
        row=row, column=2, sticky="w")
    row += 1
    ttk.Checkbutton(frm, text="ファイル名に日時を付ける（毎回別ファイル）",
                    variable=timestamp_var).grid(
        row=row, column=0, columnspan=3, sticky="w", **pad)
    row += 1
    ttk.Button(frm, text="範囲を手動指定 (任意)", command=on_pick).grid(
        row=row, column=0, sticky="w", **pad)
    ttk.Label(frm, textvariable=region_var).grid(
        row=row, column=1, columnspan=2, sticky="w", **pad)
    row += 1
    start_btn = ttk.Button(frm, text="▶ Start", command=on_start)
    start_btn.grid(row=row, column=0, sticky="we", **pad)
    stop_btn = ttk.Button(frm, text="■ Stop", command=on_stop, state="disabled")
    stop_btn.grid(row=row, column=1, sticky="we", **pad)
    row += 1
    ttk.Label(frm, textvariable=status_var, wraplength=380,
              foreground="#0066aa").grid(row=row, column=0, columnspan=3,
                                         sticky="w", **pad)

    set_region_label()
    root.mainloop()
