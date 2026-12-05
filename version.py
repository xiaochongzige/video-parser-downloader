"""版本与仓库信息 —— 单点真源。

改版本只改这里；build_parse.py 会读 APP_VERSION 写进 exe 的版本资源，
updater.py 用它跟 GitHub Release 的 tag 比对。
"""

APP_VERSION = "2.0.2"

# 检查更新时默认查的仓库（owner/repo）。可在 parse_config.ini 的 [update] repo 覆盖。
DEFAULT_REPO = "xiaochongzige/video-parser-downloader"

# 发布到 Release 的资产名；updater 优先挑名字里带这个关键字的 exe。
# 注意：中文资产名会被 GitHub 转成 default.exe，所以统一用 ASCII 资产名。
ASSET_KEYWORD = "video-parser-downloader"
