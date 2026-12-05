"""GitHub Releases 检查更新 / 下载 / 自替换。

设计要点
--------
1. 只用标准库（urllib），冻结进 onefile 不额外增体积。
2. 版本比较走语义化数字元组，"1.10.0" > "1.9.9" 这类按数字比，不按字典序。
3. 下载走流式 + 进度回调，支持取消；有 `digest` 字段就校验 SHA-256，
   没有就只校验大小（GitHub 老 release 没有 digest）。
4. 替换运行中的 exe：Windows 不允许覆盖正在运行的文件，
   所以先落地到 %TEMP%，再由一个脱离进程的 PowerShell 等待本进程退出后
   Move-Item 覆盖并重启。用 -EncodedCommand（UTF-16LE base64）传参，
   中文/空格路径不会被 cmd 的代码页坑到。
"""

from __future__ import annotations

import hashlib
import html as _html
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import unquote

import version as V

API = "https://api.github.com"
UA = f"VideoParserDownloader/{V.APP_VERSION} (+https://github.com/{V.DEFAULT_REPO})"
CHUNK = 256 * 1024


class UpdateError(Exception):
    """检查/下载/替换失败，消息直接展示给用户。"""


# ---------------- 版本比较 ----------------
def parse_version(s: str) -> tuple:
    """'v1.2.3-beta' → (1, 2, 3, 0)；数字段逐段取整，非数字段截断。"""
    s = str(s or "").strip().lstrip("vV")
    out: list[int] = []
    for part in re.split(r"[._\-+ ]", s):
        m = re.match(r"^(\d+)", part)
        if not m:
            break
        out.append(int(m.group(1)))
    while len(out) < 3:
        out.append(0)
    return tuple(out[:4])


def is_newer(latest: str, current: str = V.APP_VERSION) -> bool:
    return parse_version(latest) > parse_version(current)


# ---------------- HTTP ----------------
def _request(url: str, timeout: float = 12.0, token: str = "") -> urllib.request.Request:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/vnd.github+json",
    })
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    return req


def _get_json(url: str, timeout: float = 12.0, token: str = "") -> dict:
    try:
        with urllib.request.urlopen(_request(url, timeout, token)) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateError("仓库或 Release 不存在（可能还没发布过版本）") from None
        if e.code == 403:
            raise UpdateError("GitHub API 触发限流（匿名 60 次/小时），稍后再试") from None
        raise UpdateError(f"GitHub 返回 HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise UpdateError(f"连不上 GitHub：{e.reason}") from None
    except TimeoutError:
        raise UpdateError("连接 GitHub 超时") from None
    except json.JSONDecodeError:
        raise UpdateError("GitHub 返回内容无法解析") from None


def _get_text(url: str, timeout: float = 15.0) -> tuple[str, str]:
    """返回 (正文, 重定向后的最终 URL)；用于 HTML / Atom 免限流通道。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "text/html,application/xml"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace"), r.geturl()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateError("仓库或 Release 不存在（可能还没发布过版本）") from None
        raise UpdateError(f"GitHub 返回 HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise UpdateError(f"连不上 GitHub：{e.reason}") from None


def _head_size(url: str, timeout: float = 10.0) -> int:
    """HEAD 取 Content-Length；失败返回 0（不影响更新，只影响展示）。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def _pick_asset(assets: list, keyword: str = V.ASSET_KEYWORD) -> dict | None:
    """优先挑带关键字且是 .exe 的资产，其次任意 .exe，最后体积最大的可执行资产。"""
    exes = [a for a in assets
            if str(a.get("name", "")).lower().endswith(".exe")
            and a.get("browser_download_url")]
    if not exes:
        return None
    for a in exes:
        if keyword and keyword in str(a.get("name", "")):
            return a
    return max(exes, key=lambda a: int(a.get("size") or 0))


def _norm(repo: str) -> str:
    repo = (repo or V.DEFAULT_REPO).strip().strip("/")
    if repo.count("/") != 1:
        raise UpdateError(f"仓库名格式应为 owner/repo，当前是 {repo!r}")
    return repo


def fetch_latest(repo: str = "", timeout: float = 12.0, token: str = "") -> dict:
    """读最新 Release，返回统一结构。

    通道顺序：REST API（信息最全，带 digest）→ 失败则退回 release 页 HTML 解析。
    退路的意义：匿名 API 每 IP 每小时只有 60 次，共享出口很快就 403。
    """
    repo = _norm(repo)
    try:
        return _fetch_via_api(repo, timeout, token)
    except UpdateError as api_err:
        try:
            info = _fetch_via_html(repo, timeout)
        except UpdateError as html_err:
            # 仓库不存在/没发过版本时，HTML 通道的报错更准确；限流则保留 API 的说法
            if "不存在" in str(html_err) or "没发布" in str(html_err):
                raise html_err from None
            raise api_err from None
        info["channel"] = "html"
        info["api_error"] = str(api_err)
        return info


def _fetch_via_api(repo: str, timeout: float, token: str) -> dict:
    data = _get_json(f"{API}/repos/{repo}/releases/latest", timeout, token)
    tag = str(data.get("tag_name") or data.get("name") or "").strip()
    if not tag:
        raise UpdateError("最新 Release 没有 tag 名")
    asset = _pick_asset(data.get("assets") or [])
    if not asset:
        raise UpdateError("最新 Release 里没有 .exe 附件")
    return {
        "repo": repo,
        "tag": tag,
        "version": ".".join(str(x) for x in parse_version(tag)[:3]),
        "name": str(data.get("name") or tag),
        "notes": str(data.get("body") or "").strip(),
        "page": str(data.get("html_url") or ""),
        "published": str(data.get("published_at") or ""),
        "asset_name": str(asset.get("name")),
        "url": str(asset["browser_download_url"]),
        "size": int(asset.get("size") or 0),
        "digest": str(asset.get("digest") or ""),
        "channel": "api",
    }


def _fetch_via_html(repo: str, timeout: float) -> dict:
    """抓 release 页 + expanded_assets 片段，正则取 tag 与 exe 资产。

    新版 GitHub 的 release 页用 <include-fragment src=".../expanded_assets/TAG">
    异步加载资产列表，直接扫主页面拿不到 href，必须再取一次片段。
    """
    page, final = _get_text(f"https://github.com/{repo}/releases/latest", timeout)
    m = re.search(r"/releases/tag/([^/?#\"']+)", final) or \
        re.search(r"/releases/tag/([^/?#\"']+)", page)
    tag = unquote(m.group(1)) if m else ""
    if not tag:
        # 一个 Release 都没有时 GitHub 会 404 到 /releases，这里就是没发布
        raise UpdateError("仓库还没发布过 Release")

    frag = re.search(r"/releases/expanded_assets/([^\"'&]+)", page)
    body = page
    if frag:
        try:
            extra, _ = _get_text(
                f"https://github.com/{repo}/releases/expanded_assets/{frag.group(1)}",
                timeout)
            body = page + extra
        except UpdateError:
            pass

    hrefs = re.findall(r'href="([^"]*/releases/download/[^"]+\.exe)"', body)
    if not hrefs:
        raise UpdateError("最新 Release 页面上找不到 .exe 附件")
    seen, uniq = set(), []
    for h in hrefs:
        h = _html.unescape(h).strip()
        if h.startswith("/"):
            h = "https://github.com" + h
        if h not in seen:
            seen.add(h)
            uniq.append(h)
    # 优先名字带关键字的那个，否则取第一个
    pick = next((h for h in uniq if V.ASSET_KEYWORD in unquote(h)), uniq[0])
    asset_name = unquote(pick.rsplit("/", 1)[-1])

    notes = ""
    try:
        atom, _ = _get_text(f"https://github.com/{repo}/releases.atom", timeout)
        entry = re.search(r"<entry>(.*?)</entry>", atom, re.S)
        if entry:
            body = re.search(r"<content[^>]*>(.*?)</content>", entry.group(1), re.S)
            if body:
                notes = _html.unescape(re.sub(r"<[^>]+>", "", body.group(1))).strip()
            if not tag:
                t = re.search(r"<title>(.*?)</title>", entry.group(1), re.S)
                tag = _html.unescape(t.group(1)).strip() if t else ""
    except UpdateError:
        pass

    return {
        "repo": repo,
        "tag": tag,
        "version": ".".join(str(x) for x in parse_version(tag)[:3]),
        "name": tag,
        "notes": notes,
        "page": f"https://github.com/{repo}/releases/tag/{tag}",
        "published": "",
        "asset_name": asset_name,
        "url": pick,
        "size": _head_size(pick, timeout),   # HTML 拿不到大小，补一次 HEAD
        "digest": "",       # 也没有 digest，改用 PE 头 + 体积下限兜底
        "channel": "html",
    }


# ---------------- 下载与校验 ----------------
def file_sha256(p: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def download(url: str, dst: Path, progress=None, cancel=None,
             timeout: float = 30.0) -> int:
    """流式下载到 dst（先写 .part 再原子改名），返回字节数。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    done = 0
    try:
        with urllib.request.urlopen(_request(url, timeout), timeout=timeout) as r, \
                open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            while True:
                if cancel is not None and cancel.is_set():
                    raise UpdateError("已取消下载")
                buf = r.read(CHUNK)
                if not buf:
                    break
                f.write(buf)
                done += len(buf)
                if progress:
                    progress(done, total)
        os.replace(tmp, dst)
        return done
    except urllib.error.HTTPError as e:
        raise UpdateError(f"下载失败 HTTP {e.code}（直链可能已失效）") from None
    except urllib.error.URLError as e:
        raise UpdateError(f"下载失败：{e.reason}") from None
    finally:
        if tmp.exists() and done == 0:
            try:
                tmp.unlink()
            except OSError:
                pass


def verify(path: Path, expect_size: int = 0, digest: str = "") -> None:
    """有 digest 校验 SHA-256，否则校验大小；两者都没有时做 PE 体检。"""
    size = path.stat().st_size
    if expect_size and size != expect_size:
        raise UpdateError(f"文件大小不符：期望 {expect_size}，实际 {size}")
    if digest.startswith("sha256:"):
        want = digest.split(":", 1)[1].strip().lower()
        got = file_sha256(path).lower()
        if got != want:
            raise UpdateError("SHA-256 校验失败，文件可能损坏，已放弃安装")
        return
    if not expect_size:
        with open(path, "rb") as f:
            head = f.read(2)
        if head != b"MZ":
            raise UpdateError("下载内容不是有效的 Windows 程序（缺少 MZ 头）")
        if size < 1024 * 1024:
            raise UpdateError(f"安装包体积异常（{size} 字节），可能下到了错误页")


# ---------------- 替换运行中的 exe ----------------
# 关键事实（本机实测）：Windows 允许对**正在运行的 exe** 改名，
# 也允许在原路径上放新文件，只是不能直接覆盖运行中的那个文件。
# 所以用「自己改名 → 新文件顶替原名」两步，全程在本进程内完成，
# 不依赖任何要活过父进程的外部脚本（那条路在部分宿主/沙箱里会被连坐杀掉）。
def staged_path(target: Path) -> Path:
    target = Path(target)
    return target.with_name(f"{target.stem}.new{target.suffix}")


def old_path(target: Path) -> Path:
    target = Path(target)
    return target.with_name(f"{target.stem}.old{target.suffix}")


def stage(new_file: Path, target: Path = None) -> Path:
    """把下载好的新 exe 挪到程序目录，命名 {name}.new.exe，供 swap_in 使用。"""
    target = Path(target or sys.executable)
    dst = staged_path(target)
    if dst.exists():
        dst.unlink()
    shutil.move(str(new_file), str(dst))
    verify(dst)                     # 落地后再体检一次，避免搬一半
    return dst


def cleanup_old(target: Path = None) -> None:
    """删掉上次更新留下的 {name}.old.exe（那时它已被新进程替换，不再被占用）。"""
    p = old_path(Path(target or sys.executable))
    try:
        if p.is_file():
            p.unlink()
    except OSError:
        pass


def swap_in(target: Path = None, relaunch: bool = True) -> tuple[bool, str]:
    """把 .new.exe 换成正式 exe，并可拉起新进程。返回 (成功, 说明)。"""
    target = Path(target or sys.executable)
    if not getattr(sys, "frozen", False) and target == Path(sys.executable):
        return False, "源码运行模式不支持自替换"
    st = staged_path(target)
    if not st.is_file():
        return False, "没有待安装的更新包"
    try:
        verify(st)
    except UpdateError as e:
        return False, str(e)

    old = old_path(target)
    try:
        if old.exists():
            old.unlink()
    except OSError:
        pass

    try:
        os.replace(target, old)          # 自己改名：运行中的 exe 允许
    except OSError as e:
        return False, f"无法重命名当前程序（目录可能无写权限）：{e}"
    try:
        os.replace(st, target)           # 新文件顶到原名
    except OSError as e:
        try:
            os.replace(old, target)      # 失败回滚，保证还能用
        except OSError:
            pass
        return False, f"写入新版本失败：{e}"

    if relaunch:
        try:
            flags = 0x00000008 if os.name == "nt" else 0
            subprocess.Popen([str(target)], creationflags=flags,
                             cwd=str(target.parent), close_fds=True)
        except Exception:
            pass                          # 拉不起来也不影响：文件已换好，下次手动打开即是新版
    return True, f"已更新到 {target}"


def check(repo: str = "", token: str = "") -> dict:
    """一次完整检查：返回 fetch_latest 结果 + 是否为新版。"""
    info = fetch_latest(repo, token=token)
    info["newer"] = is_newer(info["version"])
    info["current"] = V.APP_VERSION
    return info
