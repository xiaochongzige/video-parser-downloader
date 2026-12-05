"""无水印视频下载器：Range 分块多线程 + 断点续传 + 进度回调。

设计要点
- 先 HEAD/Range 探测总大小与是否支持 Range；支持则按 N 段并发拉取，否则单流下载。
- 落盘用 <name>.part，全部段完成再原子 rename 成目标名，避免半成品被后续流程当成成品。
- .part 旁边存 <name>.part.json 记录每段已写字节，中断后可从断点继续。
- 直链通常带时效签名（抖音 x-expires），下载失败会自动重新解析一次。
- 平台封面（ParseResult.cover）单独走 download_cover()：单 GET 落盘，与视频同名配对。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from video_parser import _SSL, UA_MOBILE, detect_platform, referer_for, guess_ext, safe_name

CHUNK = 256 * 1024
SEGMENTS = 8
MAX_TIME = 900          # 单文件硬超时（秒）
MIN_SPLIT = 2 * 1024 * 1024   # 小于 2MB 不分段


@dataclass
class DLResult:
    ok: bool
    path: Path | None = None
    size: int = 0
    seconds: float = 0.0
    error: str = ""
    resumed: bool = False


def _headers(url: str, extra: dict | None = None) -> dict:
    plat, _ = detect_platform(url)
    h = {
        "User-Agent": UA_MOBILE,
        "Referer": referer_for(plat),
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Connection": "keep-alive",
    }
    if extra:
        h.update(extra)
    return h


def _size_and_range(url: str, timeout: int = 20) -> tuple[int, bool]:
    """返回 (总字节数, 是否支持 Range)。"""
    req = urllib.request.Request(url, headers=_headers(url, {"Range": "bytes=0-0"}))
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
            cr = r.headers.get("Content-Range") or ""
            m = re.search(r"/(\d+)", cr)
            if r.status == 206 and m:
                return int(m.group(1)), True
            cl = int(r.headers.get("Content-Length") or 0)
            return cl, False
    except urllib.error.HTTPError as e:
        if e.code == 416:      # 空文件或范围越界，用 HEAD 再问一次
            req2 = urllib.request.Request(url, headers=_headers(url), method="HEAD")
            with urllib.request.urlopen(req2, timeout=timeout, context=_SSL) as r2:
                return int(r2.headers.get("Content-Length") or 0), True
        raise


class _Seg:
    __slots__ = ("idx", "start", "end", "done")

    def __init__(self, idx: int, start: int, end: int, done: int = 0):
        self.idx, self.start, self.end, self.done = idx, start, end, done

    @property
    def total(self) -> int:
        return self.end - self.start + 1


def download(url: str, dst: Path, log=print, progress=None, cancel=None,
             segments: int = SEGMENTS) -> DLResult:
    """下载 url 到 dst。

    progress(done_bytes, total_bytes, speed_bps) 会被高频调用；
    cancel 为 threading.Event，置位后尽快退出并保留 .part 断点。
    """
    t0 = time.time()
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_suffix(dst.suffix + ".part")
    meta = dst.with_suffix(dst.suffix + ".part.json")

    try:
        total, ranged = _size_and_range(url)
    except Exception as e:
        return DLResult(False, error=f"探测直链失败：{str(e)[:100]}", seconds=round(time.time() - t0, 1))
    if total <= 0:
        return DLResult(False, error="直链返回 0 字节（可能已过期）", seconds=round(time.time() - t0, 1))

    # 断点：尺寸一致才复用，否则重来
    state = None
    if part.is_file() and meta.is_file():
        try:
            st = json.loads(meta.read_text(encoding="utf-8"))
            if st.get("total") == total and st.get("url") == url:
                state = st
        except Exception:
            state = None
    if state:
        log(f"[DL] 发现断点：{part.name} 已下载 {sum(s['done'] for s in state['segs'])/1048576:.1f} MB，继续")
    else:
        part.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)

    if not ranged or total < MIN_SPLIT:
        return _single(url, dst, part, meta, total, log, progress, cancel, t0,
                       resumed=bool(state))

    # ---- 分段规划 ----
    if state:
        segs = [_Seg(s["idx"], s["start"], s["end"], s["done"]) for s in state["segs"]]
    else:
        segs = []
        n = max(1, min(segments, total // MIN_SPLIT or 1))
        step = total // n
        for i in range(n):
            start = i * step
            end = total - 1 if i == n - 1 else (i + 1) * step - 1
            segs.append(_Seg(i, start, end, 0))

    lock = threading.Lock()
    stop = threading.Event()
    written = [sum(s.done for s in segs)]
    err: list[str] = []
    last = [time.time(), written[0]]

    # 预分配，保证各线程能定位写
    with open(part, "r+b" if part.is_file() else "wb") as f:
        f.truncate(total)

    def save_meta():
        try:
            meta.write_text(json.dumps({
                "total": total, "url": url,
                "segs": [{"idx": s.idx, "start": s.start, "end": s.end, "done": s.done} for s in segs],
            }), encoding="utf-8")
        except Exception:
            pass

    def run(seg: _Seg):
        if seg.done >= seg.total:
            return
        pos = seg.start + seg.done
        tries = 0
        while pos <= seg.end and not stop.is_set():
            if cancel is not None and cancel.is_set():
                stop.set()
                return
            try:
                h = _headers(url, {"Range": f"bytes={pos}-{seg.end}"})
                req = urllib.request.Request(url, headers=h)
                with urllib.request.urlopen(req, timeout=30, context=_SSL) as r, \
                        open(part, "r+b") as f:
                    f.seek(pos)
                    while True:
                        if stop.is_set() or (cancel is not None and cancel.is_set()):
                            stop.set()
                            return
                        chunk = r.read(CHUNK)
                        if not chunk:
                            break
                        f.write(chunk)
                        pos += len(chunk)
                        seg.done = pos - seg.start
                        with lock:
                            written[0] += len(chunk)
                            now = time.time()
                            if progress and now - last[0] >= 0.3:
                                dt = now - last[0]
                                sp = (written[0] - last[1]) / dt if dt > 0 else 0
                                last[0], last[1] = now, written[0]
                                try:
                                    progress(min(written[0], total), total, sp)
                                except Exception:
                                    pass
                tries = 0
            except Exception as e:
                tries += 1
                if tries >= 4:
                    err.append(str(e)[:100])
                    stop.set()
                    return
                time.sleep(0.8 * tries)

    if not state:
        save_meta()

    ths = [threading.Thread(target=run, args=(s,), daemon=True) for s in segs]
    for t in ths:
        t.start()
    # 主线程守超时与取消
    while any(t.is_alive() for t in ths):
        if time.time() - t0 > MAX_TIME:
            stop.set()
            break
        if cancel is not None and cancel.is_set():
            stop.set()
            break
        time.sleep(0.2)
        if int(time.time()) % 3 == 0:
            save_meta()
    for t in ths:
        t.join(timeout=5)
    save_meta()

    got = part.stat().st_size if part.is_file() else 0
    if stop.is_set() and got < total:
        return DLResult(False, part, got, round(time.time() - t0, 1),
                        error=err[0] if err else "已停止（断点已保留）", resumed=bool(state))
    if got != total:
        return DLResult(False, part, got, round(time.time() - t0, 1),
                        error=f"大小不符：{got}/{total}")

    os.replace(part, dst)
    meta.unlink(missing_ok=True)
    if progress:
        try:
            progress(total, total, total / max(0.1, time.time() - t0))
        except Exception:
            pass
    return DLResult(True, dst, total, round(time.time() - t0, 1), resumed=bool(state))


def _single(url, dst, part, meta, total, log, progress, cancel, t0, resumed=False) -> DLResult:
    """不支持 Range 或小文件：单流下载。"""
    got = 0
    tries = 0
    while got < total and tries < 4:
        if cancel is not None and cancel.is_set():
            return DLResult(False, part, got, round(time.time() - t0, 1), error="已停止", resumed=resumed)
        try:
            h = _headers(url)
            if got:
                h["Range"] = f"bytes={got}-"
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=30, context=_SSL) as r, open(part, "ab") as f:
                last = time.time()
                while True:
                    if cancel is not None and cancel.is_set():
                        return DLResult(False, part, got, round(time.time() - t0, 1), error="已停止", resumed=resumed)
                    chunk = r.read(CHUNK)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    now = time.time()
                    if progress and now - last >= 0.3:
                        try:
                            progress(got, total, got / max(0.1, now - t0))
                        except Exception:
                            pass
                        last = now
            if got >= total:
                break
            tries += 1
        except Exception as e:
            tries += 1
            if tries >= 4:
                return DLResult(False, part, got, round(time.time() - t0, 1),
                                error=str(e)[:100], resumed=resumed)
            time.sleep(1.0 * tries)

    if got != total:
        return DLResult(False, part, got, round(time.time() - t0, 1),
                        error=f"大小不符：{got}/{total}", resumed=resumed)
    os.replace(part, dst)
    meta.unlink(missing_ok=True)
    return DLResult(True, dst, got, round(time.time() - t0, 1), resumed=resumed)


def target_path(dst_dir: Path, title: str, url: str, ctype: str = "") -> Path:
    """同名不覆盖，自动加 (2)(3)。"""
    base = safe_name(title, "video")
    ext = guess_ext(url, ctype)
    p = dst_dir / f"{base}{ext}"
    i = 2
    while p.exists():
        p = dst_dir / f"{base}({i}){ext}"
        i += 1
    return p


# ---------------- 封面图下载 ----------------
MAX_COVER = 8 * 1024 * 1024       # 封面超过 8MB 视为异常，直接跳过
_IMAGE_MAGIC = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"BM", ".bmp"),
)


def _image_ext(head: bytes, ctype: str, url: str) -> str:
    """按内容判定扩展名，判不出来再看 Content-Type / URL，最后兜 .jpg。"""
    for magic, ext in _IMAGE_MAGIC:
        if head.startswith(magic):
            return ext
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    low = ((ctype or "") + " " + (url or "")).lower()
    for token, ext in (("png", ".png"), ("webp", ".webp"),
                       ("gif", ".gif"), ("jpeg", ".jpg"), ("jpg", ".jpg")):
        if token in low:
            return ext
    return ".jpg"


def cover_enabled(cfg: dict | None) -> bool:
    """download_cover 开关。老配置没这个键时默认开启，保证升级后行为连续。"""
    v = "1" if not cfg else str(cfg.get("download_cover", "1")).strip().lower()
    return v in ("1", "true", "yes", "on")


def download_cover(url: str, video: Path, log=print, cancel=None,
                   timeout: int = 20, overwrite: bool = False) -> DLResult:
    """把平台封面存成与视频同名的图片（video.mp4 -> video.jpg）。

    封面是单张小图，不需要分段/断点；失败只返回结果给调用方记 WARN，
    绝不阻断视频下载与后续去重/发布。返回 DLResult.path 即封面文件路径。

    overwrite=True 时忽略已存在的同名封面重新下载并覆盖。用于作者自定义
    封面：旧版本把系统抽帧图落成了同名 jpg，不覆盖会一直复用到错的图。
    """
    t0 = time.time()
    video = Path(video)
    if not url:
        return DLResult(False, error="解析结果里没有封面地址",
                        seconds=round(time.time() - t0, 1))
    if cancel is not None and cancel.is_set():
        return DLResult(False, error="已停止", seconds=round(time.time() - t0, 1))
    # 扩展名由内容决定，没法预先精确算路径；先按常见后缀探一遍已有封面，
    # 命中就复用，避免同一条视频重复请求 CDN（复杂度 O(1)，最多 5 次 stat）
    if not overwrite:
        for ext in (".jpg", ".png", ".webp", ".gif", ".bmp"):
            hit = video.with_suffix(ext)
            if hit.is_file() and hit.stat().st_size > 0:
                return DLResult(True, hit, hit.stat().st_size,
                                round(time.time() - t0, 1), resumed=True)
    try:
        # 封面 CDN 同样校验 Referer，复用视频那套请求头
        req = urllib.request.Request(url, headers=_headers(url))
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
            ctype = r.headers.get("Content-Type", "") or ""
            data = r.read(MAX_COVER + 1)
    except Exception as e:
        return DLResult(False, error=f"封面下载失败：{str(e)[:100]}",
                        seconds=round(time.time() - t0, 1))
    if len(data) > MAX_COVER:
        return DLResult(False, error="封面超过 8MB，已跳过",
                        seconds=round(time.time() - t0, 1))
    is_image = any(data.startswith(m) for m, _ in _IMAGE_MAGIC) or \
        (data[:4] == b"RIFF" and data[8:12] == b"WEBP") or "image" in ctype.lower()
    if not data or not is_image:
        return DLResult(False,
                        error=f"封面返回的不是图片（{ctype or '未知类型'}，{len(data)}B）",
                        seconds=round(time.time() - t0, 1))
    ext = _image_ext(data[:16], ctype, url)
    dst = video.with_suffix(ext)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not overwrite and dst.is_file() and dst.stat().st_size > 0:
        return DLResult(True, dst, dst.stat().st_size,
                        round(time.time() - t0, 1), resumed=True)
    part = dst.with_suffix(dst.suffix + ".part")
    try:
        part.write_bytes(data)
        try:
            os.replace(part, dst)      # 原子替换，避免半张图被当成封面
        except OSError:
            # Windows 上旧封面被看图软件/预览句柄占着时 replace 会拒绝访问；
            # 自定义封面必须落地，降级为直接覆盖写一次
            dst.write_bytes(data)
        part.unlink(missing_ok=True)
    except Exception as e:
        part.unlink(missing_ok=True)
        return DLResult(False, error=f"封面写盘失败：{str(e)[:100]}",
                        seconds=round(time.time() - t0, 1))
    log(f"[DL] 封面已保存 {dst.name}（{len(data) / 1024:.1f} KB）")
    return DLResult(True, dst, len(data), round(time.time() - t0, 1))
