"""桌面視窗介面（Tkinter，Python 內建，不需額外安裝）。

四個步驟：選擇資料夾 → 檢查分類 → 預覽整理結果 → 完成。
整理只會「複製」檔案，原檔完全不動；處理原檔（移到資源回收筒）是完成之後另外的、可選的動作。
"""

from __future__ import annotations

import gc
import os
import queue
import shutil
import sys
import threading
import time
import traceback
import tkinter as tk
from collections import Counter, OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

import numpy as np
from PIL import Image, ImageTk

from . import APP_NAME, __version__, netpolicy
from .analysis import (
    CONFIRMED, ERROR, PENDING, SKIPPED, Item, analyze, learn_from_decisions, planned_category, rescore,
    suggest_categories,
)
from .classifier import covered_tags
from .config import (
    LOG_DIR,
    WORK_DIR,
    RENAME_MODES,
    Category,
    acquire_app_lock,
    load_categories,
    load_settings,
    save_categories,
    save_settings,
)
from .dialogs import (
    CategoryDialog,
    ImageViewer,
    RecordsDialog,
    SettingsDialog,
    confirm_with_list,
    open_in_file_manager,
    reveal_in_file_manager,
    show_problem,
)
from .media import FolderStats, file_date, folder_stats, load_preview, media_kind, open_thumbnail, scan_folder
from .organizer import (
    PlannedOp,
    classify_rows,
    execute,
    folder_key,
    free_space_problem,
    log_roots,
    display_path,
    plan_operations,
    remove_originals,
    set_aside_log,
    snapshot_log,
    undo,
)
from .prompts import builtin_prompts
from .theme import setup_theme
from .grid import Cell
from .views import (
    DEFAULT_LOW_MODE,
    SKIP,
    DonePage,
    FolderPage,
    PlanPage,
    ReviewPage,
    StatusBar,
    StepHeader,
)

DEFAULT_OUTPUT_NAME = "已分類"
HELP_FILE = Path(__file__).resolve().parent.parent / "使用說明與免責聲明_Usage-and-Disclaimer.txt"
GC_INTERVAL_MS = 5000
NARROW_WIDTH = 1100  # 100% 縮放下，視窗比這個窄就收起右邊的預覽
SHORT_HEIGHT = 640  # 比這個矮就收起提示文字，把高度留給縮圖格
WIDE_PLAN_WIDTH = 1200  # 「預覽整理結果」夠寬時分成左右兩欄
THUMB_SIZES = {"small": 104, "medium": 148, "large": 208}  # 縮圖格的縮圖邊長（100% 縮放）
MAX_THUMBS = 900  # 記憶體裡最多留幾張縮圖（只畫看得到的，夠用了）
RANK_MARKS = ("①", "②", "③", "④", "⑤")  # 候選分類只顯示名次：分數是相對值，寫成百分比會被當成正確率
UNSORTED_NAME = "未分類"  # AI 沒把握的檔案可以選擇放到這個資料夾
BUCKET_ALL, BUCKET_LOW, BUCKET_SKIPPED, BUCKET_ERROR, BUCKET_CATEGORY = "all", "low", "skipped", "error", "cat:"
MAX_PLAN_ROWS = 300
KIND_TEXT = {"image": "圖片", "video": "影片"}
NO_RUN_ID = {"preview", "folder", "model", "viewer", "model_downloaded", "model_repaired"}  # 這幾種訊息不屬於某一輪工作
KEY_IGNORE = {"Entry", "TEntry", "TCombobox", "Text", "Spinbox", "TSpinbox"}
RETURN_IGNORE = KEY_IGNORE | {"TButton", "TCheckbutton", "TRadiobutton"}  # Enter／空白鍵在按鈕上是「按下那個按鈕」


def _work_area() -> tuple[int, int, int, int] | None:
    """Windows 的工作區域（螢幕扣掉工作列）：(left, top, right, bottom)。其他系統回傳 None。"""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        rect = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
            return rect.left, rect.top, rect.right, rect.bottom
    except Exception:  # noqa: BLE001 - 只是盡量算準，失敗就用整個螢幕
        pass
    return None


@dataclass
class Plan:
    """步驟 3 顯示的、也是「開始複製」實際執行的整理計畫。"""

    ops: list[PlannedOp]
    source: Path
    output: Path
    total_bytes: int = 0
    problem: str | None = None
    pending_count: int = 0
    manual_count: int = 0    # 要複製的檔案裡，你指定分類的
    unsorted_count: int = 0  # 要複製的檔案裡，AI 沒把握而放到「未分類」的

    def existing_count(self) -> int:
        """以前已經整理過、目的資料夾裡已經有複本的檔案數（執行時逐位元組確認後不再複製）。"""
        return sum(op.existing is not None for op in self.ops)


@dataclass
class RunInfo:
    """一次整理（含重試）的累計結果，給「完成」頁顯示。"""

    ops: list[PlannedOp]
    source: Path
    output: Path
    done: int = 0
    already: int = 0  # 目的資料夾裡已經有相同的複本，沒有再複製的
    done_sources: set = field(default_factory=set)
    taken: set = field(default_factory=set)  # 這次整理建立的、或已經算給某個原檔的複本：重試時不能再算給別的原檔
    earlier: list = field(default_factory=list)  # 中途改過輸出資料夾：之前那幾份的說明
    failures: dict = field(default_factory=dict)  # 原檔路徑 → (Path, 說明)
    warnings: list = field(default_factory=list)
    log_path: Path | None = None
    stopped: bool = False
    aborted: bool = False

    def remaining_ops(self) -> list[PlannedOp]:
        return [op for op in self.ops if str(op.src) not in self.done_sources]


ERROR_LOG_LIMIT = 2 * 1024 * 1024  # error.log 超過這個大小就換一份新的
DOUBLE_CLICK_GUARD = 0.7  # 秒。「開始」按下後這段時間內，同一顆按鈕的第二下不算（習慣連點兩下的人不會變成「開始又馬上停止」）


def _same_folder(a: str | Path, b: str | Path) -> bool:
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except (OSError, ValueError):
        return False


def _fmt_size(n: float) -> str:
    if n >= 1024**3:
        return f"約 {n / 1024**3:.1f} GB"
    if n < 1024**2:
        return "不到 1 MB"
    return f"約 {n / 1024**2:.0f} MB"


def score_note(suggestions: list[tuple[str, float]], category_count: int) -> str:
    """候選分類下面那一行小字：說明名次的意思，並用文字（不是百分比）講前幾名差多少。

    分數是 softmax 的相對值：只在「目前這幾個分類」之間比較，不代表正確率。數字仍然列出來供參考（滿分 100），
    但明講它是相對分數。分類少於 3 個時，是跟「其他東西」一起比（見 classifier.score）。
    """
    if not suggestions:
        return ""
    top = suggestions[0][1]
    second = suggestions[1][1] if len(suggestions) > 1 else 0.0
    if category_count < 3:
        lead = "比起「其他東西」明顯更像這個分類" if top >= 0.8 else "跟「其他東西」差不多像，不一定屬於這個分類"
    elif top >= 0.8:
        lead = "第一名明顯領先"
    elif top - second < 0.2:
        lead = "前兩名很接近"
    else:
        lead = "第一名領先不多"
    numbers = "／".join(f"{round(prob * 100)}" for _, prob in suggestions)
    return f"名次＝在目前的分類裡相對最像誰，不代表正確率。{lead}（相對分數 {numbers}，滿分 100）。"


def format_remaining(seconds: float) -> str:
    if seconds < 60:
        return "剩不到 1 分鐘"
    if seconds < 3600:
        return f"大約還要 {round(seconds / 60)} 分鐘"
    return f"大約還要 {seconds / 3600:.1f} 小時"


def _default_classifier_factory(preset: str):
    from .classifier import Classifier

    return Classifier(preset)


def _default_model_status(choice: str):
    from .classifier import model_status

    return model_status(choice)


def _default_model_download(preset: str, on_progress=None):
    """使用者按下「下載」之後才會被呼叫（見 App._ask_model_download）。"""
    from . import netpolicy

    return netpolicy.download_preset(preset, on_progress=on_progress)


def _default_model_repair(choice: str):
    """使用者在「設定」按下「檢查並修復 AI 模型…」並確認之後才會被呼叫。"""
    from .classifier import repair_model

    return repair_model(choice)


class App:
    def __init__(self, root: tk.Tk, classifier_factory=_default_classifier_factory, model_status_func=None,
                 model_download_func=None, model_repair_func=None, work_store=None):
        self.root = root
        self.classifier_factory = classifier_factory
        self.model_status_func = model_status_func or _default_model_status
        self.model_download_func = model_download_func or _default_model_download
        self.model_repair_func = model_repair_func or _default_model_repair
        self.model_task_running = False  # 正在下載或修復模型（使用者要求的）
        self._startup_notices: list[str] = []  # 啟動時要告訴使用者一次的事（設定檔壞掉、資料庫打不開⋯）
        # 工作資料庫：辨識結果與你的修改都存在磁碟上，程式關掉、當掉後可以接續（見 workdb）
        self.store = work_store if work_store is not None else self._open_store()
        self.settings = load_settings()
        self.categories = load_categories()
        self.items: list[Item] = []
        self.classifier = None
        self.classifier_key = None
        self.queue: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.copy_stop = threading.Event()
        self.needs_rescore = False
        self.organizing = False  # 複製、移除複本、移除原檔進行中
        self._analysis_active = False  # 辨識中（包含背景已結束但訊息還沒處理完的時間）
        self._run_id = 0  # 每次背景工作的編號，用來丟掉上一輪殘留的訊息
        self._pos: dict[str, int] = {}
        self._counts_job = self._search_job = self._folder_job = self._plan_job = self._render_job = None
        self._layout_job = None
        self._folder_token = 0
        self._error_dialog_open = False
        self.step = 1
        self.current: int | None = None
        self.preview_cache: OrderedDict[int, Image.Image] = OrderedDict()
        self._preview_loading: set[int] = set()
        self.preview_photo = None
        self.thumbs: OrderedDict[int, ImageTk.PhotoImage] = OrderedDict()
        self._syncing_bucket = False
        self.history: list[list[tuple[int, str, str | None]]] = []
        self.run_info: RunInfo | None = None
        self.plan: Plan | None = None
        self.stats: FolderStats | None = None
        self.stats_error = ""
        self.model_note = None
        self.records_win = None
        self.session_source: Path | None = None
        self._viewers: dict[int, ImageViewer] = {}
        self._viewer_seq = 0
        self._auto_switch = False
        self._last_default_output = ""
        self._progress = (0, 0)
        self._candidate_names: list[str] = []
        self._unsaved_job = None

        self.theme = setup_theme(root)
        self.px = self.theme.px
        root.title(f"{APP_NAME} v{__version__}")
        self._init_geometry()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.report_callback_exception = self.on_tk_error

        self.status_var = tk.StringVar()
        self.folder_var = tk.StringVar(value=self.settings.get("last_folder", ""))
        self.subfolders_var = tk.BooleanVar(value=self.settings.get("include_subfolders", True))
        self.output_var = tk.StringVar(value=self.settings.get("output_dir", ""))
        self.rename_mode_var = tk.StringVar(value=self.settings["rename_mode"])
        self.pattern_var = tk.StringVar(value=self.settings["rename_pattern"])
        self.low_mode_var = tk.StringVar(value=DEFAULT_LOW_MODE)
        self.bucket_var = tk.StringVar(value=BUCKET_ALL)
        self.sort_by_confidence = True  # 分類裡的縮圖：AI 最沒把握的排最前面（分錯的通常在這裡）

        self._build_ui()
        self._bind_keys()
        self._folder_checked: tuple[str, bool] | None = None  # (欄位裡的文字, 那時候資料夾存不存在)
        self.folder_var.trace_add("write", self._on_folder_edit)
        self.subfolders_var.trace_add("write", self._on_folder_edit)
        self.output_var.trace_add("write", lambda *_: self.schedule_plan())
        self.pattern_var.trace_add("write", lambda *_: self.schedule_plan())
        self._sync_output_default()
        self.refresh_category_buttons()
        self._refresh_size_buttons()
        self.refresh_tree()
        self.show_detail(None)
        self.show_step(1)
        self.refresh_folder_stats()
        self._start_model_status()
        self.root.after(300, self.show_startup_notices)
        root.after(100, self._poll_queue)
        root.after(GC_INTERVAL_MS, self._collect_garbage)

    # ------------------------------------------------------------------ 介面建構
    def _init_geometry(self, screen: tuple[int, int] | None = None) -> None:
        """初始視窗大小：盡量大、但完整留在工作區域內（不會被工作列蓋住；測試可以指定假想的螢幕大小）。"""
        root, px = self.root, self.px
        if screen is None:
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            left, top, right, bottom = _work_area() or (0, 0, sw, sh)
        else:
            sw, sh = screen
            left, top, right, bottom = 0, 0, sw, sh
        aw, ah = right - left, bottom - top
        chrome = px(70)  # 標題列、視窗邊框與工作列的保險空間
        width, height = max(300, min(px(1500), aw - px(24))), max(300, min(px(960), ah - chrome))
        x, y = left + max(0, (aw - width) // 2), top + max(0, (ah - height - chrome) // 2)
        root.geometry(f"{width}x{height}+{x}+{y}")
        root.minsize(min(px(900), aw - 20), min(px(560), ah - 80))
        if screen is None and sys.platform == "win32":
            try:
                root.state("zoomed")  # 縮圖格需要空間，Windows 上直接最大化（使用者仍可還原）
            except tk.TclError:
                pass

    def _build_ui(self) -> None:
        self.header = StepHeader(self.root, self)
        self.header.pack(side="top", fill="x")
        self.status_bar = StatusBar(self.root, self)
        self.status_bar.pack(side="bottom", fill="x")
        self.progress = self.status_bar.progress
        self.content = ttk.Frame(self.root)
        self.content.pack(fill="both", expand=True)
        self.content.grid_rowconfigure(0, weight=1)
        self.content.grid_columnconfigure(0, weight=1)
        self.page1 = FolderPage(self.content, self)
        self.page2 = ReviewPage(self.content, self)
        self.page3 = PlanPage(self.content, self)
        self.page4 = DonePage(self.content, self)
        self.pages = {1: self.page1, 2: self.page2, 3: self.page3, 4: self.page4}
        for page in self.pages.values():
            page.grid(row=0, column=0, sticky="nsew")
        self.tree = self.page2.thumb_grid  # 縮圖格（介面跟 Treeview 相近：selection()／selection_set()／focus()）
        self.root.bind("<Configure>", self._on_root_configure)

    def handle_key(self, key: str, widget_class: str) -> bool:
        """鍵盤快速鍵（只在「檢查分類」步驟有效；在輸入欄位裡打字時不會觸發）。回傳有沒有處理這個按鍵。"""
        if self.step != 2:
            return False
        if widget_class in (RETURN_IGNORE if key in ("Return", "space") else KEY_IGNORE):
            return False
        if key == "Return":
            self.confirm_current()
        elif key.isdigit():
            self.pick_category(9 if key == "0" else int(key) - 1)
        elif key in ("s", "S"):
            self.skip_current()
        elif key == "ctrl-z":
            self.undo_last_confirm()
        elif key == "ctrl-a":
            self.tree.select_all()
        elif key == "space":
            self.open_viewer()
        else:
            return False
        return True

    def _bind_keys(self) -> None:
        def bind(sequence: str, key: str) -> None:
            self.root.bind(sequence, lambda e: "break" if self.handle_key(key, e.widget.winfo_class()) else None)

        bind("<Return>", "Return")
        bind("<space>", "space")
        for digit in "1234567890":
            bind(digit, digit)
        for letter in "sS":
            bind(letter, letter)
        bind("<Control-z>", "ctrl-z")
        bind("<Control-a>", "ctrl-a")

    def _on_root_configure(self, event) -> None:
        if event.widget is not self.root:
            return
        if self._layout_job:
            self.root.after_cancel(self._layout_job)
        self._layout_job = self.root.after(120, self._apply_layout)

    def _apply_layout(self) -> None:
        self._layout_job = None
        width, height = self.root.winfo_width(), self.root.winfo_height()
        self.page2.set_narrow(width < self.px(NARROW_WIDTH))
        self.page2.set_short(height < self.px(SHORT_HEIGHT))
        self.page3.set_wide(width >= self.px(WIDE_PLAN_WIDTH))
        self.schedule_preview_render()

    # ------------------------------------------------------------------ 步驟切換
    def analysis_running(self) -> bool:
        return self._analysis_active

    def confirmed_count(self) -> int:
        return sum(1 for item in self.items if item.status == CONFIRMED and item.chosen)

    def sortable_count(self) -> int:
        """會被整理的檔案數：AI 分好的（待確認但已辨識）加上你指定的。"""
        return sum(1 for item in self.items if self._category_of(item))

    def step_available(self, n: int) -> bool:
        if self.organizing:
            return False
        if n == 1:
            return True
        if n == 2:
            return bool(self.items)
        if n == 3:
            return self.sortable_count() > 0 and not self.analysis_running()
        return self.run_info is not None

    def show_step(self, n: int) -> bool:
        if not self.step_available(n):
            if n == 3 and self.analysis_running() and self.sortable_count():
                self.status_var.set("辨識完成後才能預覽整理結果；現在可以先在這裡檢查分類。")
            return False
        self.step = n
        self.pages[n].tkraise()
        if not self.analysis_running() and not self.organizing:
            self.status_var.set("")
        if n == 1:
            self._sync_output_default()
            self._update_page1()
        elif n == 2:
            self.refresh_tree()
            self._auto_select()
            self.tree.focus_set()
        elif n == 3:
            self._sync_output_default()
            self.refresh_plan()
        else:
            self.render_done()
        scroll = getattr(self.pages[n], "scroll", None)
        if scroll is not None and n != 2:
            scroll.scroll_to_top()
        self._refresh_nav()
        return True

    def _refresh_nav(self) -> None:
        available = {n for n in range(1, 5) if self.step_available(n)}
        self.header.update_steps(self.step, available)
        p = self.page2
        enable = self.sortable_count() > 0 and not self.analysis_running() and not self.organizing
        p.next_btn.state(["!disabled"] if enable else ["disabled"])

    def _set_busy(self, busy: bool) -> None:
        """複製或處理紀錄進行中：停用會動到檔案或清單的操作。"""
        state = ["disabled"] if busy else ["!disabled"]
        self.header.set_busy(busy)
        for widget in (self.page1.start_btn, self.page1.category_btn, self.page3.back_btn, *self.page3.low_radios,
                       self.page3.output_entry, self.page3.browse_btn,
                       self.page3.pattern_entry, *self.page3.radios, self.page4.again_btn, self.page4.back_btn,
                       self.page4.records_btn, self.page4.remove_btn, self.page4.open_btn):
            widget.state(state)
        self.page2.next_btn.state(state)
        self.page2.back_btn.state(state)
        if not busy:
            self._refresh_step_controls()
        self._refresh_nav()

    def _refresh_step_controls(self) -> None:
        if self.step == 1:
            self._update_page1()
        elif self.step == 3:
            self.refresh_plan()
        elif self.step == 4:
            self.render_done()

    # ------------------------------------------------------------------ 步驟 1：選擇資料夾
    def source_dir(self) -> Path:
        return Path(self.folder_var.get().strip()).absolute()

    def _base_dir(self) -> Path | None:
        """整理時「來源資料夾」的基準：已經辨識過就固定用辨識當時的資料夾，不受輸入欄後來的修改影響。"""
        if self.session_source is not None and (self.items or self.run_info is not None):
            return self.session_source
        return self.source_dir() if self.folder_var.get().strip() else None

    def _default_output(self) -> Path | None:
        base = self._base_dir()
        return base / DEFAULT_OUTPUT_NAME if base is not None else None

    def output_dir(self) -> Path:
        """輸出資料夾一律換成絕對路徑；只打資料夾名稱時放在來源資料夾裡（不會跑到程式資料夾）。"""
        custom = self.output_var.get().strip()
        base = self._base_dir() or self.source_dir()
        if not custom:
            return base / DEFAULT_OUTPUT_NAME
        path = Path(custom)
        return path if path.is_absolute() else (base / path).absolute()

    def _sync_output_default(self) -> None:
        default = self._default_output()
        text = str(default) if default is not None else ""
        current = self.output_var.get().strip()
        if not current or current == self._last_default_output:
            if current != text:
                self.output_var.set(text)
        self._last_default_output = text

    def choose_folder(self) -> None:
        folder = filedialog.askdirectory(initialdir=self.folder_var.get() or None, title="選擇要分類的資料夾")
        if folder:
            self.folder_var.set(os.path.normpath(folder))

    def choose_output(self) -> None:
        if self.organizing:  # 複製中改輸出位置不會生效（畫面卻會顯示新位置），所以不給改
            return
        folder = filedialog.askdirectory(initialdir=self.output_var.get() or self.folder_var.get() or None,
                                         title="選擇輸出資料夾")
        if folder:
            self.output_var.set(os.path.normpath(folder))

    def _on_folder_edit(self, *_args) -> None:
        self._sync_output_default()
        self.stats = None
        self.stats_error = ""
        self._folder_token += 1
        self._update_page1()
        if self._folder_job:
            self.root.after_cancel(self._folder_job)
        self._folder_job = self.root.after(350, self.refresh_folder_stats)

    def refresh_folder_stats(self) -> None:
        self._folder_job = None
        self._folder_token += 1
        self.stats, self.stats_error = None, ""
        text = self.folder_var.get().strip()
        folder = Path(text).absolute() if text else None
        exists = folder is not None and folder.is_dir()
        self._folder_checked = (text, exists)
        if exists:
            threading.Thread(target=self._stats_worker, daemon=True, args=(
                self._folder_token, folder, self.subfolders_var.get(), self.output_dir())).start()
        self._update_page1()

    def _stats_worker(self, token: int, folder: Path, recursive: bool, exclude: Path) -> None:
        try:
            stats, error = folder_stats(folder, recursive, exclude), ""
        except OSError as exc:
            stats, error = None, str(exc)
        if stats is not None and self.store is not None:
            try:
                stats.cached = self.store.count_cached(folder)  # 上次辨識過、存在工作資料庫裡的
            except Exception:  # noqa: BLE001 - 只是提示
                pass
        self.queue.put(("folder", token, stats, error))

    def _open_store(self):
        """開啟工作資料庫。開不起來（磁碟唯讀⋯）就不用它：程式照常運作，只是不能接續。"""
        try:
            from .workdb import WorkStore

            store = WorkStore(WORK_DIR)
        except Exception:  # noqa: BLE001
            self._store_problem = traceback.format_exc()
            self._startup_notices.append(
                "這次無法使用保存的辨識結果（工作資料庫暫時打不開，可能正被其他程式使用）。程式可以照常使用，"
                "但這次的辨識結果與你改的分類不會被保存；之前保存的資料沒有被動到，關閉可能占用它的程式後重新開啟即可。")
            return None
        if store.recreated_from is not None:
            self._startup_notices.append(
                f"保存的辨識結果讀不出來（檔案損壞），已經重新建立；之前改過的分類需要重新指定。壞掉的那份保留在：{store.recreated_from}")
        def tidy() -> None:  # 可能要掃過幾萬個縮圖檔，放到背景做，不拖慢開啟
            try:
                store.prune()
                store.enforce_thumb_limit()
            except Exception:  # noqa: BLE001 - 清理失敗不影響使用
                pass

        threading.Thread(target=tidy, daemon=True).start()
        return store

    def show_startup_notices(self) -> None:
        """設定檔壞掉、資料庫打不開這類事，啟動後講一次（講發生什麼、資料在哪、要做什麼）。"""
        from . import config

        notices = self._startup_notices + list(config.LOAD_PROBLEMS)
        self._startup_notices.clear()
        config.LOAD_PROBLEMS.clear()
        if notices:
            messagebox.showinfo(APP_NAME, "\n\n".join(notices))

    def _decision_changed(self, item: Item) -> None:
        """你指定分類、略過、撤回的那一刻就寫進工作資料庫（Item.__setattr__ 會呼叫這裡）。"""
        self._schedule_learning()
        if self.store is None or item.status == ERROR:
            return
        try:
            self.store.save_decision(item.path, item.status, item.chosen, item.fingerprint)
        except Exception:  # noqa: BLE001 - 存不進去不能讓介面的操作失敗（決定留在 store 的記憶體裡，之後補存）
            self._schedule_unsaved()
            if not getattr(self, "_decision_save_failed", False):
                self._decision_save_failed = True
                self.log_error("無法保存你的修改到工作資料庫（之後的修改也可能沒有保存）：\n" + traceback.format_exc())

    def _schedule_unsaved(self) -> None:
        if self._unsaved_job is None:
            self._unsaved_job = self.root.after(500, self._warn_unsaved)

    def _warn_unsaved(self) -> None:
        """你改的分類沒存到磁碟：再試一次，還是不行就說清楚（只跳一次視窗），之後每 10 秒默默再試。"""
        self._unsaved_job = None
        if self.store is None or self.store.save_unsaved():
            self._unsaved_warned = False
            return
        self._unsaved_job = self.root.after(10_000, self._warn_unsaved)
        if not getattr(self, "_unsaved_warned", False):
            self._unsaved_warned = True
            messagebox.showwarning(APP_NAME, "你剛才改的分類沒能存到磁碟（磁碟可能滿了）。這次整理不受影響，"
                                             "但如果關閉程式前還是存不進去就會遺失。請清出一些空間，程式會自動再存一次。")

    # ------------------------------------------------------------------ 從你的修正學習（同一批檔案內）
    def _schedule_learning(self) -> None:
        """你的決定變了（或辨識剛結束）：稍後重新比對一次。連續很多個決定只算一次。"""
        if getattr(self, "_learning_job", None) is not None:
            return
        try:
            self._learning_job = self.root.after(300, self._run_learning)
        except tk.TclError:  # 視窗已經關了
            self._learning_job = None

    def _run_learning(self) -> None:
        self._learning_job = None
        if self.analysis_running():
            return  # 辨識結束時會再算一次；辨識中清單一直在變
        before = {item.uid: item.neighbor_hint for item in self.items}
        try:
            learn_from_decisions(self.items, self.categories)
        except Exception:  # noqa: BLE001 - 這只是多一層提醒，出錯不能影響操作
            self.log_error(traceback.format_exc())
            return
        changed = [i for i, item in enumerate(self.items) if (before[item.uid] is None) != (item.neighbor_hint is None)]
        if not changed:
            return
        if self.step == 2:
            for index in changed:
                self.update_row(index)
            self.refresh_buckets()
        self.update_counts(force=True)
        if self.step == 3:
            self.schedule_plan()

    def clear_saved_work(self) -> None:
        """「設定」裡的「清除保存的辨識結果…」。只清快取，不動任何照片、複本與整理紀錄。"""
        if self.analysis_running() or self.organizing:
            messagebox.showinfo(APP_NAME, "請等目前的工作結束後再試。")
            return
        if self.store is None:
            messagebox.showinfo(APP_NAME, "目前沒有使用工作資料庫（無法建立），所以沒有保存的結果可以清除。")
            return
        files, decisions = self.store.stats()
        if not messagebox.askyesno(
                APP_NAME,
                f"要清除保存的辨識結果嗎？\n\n目前保存了 {files:,} 個檔案的辨識結果與縮圖、{decisions:,} 個你指定的分類或略過。\n"
                "清除後，下次辨識要全部重新計算，你之前改過的分類也不會再套用。\n\n"
                "不會動到：你的照片與影片、已經複製好的檔案、整理紀錄。"):
            return
        self.store.clear()
        self.refresh_folder_stats()
        messagebox.showinfo(APP_NAME, "已清除保存的辨識結果。")

    def _start_model_status(self) -> None:
        def work(choice: str) -> None:
            try:
                status = self.model_status_func(choice)
            except Exception:  # noqa: BLE001 - 只是提示資訊
                status = None
            self.queue.put(("model", choice, status))

        threading.Thread(target=work, args=(self.settings["model"],), daemon=True).start()

    def _update_page1(self) -> None:
        p = self.page1
        text = self.folder_var.get().strip()
        # 資料夾存不存在只在 refresh_folder_stats 問磁碟（停止打字 0.35 秒後），不是每打一個字問一次：
        # 網路磁碟或睡著的外接硬碟上，每問一次可能卡住畫面好幾秒。還沒問到之前當成「正在檢查」。
        checked = self._folder_checked
        checking = bool(text) and (checked is None or checked[0] != text)
        is_dir = bool(text) and not checking and checked[1]
        running = self._analysis_active
        supported = self.stats.supported if self.stats else 0
        if not text:
            p.show_empty("還沒有選擇資料夾。按「選擇資料夾…」，或把資料夾路徑貼在上面的欄位。")
        elif checking:
            p.show_empty("正在檢查資料夾⋯")
        elif not is_dir:
            p.show_empty("找不到這個資料夾，請確認路徑，或按「選擇資料夾…」重新選擇。")
        elif self.stats_error:
            p.show_empty(f"無法讀取這個資料夾：{self.stats_error}")
        elif self.stats is None:
            p.show_empty("正在計算檔案數量⋯")
        else:
            s = self.stats
            note = "不支援的檔案不會被讀取、移動或修改。" + ("（已包含子資料夾）" if self.subfolders_var.get() else "")
            if s.supported == 0:
                note = "這個資料夾裡沒有支援的圖片或影片。" + note
            p.show_counts(s.images, s.videos, s.other, note)

        if running:
            p.start_btn.configure(text="停止辨識", style="TButton")
            p.start_btn.state(["!disabled"])
        else:
            p.start_btn.configure(text=f"開始辨識 {supported:,} 個檔案" if supported else "開始辨識",
                                  style="Accent.TButton")
            p.start_btn.state(["!disabled"] if (supported and not self.organizing) else ["disabled"])
        p.browse_btn.configure(style="TButton" if ((is_dir or checking) and not running) else "Accent.TButton")
        for widget in (p.entry, p.browse_btn, p.sub_check):
            widget.state(["disabled"] if running else ["!disabled"])
        if running:
            p.hint_var.set("辨識進行中。可以按「停止辨識」，已辨識的檔案不會遺失。")
        elif not text:
            p.hint_var.set("先選擇一個資料夾。")
        elif checking:
            p.hint_var.set("正在檢查資料夾⋯")
        elif not is_dir:
            p.hint_var.set("找不到資料夾。")
        elif self.stats is None and not self.stats_error:
            p.hint_var.set("正在計算檔案數量⋯")
        elif supported:
            hint = f"將辨識 {supported:,} 個檔案（圖片 {self.stats.images:,}、影片 {self.stats.videos:,}）。"
            if self.items:
                hint += "　要繼續上次的結果，請按上方的「2　檢查分類」。"
            if self.stats.cloud_only:
                hint += f"　其中 {self.stats.cloud_only:,} 個只存在雲端，辨識前會先問你要不要下載。"
            if not self.items and self.stats.cached:
                hint += (f"　這個資料夾有 {self.stats.cached:,} 個檔案之前辨識過：沒變過的會直接沿用結果與你改過的分類，"
                         "只辨識新增或變更的檔案。")
            p.hint_var.set(hint)
        else:
            p.hint_var.set("沒有可以辨識的檔案。")
        if self.model_note is None:
            p.model_var.set("")
        else:
            label, cached = self.model_note
            if cached:
                p.model_var.set(f"AI 模型已經在這台電腦上，辨識時不會連網。（{label}）")
            elif cached is False:
                p.model_var.set(f"這台電腦上還沒有 AI 模型。按「開始辨識」時會先問你要不要下載；"
                                f"你同意之前程式不會連網。（{label}）")
            else:
                p.model_var.set(label)

    # ------------------------------------------------------------------ 檔案清單（分類清單＋縮圖格）
    def _set_items(self, items: list[Item]) -> None:
        """換掉整份清單時一定要走這裡：清除選取、預覽與快取，避免指到別的檔案。"""
        self.items = items
        self._pos = {str(item.uid): i for i, item in enumerate(items)}
        self.preview_cache.clear()
        self.thumbs.clear()
        self.history.clear()
        self.tree.set_iids([])
        self.show_detail(None)

    def _iid(self, index: int) -> str:
        return str(self.items[index].uid)

    def _index_of(self, iid: str) -> int | None:
        return self._pos.get(iid)

    def similarity_floor(self) -> float:
        return float(getattr(self.classifier, "similarity_floor", 0.0) or 0.0)

    def _is_low(self, item: Item) -> bool:
        return item.is_low(self.categories, self.settings["confidence_threshold"], self.similarity_floor())

    def _category_of(self, item: Item) -> str | None:
        """這個檔案目前會被放到哪個分類：你指定的優先，否則是 AI 的第一名。"""
        if item.status not in (PENDING, CONFIRMED) or not item.analyzed:
            return None
        return item.final_category(self.categories)

    def _in_bucket(self, item: Item, key: str) -> bool:
        if key == BUCKET_ALL:
            return True
        if key == BUCKET_LOW:
            return self._is_low(item)
        if key == BUCKET_SKIPPED:
            return item.status == SKIPPED
        if key == BUCKET_ERROR:
            return item.status == ERROR
        if key.startswith(BUCKET_CATEGORY):
            return self._category_of(item) == key[len(BUCKET_CATEGORY):]
        return True

    def _visible(self, item: Item) -> bool:
        return self._in_bucket(item, self.bucket_var.get())

    def _bucket_rows(self) -> list[tuple[str, str, int, str]]:
        """左邊分類清單的每一列：(key, 名稱, 數量, 標籤)。"""
        counts: Counter = Counter()
        low = skipped = error = 0
        for item in self.items:
            if item.status == SKIPPED:
                skipped += 1
            elif item.status == ERROR:
                error += 1
            else:
                category = self._category_of(item)
                if category:
                    counts[category] += 1
                if self._is_low(item):
                    low += 1
        rows = [(BUCKET_ALL, "全部", len(self.items), ""), (BUCKET_LOW, "需檢查（AI 沒把握）", low, "low" if low else "dim")]
        for c in self.categories:
            rows.append((BUCKET_CATEGORY + c.name, c.name, counts[c.name], "" if counts[c.name] else "dim"))
        rows.append((BUCKET_SKIPPED, "已略過", skipped, "" if skipped else "dim"))
        rows.append((BUCKET_ERROR, "讀取失敗", error, "error" if error else "dim"))
        return rows

    def refresh_buckets(self) -> None:
        """更新左邊的分類清單（數量跟著變；清單內容沒變時只改數字，不會閃）。"""
        tree = self.page2.buckets
        rows = self._bucket_rows()
        keys = [key for key, *_ in rows]
        if list(tree.get_children()) != keys:
            tree.delete(*tree.get_children())
            for key, name, count, tag in rows:
                tree.insert("", "end", iid=key, text=name, values=(f"{count:,}",), tags=(tag,) if tag else ())
        else:
            for key, name, count, tag in rows:
                tree.item(key, text=name, values=(f"{count:,}",), tags=(tag,) if tag else ())
        if self.bucket_var.get() not in keys:
            self.bucket_var.set(BUCKET_ALL)
        self._syncing_bucket = True
        try:
            if tree.selection() != (self.bucket_var.get(),):
                tree.selection_set(self.bucket_var.get())
        finally:
            self._syncing_bucket = False

    def on_bucket_select(self, _event=None) -> None:
        if self._syncing_bucket:
            return
        selection = self.page2.buckets.selection()
        if selection and selection[0] != self.bucket_var.get():
            self.select_bucket(selection[0])

    def select_bucket(self, key: str) -> None:
        self.bucket_var.set(key)
        self.refresh_tree()  # 原本選取的檔案如果也在這個分類裡，選取會保留
        self.tree.canvas.yview_moveto(0)
        self._auto_select()

    def _sorts_by_confidence(self) -> bool:
        """辨識進行中先照原本的順序（不然新結果一直插隊，縮圖會跳來跳去）；「全部」也維持原本的順序。"""
        key = self.bucket_var.get()
        return self.sort_by_confidence and not self.analysis_running() and (
            key == BUCKET_LOW or key.startswith(BUCKET_CATEGORY))

    def _confidence_key(self, index: int) -> tuple[int, float]:
        item = self.items[index]
        if item.status == CONFIRMED:
            return (2, 0.0)  # 你指定過的排最後
        return (0 if self._is_low(item) else 1, item.best(self.categories)[1])

    def _visible_iids(self) -> list[str]:
        key = self.bucket_var.get()
        indices = [i for i, item in enumerate(self.items) if self._in_bucket(item, key)]
        if self._sorts_by_confidence():
            indices.sort(key=self._confidence_key)  # 穩定排序：分數相同的維持原本順序
        return [self._iid(i) for i in indices]

    def toggle_sort(self) -> None:
        self.sort_by_confidence = not self.sort_by_confidence
        self.refresh_tree()
        self.tree.canvas.yview_moveto(0)

    def _grid_empty_text(self) -> str:
        key = self.bucket_var.get()
        if not self.items:
            return "還沒有檔案。請回到第 1 步選擇資料夾並開始辨識。"
        if key == BUCKET_LOW:
            return "辨識中⋯" if self.analysis_running() else "沒有需要檢查的檔案了 ✓"
        if key.startswith(BUCKET_CATEGORY):
            return "AI 沒有把任何檔案放在這個分類。想放進來：到別的分類選取檔案，再按下面的分類按鈕。"
        return "這裡沒有檔案。"

    def _grid_title(self) -> str:
        key = self.bucket_var.get()
        n = len(self.tree.get_children())
        name = {BUCKET_ALL: "全部", BUCKET_LOW: "需檢查", BUCKET_SKIPPED: "已略過", BUCKET_ERROR: "讀取失敗"}.get(
            key, key[len(BUCKET_CATEGORY):])
        return f"{name}　{n:,} 個檔案"

    def refresh_tree(self) -> None:
        """重新整理左邊的分類清單與中間的縮圖格。"""
        self.refresh_buckets()
        self.tree.set_iids(self._visible_iids(), self._grid_empty_text())
        p = self.page2
        p.grid_title_var.set(self._grid_title())
        key = self.bucket_var.get()
        if key == BUCKET_LOW or key.startswith(BUCKET_CATEGORY):
            p.sort_btn.configure(text="排序：沒把握的在前" if self.sort_by_confidence else "排序：原本的順序")
            p.sort_btn.state(["!disabled"])
        else:
            p.sort_btn.configure(text="排序：原本的順序")
            p.sort_btn.state(["disabled"])
        if key == BUCKET_LOW:
            p.grid_hint_var.set("這些檔案 AI 沒有把握。看一下縮圖，把它們選起來指定分類；你沒指定的，預設會放到「未分類」資料夾（步驟 3 可以改）。")
        elif key == BUCKET_SKIPPED:
            p.grid_hint_var.set("略過的檔案不會被整理。想整理回來：選取後按一個分類。")
        elif key == BUCKET_ERROR:
            p.grid_hint_var.set("這些檔案讀不出來，不會被整理，也不會被更動。")
        elif key == BUCKET_ALL:
            p.grid_hint_var.set("所有檔案。右上角 ✓ 是你指定的分類，？是 AI 沒把握的。")
        else:
            p.grid_hint_var.set("AI 放在這個分類的檔案，最沒把握的排在最前面。看到分錯的，點它（可以多選或拖曳框選），再按下面正確的分類。"
                                if self._sorts_by_confidence() else
                                "AI 放在這個分類的檔案。看到分錯的，點它（可以多選或拖曳框選），再按下面正確的分類。")
        p.show_suggestions(self.suggested_categories())
        self.update_counts(force=True)
        self.on_select()

    def suggested_categories(self, limit: int = 6) -> list[tuple[str, int]]:
        """「常出現、但還沒有這個分類」的建議（辨識進行中不顯示）。規則見 analysis.suggest_categories。"""
        if self.analysis_running() or not self.items:
            return []
        return suggest_categories(self.items, self.categories, self._tag_coverage(), limit)

    def _tag_coverage(self) -> np.ndarray | None:
        """各分類已經涵蓋哪些內建詞彙（文字意思夠接近）；算不出來就不過濾。"""
        clf = self.classifier
        if clf is None or not self.categories:
            return None
        try:
            return covered_tags(clf.vocabulary_embeddings(), clf.encode_categories(self.categories))
        except Exception:  # noqa: BLE001 - 只影響建議要不要顯示
            return None

    def _refresh_visible(self) -> None:
        """辨識進行中：新辨識好的檔案要出現在它的分類裡（不重設選取與捲動位置）。"""
        self.tree.set_iids(self._visible_iids(), self._grid_empty_text())
        self.page2.grid_title_var.set(self._grid_title())

    def update_row(self, index: int) -> None:
        self.tree.update_cell(self._iid(index))

    def cell_for(self, iid: str) -> Cell:
        item = self.items[self._index_of(iid)]
        video = item.kind == "video"
        if item.status == ERROR:
            return Cell(iid, "讀取失敗", "error", video)
        if not item.analyzed:
            return Cell(iid, "辨識中⋯" if self.analysis_running() else "未辨識", "pending", video)
        if item.status == CONFIRMED:
            return Cell(iid, item.chosen or "", "confirmed", video)
        if item.status == SKIPPED:
            return Cell(iid, "已略過", "skipped", video)
        name = item.best(self.categories)[0] or "—"
        return Cell(iid, name, "low" if self._is_low(item) else "normal", video)

    def thumb_px(self) -> int:
        return self.px(THUMB_SIZES.get(self.settings.get("thumb_size"), THUMB_SIZES["medium"]))

    def set_thumb_size(self, key: str) -> None:
        if key not in THUMB_SIZES:
            return
        self.settings["thumb_size"] = key
        self.thumbs.clear()
        self.tree.set_thumb_size(self.thumb_px())
        self._refresh_size_buttons()

    def _refresh_size_buttons(self) -> None:
        current = self.settings.get("thumb_size", "medium")
        for key, button in self.page2.size_buttons.items():
            button.state(["pressed", "disabled"] if key == current else ["!pressed", "!disabled"])

    def image_for(self, iid: str):
        """縮圖格要畫的圖（最近用過的留在記憶體裡；只有看得到的格子才會做）。"""
        index = self._index_of(iid)
        if index is None:
            return None
        item = self.items[index]
        photo = self.thumbs.get(item.uid)
        if photo is not None:
            self.thumbs.move_to_end(item.uid)
            return photo
        data = item.thumbnail_data()  # 記憶體裡的，或磁碟快取（只讀看得到的那幾格）
        if not data:
            return None
        try:
            size = self.thumb_px()
            img = open_thumbnail(data, draft_size=size * 2)
            img.thumbnail((size, size))
            photo = ImageTk.PhotoImage(img)
        except Exception:  # noqa: BLE001 - 縮圖失敗只是不顯示
            return None
        self.thumbs[item.uid] = photo
        while len(self.thumbs) > MAX_THUMBS:
            self.thumbs.popitem(last=False)
        return photo

    def update_counts(self, force: bool = False) -> None:
        # 辨識進行中最多每 0.5 秒更新一次（大量檔案時計數本身也要時間）
        if not force and self._counts_job is not None:
            return
        if not force:
            self._counts_job = self.root.after(500, self._flush_counts)
            return
        self._flush_counts()

    def _flush_counts(self) -> None:
        self._counts_job = None
        c = Counter(item.status for item in self.items)
        ai = sum(1 for item in self.items if item.status == PENDING and item.analyzed)
        low = sum(1 for item in self.items if self._is_low(item))
        text = f"共 {len(self.items):,} 個：AI 分好 {ai:,} 個"
        if low:
            text += f"（其中 {low:,} 個沒把握，請看「需檢查」）"
        if c[CONFIRMED]:
            text += f"、你指定 {c[CONFIRMED]:,} 個"
        if c[SKIPPED]:
            text += f"、略過 {c[SKIPPED]:,} 個"
        if c[ERROR]:
            text += f"、讀取失敗 {c[ERROR]:,} 個"
        if self.analysis_running():
            text += "｜辨識完成後才能進入下一步"
        elif not self.sortable_count():
            text += "｜沒有可以整理的檔案"
        self.page2.count_var.set(text)
        if self.step == 2 and self.analysis_running():
            self.refresh_buckets()
            self._refresh_visible()
        self._refresh_nav()

    # ------------------------------------------------------------------ 目前檔案：預覽與 AI 的判斷
    def _selected_indices(self) -> list[int]:
        indices = (self._index_of(iid) for iid in self.tree.selection())
        return [i for i in indices if i is not None]

    def on_select(self, _event=None) -> None:
        indices = self._selected_indices()
        p = self.page2
        n = len(indices)
        focus = self._index_of(self.tree.focus())
        index = focus if focus in indices else (indices[-1] if indices else None)
        self.current = index
        actionable = [i for i in indices if self.items[i].analyzed and self.items[i].status != ERROR]
        enable = bool(actionable) and not self.organizing
        for button in (*p.category_buttons, *p.action_buttons):
            button.state(["!disabled"] if enable else ["disabled"])
        p.undo_btn.state(["!disabled"] if self.history and not self.organizing else ["disabled"])
        if not indices:
            p.sel_var.set("先點縮圖選取檔案（Ctrl 點加選、Shift 點連選、Ctrl+A 全選），再按分類：")
            p.accept_btn.configure(text="採用 AI 建議")
        else:
            p.sel_var.set(f"已選取 {n:,} 個檔案，分到：")
            if n == 1 and index is not None and self.items[index].analyzed:
                best = self.items[index].best(self.categories)[0]
                p.accept_btn.configure(text=f"採用 AI 建議：{best}" if best else "採用 AI 建議")
            else:
                p.accept_btn.configure(text=f"採用 AI 建議（{len(actionable):,} 個）")
        best = self.items[index].best(self.categories)[0] if index is not None and self.items[index].analyzed else None
        for button, category in zip(p.category_buttons, self.categories, strict=False):
            button.configure(style="ChoiceOn.TButton" if category.name == best else "Choice.TButton")
        self.show_detail(index, n)

    def schedule_preview_render(self) -> None:
        if self._render_job:
            self.root.after_cancel(self._render_job)
        self._render_job = self.root.after(120, self._render_preview_image)

    def _cache_preview(self, uid: int, img: Image.Image) -> None:
        self.preview_cache[uid] = img
        self.preview_cache.move_to_end(uid)
        while len(self.preview_cache) > 60:
            self.preview_cache.popitem(last=False)

    def _preview_image(self, index: int) -> Image.Image | None:
        """有縮圖就直接用；沒有就在背景執行緒讀檔（HEIC 等很慢的格式不會卡住視窗）。"""
        item = self.items[index]
        if item.uid in self.preview_cache:
            self.preview_cache.move_to_end(item.uid)
            return self.preview_cache[item.uid]
        data = item.thumbnail_data()
        if data:
            try:
                img = load_preview(item.path, item.kind, data)
            except Exception:  # noqa: BLE001
                return None
            self._cache_preview(item.uid, img)
            return img
        if item.uid not in self._preview_loading and item.status != ERROR:
            self._preview_loading.add(item.uid)
            threading.Thread(target=self._preview_worker, args=(item.uid, item.path, item.kind), daemon=True).start()
        return None

    def _preview_worker(self, uid: int, path: Path, kind: str) -> None:
        try:
            img = load_preview(path, kind, None)
        except Exception:  # noqa: BLE001 - 預覽失敗只顯示文字
            img = None
        self.queue.put(("preview", uid, img))

    def _render_preview_image(self) -> None:
        self._render_job = None
        label = self.page2.preview_label
        if self.current is None or self.current >= len(self.items):
            return
        item = self.items[self.current]
        img = self._preview_image(self.current)
        if img is None:
            self.preview_photo = None
            if item.status == ERROR:
                text = "（無法讀取這個檔案）"
            elif item.uid in self._preview_loading or not item.analyzed:
                text = "讀取預覽中⋯"
            else:
                text = "（無法預覽此檔案）"
            label.configure(image="", text=text)
            return
        frame = self.page2.preview_frame
        width, height = frame.winfo_width(), frame.winfo_height()
        if width < 50 or height < 50:  # 還沒排版完成
            width, height = self.px(360), self.px(300)
        shown = img.copy()
        shown.thumbnail((width, height))
        self.preview_photo = ImageTk.PhotoImage(shown)
        label.configure(image=self.preview_photo, text="")

    def show_detail(self, index: int | None, selected_count: int = 1) -> None:
        p = self.page2
        self.current = index
        p.tags_frame.clear()
        if index is None:
            self.preview_photo = None
            p.preview_label.configure(image="", text="")
            if not self.items:
                p.placeholder_var.set("還沒有檔案。請回到第 1 步選擇資料夾並開始辨識。")
            elif self.analysis_running():
                p.placeholder_var.set("辨識還在進行中；已辨識好的檔案可以先看、先改。")
            else:
                p.placeholder_var.set("點一個縮圖，這裡會顯示大圖與 AI 的判斷。")
            p.show_state("placeholder")
            self._candidate_names = []
            return

        item = self.items[index]
        p.show_state("detail")
        self.schedule_preview_render()
        p.file_var.set(item.path.name if selected_count <= 1 else f"已選取 {selected_count:,} 個檔案（預覽最後點的）")
        p.open_btn.configure(text="播放影片" if item.kind == "video" else "開啟檔案")
        date = item.date.strftime("%Y-%m-%d %H:%M") if item.date else ""
        p.info_var.set(f"{KIND_TEXT.get(item.kind, '')}　{date}　{item.path.parent}")
        floor = self.similarity_floor()
        low = self._is_low(item)
        if item.error:
            note = f"讀取失敗：{item.error}\n這個檔案不會被整理，也不會被更動。"
        elif not item.analyzed:
            note = "這個檔案還在辨識中，請稍候。"
        elif item.status == CONFIRMED:
            note = f"你指定的分類：{item.chosen}"
        elif item.status == SKIPPED:
            note = "已略過，不會被整理。選一個分類就會整理回來。"
        elif item.neighbor_hint is not None and not item.fits_nothing and not item.incomplete:
            decided = item.neighbor_hint[0]
            what = f"分到「{decided}」" if decided else "略過（不整理）"
            note = (f"這個檔案跟你剛才{what}的檔案很像，但 AI 給它的分類不一樣，所以請你看一下。"
                    "你沒指定分類的話，預設會放到「未分類」資料夾。")
        elif item.incomplete:
            note = ("這個檔案看起來不完整（可能沒傳完或複製中斷），畫面缺的部分是灰色的。AI 是依看得到的部分判斷，"
                    "請確認；你沒指定分類的話，預設會放到「未分類」資料夾。")
        elif item.top_similarity < floor or item.fits_nothing:
            note = "這個檔案可能不屬於任何一個分類。請看一下；需要的話可以新增分類，或按「略過，不整理」。"
        elif low:
            note = "模型對這個檔案沒有把握，請自己看一下；你沒指定分類的話，預設會放到「未分類」資料夾（步驟 3 可以改）。"
        else:
            note = ""
        p.show_notice(note)
        suggestions = item.suggestions(self.categories, 3)
        self._candidate_names = [name for name, _ in suggestions]
        for i, button in enumerate(p.candidate_buttons):
            if i < len(suggestions):
                name, prob = suggestions[i]
                button.configure(text=f"{RANK_MARKS[i]} {name}" + ("　← AI 建議" if i == 0 else ""),
                                 style="ChoiceOn.TButton" if i == 0 else "Choice.TButton")
                button.state(["!disabled"] if item.status != ERROR and not self.organizing else ["disabled"])
                button.pack(fill="x", pady=(0, self.px(4)))
            else:
                button.pack_forget()
        p.score_var.set(score_note(suggestions, len(self.categories)))
        existing = {c.name for c in self.categories}
        if item.tags and not p.short:
            p.tags_head.pack(anchor="w", pady=(self.px(8), 0), before=p.tags_frame)
            for name, _prob in item.tags[:6]:
                p.tags_frame.add(ttk.Button(p.tags_frame, text=name + ("" if name in existing else "＋"),
                                            style="Link.TButton", command=lambda n=name: self.add_category_from_tag(n)))
        else:
            p.tags_head.pack_forget()

    # ------------------------------------------------------------------ 改分類、略過、撤回
    def _decide(self, pairs: list[tuple[int, str]]) -> None:
        """套用一組決定（索引, 分類或 SKIP），並記下來讓「撤回上一步」可以還原。"""
        entry = []
        for index, choice in pairs:
            item = self.items[index]
            entry.append((item.uid, item.status, item.chosen))
            if choice == SKIP:
                item.status, item.chosen = SKIPPED, None
            else:
                item.status, item.chosen = CONFIRMED, choice
            self.update_row(index)
        if entry:
            self.history.append(entry)
            del self.history[:-200]

    def _apply(self, pairs: list[tuple[int, str]], what: str) -> None:
        if not pairs or self.organizing:
            return
        positions = [self.tree.index(self._iid(i)) for i, _ in pairs]
        positions = [pos for pos in positions if pos is not None]
        self._decide(pairs)
        self.status_var.set(f"{what}：{len(pairs):,} 個檔案（可按「撤回上一步」還原）。")
        self._advance(max(positions) if positions else None)

    def assign(self, name: str) -> None:
        """把選取的檔案分到 name。"""
        if name not in {c.name for c in self.categories}:
            return
        pairs = [(i, name) for i in self._selected_indices()
                 if self.items[i].analyzed and self.items[i].status != ERROR]
        self._apply(pairs, f"已分到「{name}」")

    def pick_category(self, position: int) -> None:
        """數字鍵：按下面分類按鈕的第 position 個。"""
        if 0 <= position < len(self.categories):
            self.assign(self.categories[position].name)

    def pick_suggestion(self, rank: int) -> None:
        """右邊「AI 覺得像」的第 rank 個：套用到選取的檔案。"""
        if rank < len(self._candidate_names):
            self.assign(self._candidate_names[rank])

    def accept_selected(self) -> None:
        pairs = []
        for i in self._selected_indices():
            name, _ = self.items[i].best(self.categories)
            if name and self.items[i].status != ERROR:
                pairs.append((i, name))
        self._apply(pairs, "已採用 AI 建議")

    def skip_selected(self) -> None:
        self._apply([(i, SKIP) for i in self._selected_indices() if self.items[i].status != ERROR], "已略過")

    confirm_current = accept_selected  # Enter：採用 AI 建議
    skip_current = skip_selected  # S：略過

    def _advance(self, pos: int | None) -> None:
        """改完之後：不再屬於目前分類的縮圖會消失，選取跳到下一個，鍵盤可以一路按下去。"""
        before = list(self.tree.get_children())
        self.refresh_tree()
        if pos is None:
            return
        for iid in before[pos + 1:]:
            if self.tree.exists(iid):
                self._select(iid)
                return
        for iid in reversed(before[:pos + 1]):
            if self.tree.exists(iid):
                self._select(iid)
                return
        self.tree.selection_set(())

    def _select(self, iid: str, take_focus: bool = True) -> None:
        self.tree.selection_set(iid)
        self.tree.see(iid)
        if take_focus:
            self.tree.focus_set()  # 鍵盤操作（數字鍵、Enter、S）才會作用在縮圖格上

    def _auto_select(self) -> None:
        if self.current is not None or self.step != 2:
            return
        for iid in self.tree.get_children():
            i = self._index_of(iid)
            if i is not None and self.items[i].analyzed:
                self._select(iid, take_focus=False)  # 辨識時自動選取，不搶走使用者正在操作的元件
                return

    def undo_last_confirm(self) -> None:
        if not self.history or self.organizing:
            return
        entry = self.history.pop()
        restored = []
        for uid, status, chosen in entry:
            index = self._pos.get(str(uid))
            if index is None:
                continue
            item = self.items[index]
            item.status, item.chosen = status, chosen
            restored.append(index)
        self.refresh_tree()
        if restored:
            iid = self._iid(restored[0])
            if self.tree.exists(iid):
                self._select(iid)
        self.status_var.set(f"已撤回上一步（{len(restored)} 個檔案）。")

    # ------------------------------------------------------------------ 分類管理
    def set_categories(self, categories: list[Category], renames: dict[str, str] | None = None) -> None:
        """套用新的分類清單。renames 是 {舊名稱: 新名稱}，改名時已確認的項目會跟著改，不會被清掉
        （包含其他資料夾裡以前指定過、存在工作資料庫的）。"""
        if renames:
            self._rename_saved_decisions(renames)
            for item in self.items:
                if item.status == CONFIRMED and item.chosen in renames:
                    item.chosen = renames[item.chosen]
                elif item.status == CONFIRMED and item.chosen in renames.values():  # 那個分類刪掉了，名稱給了別的分類
                    item.status, item.chosen = PENDING, None
        self.categories = categories
        self._save_file(save_categories, categories, "分類清單")
        self.refresh_category_buttons()
        reverted = 0
        if self.analysis_running():
            self.needs_rescore = True  # 辨識結束後再統一重算（分數以名稱對應，期間顯示仍然正確）
        elif self.classifier is not None and any(item.embedding is not None for item in self.items):
            reverted = self._rescore()
        else:
            if any(item.embedding is not None for item in self.items):
                # 模型目前沒有載入（例如剛修復過模型）：沒辦法馬上依新的分類重算，要講，不能讓使用者以為已經更新
                self.status_var.set("分類已儲存。AI 的建議還是舊的：按「開始辨識」後會依新的分類重新計算（很快，沒變過的檔案不用重讀）。")
            names = {c.name for c in categories}
            for item in self.items:
                if item.status == CONFIRMED and item.chosen not in names:
                    item.status, item.chosen = PENDING, None
                    reverted += 1
        self.history.clear()
        self.refresh_tree()
        if reverted:
            messagebox.showinfo(APP_NAME, f"有 {reverted} 個你指定過分類的檔案，因為那個分類被刪除而改回 AI 的建議。")

    def _rename_saved_decisions(self, renames: dict[str, str]) -> None:
        if self.store is None:
            return
        try:
            self.store.rename_decisions(renames)
        except Exception:  # noqa: BLE001 - 存不進去不能讓改名失敗
            self.log_error("無法更新保存的分類名稱：\n" + traceback.format_exc())
            self._schedule_unsaved()  # 改名留在 store 的記憶體裡：讀取時照樣算進去，有空間時補存

    def _save_file(self, save, data, what: str) -> None:
        """寫設定檔。寫不進去（磁碟滿了）不能讓操作做到一半就中斷：這次照用，但要告訴使用者沒存到。"""
        try:
            save(data)
        except OSError:
            self.log_error(f"無法儲存{what}：\n" + traceback.format_exc())
            messagebox.showwarning(APP_NAME, f"{what}沒能存到磁碟，這次可以照常使用，但關閉程式後會變回原本的。請檢查磁碟空間。")

    def refresh_category_buttons(self) -> None:
        names = [c.name for c in self.categories]
        self.page2.rebuild_category_buttons(names)
        self.page1.show_categories(names)

    def _rescore(self) -> int:
        self.root.configure(cursor="watch")
        self.root.update_idletasks()
        try:
            reverted = rescore(self.items, self.classifier, self.categories)
        finally:
            self.root.configure(cursor="")
        self.status_var.set("分類已更新，AI 建議已重新計算。")
        return reverted

    def add_category(self, name: str, prompts: list[str]) -> bool:
        name = name.strip()
        if not name:
            return False
        if name in {c.name for c in self.categories}:
            return True
        clash = next((c.name for c in self.categories if folder_key(c.name) == folder_key(name)), None)
        if clash:
            messagebox.showwarning(APP_NAME, f"「{name}」和現有的分類「{clash}」會用到同一個資料夾，請換個名稱。")
            return False
        self.set_categories(self.categories + [Category(name, prompts)])
        return True

    def add_category_prompt(self) -> None:
        """新增分類；有選取檔案時，直接把它們分到新分類。"""
        selected = self._selected_indices()
        hint = f"\n\n選取中的 {len(selected):,} 個檔案會直接分到新分類。" if selected else ""
        name = simpledialog.askstring(APP_NAME, "新分類的名稱（例如：寶寶、旅行、車子）：" + hint, parent=self.root)
        if name and self.add_category(name, builtin_prompts(name)):  # 常見的名稱會帶入內建的說明
            self._assign_after_add(name.strip(), selected)

    def add_category_from_tag(self, name: str, assign: bool = True) -> None:
        """把「AI 還看到」的詞新增為分類。assign：是否順便把選取中的檔案分到這個分類。"""
        selected = self._selected_indices() if assign else []
        if name not in {c.name for c in self.categories}:
            extra = f"選取中的 {len(selected):,} 個檔案會直接分到這個分類。\n" if selected else ""
            if not messagebox.askyesno(APP_NAME, f"要新增分類「{name}」嗎？\n{extra}新增後 AI 會重新判斷所有檔案。"):
                return
            if not self.add_category(name, builtin_prompts(name)):
                return
        self._assign_after_add(name, selected)

    def _assign_after_add(self, name: str, selected: list[int]) -> None:
        if selected and name in {c.name for c in self.categories}:
            self.tree.selection_set([self._iid(i) for i in selected])
            self.assign(name)

    def open_category_dialog(self) -> None:
        CategoryDialog(self.root, self.categories, self.set_categories)

    def open_settings_dialog(self) -> None:
        SettingsDialog(self.root, self.settings, self.on_settings_saved, on_repair_model=self.repair_model,
                       on_clear_work=self.clear_saved_work)

    def on_settings_saved(self, settings: dict) -> None:
        model_changed = settings["model"] != self.settings["model"]
        self.settings.update(settings)
        self._save_file(save_settings, self.settings, "設定")
        if model_changed:
            self._start_model_status()
            if self.items:
                messagebox.showinfo(APP_NAME, "已更換 AI 模型，請重新按「開始辨識」讓新模型重新判斷。")
        self._refresh_size_buttons()
        self.refresh_tree()

    def open_help(self) -> None:
        if not HELP_FILE.exists():
            messagebox.showinfo(APP_NAME, f"找不到說明文件：{HELP_FILE.name}")
            return
        try:
            open_in_file_manager(HELP_FILE)
        except OSError as exc:
            show_problem(self.root, "無法開啟說明文件。", f"請直接用記事本開啟：{HELP_FILE}", str(exc))

    # ------------------------------------------------------------------ 右鍵選單、拖曳到分類、開啟檔案
    def build_context_menu(self) -> tk.Menu | None:
        indices = self._selected_indices()
        if not indices or self.organizing:
            return None
        font = self.theme.fonts["base"]
        menu = tk.Menu(self.root, tearoff=0, font=font)
        actionable = any(self.items[i].analyzed and self.items[i].status != ERROR for i in indices)
        state = "normal" if actionable else "disabled"
        target = menu
        if len(self.categories) > 16:  # 分類很多時收進子選單
            target = tk.Menu(menu, tearoff=0, font=font)
            menu.add_cascade(label=f"把這 {len(indices):,} 個檔案分到", menu=target, state=state)
        else:
            menu.add_command(label=f"把這 {len(indices):,} 個檔案分到：", state="disabled")
        for c in self.categories:
            target.add_command(label=f"　{c.name}", state=state, command=lambda n=c.name: self.assign(n))
        menu.add_separator()
        menu.add_command(label="採用 AI 建議", state=state, command=self.accept_selected)
        menu.add_command(label="略過，不整理", command=self.skip_selected)
        menu.add_separator()
        video = self.current is not None and self.items[self.current].kind == "video"
        menu.add_command(label="放大檢視", command=self.open_viewer)
        menu.add_command(label="播放影片" if video else "開啟檔案", command=self.open_current_file)
        menu.add_command(label="開啟所在資料夾", command=self.reveal_current_file)
        return menu

    def show_context_menu(self, x_root: int, y_root: int) -> None:
        menu = self.build_context_menu()
        if menu is not None:
            self._context_menu = menu  # 保留參照，選單關掉之前不能被回收
            try:
                menu.tk_popup(x_root, y_root)
            finally:
                menu.grab_release()

    def _drop_target(self, x_root: int, y_root: int) -> str | None:
        """滑鼠底下是左邊清單的哪一列（只有分類與「已略過」可以放）。"""
        tree = self.page2.buckets
        try:
            if self.root.winfo_containing(x_root, y_root) is not tree:
                return None
        except (KeyError, tk.TclError):
            return None
        row = tree.identify_row(y_root - tree.winfo_rooty())
        return row if row.startswith(BUCKET_CATEGORY) or row == BUCKET_SKIPPED else None

    def on_grid_drag(self, x_root: int, y_root: int) -> None:
        self.page2.highlight_drop(self._drop_target(x_root, y_root))

    def on_grid_drop(self, x_root: int, y_root: int) -> None:
        key = self._drop_target(x_root, y_root)
        self.page2.highlight_drop(None)
        if key == BUCKET_SKIPPED:
            self.skip_selected()
        elif key:
            self.assign(key[len(BUCKET_CATEGORY):])

    def activate_current(self) -> None:
        """按兩下縮圖：影片用電腦的播放程式開啟，圖片放大檢視。"""
        if self.current is not None and self.items[self.current].kind == "video":
            self.open_current_file()
        else:
            self.open_viewer()

    def open_current_file(self) -> None:
        if self.current is None:
            return
        path = self.items[self.current].path
        try:
            open_in_file_manager(path)
        except OSError as exc:
            show_problem(self.root, "無法開啟這個檔案。", f"請確認檔案還在：{path}", str(exc))

    def reveal_current_file(self) -> None:
        if self.current is None:
            return
        path = self.items[self.current].path
        try:
            reveal_in_file_manager(path)
        except OSError as exc:
            show_problem(self.root, "無法開啟資料夾。", f"檔案位置：{path}", str(exc))

    # ------------------------------------------------------------------ 放大檢視
    def open_viewer(self) -> None:
        if self.current is None or self.current >= len(self.items):
            return
        item = self.items[self.current]
        self._viewer_seq += 1
        vid = self._viewer_seq
        note = "影片只顯示代表畫面" if item.kind == "video" else ""
        viewer = ImageViewer(self.root, item.path.name, note)
        self._viewers[vid] = viewer
        viewer.bind("<Destroy>", lambda e, vid=vid: self._viewers.pop(vid, None) if e.widget is viewer else None)

        def work() -> None:
            try:
                img, error = load_preview(item.path, item.kind, None, size=2400), ""
            except Exception as exc:  # noqa: BLE001
                img, error = None, f"無法讀取這個檔案：{exc}"
            self.queue.put(("viewer", vid, img, error))

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------------ 辨識（背景執行緒）
    def _just_started(self) -> bool:
        return time.monotonic() - getattr(self, "_started_at", -10.0) < DOUBLE_CLICK_GUARD

    def toggle_analysis(self) -> None:
        if self.analysis_running():
            if not self._just_started():  # 連點兩下的第二下：忽略
                self.stop_analysis()
        else:
            self.start_analysis()
            if self.analysis_running():
                self._started_at = time.monotonic()

    def stop_analysis(self) -> None:
        if self.analysis_running():
            self.stop_event.set()
            started = self._progress[1] > 0
            self.status_var.set("正在停止⋯" if started else "正在停止⋯（尋找檔案或載入模型的這一步結束後就會停）")
            self.page2.stop_btn.state(["disabled"])

    def start_analysis(self) -> None:
        if self.analysis_running() or self.organizing or self.model_task_running:
            return
        text = self.folder_var.get().strip()
        folder = self.source_dir()
        if not text or not folder.is_dir():
            messagebox.showwarning(APP_NAME, "請先選擇一個存在的資料夾。")
            return
        if not self.categories:
            messagebox.showwarning(APP_NAME, "請先在「分類設定」新增至少一個分類。")
            return
        if len(self.categories) < 3 and not messagebox.askokcancel(
            APP_NAME,
            f"目前只有 {len(self.categories)} 個分類。分類這麼少時，AI 只能判斷「比起其他東西，像不像這{'個' if len(self.categories) == 1 else '幾個'}分類」，"
            "不相關的照片裡大約有一到三成仍會被歸進來（用真實照片量過，見 docs/evaluation.md）；"
            "其餘 AI 沒把握的會進「需檢查」，預設放到「未分類」資料夾。\n\n"
            "把你資料夾裡常見的東西也設成分類（建議至少 3 個）會準很多。要繼續嗎？",
        ):
            return
        # 以前這裡要先問「重新辨識會清除你改過的分類」；現在你的修改都存在工作資料庫裡，重新辨識後會自動套回來
        # （檔案內容變了、或那個分類已經刪掉的除外），沒變過的檔案也直接沿用上次的結果，所以不用問了。
        if self.store is None and any(item.status in (CONFIRMED, SKIPPED) for item in self.items):
            if not messagebox.askyesno(APP_NAME, "重新辨識會清除目前清單裡你改過的分類，確定要繼續嗎？"):
                return
        skip_cloud = False
        cloud = self.stats.cloud_only if self.stats is not None else 0
        if cloud:
            answer = messagebox.askyesnocancel(
                APP_NAME,
                f"這個資料夾裡有 {cloud:,} 個檔案只存在雲端（例如 OneDrive 的「只限線上」），電腦上沒有內容。\n\n"
                "辨識要讀檔案內容，Windows 會把它們下載回這台電腦，可能占用很多空間與流量。\n\n"
                "「是」＝全部辨識（會下載）\n「否」＝跳過只在雲端的檔案，只辨識已經在電腦上的\n「取消」＝先不辨識")
            if answer is None:
                return
            skip_cloud = not answer
        self.settings["last_folder"] = str(folder)
        self.settings["include_subfolders"] = self.subfolders_var.get()
        self._save_file(save_settings, self.settings, "設定")
        self.session_source = folder
        self.run_info = None
        self.plan = None
        self.low_mode_var.set(DEFAULT_LOW_MODE)
        self.bucket_var.set(BUCKET_ALL)
        self._sync_output_default()
        self._set_items([])
        self.refresh_tree()
        self.stop_event = threading.Event()  # 每一輪用新的停止旗標，舊的背景工作不會影響新的一輪
        kept = []
        while not self.queue.empty():  # 丟掉上一輪殘留的訊息；跟這一輪無關的（放大檢視、預覽、模型狀態）要留著
            msg = self.queue.get_nowait()
            if msg[0] in NO_RUN_ID:
                kept.append(msg)
        for msg in kept:
            self.queue.put(msg)
        self._run_id += 1
        self._analysis_active = True
        self.needs_rescore = False
        self._auto_switch = False
        self._progress = (0, 0)
        self._eta_start = None
        self.page1.show_notice("")
        self.page2.analysis_var.set("準備中⋯")
        self.page2.stop_btn.state(["!disabled"])
        self.page2.show_toolbar(True)
        self.status_bar.show_progress(True)
        self._progress_indeterminate()
        self._update_page1()
        self._refresh_nav()
        self.worker = threading.Thread(
            target=self._analysis_worker,
            args=(self._run_id, self.stop_event, folder, self.subfolders_var.get(), self.output_dir(),
                  list(self.categories), dict(self.settings), skip_cloud,
                  self.store.rename_epoch if self.store is not None else None),
            daemon=True,
        )
        self.worker.start()

    def _analysis_worker(self, run_id: int, stop_event: threading.Event, folder: Path, recursive: bool,
                         output: Path, categories, settings, skip_cloud: bool = False, names_epoch: int | None = None) -> None:
        def post(msg: tuple) -> None:
            self.queue.put((msg[0], run_id, *msg[1:]))

        try:
            post(("status", "正在尋找圖片與影片⋯"))
            paths = scan_folder(folder, recursive=recursive, exclude=output, skip_cloud_only=skip_cloud,
                                stop_event=stop_event)
            if stop_event.is_set():
                post(("done", "已停止（還沒開始辨識）。"))
                return
            post(("scanned", paths))
            if not paths:
                post(("done", "這個資料夾裡沒有找到支援的圖片或影片。"))
                return
            if self.classifier is None or self.classifier_key != settings["model"]:
                post(("status", "正在載入 AI 模型⋯（離線載入，不會連網）"))
                self.classifier = None
                self.classifier = self.classifier_factory(settings["model"])
                self.classifier_key = settings["model"]
                if stop_event.is_set():  # 載入模型中途按了停止：載入本身中斷不了，載完就停
                    post(("done", "已停止（還沒開始辨識）。"))
                    return
            device = getattr(self.classifier, "device_description", "")
            post(("status", f"辨識中⋯　使用：{device}"))
            results = analyze(
                paths, self.classifier, categories,
                video_frames=int(settings["video_frames"]),
                batch_size=int(settings["batch_size"]),
                on_item=lambda i, item: post(("item", i, item)),
                on_progress=lambda done, total: post(("progress", done, total)),
                stop_event=stop_event,
                store=self.store,
                names_epoch=names_epoch,
            )
            reused = sum(1 for item in results if item.cached)
            note = f"其中 {reused:,} 個沿用上次保存的結果，沒有重算。" if reused else ""
            problem = getattr(self.store, "write_problem", "") if self.store is not None else ""
            if problem:
                self.log_error(f"辨識結果沒有全部存進工作資料庫：{problem}")
                unsaved = "（有些結果沒能存到磁碟，下次要重新辨識；請檢查磁碟空間。）"
                note += unsaved
            if stop_event.is_set():
                post(("done", "已停止。已辨識的檔案可以先檢查與整理；結果已保存，下次會從這裡接續。" if self.store and not problem
                      else "已停止。已辨識的檔案可以先檢查與整理。" + (unsaved if problem else "")))
            else:
                post(("done", f"辨識完成！共 {len(paths)} 個檔案，使用：{device}。{note}請檢查分類。"))
        except netpolicy.ModelNotReady as exc:  # 離線模式下模型不能用：不連網，交給使用者決定
            post(("model_needed", exc.preset, exc.problems, exc.download_bytes))
        except ImportError as exc:
            from .config import INSTALLED

            fix = "請從開始功能表執行「修復（重新下載 AI 元件）」" if INSTALLED else "請重新執行 install.bat"
            post(("error", f"AI 元件沒有安裝完整（{exc}），{fix}。", traceback.format_exc()))
        except Exception as exc:  # noqa: BLE001 - 背景錯誤要回報到介面
            post(("error", f"{type(exc).__name__}: {exc}", traceback.format_exc()))

    # ------------------------------------------------------------------ 模型：只有使用者同意才連網
    def _ask_model_download(self, preset: str, problems: list[str], size: int) -> None:
        """離線模式下模型不能用。說明原因、要下載什麼、從哪裡，使用者按「是」才連網。"""
        from .config import MODEL_PRESETS

        info = MODEL_PRESETS[preset]
        text = (f"AI 模型「{info['label']}」還不能使用：\n　" + "\n　".join(problems[:6]) + "\n\n"
                "程式目前是離線模式，沒有連網。要現在下載嗎？\n\n"
                f"・下載來源：huggingface.co（{info['hf_repo']}、{info['tokenizer_repo']}）\n"
                f"・大小：{_fmt_size(size)}，固定版本，下載後會核對檔案的雜湊\n"
                "・只會下載模型檔；你的照片與影片不會上傳\n\n"
                "按「否」不會連網。你也可以稍後再按「開始辨識」。")
        if not messagebox.askyesno(APP_NAME, text):
            self.status_var.set("沒有下載 AI 模型，所以沒有辨識。")
            return
        self._start_model_task(
            "正在下載 AI 模型⋯（下載完成後會自動開始辨識）",
            lambda progress: self.model_download_func(preset, progress), "model_downloaded", retry=True)

    def _start_model_task(self, status: str, func, done_kind: str, **extra) -> None:
        if self.model_task_running:
            return
        self.model_task_running = True
        self.status_var.set(status)
        self.status_bar.show_progress(True)
        self._progress_indeterminate()
        self._refresh_nav()

        def work() -> None:
            def progress(name: str, number: int, total: int) -> None:
                self.queue.put(("status", self._run_id, f"{status}　{number}/{total}：{name}"))

            try:
                result, error = func(progress), None
            except Exception as exc:  # noqa: BLE001 - 回報到介面
                result, error = None, f"{type(exc).__name__}: {exc}"
                self.log_error(traceback.format_exc())
            self.queue.put((done_kind, result, error, extra))

        threading.Thread(target=work, daemon=True).start()

    def _model_task_finished(self) -> None:
        self.model_task_running = False
        self.status_bar.show_progress(self.organizing or self._analysis_active)
        self.progress.stop()
        self._start_model_status()
        self._refresh_nav()

    def _model_task_done(self, result, error, extra) -> None:
        self._model_task_finished()
        if error:
            self.status_var.set("AI 模型下載失敗。")
            show_problem(self.root, "AI 模型下載失敗",
                         "沒有下載成功，所以還不能辨識。請確認網路連線後，再按一次「開始辨識」。", error)
            return
        self.status_var.set("AI 模型下載完成，已回到離線模式。")
        if extra.get("retry"):
            self.start_analysis()

    def repair_model(self) -> None:
        """「設定」裡的「檢查並修復 AI 模型…」：使用者確認後才執行，可能會連網。"""
        if self.analysis_running() or self.organizing or self.model_task_running:
            messagebox.showinfo(APP_NAME, "請等目前的工作結束後再試。")
            return
        if not messagebox.askyesno(
                APP_NAME,
                "要檢查並修復 AI 模型嗎？\n\n"
                "・程式會重新計算每個模型檔的雜湊（幾秒到一分鐘）\n"
                "・發現缺少或損壞的檔案時，會連到 huggingface.co 重新下載那些檔案（最多數 GB）\n"
                "・檔案都正確的話不會連網\n・你的照片與影片不會上傳"):
            return
        self.classifier = None  # 放開模型檔，才換得掉
        choice = self.settings["model"]
        self._start_model_task("正在檢查 AI 模型⋯", lambda progress: self.model_repair_func(choice), "model_repaired")

    def _model_repair_done(self, result, error, extra) -> None:
        self._model_task_finished()
        if error:
            self.status_var.set("AI 模型修復失敗。")
            show_problem(self.root, "AI 模型修復失敗", "沒有修復成功。請確認網路連線後再試一次。", error)
            return
        label, problems, fetched = result
        if not problems:
            text = f"AI 模型「{label}」的每個檔案都正確，沒有連網，也不需要修復。"
        else:
            text = (f"AI 模型「{label}」發現 {len(problems)} 個問題：\n　" + "\n　".join(problems[:6])
                    + f"\n\n已重新下載並核對：{'、'.join(fetched)}")
        self.status_var.set("AI 模型檢查完成。")
        messagebox.showinfo(APP_NAME, text)

    def _eta_text(self, done: int, total: int) -> str:
        """估計剩餘時間。從第一個進度開始算；樣本太少或剛開始時不顯示（估不準比不顯示更糟）。"""
        now = time.monotonic()
        start = getattr(self, "_eta_start", None)
        if start is None or done < start[1]:
            self._eta_start = start = (now, done)
        elapsed, processed = now - start[0], done - start[1]
        if elapsed < 5 or processed < 5 or done >= total:
            return ""
        return "　" + format_remaining(elapsed / processed * (total - done))

    def _progress_indeterminate(self) -> None:
        self.progress.configure(mode="indeterminate")
        self.progress.start(14)

    def _progress_value(self, done: int, total: int) -> None:
        self.progress.stop()
        self.progress.configure(mode="determinate", maximum=max(1, total), value=done)

    def _collect_garbage(self) -> None:
        """只在主執行緒回收循環參照。

        Tk 物件（例如關掉的對話框裡的 StringVar）若在背景執行緒被回收，整個程式會當掉
        （Tcl_AsyncDelete），所以 main() 關掉自動回收，改成在這裡定期回收。
        """
        gc.collect()
        self.root.after(GC_INTERVAL_MS, self._collect_garbage)

    def _poll_queue(self) -> None:
        try:
            self._drain_queue()
        finally:  # 就算處理訊息時出錯，也要繼續接收背景工作的訊息
            self.root.after(100, self._poll_queue)

    def _drain_queue(self) -> None:
        changed = refresh_detail = False
        for _ in range(500):
            try:
                msg = self.queue.get_nowait()
            except queue.Empty:
                break
            kind = msg[0]
            if kind not in NO_RUN_ID and msg[1] != self._run_id:
                continue  # 上一輪留下來的訊息
            args = msg[1:] if kind in NO_RUN_ID else msg[2:]
            try:
                result = self._handle_message(kind, *args)
            except Exception:  # noqa: BLE001 - 一則訊息出錯不影響其他訊息
                self.log_error(traceback.format_exc())
                continue
            if result == "item":
                changed = True
            elif result == "current":
                changed = refresh_detail = True
        if changed:
            self.update_counts()
            if self.step == 2:
                if refresh_detail and self.current is not None:
                    self.on_select()
                self._auto_select()

    def _handle_message(self, kind: str, *args):
        if kind == "status":
            self.status_var.set(args[0])
            if "載入 AI 模型" in args[0]:
                self._progress_indeterminate()
        elif kind == "scanned":
            self._set_items([Item(p, media_kind(p) or "image") for p in args[0]])
            for item in self.items:
                item.watcher = self._decision_changed  # 之後你的每個決定都立刻寫進工作資料庫
            self.refresh_tree()
            self._refresh_nav()
        elif kind == "item":
            index, result = args
            item = self.items[index]
            if result.decision_epoch is not None and self.store is not None:
                result.chosen = self.store.renamed(result.chosen, result.decision_epoch)  # 讀到之後又改過名
                if result.status == CONFIRMED and result.chosen not in {c.name for c in self.categories}:
                    result.status, result.chosen = PENDING, None  # 辨識途中那個分類被刪掉了
            item.merge_analysis(result)  # 保留使用者在辨識完成前就做的確認／略過
            self.preview_cache.pop(item.uid, None)
            self.update_row(index)
            if not self._auto_switch:
                self._auto_switch = True
                if self.step == 1:
                    self.show_step(2)
            return "current" if index == self.current else "item"
        elif kind == "progress":
            done, total = args
            self._progress = (done, total)
            self._progress_value(done, total)
            if self.organizing:
                self.status_var.set(f"正在複製檔案⋯（{done}／{total}）")
            elif self._analysis_active:
                self.page2.analysis_var.set(f"辨識中：{done}／{total}{self._eta_text(done, total)}")
        elif kind == "done":
            self._finish_worker(args[0])
            self._schedule_learning()  # 上次保存的決定剛套回來：用它們重看其餘的檔案
        elif kind == "organized":
            self._finish_organize(*args)
        elif kind in ("undone", "removed"):
            self._finish_log_task(kind, args[0])
        elif kind == "folder":
            token, stats, error = args
            if token == self._folder_token:
                self.stats, self.stats_error = stats, error
                self._update_page1()
        elif kind == "model_needed":
            preset, problems, size = args
            self._finish_worker("還沒有可用的 AI 模型，沒有開始辨識。")
            self.root.after(0, lambda: self._ask_model_download(preset, problems, size))
        elif kind == "model_downloaded":
            self._model_task_done(*args)
        elif kind == "model_repaired":
            self._model_repair_done(*args)
        elif kind == "model":
            choice, status = args
            if choice == self.settings["model"]:
                self.model_note = status
                self._update_page1()
        elif kind == "viewer":
            vid, img, error = args
            viewer = self._viewers.get(vid)
            if viewer is not None:
                try:
                    viewer.set_image(img, error)
                except tk.TclError:
                    pass
        elif kind == "preview":
            uid, img = args
            self._preview_loading.discard(uid)
            if img is not None:
                self._cache_preview(uid, img)
            if self.current is not None and self.current < len(self.items) and self.items[self.current].uid == uid:
                self._render_preview_image()
        elif kind == "error":
            message, details = args
            was_organizing = self.organizing
            self.organizing = False
            self.status_bar.show_progress(False)
            if self._analysis_active:
                self._finish_worker("發生錯誤：" + message)
            if was_organizing:
                self._set_busy(False)
            self.log_error(details)
            self.root.after(0, lambda: self._show_error(message, details))
        return None

    def _finish_worker(self, message: str) -> None:
        self._analysis_active = False
        self.status_var.set(message)
        self.status_bar.show_progress(self.organizing)
        self.page2.analysis_var.set(message)
        self.page2.show_toolbar(False)
        if not self.items:
            self.page1.show_notice(message)
        reverted = 0
        if self.needs_rescore and self.classifier is not None:
            self.needs_rescore = False
            reverted = self._rescore()
        self.refresh_tree()
        self._auto_select()
        self._update_page1()
        self._refresh_nav()
        if reverted:
            messagebox.showinfo(APP_NAME, f"有 {reverted} 個已確認的項目，因為分類被刪除而改回「待確認」。")

    # ------------------------------------------------------------------ 步驟 3：預覽整理結果
    def schedule_plan(self) -> None:
        if self.step != 3:
            return
        if self._plan_job:
            self.root.after_cancel(self._plan_job)
        self._plan_job = self.root.after(250, self.refresh_plan)

    def _rename_settings(self) -> tuple[bool, str, str | None]:
        """回傳 (是否重新命名, 樣式, 問題說明)。"""
        mode = self.rename_mode_var.get()
        if mode == "keep":
            return False, "{分類}_{序號}", None
        if mode == "custom":
            pattern = self.pattern_var.get().strip()
            return True, pattern, None if pattern else "請輸入自訂的檔名格式，或改選其他命名方式。"
        return True, RENAME_MODES[mode][1] or "{分類}_{序號}", None

    def _compute_plan(self) -> Plan:
        output = self.output_dir()
        source = self._base_dir() or self.source_dir()
        entries = []
        low_count = 0
        manual, unsure = set(), set()  # 你指定的／AI 沒把握而放到「未分類」的（原檔路徑）
        for it in self.items:
            category, low = planned_category(it, self.categories, self.settings["confidence_threshold"],
                                             self.similarity_floor(), self.low_mode_var.get(), UNSORTED_NAME)
            low_count += low
            if not category:
                continue
            try:
                date = it.date or file_date(it.path)
            except OSError:  # 檔案已不在：執行時會回報
                date = datetime.now()
            path = it.path.absolute()
            entries.append((path, category, date))
            if it.status == CONFIRMED:
                manual.add(path)
            elif low and category == UNSORTED_NAME:
                unsure.add(path)
        plan = Plan([], source, output, pending_count=low_count)
        if _same_folder(output, source):
            plan.problem = ("輸出資料夾不能就是來源資料夾：分類資料夾會跟原檔混在一起，下次辨識還會把整理好的複本再分一次。"
                            "請選另一個資料夾（預設是來源資料夾裡的「已分類」）。")
            return plan
        rename, pattern, problem = self._rename_settings()
        if problem:
            plan.problem = problem
            return plan
        if not entries:
            return plan
        # 檔案大小與修改時間在辨識時就記下來了（fingerprint），預覽時不用每個檔案再問一次磁碟；沒有的才問
        known = {os.path.normcase(str(it.path.absolute())): it.fingerprint for it in self.items if it.fingerprint}
        try:
            plan.ops = plan_operations(entries, output, rename=rename, pattern=pattern, fingerprints=known)
        except (OSError, RuntimeError) as exc:
            plan.problem = f"無法規劃整理方式：{exc}"
            return plan
        for op in plan.ops:
            if op.existing is not None:
                continue
            plan.manual_count += op.src in manual
            plan.unsorted_count += op.src in unsure
            fingerprint = known.get(os.path.normcase(str(op.src)))
            if fingerprint is not None:
                size = fingerprint[0]
            else:
                try:
                    size = op.src.stat().st_size
                except OSError:
                    size = 0
            plan.total_bytes += size
        plan.problem = free_space_problem(plan.ops, plan.total_bytes)
        return plan

    def refresh_plan(self) -> None:
        self._plan_job = None
        if self.step != 3:
            return
        p = self.page3
        plan = self._compute_plan()
        self.plan = plan
        total = len(plan.ops)
        already = plan.existing_count()
        n = total - already  # 真的會複製的
        c = Counter(item.status for item in self.items)
        p.pattern_entry.state(["!disabled"] if self.rename_mode_var.get() == "custom" and not self.organizing
                              else ["disabled"])
        ai = n - plan.manual_count - plan.unsorted_count
        p.summary_var.set("" if already and not n else f"會複製 {n:,} 個檔案到分類資料夾：AI 分好的 {ai:,} 個、你指定的 {plan.manual_count:,} 個"
                          + (f"、AI 沒把握而放到「{UNSORTED_NAME}」的 {plan.unsorted_count:,} 個" if plan.unsorted_count else "")
                          + "。")
        p.summary_var.set(p.summary_var.get()
                          + (f"{'另外' if n else '沒有新的檔案。這'} {already:,} 個看起來以前已經整理過：開始後會逐一核對內容，相同的不再複製，不同的才複製。" if already else ""))
        unanalyzed = sum(1 for it in self.items if it.status == PENDING and not it.analyzed)
        mode = self.low_mode_var.get()
        left = [text for text in (f"已略過 {c[SKIPPED]} 個" if c[SKIPPED] else "",
                                  f"讀取失敗 {c[ERROR]} 個" if c[ERROR] else "",
                                  f"沒辨識到 {unanalyzed} 個" if unanalyzed else "",
                                  f"AI 沒把握而這次不整理 {plan.pending_count} 個" if mode == "leave" and plan.pending_count
                                  else "") if text]
        p.excluded_var.set(("不會整理：" + "、".join(left) + "。") if left else "")
        if plan.pending_count:
            p.low_var.set(f"AI 沒把握、你也沒改的 {plan.pending_count:,} 個檔案要怎麼處理？")
            if not p.low_frame.winfo_ismapped():
                p.low_frame.pack(fill="x", pady=(self.px(4), 0))
        else:
            p.low_frame.pack_forget()

        categories = Counter(op.category for op in plan.ops)
        shown = "、".join(f"{name} {count} 個" for name, count in categories.most_common(10))
        if len(categories) > 10:
            shown += f"…等 {len(categories)} 個分類"
        p.counts_var.set(f"共 {total} 個檔案，分成 {len(categories)} 個分類資料夾：{shown}" if total else "目前沒有要整理的檔案。")
        p.tree.delete(*p.tree.get_children())
        for op in plan.ops[:MAX_PLAN_ROWS]:
            target = (f"{op.dst.parent.name}\\{op.dst.name}" if op.existing is None
                      else f"（已經有了，內容相同就不再複製）{op.existing.parent.name}\\{op.existing.name}")
            p.tree.insert("", "end", values=(op.src.name, target))
        p.tree_note_var.set(f"只顯示前 {MAX_PLAN_ROWS} 個，共 {total} 個。" if total > MAX_PLAN_ROWS else "")

        free = self._free_space(plan)
        p.space_var.set(f"實際輸出位置：{plan.output}\n需要空間：{_fmt_size(plan.total_bytes)}"
                        + (f"　輸出位置剩餘：{_fmt_size(free)}" if free is not None else ""))
        p.show_problem(plan.problem or "")
        ok = bool(total) and not plan.problem and not self.organizing
        p.copy_btn.configure(text=f"開始複製 {n:,} 個檔案" if n
                             else f"核對 {already:,} 個已整理的檔案" if already else "開始複製")
        if not self.organizing:
            p.copy_btn.state(["!disabled"] if ok else ["disabled"])
        p.hint_var.set(f"會複製到：{plan.output}　原檔不會被更動。" if ok else
                       ("請先處理上面紅色的問題。" if plan.problem else "沒有要整理的檔案。"))

    @staticmethod
    def _free_space(plan: Plan) -> int | None:
        target = plan.output
        while not target.exists() and target.parent != target:
            target = target.parent
        try:
            return shutil.disk_usage(target).free
        except OSError:
            return None

    # ------------------------------------------------------------------ 複製
    def toggle_copy(self) -> None:
        if self.organizing:
            if not self._just_started():
                self.request_stop_copy()
        else:
            self.start_copy()
            if self.organizing:
                self._started_at = time.monotonic()

    def request_stop_copy(self) -> None:
        self.copy_stop.set()
        self.status_var.set("正在停止：會先完成目前這個檔案，已複製好的都會保留。")
        self.page3.copy_btn.state(["disabled"])
        self.page4.retry_btn.state(["disabled"])

    def start_copy(self) -> None:
        if self.analysis_running() or self.organizing:
            return
        self.refresh_plan()
        plan = self.plan
        if plan is None or not plan.ops or plan.problem:
            return
        self.settings.update(output_dir=self._output_setting(), rename_mode=self.rename_mode_var.get(),
                             rename_pattern=self.pattern_var.get().strip() or self.settings["rename_pattern"])
        try:
            save_settings(self.settings)
        except OSError:
            pass
        self.run_info = RunInfo(list(plan.ops), plan.source, plan.output)
        self._begin_copy(self.run_info.ops, None)

    def _output_setting(self) -> str:
        text = self.output_var.get().strip()
        default = self._default_output()
        return "" if default is not None and text == str(default) else text

    def toggle_retry(self) -> None:
        if self.organizing:
            if not self._just_started():
                self.request_stop_copy()
        else:
            self.retry_remaining()
            if self.organizing:
                self._started_at = time.monotonic()

    def retry_remaining(self) -> None:
        info = self.run_info
        if info is None or self.organizing or self.analysis_running():
            return
        ops = self._current_ops_for(info.remaining_ops())
        info = self.run_info  # 輸出資料夾改過時，_current_ops_for 會換成新的一次整理
        if ops:
            append = info.log_path if info.log_path is not None and info.log_path.exists() else None
            self._begin_copy(ops, append)
        else:
            self.render_done()  # 剩下的都被你略過了：沒有要重試的

    def _current_ops_for(self, remaining: list[PlannedOp]) -> list[PlannedOp]:
        """重試時用「現在」的分類重新決定目的地：失敗之後回去改過分類、略過的檔案，不能照舊的計畫複製。
        還沒複製成功的檔案裡，現在的計畫不包含的（被略過了）就不複製；計畫算不出來時維持原本的。"""
        wanted = {os.path.normcase(str(op.src)) for op in remaining}
        plan = self._compute_plan()
        moved = self.run_info is not None and not _same_folder(plan.output, self.run_info.output)
        if plan.problem and moved:  # 新選的輸出資料夾不能用：回第 3 步說明原因，不能默默複製到舊的地方
            self.show_step(3)
            return []
        if plan.problem:
            return remaining
        ops = [op for op in plan.ops if os.path.normcase(str(op.src)) in wanted]
        info = self.run_info
        if info is not None:
            # 這次整理剛建立的複本屬於別的原檔（來源裡有內容相同的檔案時），不能拿來當作「已經整理過」
            ops = [replace(op, existing=None if op.existing in info.taken else op.existing,
                           candidates=tuple(c for c in op.candidates if c not in info.taken)) for op in ops]
            if moved and ops:
                # 一份整理紀錄只對應一個輸出資料夾（移除複本、處理原檔都靠它判斷範圍），所以改過之後要另開一份
                self.run_info = RunInfo(ops, plan.source, plan.output, taken=set(info.taken),
                                        earlier=list(info.earlier))
                if info.done:
                    self.run_info.earlier.append(
                        f"輸出資料夾改過了，所以這次另開一份整理紀錄。之前已複製的 {info.done} 個在 {info.output}，"
                        "要處理那些檔案請到「整理紀錄」選之前那一份")
                return ops
            keep = [op for op in info.ops if str(op.src) in info.done_sources]
            info.ops = keep + ops  # 「完成」頁與之後的重試都以新的計畫為準
            left = {str(op.src) for op in ops}
            info.failures = {key: value for key, value in info.failures.items() if key in left}  # 後來略過的不算失敗
        return ops

    def _begin_copy(self, ops: list[PlannedOp], append_to: Path | None) -> None:
        info = self.run_info
        assert info is not None
        self.copy_stop = threading.Event()
        self.organizing = True
        self._run_id += 1
        self.status_var.set("正在複製檔案⋯")
        self.status_bar.show_progress(True)
        self._progress_value(0, len(ops))
        self._set_busy(True)
        for button, text in ((self.page3.copy_btn, "完成目前檔案後停止"), (self.page4.retry_btn, "完成目前檔案後停止")):
            button.configure(text=text)
            button.state(["!disabled"])
        threading.Thread(target=self._organize_worker, daemon=True, args=(
            self._run_id, ops, info.source, info.output, self.copy_stop, append_to, self.log_dir())).start()

    def _organize_worker(self, run_id: int, ops, source_dir: Path, output_dir: Path, stop_event, append_to,
                         log_dir: Path) -> None:
        try:
            result = execute(ops, log_dir, source_dir=source_dir, output_dir=output_dir, stop_event=stop_event,
                             append_to=append_to,
                             on_progress=lambda i, n: self.queue.put(("progress", run_id, i, n)))
            self.queue.put(("organized", run_id, ops, result))
        except Exception as exc:  # noqa: BLE001
            self.queue.put(("error", run_id, f"{type(exc).__name__}: {exc}", traceback.format_exc()))

    def _finish_organize(self, ops, result) -> None:
        info = self.run_info
        assert info is not None
        done = {str(src) for src in result.done_sources}
        done |= {str(src) for src in result.already}
        info.done += result.done
        info.already += len(result.already)
        info.done_sources |= done
        info.taken |= {*result.created, *result.matched}
        for src, message in result.errors:
            info.failures[str(src)] = (src, message)
        for key in done:
            info.failures.pop(key, None)
        info.warnings += result.warnings
        if result.log_path is not None:
            info.log_path = result.log_path
        info.stopped, info.aborted = result.stopped, result.aborted
        self.organizing = False
        self.status_bar.show_progress(False)
        self._set_items([it for it in self.items if str(it.path.absolute()) not in done])
        self.refresh_tree()
        self._set_busy(False)
        self.status_var.set(f"複製完成：{info.done} 個檔案 → {info.output}")
        self.show_step(4)

    # ------------------------------------------------------------------ 步驟 4：完成
    @staticmethod
    def _continue_text(unattempted: int, unchecked: int) -> str:
        return f"繼續複製剩下的 {unattempted} 個" if unattempted else f"繼續核對剩下的 {unchecked} 個"

    def render_done(self) -> None:
        info = self.run_info
        p = self.page4
        if info is None:
            return
        failed = len(info.failures)
        waiting = [op for op in info.remaining_ops() if str(op.src) not in info.failures]
        unchecked = sum(op.existing is not None for op in waiting)  # 看起來以前整理過、還沒核對的：多半不用複製
        unattempted = len(waiting) - unchecked
        total = info.done + failed + unattempted  # 要複製的總數（不含以前整理過的）
        remaining = failed + len(waiting)
        if info.aborted:
            p.set_banner("danger", "整理中途停止",
                         f"紀錄檔無法寫入，為了安全已停止。已複製 {info.done} 個檔案；原檔都還在原位。")
        elif not failed and not waiting and not info.done and not info.already:
            p.set_banner("ok", "沒有要複製的檔案", "剩下的檔案都被略過了，原檔都還在原位。")
        elif not failed and not waiting and not info.done:
            p.set_banner("ok", f"沒有需要複製的檔案：{info.already} 個以前都整理過了",
                         f"已逐一核對，分類資料夾裡的複本跟原檔完全相同：{info.output}")
        elif not failed and not waiting:
            p.set_banner("ok", f"完成：已複製 {info.done} 個檔案",
                         f"原檔都還在原位，複本放在分類資料夾裡：{info.output}")
        elif info.stopped and not failed:
            button = self._continue_text(unattempted, unchecked)
            p.set_banner("warn", f"已停止：已複製 {info.done}／{total} 個",
                         (f"還有 {unattempted} 個還沒複製。" if unattempted else "要複製的都複製好了。")
                         + (f"另有 {unchecked} 個看起來以前整理過，還沒核對。" if unchecked else "")
                         + f"可以按「{button}」，已複製好的不會重做。")
        else:
            p.set_banner("warn", f"部分完成：已複製 {info.done}／{total} 個，{failed} 個失敗",
                         "失敗的檔案都沒有被更動。處理原因之後可以按「重試」，已複製好的不會重做。")
        lines = [f"複製成功：{info.done} 個"]
        if info.already:
            lines.append(f"以前已經整理過、內容相同，沒有再複製：{info.already} 個"
                         "（要處理那些檔案，請到「整理紀錄」找當時那一份；找不到的話本程式無法處理，需要自己移除）")
        if failed:
            lines.append(f"失敗：{failed} 個")
        if unattempted:
            lines.append(f"還沒複製：{unattempted} 個")
        if unchecked:
            lines.append(f"看起來以前整理過、還沒核對：{unchecked} 個")
        lines.append(f"輸出位置：{info.output}")
        if info.log_path is not None:
            lines.append(f"整理紀錄：{info.log_path.name}（之後可用來移除複本或處理原檔）")
        lines += [f"注意：{text}" for text in info.earlier]
        if info.warnings:
            lines.append("注意：" + "；".join(info.warnings[:8]))
        p.result_var.set("\n".join(lines))

        p.fail_tree.delete(*p.fail_tree.get_children())
        if failed or waiting:
            for i, (src, message) in enumerate(info.failures.values()):
                p.fail_tree.insert("", "end", iid=str(i), values=(src.name, message.split("（詳細：")[0]))
            p.fail_hint_var.set("選一列可以查看技術細節（回報問題時才需要）。" if failed else "")
            p.retry_btn.configure(text=f"重試失敗的 {remaining} 個" if failed
                                  else self._continue_text(unattempted, unchecked))
            p.retry_btn.state(["disabled"] if self.organizing else ["!disabled"])
            p.fail_card.pack(fill="x", pady=(0, self.px(12)), after=p.result)
        else:
            p.fail_card.pack_forget()
        self._details_reset()

        has_log = info.log_path is not None and info.log_path.exists() and info.done > 0
        p.remove_btn.state(["!disabled"] if has_log and not self.organizing else ["disabled"])
        p.open_btn.state(["disabled"] if self.organizing else ["!disabled"])
        if self.items and not self.organizing:
            p.back_btn.configure(text=f"回到檢查分類（還有 {len(self.items)} 個檔案）")
            p.back_btn.pack(side="left", padx=(self.px(8), 0))
        else:
            p.back_btn.pack_forget()

    def _details_reset(self) -> None:
        p = self.page4
        p.details_text.pack_forget()
        p.details_shown = False
        p.details_btn.configure(text="顯示技術細節")

    def on_fail_select(self, _event=None) -> None:
        info, p = self.run_info, self.page4
        selection = p.fail_tree.selection()
        if info is None or not selection:
            return
        entries = list(info.failures.values())
        index = int(selection[0])
        if index < len(entries):
            src, message = entries[index]
            p.details_text.configure(state="normal")
            p.details_text.delete("1.0", "end")
            p.details_text.insert("1.0", f"{src}\n{message}")
            p.details_text.configure(state="disabled")

    def toggle_fail_details(self) -> None:
        p = self.page4
        p.details_shown = not p.details_shown
        if p.details_shown:
            p.details_text.pack(fill="x", pady=(self.px(8), 0))
            p.details_btn.configure(text="隱藏技術細節")
            if not p.fail_tree.selection() and p.fail_tree.get_children():
                p.fail_tree.selection_set(p.fail_tree.get_children()[0])
            self.on_fail_select()
        else:
            self._details_reset()

    def open_folder(self, path: str | Path) -> None:
        try:
            open_in_file_manager(Path(path))
        except OSError as exc:
            show_problem(self._dialog_parent(), "無法開啟這個資料夾。", f"請自己用檔案總管前往：{path}", str(exc))

    def open_output(self) -> None:
        if self.run_info is not None:
            self.open_folder(self.run_info.output)

    def start_over(self) -> None:
        if self.organizing:
            return
        if self.items and not messagebox.askyesno(
            APP_NAME, f"還有 {len(self.items)} 個檔案沒有整理，離開後這些確認結果會清除。\n要整理其他資料夾嗎？"
        ):
            return
        self._set_items([])
        self.run_info = None
        self.plan = None
        self.session_source = None
        self.refresh_tree()
        self.page1.show_notice("")
        self.show_step(1)
        self.refresh_folder_stats()

    def remove_originals_here(self) -> None:
        info = self.run_info
        if info is not None and info.log_path is not None and info.log_path.exists():
            self.remove_originals_log(info.log_path)

    # ------------------------------------------------------------------ 整理紀錄：移除複本、處理原檔
    def log_dir(self) -> Path:
        return LOG_DIR

    def _dialog_parent(self):
        win = self.records_win
        if win is not None:
            try:
                if win.winfo_exists():
                    return win
            except tk.TclError:
                pass
        return self.root

    def open_records(self) -> None:
        if self.organizing:
            self.status_var.set("正在處理檔案，完成後才能開啟整理紀錄。")
            return
        win = self.records_win
        try:
            if win is not None and win.winfo_exists():
                win.lift()
                win.refresh()
                return
        except tk.TclError:
            pass
        self.records_win = RecordsDialog(self.root, self.log_dir, self.undo_log, self.remove_originals_log,
                                         self.open_folder, self.set_aside)

    def set_aside(self, path: Path) -> None:
        parent = self._dialog_parent()
        if not messagebox.askyesno(
            APP_NAME,
            f"要把整理紀錄「{Path(path).name}」移到旁邊嗎？\n會改名為「無法讀取_…」，內容保留；檔案本身都不會被更動。",
            parent=parent,
        ):
            return
        try:
            set_aside_log(Path(path))
        except OSError as exc:
            show_problem(parent, "無法移動這份紀錄。", "請確認紀錄檔沒有被其他程式開啟。", str(exc))

    def _review_log(self, path: Path, mode: str):
        """讀取紀錄、預檢，並讓使用者看過完整清單後確認。回傳確認過的紀錄快照，取消或不能處理回傳 None。"""
        parent = self._dialog_parent()
        if self.organizing or self.analysis_running():
            messagebox.showinfo(APP_NAME, "正在處理其他檔案，請等它完成後再操作。", parent=parent)
            return None
        try:
            snap = snapshot_log(Path(path))
        except (OSError, ValueError) as exc:
            show_problem(parent, "無法讀取這份整理紀錄。",
                         "可以在「整理紀錄」選這一份，按「移到旁邊」，再處理其他紀錄。檔案本身都不會被更動。", str(exc))
            return None
        if not snap.rows:
            messagebox.showinfo(APP_NAME, "這份紀錄裡沒有可以處理的項目（可能是空的或只寫了一半）。"
                                          "可以在「整理紀錄」按「移到旁邊」。", parent=parent)
            return None
        classified = classify_rows(snap.rows, mode)
        active = [row for row, note in classified if note is None]
        kept = len(classified) - len(active)
        source, output = log_roots(snap.rows)
        if not active:
            reasons = "\n".join(sorted({note for _, note in classified if note})[:6])
            messagebox.showinfo(APP_NAME, f"這份紀錄裡沒有符合條件、可以處理的檔案。\n\n{reasons}", parent=parent)
            return None
        when = datetime.fromtimestamp(Path(path).stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        key = "新路徑" if mode == "undo" else "原始路徑"
        base = output if mode == "undo" else source
        lines = []
        for row, note in classified:
            target = Path(row[key])
            try:
                name = str(target.relative_to(base))
            except ValueError:
                name = str(target)
            lines.append(name if note is None else f"{name}　（{note}）")
        if mode == "undo":
            head = (f"要移除 {when} 這次整理建立的複本嗎？\n來源資料夾：{display_path(source)}\n輸出資料夾：{display_path(output)}\n\n"
                    f"會處理 {len(active)} 個複本（移到資源回收筒），\n原檔不會被動到。")
            ok_text, list_title = "移除這次建立的複本", "會移除的複本（含不處理的原因）"
        else:
            head = (f"要把 {when} 整理的原檔移到資源回收筒嗎？\n來源資料夾：{display_path(source)}\n輸出資料夾：{display_path(output)}\n\n"
                    f"會處理 {len(active)} 個原檔。\n"
                    "・只有跟複本內容完全相同的原檔才會移除，而且可以從資源回收筒救回\n"
                    "・資源回收筒裡的檔名會多一個「(整理前)」標記，還原後改回即可\n"
                    "・移除之後，這次整理就不能再用「移除這次建立的複本」還原\n"
                    "・建議先打開輸出資料夾確認結果")
            ok_text, list_title = "將原檔移到回收筒", "會移到資源回收筒的原檔（含不處理的原因）"
        if kept:
            head += f"\n\n另有 {kept} 個不符合條件，會保留不動。"
        warning = None
        current = self.folder_var.get().strip()
        if current and not _same_folder(source, current):
            warning = (f"這份紀錄的來源資料夾（{source}）跟你目前選擇的資料夾（{current}）不同。"
                       "請確認清單中的檔案就是你要處理的。")
        if not confirm_with_list(parent, APP_NAME, head, lines, ok_text, warning=warning, danger=True,
                                 list_title=list_title):
            return None
        return snap

    def undo_log(self, path: Path) -> None:
        snap = self._review_log(path, "undo")
        if snap is not None:
            self._start_log_task(snap, undo, "undone", "正在移除複本⋯")

    def remove_originals_log(self, path: Path) -> None:
        snap = self._review_log(path, "remove")
        if snap is not None:
            self._start_log_task(snap, remove_originals, "removed", "正在把原檔移到資源回收筒⋯")

    def _start_log_task(self, snap, func, kind: str, status: str) -> None:
        self.organizing = True
        self._run_id += 1
        self.status_var.set(status)
        self.status_bar.show_progress(True)
        self._progress_indeterminate()
        self._set_busy(True)
        threading.Thread(target=self._log_worker, daemon=True, args=(self._run_id, snap, func, kind)).start()

    def _log_worker(self, run_id: int, snap, func, kind: str) -> None:
        """在背景執行「移除複本」或「移除原檔」；只執行使用者確認過的那一份紀錄內容。"""
        try:
            self.queue.put((kind, run_id, func(snap.path, expected_digest=snap.digest)))
        except Exception as exc:  # noqa: BLE001
            self.queue.put(("error", run_id, str(exc) if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}",
                            traceback.format_exc()))

    def _finish_log_task(self, kind: str, result) -> None:
        self.organizing = False
        self.status_bar.show_progress(False)
        self._set_busy(False)
        if kind == "undone":
            self.status_var.set(f"已移除 {result.done} 個複本")
            title = f"已移除 {result.done} 個複本，原檔都在原位。"
            hint = "再開啟一次「整理紀錄」重試這些檔案"
        else:
            self.status_var.set(f"已把 {result.done} 個原檔移到資源回收筒")
            title = f"已把 {result.done} 個原檔移到資源回收筒（可從資源回收筒救回）。"
            hint = "這些原檔都沒有被移除；排除原因後可以再試一次"
        message = title
        if result.warnings:
            message += "\n\n注意：\n" + "\n".join(result.warnings[:8])
        if result.errors:
            message += (f"\n\n{len(result.errors)} 個失敗（{hint}）：\n"
                        + "\n".join(f"{p.name}：{e}" for p, e in result.errors[:8]))
        win = self._dialog_parent()
        messagebox.showinfo(APP_NAME, message, parent=win)
        if self.records_win is not None:
            try:
                if self.records_win.winfo_exists():
                    self.records_win.refresh()
            except tk.TclError:
                pass
        self._refresh_step_controls()

    # ------------------------------------------------------------------ 其他
    def log_error(self, text: str) -> None:
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            log = LOG_DIR / "error.log"
            try:
                if log.stat().st_size > ERROR_LOG_LIMIT:  # 不讓它無限長大：超過就把舊的留成一份 .1
                    os.replace(log, log.with_name("error.log.1"))
            except OSError:
                pass
            with open(log, "a", encoding="utf-8", errors="backslashreplace") as f:
                f.write(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}]\n{text}\n")
        except OSError:
            pass

    def _show_error(self, message: str, details: str = "") -> None:
        """同一時間只顯示一個錯誤視窗，避免錯誤視窗一直疊出來。"""
        if self._error_dialog_open:
            self.status_var.set(message.replace("\n", " ")[:200])
            return
        self._error_dialog_open = True
        try:
            show_problem(self._dialog_parent(), f"發生問題：{message}",
                         f"詳細內容已記錄在：{LOG_DIR / 'error.log'}\n如果需要回報問題，請附上這個檔案。", details)
        finally:
            self._error_dialog_open = False

    def on_tk_error(self, exc_type, exc, tb) -> None:
        details = "".join(traceback.format_exception(exc_type, exc, tb))
        self.log_error(details)
        self._show_error(f"程式發生非預期的錯誤（{exc}）", details)

    def shutdown(self) -> None:
        """關閉前取消所有排程中的工作（避免視窗銷毀後還有計時器在跑）。"""
        self.stop_event.set()
        if self.store is not None:
            worker = getattr(self, "worker", None)
            if worker is not None and worker.is_alive():
                worker.join(timeout=2)  # 讓辨識中的那一批寫完再關資料庫（最多等 2 秒，不讓視窗卡著關不掉）
            self.store.save_unsaved()
            self.store.close()
        try:
            for job in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                self.root.after_cancel(job)
        except tk.TclError:
            pass

    def on_close(self) -> None:
        if self.organizing:
            messagebox.showinfo(APP_NAME, "正在處理檔案，請等待完成後再關閉程式。")
            return
        if self.model_task_running and not messagebox.askyesno(
                APP_NAME, "正在下載或檢查 AI 模型。現在關閉的話這次的下載會中斷，下次要重新下載還沒完成的檔案。\n\n確定要關閉嗎？"):
            return
        if self.store is not None and not self.store.save_unsaved() and not messagebox.askyesno(
                APP_NAME, "你改過的分類還沒能存到磁碟（磁碟可能滿了，或檔案被其他程式鎖住）。\n\n現在關閉的話，這些修改會遺失；"
                          "如果剛改過分類的名稱，以前指定過的檔案下次可能會顯示成錯的分類，請重新檢查。\n\n"
                          "建議先按「否」，清出一些空間再關閉。仍然要關閉嗎？", icon="warning", default="no"):
            return
        self.stop_event.set()
        self.settings.update(
            last_folder=self.folder_var.get().strip(), include_subfolders=self.subfolders_var.get(),
            output_dir=self._output_setting(), rename_mode=self.rename_mode_var.get(),
            rename_pattern=self.pattern_var.get().strip() or self.settings["rename_pattern"],
        )
        try:
            save_settings(self.settings)
        except OSError:
            pass
        self.shutdown()
        self.root.destroy()


def _enable_windows_dpi_awareness() -> None:
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass


def make_root(attempts: int = 3, pause: float = 0.3) -> tk.Tk:
    """建立主視窗。Tk 啟動時要讀自己的幾十個腳本檔，偶爾會有一個讀不到（真的 Windows 與 Wine 的自動測試都遇過：
    「couldn't read file …/combobox.tcl」，檔案其實在，可能是防毒軟體正好在掃）。再試一次就好，所以最多試幾次。"""
    for attempt in range(attempts):
        try:
            return tk.Tk()
        except tk.TclError:
            if attempt == attempts - 1:
                raise
            time.sleep(pause)
    raise AssertionError("unreachable")


def main() -> None:
    _enable_windows_dpi_awareness()
    gc.disable()  # 循環參照改由主執行緒定期回收（見 App._collect_garbage）
    lock = acquire_app_lock()  # 同時只允許開一個視窗（也讓安裝程式知道程式正在執行）
    root = make_root()
    if lock is None:
        root.withdraw()
        messagebox.showinfo(APP_NAME, "AI 媒體分類器已經開著了（請看工作列）。")
        root.destroy()
        return
    netpolicy.install_network_guard()  # 第二道保護：離線時本行程任何對外連線都會被擋下
    App(root)
    root.mainloop()
    lock.close()
    # 背景還在讀檔的執行緒不必等它們結束（設定已在關閉視窗時儲存）
    if any(t.is_alive() for t in threading.enumerate() if t is not threading.main_thread()):
        sys.stdout.flush()
        os._exit(0)
