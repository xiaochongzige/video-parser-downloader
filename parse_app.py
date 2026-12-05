"""
视频解析下载器 — 独立单页工具
==================================================================
从「快手视频去重工具」的「视频解析」区整体提取，功能点一一对应：

  ① 粘贴：一键读剪贴板；支持整段分享文案，自动从中文里抽出链接
  ② 解析：四通道（spapi / alldown / videoparse / 本地直解），快手走本地 SSR
  ③ 直链探测：HEAD/Range 取大小与类型；探测不过会提示「下载时复核」
  ④ 下载：Range 分块多线程 + 断点续传 + 实时速度/剩余时间；直链过期自动重解析一次
  ⑤ 落盘：按视频名建独立文件夹，视频与平台原封面同名同目录
  ⑥ 记录：时间/平台/标题/大小/状态；双击重下、复制直链、清空记录
  ⑦ 规格：下载完用 ffprobe 读分辨率与时长（同目录放 ffprobe.exe 即启用）
  ⑧ 更新：顶栏「检查更新」拉 GitHub Releases，有新版本直接下载、校验、替换 exe 并重启

配置在同目录 parse_config.ini：输出目录 / 分段线程数 / 封面开关 / 更新仓库。
命令行模式（不弹界面，便于批处理与自检）：
  parse_app.exe --cli "https://v.kuaishou.com/xxxx" [--dir 输出目录]
  parse_app.exe --check-update            只查版本，退出码 3 = 有新版本
  parse_app.exe --self-update [--no-restart]   下载并替换自身

依赖：标准库 + pycryptodome（加密响应解密，缺了只是少一条通道）
"""

from __future__ import annotations

import configparser
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import version as V
import updater as UP
import video_parser as vp
import video_download as vd

APP_TITLE = "视频解析下载器"
APP_SUB = "抖音 / 快手 / B站 / 小红书 · 无水印原片"

# ---------- 深色配色（与原工具一致，换机器不会撞主题） ----------
BG        = "#0c1917"
CARD      = "#112320"
CARD_HEAD = "#162b27"
BORDER    = "#234a44"
FIELD     = "#091412"
ACCENT    = "#2fd4c4"
ACCENT_D  = "#1c9488"
TEXT      = "#d7ebe8"
MUTED     = "#779b95"
GREEN     = "#4ade80"
RED       = "#f0746a"
FONT      = ("Microsoft YaHei UI", 10)
FONT_B    = ("Microsoft YaHei UI", 10, "bold")
FONT_SM   = ("Microsoft YaHei UI", 9)
FONT_T    = ("Microsoft YaHei UI", 19, "bold")

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
CONFIG_NAME = "parse_config.ini"

CFG_DEFAULTS = {
    "out_dir": "",          # 空 = 程序目录 / downloads
    "segments": "8",        # 分段下载线程数
    "download_cover": "1",  # 是否顺带保存平台原封面
}

# 更新相关配置单独一段：[update]，与下载参数分开放
UPDATE_DEFAULTS = {
    "repo": "",             # 空 = version.DEFAULT_REPO
    "check_on_start": "1",  # 1 = 启动时静默检查一次（只提示，不自动下载）
}


# ---------------- 路径与配置 ----------------
def app_dir() -> Path:
    """冻结版取 exe 所在目录，源码运行取本文件目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def read_config() -> dict:
    cfg = dict(CFG_DEFAULTS)
    cfg.update(UPDATE_DEFAULTS)
    p = app_dir() / CONFIG_NAME
    if not p.is_file():
        write_config(cfg)
        return cfg
    cp = configparser.ConfigParser()
    try:
        cp.read(p, encoding="utf-8")
        if cp.has_section("download"):
            for k in CFG_DEFAULTS:
                if cp.has_option("download", k):
                    cfg[k] = cp.get("download", k).strip()
        if cp.has_section("update"):
            for k in UPDATE_DEFAULTS:
                if cp.has_option("update", k):
                    cfg[k] = cp.get("update", k).strip()
    except Exception:
        pass            # 配置坏了不影响启动，按默认值跑
    return cfg


def write_config(cfg: dict) -> None:
    """手写 ini 保留注释；临时文件 + os.replace 原子替换，避免写一半截断。"""
    p = app_dir() / CONFIG_NAME
    repo = (cfg.get("repo") or "").strip()
    text = (
        "; 视频解析下载器 配置（UTF-8，改完重启生效）\n"
        "; out_dir 留空 = 程序目录\\downloads\n"
        "[download]\n"
        f"out_dir = {cfg.get('out_dir', '').strip()}\n"
        f"segments = {cfg.get('segments', '8')}\n"
        f"download_cover = {cfg.get('download_cover', '1')}\n"
        "\n"
        "; 检查更新的仓库，留空 = 内置默认仓库（owner/repo）\n"
        "; check_on_start：1 = 启动时静默检查一次，0 = 只在点按钮时检查\n"
        "[update]\n"
        f"repo = {repo}\n"
        f"check_on_start = {cfg.get('check_on_start', '1')}\n"
    )
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


# ---------------- 小部件 ----------------
def setup_style() -> ttk.Style:
    st = ttk.Style()
    st.theme_use("clam")
    st.configure("Treeview", background=CARD, fieldbackground=FIELD, foreground=TEXT,
                 rowheight=28, borderwidth=0, highlightthickness=0, font=FONT_SM)
    st.configure("Treeview.Heading", background=CARD_HEAD, foreground=ACCENT,
                 relief="flat", borderwidth=0, font=FONT_B)
    st.map("Treeview.Heading", background=[("active", BORDER)])
    st.map("Treeview", background=[("selected", ACCENT_D)],
           foreground=[("selected", "#071210")])
    st.configure("TProgressbar", background=ACCENT, troughcolor=FIELD,
                 borderwidth=0, thickness=8, lightcolor=ACCENT, darkcolor=ACCENT)
    st.configure("TScrollbar", background=CARD_HEAD, troughcolor=FIELD,
                 borderwidth=0, arrowcolor=ACCENT, relief="flat")
    st.map("TScrollbar", background=[("active", BORDER)])
    return st


def mkbtn(parent, text, cmd, primary=False, width=None, font=None):
    return tk.Button(
        parent, text=text, command=cmd, font=font or FONT_SM, bd=0, relief="flat",
        bg=ACCENT if primary else CARD_HEAD,
        fg=BG if primary else ACCENT,
        activebackground=ACCENT_D if primary else BORDER,
        activeforeground=BG if primary else ACCENT,
        disabledforeground="#41615d",
        width=width, padx=8, pady=6, cursor="hand2", highlightthickness=0)


class Card(tk.Frame):
    """深色卡片：标题栏 + 内容区，细描边。"""

    def __init__(self, master, title: str, subtitle: str = "", tag: str = ""):
        super().__init__(master, bg=CARD, highlightbackground=BORDER,
                         highlightthickness=1, bd=0)
        head = tk.Frame(self, bg=CARD_HEAD, height=36)
        head.pack(fill="x")
        head.pack_propagate(False)
        tk.Label(head, text=title, bg=CARD_HEAD, fg=TEXT, font=FONT_B).pack(
            side="left", padx=12)
        if subtitle:
            tk.Label(head, text=subtitle, bg=CARD_HEAD, fg=MUTED,
                     font=FONT_SM).pack(side="left", padx=(2, 0))
        if tag:
            tk.Label(head, text=tag, bg=CARD_HEAD, fg=MUTED,
                     font=FONT_SM).pack(side="right", padx=12)
        self.head = head
        self.body = tk.Frame(self, bg=CARD)
        self.body.pack(fill="both", expand=True, padx=10, pady=10)


# ---------------- 媒体规格探测 ----------------
# 有 ffprobe.exe 就用它（更准，支持所有容器）；没有就走内置 MP4 头解析。
# 独立 exe 不捆绑 ffprobe（单文件 80MB），但「规格」这项功能不能丢。

def _iter_boxes(f, start: int, end: int):
    """遍历 [start,end) 内的 ISO BMFF box，产出 (type, payload_start, box_end)。"""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        head = f.read(8)
        if len(head) < 8:
            return
        size = int.from_bytes(head[:4], "big")
        typ = head[4:8]
        if size == 1:                       # 64 位 largesize
            ext = f.read(8)
            if len(ext) < 8:
                return
            size = int.from_bytes(ext, "big")
            payload = pos + 16
        elif size == 0:                     # 一直延续到文件尾
            size = end - pos
            payload = pos + 8
        else:
            payload = pos + 8
        if size < 8 or pos + size > end:
            return
        yield typ, payload, pos + size
        pos += size


def _find_moov(f, total: int) -> tuple[int, int] | None:
    """定位 moov：先按顶层 box 顺序找，未 faststart 的文件再扫尾部 8MB。"""
    for typ, ps, pe in _iter_boxes(f, 0, total):
        if typ == b"moov":
            return ps, pe
    tail = max(0, total - 8 * 1024 * 1024)
    f.seek(tail)
    blob = f.read(total - tail)
    i = blob.rfind(b"moov")
    if i < 4:
        return None
    box_start = tail + i - 4
    f.seek(box_start)
    head = f.read(8)
    if len(head) < 8:
        return None
    size = int.from_bytes(head[:4], "big")
    if not (8 <= size <= total - box_start):
        return None
    return box_start + 8, box_start + size


def probe_mp4(p: Path) -> str:
    """读 MP4/MOV 的 mvhd（时长）与 tkhd（宽高）。失败返回空串。

    mvhd v0: timescale@12 / duration@16；v1: @20 / @24
    tkhd v0: width@76 height@80（16.16 定点）；v1: @88 / @92
    """
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            total = f.tell()
            f.seek(0)
            got = _find_moov(f, total)
            if not got:
                return ""
            ms, me = got
            dur = 0.0
            w = h = 0
            for typ, ps, pe in _iter_boxes(f, ms, me):
                if typ == b"mvhd":
                    f.seek(ps)
                    ver = f.read(1)[0]
                    if ver == 1:
                        f.seek(ps + 20)
                        scale = int.from_bytes(f.read(4), "big")
                        f.seek(ps + 24)
                        ticks = int.from_bytes(f.read(8), "big")
                    else:
                        f.seek(ps + 12)
                        scale = int.from_bytes(f.read(4), "big")
                        f.seek(ps + 16)
                        ticks = int.from_bytes(f.read(4), "big")
                    if scale:
                        dur = ticks / scale
                elif typ == b"trak":
                    for t2, p2, _e2 in _iter_boxes(f, ps, pe):
                        if t2 != b"tkhd":
                            continue
                        f.seek(p2)
                        ver = f.read(1)[0]
                        f.seek(p2 + (88 if ver == 1 else 76))
                        bw = int.from_bytes(f.read(4), "big") >> 16
                        bh = int.from_bytes(f.read(4), "big") >> 16
                        if bw and bh and bw * bh > w * h:
                            w, h = bw, bh       # 取面积最大的轨（视频轨）
            parts = []
            if w and h:
                parts.append(f"{w}x{h}")
            if dur > 0:
                parts.append(f"{int(dur // 60):02d}:{int(dur % 60):02d}")
            return " · ".join(parts)
    except Exception:
        return ""


# ---------------- 主程序 ----------------
class ParseApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = read_config()
        self.msg_q: queue.Queue = queue.Queue()
        self.parsed: vp.ParseResult | None = None
        self.parsing = False
        self.downloading = False
        self.dl_cancel = threading.Event()
        self.hist: list[dict] = []
        self.hist_last_iid = ""
        self._hist_seq = 0
        self._live_mark = None
        # 更新状态：busy=正在查，downloading=正在下，info=最近一次检查结果
        self.upd_busy = False
        self.upd_downloading = False
        self.upd_info: dict | None = None
        self.upd_cancel = threading.Event()
        self._build()
        self._pump()

    # ---------- 界面骨架 ----------
    def _build(self):
        self.root.title(APP_TITLE)
        self.root.geometry("1160x860")
        self.root.minsize(980, 700)
        self.root.configure(bg=BG)
        setup_style()

        main = tk.Frame(self.root, bg=BG)
        main.pack(fill="both", expand=True, padx=16, pady=12)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(2, weight=1)

        # 顶栏
        head = tk.Frame(main, bg=BG)
        head.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        tk.Label(head, text=APP_TITLE, bg=BG, fg=TEXT, font=FONT_T).pack(side="left")
        tk.Label(head, text="  " + APP_SUB, bg=BG, fg=MUTED,
                 font=FONT_SM).pack(side="left", pady=(9, 0))
        self.chan_lbl = tk.Label(head, text="● 通道就绪", bg=BG, fg=MUTED, font=FONT_SM)
        self.chan_lbl.pack(side="right", pady=(9, 0))
        # 版本号 + 检查更新：放在顶栏右侧，不占内容区
        self.upd_btn = mkbtn(head, "检查更新", self.check_update, width=9)
        self.upd_btn.pack(side="right", padx=(10, 0), pady=(5, 0))
        self.ver_lbl = tk.Label(head, text=f"v{V.APP_VERSION}", bg=BG, fg=MUTED,
                                font=FONT_SM)
        self.ver_lbl.pack(side="right", padx=(8, 0), pady=(9, 0))

        self._build_input(main)
        self._build_result(main)
        self._build_status(main)

    def _build_input(self, main):
        card = Card(main, "解析下载", "无水印原片 · 支持整段分享文案", "粘贴即可")
        card.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        b = card.body
        b.columnconfigure(0, weight=1)

        # 第一行：输入框 + 粘贴 + 解析
        row_in = tk.Frame(b, bg=CARD)
        row_in.grid(row=0, column=0, sticky="ew")
        row_in.columnconfigure(0, weight=1)
        self.url_var = tk.StringVar()
        self.url_entry = tk.Entry(
            row_in, textvariable=self.url_var, bg=FIELD, fg=TEXT,
            insertbackground=ACCENT, relief="flat", font=FONT,
            highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT)
        self.url_entry.grid(row=0, column=0, sticky="ew", ipady=7, padx=(0, 8))
        self.url_entry.bind("<Return>", lambda _e: self.do_parse())
        mkbtn(row_in, "粘贴", self.paste_link, width=5).grid(
            row=0, column=1, sticky="ew", padx=(0, 8))
        self.parse_btn = mkbtn(row_in, "解析", self.do_parse, primary=True, width=6)
        self.parse_btn.grid(row=0, column=2, sticky="ew")

        # 第二行：提示（解析结果摘要 / 当前保存目录）
        # 固定两行高：解析成功时文字会从 1 行涨到 2 行，不锁高度会让
        # 整张卡片重排，把下面的按钮和表格瞬间压扁（截图上很明显）
        self.info_lbl = tk.Label(
            b, text="", bg=CARD, fg=MUTED, font=FONT_SM, height=2,
            anchor="nw", justify="left", wraplength=1060)
        self.info_lbl.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self._refresh_info()

        # 第三行：动作按钮
        act = tk.Frame(b, bg=CARD)
        act.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        for c in range(5):
            act.columnconfigure(c, weight=1)
        self.dl_btn = mkbtn(act, "下载视频", self.do_download, primary=True)
        self.dl_btn.grid(row=0, column=0, sticky="ew", padx=(0, 5))
        self.dl_btn.configure(state="disabled")
        self.copy_btn = mkbtn(act, "复制直链", self.copy_direct)
        self.copy_btn.grid(row=0, column=1, sticky="ew", padx=5)
        self.copy_btn.configure(state="disabled")
        mkbtn(act, "打开下载目录", self.open_dl_dir).grid(
            row=0, column=2, sticky="ew", padx=5)
        mkbtn(act, "选择输出目录", self.choose_dir).grid(
            row=0, column=3, sticky="ew", padx=5)
        self.state_lbl = tk.Label(act, text="● 待解析", bg=CARD, fg=MUTED, font=FONT_SM)
        self.state_lbl.grid(row=0, column=4, sticky="e", padx=(5, 0))

    def _build_result(self, main):
        card = Card(main, "解析记录", "本次运行的解析与下载结果 · 下方实时输出",
                    "双击一行重新下载")
        card.grid(row=2, column=0, sticky="nsew")
        hb = card.body
        hb.columnconfigure(0, weight=1)
        hb.rowconfigure(0, weight=0)
        hb.rowconfigure(1, weight=1)

        cols = ("t", "plat", "title", "size", "status")
        self.tree = ttk.Treeview(hb, columns=cols, show="headings", height=3)
        for key, text, w, anc in (("t", "时间", 70, "center"),
                                  ("plat", "平台", 70, "center"),
                                  ("title", "标题", 420, "w"),
                                  ("size", "大小", 90, "center"),
                                  ("status", "状态", 130, "center")):
            self.tree.heading(key, text=text)
            self.tree.column(key, width=w, anchor=anc, minwidth=50,
                             stretch=(key == "title"))
        self.tree.grid(row=0, column=0, sticky="nsew")
        tsb = ttk.Scrollbar(hb, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tsb.set)
        tsb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<Double-1>", lambda _e: self.redownload_selected())

        # 打印区：解析详情 / 下载进度 / 完成提示
        box = tk.Frame(hb, bg=CARD)
        box.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.out = tk.Text(
            box, height=14, bg=FIELD, fg=TEXT, insertbackground=ACCENT,
            relief="flat", font=("Consolas", 10), wrap="char", padx=10, pady=8,
            spacing1=2, spacing3=1, highlightthickness=1,
            highlightbackground=BORDER, highlightcolor=ACCENT, state="disabled")
        self.out.grid(row=0, column=0, sticky="nsew")
        osb = ttk.Scrollbar(box, orient="vertical", command=self.out.yview)
        self.out.configure(yscrollcommand=osb.set)
        osb.grid(row=0, column=1, sticky="ns")
        self.out.tag_configure("hd", foreground=ACCENT,
                               font=("Microsoft YaHei UI", 9, "bold"))
        self.out.tag_configure("ok", foreground=GREEN)
        self.out.tag_configure("err", foreground=RED)
        self.out.tag_configure("dim", foreground=MUTED)
        self.out.tag_configure("live", foreground="#ffd166")
        self._pout("就绪。粘贴分享文案后点「解析」，这里会打印标题、作者、介绍、"
                   "大小与直链。", "dim")

        # 底部行：上次下载 / 三个操作
        hrow = tk.Frame(hb, bg=CARD)
        hrow.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        hrow.columnconfigure(0, weight=1)
        self.dl_now_lbl = tk.Label(hrow, text="", bg=CARD, fg=MUTED,
                                   font=FONT_SM, anchor="w")
        self.dl_now_lbl.grid(row=0, column=0, sticky="ew", padx=(0, 10))
        mkbtn(hrow, "重新下载选中", self.redownload_selected).grid(
            row=0, column=1, sticky="ew", padx=(0, 6))
        mkbtn(hrow, "打开文件位置", self.open_selected_file).grid(
            row=0, column=2, sticky="ew", padx=(0, 6))
        mkbtn(hrow, "清空记录", self.clear_hist).grid(row=0, column=3, sticky="ew")

    def _build_status(self, main):
        bar = tk.Frame(main, bg=BG)
        bar.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        self.pbar = ttk.Progressbar(bar, mode="determinate", length=200)
        self.pbar.pack(side="right", fill="x", expand=True, padx=(16, 6))
        self.pct_lbl = tk.Label(bar, text="0%", bg=BG, fg=MUTED,
                                font=FONT_SM, width=8)
        self.pct_lbl.pack(side="right")
        self.pbar_lbl = tk.Label(bar, text="● 待机", bg=BG, fg=MUTED, font=FONT_B)
        self.pbar_lbl.pack(side="left")

    # ---------- 输出目录 ----------
    def _download_dir(self) -> Path:
        custom = (self.cfg.get("out_dir") or "").strip()
        d = Path(custom) if custom else (app_dir() / "downloads")
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _refresh_info(self):
        self.info_lbl.configure(
            text=f"粘贴整段分享文案即可，程序自动提取链接；"
                 f"下载目录：{self._download_dir()}", fg=MUTED)

    def choose_dir(self):
        cur = self._download_dir()
        d = filedialog.askdirectory(title="选择视频保存目录", initialdir=str(cur))
        if not d:
            return
        self.cfg["out_dir"] = str(Path(d))
        write_config(self.cfg)
        self._refresh_info()
        self._pout(f"[CFG] 输出目录已改为 {d}", "dim")
        self._log_status("目录已保存", GREEN)

    def open_dl_dir(self):
        d = self._download_dir()
        try:
            os.startfile(str(d))       # noqa: S606 — Windows 资源管理器
        except Exception as e:
            messagebox.showerror("打开失败", str(e))

    # ---------- 打印区 ----------
    def _pout(self, text: str, tag: str = ""):
        """追加一行；tag 决定颜色（hd/ok/err/dim/live）。"""
        if not hasattr(self, "out"):
            return
        self.out.configure(state="normal")
        if self._live_mark is not None:
            # 实时行没闭合时先断行，避免新内容粘在百分比后面
            self.out.insert("end", "\n")
            self._live_mark = None
        self.out.insert("end", text + "\n", (tag,) if tag else ())
        self.out.see("end")
        self.out.configure(state="disabled")

    def _pout_live(self, text: str, tag: str = "live"):
        """刷新同一行：进度回调每秒数十次，逐条追加会把区刷爆。"""
        if not hasattr(self, "out"):
            return
        self.out.configure(state="normal")
        if self._live_mark is None:
            if self.out.index("end-1c") != self.out.index("end-1c linestart"):
                self.out.insert("end", "\n")
            self._live_mark = self.out.index("end-1c")
            self.out.insert("end", text, (tag,))
        else:
            self.out.delete(self._live_mark, "end-1c")
            self.out.insert(self._live_mark, text, (tag,))
        self.out.see("end")
        self.out.configure(state="disabled")

    def _log_status(self, text: str, fg: str = MUTED):
        self.pbar_lbl.configure(text=f"● {text}", fg=fg)

    # ---------- 粘贴 / 解析 ----------
    def paste_link(self):
        try:
            txt = self.root.clipboard_get()
        except Exception:
            txt = ""
        if not txt.strip():
            messagebox.showinfo("提示", "剪贴板是空的，先复制分享内容")
            return
        self.url_var.set(txt.strip())
        self.state_lbl.configure(text="● 已粘贴", fg=MUTED)

    def do_parse(self):
        if self.parsing or self.downloading:
            return
        text = self.url_var.get().strip()
        if not text:
            messagebox.showinfo("提示", "先粘贴抖音或快手分享链接 / 文案")
            return
        self.parsing = True
        self.parsed = None
        self.parse_btn.configure(state="disabled")
        self.dl_btn.configure(state="disabled")
        self.copy_btn.configure(state="disabled")
        self.state_lbl.configure(text="● 解析中…", fg=ACCENT)
        self._log_status("解析中…", ACCENT)
        self._pout("─" * 64, "dim")
        self._pout(f"… 解析中：{re.sub(r'\\s+', ' ', text)[:90]}", "dim")
        threading.Thread(target=self._parse_worker, args=(text,), daemon=True).start()

    def _parse_worker(self, text: str):
        try:
            r = vp.parse(text, log=lambda m: self.msg_q.put(("log", m)))
        except Exception as e:
            self.msg_q.put(("parse_fail", f"{type(e).__name__}: {e}"))
            return
        self.msg_q.put(("parse_ok", r))

    def _apply_parse(self, r: vp.ParseResult):
        self.parsing = False
        self.parse_btn.configure(state="normal")
        if not r.ok:
            self.parsed = None
            self.state_lbl.configure(text="● 解析失败", fg=RED)
            self._log_status("解析失败", RED)
            self.dl_btn.configure(state="disabled")
            self.copy_btn.configure(state="disabled")
            self._pout("─" * 64, "dim")
            self._pout(f"✖ 解析失败 · {r.platform_name or '未知平台'}", "err")
            self._pout(f"  原因：{r.msg or '未取到视频源'}", "err")
            self._pout("  建议：换一条分享链接；确认作品未删除、未设私密、不是主页链接", "dim")
            return

        self.parsed = r
        ok, total, ctype = vp.probe(r.video)
        size = f"{total / 1048576:.1f} MB" if total else ""

        raw_title = (r.title or "").replace("\n", " ").strip()
        # 快手标题本身是「#话题 #话题 正文」，去话题标签取正文当视频名
        plain = re.sub(r"#[^#\s]+", " ", raw_title)
        plain = re.sub(r"\s+", " ", plain).strip(" ·-")
        name = plain[:48] or raw_title[:48] or "（无标题）"
        author = f" · @{r.author}" if r.author else ""

        self.state_lbl.configure(text=f"● {r.platform_name} · 成功 {r.elapsed}s", fg=GREEN)
        self._log_status("解析成功", GREEN)
        self.info_lbl.configure(
            text=f"{raw_title[:70]}{author} · {size or '大小未知'}"
                 f"　｜　保存到：{self._download_dir()}", fg=TEXT)
        self.dl_btn.configure(state="normal")
        self.copy_btn.configure(state="normal")

        self._pout("─" * 64, "dim")
        self._pout(f"▶ 解析成功 · {r.platform_name} · 通道 {r.channel} · 耗时 {r.elapsed}s", "hd")
        self._pout(f"  视频名：{name}", "ok")
        self._pout(f"  作品介绍：{raw_title or '（无）'}")
        self._pout(f"  作者：{'@' + r.author if r.author else '—'}")
        self._pout(f"  平台：{r.platform_name}（{r.platform}） · 类型：{ctype or '未知'}")
        self._pout(f"  大小：{size or '未知'}"
                   f"{'' if total else '（直链探测未通过，下载时复核）'}")
        self._pout(f"  直链：{(r.video or '—')[:120]}", "dim")
        if r.video and len(r.video) > 120:
            self._pout(f"        {r.video[120:240]}", "dim")
        if r.cover:
            kind = {"custom": "作者自定义", "frame": "系统抽帧"}.get(r.cover_kind, "未知")
            self._pout(f"  封面：{r.cover[:110]}（{kind}，下载视频时一并保存）", "dim")
        self._hist_add(r, size)
        if not ok:
            self._pout("  ⚠ 直链探测未通过，下载可能失败；程序会自动重解析一次", "err")

    def copy_direct(self):
        if not self.parsed or not self.parsed.video:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.parsed.video)
        self.state_lbl.configure(text="● 直链已复制", fg=GREEN)

    # ---------- 下载 ----------
    def do_download(self):
        if self.downloading:
            return
        if not self.parsed or not self.parsed.ok:
            self.do_parse()
            return
        r = self.parsed
        if r.is_image_post:
            messagebox.showinfo("提示", "这是图文作品，本工具只做视频下载")
            return
        self.downloading = True
        self.dl_cancel.clear()
        self.dl_btn.configure(state="disabled")
        self.parse_btn.configure(state="disabled")
        self.state_lbl.configure(text="● 连接直链…", fg=ACCENT)
        self._log_status("下载中", ACCENT)
        self._pout(f"  … 开始下载：{(r.title or '')[:40]}", "dim")
        threading.Thread(target=self._dl_worker, args=(r,), daemon=True).start()

    def _dl_bundle_dir(self, r: vp.ParseResult) -> Path:
        """输出目录/<视频名>/，视频与原封面同放。

        平铺在根目录时多条视频的封面会混在一起分不清归属；按清洗后的标题
        分文件夹，一次下载一个。已有完成品的同名目录改用 <名字>(2)(3)；
        空目录或只剩 .part 断点则复用，保证中断后还能续传。
        """
        reserved = ({"CON", "PRN", "AUX", "NUL"} |
                    {f"COM{i}" for i in range(1, 10)} |
                    {f"LPT{i}" for i in range(1, 10)})
        vexts = (".mp4", ".m4v", ".mov", ".webm", ".flv", ".ts", ".mkv", ".avi")
        out = self._download_dir()
        base = vp.safe_name(r.title or r.platform_name or "video", "video")
        if base.upper() in reserved:        # Windows 设备名不能当目录名
            base = "_" + base
        d = out / base
        i = 2
        while d.is_dir() and any(
            p.is_file() and p.stat().st_size > 0 and p.suffix.lower() in vexts
            for p in d.iterdir()
        ):
            d = out / f"{base}({i})"
            i += 1
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _dl_side_cover(self, r, dst: Path, log):
        """视频落盘后顺带保存平台封面；失败只告警，不改变下载结果。"""
        if not vd.cover_enabled(self.cfg):
            return
        if not getattr(r, "cover", ""):
            log("[DL] 本次解析未返回封面地址，跳过封面下载")
            return
        try:
            c = vd.download_cover(r.cover, dst, log=log, cancel=self.dl_cancel,
                                  overwrite=vp.is_custom_cover(r.cover))
            if not c.ok:
                log(f"[WARN] 封面未保存：{c.error}")
        except Exception as e:
            log(f"[WARN] 封面下载异常（不影响视频）：{e}")

    def _dl_worker(self, r: vp.ParseResult):
        try:
            # 子目录只算一次：直链过期重解析后必须复用同一目录
            bundle = self._dl_bundle_dir(r)
            dst = vd.target_path(bundle, r.title or r.platform_name or "video", r.video)
            log = lambda m: self.msg_q.put(("log", m))       # noqa: E731
            log(f"[DL] 本次目录 {bundle}")
            log(f"[DL] 保存到 {dst}")
            try:
                segs = max(1, min(16, int(self.cfg.get("segments") or 8)))
            except Exception:
                segs = 8

            def prog(done, total, speed):
                self.msg_q.put(("dl_progress", (done, total, speed)))

            res = vd.download(r.video, dst, log=log, progress=prog,
                              cancel=self.dl_cancel, segments=segs)
            if res.ok:
                self._dl_side_cover(r, dst, log)
                self.msg_q.put(("dl_done", res))
                return
            # 直链签名有效期通常只有几分钟，过期就重解析一次再试
            if "大小不符" in res.error or "0 字节" in res.error or "探测" in res.error:
                log("[DL] 直链可能已过期，重新解析后重试一次")
                r2 = vp.parse(r.share_url or r.video, log=log)
                if r2.ok and r2.video:
                    res2 = vd.download(r2.video, dst, log=log, progress=prog,
                                       cancel=self.dl_cancel, segments=segs)
                    if res2.ok:
                        self._dl_side_cover(r2 if r2.cover else r, dst, log)
                        self.msg_q.put(("dl_done", res2))
                        return
                    self.msg_q.put(("dl_fail", res2.error))
                    return
            self.msg_q.put(("dl_fail", res.error))
        except Exception as e:
            self.msg_q.put(("dl_fail", f"{type(e).__name__}: {e}"))

    def _ffprobe(self) -> str | None:
        """同目录 ffprobe.exe 优先，其次 PATH；没有就走内置 MP4 头解析。"""
        cand = app_dir() / "ffprobe.exe"
        if cand.is_file():
            return str(cand)
        return shutil.which("ffprobe")

    def _probe_local(self, p: Path) -> str:
        """分辨率与时长。ffprobe 可用就用它，否则内置解析 MP4/MOV。"""
        fp = self._ffprobe()
        if fp:
            try:
                r = subprocess.run(
                    [fp, "-v", "error", "-show_entries",
                     "stream=width,height:format=duration",
                     "-of", "default=nw=1", str(p)],
                    capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
                kv = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
                w, h = kv.get("width", ""), kv.get("height", "")
                dur = float(kv.get("duration") or 0)
                parts = []
                if w and h:
                    parts.append(f"{w}x{h}")
                if dur > 0:
                    parts.append(f"{int(dur // 60):02d}:{int(dur % 60):02d}")
                if parts:
                    return " · ".join(parts)
            except Exception:
                pass            # ffprobe 抽风时降级到内置解析
        if p.suffix.lower() in (".mp4", ".m4v", ".mov"):
            return probe_mp4(p)
        return ""

    # ---------- 解析记录 ----------
    def _hist_add(self, r: vp.ParseResult, size: str = "") -> str:
        self._hist_seq += 1
        iid = f"h{self._hist_seq}"      # 单调自增：清空后再加也不会撞 iid
        self.hist.append({"iid": iid, "r": r, "size": size, "file": ""})
        self.tree.insert("", "end", iid=iid,
                         values=(time.strftime("%H:%M:%S"), r.platform_name,
                                 (r.title or "（无标题）")[:44], size or "-", "已解析"))
        self.tree.see(iid)
        self.hist_last_iid = iid
        return iid

    def _hist_pick(self) -> dict | None:
        sel = self.tree.selection()
        iid = sel[0] if sel else self.hist_last_iid
        return next((h for h in self.hist if h["iid"] == iid), None)

    def _hist_set_status(self, iid: str, status: str, file: str = ""):
        if not iid or not self.tree.exists(iid):
            return
        vals = list(self.tree.item(iid, "values"))
        vals[4] = status
        self.tree.item(iid, values=vals)
        if file:
            for h in self.hist:
                if h["iid"] == iid:
                    h["file"] = file

    def redownload_selected(self):
        h = self._hist_pick()
        if not h:
            messagebox.showinfo("提示", "先在上面的记录里选中一行")
            return
        self.hist_last_iid = h["iid"]
        self.parsed = h["r"]
        self.do_download()

    def open_selected_file(self):
        """找选中行已落盘的文件并定位；没有就提示先下载。"""
        h = self._hist_pick()
        if not h:
            messagebox.showinfo("提示", "先在上面的记录里选中一行")
            return
        f = h.get("file") or ""
        if not f or not Path(f).is_file():
            messagebox.showinfo("提示", "这一条还没下载到本地，先点「重新下载选中」")
            return
        try:
            # /select, 让资源管理器打开目录并选中该文件
            subprocess.Popen(["explorer", "/select,", str(Path(f))],
                             creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            messagebox.showerror("打开失败", str(e))

    def clear_hist(self):
        if self.downloading or self.parsing:
            messagebox.showinfo("提示", "正在解析或下载，等完成再清空")
            return
        self.hist.clear()
        self.tree.delete(*self.tree.get_children())
        self.hist_last_iid = ""
        self.dl_now_lbl.configure(text="", fg=MUTED)
        self.out.configure(state="normal")
        self.out.delete("1.0", "end")
        self.out.configure(state="disabled")
        self._pout("记录已清空。", "dim")

    # ---------- 检查更新 ----------
    def _upd_repo(self) -> str:
        return (self.cfg.get("repo") or "").strip() or V.DEFAULT_REPO

    def _upd_reset_btn(self, text: str = "检查更新"):
        self.upd_btn.configure(text=text, state="normal", bg=CARD_HEAD, fg=ACCENT)

    def check_update(self, silent: bool = False):
        """silent=True 用于启动静默检查：只打印、把按钮标亮，不弹模态框。"""
        if self.upd_busy or self.upd_downloading:
            return
        # 已经查过且有新版：直接用缓存信息进安装，不重复打 API（匿名限流 60 次/小时）
        if self.upd_info and self.upd_info.get("newer") and not silent:
            self.ask_install()
            return
        self.upd_busy = True
        self.upd_btn.configure(text="检查中…", state="disabled")
        self._pout("─" * 64, "dim")
        self._pout(f"⇅ 检查更新 · {self._upd_repo()}（当前 v{V.APP_VERSION}）", "hd")
        threading.Thread(target=self._upd_check_worker, args=(silent,),
                         daemon=True).start()

    def _upd_check_worker(self, silent: bool):
        try:
            info = UP.check(self._upd_repo())
        except Exception as e:                 # 网络 / 限流 / 无 Release 都走这里
            self.msg_q.put(("upd_err", {"msg": str(e), "silent": silent}))
            return
        self.msg_q.put(("upd_info", {"info": info, "silent": silent}))

    def ask_install(self):
        info = self.upd_info or {}
        if not info.get("newer"):
            return
        notes = info.get("notes") or "（该版本没有写更新说明）"
        if len(notes) > 800:
            notes = notes[:800] + " …"
        msg = (f"当前版本：v{V.APP_VERSION}\n"
               f"最新版本：v{info['version']}（{info['tag']}）\n"
               f"安装包：{info['asset_name']} · {info['size'] / 1048576:.1f} MB\n"
               f"发布时间：{info['published'][:19].replace('T', ' ')}\n\n"
               f"{notes}\n\n"
               f"现在下载？校验通过后程序会自动退出，替换 exe 并重新启动。")
        if not messagebox.askyesno("发现新版本", msg):
            self._pout("  已取消安装，随时可再点「安装 v…」", "dim")
            return
        self.start_update_download()

    def start_update_download(self):
        info = self.upd_info or {}
        if self.upd_downloading or not info.get("url"):
            return
        # 冻结版直接下到程序目录的 {name}.new.exe：同盘才能原子改名，换装才稳
        frozen = getattr(sys, "frozen", False)
        if frozen:
            dst = UP.staged_path(Path(sys.executable))
            if dst.is_file() and (not info.get("size")
                                  or dst.stat().st_size == info["size"]):
                self._pout(f"  发现已下载好的安装包，直接进入安装：{dst.name}", "dim")
                self.msg_q.put(("upd_ready", (info, dst, dst.stat().st_size)))
                return
        else:
            dst = Path(tempfile.gettempdir()) / f"vpdl_{info['version']}_{info['asset_name']}"
        self.upd_downloading = True
        self.upd_cancel.clear()
        self.upd_btn.configure(text="下载中…", state="disabled")
        self.pbar["value"] = 0
        self.pct_lbl.configure(text="0%")
        self._pout(f"  ↓ 下载安装包 → {dst}", "hd")
        threading.Thread(target=self._upd_dl_worker, args=(info, dst),
                         daemon=True).start()

    def _upd_dl_worker(self, info: dict, dst: Path):
        last = [0.0]

        def prog(done, total):
            now = time.time()
            if now - last[0] >= 0.12:          # 限流，别把消息队列塞爆
                last[0] = now
                self.msg_q.put(("upd_prog", (done, total)))

        try:
            size = UP.download(info["url"], dst, progress=prog, cancel=self.upd_cancel)
            UP.verify(dst, info.get("size", 0), info.get("digest", ""))
        except Exception as e:
            self.msg_q.put(("upd_dl_fail", str(e)))
            return
        self.msg_q.put(("upd_ready", (info, dst, size)))

    def _quit_for_update(self):
        """退出主循环，让等待中的 PowerShell 能覆盖 exe。"""
        try:
            self.dl_cancel.set()
            self.upd_cancel.set()
        finally:
            self.root.destroy()

    # ---------- 消息泵 ----------
    def _pump(self):
        """每 90ms 取一次后台消息，所有控件操作都留在主线程。"""
        try:
            while True:
                kind, payload = self.msg_q.get_nowait()
                self._handle(kind, payload)
        except queue.Empty:
            pass
        except Exception:
            traceback.print_exc()
        self.root.after(90, self._pump)

    def _handle(self, kind: str, payload):
        if kind == "log":
            self._pout(str(payload))
        elif kind == "parse_ok":
            self._apply_parse(payload)
        elif kind == "parse_fail":
            self.parsing = False
            self.parse_btn.configure(state="normal")
            self.state_lbl.configure(text="● 解析失败", fg=RED)
            self._log_status("解析异常", RED)
            self._pout("─" * 64, "dim")
            self._pout("✖ 解析异常", "err")
            self._pout(f"  {payload}", "err")
            self._pout("  建议：确认网络可用后重试；第三方通道限流时等几十秒再解析", "dim")
        elif kind == "dl_progress":
            done, total, speed = payload
            pct = (done * 100 // total) if total else 0
            eta = int((total - done) / speed) if speed > 0 else 0
            self.pbar["value"] = pct
            self.pct_lbl.configure(text=f"{pct}%")
            self.state_lbl.configure(
                text=f"下载 {pct}%  {done / 1048576:.1f}/{total / 1048576:.1f} MB"
                     f"  {speed / 1048576:.1f} MB/s", fg=ACCENT)
            self._pout_live(
                f"  ↓ 下载中 {pct:3d}%  {done / 1048576:7.2f} / {total / 1048576:.2f} MB  "
                f"{speed / 1048576:6.2f} MB/s  剩余 {eta // 60:02d}:{eta % 60:02d}", "live")
        elif kind == "dl_done":
            self.downloading = False
            self.dl_btn.configure(state="normal")
            self.parse_btn.configure(state="normal")
            res = payload
            p = Path(res.path)
            avg = (res.size / 1048576) / max(0.1, res.seconds)
            self.pbar["value"] = 100
            self.pct_lbl.configure(text="100%")
            self.state_lbl.configure(text=f"● 下载完成 {res.size / 1048576:.1f} MB", fg=GREEN)
            self._log_status("下载完成", GREEN)
            meta = self._probe_local(p)
            self._pout("  ✔ 下载完成", "ok")
            self._pout(f"    文件：{p.name}", "ok")
            self._pout(f"    大小：{res.size / 1048576:.2f} MB · 用时 {res.seconds}s · "
                       f"平均 {avg:.2f} MB/s", "ok")
            if meta:
                self._pout(f"    规格：{meta}", "ok")
            else:
                self._pout("    规格：未检测（非 MP4 容器；同目录放 ffprobe.exe 可支持全部格式）", "dim")
            self._pout(f"    位置：{p.parent}（本条视频单独一个文件夹）", "dim")
            # 不用 glob：标题可能带 [] 这类通配符字符，直接遍历比对更稳
            covers = [q for q in p.parent.iterdir()
                      if q.is_file() and q.stem == p.stem and
                      q.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")]
            if covers:
                self._pout(f"    对应原封面：{covers[0].name}（与视频同目录）", "ok")
            if res.resumed:
                self._pout("    断点续传：本次复用了上次未完成的 .part", "dim")
            self._pout("    可点右下「打开文件位置」直接定位该文件", "dim")
            self._hist_set_status(self.hist_last_iid,
                                 f"已下载 {res.size / 1048576:.1f}MB", str(p))
            self.dl_now_lbl.configure(
                text=f"上次下载：{p.name} · {res.size / 1048576:.1f} MB · 完成", fg=GREEN)
        elif kind == "dl_fail":
            self.downloading = False
            self.dl_btn.configure(state="normal")
            self.parse_btn.configure(state="normal")
            self.pbar["value"] = 0
            self.pct_lbl.configure(text="0%")
            self.state_lbl.configure(text="● 下载失败", fg=RED)
            self._log_status("下载失败", RED)
            self._hist_set_status(self.hist_last_iid, "下载失败")
            self._pout("  ✖ 下载失败", "err")
            self._pout(f"    原因：{payload}", "err")
            self._pout("    可点「重新下载选中」重试；直链有时效，过期需重新解析", "dim")
            self.dl_now_lbl.configure(text="上次下载：失败", fg=RED)
        elif kind == "upd_info":
            info, silent = payload["info"], payload["silent"]
            self.upd_busy = False
            self.upd_info = info
            cur = ".".join(str(x) for x in UP.parse_version(V.APP_VERSION)[:3])
            if info.get("newer"):
                self.upd_btn.configure(text=f"安装 v{info['version']}", state="normal",
                                       bg=ACCENT, fg=BG,
                                       activebackground=ACCENT_D, activeforeground=BG)
                self._pout(f"  ✔ 发现新版本 v{info['version']}（当前 v{cur}）", "ok")
                for line in (info.get("notes") or "").splitlines()[:12]:
                    self._pout(f"    {line}", "dim")
                if info.get("page"):
                    self._pout(f"    发布页：{info['page']}", "dim")
                self.pbar_lbl.configure(text=f"● 有新版本 v{info['version']}", fg=ACCENT)
                if not silent:
                    self.ask_install()
            else:
                self._upd_reset_btn()
                tag = info.get("tag", "")
                if UP.parse_version(cur) > UP.parse_version(info.get("version", "0")):
                    self._pout(f"  本地 v{cur} 比远端 {tag} 还新（开发版，无需更新）", "dim")
                else:
                    self._pout(f"  ✔ 已是最新版本 v{cur}（远端 {tag}）", "ok")
                if not silent:
                    messagebox.showinfo("检查更新", f"当前已是最新版本 v{cur}。")
        elif kind == "upd_err":
            self.upd_busy = False
            self._upd_reset_btn()
            msg = str(payload.get("msg"))
            if payload.get("silent"):
                # 启动静默检查失败不打扰用户：一行灰字，手点时才弹错误框
                self._pout(f"  更新检查未完成：{msg}", "dim")
                return
            self._pout("─" * 64, "dim")
            self._pout("  ✖ 检查更新失败", "err")
            self._pout(f"    {msg}", "err")
            self._pout("    可在 parse_config.ini 的 [update] repo 换成自己的仓库；"
                       "打不开 api.github.com 时需要代理", "dim")
            if not payload.get("silent"):
                messagebox.showerror("检查更新", msg)
        elif kind == "upd_prog":
            done, total = payload
            pct = (done * 100 // total) if total else 0
            self.pbar["value"] = pct
            self.pct_lbl.configure(text=f"{pct}%")
            self.state_lbl.configure(
                text=f"更新 {pct}%  {done / 1048576:.1f} MB", fg=ACCENT)
            self._pout_live(f"  ↓ 更新包 {pct:3d}%  {done / 1048576:7.2f} / "
                            f"{total / 1048576:.2f} MB", "live")
        elif kind == "upd_ready":
            self.upd_downloading = False
            info, dst, size = payload
            self.pbar["value"] = 100
            self.pct_lbl.configure(text="100%")
            self.state_lbl.configure(text="● 更新包就绪", fg=GREEN)
            self._pout(f"  ✔ 下载并校验通过：{dst.name} · {size / 1048576:.2f} MB", "ok")
            if not getattr(sys, "frozen", False):
                self._pout("    源码运行模式不替换文件；打包成 exe 后这里会自动重启升级", "dim")
                self._upd_reset_btn()
                return
            if not messagebox.askyesno(
                    "更新已就绪",
                    f"v{info['version']} 已下载并通过校验。\n\n"
                    f"现在替换当前程序并重启？\n"
                    f"（替换在进程内完成，覆盖前不再需要下载）"):
                self._pout("  已暂存，随时可再点按钮继续安装", "dim")
                self._upd_reset_btn(f"安装 v{info['version']}")
                return
            ok, msg = UP.swap_in(Path(sys.executable), relaunch=True)
            if not ok:
                self._pout(f"  ✖ 替换失败：{msg}", "err")
                self._pout("    可手动把 .new.exe 改名覆盖，或到 Release 页重新下载", "dim")
                self._upd_reset_btn()
                return
            self._pout(f"  ✔ {msg}", "ok")
            self._pout("    新版本已启动，本窗口即将关闭…", "hd")
            self.upd_btn.configure(text="已更新", state="disabled")
            self.root.after(600, lambda: os._exit(0))
        elif kind == "upd_dl_fail":
            self.upd_downloading = False
            self.pbar["value"] = 0
            self.pct_lbl.configure(text="0%")
            self._pout(f"  ✖ 更新包下载失败：{payload}", "err")
            self._pout("    可再点一次「安装 v…」重试；也可到 Release 页手动下载覆盖", "dim")
            if self.upd_info and self.upd_info.get("newer"):
                self.upd_btn.configure(text=f"安装 v{self.upd_info['version']}",
                                       state="normal", bg=CARD_HEAD, fg=ACCENT)
            else:
                self._upd_reset_btn()


# ---------------- 命令行模式 ----------------
def cli(argv: list[str]) -> int:
    """不弹界面直接解析并下载：parse_app.exe --cli "<链接或分享文案>" [--dir 目录]"""
    link = ""
    out = ""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--cli", "-c") and i + 1 < len(argv):
            link = argv[i + 1]
            i += 2
        elif a in ("--dir", "-d") and i + 1 < len(argv):
            out = argv[i + 1]
            i += 2
        elif not link:
            link = a
            i += 1
        else:
            i += 1
    if not link:
        print("用法：parse_app.exe --cli \"<链接或分享文案>\" [--dir 输出目录]")
        return 2

    log = lambda m: print(m, flush=True)                     # noqa: E731
    r = vp.parse(link, log=log)
    if not r.ok:
        print(f"解析失败：{r.msg}", flush=True)
        return 1
    print(f"视频名：{r.title[:80]}", flush=True)
    print(f"作者：{r.author or '—'}  平台：{r.platform_name}  通道：{r.channel}", flush=True)

    base = Path(out) if out else (app_dir() / "downloads")
    base.mkdir(parents=True, exist_ok=True)
    d = base / vp.safe_name(r.title or r.platform_name or "video", "video")
    i = 2
    while d.is_dir() and any(p.is_file() and p.suffix.lower() in
                             (".mp4", ".m4v", ".mov", ".webm", ".flv", ".ts")
                             and p.stat().st_size > 0 for p in d.iterdir()):
        d = base / f"{d.name.split('(')[0]}({i})"
        i += 1
    d.mkdir(parents=True, exist_ok=True)
    dst = vd.target_path(d, r.title or "video", r.video)
    cfg = read_config()
    res = vd.download(r.video, dst, log=log, segments=8)
    if not res.ok:
        print(f"下载失败：{res.error}", flush=True)
        return 1
    if vd.cover_enabled(cfg) and r.cover:
        vd.download_cover(r.cover, dst, log=log,
                          overwrite=vp.is_custom_cover(r.cover))
    print(f"完成：{dst}  {res.size / 1048576:.2f} MB  {res.seconds}s", flush=True)
    return 0


def _safe_print(*a):
    """--windowed 打包后没有控制台，sys.stdout 可能是 None，避免 print 抛错。"""
    try:
        if sys.stdout is not None:
            print(*a, flush=True)
    except Exception:
        pass


def _write_check(payload: dict) -> None:
    """把检查结果落盘一份：无控制台的冻结版也能被脚本验证。"""
    try:
        (app_dir() / "last_check.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def cli_update(argv: list) -> int:
    """--check-update 只查；--self-update 查 + 下 + 替换。

    退出码：0 已最新 / 1 失败 / 2 源码模式不支持自更新 / 3 有新版本（仅检查）
    """
    self_upd = "--self-update" in argv
    restart = "--no-restart" not in argv
    repo = ""
    for i, a in enumerate(argv):
        if a == "--repo" and i + 1 < len(argv):
            repo = argv[i + 1]
    token = os.environ.get("VP_DL_GH_TOKEN", "")
    try:
        info = UP.check(repo, token=token)
    except UP.UpdateError as e:
        _write_check({"ok": False, "error": str(e), "current": V.APP_VERSION})
        _safe_print(f"检查失败：{e}")
        return 1
    _write_check({"ok": True, **info})
    if not info["newer"]:
        _safe_print(f"已是最新：本地 v{V.APP_VERSION}，远端 {info['tag']}")
        return 0
    _safe_print(f"发现新版：{info['version']} · {info['asset_name']} · "
                f"{info['size'] / 1048576:.1f} MB")
    if not self_upd:
        return 3
    if not getattr(sys, "frozen", False):
        _safe_print("源码模式不支持自更新，请用打包后的 exe 验证")
        return 2
    dst = Path(tempfile.gettempdir()) / f"vpdl_{info['version']}_{info['asset_name']}"
    try:
        UP.download(info["url"], dst)
        UP.verify(dst, info.get("size", 0), info.get("digest", ""))
        UP.stage(dst, Path(sys.executable))      # 搬到程序目录 .new.exe 并体检
    except (UP.UpdateError, OSError) as e:
        _safe_print(f"下载或暂存失败：{e}")
        return 1
    ok, msg = UP.swap_in(Path(sys.executable), relaunch=restart)
    _safe_print(("已替换：" if ok else "替换失败：") + msg)
    return 0 if ok else 1


def main():
    args = sys.argv[1:]
    if getattr(sys, "frozen", False):
        UP.cleanup_old()          # 清掉上次更新留下的 .old.exe
    if args and args[0] in ("--cli", "-c", "--parse", "-p"):
        sys.exit(cli(args))
    if args and args[0] in ("--check-update", "--self-update"):
        sys.exit(cli_update(args))

    # 启动时预填并自动解析：视频解析下载器.exe --link "<链接>"
    prefill = ""
    for i, a in enumerate(args):
        if a in ("--link", "-l") and i + 1 < len(args):
            prefill = args[i + 1]

    root = tk.Tk()
    app = ParseApp(root)
    if prefill:
        app.url_var.set(prefill)
        root.after(300, app.do_parse)
    # 启动静默检查：只把「检查更新」按钮标亮 + 打印一条，弹窗只在手点时出现
    if (app.cfg.get("check_on_start") or "1").strip() == "1":
        root.after(1500, lambda: app.check_update(silent=True))

    def on_close():
        if app.downloading and not messagebox.askyesno(
                "退出", "正在下载，退出会保留断点（下次自动续传），确定退出？"):
            return
        app.dl_cancel.set()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
