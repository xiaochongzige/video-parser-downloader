"""一键发版：打包 → 建 tag（可选推送）→ 创建/更新 Release → 上传 exe。

鉴权：环境变量 GH_TOKEN（或 GITHUB_TOKEN），需要 repo 权限（classic 勾 repo，
fine-grained 勾 Contents: Read and write）。

用法：
  set GH_TOKEN=ghp_xxx
  python publish_release.py --version 1.0.1
  python publish_release.py --version 1.0.1 --push        # 同时 git tag + push
  python publish_release.py --version 1.0.1 --no-build    # 复用 dist 里的 exe
  python publish_release.py --version 1.0.1 --notes notes.md

只看参数说明：python publish_release.py --help
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import version as V                                     # noqa: E402

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
EXE_NAME = "视频解析下载器.exe"


_TOKEN = ""


def token() -> str:
    """优先级：--token 参数 > GH_TOKEN > GITHUB_TOKEN。"""
    t = _TOKEN or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not t.strip():
        raise SystemExit("缺少 GH_TOKEN：set GH_TOKEN=ghp_xxx 后再跑，或加 --token")
    return t.strip()


def _req(method: str, url: str, data: bytes | None = None,
         headers: dict | None = None) -> tuple[int, bytes]:
    h = {"Authorization": f"Bearer {token()}",
         "User-Agent": "VideoParserDownloader-Release",
         "Accept": "application/vnd.github+json"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def api_json(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    code, body = _req(method, f"{API}{path}", data,
                      {"Content-Type": "application/json"} if data else None)
    try:
        return code, json.loads(body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return code, {"raw": body.decode("utf-8", "replace")[:300]}


def ensure_repo_if_allowed(repo: str, force: bool = False) -> dict:
    """仓库不存在时按需创建（需要 token 有 Administration 或 repo 权限）。"""
    code, data = api_json("GET", f"/repos/{repo}")
    if code == 200:
        print(f"[0/4] 仓库 {data['full_name']} 可用（{data.get('visibility', 'public')}）")
        return data
    if code != 404 or not force:
        raise SystemExit(f"仓库不可访问：{code} {data}")
    name = repo.split("/", 1)[1]
    code, data = api_json("POST", "/user/repos", {
        "name": name,
        "description": "视频解析下载器 · 短视频无水印解析 + 分块断点下载（Windows 单文件 exe，内置自动更新）",
        "private": False,
        "has_issues": True,
        "has_wiki": False,
        "auto_init": False,
    })
    if code not in (200, 201):
        raise SystemExit(f"创建仓库失败：{code} {data}")
    print(f"[0/4] 已创建仓库 {data['full_name']}")
    return data


def build(ver: str) -> Path:
    print(f"[1/4] 打包 v{ver} …")
    r = subprocess.run([sys.executable, str(HERE / "build_parse.py"), "--version", ver],
                       cwd=HERE)
    exe = HERE / "dist" / EXE_NAME
    if r.returncode != 0 or not exe.is_file():
        raise SystemExit("打包失败，见上面的输出")
    print(f"      {exe}  {exe.stat().st_size / 1048576:.1f} MB")
    return exe


def push_tag(repo: str, tag: str, ver: str) -> None:
    print(f"[2/4] 提交并推送 tag {tag} …")
    subprocess.run(["git", "add", "-A"], cwd=HERE, check=False)
    subprocess.run(["git", "commit", "-m", f"release {tag}"], cwd=HERE, check=False)
    subprocess.run(["git", "tag", "-f", tag], cwd=HERE, check=True)
    url = f"https://github.com/{repo}.git"
    subprocess.run(["git", "push", "-f", url, "HEAD:main", tag], cwd=HERE, check=True)


def ensure_release(repo: str, tag: str, notes: str) -> dict:
    code, data = api_json("GET", f"/repos/{repo}/releases/tags/{tag}")
    if code == 200:
        print(f"      已存在 {tag} 的 Release，复用并更新说明")
        api_json("PATCH", f"/repos/{repo}/releases/{data['id']}",
                 {"name": tag, "body": notes, "prerelease": False})
        return data
    code, data = api_json("POST", f"/repos/{repo}/releases", {
        "tag_name": tag, "name": tag, "body": notes,
        "draft": False, "prerelease": False,
    })
    if code not in (200, 201):
        raise SystemExit(f"创建 Release 失败：{code} {data}")
    return data


def upload(repo: str, release: dict, exe: Path) -> None:
    print(f"[4/4] 上传 {exe.name} …")
    for a in release.get("assets", []):
        if a.get("name") == exe.name:
            api_json("DELETE", f"/repos/{repo}/releases/assets/{a['id']}")
    ctype = mimetypes.guess_type(exe.name)[0] or "application/octet-stream"
    data = exe.read_bytes()
    url = (f"{UPLOADS}/repos/{repo}/releases/{release['id']}/assets"
           f"?name={urllib.request.quote(exe.name)}")
    code, body = _req("POST", url, data,
                      {"Content-Type": ctype, "Content-Length": str(len(data))})
    if code not in (200, 201):
        raise SystemExit(f"上传失败：{code} {body.decode('utf-8', 'replace')[:400]}")
    print(f"      完成：{json.loads(body.decode('utf-8'))['browser_download_url']}")


def main() -> int:
    global _TOKEN
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True, help="不带 v，如 1.0.1")
    ap.add_argument("--repo", default=V.DEFAULT_REPO, help="owner/repo")
    ap.add_argument("--token", default="", help="直接给 PAT（不给就读 GH_TOKEN 环境变量）")
    ap.add_argument("--create-repo", action="store_true",
                    help="仓库不存在时自动创建公开仓库")
    ap.add_argument("--notes", default="", help="发布说明文件路径（md）")
    ap.add_argument("--no-build", action="store_true", help="复用 dist 里的 exe")
    ap.add_argument("--push", action="store_true", help="顺便 git tag + push")
    a = ap.parse_args()
    _TOKEN = a.token.strip()

    ver = a.version.strip().lstrip("vV")
    tag = f"v{ver}"
    notes = ""
    if a.notes:
        notes = Path(a.notes).read_text(encoding="utf-8")
    else:
        notes = (
            f"## 视频解析下载器 {tag}\n\n"
            "- 下载：`视频解析下载器.exe`（单文件，免安装）\n"
            "- 程序内「检查更新」会读取本 Release，有新版本时一键下载并自动替换重启\n"
            "- 支持 Windows 10/11 x64，首次运行在 exe 旁生成 `parse_config.ini` 与 `downloads\\`\n"
        )

    ensure_repo_if_allowed(a.repo, force=a.create_repo)

    exe = HERE / "dist" / EXE_NAME
    if a.no_build and not exe.is_file():
        raise SystemExit("--no-build 但 dist 里没有 exe")
    if not a.no_build:
        exe = build(ver)
    if a.push:
        push_tag(a.repo, tag, ver)
    else:
        print("[2/4] 跳过 git 推送（加 --push 才推）")

    print(f"[3/4] 创建 Release {tag} …")
    rel = ensure_release(a.repo, tag, notes)
    # 中文主资产 + ASCII 兜底副本（个别下载客户端对非 ASCII 资产名不友好）
    ascii_exe = exe.with_name("video-parser-downloader.exe")
    ascii_exe.write_bytes(exe.read_bytes())
    upload(a.repo, rel, exe)
    upload(a.repo, rel, ascii_exe)

    print(f"\n完成：https://github.com/{a.repo}/releases/tag/{tag}")
    print(f"客户端检查更新即可看到 v{ver}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
