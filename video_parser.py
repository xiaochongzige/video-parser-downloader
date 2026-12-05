"""视频解析模块：抖音 / 快手 等平台无水印直链提取。

协议来源：com.zx.alldown（海盗下载器 3.0.2）逆向结果
------------------------------------------------------------------
1) 主通道  spapi.cn
   GET https://api.spapi.cn/get?appkey=<APPKEY>&url=<原链接>
   appkey 在 APK 里是 AES-256-ECB 加密后 Base64 藏在 dex 常量中，
   运行时 EncryptionUtil.kdstr() 解出完整 URL 前缀再拼短链。
   返回 JSON: {"status":101,"msg":"获取成功","data":{"title","image","video","music","atlas"}}
   status=101 为成功。

2) 备通道  alldown vparse.php
   GET https://alldown.magictool.cn/vparse.php?url=<原链接>
   结构同上（同一套后端家族的另一个出口）。

3) 三通道 videoparse.php
   POST https://magictool.cn/APItool/videoparse.php
   form: password=zx9823qaz001 & link=<原链接>

4) 本地直解（不依赖第三方，作为兜底）
   抖音: 短链 302 到 iesdouyin 分享页 -> 取 _ROUTER_DATA -> item_list[0].video.play_addr
         play_addr 里的 playwm 一律替换成 play 得到无水印源
   快手: short-video / fw/photo 页面 -> __APOLLO_STATE__ -> photoUrl / mainMvUrls

响应可能被加密：当 body 不含 "status" 时用
   AES-256-CBC key=b"2QsiHTGX2cBHVtUUGRdWAg5Q6Mx0awuc" iv=b"WobLDQYM7RUK0XqN"
解密，再去掉首尾引号并还原 \\uXXXX。
"""

from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, asdict
from pathlib import Path

# ---------------- 常量（来自 APK 逆向） ----------------
APPKEY = "7e8c673248ef697b9697a563cf288ae1"
SPAPI = "https://api.spapi.cn/get"
ALLDOWN = "https://alldown.magictool.cn/vparse.php"
VIDEOPARSE = "https://magictool.cn/APItool/videoparse.php"
VIDEOPARSE_PWD = "zx9823qaz001"

AES_KEY = b"2QsiHTGX2cBHVtUUGRdWAg5Q6Mx0awuc"
AES_IV = b"WobLDQYM7RUK0XqN"

UA_DESKTOP = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
UA_MOBILE = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36")
UA_IOS = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
          "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE

# 平台判定：命中即归类，仅用于界面显示与下载时的 Referer
PLATFORMS = (
    ("douyin", "抖音", ("douyin.com", "iesdouyin.com", "amemv.com")),
    ("kuaishou", "快手", ("kuaishou.com", "chenzhongtech.com", "gifshow.com", "kuaishouapp.com")),
    ("bilibili", "B站", ("bilibili.com", "b23.tv")),
    ("xiaohongshu", "小红书", ("xiaohongshu.com", "xhslink.com")),
    ("ixigua", "西瓜", ("ixigua.com",)),
    ("weibo", "微博", ("weibo.com", "weibo.cn")),
    ("pipixia", "皮皮虾", ("pipix.com", "ippzone.com")),
    ("tiktok", "TikTok", ("tiktok.com",)),
    ("huoshan", "火山", ("huoshan.com", "douyinvod.com")),
)

REFERER = {
    "douyin": "https://www.douyin.com/",
    "kuaishou": "https://www.kuaishou.com/",
    "bilibili": "https://www.bilibili.com/",
    "xiaohongshu": "https://www.xiaohongshu.com/",
    "tiktok": "https://www.tiktok.com/",
}

# 从分享文案里抽链接：抖音/快手的分享语里 URL 前后常带中文和空格
URL_RE = re.compile(r"https?://[^\s\u4e00-\u9fff\"'<>，。、；：！？（）【】]+", re.I)
# 快手口令：纯字母数字串 + 特定长度，或含 ## 包裹
KUAISHOU_CODE_RE = re.compile(r"(?:^|\s)([A-Za-z0-9]{6,12})(?:\s|$)")


@dataclass
class ParseResult:
    ok: bool = False
    platform: str = ""          # douyin / kuaishou / ...
    platform_name: str = ""
    title: str = ""
    video: str = ""             # 无水印直链
    cover: str = ""
    cover_kind: str = ""        # custom=作者自定义封面 / frame=系统抽帧 / 空=未知
    music: str = ""
    images: list[str] = field(default_factory=list)   # 图文/图集
    author: str = ""
    share_url: str = ""         # 解析后落到的规范地址
    channel: str = ""           # spapi / alldown / videoparse / local
    msg: str = ""
    raw: dict = field(default_factory=dict)
    elapsed: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def is_image_post(self) -> bool:
        return not self.video and bool(self.images)


# ---------------- 基础 HTTP ----------------
def _http(url: str, *, data: bytes | None = None, headers: dict | None = None,
          timeout: int = 25, redirect: bool = True) -> tuple[int, bytes, str]:
    """返回 (status, body, final_url)。不抛异常给调用方，只抛底层错误。"""
    h = {"User-Agent": UA_MOBILE, "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_SSL),
        urllib.request.HTTPRedirectHandler() if redirect else _NoRedirect,
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, resp.read(), resp.geturl()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get_json(url: str, timeout: int = 25, headers: dict | None = None) -> tuple[int, str]:
    st, body, _ = _http(url, headers=headers, timeout=timeout)
    return st, body.decode("utf-8", "ignore")


# ---------------- 响应解密 ----------------
def _unescape_unicode(s: str) -> str:
    """还原 \\uXXXX（APK 里 EncryptionUtil.decode 的实现）。"""
    def repl(m):
        try:
            return chr(int(m.group(1), 16))
        except ValueError:
            return m.group(0)
    return re.sub(r"\\u([0-9a-fA-F]{4})", repl, s)


def decrypt_body(text: str) -> str:
    """加密通道解密。失败原样返回。"""
    try:
        from base64 import b64decode
        from Crypto.Cipher import AES
    except Exception:
        return text
    try:
        raw = b64decode(text.strip())
        cipher = AES.new(AES_KEY, AES.MODE_CBC, AES_IV)
        plain = cipher.decrypt(raw).decode("utf-8")
        plain = plain[:-plain[-1]] if plain and 0 < plain[-1] <= 16 else plain
        plain = plain.strip().strip('"')
        return _unescape_unicode(plain)
    except Exception:
        return text


def _json_of(text: str) -> dict | None:
    """把响应体转成 dict：先按明文解析，失败再走解密。"""
    for cand in (text, decrypt_body(text)):
        cand = cand.strip()
        if not cand:
            continue
        s = cand.find("{")
        e = cand.rfind("}")
        if s < 0 or e <= s:
            continue
        try:
            obj = json.loads(cand[s:e + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


# ---------------- URL 抽取 / 平台识别 ----------------
def extract_urls(text: str) -> list[str]:
    """从分享文案里抽出所有 http(s) 链接，去掉尾部常见标点。"""
    out = []
    for m in URL_RE.findall(text or ""):
        u = m.rstrip(",.;:!?)]}'\"")
        if u not in out:
            out.append(u)
    return out


def detect_platform(url: str) -> tuple[str, str]:
    low = (url or "").lower()
    for key, name, hosts in PLATFORMS:
        if any(h in low for h in hosts):
            return key, name
    return "unknown", "未知平台"


def referer_for(platform: str) -> str:
    return REFERER.get(platform, "https://www.douyin.com/")


def unwm(url: str) -> str:
    """去水印标记：抖音 playwm -> play；快手 部分带 /watermark/ 段。"""
    if not url:
        return url
    u = url.replace("/playwm/", "/play/").replace("playwm", "play")
    u = re.sub(r"/watermark/\d*", "", u)
    return u


# ---------------- 通道 1：spapi ----------------
def _via_spapi(link: str, log) -> dict | None:
    u = f"{SPAPI}?appkey={APPKEY}&url={urllib.parse.quote(link, safe='')}"
    st, text = _get_json(u)
    obj = _json_of(text)
    if not obj:
        log(f"[PARSE] spapi 响应无法解析：{text[:120]}")
        return None
    if str(obj.get("status")) != "101":
        log(f"[PARSE] spapi 返回 status={obj.get('status')} msg={obj.get('msg')}")
        return None
    return obj


# ---------------- 通道 2：alldown vparse ----------------
def _via_alldown(link: str, log) -> dict | None:
    u = f"{ALLDOWN}?url={urllib.parse.quote(link, safe='')}"
    st, text = _get_json(u)
    obj = _json_of(text)
    if not obj:
        return None
    if str(obj.get("status")) != "101":
        log(f"[PARSE] alldown 返回 status={obj.get('status')}")
        return None
    return obj


# ---------------- 通道 3：videoparse.php ----------------
def _via_videoparse(link: str, log) -> dict | None:
    data = urllib.parse.urlencode({"password": VIDEOPARSE_PWD, "link": link}).encode()
    try:
        st, body, _ = _http(VIDEOPARSE, data=data, headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": UA_MOBILE,
        })
    except Exception as e:
        log(f"[PARSE] videoparse 请求失败：{str(e)[:80]}")
        return None
    obj = _json_of(body.decode("utf-8", "ignore"))
    if not obj:
        return None
    # 该通道成功标记不固定，只要有 data 就当命中
    if isinstance(obj.get("data"), (dict, str)):
        obj.setdefault("status", 101)
        return obj
    return None


# ---------------- 通道 4：本地直解 ----------------
def _local_douyin(link: str, log) -> dict | None:
    """抖音：短链 -> iesdouyin 分享页 -> _ROUTER_DATA。"""
    try:
        st, body, final = _http(link, headers={"User-Agent": UA_IOS}, redirect=True)
        html = body.decode("utf-8", "ignore")
        m = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", html, re.S)
        if not m:
            # 部分链接落地在 www.douyin.com/video/{id}，改走 iesdouyin
            m2 = re.search(r"/video/(\d{6,})", final or link)
            if m2:
                share = f"https://www.iesdouyin.com/share/video/{m2.group(1)}/"
                st, body, final = _http(share, headers={"User-Agent": UA_IOS})
                html = body.decode("utf-8", "ignore")
                m = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", html, re.S)
        if not m:
            log("[PARSE] 本地通道：抖音分享页未取到 _ROUTER_DATA")
            return None
        data = json.loads(m.group(1))
        loader = data.get("loaderData") or {}
        item = None
        for v in loader.values():
            if isinstance(v, dict):
                for key in ("videoInfoRes", "video_(id)/page"):
                    pass
                res = v.get("videoInfoRes") or {}
                lst = res.get("item_list") or []
                if lst:
                    item = lst[0]
                    break
        if not item:
            for v in loader.values():
                if isinstance(v, dict) and v.get("item_list"):
                    item = v["item_list"][0]
                    break
        if not item:
            log("[PARSE] 本地通道：抖音 item_list 为空")
            return None
        video = (((item.get("video") or {}).get("play_addr") or {}).get("url_list") or [""])[0]
        cover = (((item.get("video") or {}).get("cover") or {}).get("url_list") or [""])[0]
        title = item.get("desc") or ""
        author = ((item.get("author") or {}).get("nickname") or "")
        images = []
        for img in (item.get("images") or []):
            u = ((img or {}).get("url_list") or [""])[0]
            if u:
                images.append(u)
        return {"status": 101, "data": {
            "title": title, "image": cover, "video": unwm(video),
            "music": ((item.get("music") or {}).get("play_url") or {}).get("url_list", [""])[0],
            "atlas": ",".join(images), "author": author,
        }}
    except Exception as e:
        log(f"[PARSE] 本地通道(抖音) 异常：{str(e)[:100]}")
        return None


def _clean_url(u: str) -> str:
    """还原页面里被 HTML/JS 转义过的 URL。"""
    return (u.replace("\\u002F", "/").replace("\\/", "/")
             .replace("\\u0026", "&").replace("&amp;", "&")
             .replace("\\u003D", "=").replace("\\u003F", "?")
             .replace("\\u0025", "%"))


def is_custom_cover(url: str) -> bool:
    """是否为作者自己上传的封面（而非平台从视频里抽的一帧）。

    快手自定义封面 URL 固定带 `_ccc_` 段（clientCacheKey 也以 `_ccc.jpg` 结尾），
    对应页面 INIT_STATE 的 overrideCoverUrls；系统抽帧是 coverUrls，不带该标记。
    """
    u = (url or "").lower()
    return "_ccc_" in u or "_ccc.jpg" in u or "_ccc.webp" in u


def _ks_override_cover(html: str) -> str:
    """从快手作品页取作者自定义封面。

    页面里两套封面并存：
      coverUrls           系统抽帧，横版 16:9（实测 640x360，20KB）—— 不是原封面
      overrideCoverUrls   作者上传的竖版封面（实测 480x640 / cccCoverMap 960x1280）
    优先 jpgCdnNodeView，其次 webpCdnNodeView；两者都没有再退回 _ccc_ 字面量。
    """
    i = html.find('"overrideCoverUrls"')
    seg = html[i:i + 4000] if i >= 0 else html
    for key in ("jpgCdnNodeView", "webpCdnNodeView"):
        m = re.search(
            r'"' + key + r'"\s*:\s*\[\s*\{\s*"cdn"\s*:\s*"[^"]*"\s*,\s*"url"\s*:\s*"((?:[^"\\]|\\.)*)"',
            seg)
        if m:
            u = _clean_url(m.group(1))
            if u.startswith("http"):
                return u
    m = re.search(r'https?://[^"\s<>]+?_ccc_[^"\s<>]+?\.(?:jpg|webp)(?:\?[^"\s<>]*)?', seg)
    return _clean_url(m.group(0)) if m else ""


def _ks_cover_from_page(link: str, log, timeout: int = 12) -> str:
    """非本地通道命中时，补抓一次作品页拿自定义封面。失败静默，不影响视频。"""
    try:
        st, body, _ = _http(link, headers={"User-Agent": UA_MOBILE}, timeout=timeout)
        return _ks_override_cover(body.decode("utf-8", "ignore"))
    except Exception as e:
        log(f"[PARSE] 自定义封面补取失败（不影响视频）：{str(e)[:70]}")
        return ""


def _local_kuaishou(link: str, log) -> dict | None:
    """快手：作品分享页 SSR 直接带明文 mainMvUrls，无需签名。

    落地页形态：
      https://v.m.chenzhongtech.com/fw/long-video/{photoId}?...
      https://c.kuaishou.com/fw/photo/{photoId}
      https://www.kuaishou.com/short-video/{photoId}   (302 到上面几个)
    页面 HTML 内联 JSON 里 photo 对象含：
      mainMvUrls[].url          无水印原片（kwimgs.com CDN）
      overrideCoverUrls         作者自定义封面（优先，竖版海报）
      coverUrls[].url           系统抽帧横版图（仅在无自定义封面时兜底）
      caption / userName / width / height / duration
    主页链接会落到 /fw/user/{userId}，没有 mainMvUrls —— 明确报错而不是空跑。
    """
    try:
        st, body, final = _http(link, headers={"User-Agent": UA_MOBILE}, redirect=True)
        html = body.decode("utf-8", "ignore")
        if "/fw/user/" in (final or "") or "/profile/" in (final or ""):
            log("[PARSE] 本地通道：这是快手主页链接，不是单个作品")
            return None

        mv = re.findall(r'"mainMvUrls":\[\{(?:[^{}]*?)"url":"([^"]+)"', html)
        if not mv:
            # 部分老页面只给 photoUrl（带水印），兜底用
            mv = re.findall(r'"photoUrl":"([^"]+)"', html)
        if not mv:
            log("[PARSE] 本地通道：快手页面未取到 mainMvUrls")
            return None

        cap = re.findall(r'"caption":"((?:[^"\\]|\\.)*)"', html)
        cov = re.findall(r'"coverUrls":\[\{"cdn":"[^"]*","url":"([^"]+)"', html)
        user = re.findall(r'"userName":"((?:[^"\\]|\\.)*)"', html)
        custom = _ks_override_cover(html)   # 作者自定义封面，优先于系统抽帧图

        def _un(s: str) -> str:
            return s.replace("\\u002F", "/").replace("\\/", "/").replace('\\"', '"')

        video = _un(mv[0])
        frame = _clean_url(_un(cov[0])) if cov else ""
        return {"status": 101, "data": {
            "title": _un(cap[0]) if cap else "",
            "image": custom or frame,
            "cover_kind": "custom" if custom else ("frame" if frame else ""),
            "video": unwm(video),
            "music": "",
            "atlas": "",
            "author": _un(user[0]) if user else "",
        }}
    except Exception as e:
        log(f"[PARSE] 本地通道(快手) 异常：{str(e)[:100]}")
        return None


# ---------------- 统一出口 ----------------
def _normalize(obj: dict, link: str) -> ParseResult:
    plat, pname = detect_platform(link)
    d = obj.get("data")
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except Exception:
            d = {}
    d = d or {}
    video = d.get("video") or ""
    images: list[str] = []
    atlas = d.get("atlas") or ""
    if atlas:
        images = [u for u in re.split(r"[,\s]+", atlas) if u.startswith("http")]
    music = d.get("music") or ""
    if isinstance(music, dict):
        music = music.get("url") or ""
    return ParseResult(
        ok=bool(video or images),
        platform=plat, platform_name=pname,
        title=(d.get("title") or "").strip()[:200],
        video=unwm(video),
        cover=d.get("image") or "",
        cover_kind=d.get("cover_kind") or "",
        music=music,
        images=images,
        author=d.get("author") or "",
        share_url=link,
        raw=obj,
    )


def parse(text_or_url: str, log=print, timeout: int = 25, use_local_fallback: bool = True) -> ParseResult:
    """解析一条链接或整段分享文案，返回 ParseResult。

    通道顺序按平台定：
      快手  -> 本地 SSR 直解优先（页面明文给 mainMvUrls，最快最稳），失败再走接口池
      其它  -> spapi -> alldown -> videoparse，再本地兜底
    """
    t0 = time.time()
    urls = extract_urls(text_or_url)
    link = urls[0] if urls else (text_or_url or "").strip()
    if not link.lower().startswith("http"):
        return ParseResult(ok=False, msg="未从输入中识别到链接", elapsed=round(time.time() - t0, 2))
    plat, pname = detect_platform(link)
    log(f"[PARSE] 平台={pname} 链接={link[:110]}")

    remote = (
        ("spapi", lambda: _via_spapi(link, log)),
        ("alldown", lambda: _via_alldown(link, log)),
        ("videoparse", lambda: _via_videoparse(link, log)),
    )
    local = None
    if use_local_fallback:
        if plat == "kuaishou":
            local = ("local", lambda: _local_kuaishou(link, log))
        elif plat == "douyin":
            local = ("local", lambda: _local_douyin(link, log))

    order = ([local] + list(remote)) if (plat == "kuaishou" and local) else (list(remote) + ([local] if local else []))

    last_err = ""
    for name, fn in order:
        try:
            obj = fn()
        except Exception as e:
            last_err = f"{name}: {str(e)[:80]}"
            log(f"[PARSE] {name} 异常：{str(e)[:100]}")
            continue
        if obj:
            r = _normalize(obj, link)
            if r.ok:
                r.channel = name
                # 快手走第三方接口时只给系统抽帧图，补抓一次作品页把作者
                # 自定义封面换上；本地通道已在页面里直接取好，不会重复请求。
                if plat == "kuaishou" and not is_custom_cover(r.cover):
                    extra = _ks_cover_from_page(link, log)
                    if extra:
                        r.cover = extra
                        r.cover_kind = "custom"
                        log("[PARSE] 已补取作者自定义封面（非系统抽帧）")
                    elif r.cover:
                        r.cover_kind = "frame"
                r.elapsed = round(time.time() - t0, 2)
                r.msg = "解析成功"
                log(f"[PARSE] {name} 命中：{r.title[:40]} | 直链 {r.video[:70]} | "
                    f"封面 {'自定义' if r.cover_kind == 'custom' else '抽帧/未知'}")
                return r
            log(f"[PARSE] {name} 返回空数据（video/images 均空）")
        else:
            last_err = last_err or f"{name}: 未命中"

    if plat == "kuaishou":
        msg = "解析失败：请确认复制的是「单个作品」的分享链接；主页、直播、合集链接无法取到视频"
    elif plat == "douyin":
        msg = "解析失败：作品可能已删除或设为私密，短链也可能过期；换一条链接重试"
    elif plat == "unknown":
        msg = "未识别到支持的平台链接（抖音 / 快手 / B站 / 小红书 / 西瓜 / 微博 等）"
    else:
        msg = f"解析失败：{pname} 的作品暂未取到视频源，可稍后重试"
    return ParseResult(ok=False, platform=plat, platform_name=pname, share_url=link,
                       msg=msg, elapsed=round(time.time() - t0, 2))


def probe(url: str, timeout: int = 20) -> tuple[bool, int, str]:
    """探测直链可下载性，返回 (ok, content_length, content_type)。"""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA_MOBILE, "Range": "bytes=0-15",
            "Referer": referer_for(detect_platform(url)[0]),
        })
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
            data = r.read(16)
            ctype = r.headers.get("Content-Type", "")
            total = 0
            cr = r.headers.get("Content-Range") or ""
            m = re.search(r"/(\d+)", cr)
            if m:
                total = int(m.group(1))
            elif r.headers.get("Content-Length"):
                total = int(r.headers["Content-Length"])
            magic = data.startswith(b"\x00\x00\x00") or data[4:8] == b"ftyp"
            return (magic or "video" in ctype or "octet-stream" in ctype), total, ctype
    except Exception:
        return False, 0, ""


def safe_name(s: str, fallback: str = "video") -> str:
    """把标题转成合法文件名（Windows）。40 字上限，避免队列里长到看不清。"""
    s = re.sub(r"[\r\n\t]+", " ", s or "").strip()
    s = re.sub(r'[\\/:*?"<>|]', "_", s)
    s = re.sub(r"[#@\s]+$", "", s)
    s = s.strip(". ") or fallback
    return s[:40]


def guess_ext(url: str, ctype: str = "") -> str:
    if "mp4" in ctype or "video/mp4" in ctype:
        return ".mp4"
    low = (url or "").lower()
    for ext in (".mp4", ".m4v", ".mov", ".webm", ".flv", ".ts"):
        if ext in low:
            return ext
    return ".mp4"


if __name__ == "__main__":
    import sys
    arg = " ".join(sys.argv[1:]) or "https://v.douyin.com/NELG313/"
    r = parse(arg)
    print(json.dumps(r.to_dict(), ensure_ascii=False, indent=2))
