import ctypes
import math
import os
import queue
import sys
import tkinter as tk
from contextlib import contextmanager
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter import font as tkfont

import customtkinter as ctk
from PIL import Image

from app_config import AppConfigError, AppConfigStore
from downloader import InputRejected, RequestSettings
from merger import auto_find_ffmpeg
from task_engine import ExecutionRequest, TaskController


class SteamDeskApp:
    """只在主线程访问 Tk；执行事实由当前控制器拥有。"""

    def __init__(self):
        try:
            self.config_store = AppConfigStore()
        except AppConfigError as error:
            window = tk.Tk()
            window.withdraw()
            try:
                messagebox.showerror("配置错误", str(error), parent=window)
            finally:
                window.destroy()
            raise
        ctk.set_appearance_mode("light")
        ctk.set_default_color_theme("blue")
        self.root = ctk.CTk()
        self.root.title("流存台 · SteamDesk v1.1.1-20261227")
        self.root.geometry("1120x900")
        self.root.minsize(940, 680)
        self.root.configure(fg_color="#F3F5F7")
        self._contact_window = None
        self._contact_image = None
        self._contact_image_source = None
        self._contact_previous_focus = None
        self._queue = queue.Queue()
        self._controller = None
        self._snapshot = None

        self._preview_candidate = None
        self._preview_job = False
        self._closing = False
        self._dialog_open = False
        self._after_id = None
        self._variables = {}
        self._marked_groups = {}
        self._group_window = None
        self._group_tree = None
        self._group_binding = None
        self._inspect_selection = None
        self._open_groups_after_load = False
        self._task_action = None
        self._group_action_buttons = ()
        self._build_ui()
        self._apply_window_icon()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_queue()

    def _apply_window_icon(self):
        if os.name != "nt":
            return
        base = getattr(
            sys, "_MEIPASS",
            os.path.dirname(os.path.abspath(__file__)),
        )
        path = os.path.join(base, "assets", "SteamDesk.ico")
        try:
            # 明确传入 bitmap，让 CustomTkinter 识别用户指定的图标。
            self.root.iconbitmap(path)
        except tk.TclError as error:
            self._log_msg(
                f"[界面] 窗口图标加载失败：{path}\n{error}"
            )

    def run(self):
        # 在 Tk 开始处理窗口事件后设置，保留正常的还原窗口尺寸。
        self.root.after(0, lambda: self.root.state("zoomed"))
        self.root.mainloop()

    def _cfg(self, key):
        return self.config_store.get(key)

    def _variable(self, key, boolean=False):
        value = self._cfg(key)
        variable = tk.BooleanVar(value=value) if boolean else tk.StringVar(value=str(value))
        self._variables[key] = variable
        variable.trace_add("write", lambda *_, k=key, v=variable: self._save_var(k, v.get()))
        return variable

    COLORS = {
        "background": "#F3F5F7",
        "surface": "#FFFFFF",
        "field": "#F8FAFB",
        "border": "#DCE3E9",
        "text": "#293746",
        "muted": "#738191",
        "accent": "#59768F",
        "accent_hover": "#47647D",
        "soft": "#EAF0F5",
        "soft_hover": "#DDE7EF",
        "warning": "#886D65",
        "warning_hover": "#735B54",
    }
    FONT_FAMILY = "Microsoft YaHei UI"

    def _font(self, size=13, bold=False):
        return ctk.CTkFont(
            family=self.FONT_FAMILY,
            size=size,
            weight="bold" if bold else "normal",
        )

    def _button(self, parent, text, command, primary=False, width=106):
        colors = self.COLORS
        return ctk.CTkButton(
            parent,
            text=text,
            command=command,
            width=width,
            height=34,
            corner_radius=7,
            border_width=0 if primary else 1,
            border_color=colors["border"],
            fg_color=colors["accent"] if primary else colors["surface"],
            hover_color=colors["accent_hover"] if primary else colors["soft"],
            text_color="#FFFFFF" if primary else colors["text"],
            text_color_disabled="#A1ABB6",
            font=self._font(),
        )

    def _entry(self, parent, variable, **kwargs):
        colors = self.COLORS
        return ctk.CTkEntry(
            parent,
            textvariable=variable,
            height=32,
            corner_radius=6,
            border_width=1,
            border_color=colors["border"],
            fg_color=colors["field"],
            text_color=colors["text"],
            font=self._font(),
            **kwargs,
        )

    def _checkbox(self, parent, text, variable):
        colors = self.COLORS
        return ctk.CTkCheckBox(
            parent,
            text=text,
            variable=variable,
            height=28,
            checkbox_width=17,
            checkbox_height=17,
            corner_radius=4,
            border_width=2,
            border_color="#AAB8C5",
            fg_color=colors["accent"],
            hover_color=colors["accent_hover"],
            text_color=colors["text"],
            font=self._font(13),
        )

    def _configure_native_styles(self):
        # 表格继续使用成熟的 Treeview 交互，只统一其视觉表达。
        colors = self.COLORS
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            ".",
            font=(self.FONT_FAMILY, 10),
            background=colors["surface"],
            foreground=colors["text"],
        )
        style.configure("TFrame", background=colors["surface"])
        style.configure("TLabel", background=colors["surface"])
        # 基础视觉样式；每张表格的实际尺寸由所在窗口的 CTk
        # 测量控件驱动，不在启动时推算或冻结显示缩放。
        style.configure(
            "Treeview",
            background=colors["surface"],
            fieldbackground=colors["surface"],
            foreground=colors["text"],
            font=(self.FONT_FAMILY, -13),
            borderwidth=0,
            relief="flat",
            rowheight=36,
        )
        style.configure(
            "Treeview.Heading",
            background=colors["field"],
            foreground=colors["text"],
            font=(self.FONT_FAMILY, -13, "bold"),
            padding=(8, 8),
            relief="flat",
            borderwidth=0,
        )
        style.map(
            "Treeview",
            background=[("selected", colors["soft"])],
            foreground=[("selected", colors["accent_hover"])],
        )
        style.map(
            "Treeview.Heading",
            background=[("active", colors["soft"])],
        )
        style.configure(
            "Vertical.TScrollbar",
            background="#CBD5DE",
            troughcolor=colors["field"],
            borderwidth=0,
            arrowcolor=colors["muted"],
            relief="flat",
        )

    def _fit_group_columns(self, tree):
        """按实际字体及分组文字确定列宽，不由窗口宽度反推字号。"""
        style = ttk.Style(tree)
        style_name = tree.cget("style")
        body_font = tkfont.Font(
            root=tree, font=style.lookup(style_name, "font")
        )
        heading_font = tkfont.Font(
            root=tree, font=style.lookup(style_name + ".Heading", "font")
        )
        row_height = int(style.lookup(style_name, "rowheight"))
        padding = max(1, round(row_height / 36.0 * 20))
        column_names = tuple(tree["columns"])
        widths = [
            heading_font.measure(tree.heading(column, "text"))
            for column in column_names
        ]
        for row in tree.get_children():
            for index, value in enumerate(tree.item(row, "values")):
                widths[index] = max(
                    widths[index], body_font.measure(str(value))
                )
        # 标记切换后文字可能变化，提前保留所有现行线索文案的空间。
        mark_index = column_names.index("mark")
        widths[mark_index] = max(
            widths[mark_index],
            *(body_font.measure(text) for text in (
                "已标记插播", "短组，建议查看", "未标记",
            )),
        )
        for column, measured_width in zip(column_names, widths):
            width = measured_width + padding
            tree.column(column, width=width, minwidth=width)
        return sum(width + padding for width in widths)

    def _bind_table_scaling(self, tree, style_name, fit_group_columns=False):
        """让原生表格跟随同窗口 CTk 控件的实际像素尺寸。"""
        logical_probe_width = 100
        logical_font_size = 13
        logical_row_height = 36
        logical_heading_padding = 8
        columns = tuple(
            (
                column,
                int(tree.column(column, "width")),
                int(tree.column(column, "minwidth")),
            )
            for column in tree["columns"]
        )
        style = ttk.Style(tree)
        tree.configure(style=style_name)
        previous_width = None

        # 使用真实 CTk 控件取得框架已经应用的缩放结果。
        # 放置在可见区域之外，不占用表格的 grid/pack 布局。
        probe = ctk.CTkFrame(
            tree.master,
            width=logical_probe_width,
            height=1,
            corner_radius=0,
            border_width=0,
            fg_color=self.COLORS["surface"],
        )

        def apply_scale(event):
            nonlocal previous_width
            physical_width = event.width
            if (
                physical_width <= 1
                or physical_width == previous_width
                or not tree.winfo_exists()
            ):
                return
            previous_width = physical_width
            scale = physical_width / logical_probe_width
            font_pixels = max(1, round(logical_font_size * scale))
            row_pixels = max(1, round(logical_row_height * scale))
            padding_pixels = max(1, round(logical_heading_padding * scale))
            # 负字号表示物理像素，防止 Tk 再按排版点重复缩放。
            style.configure(
                style_name,
                font=(self.FONT_FAMILY, -font_pixels),
                rowheight=row_pixels,
            )
            style.configure(
                style_name + ".Heading",
                font=(self.FONT_FAMILY, -font_pixels, "bold"),
                padding=(padding_pixels, padding_pixels),
            )
            for column, width, minimum in columns:
                tree.column(
                    column,
                    width=max(1, round(width * scale)),
                    minwidth=max(1, round(minimum * scale)),
                )
            if fit_group_columns:
                self._fit_group_columns(tree)

        probe.bind("<Configure>", apply_scale, add="+")
        probe.place(x=-10000, y=-10000)

    def _build_ui(self):
        colors = self.COLORS
        self._configure_native_styles()

        self._detail_var = tk.StringVar(value="就绪｜尚未启动任务")
        self._detail_bar = ctk.CTkLabel(
            self.root, textvariable=self._detail_var, anchor="w",
            height=26, fg_color="#EAF0F4", text_color=colors["muted"],
            font=self._font(11), padx=12,
        )
        self._detail_bar.pack(side="bottom", fill="x")

        # 保留小窗口的完整访问能力；常规最大化窗口优先一页显示。
        body = ctk.CTkScrollableFrame(
            self.root, fg_color=colors["background"], corner_radius=0,
            scrollbar_button_color="#CCD6DF",
            scrollbar_button_hover_color="#AFBFCD",
        )
        body.pack(fill="both", expand=True, padx=10, pady=(4, 6))
        body.grid_columnconfigure(0, weight=1)

        header = ctk.CTkFrame(
            body, fg_color="transparent", corner_radius=0
        )
        header.grid(row=0, column=0, sticky="ew", padx=4, pady=(2, 6))
        header.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            header, text="流存台", anchor="w",
            font=self._font(23, True), text_color=colors["text"],
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            header, text="SteamDesk  /  HLS 媒体工作台", anchor="w",
            font=self._font(11), text_color=colors["muted"],
        ).grid(row=0, column=1, sticky="w", padx=(12, 0))
        self._contact_button = self._button(
            header, "联系作者", self._on_contact, width=104
        )
        self._contact_button.grid(
            row=0, column=2, sticky="e", padx=(12, 0)
        )

        source_card = ctk.CTkFrame(
            body, fg_color=colors["surface"], border_width=1,
            border_color=colors["border"], corner_radius=10,
        )
        source_card.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        source_card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            source_card, text="输入源", font=self._font(13, True),
            text_color=colors["text"], anchor="w", height=24,
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(6, 3))

        row = ctk.CTkFrame(source_card, fg_color="transparent")
        row.grid(row=1, column=0, sticky="ew", padx=12)
        row.grid_columnconfigure(0, weight=1)
        self._url_var = self._variable("last_input")
        self._source_entry = self._entry(row, self._url_var)
        self._source_entry.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        for column, (title, command, primary) in enumerate((
            ("解析链接", self._on_parse, True),
            ("打开 M3U8", self._on_open_m3u8, False),
            ("本地媒体目录", self._on_open_local_dir, False),
        ), start=1):
            self._button(
                row, title, command, primary=primary, width=108
            ).grid(
                row=0, column=column,
                padx=(0, 8 if column < 3 else 0),
            )
        self._parse_status = ctk.CTkLabel(
            source_card, text="请先装载输入", anchor="w", height=22,
            font=self._font(11), text_color=colors["muted"],
        )
        self._parse_status.grid(
            row=2, column=0, sticky="ew", padx=12, pady=(2, 5)
        )

        media_card = ctk.CTkFrame(
            body, fg_color=colors["surface"], border_width=1,
            border_color=colors["border"], corner_radius=10,
        )
        media_card.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        media_card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            media_card, text="媒体与片段", anchor="w", height=24,
            text_color=colors["text"], font=self._font(13, True),
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(6, 3))

        table_frame = ctk.CTkFrame(
            media_card, fg_color=colors["surface"], corner_radius=0
        )
        table_frame.grid(row=1, column=0, sticky="ew", padx=12)
        table_frame.grid_columnconfigure(0, weight=1)
        self._tree = ttk.Treeview(
            table_frame,
            columns=("resolution", "bandwidth", "codec", "count", "duration"),
            show="headings", height=4, selectmode="browse",
        )
        for column, title, width in (
            ("resolution", "分辨率", 140),
            ("bandwidth", "带宽", 140),
            ("codec", "编码", 220),
            ("count", "片段 / 文件数", 140),
            ("duration", "列表时长", 140),
        ):
            self._tree.heading(column, text=title)
            self._tree.column(
                column, width=width, minwidth=100, anchor="center"
            )
        self._bind_table_scaling(self._tree, "SteamDeskMedia.Treeview")
        self._tree.grid(row=0, column=0, sticky="ew")
        media_scrollbar = ttk.Scrollbar(
            table_frame, orient="vertical", command=self._tree.yview
        )
        media_scrollbar.grid(row=0, column=1, sticky="ns")
        self._tree.configure(yscrollcommand=media_scrollbar.set)

        options = ctk.CTkFrame(media_card, fg_color="transparent")
        options.grid(row=2, column=0, sticky="ew", padx=12, pady=(5, 0))
        options.grid_columnconfigure(3, weight=1)
        self._selected_audio = tk.BooleanVar(value=True)
        self._selected_subtitle = tk.BooleanVar(value=False)
        self._skip_marked = tk.BooleanVar(value=False)
        self._audio_cb = self._checkbox(
            options, "获取匹配独立音轨", self._selected_audio
        )
        self._sub_cb = self._checkbox(
            options, "希望输出独立字幕", self._selected_subtitle
        )
        self._skip_cb = self._checkbox(
            options, "跳过已标记插播", self._skip_marked
        )
        for column, checkbox in enumerate((
            self._audio_cb, self._sub_cb, self._skip_cb,
        )):
            checkbox.grid(row=0, column=column, sticky="w", padx=(0, 14))
        self._group_button = self._button(
            options, "查看分组 / 快速预览", self._on_groups, width=160
        )
        self._group_button.grid(row=0, column=3, sticky="e")

        self._mark_summary_var = tk.StringVar(value="尚未标记插播")
        ctk.CTkLabel(
            media_card, textvariable=self._mark_summary_var, anchor="w",
            height=24, font=self._font(13), text_color=colors["text"],
        ).grid(row=3, column=0, sticky="ew", padx=12, pady=(1, 5))
        self._tree.bind(
            "<<TreeviewSelect>>", lambda _: self._update_mark_summary()
        )
        self._skip_marked.trace_add(
            "write", lambda *_: self._update_mark_summary()
        )

        settings = ctk.CTkFrame(
            body, fg_color=colors["surface"], border_width=1,
            border_color=colors["border"], corner_radius=10,
        )
        settings.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        settings.grid_columnconfigure(1, weight=1)
        settings_header = ctk.CTkFrame(
            settings, fg_color="transparent"
        )
        settings_header.grid(
            row=0, column=0, columnspan=3,
            sticky="ew", padx=12, pady=(6, 4),
        )
        settings_header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            settings_header, text="任务与输出设置", anchor="w",
            height=24, font=self._font(13, True), text_color=colors["text"],
        ).grid(row=0, column=0, sticky="w")
        self._request_settings_button = self._button(
            settings_header, "请求头设置", self._on_request_settings,
            width=124,
        )
        self._request_settings_button.configure(height=30)
        self._request_settings_button.grid(row=0, column=1, sticky="e")

        self._threads_var = self._variable("threads")
        self._retries_var = self._variable("retries")
        self._timeout_var = self._variable("timeout")
        self._ratelimit_var = self._variable("rate_limit_kbps")
        self._resume_var = self._variable("resume", True)
        self._cleanup_var = self._variable("cleanup_temp", True)
        self._outdir_var = self._variable("save_dir")
        self._outname_var = self._variable("output_name")
        self._outfmt_var = self._variable("output_format")
        self._ffmpeg_var = self._variable("ffmpeg_path")
        self._header_var = self._variable("headers_text")
        self._proxy_var = self._variable("proxy")
        self._cookie_var = self._variable("cookie")

        numeric_row = ctk.CTkFrame(settings, fg_color="transparent")
        numeric_row.grid(
            row=1, column=0, columnspan=3,
            sticky="ew", padx=12, pady=(0, 4),
        )
        for column, (title, variable) in enumerate((
            ("线程", self._threads_var),
            ("重试", self._retries_var),
            ("超时秒", self._timeout_var),
            ("限速 KB/s", self._ratelimit_var),
        )):
            group = ctk.CTkFrame(numeric_row, fg_color="transparent")
            group.grid(row=0, column=column, sticky="w", padx=(0, 18))
            ctk.CTkLabel(
                group, text=title, font=self._font(12),
                text_color=colors["muted"],
            ).pack(side="left", padx=(0, 7))
            self._entry(group, variable, width=68).pack(side="left")

        preference_row = ctk.CTkFrame(settings, fg_color="transparent")
        preference_row.grid(
            row=2, column=0, columnspan=3,
            sticky="w", padx=12, pady=(0, 3),
        )
        self._checkbox(
            preference_row, "校验续传", self._resume_var
        ).pack(side="left", padx=(0, 22))
        self._checkbox(
            preference_row, "成功后清理缓存", self._cleanup_var
        ).pack(side="left")

        for index, (title, variable) in enumerate((
            ("输出目录", self._outdir_var),
            ("文件名", self._outname_var),
            ("FFmpeg", self._ffmpeg_var),
        ), start=3):
            ctk.CTkLabel(
                settings, text=title, width=72, anchor="w",
                font=self._font(12), text_color=colors["muted"],
            ).grid(row=index, column=0, sticky="w", padx=(12, 8), pady=2)
            self._entry(settings, variable).grid(
                row=index, column=1, sticky="ew", pady=2
            )
            if index == 3:
                accessory = self._button(
                    settings, "浏览目录", self._on_browse_dir, width=124
                )
            elif index == 4:
                accessory = ctk.CTkComboBox(
                    settings, variable=self._outfmt_var,
                    values=(".mp4", ".mkv", ".ts"), state="readonly",
                    width=124, height=32, corner_radius=6, border_width=1,
                    border_color=colors["border"], fg_color=colors["field"],
                    button_color=colors["soft"],
                    button_hover_color=colors["soft_hover"],
                    text_color=colors["text"],
                    dropdown_fg_color=colors["surface"],
                    dropdown_text_color=colors["text"],
                    dropdown_hover_color=colors["soft"],
                    font=self._font(), dropdown_font=self._font(),
                )
            else:
                accessory = self._button(
                    settings, "查找 FFmpeg", self._on_find_ffmpeg, width=124
                )
            accessory.grid(
                row=index, column=2, padx=(8, 12), pady=2
            )
        ctk.CTkFrame(
            settings, height=4, fg_color="transparent"
        ).grid(row=6, column=0)

        execution_card = ctk.CTkFrame(
            body, fg_color=colors["surface"], border_width=1,
            border_color=colors["border"], corner_radius=10,
        )
        execution_card.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        execution_card.grid_columnconfigure(0, weight=1)
        actions = ctk.CTkFrame(execution_card, fg_color="transparent")
        actions.grid(row=0, column=0, sticky="ew", padx=12, pady=(6, 5))
        actions.grid_columnconfigure(3, weight=1)
        self._btn_start = self._button(
            actions, "开始执行", self._on_start_execute,
            primary=True, width=124,
        )
        self._btn_pause = self._button(
            actions, "暂停", self._on_pause, width=90
        )
        self._btn_cancel = self._button(
            actions, "取消", self._on_cancel, width=90
        )
        self._btn_cancel.configure(
            text_color=colors["warning"], hover_color="#F3ECE8"
        )
        for column, button in enumerate((
            self._btn_start, self._btn_pause, self._btn_cancel,
        )):
            button.grid(row=0, column=column, padx=(0, 8))
        self._status_lbl = ctk.CTkLabel(
            actions, text="就绪", anchor="e", font=self._font(12),
            text_color=colors["accent"],
        )
        self._status_lbl.grid(row=0, column=3, sticky="ew", padx=(12, 0))

        self._progress_var = tk.DoubleVar(value=0)
        progress = ctk.CTkProgressBar(
            execution_card, mode="determinate", height=7,
            corner_radius=4, fg_color=colors["soft"],
            progress_color=colors["accent"],
        )
        progress.set(0)
        self._progress_widget = progress
        self._progress_var.trace_add(
            "write",
            lambda *_: self._progress_widget.set(
                max(0.0, min(1.0, self._progress_var.get() / 100.0))
            ),
        )
        progress.grid(row=1, column=0, sticky="ew", padx=12)
        self._stats_lbl = ctk.CTkLabel(
            execution_card,
            text="阶段进度；100%资源获取不代表输出完成",
            anchor="w", height=22, font=self._font(11),
            text_color=colors["muted"],
        )
        self._stats_lbl.grid(
            row=2, column=0, sticky="ew", padx=12, pady=(2, 5)
        )

        log_card = ctk.CTkFrame(
            body, fg_color=colors["surface"], border_width=1,
            border_color=colors["border"], corner_radius=10,
        )
        log_card.grid(row=5, column=0, sticky="ew", pady=(0, 2))
        log_card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            log_card, text="运行日志", anchor="w", height=24,
            font=self._font(13, True), text_color=colors["text"],
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(6, 3))
        log_frame = ctk.CTkFrame(
            log_card, fg_color=colors["field"], corner_radius=0
        )
        log_frame.grid(
            row=1, column=0, sticky="ew", padx=12, pady=(0, 6)
        )
        log_frame.grid_columnconfigure(0, weight=1)
        self._log = ctk.CTkTextbox(
            log_frame, width=1, height=140, state="disabled",
            wrap="word", corner_radius=0, border_width=0,
            fg_color=colors["field"], text_color="#526273",
            activate_scrollbars=False, spacing1=2, spacing3=3,
            font=self._font(13),
        )
        scrollbar = ttk.Scrollbar(log_frame, command=self._log.yview)
        self._log.configure(yscrollcommand=scrollbar.set)
        self._log.grid(row=0, column=0, sticky="ew")
        scrollbar.grid(row=0, column=1, sticky="ns")

        # 使用同窗口的 CTk 实际尺寸测量缩放，不写死显示倍率。
        scale_probe = ctk.CTkFrame(
            body, width=100, height=1, corner_radius=0,
            fg_color=colors["background"],
        )
        scale_probe.place(x=-10000, y=-10000)
        layout_pending = None

        def fit_main_height():
            nonlocal layout_pending
            layout_pending = None
            if not body.winfo_exists():
                return
            self.root.update_idletasks()
            scale = scale_probe.winfo_reqwidth() / 100.0
            style = ttk.Style(self._tree)
            row_height = int(
                style.lookup(self._tree.cget("style"), "rowheight")
            )
            if scale <= 0 or row_height <= 0 or self.root.winfo_height() <= 1:
                return

            # 当前请求高度扣除两块可伸缩内容，得到固定操作区高度。
            current_rows = int(self._tree.cget("height"))
            tree_fixed = (
                self._tree.winfo_reqheight() - current_rows * row_height
            )
            fixed_height = (
                body.winfo_reqheight()
                - self._tree.winfo_reqheight()
                - self._log.winfo_reqheight()
                + tree_fixed
            )
            available = (
                self.root.winfo_height()
                - self._detail_bar.winfo_height()
                - round(16 * scale)
                - fixed_height
            )
            preferred_log = 140
            minimum_log = 64
            visible_rows = 4
            while (
                visible_rows > 1
                and visible_rows * row_height
                + round(preferred_log * scale) > available
            ):
                visible_rows -= 1
            log_height = max(
                minimum_log,
                min(
                    preferred_log,
                    math.floor(
                        (available - visible_rows * row_height) / scale
                    ),
                ),
            )
            if current_rows != visible_rows:
                self._tree.configure(height=visible_rows)
            self._log.configure(height=log_height)

        def schedule_height_fit(event):
            nonlocal layout_pending
            if event.widget not in (self.root, scale_probe):
                return
            if layout_pending is None:
                layout_pending = self.root.after_idle(fit_main_height)

        self.root.bind("<Configure>", schedule_height_fit, add="+")
        scale_probe.bind("<Configure>", schedule_height_fit, add="+")
        self.root.after_idle(fit_main_height)
        self._refresh_controls()

    def _on_request_settings(self):
        if (
            self._closing or self._dialog_open or self._is_busy()
            or self._group_window is not None
        ):
            return
        colors = self.COLORS
        window = None
        accepted = False
        previous_focus = self.root.focus_get()
        variables = (
            self._header_var, self._proxy_var, self._cookie_var,
        )
        # 草稿仅属于本次弹窗；关闭或取消不发布到正式参数。
        drafts = tuple(
            tk.StringVar(master=self.root, value=variable.get())
            for variable in variables
        )
        try:
            with self._dialog_scope():
                self._refresh_controls()
                try:
                    window = ctk.CTkToplevel(self.root)
                    window.withdraw()
                    window.title("请求头设置")
                    window.transient(self.root)
                    window.resizable(False, False)
                    window.configure(fg_color=colors["surface"])
                    window.grid_columnconfigure(0, weight=1)

                    content = ctk.CTkFrame(
                        window, fg_color="transparent", width=620
                    )
                    content.grid(
                        row=0, column=0, sticky="ew",
                        padx=16, pady=(12, 0),
                    )
                    content.grid_columnconfigure(0, weight=1)
                    ctk.CTkLabel(
                        content, text="请求头与连接设置", anchor="w",
                        font=self._font(16, True),
                        text_color=colors["text"],
                    ).grid(row=0, column=0, sticky="ew")
                    ctk.CTkLabel(
                        content,
                        text="不常用的请求信息集中在这里；确定后用于下次启动的任务。",
                        anchor="w", justify="left", wraplength=580,
                        font=self._font(12), text_color=colors["muted"],
                    ).grid(
                        row=1, column=0, sticky="ew", pady=(3, 8)
                    )
                    entries = []
                    for index, (title, draft, hint) in enumerate((
                        (
                            "请求头", drafts[0],
                            "格式：名称: 内容；多个请求头用英文分号 ; 分隔。",
                        ),
                        (
                            "代理", drafts[1],
                            "例如 http://127.0.0.1:7890；留空表示不使用代理。",
                        ),
                        (
                            "Cookie", drafts[2],
                            "填写完整 Cookie；不要同时在请求头中重复填写。",
                        ),
                    )):
                        first_row = 2 + index * 3
                        ctk.CTkLabel(
                            content, text=title, anchor="w", height=24,
                            font=self._font(12, True),
                            text_color=colors["text"],
                        ).grid(row=first_row, column=0, sticky="ew")
                        entry = self._entry(
                            content, draft, width=580,
                            show="*" if title == "Cookie" else "",
                        )
                        entry.grid(
                            row=first_row + 1, column=0, sticky="ew"
                        )
                        entries.append(entry)
                        ctk.CTkLabel(
                            content, text=hint, anchor="w", justify="left",
                            wraplength=580, font=self._font(11),
                            text_color=colors["muted"],
                        ).grid(
                            row=first_row + 2, column=0,
                            sticky="ew", pady=(2, 6),
                        )

                    def finish(save):
                        nonlocal accepted
                        accepted = save
                        window.destroy()

                    footer = ctk.CTkFrame(
                        window, fg_color="transparent"
                    )
                    footer.grid(
                        row=1, column=0, sticky="ew",
                        padx=16, pady=(4, 12),
                    )
                    self._button(
                        footer, "确定", lambda: finish(True),
                        primary=True, width=100,
                    ).pack(side="right")
                    self._button(
                        footer, "取消", lambda: finish(False), width=100,
                    ).pack(side="right", padx=(0, 8))
                    window.protocol(
                        "WM_DELETE_WINDOW", lambda: finish(False)
                    )
                    window.bind("<Escape>", lambda _: finish(False))
                    window.update_idletasks()
                    area = self._window_work_area()
                    self._position_window(
                        window, area,
                        window.winfo_reqwidth(), window.winfo_reqheight(),
                    )
                    window.deiconify()
                    window.lift(self.root)
                    window.wait_visibility()
                    window.grab_set()
                    entries[0].focus_set()
                    self.root.wait_window(window)
                finally:
                    if window is not None and window.winfo_exists():
                        if window.grab_current() is window:
                            window.grab_release()
                        window.destroy()

            if accepted:
                # 沿用现有变量及保存链路；格式校验仍由正式请求入口承担。
                for variable, draft in zip(variables, drafts):
                    value = draft.get()
                    if variable.get() != value:
                        variable.set(value)
        finally:
            if not self._closing:
                self._refresh_controls()
                if previous_focus is not None and previous_focus.winfo_exists():
                    previous_focus.focus_set()
                else:
                    self.root.focus_set()

    def _contact_resource_path(self):
        # 与当前工作目录无关；打包资源是否实际收录由后续打包负责。
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(base, "assets", "wechat_qr.png")

    def _window_work_area(self):
        if os.name == "nt":
            from ctypes import wintypes

            class MonitorInfo(ctypes.Structure):
                _fields_ = (
                    ("cbSize", wintypes.DWORD),
                    ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD),
                )

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
            user32.GetAncestor.restype = wintypes.HWND
            user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
            user32.MonitorFromWindow.restype = wintypes.HANDLE
            user32.GetMonitorInfoW.argtypes = (
                wintypes.HANDLE, ctypes.POINTER(MonitorInfo),
            )
            user32.GetMonitorInfoW.restype = wintypes.BOOL
            self.root.update_idletasks()
            handle = user32.GetAncestor(self.root.winfo_id(), 2)
            monitor = user32.MonitorFromWindow(handle, 2)
            properties = MonitorInfo()
            properties.cbSize = ctypes.sizeof(MonitorInfo)
            if not monitor or not user32.GetMonitorInfoW(
                monitor, ctypes.byref(properties)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            area = properties.rcWork
            return area.left, area.top, area.right, area.bottom
        left = self.root.winfo_vrootx()
        top = self.root.winfo_vrooty()
        return (
            left, top,
            left + self.root.winfo_vrootwidth(),
            top + self.root.winfo_vrootheight(),
        )

    def _position_window(self, window, area, width, height):
        """由 CTk 管理客户区尺寸，显示后按实际外框在工作区居中。"""
        probe = ctk.CTkFrame(
            window, width=100, height=1, fg_color="transparent"
        )
        probe.place(x=-10000, y=-10000)
        window.update_idletasks()
        scale = probe.winfo_reqwidth() / 100.0
        probe.destroy()
        # 本项目未设置独立的控件/窗口缩放倍率。
        # 将测量所得物理尺寸还原为 CTk 接收的逻辑尺寸，
        # 让框架同时维护其窗口尺寸状态，避免显示时恢复旧尺寸。
        window.geometry(
            f"{max(1, round(width / scale))}"
            f"x{max(1, round(height / scale))}"
        )

        def center_visible_window():
            if not window.winfo_exists():
                return
            window.update_idletasks()
            left, top, right, bottom = area
            if os.name == "nt":
                from ctypes import wintypes

                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
                user32.GetAncestor.restype = wintypes.HWND
                user32.GetWindowRect.argtypes = (
                    wintypes.HWND, ctypes.POINTER(wintypes.RECT),
                )
                user32.GetWindowRect.restype = wintypes.BOOL
                user32.SetWindowPos.argtypes = (
                    wintypes.HWND, wintypes.HWND,
                    ctypes.c_int, ctypes.c_int,
                    ctypes.c_int, ctypes.c_int, wintypes.UINT,
                )
                user32.SetWindowPos.restype = wintypes.BOOL
                handle = user32.GetAncestor(window.winfo_id(), 2)
                rectangle = wintypes.RECT()
                if not handle or not user32.GetWindowRect(
                    handle, ctypes.byref(rectangle)
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                outer_width = min(
                    rectangle.right - rectangle.left, right - left
                )
                outer_height = min(
                    rectangle.bottom - rectangle.top, bottom - top
                )
                x = left + (right - left - outer_width) // 2
                y = top + (bottom - top - outer_height) // 2
                # 外框与工作区均为 Windows 屏幕坐标；
                # 支持负坐标显示器，不经过 Tk 的负偏移语法。
                if not user32.SetWindowPos(
                    handle, None, x, y, outer_width, outer_height,
                    0x0004 | 0x0010,
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
            else:
                x = left + (right - left - window.winfo_width()) // 2
                y = top + (bottom - top - window.winfo_height()) // 2
                window.geometry(f"{x:+d}{y:+d}")

        map_binding = None

        def on_map(event):
            if event.widget is window:
                window.unbind("<Map>", map_binding)
                window.after_idle(center_visible_window)

        if window.winfo_ismapped():
            window.after_idle(center_visible_window)
        else:
            map_binding = window.bind("<Map>", on_map, add="+")

    def _close_contact(self, restore_focus=True):
        window = self._contact_window
        self._contact_window = None
        previous_focus = self._contact_previous_focus
        self._contact_previous_focus = None
        try:
            if window is not None and window.winfo_exists():
                if window.grab_current() is window:
                    window.grab_release()
                window.destroy()
        finally:
            self._contact_image = None
            source = self._contact_image_source
            self._contact_image_source = None
            if source is not None:
                source.close()
        if restore_focus and not self._closing:
            try:
                if (
                    previous_focus is not None
                    and previous_focus.winfo_exists()
                    and str(previous_focus.cget("state")) != "disabled"
                ):
                    previous_focus.focus_set()
                else:
                    self.root.focus_set()
            except tk.TclError:
                # 原控件可能已销毁，或不是具有 state 选项的输入控件。
                self.root.focus_set()

    def _on_contact(self):
        existing = self._contact_window
        if existing is not None and existing.winfo_exists():
            existing.deiconify()
            existing.lift(self.root)
            existing.focus_set()
            return
        if (
            self._closing or self._dialog_open or self._is_busy()
            or self._group_window is not None
        ):
            return

        self._contact_previous_focus = self.root.focus_get()
        try:
            with self._dialog_scope():
                self._refresh_controls()
                try:
                    self._create_contact_window()
                    self.root.wait_window(self._contact_window)
                finally:
                    # 创建失败、外部销毁及正常关闭都释放本弹窗的资源。
                    self._close_contact()
        except (OSError, tk.TclError) as error:
            self._log_msg(
                "[联系作者] 弹窗创建或显示失败："
                + f"{type(error).__name__}: {error}"
            )
            if not self._closing:
                messagebox.showerror(
                    "联系作者",
                    "联系作者窗口暂时无法显示，请稍后重试。",
                    parent=self.root,
                )
        finally:
            if not self._closing:
                self._refresh_controls()

    def _create_contact_window(self):
        colors = self.COLORS
        window = ctk.CTkToplevel(self.root)
        self._contact_window = window
        window.withdraw()
        window.title("联系作者")
        window.transient(self.root)
        window.resizable(False, False)
        window.configure(fg_color=colors["surface"])
        window.protocol("WM_DELETE_WINDOW", self._close_contact)
        window.bind("<Escape>", lambda _: self._close_contact())

        try:
            area = self._window_work_area()
        except OSError as error:
            self._log_msg(
                "[联系作者] 无法取得显示器工作区，使用 Tk 屏幕范围："
                + f"{type(error).__name__}: {error}"
            )
            left = self.root.winfo_vrootx()
            top = self.root.winfo_vrooty()
            area = (
                left, top,
                left + self.root.winfo_vrootwidth(),
                top + self.root.winfo_vrootheight(),
            )

        # 通过实际控件测量取得逻辑尺寸与物理尺寸的关系，
        # 不访问 CustomTkinter 的私有缩放成员。
        probe = ctk.CTkFrame(
            window, width=100, height=1, fg_color="transparent"
        )
        probe.place(x=-1000, y=-1000)
        window.update_idletasks()
        scale = max(0.1, probe.winfo_reqwidth() / 100.0)
        probe.destroy()

        work_width = max(1, area[2] - area[0])
        work_height = max(1, area[3] - area[1])
        available_width = max(1, work_width - round(24 * scale))
        # 留出标题栏、边框及工作区边距，不把客户区当整个窗口高度。
        available_height = max(1, work_height - round(72 * scale))
        logical_width = max(1, min(344, available_width / scale))
        content_width = max(1, logical_width - 48)

        source = None
        image_error = ""
        try:
            with Image.open(self._contact_resource_path()) as opened:
                opened.load()
                source = opened.copy()
            self._contact_image_source = source
        except (OSError, Image.DecompressionBombError) as error:
            image_error = "二维码暂时无法加载\n请检查 assets/wechat_qr.png"
            self._log_msg(
                "[联系作者] 二维码读取失败："
                + f"{type(error).__name__}: {error}"
            )

        image_size = None
        if source is not None:
            maximum_width = min(260, content_width)
            maximum_height = max(
                1, min(260, available_height / scale - 145)
            )
            ratio = min(
                maximum_width / source.width,
                maximum_height / source.height,
                1.0 / scale,
            )
            image_size = (
                max(1, int(source.width * ratio)),
                max(1, int(source.height * ratio)),
            )
            self._contact_image = ctk.CTkImage(
                light_image=source,
                dark_image=source,
                size=image_size,
            )

        content = ctk.CTkFrame(
            window,
            width=logical_width,
            fg_color=colors["surface"],
            corner_radius=0,
        )
        content.pack(fill="x", padx=24, pady=(24, 0))
        content.grid_columnconfigure(0, weight=1)

        def add_content(parent):
            if source is not None:
                image_label = ctk.CTkLabel(
                    parent,
                    text="",
                    image=self._contact_image,
                    width=image_size[0],
                    height=image_size[1],
                    fg_color="#FFFFFF",
                    corner_radius=0,
                )
                image_label.pack(anchor="center")
            else:
                ctk.CTkLabel(
                    parent,
                    text=image_error,
                    width=content_width,
                    wraplength=content_width,
                    font=self._font(13),
                    text_color=colors["warning"],
                    justify="center",
                ).pack(anchor="center")
            ctk.CTkLabel(
                parent,
                text="扫码添加作者微信，欢迎反馈交流",
                width=content_width,
                wraplength=content_width,
                justify="center",
                font=self._font(12),
                text_color=colors["muted"],
            ).pack(anchor="center", pady=(12, 0))

        add_content(content)
        footer = ctk.CTkFrame(
            window, fg_color="transparent", corner_radius=0
        )
        footer.pack(fill="x", padx=24, pady=(16, 20))
        close_button = self._button(
            footer, "关闭", self._close_contact, width=112
        )
        close_button.pack(anchor="center")
        window.update_idletasks()

        # 极小工作区才启用内容滚动；关闭按钮始终位于滚动区之外。
        if window.winfo_reqheight() > available_height:
            content.destroy()
            footer.pack_forget()
            scroll_height = max(
                24,
                available_height / scale - 24 - 16 - 34 - 20,
            )
            content = ctk.CTkScrollableFrame(
                window,
                width=content_width,
                height=scroll_height,
                fg_color=colors["surface"],
                corner_radius=0,
                scrollbar_button_color="#CCD6DF",
                scrollbar_button_hover_color="#AFBFCD",
            )
            content.pack(fill="x", padx=24, pady=(24, 0))
            add_content(content)
            footer.pack(fill="x", padx=24, pady=(16, 20))
            window.update_idletasks()

        width = min(available_width, window.winfo_reqwidth())
        height = min(available_height, window.winfo_reqheight())
        self._position_window(window, area, width, height)
        window.deiconify()
        window.lift(self.root)
        window.wait_visibility()
        window.grab_set()
        close_button.focus_set()

    def _save_var(self, key, value):
        if key in ("threads", "retries", "timeout", "rate_limit_kbps"):
            text = str(value).strip()
            if not text.isascii() or not text.isdigit():
                return
            value = int(text)
        try:
            self.config_store.set(key, value)
        except AppConfigError as error:
            messagebox.showerror("配置保存失败", str(error), parent=self.root)

    def _log_msg(self, message):
        follow = self._log.yview()[1] >= 0.999
        self._log.configure(state="normal")
        try:
            self._log.insert("end", message + "\n")
            lines = int(self._log.index("end-1c").split(".")[0])
            maximum = max(1, int(self._cfg("log_max_lines")))
            if lines > maximum:
                self._log.delete("1.0", f"{lines - maximum + 1}.0")
            if follow:
                self._log.see("end")
        finally:
            self._log.configure(state="disabled")

    def _is_busy(self):
        # 控制器存在表示主线程仍拥有该任务的入口占用。
        # 线程退出不是释放点；消费对应终止结果后才清空控制器。
        return self._controller is not None

    def _guard_busy(self, action):
        if self._closing:
            return False
        if self._dialog_open:
            return False
        controller = self._controller
        if controller is None:
            return True
        if controller.state == "cancelling" or controller.state not in controller.ACTIVE:
            with self._dialog_scope():
                messagebox.showinfo(
                    "等待任务结束",
                    f"请等待工作线程退出及任务结果处理完成后，再执行「{action}」。",
                    parent=self.root,
                )
            return False
        with self._dialog_scope():
            accepted = messagebox.askyesno(
                "任务进行中", f"是否请求取消当前任务？\n"
                f"取消后不会自动执行「{action}」，请等待停止后重新操作。",
                parent=self.root,
            )
        if (
            accepted and self._controller is controller
            and controller.state in controller.ACTIVE
            and controller.state != "cancelling"
        ):
            self._on_cancel()
        return False

    @contextmanager
    def _dialog_scope(self):
        if self._dialog_open:
            raise RuntimeError("不能重复进入主线程模态交互")
        self._dialog_open = True
        try:
            yield
        finally:
            self._dialog_open = False

    def _refresh_controls(self):
        controller = self._controller
        state = controller.state if controller else "idle"
        busy = self._is_busy()
        self._btn_start.configure(state="disabled" if busy or self._closing else "normal")
        self._btn_pause.configure(
            text="继续" if state == "paused" else "暂停",
            state="normal" if state in ("acquiring", "paused") else "disabled",
        )
        self._btn_cancel.configure(
            state="normal" if state in TaskController.ACTIVE and state != "cancelling" else "disabled"
        )
        self._group_button.configure(
            state="disabled" if busy or self._closing else "normal"
        )
        for button in (
            self._contact_button, self._request_settings_button,
        ):
            button.configure(
                state="disabled"
                if busy or self._closing or self._dialog_open
                else "normal"
            )
        for widget in (
            self._audio_cb, self._sub_cb, self._source_entry, self._skip_cb
        ):
            widget.configure(state="disabled" if busy else "normal")

    def _read_settings(self):
        def integer(variable, label, minimum):
            text = variable.get().strip()
            if not text.isascii() or not text.isdigit() or int(text) < minimum:
                raise InputRejected(f"{label}必须是大于等于 {minimum} 的整数")
            return int(text)
        headers = []
        for declaration in self._header_var.get().split(";"):
            if not declaration.strip():
                continue
            if ":" not in declaration:
                raise InputRejected("请求头应为名称: 内容，多个以英文分号分隔")
            name, value = declaration.split(":", 1)
            headers.append((name.strip(), value.strip()))
        cookie = self._cookie_var.get().strip()
        if cookie:
            if any(name.lower() == "cookie" for name, _ in headers):
                raise InputRejected("Cookie 不要同时在请求头和 Cookie 框重复填写")
            headers.append(("Cookie", cookie))
        return RequestSettings(
            headers=tuple(sorted(headers)), proxy=self._proxy_var.get().strip(),
            timeout=integer(self._timeout_var, "超时", 1),
            retries=integer(self._retries_var, "重试", 0),
            user_agent=self._cfg("user_agent"),
            threads=integer(self._threads_var, "线程", 1),
            rate_limit_kbps=integer(self._ratelimit_var, "限速", 0),
            resume=self._resume_var.get(),
            pool_connections=int(self._cfg("session_pool_connections")),
            pool_maxsize=int(self._cfg("session_pool_maxsize")),
            backoff_base=float(self._cfg("retry_backoff_base_sec")),
            backoff_max=float(self._cfg("retry_backoff_max_sec")),
            backoff_factor=float(self._cfg("retry_backoff_factor")),
            chunk_size=int(self._cfg("download_chunk_size")),
            success_delay=float(self._cfg("segment_success_sleep_sec")),
        )

    def _new_controller(self, preview):
        controller = TaskController(
            self._queue.put, float(self._cfg("progress_interval_sec")),
            float(self._cfg("speed_window_sec")),
        )
        self._controller = controller
        self._preview_job = preview
        self._preview_candidate = None
        self._progress_var.set(0)
        self._detail_var.set(
            "正在装载输入｜等待解析结果" if preview
            else "正在准备任务｜等待资源计划"
        )
        return controller

    def _on_parse(self):
        if not self._guard_busy("解析"):
            return
        source = self._url_var.get().strip()
        if not source:
            messagebox.showwarning("输入", "请输入 M3U8 地址或目录", parent=self.root)
            return
        try:
            settings = self._read_settings()
        except (InputRejected, ValueError) as error:
            messagebox.showwarning("参数", str(error), parent=self.root)
            return
        self._close_groups()
        self._marked_groups.clear()
        self._skip_marked.set(False)
        self._inspect_selection = None
        self._open_groups_after_load = False
        self._snapshot = None

        self._tree.delete(*self._tree.get_children())
        self._parse_status.configure(text="解析中")
        self._mark_summary_var.set("尚未标记插播")
        self._launch_task(("parse", (source, settings)))

    def _on_open_m3u8(self):
        if not self._guard_busy("装载本地 m3u8"):
            return
        with self._dialog_scope():
            path = filedialog.askopenfilename(
                parent=self.root, filetypes=(("M3U8", "*.m3u8"), ("所有文件", "*.*"))
            )
        if path:
            self._url_var.set(path)
            self._on_parse()

    def _on_open_local_dir(self):
        if not self._guard_busy("装载本地片段目录"):
            return
        with self._dialog_scope():
            path = filedialog.askdirectory(parent=self.root, title="选择有序独立媒体目录")
        if path:
            self._url_var.set(path)
            self._on_parse()

    def _on_browse_dir(self):
        if self._dialog_open or self._closing:
            return
        with self._dialog_scope():
            path = filedialog.askdirectory(parent=self.root, title="选择输出目录")
        if path:
            self._outdir_var.set(path)

    def _on_find_ffmpeg(self):
        if self._dialog_open or self._closing:
            return
        with self._dialog_scope():
            accepted = messagebox.askyesno(
                "查找 FFmpeg", "是否从系统 PATH 查找 FFmpeg？", parent=self.root
            )
        if accepted:
            path = auto_find_ffmpeg()
            if path:
                self._ffmpeg_var.set(path)
            else:
                messagebox.showinfo("未找到", "请填写 FFmpeg 完整路径", parent=self.root)

    def _show_snapshot(self, snapshot):
        self._tree.delete(*self._tree.get_children())
        if snapshot.kind == "master":
            cached = dict(snapshot.cached_playlists)
            for index, variant in enumerate(snapshot.variants):
                playlist = cached.get(variant.uri)
                self._tree.insert(
                    "", "end", iid=f"stream_{index}",
                    values=(
                        variant.resolution or "待探测", variant.bandwidth,
                        variant.codecs or "待探测",
                        len(playlist.segments) if playlist else "准备时确定",
                        f"{playlist.duration:.1f}s" if playlist else "准备时确定",
                    ),
                )
        elif snapshot.kind == "media":
            self._tree.insert(
                "", "end", iid="stream_0",
                values=(
                    "待探测", "",
                    "HLS / AES-128" if any(
                        segment.resource.key is not None
                        or (
                            segment.initialization is not None
                            and segment.initialization.key is not None
                        )
                        for segment in snapshot.media.segments
                    ) else "HLS / 待探测",
                    len(snapshot.media.segments),
                    f"{snapshot.media.duration:.1f}s",
                ),
            )
        else:
            self._tree.insert(
                "", "end", iid="stream_0",
                values=("待探测", "", "有序独立媒体", len(snapshot.directory_files), ""),
            )
        self._tree.selection_set("stream_0")
        self._parse_status.configure(
            text="解析快照已装载；执行使用当前网络设置，输入改变后需重新解析"
        )
        self._update_mark_summary()

    def _selected_variant_index(self):
        selection = self._tree.selection()
        return int(selection[0].split("_", 1)[1]) if selection else -1

    def _group_media(self):
        snapshot = self._snapshot
        if snapshot is None:
            raise InputRejected("请先完成解析")
        if self._url_var.get().strip() != snapshot.source:
            raise InputRejected("输入已改变，请重新解析")
        index = self._selected_variant_index()
        if snapshot.kind == "media":
            return snapshot.media, (snapshot.uri, 0)
        if snapshot.kind == "master":
            if not 0 <= index < len(snapshot.variants):
                raise InputRejected("请先选择主媒体")
            uri = snapshot.variants[index].uri
            return dict(snapshot.cached_playlists).get(uri), (uri, index)
        raise InputRejected("无列表目录没有不连续分组")

    def _close_groups(self):
        window = self._group_window
        self._group_window = None
        self._group_tree = None
        self._group_binding = None
        self._group_action_buttons = ()
        if window is not None:
            window.grab_release()
            window.destroy()
        self._update_mark_summary()

    def _on_groups(self):
        if not self._guard_busy("查看分组"):
            return
        try:
            media, _ = self._group_media()
            settings = self._read_settings()
            if media is None:
                self._inspect_selection = self._selected_variant_index()
                self._open_groups_after_load = True
                self._launch_task((
                    "inspect",
                    (self._snapshot, settings, self._inspect_selection),
                ))
                return
        except (InputRejected, ValueError) as error:
            messagebox.showwarning("无法查看", str(error), parent=self.root)
            return
        self._show_groups()

    @staticmethod
    def _clock(seconds):
        milliseconds = round(seconds * 1000)
        hours, remainder = divmod(milliseconds, 3600000)
        minutes, remainder = divmod(remainder, 60000)
        whole, fraction = divmod(remainder, 1000)
        return f"{hours:02d}:{minutes:02d}:{whole:02d}.{fraction:03d}"

    def _bound_group_media(self):
        if self._group_binding is None:
            raise InputRejected("分组窗口已关闭")
        snapshot, key, media, _ = self._group_binding
        current_media, current_key = self._group_media()
        if (
            snapshot is not self._snapshot or key != current_key
            or current_media is not media
        ):
            raise InputRejected("分组对应的输入或媒体已改变，请重新打开分组")
        return media, key

    def _update_mark_summary(self):
        try:
            _, key = self._group_media()
        except InputRejected:
            self._mark_summary_var.set("当前输入尚未就绪；已有标记不用于其他媒体")
            return
        count = len(self._marked_groups.get(key, ()))
        enabled = self._skip_marked.get()
        self._mark_summary_var.set(
            f"当前媒体已标记插播 {count} 组｜"
            + ("跳过已开启" if enabled else "跳过关闭，正式输出保留全部组")
        )

    def _show_groups(self):
        self._close_groups()
        try:
            media, key = self._group_media()
            if media is None:
                raise InputRejected("请先读取所选媒体的分组")
        except InputRejected as error:
            messagebox.showwarning("分组", str(error), parent=self.root)
            return
        colors = self.COLORS
        groups = media.groups
        window = ctk.CTkToplevel(self.root)
        self._group_window = window
        self._group_binding = (self._snapshot, key, media, groups)
        window.withdraw()
        window.title("分组预览与插播标记")
        window.configure(fg_color=colors["background"])
        window.grid_columnconfigure(0, weight=1)
        # 只有表格伸缩；标题、汇总和三排快捷按钮保留所需高度。
        window.grid_rowconfigure(1, weight=1)
        window.transient(self.root)
        window.protocol("WM_DELETE_WINDOW", self._close_groups)
        window.bind("<Escape>", lambda _: self._close_groups())

        header = ctk.CTkFrame(window, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(18, 10))
        ctk.CTkLabel(
            header,
            text="分组预览与插播标记",
            anchor="w",
            text_color=colors["text"],
            font=self._font(18, True),
        ).pack(anchor="w")
        group_help = ctk.CTkLabel(
            header,
            text="☑ 表示标记为插播，不是预览选择。点击勾选框或按空格切换；"
                 "Ctrl / Shift 多选用于批量操作。短组不一定是广告。",
            anchor="w",
            justify="left",
            text_color=colors["muted"],
            font=self._font(13),
        )
        group_help.pack(anchor="w", pady=(5, 0))

        frame = ctk.CTkFrame(
            window,
            fg_color=colors["surface"],
            border_width=1,
            border_color=colors["border"],
            corner_radius=9,
        )
        frame.grid(row=1, column=0, sticky="nsew", padx=20)
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(0, weight=1)
        tree = ttk.Treeview(
            frame,
            columns=("checked", "group", "start", "end", "duration", "count", "mark"),
            show="headings", selectmode="extended", height=12,
        )
        self._group_tree = tree
        for column, title, width in (
            ("checked", "插播", 55), ("group", "组", 50),
            ("start", "原时间起点", 135), ("end", "原时间终点", 135),
            ("duration", "时长秒", 90), ("count", "片段数", 75),
            ("mark", "查看线索", 210),
        ):
            tree.heading(column, text=title)
            tree.column(
                column, width=width, anchor="center",
                stretch=column == "mark",
            )
        self._bind_table_scaling(
            tree, "SteamDeskGroups.Treeview", fit_group_columns=True
        )
        scrollbar = ttk.Scrollbar(frame, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.grid(row=0, column=0, sticky="nsew", padx=(10, 0), pady=10)
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(0, 8), pady=10)
        marks = self._marked_groups.setdefault(key, set())
        for group in groups:
            tree.insert(
                "", "end", iid=str(group.index),
                values=(
                    "☑" if group.index in marks else "☐", group.index + 1,
                    self._clock(group.start), self._clock(group.end),
                    f"{group.duration:.3f}", len(group.segments), "",
                ),
            )
        tree.bind("<Button-1>", self._click_group_checkbox)
        tree.bind("<space>", self._toggle_selected_marks)
        tree.bind("<Double-1>", self._double_click_group)
        tree.bind("<<TreeviewSelect>>", lambda _: self._refresh_group_view())

        self._group_summary_var = tk.StringVar()
        group_summary = ctk.CTkLabel(
            window,
            textvariable=self._group_summary_var,
            anchor="w",
            justify="left",
            font=self._font(13),
            text_color=colors["muted"],
        )
        group_summary.grid(
            row=2, column=0, sticky="ew", padx=20, pady=(8, 4)
        )
        selection_bar = ctk.CTkFrame(window, fg_color="transparent")
        selection_bar.grid(
            row=3, column=0, sticky="ew", padx=20, pady=(2, 5)
        )
        for title, mode in (
            ("全选组", "all"), ("清空选择", "none"), ("选择短组", "short"),
        ):
            self._button(
                selection_bar,
                title,
                lambda m=mode: self._select_groups(m),
                width=106,
            ).pack(side="left", padx=(0, 8))
        operations = ctk.CTkFrame(window, fg_color="transparent")
        operations.grid(row=4, column=0, sticky="ew", padx=20, pady=5)
        buttons = []
        for title, command in (
            ("标记所选", lambda: self._mark_groups(True)),
            ("取消所选标记", lambda: self._mark_groups(False)),
            ("预览所选组", lambda: self._preview_groups("selected")),
            ("标记所选并关闭", self._mark_and_close),
        ):
            button = self._button(
                operations, title, command, width=138
            )
            button.pack(side="left", padx=(0, 8))
            buttons.append(button)
        self._group_action_buttons = tuple(buttons)

        footer = ctk.CTkFrame(window, fg_color="transparent")
        footer.grid(
            row=5, column=0, sticky="ew", padx=20, pady=(5, 18)
        )
        for title, command in (
            ("预览全部短组", lambda: self._preview_groups("short")),
            ("预览全部组", lambda: self._preview_groups("all")),
            ("打开输出目录", self._open_output_directory),
        ):
            self._button(
                footer, title, command, width=130
            ).pack(side="left", padx=(0, 8))
        self._button(
            footer, "完成并关闭", self._close_groups,
            primary=True, width=126,
        ).pack(side="right")
        self._refresh_group_view()
        window.update_idletasks()

        row_height = int(
            ttk.Style(tree).lookup(tree.cget("style"), "rowheight")
        )
        display_scale = row_height / 36.0
        area = self._window_work_area()
        available_width = max(
            1, area[2] - area[0] - round(32 * display_scale)
        )
        available_height = max(
            1, area[3] - area[1] - round(80 * display_scale)
        )

        # 列宽来自实际表头、数据和线索文字；按钮宽度来自各按钮
        # 自身请求尺寸，不使用已被窗口拉伸的按钮条宽度。
        table_width = self._fit_group_columns(tree)
        button_width = max(
            sum(
                button.winfo_reqwidth() + round(8 * display_scale)
                for button in bar.winfo_children()
            )
            for bar in (selection_bar, operations, footer)
        )
        width = min(
            available_width,
            max(
                table_width + scrollbar.winfo_reqwidth()
                + round(60 * display_scale),
                button_width + round(40 * display_scale),
            ),
        )
        logical_content_width = max(
            1, width / display_scale - 40
        )
        group_help.configure(wraplength=logical_content_width)
        group_summary.configure(wraplength=logical_content_width)
        window.update_idletasks()

        # 保留已经正确的 grid 空间分配。文字换行后的实际高度
        # 也计入固定内容，只有表格可见行数随剩余空间变化。
        tree.configure(height=1)
        window.update_idletasks()
        minimum_content_height = window.winfo_reqheight()
        fixed_height = minimum_content_height - row_height
        visible_rows = max(
            1,
            min(12, (available_height - fixed_height) // row_height),
        )
        tree.configure(height=visible_rows)
        window.update_idletasks()
        height = min(available_height, window.winfo_reqheight())
        window.minsize(
            max(1, round(width / display_scale)),
            max(
                1,
                round(
                    min(available_height, minimum_content_height)
                    / display_scale
                ),
            ),
        )
        self._position_window(window, area, width, height)
        window.deiconify()
        window.lift(self.root)
        window.wait_visibility()
        window.grab_set()
        tree.focus_set()

    def _refresh_group_view(self):
        if self._group_binding is None or self._group_tree is None:
            return
        _, key, _, groups = self._group_binding
        marks = self._marked_groups.get(key, set())
        selected = len(self._group_tree.selection())
        duration = 0.0
        for group in groups:
            marked = group.index in marks
            if marked:
                duration += group.duration
            clue = "已标记插播" if marked else (
                "短组，建议查看" if len(groups) > 1 and group.duration <= 60
                else "未标记"
            )
            self._group_tree.set(str(group.index), "checked", "☑" if marked else "☐")
            self._group_tree.set(str(group.index), "mark", clue)
        self._group_summary_var.set(
            f"共 {len(groups)} 组｜选中 {selected} 组｜"
            f"已标记 {len(marks)} 组，合计 {self._clock(duration)}｜"
            "标记立即保存在当前解析快照中；重新解析会清空"
        )
        for button in self._group_action_buttons:
            button.configure(state="normal" if selected else "disabled")
        self._update_mark_summary()

    def _select_groups(self, mode):
        if self._group_binding is None:
            return
        groups = self._group_binding[3]
        if mode == "all":
            selected = tuple(str(group.index) for group in groups)
        elif mode == "short":
            selected = tuple(
                str(group.index) for group in groups
                if len(groups) > 1 and group.duration <= 60
            )
        else:
            selected = ()
        self._group_tree.selection_set(selected)
        self._refresh_group_view()

    def _set_group_marks(self, indices, marked):
        self._bound_group_media()
        key = self._group_binding[1]
        marks = self._marked_groups.setdefault(key, set())
        if marked:
            marks.update(indices)
        else:
            marks.difference_update(indices)
        self._refresh_group_view()

    def _click_group_checkbox(self, event):
        tree = self._group_tree
        if (
            tree.identify_region(event.x, event.y) != "cell"
            or tree.identify_column(event.x) != "#1"
        ):
            return
        row = tree.identify_row(event.y)
        if not row:
            return "break"
        try:
            self._bound_group_media()
            key = self._group_binding[1]
            index = int(row)
            self._set_group_marks(
                (index,), index not in self._marked_groups.get(key, set())
            )
        except InputRejected as error:
            messagebox.showwarning("分组已失效", str(error), parent=self._group_window)
        return "break"

    def _toggle_selected_marks(self, event=None):
        if self._group_binding is None:
            return "break"
        try:
            self._bound_group_media()
            key = self._group_binding[1]
            selected = tuple(int(row) for row in self._group_tree.selection())
            marks = self._marked_groups.get(key, set())
            self._set_group_marks(selected, not all(index in marks for index in selected))
        except InputRejected as error:
            messagebox.showwarning("分组已失效", str(error), parent=self._group_window)
        return "break"

    def _mark_groups(self, marked):
        if self._is_busy() or self._closing:
            return False
        try:
            selected = tuple(int(row) for row in self._group_tree.selection())
            if not selected:
                return False
            self._set_group_marks(selected, marked)
            return True
        except InputRejected as error:
            messagebox.showwarning("分组已失效", str(error), parent=self._group_window)
            return False

    def _mark_and_close(self):
        if self._mark_groups(True):
            self._close_groups()

    def _double_click_group(self, event):
        tree = self._group_tree
        if tree.identify_region(event.x, event.y) != "cell":
            return
        if tree.identify_column(event.x) == "#1":
            return "break"
        row = tree.identify_row(event.y)
        if row:
            tree.selection_set(row)
            self._preview_groups("selected")
        return "break"

    def _preview_groups(self, mode):
        if self._is_busy() or self._closing or self._dialog_open:
            return
        try:
            self._bound_group_media()
            groups = self._group_binding[3]
            if mode == "all":
                selected = tuple(group.index for group in groups)
            elif mode == "short":
                selected = tuple(
                    group.index for group in groups
                    if len(groups) > 1 and group.duration <= 60
                )
            else:
                selected = tuple(int(row) for row in self._group_tree.selection())
            if not selected:
                raise InputRejected("没有选中分组；当前也可能没有短组")
            total_duration = sum(groups[index].duration for index in selected)
            if len(selected) > 1 or mode == "all":
                message = (
                    f"将分别生成 {len(selected)} 个预览文件，"
                    f"媒体时长合计 {self._clock(total_duration)}。\n"
                    "预览缓存保留；正式执行是否复用还取决于源版本确认。\n"
                )
                if len(selected) == len(groups):
                    message += "\n本次包含全部组，获取成本接近完整下载。\n"
                with self._dialog_scope():
                    accepted = messagebox.askyesno(
                        "确认分组预览", message + "\n是否继续？",
                        parent=self._group_window,
                    )
                if not accepted:
                    return
        except InputRejected as error:
            messagebox.showwarning("无法预览", str(error), parent=self._group_window)
            return
        self._on_start_execute(preview_groups=selected)

    def _open_output_directory(self):
        directory = self._outdir_var.get().strip()
        if not os.path.isdir(directory):
            messagebox.showwarning(
                "输出目录", "输出目录尚不存在", parent=self._group_window or self.root
            )
            return
        if os.name != "nt":
            messagebox.showinfo(
                "输出目录", os.path.abspath(directory),
                parent=self._group_window or self.root,
            )
            return
        try:
            os.startfile(os.path.abspath(directory))
        except OSError as error:
            messagebox.showerror(
                "无法打开目录", str(error), parent=self._group_window or self.root
            )

    def _output_path(self):
        directory = self._outdir_var.get().strip()
        name = self._outname_var.get().strip()
        extension = self._outfmt_var.get().strip()
        if not directory or not name:
            raise InputRejected("请填写输出目录及文件名")
        if (
            name in (".", "..") or any(character in name for character in '\\/:*?"<>|')
            or any(ord(character) < 32 for character in name)
            or name.endswith((" ", "."))
        ):
            raise InputRejected("输出文件名不合法")
        stem = name.split(".", 1)[0].upper()
        if stem in {"CON", "PRN", "AUX", "NUL"} or stem in {
            prefix + str(index) for prefix in ("COM", "LPT") for index in range(1, 10)
        }:
            raise InputRejected("输出文件名属于 Windows 保留名称")
        if extension not in (".mp4", ".mkv", ".ts"):
            raise InputRejected("输出格式不合法")
        return os.path.abspath(os.path.join(directory, name + extension))

    def _on_start_execute(self, preview_groups=()):
        if not self._guard_busy("开始执行"):
            return
        if self._snapshot is None:
            messagebox.showwarning("输入", "请先完成解析", parent=self.root)
            return
        if self._url_var.get().strip() != self._snapshot.source:
            messagebox.showwarning(
                "输入已改变",
                "当前输入与已装载快照不同，请重新解析后再执行。",
                parent=self.root,
            )
            return
        try:
            settings = self._read_settings()
            output = self._output_path()
            index = self._selected_variant_index()
            marks = ()
            if self._snapshot.kind != "directory":
                media, key = self._group_media()
                marks = tuple(sorted(self._marked_groups.get(key, set())))
                if (preview_groups or (self._skip_marked.get() and marks)) and media is None:
                    raise InputRejected("请先读取所选媒体的分组")
                if preview_groups:
                    bound_media, _ = self._bound_group_media()
                    if bound_media is not media:
                        raise InputRejected("预览媒体已改变")
            request = ExecutionRequest(
                self._snapshot, settings, index,
                self._selected_audio.get(),
                False if preview_groups else self._selected_subtitle.get(),
                output, os.path.splitext(output)[0] + ".subtitle.vtt",
                self._ffmpeg_var.get().strip(),
                float(self._cfg("ffprobe_timeout")), self._cleanup_var.get(),
                marked_groups=marks, skip_marked=self._skip_marked.get(),
                preview_groups=tuple(preview_groups),
            )
        except (InputRejected, ValueError) as error:
            messagebox.showwarning(
                "无法开始", str(error), parent=self._group_window or self.root
            )
            return
        self._close_groups()
        self._launch_task(("execute", (request,)))

    def _launch_task(self, action):
        # 主线程只保存可重试的冻结请求，不复制后台执行状态。
        # 首次启动与明确重试共用此入口，后台仍走唯一正式执行链路。
        if self._controller is not None or self._closing:
            raise RuntimeError("旧任务结果尚未消费，不能启动任务")
        kind, arguments = action
        if kind not in ("parse", "inspect", "execute"):
            raise ValueError("未知任务入口")
        controller = self._new_controller(kind != "execute")
        self._task_action = action
        if kind == "parse":
            controller.start_preview(*arguments)
        elif kind == "inspect":
            self._inspect_selection = arguments[2]
            self._open_groups_after_load = True
            controller.start_group_inspection(*arguments)
        else:
            controller.start_execution(*arguments)
        self._refresh_controls()
        self._log.see("end")
        self._log_msg("[任务] 已冻结参数，开始准备")

    def _show_network_failure(self, detail, action):
        if self._closing or self._dialog_open:
            return
        colors = self.COLORS
        choice = None
        with self._dialog_scope():
            window = ctk.CTkToplevel(self.root)
            window.title("资源获取失败：处理与恢复")
            window.geometry("740x480")
            window.minsize(620, 380)
            window.configure(fg_color=colors["background"])
            window.transient(self.root)
            try:
                ctk.CTkLabel(
                    window,
                    text="资源获取未完成",
                    anchor="w",
                    font=self._font(19, True),
                    text_color=colors["text"],
                ).pack(fill="x", padx=20, pady=(18, 4))
                ctk.CTkLabel(
                    window,
                    text="已有输出与缓存保留，请选择下一步处理方式",
                    anchor="w",
                    font=self._font(12),
                    text_color=colors["muted"],
                ).pack(fill="x", padx=20, pady=(0, 12))
                text = ctk.CTkTextbox(
                    window,
                    wrap="word",
                    corner_radius=9,
                    border_width=1,
                    border_color=colors["border"],
                    fg_color=colors["surface"],
                    text_color=colors["text"],
                    font=self._font(12),
                    spacing3=5,
                )
                text.pack(fill="both", expand=True, padx=20)
                text.insert(
                    "1.0",
                    detail + "\n\n"
                    "已提交输出和已记录缓存保留，任务没有被标记为成功。\n"
                    "重试原任务：使用失败任务的冻结参数和选择，不读取界面新值。\n"
                    "返回调整设置：检查主窗口代理、请求头、超时等；"
                    "点击开始执行时冻结新设置，不清空现有插播标记。\n"
                    "如果需要新的列表地址或新的列表正文，请明确重新解析；"
                    "重新解析会清空原分组标记。\n"
                    "本程序显式设置代理，不继承系统环境代理。"
                    "不会自动绕过 HTTPS 证书验证。",
                )
                text.configure(state="disabled")

                def finish(value):
                    nonlocal choice
                    choice = value
                    window.destroy()

                actions = ctk.CTkFrame(window, fg_color="transparent")
                actions.pack(fill="x", padx=20, pady=18)
                retry_button = self._button(
                    actions, "重试原任务",
                    lambda: finish("retry"),
                    primary=True, width=124,
                )
                retry_button.configure(
                    state="normal" if action is not None else "disabled"
                )
                retry_button.pack(side="left", padx=(0, 8))
                self._button(
                    actions, "返回调整设置",
                    lambda: finish("settings"), width=132,
                ).pack(side="left")
                self._button(
                    actions, "关闭",
                    lambda: finish("close"), width=90,
                ).pack(side="right")
                window.protocol("WM_DELETE_WINDOW", lambda: finish("close"))
                window.bind("<Escape>", lambda _: finish("close"))
                window.wait_visibility()
                window.grab_set()
                self.root.wait_window(window)
            finally:
                if window.winfo_exists():
                    if window.grab_current() is window:
                        window.grab_release()
                    window.destroy()
        if choice == "retry" and action is not None and not self._closing:
            if self._controller is None:
                self._launch_task(action)
        elif choice == "settings":
            self._detail_var.set(
                "请调整网络设置后重新执行；原解析快照与插播标记保留"
            )
            self._source_entry.focus_set()

    def _on_pause(self):
        controller = self._controller
        if controller:
            if controller.state == "paused":
                controller.resume()
            else:
                controller.pause()
            self._refresh_controls()

    def _on_cancel(self):
        controller = self._controller
        if controller:
            controller.cancel()
            self._refresh_controls()
            self._status_lbl.configure(text="正在取消，等待安全停止")

    def _on_close(self):
        if self._closing:
            return
        if self._dialog_open:
            return
        controller = self._controller
        if controller is not None:
            with self._dialog_scope():
                accepted = messagebox.askyesno(
                    "关闭程序",
                    "是否请求关闭程序？\n"
                    "仍在执行的任务将请求取消；工作线程退出并处理任务结果后关闭。\n"
                    "已提交输出保留，未完成任务的缓存保留。",
                    parent=self.root,
                )
            if not accepted:
                return
            self._closing = True
            if self._controller is controller:
                controller.cancel()
            if self._controller is None:
                self._destroy()
            else:
                self._refresh_controls()
        else:
            self._closing = True
            self._destroy()

    def _destroy(self):
        self._close_contact(restore_focus=False)
        if self._after_id is not None:
            self.root.after_cancel(self._after_id)
            self._after_id = None
        self.root.destroy()

    def _handle_event(self, event):
        controller = self._controller
        if controller is None or event.task_id != controller.task_id:
            return
        if event.kind == "state":
            state = controller.state
            self._status_lbl.configure(
                text=TaskController.LABELS.get(state, state)
            )
            if state == "cancelling":
                self._detail_var.set("正在取消｜等待当前操作安全停止")
            elif state == "paused":
                self._detail_var.set("已暂停资源获取｜点击继续恢复")
            elif state == "awaiting_confirmation":
                self._detail_var.set("等待用户确认或补充来源")
            elif state == "acquiring":
                self._detail_var.set("正在获取资源｜等待下载进度")
            self._refresh_controls()
        elif event.kind == "detail":
            if controller.state not in ("cancelling", "paused"):
                self._detail_var.set(str(event.payload))
        elif event.kind == "snapshot":
            self._preview_candidate = event.payload[0]
        elif event.kind == "log":
            self._log_msg(str(event.payload))
        elif event.kind == "progress":
            percent, stage, completed, total, transferred, speed, elapsed = event.payload
            if controller.state != "cancelling":
                self._progress_var.set(percent)
                self._status_lbl.configure(text=f"{stage}：{percent:.1f}%")
            self._stats_lbl.configure(
                text=f"资源 {completed}/{total} | 本次网络读取 {transferred / 1048576:.2f} MiB"
                f" | 速度 {speed / 1024:.1f} KiB/s | 用时 {elapsed:.1f}s"
            )
            if controller.state == "acquiring":
                self._detail_var.set(
                    f"获取资源：{completed}/{total}"
                    f"｜本次网络读取 {transferred / 1048576:.2f} MiB"
                    f"｜速度 {speed / 1024:.1f} KiB/s"
                )
        elif event.kind == "source_required":
            if controller.state != "awaiting_confirmation" or self._closing:
                return
            if self._dialog_open:
                self.root.after(30, lambda e=event: self._handle_event(e))
                return
            with self._dialog_scope():
                answer = simpledialog.askstring(
                    "补充列表来源",
                    event.payload + "\n\n"
                    "粘贴当前这份 M3U8 原来的完整网址，"
                    "或浏览器中该请求的信息。\n"
                    "不是网页播放地址；不会自动导入 Cookie 等请求头。\n"
                    "已有本地资源保持本地，仅补充缺失引用的网络基础位置。\n"
                    "取消后停止本次装载，不启动媒体下载。",
                    parent=self.root,
                )
            if self._controller is controller and not self._closing:
                controller.answer_source(answer)
        elif event.kind == "confirm":
            if controller.state != "awaiting_confirmation" or self._closing:
                return
            # 其他主线程模态交互结束后再处理，不同时创建两个确认。
            if self._dialog_open:
                self.root.after(30, lambda e=event: self._handle_event(e))
                return
            with self._dialog_scope():
                accepted = messagebox.askyesno(
                    "确认本次输出计划", event.payload, parent=self.root
                )
            if self._controller is controller and not self._closing:
                controller.answer(accepted)
        elif event.kind == "output_committed":
            self._log_msg("[已提交] " + event.payload)
        elif event.kind == "worker_finished":
            if controller.alive:
                self.root.after(20, lambda e=event: self._handle_event(e))
                return
            # 此处已经确认旧线程退出；释放入口后才能明确重试。
            result = event.payload
            preview = self._preview_job
            action = self._task_action
            self._task_action = None
            if result.status == "succeeded":
                self._detail_var.set(
                    "输入装载完成" if preview
                    else f"任务完成｜已提交 {len(result.committed_outputs)} 个输出"
                )
            elif result.status == "cancelled":
                self._detail_var.set(
                    f"任务已取消｜已提交 {len(result.committed_outputs)} 个输出，"
                    "未完成缓存保留"
                )
            else:
                self._detail_var.set(
                    f"任务失败｜类别：{result.category or '未知'}"
                    "｜详情见日志"
                )
            if preview and result.status == "succeeded" and self._preview_candidate:
                self._snapshot = self._preview_candidate
                self._show_snapshot(self._snapshot)
                if self._inspect_selection is not None:
                    self._tree.selection_set(f"stream_{self._inspect_selection}")
            open_groups = (
                self._open_groups_after_load and result.status == "succeeded"
            )
            self._open_groups_after_load = False
            self._inspect_selection = None
            self._controller = None
            self._refresh_controls()
            if open_groups and not self._closing:
                self._show_groups()
            if preview and result.status == "cancelled" and self._snapshot is None:
                self._parse_status.configure(text="装载已取消；可重新解析并补充来源")
            if self._closing:
                detail = (
                    f"[任务结束] task_id={event.task_id} "
                    f"status={result.status} category={result.category or 'none'}"
                )
                if result.error:
                    detail += "\n" + result.error
                if result.committed_outputs:
                    detail += (
                        "\n以下输出已经提交并保留：\n"
                        + "\n".join(result.committed_outputs)
                    )
                self._log_msg(detail)
                self._destroy()
                return
            # 模态交互期间只记录结果，避免重入第二个结果弹窗。
            show_dialog = not self._dialog_open
            if result.status == "succeeded":
                self._status_lbl.configure(text="装载完成" if preview else "全部必需输出已提交")
                if not preview and show_dialog:
                    with self._dialog_scope():
                        messagebox.showinfo(
                            "完成", "\n".join(result.committed_outputs), parent=self.root
                        )
            else:
                detail = result.error
                if result.committed_outputs:
                    detail += "\n\n以下输出已经提交并保留：\n" + "\n".join(result.committed_outputs)
                self._status_lbl.configure(
                    text="部分提交" if result.committed_outputs
                    else ("已取消" if result.status == "cancelled" else "失败")
                )
                self._log_msg(f"[{result.category}] {detail}")
                if result.status == "failed":
                    if result.category in (
                        "tls_certificate", "tls_connection", "acquisition",
                    ):
                        # 若其他模态交互尚未结束，不能丢掉恢复入口，
                        # 也不能在其内部再嵌套一个结果窗口。
                        self.root.after(
                            0,
                            lambda d=detail, a=action: self._defer_network_failure(d, a),
                        )
                    elif show_dialog:
                        with self._dialog_scope():
                            messagebox.showerror(
                                "任务未全部完成", detail, parent=self.root
                            )

    def _defer_network_failure(self, detail, action):
        if self._closing:
            return
        if self._dialog_open:
            self.root.after(
                50, lambda: self._defer_network_failure(detail, action)
            )
            return
        if self._controller is not None:
            # 用户已经主动开始其他任务：不再弹旧任务恢复窗口，
            # 其错误事实已保留在日志中。
            return
        self._show_network_failure(detail, action)

    def _poll_queue(self):
        self._after_id = None
        for _ in range(100):
            try:
                event = self._queue.get_nowait()
            except queue.Empty:
                break
            self._handle_event(event)
            if self._closing and self._controller is None:
                return
        self._after_id = self.root.after(
            max(1, int(self._cfg("ui_poll_interval_ms"))), self._poll_queue
        )


if __name__ == "__main__":
    SteamDeskApp().run()
