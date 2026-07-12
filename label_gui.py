#!/usr/bin/env python3
"""桌面标注 GUI：多卡口同车牌 → 各抓拍时空窗找轨迹."""

from __future__ import annotations

import sys
import tkinter as tk
from datetime import datetime, timezone, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import matplotlib

matplotlib.use("TkAgg")
from matplotlib import font_manager, rcParams
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from ground_truth.config_paths import resolve_db_path
from ground_truth.raw_db import (
    add_label,
    chain_kinematic_consistency,
    compute_track_intersection,
    connect,
    cumulative_intersection_up_to,
    dataset_info,
    delete_label,
    delete_labels,
    export_labels,
    labeled_gantry_uids_for_plate,
    list_labels,
    list_multi_gantry_plates,
    load_ui_state,
    pick_best_track_by_delta,
    plate_capture_track_candidates,
    plate_label_counts,
    query_track_points,
    save_ui_state,
    track_combined_delta_score,
    travel_order_indices,
)

CST = timezone(timedelta(hours=8))
DEFAULT_DB = resolve_db_path()
# 默认时空窗参数（可通过界面调节）
DEFAULT_TIME_PAD_S = 10
DEFAULT_BEFORE_M = 100.0
DEFAULT_AFTER_M = 600.0
# 界面排除卡口（与 raw_db.EXCLUDED_GANTRY_KEYS 一致）
EXCLUDE_GANTRIES_HINT = "已排除 KKJK-28/29/30"
UI_FONT_CANDIDATES = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "SimHei",
    "SimSun",
    "DengXian",
)


def _pick_chinese_font() -> str:
    available = {f.name for f in font_manager.fontManager.ttflist}
    for name in UI_FONT_CANDIDATES:
        if name in available:
            return name
    # 直接注册 Windows 字体文件作兜底
    for path in (
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\msyhbd.ttc"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
        Path(r"C:\Windows\Fonts\simsun.ttc"),
    ):
        if path.exists():
            font_manager.fontManager.addfont(str(path))
            return font_manager.FontProperties(fname=str(path)).get_name()
    return "sans-serif"


CN_FONT = _pick_chinese_font()
rcParams["font.sans-serif"] = [CN_FONT, "DejaVu Sans"]
rcParams["font.family"] = "sans-serif"
rcParams["axes.unicode_minus"] = False


def fmt_ms(ms: int | None) -> str:
    if ms is None:
        return "-"
    return datetime.fromtimestamp(ms / 1000, tz=CST).strftime("%H:%M:%S")


class LabelApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("车牌→轨迹 标注（多卡口同牌 · 时空窗）")
        self.geometry("1480x900")
        self.minsize(1280, 760)
        self._setup_ui_fonts()

        self.db_path: Path | None = None
        self.con = None
        self.dataset_id = ""
        self.plates: list[dict] = []
        self._visible_plates: list[dict] = []
        self.current_plate: str | None = None
        self.capture_rows: list[dict] = []  # plate_capture_track_candidates 结果
        self.selected_capture_idx: int | None = None
        self.selected_track: dict | None = None
        self._track_cache: dict[tuple[str, int], list[dict]] = {}
        self._label_counts: dict[str, int] = {}
        self._labeled_uids: set[str] = set()
        self.intersection_info: dict = {
            "intersection": [],
            "soft_tracks": [],
            "best_track": None,
            "gantry_with_candidates": 0,
            "is_hard": False,
        }
        self.preferred_track_id: str | None = None
        self.filter_start_idx: int | None = None  # 层层过滤起点（行驶序）
        self.cumulative_info: dict = {
            "intersection": [],
            "chain_text": "—",
            "best_track": None,
            "scores": {},
            "ordered_indices": [],
        }
        self._cum_track_rows: list[dict] = []  # 交集列表展示用

        # 可调节时空窗参数
        self.time_pad_s = tk.IntVar(value=DEFAULT_TIME_PAD_S)
        self.before_m_val = tk.DoubleVar(value=DEFAULT_BEFORE_M)
        self.after_m_val = tk.DoubleVar(value=DEFAULT_AFTER_M)
        self._kinematic_info: list[dict] = []  # 链上逐对运动学一致性

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._build_ui()
        if DEFAULT_DB.exists():
            self.load_db(DEFAULT_DB)

    def _setup_ui_fonts(self) -> None:
        """Tk / ttk 统一中文字体，避免方框或乱码."""
        family = CN_FONT if CN_FONT != "sans-serif" else "Microsoft YaHei"
        self.option_add("*Font", (family, 10))
        style = ttk.Style(self)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        for name in (
            ".",
            "TLabel",
            "TButton",
            "TEntry",
            "TLabelframe.Label",
            "Treeview",
            "Treeview.Heading",
            "TSpinbox",
            "TRadiobutton",
        ):
            style.configure(name, font=(family, 10))
        style.configure("Treeview", rowheight=26)
        self._ui_font = (family, 10)
        self._ui_font_mono = (family, 10)

    def _build_ui(self) -> None:
        top = ttk.Frame(self, padding=8)
        top.pack(fill=tk.X)

        ttk.Button(top, text="打开数据库…", command=self.browse_db).pack(side=tk.LEFT)
        self.db_label = ttk.Label(top, text="未加载数据库")
        self.db_label.pack(side=tk.LEFT, padx=10)

        ttk.Label(top, text="最少卡口数").pack(side=tk.LEFT, padx=(16, 4))
        self.min_gantries = tk.IntVar(value=2)
        ttk.Spinbox(top, from_=2, to=20, textvariable=self.min_gantries, width=4).pack(side=tk.LEFT)
        ttk.Button(top, text="刷新列表进度", command=self.refresh_plates).pack(side=tk.LEFT, padx=8)
        ttk.Button(top, text="续标上次车牌", command=self.resume_last_plate).pack(side=tk.LEFT, padx=4)
        ttk.Button(top, text="导出真值…", command=self.export_ground_truth).pack(side=tk.LEFT, padx=4)

        ttk.Label(
            top,
            text=EXCLUDE_GANTRIES_HINT,
        ).pack(side=tk.RIGHT)

        # ── 可调节时空窗参数 ──
        settings = ttk.Frame(self, padding=(8, 0, 8, 4))
        settings.pack(fill=tk.X)
        ttk.Label(settings, text="时空窗：±").pack(side=tk.LEFT)
        sp_time = ttk.Spinbox(
            settings, from_=1, to=120, textvariable=self.time_pad_s, width=4
        )
        sp_time.pack(side=tk.LEFT)
        ttk.Label(settings, text="s").pack(side=tk.LEFT, padx=(0, 8))

        ttk.Label(settings, text="段前").pack(side=tk.LEFT)
        sp_before = ttk.Spinbox(
            settings, from_=0, to=1000, textvariable=self.before_m_val, width=5
        )
        sp_before.pack(side=tk.LEFT)
        ttk.Label(settings, text="m").pack(side=tk.LEFT, padx=(0, 8))

        ttk.Label(settings, text="段后").pack(side=tk.LEFT)
        sp_after = ttk.Spinbox(
            settings, from_=0, to=2000, textvariable=self.after_m_val, width=5
        )
        sp_after.pack(side=tk.LEFT)
        ttk.Label(settings, text="m").pack(side=tk.LEFT, padx=(8, 4))

        ttk.Button(settings, text="刷新候选", command=self.refresh_candidates).pack(
            side=tk.LEFT, padx=4
        )
        ttk.Label(
            settings,
            text="放宽参数可获更多候选；改参后点「刷新候选」",
            foreground="#888",
        ).pack(side=tk.LEFT, padx=(8, 0))

        body = ttk.Panedwindow(self, orient=tk.HORIZONTAL)
        body.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)

        left = ttk.Frame(body, padding=4)
        mid = ttk.Frame(body, padding=4)
        right = ttk.Frame(body, padding=4)
        body.add(left, weight=1)
        body.add(mid, weight=3)
        body.add(right, weight=2)

        # ── 左：多卡口同车牌 ──
        ttk.Label(left, text="多卡口同车牌（√=已标进度）").pack(anchor=tk.W)
        self.plate_filter = tk.StringVar()
        ent = ttk.Entry(left, textvariable=self.plate_filter)
        ent.pack(fill=tk.X, pady=4)
        ent.bind("<KeyRelease>", lambda _e: self._filter_plates())

        self.plate_list = tk.Listbox(left, exportselection=False, font=self._ui_font)
        self.plate_list.pack(fill=tk.BOTH, expand=True)
        self.plate_list.bind("<<ListboxSelect>>", self.on_plate_select)

        self.intersect_var = tk.StringVar(value="行驶累积交集：—")
        ttk.Label(left, textvariable=self.intersect_var, wraplength=280).pack(
            fill=tk.X, pady=(6, 2), anchor=tk.W
        )

        # ── 中：图 + 该牌各卡口抓拍 ──
        fig_frame = ttk.Frame(mid)
        fig_frame.pack(fill=tk.BOTH, expand=True)
        self.fig = Figure(figsize=(6.5, 3.6), dpi=100)
        self.ax = self.fig.add_subplot(111)
        self.ax.grid(True, alpha=0.3)
        self.canvas = FigureCanvasTkAgg(self.fig, master=fig_frame)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        NavigationToolbar2Tk(self.canvas, fig_frame).update()

        cap_frame = ttk.LabelFrame(
            mid, text="该车牌各卡口抓拍（按时间=行驶顺序；可分段绑不同轨迹）", padding=4
        )
        cap_frame.pack(fill=tk.BOTH, expand=False, pady=(6, 0))
        cap_tools = ttk.Frame(cap_frame)
        cap_tools.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(
            cap_tools, text="将选中卡口设为过滤起点", command=self.set_filter_start
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            cap_tools, text="起点重置为行驶首卡口", command=self.reset_filter_start
        ).pack(side=tk.LEFT, padx=(0, 6))
        self.filter_start_var = tk.StringVar(value="过滤起点：行驶首卡口")
        ttk.Label(cap_tools, textvariable=self.filter_start_var).pack(side=tk.LEFT)
        ccols = ("gantry", "dir", "time", "mileage", "n_tracks")
        self.cap_tree = ttk.Treeview(cap_frame, columns=ccols, show="headings", height=7)
        for c, title, w in [
            ("gantry", "卡口", 110),
            ("dir", "方向", 50),
            ("time", "抓拍时间", 100),
            ("mileage", "桩号", 100),
            ("n_tracks", "候选数", 70),
        ]:
            self.cap_tree.heading(c, text=title)
            self.cap_tree.column(
                c,
                width=w,
                minwidth=w,
                stretch=(c == "gantry"),
                anchor=tk.CENTER,
            )
        self.cap_tree.pack(fill=tk.BOTH, expand=True)
        self.cap_tree.bind("<<TreeviewSelect>>", self.on_capture_select)

        # ── 右：当前卡口候选 + 累积交集候选 + 标注 ──
        right_split = ttk.Panedwindow(right, orient=tk.VERTICAL)
        right_split.pack(fill=tk.BOTH, expand=True)

        track_frame = ttk.LabelFrame(right_split, text="① 当前卡口 · 候选轨迹ID", padding=4)
        inter_frame = ttk.LabelFrame(
            right_split, text="② 过滤段累积交集（起点→当前）· 可分段不同轨迹", padding=4
        )
        right_split.add(track_frame, weight=2)
        right_split.add(inter_frame, weight=2)

        tcols = ("track", "src", "pts", "dt", "dm", "dlane")
        self.track_tree = ttk.Treeview(track_frame, columns=tcols, show="headings", height=7)
        for c, title, w in [
            ("track", "轨迹 ID", 200),
            ("src", "来源", 60),
            ("pts", "点数", 40),
            ("dt", "Δt(s)", 55),
            ("dm", "Δm", 50),
            ("dlane", "Δ车道", 50),
        ]:
            self.track_tree.heading(c, text=title)
            self.track_tree.column(
                c,
                width=w,
                minwidth=w,
                stretch=(c == "track"),
                anchor=tk.W if c == "track" else tk.CENTER,
            )
        self.track_tree.pack(fill=tk.BOTH, expand=True)
        self.track_tree.bind("<<TreeviewSelect>>", self.on_track_select)
        self.track_tree.bind("<Double-Button-1>", self.on_track_tree_double_click)
        ttk.Label(
            track_frame,
            text="来源：覆盖穿越段=观测(段内均值)；仅段后=回插；仅段前=没进穿越段(不算Δ)。双击轨迹ID可复制",
            wraplength=380,
            foreground="#555555",
            font=(self._ui_font[0], 8),
        ).pack(fill=tk.X, anchor=tk.W, pady=(4, 0))

        self.chain_var = tk.StringVar(value="过滤链：—")
        ttk.Label(inter_frame, textvariable=self.chain_var, wraplength=360).pack(
            fill=tk.X, anchor=tk.W, pady=(0, 4)
        )
        icols = ("track", "score", "dt", "dm", "dlane", "kinematic")
        self.inter_tree = ttk.Treeview(inter_frame, columns=icols, show="headings", height=7)
        for c, title, w in [
            ("track", "交集轨迹 ID", 200),
            ("score", "综合Δ", 70),
            ("dt", "Δt(s)", 55),
            ("dm", "Δm", 50),
            ("dlane", "Δ车道", 50),
            ("kinematic", "邻段衔接", 65),
        ]:
            self.inter_tree.heading(c, text=title)
            self.inter_tree.column(
                c,
                width=w,
                minwidth=w,
                stretch=(c == "track"),
                anchor=tk.W if c == "track" else tk.CENTER,
            )
        self.inter_tree.pack(fill=tk.BOTH, expand=True)
        self.inter_tree.bind("<<TreeviewSelect>>", self.on_inter_track_select)
        self.inter_tree.bind("<Double-Button-1>", self.on_inter_tree_double_click)

        btn_row = ttk.Frame(right)
        btn_row.pack(fill=tk.X, pady=6)
        ttk.Button(btn_row, text="确认匹配（本卡口）", command=self.confirm_label).pack(
            side=tk.LEFT, padx=2
        )
        ttk.Button(
            btn_row, text="一键标注当前过滤段", command=self.confirm_intersection_all
        ).pack(side=tk.LEFT, padx=2)

        lab_frame = ttk.LabelFrame(right, text="当前车牌 · 已标注（真值）", padding=4)
        lab_frame.pack(fill=tk.BOTH, expand=True)
        lab_btn = ttk.Frame(lab_frame)
        lab_btn.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(lab_btn, text="全选标注", command=self.select_all_labels).pack(
            side=tk.LEFT, padx=2
        )
        ttk.Button(lab_btn, text="删除选中标注", command=self.remove_label).pack(
            side=tk.LEFT, padx=2
        )
        ttk.Button(lab_btn, text="清空当前车牌标注", command=self.clear_all_labels).pack(
            side=tk.LEFT, padx=2
        )

        lcols = ("id", "plate", "gantry", "track", "time")
        self.label_tree = ttk.Treeview(
            lab_frame,
            columns=lcols,
            show="headings",
            height=8,
            selectmode="extended",
        )
        for c, title, w in [
            ("id", "ID", 45),
            ("plate", "车牌", 95),
            ("gantry", "卡口", 80),
            ("track", "轨迹 ID", 210),
            ("time", "抓拍", 85),
        ]:
            self.label_tree.heading(c, text=title)
            self.label_tree.column(
                c,
                width=w,
                minwidth=w,
                stretch=(c == "track"),
                anchor=tk.W if c in ("track", "plate") else tk.CENTER,
            )
        self.label_tree.pack(fill=tk.BOTH, expand=True)
        self.label_tree.bind("<Delete>", lambda _e: self.remove_label())
        self.label_tree.bind("<Control-a>", self._on_label_ctrl_a)
        self.label_tree.bind("<Control-A>", self._on_label_ctrl_a)

        self.status = ttk.Label(self, text="就绪", relief=tk.SUNKEN, anchor=tk.W)
        self.status.pack(fill=tk.X, side=tk.BOTTOM)

    # ── DB ──
    def browse_db(self) -> None:
        path = filedialog.askopenfilename(
            title="选择数据库",
            filetypes=[("SQLite", "*.db"), ("All", "*.*")],
            initialdir=str(ROOT),
        )
        if path:
            self.load_db(Path(path))

    def load_db(self, path: Path) -> None:
        try:
            if self.con:
                self.con.close()
            self.con = connect(path)
            info = dataset_info(self.con)
            if not info:
                messagebox.showerror("错误", "库中无 datasets，请先 ingest_raw_db.py")
                return
            self.db_path = path
            self.dataset_id = info["dataset_id"]
            self.db_label.config(
                text=f"{path.name} | {self.dataset_id} | gantry={info['gantry_rows']}"
            )
            self._track_cache.clear()
            self.refresh_plates()
            self.refresh_labels()
            # 自动续标延后到窗口显示后，避免启动时界面无响应
            st = load_ui_state(self.con, self.dataset_id)
            last = (st or {}).get("last_plate")
            if last:
                self.status.config(text=f"已加载 {path} · 即将续标 {last}…")
                self.after(50, lambda p=last: self._select_plate_in_list(p, load=True))
            else:
                self.status.config(text=f"已加载 {path}")
        except Exception as e:
            messagebox.showerror("打开失败", str(e))

    def resume_last_plate(self) -> None:
        if not self.con:
            return
        st = load_ui_state(self.con, self.dataset_id)
        last = (st or {}).get("last_plate")
        if not last:
            messagebox.showinfo("续标", "没有上次进度记录")
            return
        if not self._select_plate_in_list(last, load=True):
            messagebox.showinfo("续标", f"列表中未找到上次车牌：{last}")

    def export_ground_truth(self) -> None:
        if not self.con:
            messagebox.showinfo("导出", "请先打开数据库")
            return
        rows = list_labels(self.con, self.dataset_id)
        if not rows:
            messagebox.showinfo(
                "导出",
                "库内尚无人工标注。\n标完后点顶部「导出真值…」即可导出 JSON。",
            )
            return
        default_dir = self.db_path.parent / "exports" if self.db_path else ROOT
        out = filedialog.askdirectory(
            title="选择导出目录",
            initialdir=str(default_dir),
        )
        if not out:
            return
        try:
            paths = export_labels(
                self.con, Path(out), dataset_id=self.dataset_id
            )
            msg = f"已导出 {len(rows)} 条真值 JSON：\n{paths['json']}"
            self.status.config(text=f"已导出真值 {len(rows)} 条 → {paths['json'].name}")
            messagebox.showinfo("导出完成", msg)
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def _select_plate_in_list(self, plate: str, *, load: bool) -> bool:
        for i, p in enumerate(self._visible_plates):
            if p["plate_number"] == plate:
                self.plate_list.selection_clear(0, tk.END)
                self.plate_list.selection_set(i)
                self.plate_list.see(i)
                if load:
                    self._load_plate(plate)
                return True
        # 不在当前过滤结果里：清空过滤再找
        if self.plate_filter.get().strip():
            self.plate_filter.set("")
            self._filter_plates()
            return self._select_plate_in_list(plate, load=load)
        return False

    def refresh_plates(self) -> None:
        if not self.con:
            return
        self.plates = list_multi_gantry_plates(
            self.con, min_gantries=int(self.min_gantries.get())
        )
        self._label_counts = plate_label_counts(self.con, self.dataset_id)
        # 未完成的排前面，便于续标
        self.plates.sort(
            key=lambda p: (
                0
                if self._label_counts.get(p["plate_number"], 0) < int(p["capture_count"])
                else 1,
                -int(p["gantry_count"]),
                p["plate_number"],
            )
        )
        self._filter_plates()
        self.status.config(text=f"多卡口同牌 {len(self.plates)} 个")

    def _filter_plates(self) -> None:
        q = self.plate_filter.get().strip()
        self.plate_list.delete(0, tk.END)
        self._visible_plates = []
        for p in self.plates:
            if q and q not in p["plate_number"]:
                continue
            self._visible_plates.append(p)
            done = self._label_counts.get(p["plate_number"], 0)
            total = int(p["capture_count"])
            if done <= 0:
                mark = "○"
            elif done >= total:
                mark = "√"
            else:
                mark = "…"
            self.plate_list.insert(
                tk.END,
                f"{mark} {p['plate_number']}  · {p['gantry_count']}卡口 · 已标{done}/{total}",
            )

    def refresh_candidates(self) -> None:
        """用当前时空窗参数重新查询候选轨迹."""
        if not self.con or not self.current_plate:
            self.status.config(text="请先选择一个车牌")
            return
        plate = self.current_plate
        self.status.config(text=f"重新查询 {plate} 候选（±{self.time_pad_s.get()}s）…")
        self.update_idletasks()
        self._load_plate(plate)
        self.status.config(
            text=f"已刷新 {plate} · 时空窗±{self.time_pad_s.get()}s "
            f"前{int(self.before_m_val.get())}m后{int(self.after_m_val.get())}m"
        )

    # ── 选车牌 ──
    def on_plate_select(self, _evt=None) -> None:
        sel = self.plate_list.curselection()
        if not sel or not self.con:
            return
        plate = self._visible_plates[sel[0]]["plate_number"]
        self._load_plate(plate)

    def _load_plate(self, plate: str) -> None:
        assert self.con is not None
        self.current_plate = plate
        save_ui_state(self.con, self.dataset_id, plate)
        self.status.config(text=f"查询 {plate} 各卡口候选轨迹…")
        self.update_idletasks()

        self.capture_rows = plate_capture_track_candidates(
            self.con,
            plate,
            time_pad_ms=self.time_pad_s.get() * 1000,
            before_m=self.before_m_val.get(),
            after_m=self.after_m_val.get(),
        )
        self._labeled_uids = labeled_gantry_uids_for_plate(
            self.con, self.dataset_id, plate
        )
        self.intersection_info = compute_track_intersection(self.capture_rows)
        self.preferred_track_id = self.intersection_info.get("best_track")
        self.filter_start_idx = None  # 默认行驶首卡口
        self._update_filter_start_label()
        self.cumulative_info = {
            "intersection": [],
            "chain_text": "—",
            "best_track": None,
            "scores": {},
            "ordered_indices": [],
        }
        self._cum_track_rows = []
        self._kinematic_info = []
        self._update_intersect_label()

        self.selected_capture_idx = None
        self.selected_track = None
        self._fill_captures()
        self._fill_tracks([])
        self._fill_inter_tracks(None, [])
        self.chain_var.set("过滤链：—")
        self.refresh_labels()  # 只显示当前车牌标注
        self._plot_plate(highlight_track=self.preferred_track_id)

        # 自动跳到第一个未标注卡口，并预选交集轨迹
        self._focus_next_unlabeled_capture()

        n_tracks = sum(len(r["tracks"]) for r in self.capture_rows)
        inter = self.intersection_info.get("intersection") or []
        kind = "硬交集" if self.intersection_info.get("is_hard") else "最大覆盖"
        self.status.config(
            text=(
                f"{plate} · {len(self.capture_rows)} 卡口 · 候选合计 {n_tracks} · "
                f"{kind}推荐 {self.preferred_track_id or '无'} "
                f"(交集{len(inter)}条·综合Δ最小) · 已标{len(self._labeled_uids)}/{len(self.capture_rows)}"
            )
        )

    def _update_intersect_label(self) -> None:
        info = self.intersection_info
        best = info.get("best_track")
        soft = info.get("soft_tracks") or []
        n_g = info.get("gantry_with_candidates") or 0
        tip = "一键只标「起点→当前」过滤段，可换起点再标后段"
        if info.get("is_hard") and best:
            sc, _ = track_combined_delta_score(self.capture_rows, best)
            self.intersect_var.set(
                f"参考·全卡口硬交集({n_g})最优：{best} ({sc:.1f})\n{tip}"
            )
        elif best and soft:
            hit = next((x for x in soft if x[0] == best), None)
            cov = f"{hit[1]}/{hit[2]}" if hit else "?"
            self.intersect_var.set(f"参考·最大覆盖 {cov}：{best}\n{tip}")
        else:
            self.intersect_var.set(f"无全卡口交集\n{tip}")

    def _update_filter_start_label(self) -> None:
        if not self.capture_rows:
            self.filter_start_var.set("过滤起点：—")
            return
        ordered = travel_order_indices(self.capture_rows)
        idx = self.filter_start_idx if self.filter_start_idx is not None else ordered[0]
        if idx < 0 or idx >= len(self.capture_rows):
            self.filter_start_var.set("过滤起点：—")
            return
        gk = self.capture_rows[idx]["capture"]["gantry_key"]
        if self.filter_start_idx is None:
            self.filter_start_var.set(f"过滤起点：{gk}（行驶首）")
        else:
            self.filter_start_var.set(f"过滤起点：▶{gk}")

    def set_filter_start(self) -> None:
        sel = self.cap_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在中间列表选中一个卡口作为过滤起点")
            return
        self.filter_start_idx = int(sel[0])
        self._update_filter_start_label()
        self._fill_captures()
        end = self.selected_capture_idx if self.selected_capture_idx is not None else self.filter_start_idx
        self._refresh_cumulative(end)
        if self.selected_capture_idx is not None:
            tracks = self._sorted_tracks(self.capture_rows[self.selected_capture_idx]["tracks"])
            self.capture_rows[self.selected_capture_idx]["tracks"] = tracks
            self._fill_tracks(tracks)
            self._auto_select_preferred_track(tracks)
            self._plot_plate(
                highlight_idx=self.selected_capture_idx,
                highlight_track=self.preferred_track_id,
            )
        self.status.config(
            text=f"过滤起点已设为 {self.capture_rows[self.filter_start_idx]['capture']['gantry_key']}"
        )

    def reset_filter_start(self) -> None:
        self.filter_start_idx = None
        self._update_filter_start_label()
        self._fill_captures()
        if self.selected_capture_idx is not None:
            self._refresh_cumulative(self.selected_capture_idx)
            tracks = self._sorted_tracks(
                self.capture_rows[self.selected_capture_idx]["tracks"]
            )
            self.capture_rows[self.selected_capture_idx]["tracks"] = tracks
            self._fill_tracks(tracks)
            self._auto_select_preferred_track(tracks)
            self._plot_plate(
                highlight_idx=self.selected_capture_idx,
                highlight_track=self.preferred_track_id,
            )
        self.status.config(text="过滤起点已重置为行驶首卡口")

    def _refresh_cumulative(self, selected_idx: int) -> None:
        """按抓拍时间行驶顺序，从过滤起点累积到当前卡口的交集."""
        info = cumulative_intersection_up_to(
            self.capture_rows,
            selected_idx,
            start_idx=self.filter_start_idx,
        )
        self.cumulative_info = info
        start_i = info.get("start_idx")
        end_i = info.get("end_idx")
        start_gk = (
            self.capture_rows[start_i]["capture"]["gantry_key"]
            if start_i is not None
            else "?"
        )
        end_gk = (
            self.capture_rows[end_i]["capture"]["gantry_key"]
            if end_i is not None
            else "?"
        )
        n_seg = len(info.get("ordered_indices") or [])
        inter = info.get("intersection") or []
        best = info.get("best_track")
        if best:
            self.preferred_track_id = best

        # 先计算运动学一致性, 再构建标题 (避免读取旧的 _kinematic_info)
        self._kinematic_info = []
        if len(inter) >= 2 and self.con and self.capture_rows:
            direction = int(self.capture_rows[0]["capture"]["direction"])
            track_chain = [(tid, direction) for tid in inter]
            self._kinematic_info = chain_kinematic_consistency(
                self.con, track_chain
            )

        kin_text = ""
        if self._kinematic_info:
            n_ok = sum(1 for k in self._kinematic_info if k.get("consistent"))
            n_total = len(self._kinematic_info)
            kin_text = f"  {'✓衔接全正常' if n_ok == n_total else '⚠衔接 ' + str(n_ok) + '/' + str(n_total) + ' 正常'}"
        self.chain_var.set(
            f"过滤段 {start_gk}→{end_gk}（{n_seg}卡口）：{info.get('chain_text', '—')}{kin_text}"
        )

        self._fill_inter_tracks(selected_idx, inter)

    def _fill_inter_tracks(self, selected_idx: int | None = None, inter: list[str] | None = None) -> None:
        self.inter_tree.delete(*self.inter_tree.get_children())
        self._cum_track_rows = []
        if inter is None:
            inter = list(self.cumulative_info.get("intersection") or [])
        scores = self.cumulative_info.get("scores") or {}
        best = self.cumulative_info.get("best_track")
        cur_map: dict[str, dict] = {}
        if selected_idx is not None and 0 <= selected_idx < len(self.capture_rows):
            cur_map = {
                str(t["track_id"]): t for t in self.capture_rows[selected_idx]["tracks"]
            }
        for i, tid in enumerate(inter):
            t = cur_map.get(tid)
            mark = "★" if tid == best else ""
            sc = scores.get(tid)
            if t is not None and t.get("best_dt_ms") is not None:
                dlane = t.get("lane_delta")
                dt_s = f"{t['best_dt_ms']/1000:.2f}"
                dm = f"{t['best_dm_m']:.1f}"
                dl = "-" if dlane is None else str(dlane)
            else:
                dt_s, dm, dl = "-", "-", "-"
            # 运动学一致性：当前轨迹→下一条的衔接分；末条为 "-"
            if i < len(self._kinematic_info):
                ki = self._kinematic_info[i]
                k_score = ki.get("score")
                k_consistent = ki.get("consistent", False)
                if k_score is not None and k_score < float("inf"):
                    k_text = f"{'✓' if k_consistent else '⚠'} {k_score:.0f}"
                else:
                    k_text = "-"
            else:
                k_text = "-"
            self.inter_tree.insert(
                "",
                tk.END,
                iid=str(i),
                values=(
                    f"{mark}{tid}",
                    f"{sc:.1f}" if sc is not None else "-",
                    dt_s,
                    dm,
                    dl,
                    k_text,
                ),
            )
            self._cum_track_rows.append({"track_id": tid, "feat": t})
        if inter and best:
            # 预选综合Δ最小
            try:
                idx = inter.index(best)
                self.inter_tree.selection_set(str(idx))
                self.inter_tree.see(str(idx))
            except ValueError:
                pass

    def _focus_next_unlabeled_capture(self) -> None:
        if not self.capture_rows:
            return
        target_idx = None
        for i, row in enumerate(self.capture_rows):
            uid = row["capture"]["gantry_uid"]
            if uid not in self._labeled_uids and row["tracks"]:
                target_idx = i
                break
        if target_idx is None:
            target_idx = 0
        # 只改选中，由 on_capture_select 统一刷新（避免重复算/画）
        self.cap_tree.selection_set(str(target_idx))
        self.cap_tree.see(str(target_idx))
        if not self.cap_tree.selection():
            # 空列表时不会触发事件
            self.selected_capture_idx = target_idx
            self._refresh_cumulative(target_idx)
            tracks = self._sorted_tracks(self.capture_rows[target_idx]["tracks"])
            self.capture_rows[target_idx]["tracks"] = tracks
            self._fill_tracks(tracks)
            self._auto_select_preferred_track(tracks)
            self._plot_plate(
                highlight_idx=target_idx,
                highlight_track=self.preferred_track_id,
            )

    def _sorted_tracks(self, tracks: list[dict]) -> list[dict]:
        """累积交集 / 推荐轨迹置顶."""
        pref = self.preferred_track_id
        cum = set(self.cumulative_info.get("intersection") or [])
        hard = set(self.intersection_info.get("intersection") or [])
        soft_rank = {
            tid: i for i, (tid, *_rest) in enumerate(self.intersection_info.get("soft_tracks") or [])
        }

        def key(t: dict):
            tid = str(t["track_id"])
            dt = t.get("best_dt_ms")
            dm = t.get("best_dm_m")
            return (
                0 if tid == pref else 1,
                0 if tid in cum else 1,
                0 if tid in hard else 1,
                soft_rank.get(tid, 999),
                0 if t.get("compute_delta", True) and dt is not None else 1,
                dt if dt is not None else 1e18,
                dm if dm is not None else 1e18,
            )

        return sorted(tracks, key=key)

    def _auto_select_preferred_track(self, tracks: list[dict]) -> None:
        self.selected_track = None
        if not tracks:
            return
        pref = self.preferred_track_id
        idx = 0
        if pref:
            for i, t in enumerate(tracks):
                if str(t["track_id"]) == pref:
                    idx = i
                    break
        self.track_tree.selection_set(str(idx))
        self.track_tree.see(str(idx))
        self.selected_track = tracks[idx]

    def _fill_captures(self) -> None:
        # 重建行时必须解绑选中事件，否则 selection_set 会异步重入 → 死循环卡死
        self.cap_tree.unbind("<<TreeviewSelect>>")
        try:
            self.cap_tree.delete(*self.cap_tree.get_children())
            ordered = travel_order_indices(self.capture_rows) if self.capture_rows else []
            start_i = (
                self.filter_start_idx
                if self.filter_start_idx is not None
                else (ordered[0] if ordered else None)
            )
            seg = set(self.cumulative_info.get("ordered_indices") or [])
            for i, row in enumerate(self.capture_rows):
                cap = row["capture"]
                tracks = row["tracks"]
                labeled = "√" if cap["gantry_uid"] in self._labeled_uids else ""
                mark = ""
                if start_i is not None and i == start_i:
                    mark = "▶"
                elif i in seg:
                    mark = "·"
                self.cap_tree.insert(
                    "",
                    tk.END,
                    iid=str(i),
                    values=(
                        f"{labeled}{mark}{cap['gantry_key']}",
                        cap["direction"],
                        fmt_ms(cap["upload_time_ms"]),
                        f"{cap['gantry_mileage']:.0f}",
                        len(tracks),
                    ),
                )
            if self.selected_capture_idx is not None and 0 <= self.selected_capture_idx < len(
                self.capture_rows
            ):
                iid = str(self.selected_capture_idx)
                self.cap_tree.selection_set(iid)
                self.cap_tree.see(iid)
        finally:
            self.cap_tree.bind("<<TreeviewSelect>>", self.on_capture_select)

    def on_capture_select(self, _evt=None) -> None:
        sel = self.cap_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        self.selected_capture_idx = idx
        self._refresh_cumulative(idx)
        # 就地更新 ▶/· 标记，避免整表重建触发选中死循环
        self._update_capture_row_marks()
        tracks = self._sorted_tracks(self.capture_rows[idx]["tracks"])
        self.capture_rows[idx]["tracks"] = tracks
        self._fill_tracks(tracks)
        self._auto_select_preferred_track(tracks)
        self._plot_plate(
            highlight_idx=idx,
            highlight_track=self.preferred_track_id
            or (self.selected_track["track_id"] if self.selected_track else None),
        )

    def _update_capture_row_marks(self) -> None:
        """就地更新卡口名前缀标记，不触发选中事件."""
        if not self.capture_rows:
            return
        ordered = travel_order_indices(self.capture_rows)
        start_i = (
            self.filter_start_idx
            if self.filter_start_idx is not None
            else (ordered[0] if ordered else None)
        )
        seg = set(self.cumulative_info.get("ordered_indices") or [])
        for i, row in enumerate(self.capture_rows):
            iid = str(i)
            if not self.cap_tree.exists(iid):
                continue
            cap = row["capture"]
            labeled = "√" if cap["gantry_uid"] in self._labeled_uids else ""
            mark = ""
            if start_i is not None and i == start_i:
                mark = "▶"
            elif i in seg:
                mark = "·"
            vals = list(self.cap_tree.item(iid, "values"))
            if vals:
                vals[0] = f"{labeled}{mark}{cap['gantry_key']}"
                self.cap_tree.item(iid, values=vals)

    def _fill_tracks(self, tracks: list[dict]) -> None:
        self.track_tree.delete(*self.track_tree.get_children())
        src_map = {
            "observed": "观测",
            "back_interp": "回插",
            "not_entered": "没进穿越段",
            "crossing_avg": "观测(旧均值)",
            "before_nearest_snap": "段前近点(旧)",
            "window_inside": "段内(旧)",
            "window_before": "段前(旧)",
            "window_after": "段后(旧)",
            "window_straddle": "跨段(旧)",
            "forward_interp": "前插(旧)",
        }
        cum = set(self.cumulative_info.get("intersection") or [])
        hard = set(self.intersection_info.get("intersection") or [])
        pref = self.preferred_track_id
        for i, t in enumerate(tracks):
            src = src_map.get(t.get("feature_source", ""), t.get("feature_source", "-"))
            dlane = t.get("lane_delta")
            tid = str(t["track_id"])
            mark = ""
            if tid == pref:
                mark = "★"
            elif tid in cum:
                mark = "◆"
            elif tid in hard:
                mark = "◇"
            if t.get("best_dt_ms") is None:
                dt_s, dm_s, dl_s = "-", "-", "-"
            else:
                dt_s = f"{t['best_dt_ms']/1000:.2f}"
                dm_s = f"{t['best_dm_m']:.1f}"
                dl_s = "-" if dlane is None else str(dlane)
            self.track_tree.insert(
                "",
                tk.END,
                iid=str(i),
                values=(
                    f"{mark}{tid}",
                    src,
                    t["point_count"],
                    dt_s,
                    dm_s,
                    dl_s,
                ),
            )

    def _copy_text_to_clipboard(self, text: str, *, tip: str | None = None) -> None:
        text = str(text or "").strip()
        if not text:
            self.status.config(text="无可复制内容")
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update_idletasks()
        self.status.config(text=tip or f"已复制：{text}")

    def on_track_tree_double_click(self, _evt=None) -> None:
        sel = self.track_tree.selection()
        if not sel or self.selected_capture_idx is None:
            return
        tracks = self.capture_rows[self.selected_capture_idx]["tracks"]
        idx = int(sel[0])
        if idx < 0 or idx >= len(tracks):
            return
        tid = str(tracks[idx]["track_id"])
        self._copy_text_to_clipboard(tid, tip=f"已复制轨迹ID：{tid}")

    def on_inter_tree_double_click(self, _evt=None) -> None:
        sel = self.inter_tree.selection()
        if not sel or not self._cum_track_rows:
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self._cum_track_rows):
            return
        tid = str(self._cum_track_rows[idx]["track_id"])
        # 若含运动学衔接信息，复制详情
        if idx < len(self._kinematic_info):
            ki = self._kinematic_info[idx]
            detail = (
                f"track: {tid}\n"
                f"→ {ki['to_track']}\n"
                f"score: {ki['score']}\n"
                f"time_gap: {ki['time_gap_s']}s\n"
                f"mileage_gap: {ki['mileage_gap_m']}m\n"
                f"speed_diff: {ki['speed_diff']}km/h\n"
                f"lane_diff: {ki['lane_diff']}\n"
                f"consistent: {ki['consistent']}"
            )
            self._copy_text_to_clipboard(detail, tip=f"已复制 {tid} 衔接详情")
        else:
            self._copy_text_to_clipboard(tid, tip=f"已复制交集轨迹ID：{tid}")

    def on_track_select(self, _evt=None) -> None:
        sel = self.track_tree.selection()
        if not sel or self.selected_capture_idx is None:
            self.selected_track = None
            return
        tracks = self.capture_rows[self.selected_capture_idx]["tracks"]
        self.selected_track = tracks[int(sel[0])]
        # 用户手动改选时，更新推荐（仅影响高亮）
        self.preferred_track_id = str(self.selected_track["track_id"])
        self._plot_plate(
            highlight_idx=self.selected_capture_idx,
            highlight_track=self.preferred_track_id,
        )

    def on_inter_track_select(self, _evt=None) -> None:
        sel = self.inter_tree.selection()
        if not sel or not self._cum_track_rows:
            return
        idx = int(sel[0])
        row = self._cum_track_rows[idx]
        tid = str(row["track_id"])
        self.preferred_track_id = tid

        # 若该轨迹有运动学衔接信息，显示在状态栏
        if idx < len(self._kinematic_info):
            ki = self._kinematic_info[idx]
            if ki.get("score", float("inf")) < float("inf"):
                self.status.config(
                    text=(
                        f"{tid} → {ki['to_track']}: "
                        f"衔接分={ki['score']} "
                        f"Δ里程={ki['mileage_gap_m']}m "
                        f"Δ速度={ki['speed_diff']}km/h "
                        f"时间间隔={ki['time_gap_s']}s "
                        f"Δ车道={ki['lane_diff']} "
                        f"{'✓正常' if ki.get('consistent') else '⚠异常'}"
                    )
                )
        # 若当前卡口候选含该轨迹，同步选中
        if self.selected_capture_idx is not None:
            tracks = self.capture_rows[self.selected_capture_idx]["tracks"]
            for i, t in enumerate(tracks):
                if str(t["track_id"]) == tid:
                    self.track_tree.selection_set(str(i))
                    self.track_tree.see(str(i))
                    self.selected_track = t
                    break
            else:
                # 不在当前卡口候选时，仍用 feat（若有）或占位
                if row.get("feat") is not None:
                    self.selected_track = row["feat"]
        self._plot_plate(
            highlight_idx=self.selected_capture_idx,
            highlight_track=tid,
        )

    def _get_track_points(self, track_id: str, direction: int) -> list[dict]:
        key = (track_id, direction)
        if key not in self._track_cache:
            assert self.con is not None
            self._track_cache[key] = query_track_points(
                self.con, track_id, direction=direction
            )
        return self._track_cache[key]

    def _plot_plate(self, highlight_idx: int | None = None, highlight_track: str | None = None) -> None:
        self.ax.clear()
        if not self.capture_rows:
            self.canvas.draw_idle()
            return

        highlight_track = highlight_track or self.preferred_track_id

        for i, row in enumerate(self.capture_rows):
            cap = row["capture"]
            color = "#d62728" if i == highlight_idx else "#ff7f0e"
            size = 70 if i == highlight_idx else 40
            self.ax.scatter(
                [cap["upload_time_ms"]],
                [cap["gantry_mileage"]],
                c=color,
                s=size,
                zorder=5,
                marker="s",
            )
            tag = "√" if cap["gantry_uid"] in self._labeled_uids else ""
            self.ax.annotate(
                f"{tag}{cap['gantry_key']}\n{cap['plate_number']}",
                (cap["upload_time_ms"], cap["gantry_mileage"]),
                textcoords="offset points",
                xytext=(6, 6),
                fontsize=7,
                color=color,
            )

        # 优先画交集/推荐轨迹整段（跨卡口）
        drawn: set[str] = set()
        if highlight_track and self.capture_rows:
            direction = int(self.capture_rows[0]["capture"]["direction"])
            pts = self._get_track_points(highlight_track, direction)
            if pts:
                xs = [p["time_ms"] for p in pts]
                ys = [p["mileage"] for p in pts]
                self.ax.plot(xs, ys, "-", lw=2.2, alpha=0.9, color="#2ca02c", label=f"交集 {highlight_track}")
                drawn.add(highlight_track)

        idxs = [highlight_idx] if highlight_idx is not None else list(range(len(self.capture_rows)))
        for i in idxs:
            if i is None:
                continue
            row = self.capture_rows[i]
            direction = int(row["capture"]["direction"])
            for t in row["tracks"][:5]:
                tid = t["track_id"]
                if tid in drawn:
                    continue
                pts = self._get_track_points(tid, direction)
                if not pts:
                    continue
                t_lo, t_hi = row["t_lo"] - 30_000, row["t_hi"] + 30_000
                xs = [p["time_ms"] for p in pts if t_lo <= p["time_ms"] <= t_hi]
                ys = [p["mileage"] for p in pts if t_lo <= p["time_ms"] <= t_hi]
                if len(xs) < 2:
                    xs = [p["time_ms"] for p in pts]
                    ys = [p["mileage"] for p in pts]
                self.ax.plot(xs, ys, "-", lw=1.0, alpha=0.35)
                drawn.add(tid)

        plate = self.current_plate or ""
        self.ax.set_title(f"车牌 {plate} · 绿线=交集推荐轨迹 · 方块=卡口抓拍")
        self.ax.set_xlabel("time_ms")
        self.ax.set_ylabel("mileage (m)")
        self.ax.grid(True, alpha=0.3)
        if highlight_track:
            self.ax.legend(loc="best", fontsize=8)
        self.fig.tight_layout()
        self.canvas.draw_idle()

    # ── 标注 ──
    def confirm_label(self) -> None:
        if not self.con or self.selected_capture_idx is None or not self.selected_track:
            messagebox.showinfo("提示", "请先选择：车牌 → 卡口抓拍 → 候选轨迹")
            return
        row = self.capture_rows[self.selected_capture_idx]
        cap = row["capture"]
        tr = self.selected_track
        try:
            add_label(
                self.con,
                dataset_id=self.dataset_id,
                track_id=str(tr["track_id"]),
                direction=int(cap["direction"]),
                gantry_uid=cap["gantry_uid"],
                gantry_key=cap["gantry_key"],
                plate_number=cap["plate_number"],
                upload_time_ms=int(cap["upload_time_ms"]),
            )
            save_ui_state(self.con, self.dataset_id, self.current_plate)
            self._labeled_uids.add(cap["gantry_uid"])
            self._label_counts[cap["plate_number"]] = len(self._labeled_uids)
            self.refresh_labels()
            self._filter_plates()
            self._fill_captures()
            self.status.config(
                text=f"已标注 {cap['plate_number']} @ {cap['gantry_key']} ↔ {tr['track_id']}"
            )
            self._focus_next_unlabeled_capture()
        except Exception as e:
            messagebox.showerror("标注失败", str(e))

    def confirm_intersection_all(self) -> None:
        """仅标注当前过滤段（起点→当前）内、含最优交集轨迹的未标卡口."""
        if not self.con or not self.current_plate:
            messagebox.showinfo("提示", "请先选择车牌")
            return
        if self.selected_capture_idx is None:
            messagebox.showinfo("提示", "请先选中过滤段终点卡口（中间列表）")
            return
        info = cumulative_intersection_up_to(
            self.capture_rows,
            self.selected_capture_idx,
            start_idx=self.filter_start_idx,
        )
        self.cumulative_info = info
        pool: list[str] = list(info.get("intersection") or [])
        seg_rows = info.get("segment_rows") or [
            self.capture_rows[i] for i in (info.get("ordered_indices") or [])
        ]
        # 若用户在交集列表手动选了轨迹，优先用之
        tid = self.preferred_track_id
        if tid and tid not in pool:
            tid = None
        if not tid:
            tid = pick_best_track_by_delta(seg_rows, pool) if pool else None
        if not tid:
            messagebox.showinfo("提示", "当前过滤段没有交集轨迹，可换起点/终点或单卡口确认")
            return
        self.preferred_track_id = tid
        seg_indices = list(info.get("ordered_indices") or [])
        n = 0
        for i in seg_indices:
            row = self.capture_rows[i]
            cap = row["capture"]
            if cap["gantry_uid"] in self._labeled_uids:
                continue
            hit = next((t for t in row["tracks"] if str(t["track_id"]) == tid), None)
            if not hit:
                continue
            add_label(
                self.con,
                dataset_id=self.dataset_id,
                track_id=tid,
                direction=int(cap["direction"]),
                gantry_uid=cap["gantry_uid"],
                gantry_key=cap["gantry_key"],
                plate_number=cap["plate_number"],
                upload_time_ms=int(cap["upload_time_ms"]),
                note="segment_intersection_auto",
            )
            self._labeled_uids.add(cap["gantry_uid"])
            n += 1
        save_ui_state(self.con, self.dataset_id, self.current_plate)
        self._label_counts[self.current_plate] = len(self._labeled_uids)
        self.refresh_labels()
        self._filter_plates()
        self._fill_captures()
        self._plot_plate(highlight_track=tid)
        sc, hit_n = track_combined_delta_score(seg_rows, tid)
        start_gk = (
            self.capture_rows[info["start_idx"]]["capture"]["gantry_key"]
            if info.get("start_idx") is not None
            else "?"
        )
        end_gk = (
            self.capture_rows[info["end_idx"]]["capture"]["gantry_key"]
            if info.get("end_idx") is not None
            else "?"
        )
        self.status.config(
            text=(
                f"过滤段 {start_gk}→{end_gk} 用 {tid} "
                f"（综合Δ={sc:.1f}·段内命中{hit_n}）新标注 {n} 个"
            )
        )
        if n == 0:
            messagebox.showinfo(
                "一键标注",
                "当前过滤段内没有可标的未标卡口（可能已标完，或不含该轨迹）",
            )

    def refresh_labels(self) -> None:
        """只显示当前车牌的标注；未选车牌时清空."""
        self.label_tree.delete(*self.label_tree.get_children())
        if not self.con or not self.current_plate:
            return
        for row in list_labels(
            self.con, self.dataset_id, plate_number=self.current_plate
        ):
            self.label_tree.insert(
                "",
                tk.END,
                iid=str(row["label_id"]),
                values=(
                    row["label_id"],
                    row["plate_number"],
                    row["gantry_key"],
                    row["track_id"],
                    fmt_ms(row["upload_time_ms"]),
                ),
            )

    def select_all_labels(self) -> None:
        items = self.label_tree.get_children()
        if not items:
            return
        self.label_tree.selection_set(items)
        self.label_tree.focus(items[0])
        self.status.config(text=f"已全选当前车牌 {len(items)} 条标注")

    def _on_label_ctrl_a(self, _evt=None):
        self.select_all_labels()
        return "break"

    def remove_label(self) -> None:
        """删除当前选中的标注（支持多选），直接删除不再二次确认."""
        sel = self.label_tree.selection()
        if not sel or not self.con:
            self.status.config(text="请先在「已标注」列表中选中要删除的记录")
            return
        ids = [int(x) for x in sel]
        rows = self.con.execute(
            f"SELECT gantry_uid, plate_number FROM labels WHERE label_id IN ({','.join('?'*len(ids))})",
            ids,
        ).fetchall()
        n = delete_labels(self.con, ids)
        for r in rows:
            self._labeled_uids.discard(str(r["gantry_uid"]))
        self._label_counts = plate_label_counts(self.con, self.dataset_id)
        self._filter_plates()
        if self.current_plate:
            self._labeled_uids = labeled_gantry_uids_for_plate(
                self.con, self.dataset_id, self.current_plate
            )
            self._fill_captures()
            self._plot_plate(highlight_track=self.preferred_track_id)
        self.refresh_labels()
        self.status.config(text=f"已删除 {n} 条标注")

    def clear_all_labels(self) -> None:
        """清空当前车牌在列表中显示的全部标注."""
        if not self.con or not self.current_plate:
            messagebox.showinfo("提示", "请先选择车牌")
            return
        items = self.label_tree.get_children()
        if not items:
            return
        if not messagebox.askyesno(
            "清空当前车牌标注",
            f"确认删除车牌 {self.current_plate} 的全部 {len(items)} 条标注？",
        ):
            return
        self.label_tree.selection_set(items)
        self.remove_label()

    def on_close(self) -> None:
        try:
            if self.con and self.current_plate:
                save_ui_state(self.con, self.dataset_id, self.current_plate)
        finally:
            self.destroy()

    def destroy(self) -> None:
        if self.con:
            try:
                self.con.close()
            except Exception:
                pass
            self.con = None
        super().destroy()


def main() -> None:
    app = LabelApp()
    app.mainloop()


if __name__ == "__main__":
    main()
