"""打包「视频解析下载器」为单文件 exe。

用法：
  python build_parse.py                  # 版本取 version.py 的 APP_VERSION
  python build_parse.py --version 1.1.0  # 覆盖版本号（CI 用 tag 传入）

产出：dist/视频解析下载器.exe（约 13MB，含 Tcl/Tk 与 pycryptodome）
说明：
  - 不捆绑 ffprobe：规格探测内置 MP4 头解析；同目录放 ffprobe.exe 时优先用它。
  - 会把版本号写进 PE 的 VersionInfo（右键属性 → 详细信息可见），
    检查更新靠它和 Release 的 tag 比对。
"""
from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

import PyInstaller.__main__

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import version as V                                     # noqa: E402

# GitHub Actions 的 Windows runner 默认 stdout 是 cp1252，打印含中文的路径会抛
# UnicodeEncodeError（构建其实已成功，死在最后一行 print）。这里强制 UTF-8。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

NAME = "视频解析下载器"


def _vtuple(s: str) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", s)[:4]]
    while len(nums) < 4:
        nums.append(0)
    return tuple(nums)


def write_version_file(ver: str) -> Path:
    """生成 PyInstaller 的 Windows 版本资源（UTF-8，PyInstaller 自己按需转码）。"""
    vt = _vtuple(ver)
    text = f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={vt}, prodvers={vt},
    mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable('080404B0', [
        StringStruct('CompanyName', 'VideoParserDownloader'),
        StringStruct('FileDescription', '视频解析下载器'),
        StringStruct('FileVersion', '{ver}'),
        StringStruct('InternalName', 'VideoParserDownloader'),
        StringStruct('OriginalFilename', '{NAME}.exe'),
        StringStruct('ProductName', '视频解析下载器'),
        StringStruct('ProductVersion', '{ver}'),
        StringStruct('LegalCopyright', 'MIT License')
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"""
    p = HERE / "build" / "version_info.txt"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def main() -> int:
    ver = V.APP_VERSION
    for i, a in enumerate(sys.argv[1:]):
        if a == "--version" and i + 2 <= len(sys.argv[1:]):
            ver = sys.argv[i + 2].lstrip("vV")

    for d in ("build", "dist"):
        p = HERE / d
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
    vfile = write_version_file(ver)
    print(f"BUILD_VERSION {ver} ({vfile})")

    PyInstaller.__main__.run([
        str(HERE / "parse_app.py"),
        "--name", NAME,
        "--onefile",
        "--windowed",                     # 不弹控制台；--cli / --check-update 仍可用
        "--noconfirm",
        "--clean",
        "--version-file", str(vfile),
        "--distpath", str(HERE / "dist"),
        "--workpath", str(HERE / "build"),
        "--specpath", str(HERE / "build"),
        # 加密响应解密通道（缺了只是少一条通道，但打包时带上更完整）
        "--hidden-import", "Crypto.Cipher.AES",
        "--hidden-import", "Crypto.Util._raw_api",
        # 明显用不到的重量级依赖，排掉能省几 MB
        "--exclude-module", "numpy",
        "--exclude-module", "matplotlib",
        "--exclude-module", "PIL",
        "--exclude-module", "pandas",
        "--exclude-module", "pytest",
    ])

    exe = HERE / "dist" / f"{NAME}.exe"
    if not exe.is_file():
        print("BUILD_FAILED：未产出 exe", file=sys.stderr)
        return 1
    print(f"BUILD_OK {exe} {exe.stat().st_size / 1048576:.1f} MB v{ver}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
