# 视频解析下载器

单文件 Windows 工具，从抖音 / 快手 / B站 / 小红书分享链接里取出**无水印原片**并下载，附带平台原封面。

**下载最新版**：<https://github.com/xiaochongzige/video-parser-downloader/releases/latest>
（资产名固定为 `video-parser-downloader.exe`，下下来可以随便改名，不影响更新）

- 界面：Tkinter 深色单页，无控制台窗口
- 产物：`dist/视频解析下载器.exe`（单文件，约 14 MB，不需要装 Python）
- 自带 **检查更新**：从本仓库的 Release 拉新版本，校验后自动替换自身并重启

## 自动更新怎么工作

1. **查**：读 `https://api.github.com/repos/xiaochongzige/video-parser-downloader/releases/latest`；
   匿名 API 被限流（60 次/小时/IP）时自动退到抓 `releases/latest` 页面 + `expanded_assets` 片段，两条通道任一成功即可。
2. **比**：把 tag 解析成数字元组比较（`1.10.0 > 1.9.9`），与本 exe 的 `APP_VERSION` 对比。
3. **装**：流式下载到临时目录 → 校验 `sha256:` digest（没有则校验体积 + `MZ` 头 + 体积下限）→
   把新包挪成 `视频解析下载器.new.exe`。
4. **换**：Windows 允许对**运行中的 exe** 改名，于是自身改名 `.old.exe`、新包 `os.replace` 顶到原名，
   失败自动回滚；`.old.exe` 在下次启动时清掉。全程在本进程内完成，不依赖要活过父进程的外部脚本。
5. **重启**：GUI 里换装后自动以新版拉起；`--self-update --no-restart` 则只换不启。

## 发新版（三种方式，任选）

```bat
:: ① 改 version.py 的 APP_VERSION 后 push —— Actions 自动打包发 Release（同版本不重复发）
git commit -am "feat: xxx" && git push

:: ② 打 tag
git tag v1.0.2 && git push origin v1.0.2

:: ③ 本地一键（打包 + 建 Release + 传附件，需要 GH_TOKEN）
set GH_TOKEN=ghp_xxx
python publish_release.py --version 1.0.2 --create-repo
```

CI 在 `windows-latest` 上跑 `build_parse.py`，产物只上传 ASCII 资产名——
中文文件名会被 GitHub 改写成 `default.exe`，所以不要改回去。

## 功能

| 功能 | 说明 |
|---|---|
| 粘贴解析 | 一键读剪贴板；整段分享文案也能自动抽出链接 |
| 四通道解析 | spapi / alldown / videoparse / 本地直解，快手优先走本地 SSR |
| 直链探测 | HEAD/Range 取大小与类型，探测不过会在下载时复核 |
| 分块下载 | Range 分片多线程 + 断点续传（`.part` 复用）+ 实时速度/剩余时间 |
| 按标题归档 | 输出目录/标题/标题.mp4，原封面同名同目录并存 |
| 直链过期 | 下载失败自动重新解析一次再续传 |
| 记录表 | 时间/平台/标题/大小/状态；双击重下、打开文件位置、清空记录 |
| 规格显示 | 内置 MP4 头解析取分辨率与时长；同目录放 `ffprobe.exe` 时优先用它 |

配置在 exe 同目录的 `parse_config.ini`：

```ini
[download]
out_dir =            ; 留空 = 程序目录\downloads
segments = 8         ; 分块线程数
download_cover = 1   ; 是否保存平台原封面

[update]
repo =               ; 留空 = 内置默认仓库
check_on_start = 1   ; 1 = 启动时静默检查一次
```

## 命令行

```bat
视频解析下载器.exe --cli "https://v.kuaishou.com/xxxx" --dir "D:\视频"
视频解析下载器.exe --link "https://v.kuaishou.com/xxxx"        :: 启动即解析
视频解析下载器.exe --check-update                             :: 0=最新 3=有新版本
视频解析下载器.exe --self-update [--no-restart]               :: 下载并替换自身
```

`--check-update` 会把结果写进同目录 `last_check.json`，方便脚本判断。
设环境变量 `VP_DL_GH_TOKEN` 可以让检查走带鉴权的 API（避开匿名 60 次/小时限流）。

## 从源码运行 / 打包

```bat
python -m pip install -r requirements.txt
python parse_app.py                  :: 源码跑界面
python build_parse.py                :: 出包，版本取 version.py
python build_parse.py --version 1.1.0
```

## 发版（这就是「GitHub 后端」）

更新检查读的是 `GET /repos/{owner}/{repo}/releases/latest`，所以**发一个 Release 就完成一次更新分发**，不需要服务器。

### 方式一：CI 自动（推荐）

打 tag 即触发 `.github/workflows/release.yml`：

```bat
git tag v1.0.1
git push origin v1.0.1
```

Actions 会在 `windows-latest` 上装依赖、打包、校验体积、创建 Release 并上传 exe。
跑完客户端点「检查更新」就能看到 v1.0.1。

### 方式二：本地脚本

```bat
set GH_TOKEN=ghp_xxxxxxxx
python publish_release.py --version 1.0.1 --push
```

`publish_release.py` 做四件事：打包 → （可选）打 tag 并推送 → 创建或更新 Release → 上传 exe 附件。
重复上传同名附件会先删旧的，不会撞 422。

Token 权限：classic PAT 勾 `repo`；fine-grained 勾 `Contents: Read and write`。

## 更新是怎么实现的

`updater.py`，只用标准库：

1. **查版本**：优先 REST API（带 `digest`）；匿名 API 每 IP 每小时 60 次，很快会 403，
   于是自动退回抓 `releases/latest` 页面 + `expanded_assets` 片段，正则取 tag 与 exe 资产。
2. **比版本**：按数字元组比，`1.10.0 > 1.9.9`，不会栽在字典序上。
3. **下载**：流式写到 `%TEMP%`，先 `.part` 再原子改名，支持取消。
4. **校验**：有 `sha256:` digest 就校验哈希；没有就校验大小；两者都没有则查 `MZ` 头 + 体积下限。
5. **替换**：新版本直接下到程序目录的 `{name}.new.exe`。Windows 不允许覆盖运行中的 exe，
   但**允许把它改名**——所以本进程自己做两步：`自己改名成 .old.exe` → `新文件顶到原名`，
   失败自动回滚。全程不依赖任何要活过父进程的外部脚本，之后拉起新进程、本进程退出。

失败不会损坏现有安装：所有校验都在替换之前，任何一步不过就中止并提示；改名后写入失败会回滚旧文件。

## 目录

```
parse_app.py       界面 + 下载编排 + CLI
updater.py         检查更新 / 下载 / 自替换
video_parser.py    四通道解析
video_download.py  分块下载 + 断点续传 + 封面
version.py         版本号与仓库（改版本只改这里）
build_parse.py     PyInstaller 打包（写 VersionInfo）
publish_release.py 本地发版脚本
.github/workflows/release.yml  打 tag 自动发版
```

## 许可

MIT
