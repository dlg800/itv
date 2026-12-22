#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ══ 墨影视 TV 直装版（2026-12-22）——无 YaoPlayer、无原生云播桥接 ═══════════
# 相对 rev14（夸克登录版）的改动，只有下面这些，站点表/解析/播放参数一行未动：
#   1) COOKIE_115 / COOKIE_QUARK 全部内置明文账号（电视上没有 Windows DPAPI 会话可读，
#      也没有 YaoPlayer「网络连接」可复用），账号已实测有效：
#        · 115  → UID 100998654 / KID e004db6d…（webapi.115.com/files 返回 200）
#        · 夸克 → __pus+ctoken 登录态（clouddrive/member 返回 SUPER_VIP）
#   2) 彻底关掉播放器原生网盘桥接：NATIVE_CLOUD_OFF = True，
#      不再依赖宿主注入的 _YAOPLAYER_CLOUD_V2，夸克一律走 py 自己的登录态 + 本地代理。
#   3) 115 默认改走本地代理（115_proxy 默认 "1"）：电视播放器不一定转发自定义 header，
#      直链的 pmt 签名又绑 UA(115disk/30.1.0)，交给 py 自己带 header 拉流最稳。
#   4) 日志/py-debug.log 改写到 Android 可写目录（tempfile），不再找 LOCALAPPDATA/Yaoplayer。
#   5) DPAPI 解密在 Android 上是空实现（没有 ctypes.WinDLL），读到就跳过，不会抛异常。
#   6) 并发线程默认 64（电视盒子 CPU 弱，128 路会把解码抢卡），可用 accel_thread 调。
# 需要：宿主 python 里必须有 requests（墨影视「工具插件 → python」模块自带）。
# 播放：返回 http://127.0.0.1:port/s/xxx 本地代理地址，播放器只当普通 http 流播。
# ═══════════════════════════════════════════════════════════════════════════
# 作者：最后的夏天
# 改：域名探测把 403/404 也当死站（原来 HEAD 返回 403 不抛异常，会把死域名当成活站锁住）；
#     支持在 init 的 extend 里传 "site"/"site_url"/"site_list" 直接指定域名，换站不用改代码；
#     站点全挂时详情页给明确提示，不再显示“未找到夸克链接”；
#     SITE 内置了 3 个可用镜像（www.hjzhencai.top 已被墙，TLS 握手即重置）。
# 观影|4K：站点公网侧全站登录墙 + PoW，cookie 由作者服务下发，本机拿不到；
#     现改为自带账号直连（PoW + 登录 + 自己的 panlist），TV 版不桥接 AinanPlayer。

import base64
import http.client as _lsp_http
import json
import os
import re
import socket
import ssl as _lsp_ssl
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote, unquote, urlsplit as _lsp_urlsplit

import requests
try:
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
except Exception:
    HTTPAdapter = None
    Retry = None

sys.path.append('..')
try:
    from base.spider import Spider
except ImportError:
    class Spider(object):
        def init(self, extend=""):
            pass

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

try:
    from lxml import html as _lxml_html
except Exception:
    _lxml_html = None


def _css_to_xpath(css):
    """把用到的少量 CSS 选择器转成 XPath（tag / .class / [attr] / [attr*=v] / 空格 / 逗号）。"""
    out = []
    for sel in css.split(","):
        parts = [p for p in sel.strip().split() if p]
        if not parts:
            continue
        steps = []
        for part in parts:
            m = re.match(r"^([A-Za-z][\w-]*)", part)
            tag = m.group(1) if m else "*"
            rest = part[len(m.group(1)) if m else 0:]
            conds = []
            for cls in re.findall(r"\.([\w-]+)", rest):
                conds.append("contains(concat(' ',normalize-space(@class),' '),' %s ')" % cls)
            for attr, op, val in re.findall(
                    r"\[\s*@?([\w-]+)\s*(?:(\*=|[\^$]=|=)\s*['\"]?([^'\"\]]*)['\"]?)?\s*\]", rest):
                if not op:
                    conds.append("@%s" % attr)
                elif op == "*=":
                    conds.append("contains(@%s,'%s')" % (attr, val))
                elif op == "=":
                    conds.append("@%s='%s'" % (attr, val))
                elif op == "^=":
                    conds.append("starts-with(@%s,'%s')" % (attr, val))
                elif op == "$=":
                    conds.append("substring(@%s,string-length(@%s)-%d)='%s'"
                                 % (attr, attr, max(len(val) - 1, 0), val))
            steps.append("descendant::" + tag + ("[%s]" % " and ".join(conds) if conds else ""))
        out.append("/".join(steps))
    return out


class _Node(object):
    """lxml / bs4 双后端的最小适配：select、select_one、get、text。"""
    __slots__ = ("e",)

    def __init__(self, e):
        self.e = e

    def _lxml(self):
        return hasattr(self.e, "xpath")

    def select(self, css):
        if self._lxml():
            nodes, seen = [], set()
            for xp in _css_to_xpath(css):
                try:
                    for el in self.e.xpath(xp):
                        if id(el) not in seen:
                            seen.add(id(el))
                            nodes.append(_Node(el))
                except Exception:
                    continue
            return nodes
        try:
            return [_Node(el) for el in self.e.select(css)]
        except Exception:
            return []

    def select_one(self, css):
        found = self.select(css)
        return found[0] if found else None

    def get(self, key, default=None):
        try:
            val = self.e.get(key)
        except Exception:
            val = None
        return default if val is None else val

    def text(self):
        try:
            if self._lxml():
                return (self.e.text_content() or "").strip()
            return self.e.get_text(strip=True)
        except Exception:
            return ""

    def is_tag(self, name):
        try:
            return str(getattr(self.e, "tag", "")).lower() == name
        except Exception:
            return False


def parse_doc(html):
    if not html:
        return None
    if _lxml_html is not None:
        try:
            return _Node(_lxml_html.fromstring(html))
        except Exception:
            pass
    if BeautifulSoup is not None:
        try:
            return _Node(BeautifulSoup(html, "html.parser"))
        except Exception:
            pass
    return None

MOBILE_UA = ("Mozilla/5.0 (Linux; Android 11; M2007J3SC Build/RKQ1.200826.002; wv) "
             "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/77.0.3865.120 "
             "MQQBrowser/6.2 TBS/045714 Mobile Safari/537.36")
PC_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
         "uc-cloud-drive/2.5.20 Chrome/100.0.4896.160 Electron/18.3.5.4-b478491100 "
         "Safari/537.36 Channel/pckk_other_ch")
GUEST_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
# 夸克原片 CDN 放行的客户端 UA（与官方客户端同款标识）
CDN_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 Safari/537.36")
# 走 dl-pc 客户端链必须用这一枚（yao 作者那套参数的原样 UA）：
# 换成 uc-cloud-drive / 浏览器 UA，file/download 恒回 31001「pc web guest」。
QUARK_CLIENT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 "
                   "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch")
# 玩偶站（edgeong 线路）的 WAF 只放行这一个“错拼”UA（WebKlt），换成正常 UA 一律 567；
# www.wogg.net 走 Cloudflare 会 403，所以固定用 edgeong 域名 + 这枚 UA。
WOGG_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKlt/537.36 "
           "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36")

# 夸克预览链接口必须用「无登录态」的干净会话去问：带上 __pugs 等会话 cookie
# 后，返回的预览链会被 CDN 降级/限速（实测同样的片源从满速掉到几百 KB）。
def _anon_get(url, params=None, headers=None, timeout=15):
    try:
        _s = requests.Session()
        _s.trust_env = False
        return _s.get(url, params=params, headers=headers, timeout=timeout)
    finally:
        try:
            _s.close()
        except Exception:
            pass


VIDEO_EXT = ('.mp4', '.mkv', '.ts', '.iso', '.rmvb', '.avi', '.mov', '.mpeg', '.mpg',
             '.wmv', '.3gp', '.asf', '.m4v', '.flv', '.vob', '.strm', '.tp', '.f4v',
             '.webm', '.m2ts', '.ogv')

# 播放器能直接软解的格式；ISO/IMG 这类光盘镜像交给播放器按蓝光主标题处理
PLAYABLE_EXT = ('.mp4', '.mkv', '.ts', '.m2ts', '.avi', '.mov', '.flv', '.wmv', '.rmvb',
                '.rm', '.webm', '.m4v', '.mpg', '.mpeg', '.3gp', '.asf', '.f4v', '.ogv', '.m3u8')
ISO_LIKE_EXT = ('.iso', '.img', '.bin', '.dvd', '.mds', '.mdf')


def _pylog(msg):
    """轻量诊断：只记 403/断流/换链这类异常，256KB 滚动。
    TV 版：不再依赖 LOCALAPPDATA/Yaoplayer，写到进程可写目录（Android 上是 app cache）。"""
    try:
        base = os.environ.get("DOUBAO_PY_LOG_DIR") or tempfile.gettempdir()
        d = base
        if not os.path.isdir(d):
            os.makedirs(d)
        p = os.path.join(d, "py-debug.log")
        if os.path.exists(p) and os.path.getsize(p) > (256 << 10):
            os.remove(p)
        with open(p, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass

# 完全不用播放器原生网盘桥接（不借宿主账号）就置 True：
#   好处——白名单彻底无关，yao 升级后不用再补哈希；
#   代价——夸克掉回匿名预览链 3~5MB/s（4K 会卡），115 不受影响（py 自带登录态，12~20MB/s）。
# 也可以不改这里，在源的扩展参数里写 "native_cloud":"0" 临时关掉。
NATIVE_CLOUD_OFF = True

# 观影|4K 的 8 个中文域名（punycode，同一台机 85.137.53.58）
GY_DOMAINS = [
    'https://www.xn--wcv59z.com',            # 教父
    'https://www.xn--kivn76b41nnhi.com',     # 星际穿越
    'https://www.xn--rhqp87dfoiv9a830g.com',  # 楚门的世界
    'https://www.xn--74qy8dk4drvg29x.com',   # 泰坦尼克号
    'https://www.xn--10vr61a3xc5x3b.com',    # 盗梦空间
    'https://www.xn--74qz10cqsltibh40akss.com',  # 肖申克的救赎
    'https://www.xn--dpqv20e8ug6r8a.com',    # 阿甘正传
    'https://www.xn--vcsx1ip8b8w4i.com',     # 黑客帝国
]

PAN_RES = [
    ("夸克", re.compile(r"https?://pan\.quark\.cn/s/[0-9a-zA-Z]+(?:\?pwd=\w+)?")),
    ("UC", re.compile(r"https?://drive\.uc\.cn/s/[0-9a-zA-Z]+(?:\?pwd=\w+)?")),
    # 115 分享：115cdn.com / 115.com / anxia.com，页面里叫 password、接口里叫 receive_code
    ("115", re.compile(r"https?://(?:115cdn|115|anxia)\.com/s/[0-9a-zA-Z]+(?:\?password=[0-9a-zA-Z]+)?")),
]


# ══ 115 网盘：自动复用 Yaoplayer「网络连接 → 115网盘」扫码登录的账号 ═══════════
# 不用填账号：脚本自己去读取播放器保存的 115 会话（network-connections.json，
# 密码字段是 Windows DPAPI 加密的，这里在本机解密）。想手动指定才填 COOKIE_115，
# 格式：UID=xxx; CID=xxx; SEID=xxx
COOKIE_115 = 'UID=100998654_I1_1796471052; CID=08e266535ea61fa59ef982fe0880bbd7; SEID=4706503b2b2abef16b6a4c80316827ab10c7348644b5c8f3e8a3043c65552686ba507ae8433cabb59bfc0856fbb9c5166d23437e453b4596d50ffa73; KID=e004db6d913fb5daa716b6673fd0b70e'
_COOKIE115_CACHE = {}


def _dpapi_unprotect(b64_text):
    """解密 Windows DPAPI(当前用户) 保护的字符串，失败返回空串。"""
    try:
        import ctypes
        if not hasattr(ctypes, "WinDLL"):
            return ""
        from ctypes import wintypes

        class _Blob(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

        raw = base64.b64decode(b64_text)
        buf = ctypes.create_string_buffer(raw, len(raw))
        src = _Blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
        out = _Blob()
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = crypt32.CryptUnprotectData
        fn.restype = wintypes.BOOL
        fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                       ctypes.POINTER(_Blob)]
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(out)):
            return ""
        try:
            return ctypes.string_at(out.data, out.size).decode("utf-8", "ignore")
        finally:
            kernel32.LocalFree(out.data)
    except Exception:
        return ""


def _conn_files():
    """可能的 network-connections.json 路径。
       播放器跑 PY 源时会把 LOCALAPPDATA/USERPROFILE 指到会话沙盒（空目录），
       所以优先用 __file__ 反推真实路径（脚本在 ...\\pysource\\sessions\\worker-xxx\\ 下）。"""
    import glob
    cands = []

    def _add(pat):
        try:
            cands.extend(glob.glob(pat))
        except Exception:
            pass

    try:
        here = os.path.dirname(os.path.abspath(__file__))
        for _ in range(9):
            _add(os.path.join(here, "Programs", "*", "portable_config", "files",
                              "network-connections.json"))
            _add(os.path.join(here, "portable_config", "files", "network-connections.json"))
            _add(os.path.join(here, "Yaoplayer", "portable_config", "files",
                              "network-connections.json"))
            parent = os.path.dirname(here)
            if not parent or parent == here:
                break
            here = parent
    except Exception:
        pass
    la = os.environ.get("LOCALAPPDATA", "")
    if la:
        _add(os.path.join(la, "Programs", "*", "portable_config", "files",
                          "network-connections.json"))
        _add(os.path.join(la, "Yaoplayer", "portable_config", "files",
                          "network-connections.json"))
    for drive in ("C:", "D:", "E:"):
        _add(drive + "\\Users\\*\\AppData\\Local\\Programs\\*\\portable_config\\files"
                     "\\network-connections.json")
    seen, out = set(), []
    for p in cands:
        try:
            if not os.path.isfile(p):
                continue
            k = os.path.normcase(os.path.abspath(p))
        except Exception:
            continue
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def _cookie_text(pw):
    """播放器存的 password 字段 → 'UID=..; CID=..; SEID=..'"""
    if isinstance(pw, dict):
        return "; ".join(name + "=" + pw[name] for name in ("UID", "CID", "SEID", "KID")
                         if isinstance(pw.get(name), str) and pw.get(name))
    if not isinstance(pw, str):
        return ""
    pw = pw.strip()
    if not pw:
        return ""
    if pw.startswith("dpapi:"):
        pw = _dpapi_unprotect(pw[6:]).strip()
    if pw.startswith("{"):
        try:
            return _cookie_text(json.loads(pw))
        except Exception:
            return ""
    return pw


def _player_115_cookie():
    """读取播放器扫码登录后保存的 115 会话；取不到返回空串。"""
    if "v" in _COOKIE115_CACHE:
        return _COOKIE115_CACHE["v"]
    found = ""
    for path in _conn_files():
        try:
            with open(path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except Exception:
            continue
        for prof in (data.get("profiles") if isinstance(data, dict) else None) or []:
            if not isinstance(prof, dict):
                continue
            kind = str(prof.get("type") or "").lower()
            addr = str(prof.get("address") or "").lower()
            if "115" not in kind and "115" not in addr:
                continue
            text = _cookie_text(prof.get("password"))
            up = text.upper()
            if "UID=" in up and "SEID=" in up:
                found = text
                break
        if found:
            break
    _COOKIE115_CACHE["v"] = found
    return found


def cookie115(ext=None):
    """统一的 115 Cookie 入口：配置 > 常量 > 播放器扫码会话。"""
    ext = ext or {}
    for key in ("115_cookie", "cookie115", "115cookie"):
        try:
            v = ext.get(key)
        except Exception:
            v = None
        if isinstance(v, str) and v.strip():
            return v.strip()
    if COOKIE_115.strip():
        return COOKIE_115.strip()
    return _player_115_cookie()


# 夸克：登录版 —— 用账号换 dl-pc-* 客户端链，单连接跑满带宽。
# 取链顺序：file/download(pr=pc → pr=ucpro) → 匿名预览(rich_text/preview)。
# 账号链失败/未登录时自动回落匿名链，播放侧照旧走多连接代理。
COOKIE_QUARK = '_UP_28A_52_=532; _UP_6D1_64_=069; _UP_F7E_8D_=slQ1U9g0Nkr4g%2FoV5xXdmEPwKLOVbxJPcg0RzQPI6KmBtV6ZMgPh38l93pgubgHDQqhaZ2Sfc0qv%2BRantbfg1mWGAUpRMP4RqXP78Wvu%2FCfvkWWGc5NhCTV71tGOIGgDBR3%2Bu6%2Fjj46A5wYzaEPPAOlXg4gfauZfRUXqOxAXoyOaqvDrBDdT5oIkjKMDRk1%2FOm0qJXeruCtWZJwHQrv%2BnZupBpImi1S%2FMDnjwBUlzjfpkkXvB4b9D4InCxl1g1C0s1YxLzJs52lWdoIk19nvWfytP81cJKxfv1GfwBTrR0bS%2FBGt91fGhZMwyZvOKbU%2F8ZkbgrGvmwxqzivluzXqQHrmHUwax9fVlczEGdRq2nJkSi56LgyDrXpsyYdGYA0F4Cj%2Fntr80vkUTca5E0LqLcBEt4UN6jDY; _UP_A4A_11_=wba34154dc3649baa3822ac3f1745ed9; _UP_D_=pc; __pus=8689c33391ccc1bdc64e17672e0020b3AAQyKuKhjHao82Mzvhu05iOJrE9EhVWliNC9goz6NsrExeDposQIT7AVKSjFO6tkKI3PNHX+08Y1lLV84/0tKvae; __kp=3f7a5100-fc50-11f1-9f10-1d5ef928d477; __kps=AARzFaZuwbyjPRdswc48i/gp; __ktd=IC9J9GZkHFfZ/7CjDnhjsg==; __uid=AARzFaZuwbyjPRdswc48i/gp; ctoken=os3WbNFX4qqhSax2Uqlm8N53; __puus=a043b1409b5498893fa0855907da0ecbAARj1SyKK1dWBDL5ouXOxgyZ657Ta0v6RV2A5z6BmCIq2SLOPR/VshWQjfEupXIJk1A7KGU3vmRvgEFp7C1phnK1SFs9XKlCZ7aa1oaqVHJyz4+GiB0YViYPh7DmSVYoFXXbd9jc0eFVXu8SbN7A7/JGFUvaLmhIJtIU4NY9ENp5KsGpkJRSXePRO784+H0mVZ6g02bEj4nAHZkQSIreeaWt'   # 内置登录态（__pus/ctoken/__puus），来自本机 YaoPlayer 扫码会话
_COOKIEQUARK_CACHE = {}

# 2026-12-22 实测：账号态拿到的 dl-pc-* 客户端链在本机/电视出口一律 412
# （8 种 header 组合、有无 Referer、换 UA 全 412），只有匿名预览链 dl-c-* 能 206。
# 所以拿到 dl-pc 链先探 1 字节，不通就记 30 分钟，直接走预览链，别再让播放器等死链。
_DLPC_DEAD = {}


def _player_quark_cookie():
    """读取播放器扫码登录后保存的夸克会话；取不到返回空串。"""
    if "v" in _COOKIEQUARK_CACHE:
        return _COOKIEQUARK_CACHE["v"]
    found = ""
    for path in _conn_files():
        try:
            with open(path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except Exception:
            continue
        for prof in (data.get("profiles") if isinstance(data, dict) else None) or []:
            if not isinstance(prof, dict):
                continue
            kind = str(prof.get("type") or "").lower()
            addr = str(prof.get("address") or "").lower()
            name = str(prof.get("name") or "")
            if "quark" not in kind and "quark" not in addr and "夸克" not in name:
                continue
            text = _cookie_text(prof.get("password"))
            if not text:
                continue
            if "=" in text and ";" in text and ("__pus" in text or "ctoken" in text):
                found = text
                break
        if found:
            break
    _COOKIEQUARK_CACHE["v"] = found
    return found


def quark_cookie(ext=None):
    """夸克 Cookie 入口（登录版）：配置 > 常量 > 播放器扫码会话。

    这一版是为了走 dl-pc-* 客户端下载链才用账号的；取不到 Cookie 时
    自动退回匿名预览链，不会因为没登录直接播不了。
    """
    ext = ext or {}
    for key in ("quark_cookie", "cookie_quark", "quarkcookie"):
        try:
            v = ext.get(key)
        except Exception:
            v = None
        if isinstance(v, str) and v.strip():
            return v.strip()
    if COOKIE_QUARK.strip():
        return COOKIE_QUARK.strip()
    return _player_quark_cookie()


# 115 proapi 现代接口的 m115 加密（纯标准库实现，取自木偶115源码）
_M115_MOD = int('8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b86021'
                '36477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad633'
                '8c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f1'
                '0a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683', 16)
_M115_EXP = 65537
_M115_LONG_KEY = bytes.fromhex('7806ad4c33865d184c013f46')
_M115_SEED = bytes.fromhex(
    'f0e569aebfdcbf8a1a45e8be7da673b8de8fe7c445da86c49b648b146ab4f1aa'
    '3801359e26692c86006b4fa5363462a62a966818f24afdbd6b978f4d8f8913b7'
    '6c8e93ed0e0d483ed72f88d8fefe7e8650954fd1eb832634db667b9c7e9d7a81'
    '32eab633de3aa95934663baaba816048b9d5819cf86c8477ff5478265fbee81e'
    '369f34805c452c9b76d51b8fccc3b8f5')


def _m115_key(seed, length):
    return bytes(((v + _M115_SEED[length * i]) & 255) ^ _M115_SEED[length * (length - i - 1)]
                 for i, v in enumerate(seed[:length]))


def _m115_xor(data, key):
    pre = len(data) % 4
    return bytes(v ^ key[(i if i < pre else i - pre) % len(key)] for i, v in enumerate(data))


def _m115_pub(block, width):
    return pow(int.from_bytes(block, 'big'), _M115_EXP, _M115_MOD).to_bytes(width, 'big')


def _m115_encode(payload, key):
    width = (_M115_MOD.bit_length() + 7) // 8
    data = key + _m115_xor(_m115_xor(payload, _m115_key(key, 4))[::-1], _M115_LONG_KEY)
    out = []
    for s in range(0, len(data), width - 11):
        part = data[s:s + width - 11]
        pad = bytes(v or 1 for v in os.urandom(width - len(part) - 3))
        out.append(_m115_pub(b'\x00\x02' + pad + b'\0' + part, width))
    return base64.b64encode(b''.join(out)).decode("ascii")


def _m115_decode(encoded, key):
    width = (_M115_MOD.bit_length() + 7) // 8
    enc = base64.b64decode(encoded, validate=True)
    if not enc or len(enc) % width:
        raise ValueError("bad ciphertext")
    blocks = []
    for s in range(0, len(enc), width):
        block = _m115_pub(enc[s:s + width], width)
        end = block.find(b'\0', 2)
        if block[:2] not in (b'\x00\x01', b'\x00\x02') or end < 10:
            raise ValueError("bad padding")
        blocks.append(block[end + 1:])
    data = b''.join(blocks)
    if len(data) < 16:
        raise ValueError("missing key")
    return _m115_xor(_m115_xor(data[16:], _m115_key(data, 12))[::-1], _m115_key(key, 4))


def _natkey(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', s or '')]


class Pan115:
    """115 网盘分享
       - 列表：GET /share/snap?share_code=&receive_code=&cid= 匿名可用，能列分集
       - 直链：必须带登录 Cookie；扫码登录的会话只能走 proapi 现代接口
               POST /app/1.0/web/1.0/share/downurl（m115 加密），失败再退旧 webapi"""

    API = "https://webapi.115.com"
    RECENT_CID = "3398435102011812474"   # 「最近接收」目录（播放时自动接收落地处）
    SHARE_RE = re.compile(r"https?://(?:115cdn|115|anxia)\.com/s/([0-9a-zA-Z]+)"
                          r"(?:\?password=([0-9a-zA-Z]+))?")

    def __init__(self, cookie=""):
        self.cookie = (cookie or "").strip()
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"User-Agent": PC_UA, "Referer": "https://115.com/",
                                     "Accept": "application/json, text/plain, */*"})
        self._cache = {}

    def enabled(self):
        return bool(self.cookie)

    @classmethod
    def parse(cls, url):
        m = cls.SHARE_RE.search(url or "")
        return (m.group(1), m.group(2) or "") if m else ("", "")

    def _headers(self, referer=None):
        h = {"User-Agent": PC_UA, "Referer": referer or "https://115.com/",
             "Accept": "application/json, text/plain, */*"}
        if self.cookie:
            h["Cookie"] = self.cookie
        return h

    # ---------- 自动清理：播放产生的「最近接收」文件，彻底删除 + 清空回收站 ----------
    def recent_files(self, cid=None):
        """列出「最近接收」目录，返回 [{fid,n,s,t}]"""
        try:
            r = self.session.get(self.API + "/files",
                                 params={"aid": 1, "cid": cid or self.RECENT_CID,
                                         "offset": 0, "limit": 200, "format": "json"},
                                 headers=self._headers(), timeout=15)
            d = r.json()
            return d.get("data") or [] if isinstance(d, dict) else []
        except Exception:
            return []

    def purge(self, fids, pid=None):
        """彻底删除（不进回收站）：POST /rb/delete，必须带 ignore_warn=0"""
        fids = [str(x) for x in (fids or []) if x]
        if not fids:
            return False
        data = {"pid": str(pid or self.RECENT_CID), "ignore_warn": "0", "format": "json"}
        for i, f in enumerate(fids):
            data["fid[%d]" % i] = f
        try:
            r = self.session.post(self.API + "/rb/delete", data=data,
                                  headers=self._headers(), timeout=20)
            d = r.json()
            return bool(d.get("state")) if isinstance(d, dict) else False
        except Exception:
            return False

    def clean_rb(self, pwd="888888"):
        """清空回收站：POST /rb/clean（不是 /rb/clear）"""
        try:
            r = self.session.post(self.API + "/rb/clean",
                                  data={"password": str(pwd or ""), "format": "json"},
                                  headers=self._headers(), timeout=20)
            d = r.json()
            return bool(d.get("state")) if isinstance(d, dict) else False
        except Exception:
            return False

    def _snap(self, code, pwd, cid="0", limit=1000, referer=None):
        params = {"share_code": code, "offset": 0, "limit": limit, "cid": cid,
                  "asc": "1", "format": "json"}
        if pwd:
            params["receive_code"] = pwd
        try:
            h = dict(self._headers(referer))
            h.pop("Cookie", None)
            h.pop("cookie", None)
            r = self.session.get(self.API + "/share/snap", params=params,
                                 headers=h, timeout=15)
            r.encoding = "utf-8"
            d = r.json()
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def share(self, url):
        """返回 (shareinfo, [{name, fid, size}])，只留视频文件，按文件名自然排序"""
        ent = self._cache.get(url)
        if ent and time.time() - ent[1] < 1800:
            return ent[0]
        code, pwd = self.parse(url)
        if not code:
            return None, []
        referer = url if url.startswith("http") else "https://115cdn.com/s/" + code
        root = self._snap(code, pwd, "0", 200, referer)
        data = root.get("data") or {}
        if not data.get("list"):
            return None, []
        info = dict(data.get("shareinfo") or {})
        ui = data.get("userinfo") or {}
        if ui.get("user_id"):
            info["user_id"] = str(ui["user_id"])
            info["user_name"] = ui.get("user_name", "")
            info["uid"] = info["user_id"]
        files = []
        for it in data.get("list") or []:
            self._walk(code, pwd, it, files, referer, 0)
        files.sort(key=lambda x: _natkey(x.get("name") or ""))
        res = (info, files)
        self._cache[url] = (res, time.time())
        return res

    def _walk(self, code, pwd, it, out, referer, depth):
        if depth > 6:
            return
        name = it.get("n") or ""
        fid = str(it.get("fid") or "")
        if fid:
            if name.lower().endswith(VIDEO_EXT):
                out.append({"name": name, "fid": fid, "size": int(it.get("s") or 0)})
            return
        cid = str(it.get("cid") or "")
        if not cid or cid == "0":
            return
        d = self._snap(code, pwd, cid, 1000, referer)
        for c in ((d.get("data") or {}).get("list") or []):
            self._walk(code, pwd, c, out, referer, depth + 1)

    @staticmethod
    def _boost(u):
        """us/uc 参与 pmt 签名，改动会直接变成 {"message":"invalid signature"}，
        所以这里只做原样返回（保留函数名，避免其它调用点再改）。"""
        return u

    def play_url(self, code, pwd, fid, uid=""):
        """换播放直链，返回 (url, err)。① proapi 现代接口 ② 旧 webapi"""
        if not self.enabled():
            return "", "115 没有登录态"
        errs = []
        try:  # ① 现代接口
            key = os.urandom(16)
            payload = json.dumps({"share_code": code, "receive_code": pwd or "",
                                  "file_id": str(fid), "user_id": str(uid or "")},
                                 separators=(",", ":")).encode("utf-8")
            h = self._headers()
            h["User-Agent"] = "Mozilla/5.0 115disk/30.1.0"
            r = self.session.post("https://proapi.115.com/app/1.0/web/1.0/share/downurl",
                                  data={"data": _m115_encode(payload, key)},
                                  headers=h, timeout=20)
            r.encoding = "utf-8"
            d = r.json()
            if isinstance(d, dict) and d.get("state") is True and d.get("data"):
                plain = _m115_decode(d["data"], key).decode("utf-8-sig", "ignore")
                ent = json.loads(plain) if plain else {}
                u = ent.get("url") if isinstance(ent, dict) else ""
                if isinstance(u, dict):
                    u = u.get("url") or ""
                if u:
                    return self._boost(u), ""
                errs.append("现代接口无直链")
            else:
                msg = (d.get("error") or d.get("msg") or "") if isinstance(d, dict) else ""
                errs.append(msg or "现代接口失败")
        except Exception as e:
            errs.append("现代接口异常:%s" % (str(e)[:60]))
        params = {"dl": "1", "user_id": uid or "", "share_code": code,
                  "file_id": fid, "receive_code": pwd}
        d = {}
        try:  # ② 旧接口
            r = self.session.get(self.API + "/share/downurl", params=params,
                                 headers=self._headers("https://115.com/"), timeout=15)
            r.encoding = "utf-8"
            d = r.json()
        except Exception:
            d = {}
        if not isinstance(d, dict) or not d.get("state"):
            try:
                r2 = self.session.post(self.API + "/share/downurl", data=params,
                                       headers=self._headers("https://115.com/"), timeout=15)
                r2.encoding = "utf-8"
                d2 = r2.json()
                if isinstance(d2, dict) and d2.get("state"):
                    d = d2
            except Exception:
                pass
        if isinstance(d, dict) and d.get("state"):
            data = d.get("data") or {}
            u = data.get("file_url_302") or ""
            if not u:
                ent = data.get("url")
                u = ent if isinstance(ent, str) else ((ent or {}).get("url") or "")
            if u:
                return self._boost(u), ""
            errs.append("旧接口无直链")
        else:
            msg = (d.get("error") or d.get("msg") or "") if isinstance(d, dict) else ""
            errs.append(msg or "旧接口失败")
        return "", "；".join([e for e in errs if e][:2]) or "115 返回失败"

# ══ 115 离线下载：磁力 → 加种到 115「云下载」→ 换直链播放 ══════════════════
UA115 = "Mozilla/5.0 115disk/30.1.0"      # 参与 115 直链签名，取链/播放必须同一个
OFFLINE_DIR_NAME = "云下载"                # 115 离线下载的落盘目录
OFFLINE_VIDEO_EXT = (".mkv", ".mp4", ".ts", ".m2ts", ".iso", ".avi", ".rmvb", ".rm",
                     ".mov", ".wmv", ".flv", ".m4v", ".mpg", ".mpeg", ".webm")


def _off_pct(t):
    """115 离线任务的进度归一化成百分数。

    实测同一接口里 percentDone 有两种量纲：0.198（表示 0.198%）和 2308（表示 23.08%），
    所以 >100 的按百分数再除 100，其余原样返回。
    """
    try:
        v = float((t or {}).get("percentDone") or 0)
    except Exception:
        v = 0.0
    if v > 100:
        v /= 100.0
    return v


def _magnet_infohash(mag):
    """magnet → 40 位 hex infohash；base32 形式自动转换。"""
    m = re.search(r"btih:([0-9a-zA-Z]{32,40})", mag or "")
    if not m:
        return ""
    h = m.group(1).lower()
    if len(h) == 32:
        try:
            return base64.b32decode(h.upper()).hex()
        except Exception:
            return ""
    return h


def _gy_magnets(j):
    """观影站的磁力在 downlist.list 里：m 是 40 位 infohash，t 标题、e 做种数。
    返回 magnet:?xt=urn:btih:xxx&dn=标题&sd=做种数（sd 只在脚本内部用）。"""
    out = []
    try:
        lst = ((j or {}).get("downlist") or {}).get("list") or {}
        hs = lst.get("m") or []
        ts = lst.get("t") or []
        es = lst.get("e") or []
        if not isinstance(hs, list):
            return out
        for i, hv in enumerate(hs):
            h = str(hv or "").strip().lower()
            if not re.match(r"^[0-9a-f]{40}$", h):
                continue
            t = str((ts[i] if i < len(ts) else "") or "").strip()
            mg = "magnet:?xt=urn:btih:%s" % h
            if t:
                mg += "&dn=" + quote(t)
            try:
                sd = int(es[i] if i < len(es) else 0)
            except Exception:
                sd = 0
            out.append("%s&sd=%d" % (mg, sd))
    except Exception:
        pass
    return out


class Pan115Offline:
    """115 离线下载：加种 / 查任务 / 「云下载」落盘目录 / 换直链。

    实测要点：
      · 加种   POST https://115.com/web/lixian/?ct=lixian&ac=add_task_url  (url=magnet)
      · 任务   GET  ...&ac=task_lists&page=N   status=2 + display_status=finished
      · 落盘   完成后的文件在网盘「云下载」目录（不是任务里的 pick_code）
      · 直链   POST https://proapi.115.com/app/chrome/downurl（m115 加密）
      · UA     "Mozilla/5.0 115disk/30.1.0" 参与签名，取链和下载必须同一个
    """

    LIXIAN = "https://115.com/web/lixian/"
    _CID_CACHE = {}

    def __init__(self, cookie=""):
        self.cookie = (cookie or "").strip()
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"User-Agent": PC_UA, "Referer": "https://115.com/",
                                     "Cookie": self.cookie})
        m = re.search(r"UID=(\d+)", self.cookie)
        self.uid = m.group(1) if m else ""
        self._SNAP = None

    def enabled(self):
        return bool(self.cookie and self.uid)

    def _get(self, ac, **params):
        q = {"ct": "lixian", "ac": ac}
        q.update(params)
        r = self.session.get(self.LIXIAN, params=q, timeout=20)
        r.encoding = "utf-8"
        return r.json()

    def _post(self, ac, **data):
        r = self.session.post(self.LIXIAN, params={"ct": "lixian", "ac": ac},
                              data=data, timeout=25)
        r.encoding = "utf-8"
        return r.json()

    def quota(self):
        try:
            d = self._get("task_lists", page=1)
            return d.get("quota"), d.get("total")
        except Exception:
            return None, None

    def tasks(self, pages=3):
        out = []
        for pg in range(1, pages + 1):
            try:
                d = self._get("task_lists", page=pg)
            except Exception:
                break
            ts = d.get("tasks") or []
            if not ts:
                break
            out.extend(ts)
        return out

    def find(self, infohash, pages=3):
        h = (infohash or "").lower()
        for t in self.tasks(pages):
            if str(t.get("info_hash") or "").lower() == h:
                return t
        return None

    def add(self, magnet):
        return self._post("add_task_url", url=magnet)

    def del_task(self, infohash):
        try:
            return self._post("task_del", **{"hash[0]": infohash})
        except Exception:
            return {}

    def clean_failed(self, limit=15):
        """清失败任务腾配额（离线槽位按任务数算，满了就加不进新种）。"""
        n = 0
        for t in self.tasks(3):
            if str(t.get("display_status")) == "failed":
                if self.del_task(str(t.get("info_hash") or "")):
                    n += 1
                if n >= limit:
                    break
        return n

    def stale_tasks(self, hours=24, pages=3):
        """加种超过 N 小时、进度一直挂在 0% 的僵尸任务。

        判定：add_time 距今 ≥ hours，percentDone ≤ 0，且不是 finished。
        waiting（还没连上 peer）/ downloading（有 peer 但一个字节没下来）/ failed
        （0% 就失败）都算；只要下过一点就会 percentDone > 0，不会被误杀。
        """
        now = int(time.time())
        out = []
        for t in self.tasks(pages):
            ds = str(t.get("display_status") or "")
            if ds == "finished":
                continue
            try:
                age = now - int(t.get("add_time") or 0)
            except Exception:
                continue
            if age < int(hours) * 3600:
                continue
            try:
                pct = float(t.get("percentDone") or 0)
            except Exception:
                pct = 0.0
            if pct > 0:
                continue
            out.append(t)
        return out

    def clean_stale(self, hours=24, limit=30):
        """删掉 stale_tasks() 选出来的僵尸任务，返回实际删掉的条数。"""
        n = 0
        for t in self.stale_tasks(hours):
            h = str(t.get("info_hash") or "").lower()
            if not h:
                continue
            ok = self.del_task(h)
            try:
                hrs = (int(time.time()) - int(t.get("add_time") or 0)) // 3600
            except Exception:
                hrs = 0
            _pylog("gy-mag stale-del %s age=%dh pct=0 %s %s"
                   % (h[:12], hrs, str(t.get("name"))[:40], "ok" if ok else "fail"))
            if ok:
                n += 1
            if n >= limit:
                break
        return n

    def _dir_cid(self, name, cid="0"):
        ck = (str(cid), str(name))
        if ck in self._CID_CACHE:
            return self._CID_CACHE[ck]
        for _try in range(2):
            try:
                d = self.session.get("https://webapi.115.com/files",
                                     params={"aid": 1, "cid": cid, "o": "user_ptime", "asc": 0,
                                             "offset": 0, "show_dir": 1, "limit": 100},
                                     timeout=20).json()
            except Exception:
                d = {}
            for it in (d.get("data") or []):
                if str(it.get("n")) == name:
                    got = str(it.get("cid") or it.get("fid") or "")
                    if got:
                        self._CID_CACHE[ck] = got
                    return got
            if _try == 0:
                time.sleep(0.8)
        return ""

    def list_dir(self, cid, limit=200):
        try:
            d = self.session.get("https://webapi.115.com/files",
                                 params={"aid": 1, "cid": cid, "o": "user_ptime", "asc": 0,
                                         "offset": 0, "show_dir": 0, "limit": limit},
                                 timeout=20).json()
        except Exception:
            return []
        return d.get("data") or []

    def _subdirs(self, cid, limit=100):
        """云下载下面每个种子一个子目录：返回 [(名字, cid)]"""
        try:
            d = self.session.get("https://webapi.115.com/files",
                                 params={"aid": 1, "cid": cid, "o": "user_ptime", "asc": 0,
                                         "offset": 0, "show_dir": 1, "limit": limit},
                                 timeout=20).json()
        except Exception:
            return []
        return [(str(x.get("n") or ""), str(x.get("cid") or ""))
                for x in (d.get("data") or [])
                if not str(x.get("fid") or "") and str(x.get("cid") or "")]

    def file_url(self, pickcode):
        """proapi 换直链，返回 (url, err)。"""
        if not pickcode:
            return "", "没有 pickcode"
        key = os.urandom(16)
        payload = json.dumps({"pickcode": str(pickcode), "user_id": self.uid},
                             separators=(",", ":")).encode("utf-8")
        try:
            r = self.session.post("https://proapi.115.com/app/chrome/downurl",
                                  data={"data": _m115_encode(payload, key)},
                                  headers={"User-Agent": UA115,
                                           "Referer": "https://115.com/",
                                           "Cookie": self.cookie}, timeout=20)
            r.encoding = "utf-8"
            d = r.json()
            if not (isinstance(d, dict) and d.get("state") and d.get("data")):
                msg = (d.get("error") or d.get("msg") or "") if isinstance(d, dict) else ""
                return "", msg or "proapi 失败"
            ent = json.loads(_m115_decode(d["data"], key).decode("utf-8-sig", "ignore") or "{}")
            for _fid, info in (ent or {}).items():
                u = (info or {}).get("url")
                if isinstance(u, dict):
                    u = u.get("url")
                if u:
                    return u, ""
            return "", "proapi 没有直链"
        except Exception as e:
            return "", "proapi 异常: %s" % str(e)[:80]

    @staticmethod
    def _flatten(s):
        return re.sub(r"[\s._\-\[\]()（）【】]+", "", str(s or "").lower())

    def _pick_from(self, files, name, size_hint=0):
        """在一堆文件里按「大小对得上」或「文件名主体对得上」挑一个。"""
        size_hint = int(size_hint or 0)
        if size_hint:
            exact = [f for f in files if abs(int(f.get("s") or 0) - size_hint) <= 4096]
            if len(exact) == 1:
                return exact[0]
        key = self._flatten(name)
        if not key:
            return None
        best, best_score = None, 0.0
        for f in files:
            fn = self._flatten(f.get("n"))
            if not fn:
                continue
            hit = (key in fn) or (fn in key)
            if not hit:
                head = key[:max(12, int(len(key) * 0.6))]
                hit = bool(head) and (head in fn or fn in head)
            if not hit:
                continue
            score = 1.0
            if size_hint:
                try:
                    fs = int(f.get("s") or 0)
                    if fs and abs(fs - size_hint) <= max(20 << 20, size_hint // 100):
                        score += 2.0
                except Exception:
                    pass
            if score > best_score:
                best, best_score = f, score
        return best

    def _name_close(self, a, b):
        """两个名字是不是同一个片子的写法：整串互相包含，或前 60% 对得上。"""
        x, y = self._flatten(a), self._flatten(b)
        if not x or not y:
            return False
        if x in y or y in x:
            return True
        head = x[:max(12, int(len(x) * 0.6))]
        return bool(head) and (head in y)

    def _snapshot(self):
        """「云下载」目录快照（30 秒缓存）：只给详情页标签用，一次列全。"""
        now = time.time()
        if self._SNAP and now - self._SNAP[0] < 30:
            return self._SNAP[1]
        root = self._dir_cid(OFFLINE_DIR_NAME) or ""
        data = {"root": [], "subs": []}
        if root:
            data["root"] = self.list_dir(root, 200)
            for n, c in self._subdirs(root):
                data["subs"].append((n, self.list_dir(c, 200)))
        self._SNAP = (now, data)
        return data

    def find_cached(self, name, size_hint=0):
        """这条任务的文件现在是不是真在「云下载」里（任务标 finished 也可能文件早被清了）。"""
        try:
            snap = self._snapshot()
        except Exception:
            return False

        def vids(fs):
            return [f for f in (fs or [])
                    if str(f.get("n") or "").lower().endswith(OFFLINE_VIDEO_EXT)]

        try:
            if self._pick_from(vids(snap.get("root")), name, int(size_hint or 0)):
                return True
        except Exception:
            pass
        for dname, fs in (snap.get("subs") or []):
            try:
                if not self._name_close(dname, name):
                    continue
            except Exception:
                continue
            if vids(fs):
                return True
        return False

    def pick_file(self, name, size_hint=0, fresh=False):
        """在「云下载」里挑这条任务落下来的那个视频文件（fresh=True 绕开 30 秒快照）。"""
        root = self._dir_cid(OFFLINE_DIR_NAME)
        if not root:
            return None
        size_hint = int(size_hint or 0)

        def vids(fs):
            return [f for f in (fs or [])
                    if str(f.get("n") or "").lower().endswith(OFFLINE_VIDEO_EXT)]

        if fresh:
            data = {"root": self.list_dir(root, 200), "subs": []}
            for _n, _c in self._subdirs(root):
                data["subs"].append((_n, self.list_dir(_c, 200)))
            self._SNAP = (time.time(), data)
        else:
            data = self._snapshot()

        # ① 云下载根目录里散落的文件
        got = self._pick_from(vids(data.get("root")), name, size_hint)
        if got:
            return got

        # ② 「云下载/种子名/」子目录
        pack_hits = []
        for dname, fs in (data.get("subs") or []):
            sub = vids(fs)
            if not sub:
                continue
            try:
                close = self._name_close(dname, name)
            except Exception:
                close = False
            if close:
                got = self._pick_from(sub, name, size_hint)
                if got:
                    return got
                if len(sub) == 1:
                    return sub[0]
                cand = []
                if size_hint:
                    for f in sub:
                        try:
                            fs2 = int(f.get("s") or 0)
                        except Exception:
                            fs2 = 0
                        if fs2 and abs(fs2 - size_hint) <= max(20 << 20, size_hint // 100):
                            cand.append(f)
                if len(cand) == 1:
                    return cand[0]
                return None
            try:
                tot = sum(int(f.get("s") or 0) for f in sub)
            except Exception:
                tot = 0
            if size_hint and tot and abs(tot - size_hint) <= max(2 << 20, size_hint // 500):
                pack_hits.append(max(sub, key=lambda f: int(f.get("s") or 0)))
        if len(pack_hits) == 1:
            return pack_hits[0]
        return None


# ── 观影|4K 账号：就填在下面两行引号里 ────────────────────────────────────────
# Yaoplayer 这个客户端调 init() 时 extend 恒为空，界面上没有填配置的地方，
# 所以账号直接写这里（填完保存，源重新导入/或直接改源副本即可生效）。
# 也可以不改这里，改为在 %TEMP%\guanying-account.json 写 {"user":"账号","pass":"密码"}。
GY_USER = "dlg800"
GY_PASS = "dlg800829730"


# ── 多站聚合表 ────────────────────────────────────────────────────────────────
# key   ：vod_id 前缀 / 分类 type_id，也是线路标签
# cats  ：该站真实分类 id（顺序即侧栏顺序），来自各站导航，已实测
# cat_url / search_url：{c}=分类 id、{p}=页码、{k}=关键词
# 观影 / 立播 / 片库：本地拿不到可验证的域名入口，先不建站；补到域名后照下面格式加一行即可。
AGG_SITES = [
    {'key': 'erxiao', 'name': '二小', 'type': 'webshare',
     'site': ['https://www.2xiaopan.one', 'https://2xiao.eu.cc', 'https://zhizhen.icu',
              'https://sp.2xiaopan.one', 'https://sp.wexwp.cc', 'https://guangyashe.top',
              'https://www.huanjuanwp.shop'],
     'cats': [('22', '臻彩严选'), ('1', '电影'), ('2', '剧集'), ('3', '动漫'), ('21', '综艺')],
     'cat_url': '/index.php/vod/show/id/{c}/page/{p}.html',
     'search_url': '/index.php/vod/search/page/{p}/wd/{k}.html'},
    {'key': 'wanou', 'name': '玩偶', 'type': 'webshare', 'wogg_ua': True,
     'site': ['http://edgeong.wogg.333232.xyz', 'https://www.wogg.net', 'https://wogg.xxooo.cf',
              'https://woggpan.xxooo.cf'],
     'cats': [('44', '臻彩'), ('1', '电影'), ('2', '电视剧'), ('3', '动漫'), ('6', '短剧'), ('4', '综艺')],
     'cat_url': '/vodshow/{c}--------{p}---.html',
     'search_url': '/vodsearch/-------------.html?wd={k}&page={p}'},
    {'key': 'muou', 'name': '木偶', 'type': 'webshare',
     'site': ['https://123.666291.xyz', 'https://666.666291.xyz'],
     'cats': [('25', '115臻享'), ('1', '电影'), ('2', '电视剧'), ('3', '动漫'),
              ('29', '综艺'), ('30', '原盘')],
     'cat_url': '/index.php/vod/show/id/{c}/page/{p}.html',
     'search_url': '/index.php/vod/search/page/{p}/wd/{k}.html'},
    {'key': 'huban', 'name': '虎斑', 'type': 'webshare',
     'site': ['http://38.76.197.172:16969', 'http://xhban.xyz'],
     'cats': [('6', '臻彩'), ('1', '电影'), ('2', '电视剧'), ('4', '动漫'), ('5', '短剧'), ('3', '综艺')],
     'cat_url': '/index.php/vod/show/id/{c}/page/{p}.html',
     'search_url': '/index.php/vod/search/page/{p}/wd/{k}.html'},
    {'key': 'duoduo', 'name': '多多', 'type': 'webshare',
     'site': ['https://tv.214521.xyz', 'https://tv.yydsys.cc', 'https://tv.yydsys.top'],
     'cats': [('1', '电影'), ('2', '剧集'), ('4', '动漫'), ('5', '短剧'), ('3', '综艺')],
     'cat_url': '/index.php/vod/show/id/{c}/page/{p}.html',
     'search_url': '/index.php/vod/search/page/{p}/wd/{k}.html'},
    {'key': 'jutou', 'name': '剧透', 'type': 'webshare', 'kind': 'star2',
     'site': ['https://1.star2.cn'],
     'cats': [('mv', '电影'), ('ju', '国剧'), ('dm', '动漫'), ('dj', '短剧'),
              ('zy', '综艺'), ('rh', '韩日'), ('ym', '英美'), ('wj', '外剧')]},
    # 观影|4K：站点全站 PoW + 账号墙。现在改为自带账号直连：
    # 在源配置的 extend 里填 {"guanying_user":"账号","guanying_pass":"密码"}，
    # 本脚本自己过 PoW、自己登录、cookie 缓存到 temp，失效自动重登；
    # 列表/详情/panlist 自己抓，播放仍走夸克/UC 免登录通道。
    # 没填账号或登录失败时该分类留空（TV 版不桥接 AinanPlayer）。
    {'key': 'guanying', 'name': '观影', 'type': 'webshare', 'kind': 'gy',
     'site': list(GY_DOMAINS), 'cats': [('mv', '电影'), ('tv', '剧集'), ('ac', '动漫')]},
    # 荟影 hy4k.fun：苹果CMS JSON 接口 + 115 网盘分享（vod_down_url）
    {'key': 'hy4k', 'name': '荟影', 'type': 'api', 'kind': 'hy4k', 'keep_tab': True,
     'site': ['https://www.hy4k.fun'],
     'cats': [('1', '电影'), ('2', '剧集'), ('3', '综艺'), ('4', '动漫'),
              ('24', '脱口秀'), ('30', '演唱会')]},
]

# 聚合排序：前面的站优先占位（同名片优先出高优先站的线路）
AGG_PRIORITY = ['erxiao', 'hy4k', 'wanou', 'duoduo', 'huban', 'muou', 'jutou', 'guanying']

# 聚合页标准分类 → 各站分类名关键词
AGG_STD_CATS = [('movie', '电影'), ('series', '剧'), ('anime', '动漫'), ('variety', '综艺')]

SITE = dict(AGG_SITES[0])


BROWSER_EXES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]
CF_CACHE = os.path.join(tempfile.gettempdir(), "yaoplayer_cf_clearance.json")


class CFBypass:
    """Cloudflare 人机验证站的通行证：借本机 Edge/Chrome 过一次验证，
    把 cf_clearance + 对应 UA 缓存下来给 requests 用，过期自动重新过一次。"""

    def __init__(self):
        self.ua = ""
        self.cookies = {}
        self.ts = 0.0
        self._lock = threading.Lock()
        self._load()

    def _load(self):
        try:
            with open(CF_CACHE, "r", encoding="utf-8") as f:
                d = json.load(f)
            self.ua = d.get("ua") or ""
            self.cookies = d.get("cookies") or {}
            self.ts = float(d.get("ts") or 0)
        except Exception:
            pass

    def _save(self):
        try:
            with open(CF_CACHE, "w", encoding="utf-8") as f:
                json.dump({"ua": self.ua, "cookies": self.cookies, "ts": self.ts}, f)
        except Exception:
            pass

    def fresh(self, ttl=1500):
        return bool(self.cookies.get("cf_clearance")) and (time.time() - self.ts) < ttl

    @staticmethod
    def _exe():
        for p in BROWSER_EXES:
            if os.path.isfile(p):
                return p
        return ""

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    def _read_cookies(self, port, host):
        import websocket
        lst = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=3).json()
        page = None
        for x in lst:
            if x.get("type") == "page" and x.get("webSocketDebuggerUrl"):
                page = x
                break
        if not page:
            return None
        ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=10,
                                         origin=f"http://127.0.0.1:{port}")

        def call(i, m, p=None):
            ws.send(json.dumps({"id": i, "method": m, "params": p or {}}))
            while True:
                r = json.loads(ws.recv())
                if r.get("id") == i:
                    return r

        try:
            ua = (call(1, "Browser.getVersion").get("result") or {}).get("userAgent", "")
            ck = (call(2, "Network.getAllCookies").get("result") or {}).get("cookies") or []
        finally:
            try:
                ws.close()
            except Exception:
                pass
        core = host.split(".")[-2] + "." + host.split(".")[-1] if host.count(".") >= 1 else host
        keep = {}
        for c in ck:
            if host in (c.get("domain") or "") or (c.get("domain") or "").lstrip(".") == host \
                    or core in (c.get("domain") or ""):
                keep[c["name"]] = c["value"]
        return ua, keep

    def harvest(self, url):
        with self._lock:
            if self.fresh(600):
                return True
            if time.time() < getattr(self, "_fail_until", 0):
                return False
            exe = self._exe()
            if not exe:
                return False
            host = (_lsp_urlsplit(url).hostname or "").lower()
            ok = False
            for attempt in range(2):
                port = self._free_port()
                prof = os.path.join(tempfile.gettempdir(), "yao_cf_prof_%d_%d" % (os.getpid(), attempt))
                try:
                    proc = subprocess.Popen(
                        [exe, "--remote-debugging-port=%d" % port, "--remote-allow-origins=*",
                         "--user-data-dir=%s" % prof, "--no-first-run", "--no-default-browser-check",
                         "--start-minimized", url],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                except Exception:
                    continue
                deadline = time.time() + 22
                try:
                    while time.time() < deadline:
                        time.sleep(1.5)
                        try:
                            ua, cookies = self._read_cookies(port, host) or ("", {})
                        except Exception:
                            continue
                        if cookies.get("cf_clearance"):
                            self.ua = ua or self.ua
                            self.cookies.update(cookies)
                            self.ts = time.time()
                            self._save()
                            ok = True
                            break
                finally:
                    try:
                        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                if ok:
                    break
                time.sleep(1)
            if not ok:
                self._fail_until = time.time() + 300
            return ok

    def prepare(self, session, url):
        """给 session 挂上 UA + cf_clearance，必要时现过验证。"""
        if not self.fresh():
            self.harvest(url)
        if not self.cookies.get("cf_clearance"):
            return False
        try:
            session.headers["User-Agent"] = self.ua or session.headers.get("User-Agent", "")
            session.headers["Accept-Language"] = "zh-CN,zh;q=0.9,en;q=0.8"
            session.headers["Accept"] = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                                         "image/avif,image/webp,*/*;q=0.8")
            for k, v in self.cookies.items():
                session.cookies.set(k, v)
            return True
        except Exception:
            return False


CF_BYPASS = CFBypass()


def cf_prepare(site):
    if not site.get("cf"):
        return True
    try:
        _ensure_url(site)
        u = site.get("url") or (site.get("site") or [""])[0]
        return CF_BYPASS.prepare(site["session"], u)
    except Exception:
        return False


def make_session(ua=MOBILE_UA):
    s = requests.Session()
    s.headers.update({"User-Agent": ua})
    if HTTPAdapter is not None and Retry is not None:
        try:
            retry = Retry(total=1, backoff_factor=0.2, status_forcelist=[429, 500, 502, 503])
            adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=32)
            s.mount("https://", adapter)
            s.mount("http://", adapter)
        except Exception:
            pass
    return s


# 观影|4K 的 8 个中文域名见文件头部 GY_DOMAINS（AGG_SITES 要引用，必须先定义）
GY_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) "
         "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1")
GY_CACHE = os.path.join(tempfile.gettempdir(), "yaoplayer_gy_cookie.json")
_GY_CRED = {"user": "", "pass": ""}
_GY_CLIENT = None
_GY_CLIENT_LOCK = threading.Lock()


def _gy_account():
    """账号来源：源码常量 GY_USER/GY_PASS → 同目录或临时目录的 guanying-account.json。"""
    u = (GY_USER or "").strip()
    p = (GY_PASS or "").strip()
    if u and p:
        return u, p
    paths = []
    try:
        paths.append(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "guanying-account.json"))
    except Exception:
        pass
    paths.append(os.path.join(tempfile.gettempdir(), "guanying-account.json"))
    for path in paths:
        try:
            d = json.load(open(path, "r", encoding="utf-8"))
        except Exception:
            continue
        u2 = str(d.get("user") or d.get("username") or "").strip()
        p2 = str(d.get("pass") or d.get("password") or "").strip()
        if u2 and p2:
            return u2, p2
    return u, p


def gy_client():
    global _GY_CLIENT
    with _GY_CLIENT_LOCK:
        if _GY_CLIENT is None:
            _GY_CLIENT = GyClient(_GY_CRED.get("user"), _GY_CRED.get("pass"))
        return _GY_CLIENT


def _gy_obj(html, key):
    """抠页面里的 window._obj.<key> = {...}; —— 按大括号配平取 JSON。"""
    m = re.search(r"_obj\.%s\s*=\s*" % re.escape(key), html or "")
    if not m:
        return None
    s = html[m.end():]
    i = 0
    while i < len(s) and s[i] not in "[{":
        i += 1
    if i >= len(s):
        return None
    depth, in_str, esc = 0, False, False
    for p in range(i, len(s)):
        ch = s[p]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(s[i:p + 1])
                except Exception:
                    return None
    return None


def _gy_flat(v):
    if isinstance(v, (list, tuple)):
        return " ".join([str(x).strip() for x in v if str(x).strip()])
    return str(v or "").strip()


def _gy_list_parse(obj):
    if isinstance(obj, list):
        obj = {"title": obj, "i": [""] * len(obj)}
    if not isinstance(obj, dict):
        return []
    titles = obj.get("title") or obj.get("t") or []
    infos = obj.get("info") or obj.get("g") or []
    ids = obj.get("i") or []
    ty = str(obj.get("ty") or "")
    dirs = obj.get("d") or []
    out = []
    for k in range(min(len(titles), len(ids))):
        name = _gy_flat(titles[k])
        if not name:
            continue
        d = ty or (str(dirs[k]) if k < len(dirs) else "")
        vid = str(ids[k] or "")
        pic = ("https://img.1234cdn.com/img/%s/%s/256.webp" % (d, vid)) if (d and vid) else ""
        rem = _gy_flat(infos[k] if k < len(infos) else "")
        out.append({"vod_id": "%s|%s" % (vid, d), "vod_name": name,
                    "vod_pic": pic, "vod_remarks": rem})
    return out


class GyClient:
    """观影站：先过 PoW，再用账号登录取 cookie（缓存到 temp），之后直接抓站。"""

    def __init__(self, user="", password=""):
        self.user = (user or "").strip()
        self.password = (password or "").strip()
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"User-Agent": GY_UA,
                                     "Accept": "text/html,application/json,*/*"})
        self.lock = threading.RLock()
        self.base = ""
        self.ts = 0.0
        self._ok = False
        self._ok_ts = 0.0
        self.logged = False        # cookie 是不是登录态（不只是 PoW 验证）
        self.last_msg = ""
        self.last_pans_info = []
        self.last_magnets = []
        self._load()

    def _load(self):
        try:
            d = json.load(open(GY_CACHE, "r", encoding="utf-8"))
            self.base = d.get("base") or ""
            self.ts = float(d.get("ts") or 0)
            self.logged = bool(d.get("logged"))
            for k, v in (d.get("cookies") or {}).items():
                self.session.cookies.set(k, v)
        except Exception:
            pass

    def _save(self):
        try:
            json.dump({"base": self.base, "ts": self.ts, "logged": bool(self.logged),
                       "cookies": self.session.cookies.get_dict()},
                      open(GY_CACHE, "w", encoding="utf-8"))
        except Exception:
            pass

    def _pow(self, host):
        r = self.session.get(host + "/", timeout=10)
        if int(r.status_code or 0) >= 400:
            return False
        m = re.search(r"powChallengeId\s*=\s*[\"']([^\"']+)", r.text)
        if not m:
            return True
        cid = m.group(1)
        p = self.session.get(host + "/res/pow",
                             headers={"X-Pow-Id": cid, "Referer": host + "/"}, timeout=10)
        j = json.loads(p.text)
        N = int(j["N"], 16)
        y = int(j["x"], 16)
        # 2048 位、t=200000，纯 Python 约 1.3~3 秒
        for _ in range(int(j.get("t") or 0)):
            y = y * y % N
        q = self.session.post(host + "/res/pow",
                              data={"y": format(y, "x"), "id": cid},
                              headers={"Referer": host + "/",
                                       "X-Requested-With": "XMLHttpRequest"}, timeout=10)
        return int(q.status_code or 0) == 200

    def pick(self, force=False):
        if self.base and not force:
            return self.base
        fail = 0
        for host in GY_DOMAINS:
            try:
                got = False
                for _ in range(2):
                    if self._pow(host):
                        got = True
                        break
                if got:
                    self.base = host
                    self._save()
                    return host
                fail += 1
            except Exception:
                fail += 1
            # 连续 3 个域名都不通（本机现在全是 SSL 阻断，每个耗 5 秒），别再把 8 个跑满
            if fail >= 3:
                break
        self.base = ""
        return ""

    def login(self):
        host = self.pick(force=True) or GY_DOMAINS[4]
        if not (self.user and self.password) or not host:
            return False
        try:
            r = self.session.post(
                host + "/user/login",
                data={"username": self.user, "password": self.password,
                      "cookietime": "10506240", "siteid": "1", "dosubmit": "1", "code": ""},
                headers={"Accept": "application/json, text/javascript, */*; q=0.01",
                         "X-Requested-With": "XMLHttpRequest",
                         "Referer": host + "/user/login"},
                timeout=12)
            j = r.json()
        except Exception:
            return False
        if int(j.get("code") or 0) == 200:
            self.ts = time.time()
            self._ok = True
            self._ok_ts = time.time()
            self.logged = True
            self._save()
            return True
        self.logged = False
        self.last_msg = (j.get("msg") or "")[:120]
        return False

    def get(self, path, referer=""):
        host = self.pick()
        if not host:
            return ""
        last = ""
        for _ in range(2):
            try:
                r = self.session.get(host + path,
                                     headers={"Referer": referer or (host + "/")}, timeout=12)
            except Exception:
                return ""
            txt = r.text if int(r.status_code or 0) < 400 else ""
            if not txt:
                return ""
            head = txt.lstrip()[:1]
            # ① 新版 PoW 过期：/res/* 直接回 {"code":419,"msg":"浏览器验证已过期"}
            if '"code":419' in txt or "浏览器验证已过期" in txt:
                try:
                    self._pow(host)
                except Exception:
                    pass
                continue
            # ② 新版挑战壳页（1023B，标题“浏览器安全验证”，带 window.powChallengeId）
            if "powChallengeId" in txt or "浏览器安全验证" in txt:
                try:
                    self._pow(host)
                except Exception:
                    pass
                continue
            # ③ 旧版 PoW 壳页（~969B，既不是 JSON 也没有 _obj）→ 重算一次再要
            if head not in ("{", "[") and "_obj." not in txt:
                last = txt
                try:
                    self._pow(host)
                except Exception:
                    pass
                continue
            return txt
        return last

    def ensure(self):
        with self.lock:
            # 熔断：上次已经证明整站连不通（8 个域名全 SSL 失败），5 分钟内别再白跑 50 秒
            if time.time() < (getattr(self, "_bad_until", 0.0) or 0.0):
                return False
            if self._ok and time.time() - self._ok_ts < 600:
                return True
            # 只有 PoW 验证 cookie、没登录态、又没凭证：别再空转，交给引擎桥
            if not self.logged and not (self.user and self.password):
                self._bad_until = time.time() + 300.0
                return False
            if not self.pick():
                self._bad_until = time.time() + 300.0
                return False
            probe = self.get("/res/mv?page=1") if self.logged else ""
            # 登录后这里是 2.7KB 的纯 JSON（{"page":..,"inlist":..}），
            # 未登录只有 735B 的「未登录，访问受限」，按长度判更稳
            if probe and "未登录" not in probe and len(probe) > 900:
                self._ok = True
                self._ok_ts = time.time()
                return True
            if not self.login():
                self._bad_until = time.time() + 300.0
                return False
            probe = self.get("/res/mv?page=1")
            ok = bool(probe) and "未登录" not in probe and len(probe) > 900
            self._ok = ok
            self._ok_ts = time.time() if ok else 0
            if not ok:
                self._bad_until = time.time() + 300.0
            return ok

    # ── 抓站接口 ─────────────────────────────────────────
    def category(self, cat, pg):
        q = ("genre=&year=&region=&lang=&sort=&quality=&status=&res=&play=1&page=%d"
             % int(pg or 1))
        html = self.get("/res/%s?%s" % (cat, q))
        # 登录后这里的响应是纯 JSON（{"page":{...},"inlist":{...}}），不再包 _obj
        try:
            j = json.loads(html)
        except Exception:
            j = None
        if isinstance(j, dict):
            return _gy_list_parse(j.get("inlist") or j.get("l"))
        return _gy_list_parse(_gy_obj(html, "inlist") or _gy_obj(html, "l"))

    def search(self, key, pg):
        from urllib.parse import quote as _q
        path = "/search?q=%s&type=0&mode=1&page=%d" % (_q(key), int(pg or 1))
        obj = _gy_obj(self.get(path), "search")
        return _gy_list_parse((obj or {}).get("l") if isinstance(obj, dict) else obj)

    def detail(self, real_id):
        """返回 (title, pic, content, pans)。real_id 形如 «ID|dir»。"""
        if "|" in real_id:
            pid, cat = real_id.split("|", 1)
        else:
            pid, cat = real_id, "mv"
        self.last_pans_info = []
        host = self.pick()
        ref = "%s/res/%s?page=1" % (host, cat)
        page = self.get("/%s/%s" % (cat, pid), referer=ref)
        meta = _gy_obj(page, "d") or {}
        down = self.get("/res/downurl/%s/%s" % (cat, pid),
                        referer="%s/%s/%s" % (host, cat, pid))
        try:
            j = json.loads(down)
        except Exception:
            j = _gy_obj(down, "downurl") or {}
        pl = (j or {}).get("panlist") or {}
        urls, tnames = [], []
        if isinstance(pl, dict):
            urls = [str(u) for u in (pl.get("url") or [])]
            tnames = [str(x) for x in (pl.get("tname") or []) if str(x)]
        elif isinstance(pl, list):
            for x in pl:
                if isinstance(x, dict):
                    urls.append(str(x.get("url") or ""))
                    t = str(x.get("tname") or "")
                    if t:
                        tnames.append(t)
        pans = _extract_pans("\n".join(urls))
        self.last_pans_info = tnames
        # 磁力：downlist.list.m 是 40 位 infohash，t/e 是标题/做种数
        self.last_magnets = _gy_magnets(j)
        title = _gy_flat(meta.get("title")) or ""
        pic = ("https://img.1234cdn.com/img/%s/%s/256.webp" % (cat, pid)) if pid else ""
        content = _gy_flat(meta.get("summary") or meta.get("introduce"))
        return title, pic, content, pans


# ── 观影|4K：借本机 AinanPlayer 引擎 ────────────────────────────────
# 该站公网侧全站登录墙 + PoW，cookie 由作者服务器（wex）下发，本机拿不到；
# 但 AinanPlayer 自带的 node spider 引擎（/spider/guanying/3）里已带可用 cookie
# 与夸克账号，列表/详情/播放都能直出，播放是 127.0.0.1 的 quark 转发。
# 这里只做"引擎桥"：探到端口就转发，探不到该站自动隐藏。
AINAN_QUICK_PORTS = (2333, 3100, 3506, 3542, 3975, 3976)
AINAN_SCAN_RANGES = ((3000, 3300), (3400, 3700), (3900, 4300), (5000, 5400))
_ainan_cache = {"base": "", "ts": 0.0}
_ainan_lock = threading.Lock()


def _ainan_port_open(port):
    try:
        s = socket.socket()
        s.settimeout(0.05)
        rc = s.connect_ex(("127.0.0.1", int(port)))
        s.close()
        return rc == 0
    except Exception:
        return False


def _ainan_open_ports():
    cand = list(AINAN_QUICK_PORTS)
    for a, b in AINAN_SCAN_RANGES:
        cand += [p for p in range(a, b) if p not in cand]

    def chk(p):
        return p if _ainan_port_open(p) else 0

    opens = []
    try:
        with ThreadPoolExecutor(max_workers=64) as ex:
            for p in ex.map(chk, cand):
                if p:
                    opens.append(p)
    except Exception:
        pass
    opens.sort(key=lambda p: (p not in AINAN_QUICK_PORTS, p))
    return opens


def _ainan_probe(port):
    for pre in ("", "/engine/erxiao", "/engine/douer"):
        base = "http://127.0.0.1:%d%s/spider/guanying/3" % (port, pre)
        try:
            s = requests.Session()
            s.trust_env = False
            r = s.post(base + "/init", json={}, timeout=2)
            if int(r.status_code or 0) == 200 and '"siteUrl"' in (r.text or ""):
                return base
        except Exception:
            continue
    return ""


def _ainan_base(force=False):
    if not force and _ainan_cache["base"] and time.time() - _ainan_cache["ts"] < 60:
        return _ainan_cache["base"]
    if not _ainan_lock.acquire(timeout=8):
        return _ainan_cache["base"]
    try:
        if not force and _ainan_cache["base"] and time.time() - _ainan_cache["ts"] < 60:
            return _ainan_cache["base"]
        _ainan_cache["ts"] = time.time()
        _ainan_cache["base"] = ""
        ports = _ainan_open_ports()
        for p in ports[:12]:
            base = _ainan_probe(p)
            if base:
                _ainan_cache["base"] = base
                return base
        return ""
    finally:
        _ainan_lock.release()


def _ainan_call(path, body=None, timeout=30):
    for attempt in (0, 1):
        base = _ainan_base(force=(attempt == 1))
        if not base:
            return None
        try:
            s = requests.Session()
            s.trust_env = False
            r = s.post(base + path, json=(body or {}), timeout=timeout)
            if int(r.status_code or 0) == 200:
                return r.json()
        except Exception:
            pass
    return None


def _ainan_vod(it, s):
    tag = "文件夹" if (it.get("vod_tag") or "") == "folder" else ""
    # vod_id 保持引擎原样（gy:base64），"站key@" 前缀统一由 Spider._tag 加
    return {"vod_id": str(it.get("vod_id") or ""),
            "vod_name": it.get("vod_name") or "",
            "vod_pic": it.get("vod_pic") or "",
            "vod_remarks": (it.get("vod_remarks") or tag)}


def _ainan_category(s, cat, pg):
    r = _ainan_call("/category",
                    {"id": str(cat), "page": int(pg or 1), "filter": True, "filters": {}},
                    timeout=25)
    return [_ainan_vod(it, s) for it in ((r or {}).get("list") or []) if it.get("vod_id")]


def _ainan_search(s, key, pg):
    r = _ainan_call("/search", {"wd": key, "page": int(pg or 1)}, timeout=25)
    return [_ainan_vod(it, s) for it in ((r or {}).get("list") or []) if it.get("vod_id")]


def _ainan_detail(real_id, max_depth=4):
    """观影详情是三级展开：影片 → 盘分组 → 分享 → 剧集。
    一直往里点到出现 vod_play_url 为止。"""
    lid = real_id
    item = None
    for _ in range(max_depth):
        r = _ainan_call("/detail", {"id": lid}, timeout=70)
        lst = (r or {}).get("list") or []
        if not lst:
            return None
        item = lst[0]
        if item.get("vod_play_url"):
            return item
        nid = item.get("vod_id") or ""
        if not nid or nid == lid:
            return item
        lid = nid
    return item


def _ainan_pack(play_url):
    """每集原样是「名字$base64」，给 play_id 加 A~ 前缀，playerContent 里好分流。"""
    groups = []
    for grp in (play_url or "").split("$$$"):
        eps = []
        for ent in grp.split("#"):
            if not ent:
                continue
            name, sep, pid = ent.rpartition("$")
            eps.append((name + "$A~" + pid) if sep and pid else ent)
        groups.append("#".join(eps))
    return "$$$".join(groups)


def _gy_bridge_id(real_id):
    """「ID|dir」→ 引擎认识的 gy:base64({mode,vodId,catId})。"""
    import base64 as _b64
    if "|" in real_id:
        pid, cat = real_id.split("|", 1)
    else:
        pid, cat = real_id, "mv"
    obj = {"mode": "movie", "vodId": pid, "catId": cat}
    return "gy:" + _b64.b64encode(
        json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()).decode()


def _ensure_url(site):
    if site.get("kind") == "hy4k":
        site["url"] = (site.get("site") or [""])[0]
        site["_url_ok"] = True
        site["_dead"] = False
        return
    if site.get("type") == "ainan":
        # 观影站不在公网上抓，全部请求走本机 AinanPlayer 引擎，这里不做域名探测
        site["url"] = site.get("url") or "ainan://local"
        site["_url_ok"] = True
        site["_dead"] = False
        return
    if site.get("_url_ok"):
        return
    if time.time() < (site.get("_dead_until") or 0):
        return
    ok = False
    for u in site.get("site") or []:
        u = (u or "").rstrip("/")
        if not u:
            continue
        try:
            r = site["session"].head(u, timeout=1.5, allow_redirects=True)
            code = int(getattr(r, "status_code", 0) or 0)
            if code >= 400 and code in (403, 405, 501):
                # 有的站禁 HEAD，用 GET 再确认一次，避免把活站判死
                g = site["session"].get(u, timeout=2.5, allow_redirects=True,
                                        headers={"Range": "bytes=0-1023"})
                code = int(getattr(g, "status_code", 0) or 0)
            if site.get("cf") and code in (403, 503):
                # Cloudflare 人机验证站：403 不代表站死了
                code = 200
            if code >= 400:
                continue
            site["url"] = u
            ok = True
            break
        except Exception:
            continue
    if ok:
        site["_url_ok"] = True
        site["_dead"] = False
        return
    site["_dead"] = True
    site["_dead_until"] = time.time() + 300


def http_get(session, url, timeout=8, headers=None, binary=False):
    r = session.get(url, timeout=timeout, headers=headers or {})
    if int(getattr(r, "status_code", 200) or 0) >= 400:
        return b"" if binary else ""
    r.encoding = 'utf-8'
    return r.content if binary else r.text


def _abs(base, href):
    if not href:
        return ""
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("/"):
        return base + href
    if href.startswith("http"):
        return href
    return base + "/" + href


def _wogg_pic(u, base):
    """玩偶站封面是 /db.php?url=<豆瓣原图> 的代理；db.php 在 edgeong/wogg 都被 403。
    直接把参数里的豆瓣原图拿出来，用本地代理带豆瓣 Referer 转发（豆瓣裸连 418/418 超时）。"""
    u = (u or "").replace("&amp;", "&").strip()
    if not u:
        return ""
    if u.startswith("/db.php") or "db.php?url=" in u:
        q = _lsp_urlsplit(u).query
        real = ""
        for kv in q.split("&"):
            if kv.startswith("url="):
                real = unquote(kv[4:])
                break
        if real.startswith("http"):
            try:
                p = LocalStreamProxy.instance()
                sid = p.register(real, {"Referer": "https://movie.douban.com/",
                                        "User-Agent": GUEST_UA}, 0)
                if sid:
                    return p.base_url() + "/s/" + sid
            except Exception:
                pass
            return real
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http"):
        return u
    if u.startswith("/"):
        return base + u
    return base + "/" + u


PLAY2DETAIL_RE = re.compile(r"/(?:index\.php/)?vod/play/id/(\d+)[^\"']*")


def _to_detail_url(url):
    m = PLAY2DETAIL_RE.search(url or "")
    if not m:
        return url
    base = url.split("/index.php")[0].split("/vod/")[0]
    return f"{base}/index.php/vod/detail/id/{m.group(1)}.html"


def _extract_pans(text):
    found = {}
    for name, rx in PAN_RES:
        for m in rx.finditer(text or ""):
            u = m.group(0).rstrip("\\\"'.,;)")
            if u not in found.setdefault(name, []):
                found[name].append(u)
    return found


class QuarkDrive:
    PC_API = "https://drive-pc.quark.cn/1/clouddrive"
    RICH_PREVIEW_URL = "https://drive.quark.cn/1/clouddrive/share/sharepage/rich_text/preview"
    VIDEO_ATTEMPTS = [
        ("https://drive.quark.cn/1/clouddrive", "h5", "https://vt.quark.cn"),
        ("https://drive.quark.cn/1/clouddrive", "pc", "https://pan.quark.cn"),
        ("https://drive-h.quark.cn/1/clouddrive", "h5", "https://pan.quark.cn"),
    ]
    SHARE_RE = re.compile(r"https?://pan\.quark\.cn/s/([0-9a-zA-Z]+)")
    # 实测（本机 SVIP 账号、扫码登录 cookie，2026-12-20 复核）：
    #   pr=pc    → 31001 "pc web guest only allows single image"，恒拒，别试了
    #   pr=ucpro → 200 + dl-pc-zb-*.drive.quark.cn，可用
    # 三个条件必须同时满足，缺一个就退回 23018/412：
    #   ① UA 用 QUARK_CLIENT_UA（quark-cloud-drive/3.14.2 …pckk_other_ch，yao 作者那套）
    #   ② 请求里不能带 Referer / Origin（客户端本来就不发，带上就被判成 web 分享下载）
    #   ③ CDN 拉流要带同一枚 UA + Cookie，也不能带 Referer
    CLIENT_UA = QUARK_CLIENT_UA
    DL_PR = "ucpro"

    def __init__(self, cookie=""):
        self.cookie = cookie
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": PC_UA if cookie else GUEST_UA,
            "Referer": "https://pan.quark.cn/",
            "Accept": "application/json, text/plain, */*",
        })
        self._stoken_cache = {}

    @staticmethod
    def _parse_share(share_url, passcode=""):
        s = (share_url or "").strip()
        m = QuarkDrive.SHARE_RE.search(s)
        if not m:
            return "", ""
        pwd_id = m.group(1)
        url_pwd = ""
        if "pwd=" in s:
            url_pwd = s.split("pwd=", 1)[1].split("&", 1)[0].split("#", 1)[0]
        return pwd_id, (passcode or url_pwd or "")

    def _headers(self):
        h = {
            "Referer": "https://pan.quark.cn/",
            "User-Agent": PC_UA if self.cookie else GUEST_UA,
            "Accept": "application/json, text/plain, */*",
        }
        if self.cookie:
            h["Cookie"] = self.cookie
        return h

    def _cdn_clean_headers(self):
        """CDN 取流头：只给浏览器 UA + identity，绝不带 Cookie/Referer/Origin。

        夸克预览链（dl-c-*）对「干净头」才放行全线速；一旦夹带登录态或
        客户端标识，就会被 CDN 判成非预期调用，回 412 或压到几百 KB/s。
        实测对照：带 Cookie/Origin 只能跑约 500K，干净头可跑满带宽。
        """
        return {"User-Agent": GUEST_UA, "Accept": "*/*", "Accept-Encoding": "identity"}

    def cookie_header(self):
        parts = []
        ck = getattr(self.session, "cookies", None)
        try:
            if isinstance(ck, dict):
                parts += ["%s=%s" % (k, v) for k, v in ck.items()]
            else:
                for c in ck:
                    parts.append("%s=%s" % (c.name, c.value))
        except Exception:
            pass
        if self.cookie:
            parts.append(self.cookie)
        return "; ".join(parts)

    def _post_json(self, url, body, headers=None, timeout=20):
        hdrs = {"User-Agent": PC_UA if self.cookie else GUEST_UA,
                "Content-Type": "application/json; charset=utf-8"}
        if headers:
            hdrs.update(headers)
        resp = self.session.post(url, json=body, headers=hdrs, timeout=timeout)
        resp.encoding = "utf-8"
        return resp.text

    def share_token(self, pwd_id, passcode=""):
        url = f"{self.PC_API}/share/sharepage/token?__t={int(time.time() * 1000)}"
        body = {"pwd_id": pwd_id, "passcode": passcode or ""}
        try:
            text = self._post_json(url, body, self._headers())
            data = json.loads(text)
        except Exception:
            return {}, ""
        if data.get("code") != 0:
            return data, ""
        stoken = (data.get("data") or {}).get("stoken", "")
        if stoken:
            self._stoken_cache[pwd_id] = stoken
        return data, stoken

    def _get_stoken(self, pwd_id, passcode=""):
        if pwd_id in self._stoken_cache:
            return self._stoken_cache[pwd_id]
        _, stoken = self.share_token(pwd_id, passcode)
        return stoken

    def list_videos(self, share_url, passcode="", limit=0):
        pwd_id, pc = self._parse_share(share_url, passcode)
        if not pwd_id:
            return []
        try:
            stoken = self._get_stoken(pwd_id, pc)
        except Exception:
            return []
        if not stoken:
            return []
        out = []
        self._walk(pwd_id, stoken, "0", out, depth=0, limit=limit, pdir_token="")
        return out

    def _walk(self, pwd_id, stoken, pdir_fid, out, depth, limit=0, pdir_token=""):
        if depth > 12 or (limit and len(out) >= limit):
            return
        page = 1
        while True:
            params = {
                "pr": "ucpro", "fr": "pc",
                "pwd_id": pwd_id, "stoken": stoken,
                "pdir_fid": pdir_fid, "force": 0,
                "_fetch_banner": 0, "_fetch_share": 0, "_fetch_total": 1,
                "_sort": "file_type:asc,file_name:asc",
                "share_fid_token": pdir_token,
                "_page": page, "_size": 50,
            }
            try:
                r = self.session.get(f"{self.PC_API}/share/sharepage/detail",
                                     params=params, headers=self._headers(), timeout=15)
                r.encoding = "utf-8"
                data = r.json()
            except Exception:
                break
            if data.get("code") != 0:
                break
            items = (data.get("data") or {}).get("list") or []
            if not items:
                break
            for it in items:
                is_dir = bool(it.get("dir")) or it.get("file_type") == 0
                if is_dir:
                    self._walk(pwd_id, stoken, it.get("fid", "0"), out, depth + 1,
                               limit, pdir_token=it.get("share_fid_token", "") or "")
                else:
                    fname = it.get("file_name", "未命名")
                    is_video = (it.get("category") in (1, 2)
                                or fname.lower().endswith(VIDEO_EXT))
                    if (it.get("file") or it.get("file_type") == 1) and is_video:
                        out.append({"fid": it.get("fid", ""),
                                    "file_name": fname,
                                    "size": it.get("size", 0) or 0,
                                    "share_fid_token": it.get("share_fid_token", "") or "",
                                    "pwd_id": pwd_id, "stoken": stoken})
                if limit and len(out) >= limit:
                    return
            meta = data.get("metadata") or {}
            size = meta.get("_size", 50)
            count = meta.get("_count", len(items))
            total = meta.get("_total", len(items))
            if count < size or page * size >= total:
                break
            page += 1

    @staticmethod
    def _iter_video_urls(data):
        if isinstance(data, dict):
            for v in data.values():
                yield from QuarkDrive._iter_video_urls(v)
        elif isinstance(data, list):
            for v in data:
                yield from QuarkDrive._iter_video_urls(v)
        elif isinstance(data, str) and data.startswith("http"):
            yield data

    def _rich_preview(self, pwd_id, stoken, fid, fid_token):
        headers = {
            "User-Agent": GUEST_UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://vt.quark.cn/",
            "Origin": "https://vt.quark.cn",
            "x-clouddrive-st": "null",
        }
        params = {
            "fid": fid, "fid_token": fid_token,
            "fr": "h5", "pr": "ucpro",
            "pwd_id": pwd_id, "stoken": stoken,
        }
        try:
            r = _anon_get(self.RICH_PREVIEW_URL, params=params,
                          headers=headers, timeout=15)
            if "text/html" in r.headers.get("Content-Type", "").lower():
                return ""
            d = r.json()
            if d.get("code") != 0:
                return ""
            return (d.get("data") or {}).get("download_url") or ""
        except Exception:
            return ""

    def _video_preview(self, pwd_id, stoken, fid, fid_token):
        fallback_m3u8 = ""
        for base, fr, site in self.VIDEO_ATTEMPTS:
            headers = {
                "User-Agent": GUEST_UA,
                "Accept": "application/json, text/plain, */*",
                "Referer": site + "/",
                "Origin": site,
                "x-clouddrive-st": "null",
            }
            params = {
                "fid": fid, "fid_token": fid_token,
                "fr": fr, "pr": "ucpro",
                "pwd_id": pwd_id, "stoken": stoken,
                "resolution": "low,normal,high,super,2k,4k",
                "supports": "fmp4,m3u8,dolby_vision",
            }
            try:
                r = _anon_get(base + "/share/sharepage/video/preview",
                              params=params, headers=headers, timeout=15)
                if "text/html" in r.headers.get("Content-Type", "").lower():
                    continue
                d = r.json()
                if d.get("code") != 0:
                    continue
                data = d.get("data") or {}
                for v in self._iter_video_urls(data):
                    if "drive.quark.cn" in v or "dl-c-" in v:
                        if ".m3u8" not in v.lower():
                            return v
                        if not fallback_m3u8:
                            fallback_m3u8 = v
            except Exception:
                continue
        return fallback_m3u8

    def _warm_session(self, pwd_id, stoken):
        names = set()
        ck = getattr(self.session, "cookies", None)
        try:
            if isinstance(ck, dict):
                names = set(ck.keys())
            else:
                names = {c.name for c in ck}
        except Exception:
            pass
        if "__pugs" in names:
            return
        try:
            self._walk(pwd_id, stoken, "0", [], depth=0, limit=1)
        except Exception:
            pass

    def _file_download(self, pwd_id, stoken, fid, fid_token):
        self._warm_session(pwd_id, stoken)
        body = {"fids": [fid], "fids_token": [fid_token], "pwd_id": pwd_id, "stoken": stoken}
        url = f"{self.PC_API}/file/download?pr={self.DL_PR}&fr=pc"
        hdrs = self._client_headers()
        try:
            # 不能走 self.session：会话头里带着 Referer，一带上就被判成 web 分享下载（23018）
            r = requests.post(url, json=body, headers=hdrs, timeout=20)
            r.encoding = "utf-8"
            data = json.loads(r.text)
        except Exception:
            return {}
        self._last_dl_code = data.get("code")
        arr = data.get("data") or []
        if not arr:
            return {}
        it = arr[0]
        dl = it.get("download_url", "") or ""
        if not dl:
            return {}
        # CDN 只认「客户端 UA + Cookie」，且不能带 Referer（带了直接 412）
        h = {"User-Agent": self.CLIENT_UA, "Accept-Encoding": "identity"}
        ck = self.cookie_header()
        if ck:
            h["Cookie"] = ck
        return {"url": dl, "size": int(it.get("size") or 0),
                "name": it.get("file_name", ""), "headers": h}

    def _client_headers(self):
        """客户端取链头：客户端 UA + Cookie，故意不带 Referer/Origin。"""
        h = {"User-Agent": self.CLIENT_UA,
             "Accept": "application/json, text/plain, */*",
             "Content-Type": "application/json; charset=utf-8"}
        if self.cookie:
            h["Cookie"] = self.cookie
        return h

    def download_info(self, pwd_id, fid, fid_token):
        """取链（登录版）：先用账号换 dl-pc-* 客户端链，拿不到再退回匿名预览链。

        账号态：file/download 先 pr=ucpro（实测唯一能出 dl-pc 的参数），再 pr=pc 兜底；
        命中 dl-pc-* 就返回，播放器侧带着客户端 UA/Cookie 拉流，单连接 8~9MB/s、
        多连接可上 20MB/s 量级。
        未登录、或接口回 31001/23018 时，自动回落到 rich_text/preview → dl-c-*，
        继续用多连接代理拼带宽，功能不退。
        """
        try:
            stoken = self._get_stoken(pwd_id) or ""
        except Exception:
            stoken = ""
        if not stoken:
            return {}
        if self.cookie and (time.time() - _DLPC_DEAD.get(pwd_id, 0)) > 1800:
            old_pr = self.DL_PR
            for pr in ("ucpro", "pc"):
                self.DL_PR = pr
                self._last_dl_code = None
                try:
                    info = self._file_download(pwd_id, stoken, fid, fid_token)
                except Exception:
                    info = {}
                finally:
                    self.DL_PR = old_pr
                if info.get("url"):
                    u = info["url"]
                    hh = info.get("headers") or self._cdn_clean_headers()
                    if "dl-pc" not in u:
                        _pylog("quark link ok pr=%s other size=%d"
                               % (pr, int(info.get("size") or 0)))
                        return info
                    if self.stream_alive(u, timeout=6, headers=hh):
                        _pylog("quark dl-pc ok pr=%s size=%d" % (pr, int(info.get("size") or 0)))
                        return info
                    _DLPC_DEAD[pwd_id] = time.time()
                    _pylog("quark dl-pc 412 not-alive pr=%s -> preview" % pr)
                _pylog("quark dl-pc pr=%s code=%s" % (pr, self._last_dl_code))
            _pylog("quark dl-pc fail (no cookie-client link), fallback to preview")
        dl = self._rich_preview(pwd_id, stoken, fid, fid_token)
        if not dl:
            dl = self._video_preview(pwd_id, stoken, fid, fid_token)
        if not dl:
            return {}
        return {"url": dl, "size": 0, "name": "", "headers": self._cdn_clean_headers()}

    def download_url_anon(self, pwd_id, fid, fid_token):
        return self.download_info(pwd_id, fid, fid_token).get("url", "") or ""

    def play_anonymous(self, pwd_id, fid, fid_token):
        info = self.download_info(pwd_id, fid, fid_token)
        dl = info.get("url", "") or ""
        if not dl:
            return {"parse": 0, "url": "", "header": self._headers()}
        return {"parse": 0, "url": dl, "header": info.get("headers") or self._cdn_clean_headers()}

    def stream_alive(self, dl, timeout=6, headers=None):
        if not dl:
            return False
        h = dict(headers or self._cdn_clean_headers())
        h["Range"] = "bytes=0-0"
        try:
            try:
                r = requests.get(dl, headers=h, stream=True, timeout=timeout)
            except TypeError:
                r = requests.get(dl, headers=h, timeout=timeout)
            ok = r.status_code in (200, 206)
            try:
                r.close()
            except Exception:
                pass
            return ok
        except Exception:
            return False


_LSP_TL = threading.local()


UC_SHARE_RE = re.compile(r"https?://drive\.uc\.cn/s/([0-9a-zA-Z]+)(?:\?pwd=(\w+))?")


class UCDrive:
    """UC 网盘的免登录通道：只靠分享 stoken + 文件 token 换直链，不需要 Cookie。"""
    PC_API = "https://pc-api.uc.cn/1/clouddrive"

    def __init__(self):
        self._stoken_cache = {}

    def _headers(self):
        return {"User-Agent": PC_UA, "Accept-Encoding": "identity", "Referer": "https://drive.uc.cn"}

    def _post(self, url, body):
        h = dict(self._headers())
        h["Content-Type"] = "application/json; charset=utf-8"
        r = requests.post(url, json=body, headers=h, timeout=20)
        r.encoding = "utf-8"
        return r.json()

    def share_token(self, pwd_id, passcode=""):
        url = "%s/share/sharepage/token?__t=%d" % (self.PC_API, int(time.time() * 1000))
        data = self._post(url, {"pwd_id": pwd_id, "passcode": passcode or ""})
        st = (data.get("data") or {}).get("stoken", "")
        if st:
            self._stoken_cache[pwd_id] = st
        return st

    def _stoken(self, pwd_id, passcode=""):
        st = self._stoken_cache.get(pwd_id)
        if st:
            return st
        try:
            return self.share_token(pwd_id, passcode)
        except Exception:
            return ""

    def list_videos(self, share_url, passcode="", limit=0):
        mm = UC_SHARE_RE.search(share_url or "")
        if not mm:
            return []
        pwd_id, url_pwd = mm.group(1), mm.group(2)
        st = self._stoken(pwd_id, passcode or url_pwd or "")
        if not st:
            return []
        out = []
        self._walk(pwd_id, st, "0", out, 0, limit)
        return out

    def _walk(self, pwd_id, stoken, pdir_fid, out, depth, limit=0):
        if depth > 12 or (limit and len(out) >= limit):
            return
        page = 1
        while True:
            url = ("%s/share/sharepage/detail?pr=UCBrowser&fr=pc&pwd_id=%s&stoken=%s"
                   "&pdir_fid=%s&force=0&_page=%d&_size=50&_sort=file_type:asc,file_name:asc"
                   % (self.PC_API, pwd_id, quote(stoken), pdir_fid, page))
            try:
                r = requests.get(url, headers=self._headers(), timeout=10)
                r.encoding = "utf-8"
                data = r.json()
            except Exception:
                break
            items = (data.get("data") or {}).get("list") or []
            if not items:
                break
            for it in items:
                if it.get("dir"):
                    self._walk(pwd_id, stoken, it.get("fid", "0"), out, depth + 1, limit)
                elif it.get("file") and ((it.get("file_name") or "").lower().endswith(VIDEO_EXT)
                                         or it.get("category") in (1, 2)):
                    out.append({"fid": it.get("fid", ""),
                                "file_name": it.get("file_name", "未命名"),
                                "size": it.get("size", 0),
                                "share_fid_token": it.get("share_fid_token", ""),
                                "pwd_id": pwd_id, "stoken": stoken})
                if limit and len(out) >= limit:
                    return
            if len(items) < 50:
                break
            page += 1

    def play_anonymous(self, pwd_id, fid, fid_token):
        try:
            st = self._stoken(pwd_id) or ""
        except Exception:
            st = ""
        body = {"fids": [fid], "fids_token": [fid_token], "pwd_id": pwd_id,
                "stoken": st, "speedup_session": ""}
        url = "%s/file/download?pr=UCBrowser&fr=wechat" % self.PC_API
        try:
            data = self._post(url, body)
        except Exception:
            return {"parse": 0, "url": "", "header": {}}
        arr = data.get("data") or []
        dl = (arr[0].get("download_url", "") if arr else "") or ""
        if not dl:
            return {"parse": 0, "url": "", "header": {}}
        # CDN 回调鉴权认 Referer = 直链 + 反斜杠
        return {"parse": 0, "url": dl,
                "header": {"User-Agent": PC_UA, "Accept-Encoding": "identity",
                           "Referer": dl + "\\"}}

    def download_url_anon(self, pwd_id, fid, fid_token):
        return self.play_anonymous(pwd_id, fid, fid_token).get("url") or ""


class RequestsStreamProxy:
    """基于 requests 的极简本地流代理：把 https 直链变成 http://127.0.0.1 供播放器读取。

    存在的理由：播放器升级后内核 https 校验失效（无根证书，报 0A000086），
    而源里原有的 LocalStreamProxy 用裸 socket 拼 HTTP，对夸克/UC 的 CDN 响应
    会返回 0 字节（列表头一位都读不到，播放器报 corrupted STCO / error reading header）。
    requests 走的是成熟实现，Range 透传和分段流式都稳定。
    """

    _inst = None

    @classmethod
    def instance(cls):
        if cls._inst is None:
            cls._inst = cls()
        return cls._inst

    def __init__(self):
        self._srv = None
        self._port = 0
        self._items = {}
        self._lock = threading.Lock()
        self._seq = 0

    def _ensure_server(self):
        if self._srv is not None:
            return True
        try:
            import http.server as _hs
            import socketserver as _ss
            outer = self

            class _Handler(_hs.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                timeout = 30

                def log_message(self, *a):
                    pass

                def do_HEAD(self):
                    outer._serve(self, head=True)

                def do_GET(self):
                    outer._serve(self)

            class _Server(_ss.ThreadingMixIn, _hs.HTTPServer):
                daemon_threads = True
                allow_reuse_address = True

                def handle_error(self, request, client_address):
                    pass

            self._srv = _Server(("127.0.0.1", 0), _Handler)
            self._port = self._srv.server_address[1]
            threading.Thread(target=self._srv.serve_forever,
                             kwargs={"poll_interval": 0.3}, daemon=True).start()
            return True
        except Exception:
            self._srv = None
            return False

    def base_url(self):
        return "http://127.0.0.1:%d" % self._port

    def register(self, url, headers=None, size=0, refresh=None):
        if not url or not self._ensure_server():
            return ""
        with self._lock:
            self._seq += 1
            sid = "%08x" % ((self._seq * 2654435761) & 0xFFFFFFFF)
            self._items[sid] = {"url": url, "headers": dict(headers or {})}
            if len(self._items) > 96:
                for k in list(self._items.keys())[:48]:
                    self._items.pop(k, None)
        return sid

    def mark_iso(self, sid):
        return None

    CHUNK = 2 << 20
    PARALLEL = 4

    def _serve(self, h, head=False):
        """对外一个连续 206；对内按 2MB 有界 Range、4 路并发预取。

        夸克 CDN 对「开放式 Range（bytes=N-）」按 0.1MB/s 限速，对有界
        Range 单连接约 1.2MB/s，但允许多连接并发（实测 4 路聚合 ≈4MB/s），
        所以既不能透传 bytes=N-，也不能只开一条上游连接。
        """
        try:
            path = (h.path or "/").split("?", 1)[0]
            sid = path.rsplit("/", 1)[-1]
            if sid.endswith(".iso"):
                sid = sid[:-4]
            it = self._items.get(sid)
            if not it:
                h.send_error(404)
                return
            hv = dict(it["headers"])
            rng = h.headers.get("Range") or ""
            start, end = 0, None
            m = re.match(r"bytes=(\d+)-(\d*)", rng)
            if m:
                start = int(m.group(1))
                if m.group(2):
                    end = int(m.group(2))
            probe = dict(hv)
            probe["Range"] = "bytes=%d-%d" % (start, start + self.CHUNK - 1)
            r = requests.get(it["url"], headers=probe, stream=True, timeout=(10, 60))
            if os.environ.get("PSPROXY_LOG"):
                try:
                    with open(os.environ["PSPROXY_LOG"], "a", encoding="utf-8") as _lf:
                        _lf.write("%s sid=%s range=%s -> %s type=%s\n"
                                  % (time.strftime("%H:%M:%S"), sid, rng, r.status_code,
                                     r.headers.get("Content-Type")))
                except Exception:
                    pass
            if r.status_code not in (200, 206):
                h.send_response(r.status_code)
                h.send_header("Connection", "close")
                h.end_headers()
                r.close()
                return
            cr = r.headers.get("Content-Range") or ""
            mm = re.search(r"/\s*(\d+)\s*$", cr)
            total = int(mm.group(1)) if mm else None
            if total is None and r.headers.get("Content-Length"):
                total = start + int(r.headers["Content-Length"])
            last = total - 1 if total is not None else start + self.CHUNK - 1
            if end is not None:
                last = min(end, last)
            body_len = last - start + 1
            ctype = r.headers.get("Content-Type") or "application/octet-stream"
            r.close()

            h.send_response(206)
            h.send_header("Content-Type", ctype)
            h.send_header("Content-Range", "bytes %d-%d/%s"
                          % (start, last, total if total is not None else "*"))
            h.send_header("Content-Length", str(body_len))
            h.send_header("Accept-Ranges", "bytes")
            h.send_header("Connection", "close")
            h.end_headers()
            if head:
                return

            C = self.CHUNK
            segs = (body_len + C - 1) // C

            def fetch(idx):
                a = start + idx * C
                b = min(last, a + C - 1)
                hh = dict(hv)
                hh["Range"] = "bytes=%d-%d" % (a, b)
                rr = requests.get(it["url"], headers=hh, stream=True,
                                  timeout=(10, 60))
                if rr.status_code not in (200, 206):
                    rr.close()
                    raise RuntimeError("http %s" % rr.status_code)
                buf = b""
                for c in rr.iter_content(512 << 10):
                    buf += c
                rr.close()
                return buf

            ex = ThreadPoolExecutor(max_workers=self.PARALLEL)
            fut = {}

            def ensure(i):
                if 0 <= i < segs and i not in fut:
                    fut[i] = ex.submit(fetch, i)

            for i in range(self.PARALLEL):
                ensure(i)
            try:
                for idx in range(segs):
                    ensure(idx + self.PARALLEL)
                    try:
                        payload = fut[idx].result()
                    except Exception:
                        break
                    h.wfile.write(payload)
            finally:
                ex.shutdown(wait=False)
        except Exception:
            try:
                h.send_error(502)
            except Exception:
                pass


class LocalStreamProxy:
    _inst = None
    _tls_ctx = None
    _tls_lock = threading.Lock()

    @classmethod
    def instance(cls):
        if cls._inst is None:
            cls._inst = cls()
        return cls._inst

    def __init__(self):
        self._srv = None
        self._port = 0
        self._items = {}
        self._seq = 0
        self._lock = threading.Lock()
        self.thread = 128
        self.block = 256 << 10
        self.grid = 256 << 10          # 固定网格：缓存/预取都以网格为单位，随机读才能真正命中
        self.prefetch_bytes = 12 << 20  # 在途预取上限（48 网格），历史实测最稳的一档
        self.preload = 12 << 20
        # 电视盒子内存紧：单流缓存 24MB 在同时挂 3~4 条流时会把 RAM 吃掉，Android 上收到 16MB
        self.cache_max = (24 if sys.platform.startswith("win") else 16) << 20
        self._pool = ThreadPoolExecutor(max_workers=192)
        self._warm_pool = ThreadPoolExecutor(max_workers=16)

    def _ensure_server(self):
        if self._srv is not None:
            return True
        try:
            import http.server as _hs
            import socketserver as _ss
            outer = self

            class _Handler(_hs.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                timeout = 30

                def log_message(self, *a):
                    pass

                def do_HEAD(self):
                    self.do_GET()

                def do_GET(self):
                    outer._handle(self)

            class _Server(_ss.ThreadingMixIn, _hs.HTTPServer):
                daemon_threads = True
                allow_reuse_address = True

                def handle_error(self, request, client_address):
                    pass

            self._srv = _Server(("127.0.0.1", 0), _Handler)
            self._port = self._srv.server_address[1]
            threading.Thread(target=self._srv.serve_forever,
                             kwargs={"poll_interval": 0.3}, daemon=True).start()
            return True
        except Exception:
            self._srv = None
            return False

    def base_url(self):
        return "http://127.0.0.1:%d" % self._port

    def register(self, url, headers=None, size=0, refresh=None):
        if not url or not self._ensure_server():
            return ""
        it = {"url": url, "headers": dict(headers or {}), "size": int(size or 0),
              "refresh": refresh, "cache": {}, "corder": [], "csize": 0, "busy": {}}
        with self._lock:
            self._seq += 1
            sid = "%08x" % ((self._seq * 2654435761) & 0xFFFFFFFF)
            self._items[sid] = it
            if len(self._items) > 96:
                for k in list(self._items.keys())[:48]:
                    self._items.pop(k, None)
        self._start_warm(it)
        return sid

    def mark_iso(self, sid):
        """标记光盘镜像：播放器内核要求镜像大小按 2048 扇区对齐，否则报
        “Remote Blu-ray image has no stable block-aligned size.”"""
        with self._lock:
            it = self._items.get(sid)
            if it:
                it["iso"] = True
                # 115 对蓝光镜像实测能吃 2 条 range（第 3 条必 403），
                # bd 扫描盘结构是纯延迟瓶颈，2 条并发把扫描时间砍一半。
                if "115disk" in str((it.get("headers") or {}).get("User-Agent") or "") and int(it.get("conn") or 0) < 2:
                    it["conn"] = 2

    @staticmethod
    def _tls():
        if LocalStreamProxy._tls_ctx is None:
            with LocalStreamProxy._tls_lock:
                if LocalStreamProxy._tls_ctx is None:
                    try:
                        LocalStreamProxy._tls_ctx = _lsp_ssl._create_unverified_context()
                    except Exception:
                        ctx = _lsp_ssl.create_default_context()
                        ctx.check_hostname = False
                        ctx.verify_mode = _lsp_ssl.CERT_NONE
                        LocalStreamProxy._tls_ctx = ctx
        return LocalStreamProxy._tls_ctx

    @staticmethod
    def _split(url):
        u = _lsp_urlsplit(url)
        scheme = (u.scheme or "https").lower()
        host = u.hostname or ""
        port = u.port or (443 if scheme == "https" else 80)
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        return scheme, host, port, path

    def _conn(self, url):
        scheme, host, port, _p = self._split(url)
        key = (scheme, host, port)
        c = getattr(_LSP_TL, "c", None)
        if c is not None and getattr(_LSP_TL, "k", None) == key:
            return c
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
        if scheme == "https":
            c = _lsp_http.HTTPSConnection(host, port, timeout=30, context=self._tls())
        else:
            c = _lsp_http.HTTPConnection(host, port, timeout=30)
        _LSP_TL.c = c
        _LSP_TL.k = key
        return c

    @staticmethod
    def _drop():
        c = getattr(_LSP_TL, "c", None)
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
        _LSP_TL.c = None
        _LSP_TL.k = None

    def _maybe_refresh(self, it, force=False):
        if not it.get("refresh"):
            return False
        lock = it.setdefault("_rlock", threading.Lock())
        with lock:
            now = time.time()
            last = it.get("_refreshed_at", 0)
            if not force and now - last < float(it.get("rcd") or 15):
                return bool(it.get("url"))
            # force 也不能被并发 403 打成一秒换十次链：1.5s 内只换一次
            if force and last and now - last < 1.5:
                return bool(it.get("url"))
            it["_refreshed_at"] = time.time()
            try:
                url, headers = it["refresh"]() or ("", {})
                if url:
                    it["url"] = url
                    it["headers"] = dict(headers or {})
                    return True
            except Exception:
                pass
            return False

    # ===== 请求池：每线程一个 requests.Session（连接复用）=====
    def _sess(self):
        s = getattr(_LSP_TL, "sess", None)
        if s is None:
            s = requests.Session()
            try:
                from requests.adapters import HTTPAdapter as _HA
                ad = _HA(pool_connections=4, pool_maxsize=8, max_retries=0)
                s.mount("https://", ad)
                s.mount("http://", ad)
            except Exception:
                pass
            _LSP_TL.sess = s
        return s

    def _stat_pull(self, n):
        """上游取数滚动速率（只统计，不影响任何逻辑）。"""
        st = getattr(self, "_st", None)
        if st is None:
            st = {"b": 0, "t": time.time(), "lb": 0, "lt": time.time()}
            self._st = st
        st["b"] += int(n)
        now = time.time()
        if now - st["lt"] >= 2.0:
            _pylog("pull total=%.0fMB now=%.2fMB/s" % (
                st["b"] / 1048576.0, (st["b"] - st["lb"]) / 1048576.0 / (now - st["lt"])))
            st["lb"], st["lt"] = st["b"], now

    def _fetch_block_pool(self, it, start, end, sh, want):
        url = it.get("url") or ""
        if not url:
            return b""
        h = dict(it.get("headers") or {})
        h["Range"] = "bytes=%d-%d" % (start + sh, end + sh)
        h["Accept-Encoding"] = "identity"
        h.setdefault("User-Agent", "Mozilla/5.0")
        for attempt in range(3):
            try:
                r = self._sess().get(url, headers=h, stream=True, timeout=20)
                if r.status_code not in (200, 206):
                    try:
                        r.close()
                    except Exception:
                        pass
                    if attempt < 2 and self._maybe_refresh(it):
                        url = it.get("url") or ""
                        continue
                    return b""
                buf, got = [], 0
                for c in r.iter_content(65536):
                    buf.append(c)
                    got += len(c)
                    if got >= want:
                        break
                try:
                    r.close()
                except Exception:
                    pass
                if got >= want:
                    self._stat_pull(got)
                    return b"".join(buf)[:want]
            except Exception:
                try:
                    self._sess().close()
                except Exception:
                    pass
                _LSP_TL.sess = None
                if attempt < 2:
                    continue
        return b""

    def _fetch_block(self, it, start, end):
        sh = int(it.get("shift") or 0)
        want = end - start + 1
        if want <= 0:
            return b""
        if it.get("freechunk") and not it.get("iso"):
            return self._fetch_block_pool(it, start, end, int(it.get("shift") or 0), want)
        lim = int(it.get("conn") or 0)
        sem = None
        # 夸克/UC 走多连接：并发由 _pump 预取窗口控制，不再压全局信号量
        if it.get("multiconn"):
            lim = 0
        # 蓝光镜像：115 实测能同时吃 2 条 range（第 3 条必 403），
        # bd 扫描纯延迟瓶颈，2 条并发等于把扫描时间砍一半
        elif it.get("iso") and "115disk" in str((it.get("headers") or {}).get("User-Agent") or "") and int(it.get("iso_conn") or 0) > lim:
            lim = max(1, int(it["iso_conn"]))
        if lim > 0:
            sem = it.get("_sem")
            if sem is None:
                sem = it["_sem"] = threading.BoundedSemaphore(max(1, lim))
        if sem is not None:
            sem.acquire()
        try:
            _d = self._fetch_block_raw(it, start, end, sh, want)
            self._stat_pull(len(_d))
            return _d
        finally:
            if sem is not None:
                try:
                    sem.release()
                except Exception:
                    pass

    def _url_sem(self, it, url):
        """同一条上游链接的并发闸门。

        115 的 pmt 直链并发 2 个请求就整链 403（"115 pmt 3-2"），所以单链 1 路；
        夸克/UC 自由分块模式放开到 256。passthru 和分块取块共用同一把锁，
        否则两路叠加照样触发 115 的并发封禁。
        """
        if it.get("freechunk"):
            _perm = 256
        elif it.get("multiconn"):
            _perm = 16
        elif it.get("iso") and "115disk" in str((it.get("headers") or {}).get("User-Agent") or ""):
            _perm = 2
        else:
            _perm = 1
        sems = it.setdefault("_usem", {})
        s = sems.get(url)
        if s is None:
            s = sems[url] = threading.Semaphore(_perm)
        return s

    def _fetch_block_raw(self, it, start, end, sh, want):
        # 上游刚判 403 时先整体停手：115 的封禁是 IP 级的，继续打只会越封越久
        bu = it.get("_ban_until") or 0
        if bu > time.time():
            time.sleep(min(2.5, bu - time.time()))
        for attempt in range(4 if it.get("iso") else 10):
            urls = [x for x in (it.get("urls") or []) if x]
            u0 = it.get("url") or ""
            if u0 and u0 not in urls:
                urls.insert(0, u0)
            if not urls:
                return b""
            # 每条链最多 1 个在途请求（同 pmt 并发 2 个就整链 403），并发靠多条链堆
            # 夸克/UC（multiconn）没有 pmt 限制，单链放开到 16 路
            url, sem = "", None
            for cand in urls:
                s = self._url_sem(it, cand)
                if s.acquire(False):
                    url, sem = cand, s
                    break
            if sem is None:
                url = urls[0]
                sem = self._url_sem(it, url)
                if not sem.acquire(timeout=25):
                    continue
            try:
                h = dict(it.get("headers") or {})
                h["Range"] = "bytes=%d-%d" % (start + sh, end + sh)
                h["Accept-Encoding"] = "identity"
                h.setdefault("User-Agent", "Mozilla/5.0")
                _scheme, _host, _port, path = self._split(url)
                c = self._conn(url)
                c.request("GET", path, headers=h)
                r = c.getresponse()
                if r.status not in (200, 206):
                    body = b""
                    try:
                        body = r.read(160) or b""
                    except Exception:
                        pass
                    self._drop()
                    _pylog("upstream %s %d-%d try%d ua=%s %s | %s"
                           % (r.status, start, end, attempt,
                              (h.get("User-Agent") or "")[:28],
                              (url or "")[-40:],
                              body[:120].decode("utf-8", "replace").replace("\n", " ")))
                    # 115 CDN 会间歇性回 403（"115 pmt x-y" 限速/限并发），
                    # 等一小会儿再重试，比直接丢块强得多。
                    time.sleep(min(3.0, 0.5 * (attempt + 1)))
                    it["_ban_until"] = time.time() + min(3.0, 0.6 * (attempt + 1))
                    if attempt >= 1:
                        # 连吃 403/416 就换链：115 换一条直链后通常立刻恢复
                        self._maybe_refresh(it, force=True)
                    continue
                buf, got = [], 0
                while got < want:
                    d = r.read(min(131072, want - got))
                    if not d:
                        break
                    buf.append(d)
                    got += len(d)
                if got >= want:
                    # 115 的直链会越用越慢（单链跑到 200~300MB 后掉到 3MB/s），
                    # 攒够一定流量就换一条新链，速度立刻回到 20MB/s 以上。
                    it["_got"] = it.get("_got", 0) + got
                    if it["_got"] >= int(it.get("rot") or (1024 << 20)):
                        it["_got"] = 0
                        self._maybe_refresh(it, force=True)
                    return b"".join(buf)[:want]
                self._drop()
                time.sleep(0.1)
            except Exception:
                self._drop()
                time.sleep(0.1)
                if attempt >= 2:
                    self._maybe_refresh(it)
            finally:
                try:
                    sem.release()
                except Exception:
                    pass
        return b""

    def _total_size(self, it):
        if it.get("size"):
            return it["size"]
        lock = it.setdefault("_slock", threading.Lock())
        with lock:
            if it.get("size"):
                return it["size"]
            sh = int(it.get("shift") or 0)
            url = it.get("url") or ""
            try:
                h = dict(it.get("headers") or {})
                h["Range"] = "bytes=%d-%d" % (sh, sh)
                h["Accept-Encoding"] = "identity"
                h.setdefault("User-Agent", "Mozilla/5.0")
                _scheme, _host, _port, path = self._split(url)
                c = self._conn(url)
                c.request("GET", path, headers=h)
                r = c.getresponse()
                m = re.search(r"/(\d+)\s*$", r.getheader("Content-Range") or "")
                if m:
                    it["size"] = int(m.group(1))
                ct = r.getheader("Content-Type")
                # 上游常见 application/octet-stream，别覆盖掉嗅探出的真实类型
                if ct and (not it.get("ctype") or str(it.get("ctype")).endswith("octet-stream")):
                    it["ctype"] = ct
                try:
                    r.read(4096)
                except Exception:
                    pass
                self._drop()
            except Exception:
                self._drop()
        return it.get("size") or 0

    @staticmethod
    def _parse_range(hdr, total):
        start, end = 0, (total - 1 if total else 0)
        if hdr:
            m = re.search(r"bytes=(\d*)-(\d*)", hdr)
            if m:
                s, e = m.group(1), m.group(2)
                if s == "" and e:
                    n = int(e)
                    start = max(0, total - n)
                    end = total - 1
                else:
                    start = int(s or 0)
                    end = int(e) if e else (total - 1 if total else start)
        if total and end >= total:
            end = total - 1
        if end < start:
            end = start
        return start, end

    def _sniff(self, it):
        lock = it.setdefault("_slock", threading.Lock())
        with lock:
            if "_sniffed" in it:
                return
            it["_sniffed"] = True
            head = b""
            try:
                head = self._fetch_range(it, 0, 511) or b""
            except Exception:
                pass
            it["shift"], it["ctype"] = self._sniff_head(head, it.get("url") or "")

    @staticmethod
    def _sniff_head(head, url):
        shift, ctype = 0, ""
        if head:
            i = head.find(b"\x1a\x45\xdf\xa3", 0, 48)
            j = head.find(b"ftyp", 0, 48)
            if j >= 4 and not (8 <= int.from_bytes(head[j - 4:j], "big") <= 64):
                j = -1
            if i >= 0 and (j < 4 or i <= j - 4):
                shift, ctype = i, "video/x-matroska"
            elif j >= 4:
                shift = j - 4
                ctype = "video/quicktime" if head[j + 4:j + 6] == b"qt" else "video/mp4"
            elif head[:3] == b"FLV":
                ctype = "video/x-flv"
            elif len(head) >= 377 and head[0] == 0x47 and head[188] == 0x47 and head[376] == 0x47:
                ctype = "video/mp2t"
            elif head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
                ctype = "audio/mpeg"
        if not ctype:
            ctype = LocalStreamProxy._ext_mime(url)
        return shift, ctype

    @staticmethod
    def _ext_mime(url):
        ext = os.path.splitext((url or "").split("?")[0].lower())[1]
        return {".mp4": "video/mp4", ".mkv": "video/x-matroska", ".flv": "video/x-flv",
                ".ts": "video/mp2t", ".m3u8": "application/vnd.apple.mpegurl",
                ".avi": "video/x-msvideo", ".mov": "video/quicktime"}.get(ext, "video/mp4")

    def _fetch_range(self, it, start, end):
        return self._fetch_block(it, start, end)

    def _chunk(self, off, it=None):
        if it is not None and it.get("bs"):
            return max(65536, int(it["bs"]))
        return max(65536, int(self.grid or (256 << 10)))

    def _grid_bounds(self, gi, total, grid=None):
        g = int(grid or self.grid)
        return gi * g, min((gi + 1) * g - 1, total - 1)

    def _cache_put(self, it, gi, d):
        cache = it.get("cache")
        if cache is None or gi in cache:
            return
        cache[gi] = d
        try:
            it["dbytes"] = int(it.get("dbytes") or 0) + len(d)
            now = time.time()
            t0 = it.get("dt0") or now
            if now - t0 >= 3:
                sp = (it["dbytes"] - int(it.get("dmark") or 0)) / max(0.001, now - t0)
                _pylog("rate %.2fMB/s total=%.0fMB conn=%s grid=%dK passthru=%s"
                       % (sp / (1 << 20), it["dbytes"] / (1 << 20),
                          it.get("conn"), int(it.get("grid") or 0) >> 10,
                          bool(it.get("passthru"))))
                it["dmark"] = it["dbytes"]
                it["dt0"] = now
        except Exception:
            pass
        it["csize"] = it.get("csize", 0) + len(d)
        order = it.setdefault("corder", [])
        order.append(gi)
        cap = max(4 << 20, int(it.get("cmax") or self.cache_max or (24 << 20)))
        while it["csize"] > cap and order:
            k = order.pop(0)
            old = cache.pop(k, None)
            if old is not None:
                it["csize"] -= len(old)

    def _queue_grid(self, it, gi, total, pool=None):
        """按 256KB 固定网格取块：缓存 key 是网格号，bd 的 2KB 随机读才能命中；
        busy 里同一网格只跑一个请求，在途窗口由 _pump 控制。"""
        cache = it.get("cache", {})
        if gi in cache:
            return None
        busy = it.setdefault("busy", {})
        cur = busy.get(gi)
        if cur is not None and cur[0] == total:
            return cur[1]
        s, e = self._grid_bounds(gi, total, it.get("grid"))
        f = (pool or self._pool).submit(self._fetch_block, it, s, e)
        busy[gi] = (total, f)

        def _done(ff, gi=gi, s=s, e=e):
            try:
                d = ff.result()
            except Exception:
                d = b""
            if d and len(d) == e - s + 1:
                self._cache_put(it, gi, d)
            cur2 = busy.get(gi)
            if cur2 is not None and cur2[1] is ff:
                busy.pop(gi, None)

        f.add_done_callback(_done)
        return f

    # 老名字保留，避免别处调用炸掉
    def _queue_block(self, it, p, b, pool=None):
        total = self._total_size(it)
        g = max(65536, int(it.get("grid") or self.grid))
        return self._queue_grid(it, p // g, total, pool=pool)

    def _start_warm(self, it):
        if it.get("warm") or self.preload <= 0:
            return
        # 夸克/UC 多连接流：预热会和首帧抢同一批 CDN 连接，直接把首块拖死，
        # 并发交给 _pump 的 16 路滑窗自己填，这里不做预取。
        if it.get("multiconn"):
            it["warm"] = True
            return
        # 115 直链（UA 里带 115disk）对并发秒封：预热同时打十几个 Range 请求，
        # 之后整条链固定回 {"message":"115 pmt 3-2"}，所以 115 一律不预热。
        if "115disk" in str((it.get("headers") or {}).get("User-Agent") or ""):
            it["warm"] = True
            return
        it["warm"] = True

        def run():
            try:
                self._sniff(it)
                total = self._total_size(it) - int(it.get("shift") or 0)
                if total <= 0:
                    return
                top = min(total, self.preload)
                gi = 0
                while gi * self.grid < top:
                    if it.get("multiconn"):
                        return
                    self._queue_grid(it, gi, total, pool=self._warm_pool)
                    gi += 1
            except Exception:
                pass

        try:
            threading.Thread(target=run, daemon=True).start()
        except Exception:
            pass

    def _passthru(self, it, handler, start, end):
        """单请求贯通：把整段 Range 直接甩给上游，边收边写。

        115 单连接下分块网格是"每块一次 RTT"（350ms），大段顺序读走这条只剩一次往返。
        两条硬约束（2026-12-20 按日志修）：
          · 115 pmt 链并发 2 个请求整链 403 —— 这里必须和分块取块共用同一把单链锁，
            否则 mpv 一边播一边 seek 就会两路叠加，日志里那些 "115 pmt 3-2" 就是它；
          · 吃到 403 / 断流就换链，并从断点续传，不要拿 0 填充冒充数据（会花屏）。
        """
        if "115disk" in str((it.get("headers") or {}).get("User-Agent") or ""):
            # 115 全量走窗口版（与 rev10 行为完全一致，115 一字未改）；夸克/UC 回到 16:39 原实现
            return self._passthru_win(it, handler, start, end)
        sh = int(it.get("shift") or 0)
        want = end - start + 1
        if want <= 0 or not (it.get("url") or ""):
            return False
        sent = 0
        wfile = handler.wfile
        _t0 = time.time()
        for attempt in range(3):
            url = it.get("url") or ""
            if not url:
                return False
            sem = self._url_sem(it, url)
            if not sem.acquire(timeout=25):
                return False
            try:
                h = dict(it.get("headers") or {})
                h["Range"] = "bytes=%d-%d" % (start + sent + sh, end + sh)
                h["Accept-Encoding"] = "identity"
                h.setdefault("User-Agent", "Mozilla/5.0")
                _s, _hh, _p, path = self._split(url)
                c = self._conn(url)
                c.request("GET", path, headers=h)
                r = c.getresponse()
                if r.status not in (200, 206):
                    body = b""
                    try:
                        body = r.read(160) or b""
                    except Exception:
                        pass
                    self._drop()
                    _pylog("passthru %s %d-%d try%d | %s"
                           % (r.status, start + sent, end, attempt,
                              body[:100].decode("utf-8", "replace").replace("\n", " ")))
                    if int(r.status) in (401, 403, 410, 412, 416) and attempt < 2:
                        # 换一条新直链；顺带把整链的取块暂停一下，别把新链也打封
                        it["_ban_until"] = time.time() + (0.6 if attempt == 0 else 1.5)
                        self._maybe_refresh(it, force=True)
                        time.sleep(0.3 + 0.4 * attempt)
                        continue
                    return False
                while sent < want:
                    d = r.read(min(262144, want - sent))
                    if not d:
                        break
                    wfile.write(d)
                    wfile.flush()
                    sent += len(d)
                if sent >= want:
                    break
                # 断流：换链后从断点续传
                _pylog("passthru short %d-%d sent=%d/%d try%d"
                       % (start, end, sent, want, attempt))
                if attempt < 2:
                    self._maybe_refresh(it, force=True)
                    time.sleep(0.2)
            except Exception:
                self._drop()
                if attempt < 2:
                    self._maybe_refresh(it, force=True)
                    time.sleep(0.2)
            finally:
                try:
                    sem.release()
                except Exception:
                    pass
        if sent < want:
            # 实在补不回来才用 0 垫，保证播放器不卡在 EOF（会有花屏，但比断流强）
            try:
                wfile.write(bytes(want - sent))
                wfile.flush()
            except Exception:
                pass
        _dt = max(0.001, time.time() - _t0)
        _pylog("passthru %d-%d need=%d got=%d %.1fs %.2fMB/s"
               % (start, end, want, sent, _dt, sent / _dt / 1048576.0))
        return True

    def _passthru_win(self, it, handler, start, end):
        """双通道贯通：对外一个 Range，对内 128MB 有界窗口，两条通道并行预取。

        2026-12-20 按日志定下的硬约束（每条都有实测数字）：
          · **绝不能把播放器的开放式 Range（bytes=N-）原样转上游**：115 对开放式
            Range 把单连接压到 40KB/s（日志 passthru 0-65121789951 need=65GB
            got=262K 0.04MB/s —— ISO 就是这么卡死的）。上游一律发有界窗口。
          · 窗口太小反而更慢（115 每请求有启动爬坡）：32MB→11MB/s、128MB→24MB/s、
            256MB→25.9MB/s，所以窗口取 128MB。
          · 单连接天花板 ~25MB/s：实测 2 路 128MB 并发 49.5MB/s，第 3 路直接 403，
            所以同时最多 2 条通道（每链 sem(2)，播放器再开请求只会排队）。
          · 第 0 窗边拉边写保证起播快，之后"两窗并行预取 + 顺序写出"。
        """
        sh = int(it.get("shift") or 0)
        want = end - start + 1
        if want <= 0 or not (it.get("url") or ""):
            return False
        iso = bool(it.get("iso"))
        # ISO（bd://）是「小随机读 + 顺序读」混合，预取 128MB 会在每次 seek 白拉一大段，
        # 所以 ISO 只单通道、窗口收到 64MB；普通正片双通道 128MB。
        W = int(it.get("ptW") or ((64 if iso else 128) << 20))
        # 新请求上来就顶掉上一轮的预取窗口。mpv seek / 断流重连后，上一轮的后台线程
        # 还在闷头拉 128MB：既白占 2 个 sem 名额（新请求退化成单链 ~23MB/s，日志里
        # passthru 0-68GB 只有 12MB/s 就是它），又继续压着 115 pmt 并发。
        # 只有位置明显跳变（>32MB）才换代，顺序推进的请求互不打断。
        _prev = it.get("_ptstart")
        it["_ptstart"] = start
        if _prev is None or abs(start - _prev) > (32 << 20):
            gen = int(it.get("_ptgen") or 0) + 1
            it["_ptgen"] = gen
        else:
            gen = int(it.get("_ptgen") or 0) or 1
        # 首窗只灌 16MB 就开写：起播/拖动不用等 128MB 满窗。
        W0 = min(W, 16 << 20)
        wfile = handler.wfile
        _t0 = time.time()
        sem = it.get("_ptsem")
        if sem is None:
            sem = it["_ptsem"] = threading.Semaphore(2)

        def _open_up(s0, e0):
            h = dict(it.get("headers") or {})
            h["Range"] = "bytes=%d-%d" % (s0 + sh, e0 + sh)
            h["Accept-Encoding"] = "identity"
            h.setdefault("User-Agent", "Mozilla/5.0")
            _s, _hh, _p, path = self._split(it.get("url") or "")
            c = self._conn(it.get("url") or "")
            c.request("GET", path, headers=h)
            return c.getresponse()

        def _call(s0, e0):
            """拿一条上游；没有许可或状态不对返回 None。"""
            if not sem.acquire(timeout=25):
                return None
            try:
                r = _open_up(s0, e0)
            except Exception:
                sem.release()
                self._drop()
                return None
            if r.status not in (200, 206):
                body = b""
                try:
                    body = r.read(160) or b""
                except Exception:
                    pass
                try:
                    r.close()
                except Exception:
                    pass
                sem.release()
                self._drop()
                _pylog("passthru %s %d-%d | %s"
                       % (r.status, s0, e0,
                          body[:100].decode("utf-8", "replace").replace("\n", " ")))
                if int(r.status) in (401, 403, 410, 412, 416):
                    it["_ban_until"] = time.time() + 1.2
                    self._maybe_refresh(it, force=True)
                return None
            return r

        def _close(r):
            try:
                r.close()
            except Exception:
                pass
            try:
                sem.release()
            except Exception:
                pass

        def _seg(k):
            if k == 0:
                return start, min(end, start + W0 - 1)
            s0 = start + W0 + (k - 1) * W
            return s0, min(end, s0 + W - 1)

        nseg = 1 + max(0, (want - W0 + W - 1) // W)
        slots = {}

        def _fetch_to(k, slot):
            if it.get("_ptgen") != gen:
                slot["done"] = True
                return
            s0, e0 = _seg(k)
            buf = bytearray()
            r = _call(s0, e0)
            if r is not None:
                try:
                    while True:
                        if it.get("_ptgen") != gen:
                            break
                        d = r.read(1 << 20)
                        if not d:
                            break
                        buf += d
                    if it.get("_ptgen") == gen and len(buf) == (e0 - s0 + 1):
                        slot["buf"] = buf
                except Exception:
                    pass
                finally:
                    _close(r)
            slot["done"] = True

        def _start(k):
            if k >= nseg or k in slots or it.get("_ptgen") != gen:
                return
            slot = {"buf": None, "done": False, "th": None}
            slots[k] = slot
            t = threading.Thread(target=_fetch_to, args=(k, slot), daemon=True)
            slot["th"] = t
            t.start()

        sent = 0
        bad = 0
        if iso:
            k = 0
            while k < nseg and sent < want and bad <= 3 and it.get("_ptgen") == gen:
                s0, e0 = _seg(k)
                r = _call(s0, e0)
                if r is None:
                    bad += 1
                    time.sleep(0.3 * bad)
                    continue
                got = 0
                broken = False
                try:
                    pos = s0
                    while pos <= e0:
                        d = r.read(min(1 << 20, e0 - pos + 1))
                        if not d:
                            break
                        wfile.write(d)
                        wfile.flush()
                        pos += len(d)
                        got += len(d)
                except Exception:
                    self._drop()
                    broken = True
                _close(r)
                sent += got
                if broken:
                    return True
                if got < (e0 - s0 + 1):
                    bad += 1
                    continue
                k += 1
            if sent < want and it.get("_ptgen") == gen:
                try:
                    wfile.write(bytes(want - sent))
                    wfile.flush()
                except Exception:
                    pass
            _dt0 = max(0.001, time.time() - _t0)
            _pylog("passthru iso %d-%d need=%d got=%d %.1fs %.2fMB/s"
                   % (start, end, want, sent, _dt0, sent / _dt0 / 1048576.0))
            return True
        k = 0
        # 第 0 窗边拉边写（起播快），同时只开 1 条预取，避免 3 路并发被 403
        _start(1)
        s0, e0 = _seg(0)
        r = _call(s0, e0)
        if r is not None:
            try:
                pos = s0
                while pos <= e0:
                    if it.get("_ptgen") != gen:
                        return True
                    d = r.read(min(1 << 20, e0 - pos + 1))
                    if not d:
                        break
                    wfile.write(d)
                    wfile.flush()
                    pos += len(d)
                    sent += len(d)
            except Exception:
                self._drop()
            finally:
                _close(r)
            if sent >= (e0 - s0 + 1):
                k = 1
            else:
                bad += 1
                _pylog("passthru short %d-%d got=%d/%d" % (s0, e0, sent, e0 - s0 + 1))
        else:
            bad += 1
        # 之后：两窗并行预取，按序写出
        while k < nseg and sent < want and bad <= 3:
            if it.get("_ptgen") != gen:
                return True
            _start(k)
            _start(k + 1)
            slot = slots.get(k)
            if slot is None:
                bad += 1
                break
            try:
                slot["th"].join(timeout=120)
            except Exception:
                pass
            buf = slot.get("buf")
            slots.pop(k, None)
            if not buf:
                bad += 1
                time.sleep(0.3 * bad)
                continue
            try:
                wfile.write(buf)
                wfile.flush()
            except Exception:
                return True
            sent += len(buf)
            k += 1
        for s in list(slots.values()):
            try:
                s["th"].join(timeout=2)
            except Exception:
                pass
        slots.clear()
        if sent < want and it.get("_ptgen") == gen:
            # 实在补不回来才用 0 垫，保证播放器不卡在 EOF（会有花屏，但比断流强）
            try:
                wfile.write(bytes(want - sent))
                wfile.flush()
            except Exception:
                pass
        _dt = max(0.001, time.time() - _t0)
        _pylog("passthru %d-%d need=%d got=%d %.1fs %.2fMB/s"
               % (start, end, want, sent, _dt, sent / _dt / 1048576.0))
        return True
    def _iso_play_serve(self, it, handler, start, end):
        """蓝光镜像的「播放通道」：连续读到一定程度（在放正片）时启用。

        bd 播放是按 1MB 小段顺着要数据，每段自己发一次 115 Range 只有 ~4MB/s；
        115 单次 128MB 有界窗口实测能跑满 25MB/s。所以这里开一条后台线程，
        按 128MB 大窗口顺着抓进环形缓冲，请求直接从内存切，扫盘期不启用。
        """
        pb = it.get("pbuf")
        cv = it.get("pbuf_cv")
        if cv is None:
            cv = it.setdefault("pbuf_cv", threading.Condition())
        if pb is None:
            with cv:
                pb = it.get("pbuf")
                if pb is None:
                    pb = it["pbuf"] = {"base": start, "buf": bytearray(),
                                       "run": False, "done": False}
        with cv:
            # 位置对不上（被 seek 了）就重挂缓冲
            if not (pb["base"] <= start <= pb["base"] + len(pb["buf"]) + (128 << 20)):
                pb["base"] = start
                pb["buf"] = bytearray()
                pb["done"] = False
            pb["hot"] = start
            pb["t_req"] = time.time()
            if not pb["run"]:
                pb["run"] = True
                threading.Thread(target=self._iso_play_fill, args=(it,),
                                 daemon=True).start()
            cv.notify_all()
            # 等首包：给 20s（128MB 首窗约 5s，小首窗更快）
            dl = time.time() + 20
            while len(pb["buf"]) < (start - pb["base"]) + 1 and time.time() < dl:
                cv.wait(0.2)
            if len(pb["buf"]) < (start - pb["base"]) + 1:
                return False                  # 没喂上，落回网格兜底
        pos = start
        last_move = time.time()
        try:
            while True:
                with cv:
                    rel = pos - pb["base"]
                    if rel < 0:
                        return True
                    if rel >= len(pb["buf"]):
                        if pb.get("done"):
                            return True
                        # 缓冲断粮：给 30s，超过就主动收尾让播放器重发 Range，
                        # 绝不能挂着不动（mpv 会判 READ_ERROR 直接 end-file）
                        if time.time() - last_move > 30:
                            return True
                        pb["t_req"] = time.time()
                        cv.wait(0.5)
                        continue
                    avail = pb["base"] + len(pb["buf"]) - 1
                    stop = min(end, avail)
                    piece = bytes(pb["buf"][rel:rel + (stop - pos + 1)])
                handler.wfile.write(piece)
                handler.wfile.flush()
                pos += len(piece)
                last_move = time.time()
                if pos > end:
                    return True
        except Exception:
            return True                        # 客户端断开（seek/暂停），正常收尾

    def _iso_play_fill(self, it):
        """播放通道填充线程：128MB 有界窗口连抓，领先播放点 192MB，最多留 384MB。"""
        cv = it.get("pbuf_cv")
        if cv is None:
            cv = it.setdefault("pbuf_cv", threading.Condition())
        pb = it.get("pbuf")
        total = self._total_size(it) - int(it.get("shift") or 0)
        if it.get("iso") and total > 0:
            total -= total % 2048
        first = True
        try:
            while True:
                with cv:
                    pb = it.get("pbuf")
                    if pb is None or not pb.get("run"):
                        break
                    hot = int(pb.get("hot") or pb["base"])
                    drop = hot - pb["base"]
                    if drop > (256 << 20):
                        pb["base"] += drop
                        del pb["buf"][:drop]
                    off = pb["base"] + len(pb["buf"])
                    if off >= total:
                        pb["done"] = True
                        cv.wait(1.0)
                        continue
                    if off >= min(hot + (192 << 20), total):
                        # 已经领先足够，等播放推进；闲着 10s 就收线程，别白拉数据
                        if time.time() - float(pb.get("t_req") or 0) > 10:
                            pb["run"] = False
                            break
                        cv.wait(0.3)
                        continue
                    # 每次 32MB：抓完立刻放锁，bd 的网格读能插进来
                    size = min(32 << 20, min(hot + (192 << 20), total) - off)
                    b0, l0 = pb["base"], len(pb["buf"])
                d = self._fetch_block(it, off, off + size - 1)
                with cv:
                    pb = it.get("pbuf")
                    if pb is None:
                        break
                    if pb["base"] == b0 and len(pb["buf"]) == l0 and d and len(d) == size:
                        pb["buf"] += d
                        first = False
                        cv.notify_all()
                    else:
                        if d and len(d) != size:
                            _pylog("iso play 短包 off=%d 期望%d 实得%d（丢弃重抓）"
                                   % (off, size, len(d)))
                        time.sleep(0.2)
        except Exception:
            pass
        finally:
            try:
                with cv:
                    if it.get("pbuf") is not None:
                        it["pbuf"]["run"] = False
            except Exception:
                pass

    def _iso_seq_serve(self, it, handler, start, end, total):
        """蓝光镜像的顺序播放：bd 是拿 32KB~1MB 的小请求顺着要数据，
        每个请求都单独等一次 115 首字节（约 0.3s），怎么调都喂不饱 4K。
        这里维护一条顺序缓冲：后台按 16MB 大块顺着抓，请求直接从内存切。
        随机跳读（扫描期的 2~16KB）不走这里，仍交给网格路径。"""
        length = end - start + 1
        if length > (32 << 20):
            return False                      # 超大段交给直通
        cv = it.get("sq_cv")
        if cv is None:
            cv = it.setdefault("sq_cv", threading.Condition())
        with cv:
            sq = it.get("sq")
            if sq is None:
                sq = it["sq"] = {"base": start, "buf": bytearray(), "run": False}
            have = len(sq["buf"])
            inside = sq["base"] <= start and end < sq["base"] + have
            near = sq["base"] <= start <= sq["base"] + have + (4 << 20)
            if not sq["run"]:
                sq["run"] = True
                threading.Thread(target=self._iso_seq_fill, args=(it, total),
                                 daemon=True).start()
            if not inside and not near:
                # 跳读（bd 扫描盘结构就是这种）：把缓冲挪到这里后台预热，
                # 这一次请求立刻交给网格，绝不在这里干等。
                sq["base"] = start
                sq["buf"] = bytearray()
                sq["pause"] = time.time() + 2.0   # 扫描期别抢连接
                it["sq_hot"] = start
                cv.notify_all()
                return False
            it["sq_hot"] = start
            need = end - sq["base"] + 1
            deadline = time.time() + 0.8
            while len(sq["buf"]) < need and time.time() < deadline:
                cv.wait(0.2)
            data = bytes(sq["buf"][start - sq["base"]:end - sq["base"] + 1])
        if len(data) == length:
            try:
                handler.wfile.write(data)
                handler.wfile.flush()
            except Exception:
                pass
            return True
        return False                          # 没喂上，落回网格/直通兜底

    def _iso_seq_fill(self, it, total):
        """顺序填充线程：始终保证"当前读位置"后面有 64MB 数据，16MB 一块。"""
        chunk = int(it.get("sq_chunk") or (16 << 20))
        cv = it.get("sq_cv")
        if cv is None:
            cv = it.setdefault("sq_cv", threading.Condition())
        try:
            while True:
                with cv:
                    sq = it.get("sq")
                    if sq is None:
                        break
                    if sq.get("pause") and time.time() < sq["pause"]:
                        cv.wait(0.2)
                        continue
                    hot = int(it.get("sq_hot") or sq["base"])
                    if hot < sq["base"] or hot > sq["base"] + len(sq["buf"]) + (8 << 20):
                        sq["base"] = hot
                        sq["buf"] = bytearray()
                    if len(sq["buf"]) > (96 << 20):
                        drop = hot - sq["base"]
                        if drop > (32 << 20):
                            sq["base"] += drop
                            del sq["buf"][:drop]
                    off = sq["base"] + len(sq["buf"])
                    want = hot + (64 << 20)
                    if off >= min(want, total):
                        cv.wait(0.2)
                        continue
                    size = min(chunk, total - off)
                d = self._fetch_block(it, off, off + size - 1)
                with cv:
                    sq = it.get("sq")
                    if sq is None:
                        break
                    if sq["base"] + len(sq["buf"]) == off and d and len(d) == size:
                        sq["buf"] += d
                        cv.notify_all()
                    else:
                        if d and len(d) != size:
                            _pylog("iso seq 短包 off=%d 期望%d 实得%d（丢弃，不并入缓冲）"
                                   % (off, size, len(d)))
                        time.sleep(0.3)
        except Exception:
            pass
        finally:
            try:
                with cv:
                    if it.get("sq"):
                        it["sq"]["run"] = False
            except Exception:
                pass

    def _pump(self, it, handler, start, end):
        total = end - start + 1
        if total <= 0:
            return True
        wfile = handler.wfile
        total_size = self._total_size(it)
        grid = max(65536, int(it.get("grid") or self.grid))
        gi0, gi1 = start // grid, end // grid
        grids = list(range(gi0, gi1 + 1))
        n = len(grids)
        W = max(1, int(self.thread or 128))
        # 在途上限按字节算（12MB / 256KB = 48 网格）：小请求也能吃到滑动预取窗口，
        # 这正是把 bd 的上千个 2KB 随机读变成"网格流水线"的关键。
        _is115 = "115disk" in str((it.get("headers") or {}).get("User-Agent") or "")
        max_g = max(1, int(it.get("pb") or self.prefetch_bytes) // grid)
        # 夸克/UC：并发按 16 路滑窗（实测 16 路最稳）；蓝光镜像 8 格滑窗；其余保持原窗口
        if it.get("multiconn"):
            _win = 16
        elif it.get("iso") and _is115:
            _win = 8
        else:
            _win = W * 2
        look = min(n, _win, max_g)
        cache = it.setdefault("cache", {})
        pending = {}
        idx = 0

        def push(i):
            gi = grids[i]
            hit = cache.get(gi)
            if hit is not None:
                pending[gi] = hit
                return
            pending[gi] = self._queue_grid(it, gi, total_size)

        while idx < look:
            push(idx)
            idx += 1

        ok = True
        _written = 0
        _bulk_from = None
        for k in range(n):
            gi = grids[k]
            v = pending.pop(gi, None)
            if v is None:
                hit = cache.get(gi)
                if hit is not None:
                    v = hit
                else:
                    v = self._queue_grid(it, gi, total_size)
            if isinstance(v, bytes):
                d = v
            else:
                try:
                    d = v.result(timeout=45)
                except Exception:
                    d = b""
            if not d and not it.get("iso"):
                gs, ge = self._grid_bounds(gi, total_size)
                d = self._fetch_block(it, gs, ge) or b""
                if d:
                    self._cache_put(it, gi, d)
            gs = gi * grid
            a = max(start, gs) - gs
            b = min(end, gs + (len(d) if d else grid) - 1) - gs
            if not d:
                if it.get("iso") and _is115:
                    # 蓝光镜像绝不能零填充：写 0 会让 UDF/PLAYLIST 读花，libbluray 直接
                    # 报 error opening file BDMV\PLAYLIST\xxxxx.mpls，整盘打不开。
                    # 这里多重试几轮，仍失败就断流让播放器重发 Range，绝不写坏镜像。
                    for _ in range(4):
                        time.sleep(0.3)
                        gs2 = gi * grid
                        d = self._fetch_block(it, gs2, gs2 + grid - 1) or b""
                        if d:
                            self._cache_put(it, gi, d)
                            break
                    if not d or start - gi * grid > len(d) - 1:
                        _pylog("iso 缺块放弃 grid=%d off=%d 已取%d"
                               % (gi, gi * grid, len(d or b"")))
                        ok = False
                        break
                    gs = gi * grid
                    a = max(start, gs) - gs
                    b = min(end, gs + len(d) - 1) - gs
                    piece = d[a:b + 1]
                else:
                    # 拿不到数据也绝不能断流：body 短了 mpv 直接 READ_ERROR → 整片 EOF。
                    # 零填充占位，画面卡一下但流不断。
                    _pylog("zero-fill grid=%d %d-%d" % (gi, gs, gs + grid - 1))
                    d = bytes(b - a + 1)
                    piece = d
            else:
                piece = d[a:b + 1]
            try:
                wfile.write(piece)
                wfile.flush()
            except Exception:
                ok = False
                break
            _written += len(piece)
            # 蓝光镜像：连续读出 4MB 说明这是"在播放"而不是扫描期的 2KB 跳读，
            # 后面的部分直接切直通（一次往返拉满单连接），别再用网格一块块磨。
            if it.get("iso") and _is115 and _bulk_from is None and _written >= (4 << 20):
                _bulk_from = start + _written
                if _bulk_from <= end:
                    return self._passthru(it, handler, _bulk_from, end)
            while idx < n and len(pending) < look:
                push(idx)
                idx += 1
        return ok

    @staticmethod
    def _empty(handler, code):
        try:
            handler.send_response(code)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        except Exception:
            pass

    # ===== 玩偶并发模式：自由分块 + 256 路窗口 =====
    def _chunk_off(self, off):
        """头部 16MB 用 64KB 小块把首帧摊碎，16~64MB 128KB，之后 256KB。"""
        if off < (16 << 20):
            return 64 << 10
        if off < (64 << 20):
            return 128 << 10
        return max(65536, int(self.block or (256 << 10)))

    def _queue_block_free(self, it, p, b, pool=None):
        hit = it.get("cache", {}).get(p)
        if hit is not None and len(hit) == b - p + 1:
            return None
        busy = it.setdefault("busy", {})
        cur = busy.get(p)
        if cur is not None and cur[0] == b:
            return cur[1]
        f = (pool or self._pool).submit(self._fetch_block, it, p, b)
        busy[p] = (b, f)

        def _done(ff, p=p, b=b):
            try:
                d = ff.result()
            except Exception:
                d = b""
            if d and len(d) == b - p + 1:
                self._cache_put(it, p, d)
            cur2 = busy.get(p)
            if cur2 is not None and cur2[1] is ff:
                busy.pop(p, None)

        f.add_done_callback(_done)
        return f

    def _pump_free(self, it, handler, start, end):
        total = end - start + 1
        if total <= 0:
            return True
        wfile = handler.wfile
        bounds, pos = [], start
        while pos <= end:
            b = min(end, pos + self._chunk_off(pos - start) - 1)
            bounds.append((pos, b))
            pos = b + 1
        n = len(bounds)
        if n <= 0:
            return True
        W = max(1, int(it.get("win") or self.thread or 128))
        look = min(n, W * 2)
        cache = it.setdefault("cache", {})
        pending = {}
        idx = 0

        def push(i):
            p, b = bounds[i]
            hit = cache.get(p)
            if hit is not None and len(hit) == b - p + 1:
                pending[p] = hit
                return
            pending[p] = self._queue_block_free(it, p, b)

        while idx < look:
            push(idx)
            idx += 1

        for k in range(n):
            p, b = bounds[k]
            v = pending.pop(p, None)
            if v is None:
                hit = cache.get(p)
                if hit is not None and len(hit) == b - p + 1:
                    v = hit
                else:
                    v = self._queue_block_free(it, p, b)
            if isinstance(v, bytes):
                d = v
            else:
                try:
                    d = v.result(timeout=45)
                except Exception:
                    d = b""
            if not d and not it.get("iso"):
                d = self._fetch_block(it, p, b) or b""
                if d:
                    self._cache_put(it, p, d)
            if not d:
                d = bytes(b - p + 1)
            elif len(d) < b - p + 1:
                d = d + bytes(b - p + 1 - len(d))
            try:
                wfile.write(d)
                wfile.flush()
            except Exception:
                return False
            if k + look < n:
                push(k + look)
        return True

    def _handle(self, handler):
        try:
            path = handler.path.split("?")[0].strip("/")
            parts = path.split("/")
            if len(parts) != 2 or parts[0] not in ("s", "probe"):
                self._empty(handler, 404)
                return
            mode, sid = parts
            # 剥掉为触发播放器蓝光识别而拼接的伪后缀（.iso/.img/.bin 等）
            low = sid.lower()
            for _suf in ISO_LIKE_EXT:
                if low.endswith(_suf):
                    sid = sid[:-len(_suf)]
                    break
            with self._lock:
                it = self._items.get(sid)
            if not it:
                self._empty(handler, 404)
                return
            if mode == "probe":
                body = self._fetch_range(it, 0, 255)
                handler.send_response(200 if body else 502)
                handler.send_header("Content-Type", "application/octet-stream")
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                if body:
                    handler.wfile.write(body)
                return
            self._sniff(it)
            total = self._total_size(it) - int(it.get("shift") or 0)
            if it.get("iso") and total > 0:
                # 蓝光镜像：只报告 2048 对齐的大小（尾部多出的填充字节不送出去）
                total -= total % 2048
            if total <= 0:
                self._empty(handler, 502)
                return
            raw = handler.headers.get("Range") or ""
            first = re.search(r"bytes=(\d+)", raw)
            if first and total and int(first.group(1)) >= total:
                handler.send_response(416)
                handler.send_header("Content-Range", "bytes */%d" % total)
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return
            start, end = self._parse_range(raw, total)
            length = end - start + 1
            # ISO 诊断：bd 打开蓝光镜像时会疯狂小随机读（UDF/BDMV 元数据），
            # 记录请求粒度/跳读次数，才能判断是不是被网格放大成无用下载。
            if it.get("iso"):
                try:
                    q = it.get("rq")
                    if q is None:
                        q = it["rq"] = {"n": 0, "tot": 0, "sm": 0, "bg": 0,
                                        "seek": 0, "last": -1}
                    q["n"] += 1
                    q["tot"] += length
                    if length < (1 << 20):
                        q["sm"] += 1
                    elif length >= (4 << 20):
                        q["bg"] += 1
                    if q["last"] >= 0 and abs(start - q["last"]) > (8 << 20):
                        q["seek"] += 1
                    q["last"] = start
                    if q["n"] % 30 == 0:
                        _pylog("iso rq n=%d avg=%dK small=%d big=%d seek=%d total=%.0fMB"
                               % (q["n"], (q["tot"] // q["n"]) >> 10, q["sm"],
                                  q["bg"], q["seek"], q["tot"] / 1048576.0))
                except Exception:
                    pass
            has_range = bool(handler.headers.get("Range"))
            ctype = str(it.get("ctype") or "")
            if (not ctype) or ctype.endswith("octet-stream"):
                ctype = self._ext_mime(it.get("url") or "") or ctype or "video/mp4"
            handler.send_response(206 if has_range else 200)
            handler.send_header("Content-Type", ctype)
            handler.send_header("Accept-Ranges", "bytes")
            handler.send_header("Content-Length", str(length))
            if has_range:
                handler.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
            handler.end_headers()
            if handler.command == "HEAD":
                return
            _is115 = "115disk" in str((it.get("headers") or {}).get("User-Agent") or "")
            # 115 只允许单连接，分块网格每块都要一次往返（RTT 约 350ms），4MB/块
            # 顶天 11MB/s。大段顺序读直接"一个请求贯通到底"，速度就是上游单连接满速。
            # 蓝光镜像：顺序播放先走"大块顺序缓冲"，喂不饱再落回直通/网格
            # 播放层 = 128MB 有界窗口：bd 放正片时是 1MB 级连续推进，这类请求
            # 从内存切；扫描期的 2~16KB 跳读走下面的网格，互不干扰。
            if (it.get("iso") and _is115 and start >= (64 << 20)):
                pm = it.get("pm")
                if pm is None:
                    pm = it["pm"] = {"pos": -1, "streak": 0, "on": False}
                d = (start - pm["pos"]) if pm["pos"] >= 0 else -1
                if (512 << 10) <= d <= (4 << 20):
                    pm["streak"] = min(pm["streak"] + d, 64 << 20)
                else:
                    pm["streak"] = 0
                pm["pos"] = start
                if pm["streak"] >= (8 << 20):
                    if self._iso_play_serve(it, handler, start, end):
                        return
            if it.get("iso") and _is115 and self._iso_seq_serve(it, handler, start, end, total):
                return
            _rq = it.get("rq2")
            if _rq is None:
                _rq = it["rq2"] = {"n": 0}
            _rq["n"] += 1
            if _rq["n"] <= 3 or _rq["n"] % 100 == 0:
                _pylog("req#%d start=%d len=%d fc=%s mt=%s pt=%s iso=%s conn=%s grid=%dK win=%s ua=%s"
                       % (_rq["n"], start, length, bool(it.get("freechunk")), bool(it.get("multiconn")),
                          bool(it.get("passthru")), bool(it.get("iso")), it.get("conn"),
                          int(it.get("grid") or 0) >> 10, it.get("win"),
                          str((it.get("headers") or {}).get("User-Agent") or "")[:28]))
            if it.get("passthru") and length >= (4 << 20):
                if not self._passthru(it, handler, start, end):
                    handler.close_connection = True
                return
            if it.get("freechunk"):
                if not self._pump_free(it, handler, start, end):
                    handler.close_connection = True
                return
            if not self._pump(it, handler, start, end):
                handler.close_connection = True
        except Exception:
            try:
                handler.send_response(500)
                handler.send_header("Content-Length", "0")
                handler.end_headers()
            except Exception:
                pass


FILTERS_WEBSHARE = {
    "cateId": [{"n": "电影", "v": "1"}, {"n": "剧集", "v": "2"}, {"n": "综艺", "v": "3"},
               {"n": "动漫", "v": "4"}, {"n": "纪录片", "v": "5"}, {"n": "短剧", "v": "26"}],
    "class": [{"n": "全部", "v": ""}, {"n": "Netflix", "v": "Netflix"},
              {"n": "惊悚", "v": "惊悚"}, {"n": "悬疑", "v": "悬疑"}, {"n": "剧情", "v": "剧情"},
              {"n": "灾难", "v": "灾难"}, {"n": "冒险", "v": "冒险"}, {"n": "动作", "v": "动作"},
              {"n": "科幻", "v": "科幻"}, {"n": "喜剧", "v": "喜剧"}, {"n": "爱情", "v": "爱情"},
              {"n": "奇幻", "v": "奇幻"}, {"n": "恐怖", "v": "恐怖"}, {"n": "战争", "v": "战争"},
              {"n": "犯罪", "v": "犯罪"}, {"n": "动画", "v": "动画"}, {"n": "古装", "v": "古装"},
              {"n": "武侠", "v": "武侠"}, {"n": "权谋", "v": "权谋"}, {"n": "家庭", "v": "家庭"},
              {"n": "历史", "v": "历史"}, {"n": "传记", "v": "传记"}, {"n": "警匪", "v": "警匪"},
              {"n": "江湖", "v": "江湖"}, {"n": "职场", "v": "职场"}, {"n": "音乐", "v": "音乐"},
              {"n": "歌舞", "v": "歌舞"}, {"n": "运动", "v": "运动"}, {"n": "励志", "v": "励志"},
              {"n": "同xing", "v": "同xing"}, {"n": "换身", "v": "换身"}],
    "area": [{"n": "全部", "v": ""}, {"n": "大陆", "v": "大陆"}, {"n": "香港", "v": "香港"},
             {"n": "台湾", "v": "台湾"}, {"n": "美国", "v": "美国"}, {"n": "韩国", "v": "韩国"},
             {"n": "日本", "v": "日本"}, {"n": "英国", "v": "英国"}, {"n": "泰国", "v": "泰国"},
             {"n": "法国", "v": "法国"}, {"n": "印度", "v": "印度"}, {"n": "西班牙", "v": "西班牙"},
             {"n": "俄罗斯", "v": "俄罗斯"}, {"n": "加拿大", "v": "加拿大"},
             {"n": "澳大利亚", "v": "澳大利亚"}, {"n": "意大利", "v": "意大利"},
             {"n": "德国", "v": "德国"}, {"n": "其他", "v": "其他"}],
    "year": [{"n": "全部", "v": ""}] + [{"n": str(y), "v": str(y)} for y in range(2026, 1999, -1)],
    "by": [{"n": "最新", "v": "time"}, {"n": "最热", "v": "hits"}, {"n": "高分好评", "v": "score"}],
}

CAT_ALIASES = {
    "1":  ("电影", "影片"),
    "2":  ("剧集", "电视剧", "连续剧"),
    "3":  ("综艺", "娱乐"),
    "4":  ("动漫", "动画", "卡通"),
    "5":  ("纪录片", "纪录"),
    "26": ("短剧", "微短剧"),
}
_CAT_SKIP_PREFIX = ("更多", "全部", "查看", "首页")


def maccms_categories(site):
    cats = site_categories(site)
    if cats:
        return [{"n": c["name"], "v": c["id"]} for c in cats]
    return FILTERS_WEBSHARE["cateId"]


def site_categories(site):
    """按站点导航页的真实分类建目录（含“臻彩严选”这类自定义分类），没有则用内置表。"""
    fixed = site.get("cats")
    if fixed:
        return [{"id": str(c), "name": n} for c, n in fixed]
    cached = site.get("_cats")
    if cached:
        return cached
    cats = []
    try:
        _ensure_url(site)
        html = http_get(site["session"], site["url"] + "/", timeout=8)
        soup = parse_doc(html)
        if soup is not None:
            seen = set()
            for a in soup.select("a[href*='/vod/type/id/']"):
                m = re.search(r"/id/(\d+)", a.get("href", ""))
                if not m:
                    continue
                name = (a.get("title") or a.text() or "").replace("\xa0", "").replace("&nbsp;", "").strip()
                if not name or name.startswith(_CAT_SKIP_PREFIX):
                    continue
                cid = m.group(1)
                if cid in seen:
                    continue
                seen.add(cid)
                cats.append({"id": cid, "name": name})
    except Exception:
        cats = []
    site["_cats"] = cats
    return cats


def webshare_type_map(site):
    if "_typemap" in site:
        return site["_typemap"]
    tmap = None
    try:
        _ensure_url(site)
        pairs = []
        for path in ("/", "/index.php/vod/show/id/1.html"):
            try:
                html = http_get(site["session"], site["url"] + path, timeout=8)
            except Exception:
                continue
            soup = parse_doc(html)
            if soup is not None:
                for a in soup.select("a[href*='/vod/type/id/'], a[href*='/vod/show/id/']"):
                    m = re.search(r"/id/(\d+)", a.get("href", ""))
                    name = (a.get("title") or a.text() or "").strip()
                    if m and name:
                        pairs.append((m.group(1), name))
            else:
                for m in re.finditer(r'<a[^>]*href="[^"]*/vod/(?:type|show)/id/(\d+)[^"]*"[^>]*>(.*?)</a>',
                                     html, re.S):
                    name = re.sub(r"<[^>]+>", "", m.group(2)).strip()
                    if name:
                        pairs.append((m.group(1), name))
            if pairs:
                break
        clean, seen = [], set()
        for rid, name in pairs:
            name = name.replace("\xa0", "").replace("&nbsp;", "").strip()
            if not name or name.startswith(_CAT_SKIP_PREFIX) or (rid, name) in seen:
                continue
            seen.add((rid, name))
            clean.append((rid, name))
        if clean:
            tmap = {}
            for std, aliases in CAT_ALIASES.items():
                for rid, name in clean:
                    if any(a in name for a in aliases):
                        tmap.setdefault(std, rid)
                        break
            if not tmap:
                ids = {rid for rid, _ in clean}
                if {"1", "2", "3", "4"} <= ids:
                    tmap = {"1": "1", "2": "2", "3": "3", "4": "4"}
    except Exception:
        tmap = None
    site["_typemap"] = tmap
    return tmap


def resolve_webshare_cat(site, std_id):
    std_id = str(std_id)
    # 已经是站点真实分类 id（含导航里的自定义分类）就直接用，不再按别名翻表
    if std_id in {c["id"] for c in site_categories(site)}:
        return std_id
    tmap = webshare_type_map(site)
    if tmap is None:
        return std_id
    return tmap.get(std_id)


def maccms_category_url(site, cat_id, pg, extend):
    extend = extend or {}
    cls = quote(extend.get("class", "") or "")
    area = quote(extend.get("area", "") or "")
    year = extend.get("year", "") or ""
    by = extend.get("by", "") or ""
    tpl = site.get("cat_url")
    if tpl:
        # 站点自带模板优先；带筛选时丢了筛选也没关系，只求能出列表
        return site["url"] + tpl.format(c=cat_id, p=pg)
    if cls or area or year or by:
        u = f"{site['url']}/index.php/vod/show"
        if area:
            u += f"/area/{area}"
        if by:
            u += f"/by/{by}"
        if cls:
            u += f"/class/{cls}"
        u += f"/id/{cat_id}/page/{pg}"
        if year:
            u += f"/year/{year}"
        return u + ".html"
    return f"{site['url']}/index.php/vod/show/id/{cat_id}/page/{pg}.html"


def maccms_parse_list(site, html):
    soup = parse_doc(html)
    if soup is None:
        return []
    vods = []
    for item in soup.select(".module-item"):
        link = item.select_one(".module-item-pic a") or item.select_one("a")
        if link is None and item.is_tag("a") and item.get("href"):
            link = item
        title = item.select_one(".module-item-title") or item.select_one(".module-poster-item-title")
        pic = item.select_one(".module-item-pic img") or item.select_one("img")
        remark = item.select_one(".module-item-text") or item.select_one(".module-item-note")
        if link and (title or link.get("title")):
            _p = (pic.get("data-src") or pic.get("data-original") or pic.get("src")) if pic else ""
            if _p and site.get("wogg_ua"):
                _p = _wogg_pic(_p, site["url"])
            vods.append({
                "vod_id": _to_detail_url(_abs(site["url"], link.get("href", ""))),
                "vod_name": (title.text() if title else "") or link.get("title", ""),
                "vod_pic": _p,
                "vod_remarks": remark.text() if remark else "",
            })
    if not vods:
        for item in soup.select(".module-card-item, .module-search-item, .module-items .module-item"):
            link = item.select_one("a")
            pic = item.select_one("img")
            if link and link.get("href"):
                name = link.get("title") or (pic.get("alt") if pic else "") or link.text()
                _p2 = (pic.get("data-src") or pic.get("src")) if pic else ""
                if _p2 and site.get("wogg_ua"):
                    _p2 = _wogg_pic(_p2, site["url"])
                vods.append({"vod_id": _to_detail_url(_abs(site["url"], link.get("href"))),
                             "vod_name": name,
                             "vod_pic": _p2,
                             "vod_remarks": ""})
    return vods


def maccms_category_html(site, tid, pg, extend):
    cat_id = (extend or {}).get("cateId") or maccms_categories(site)[0]["v"]
    if site["type"] == "webshare":
        cat_id = resolve_webshare_cat(site, cat_id)
        if cat_id is None:
            return []
    html = http_get(site["session"], maccms_category_url(site, cat_id, pg, extend or {}))
    return maccms_parse_list(site, html)


S2_ITEM_RE = re.compile(
    r'<li[^>]*>.*?<a[^>]*href="([^"]*)"[^>]*class="main"[^>]*>(.*?)</a>.*?</li>', re.S)


def star2_parse(html, base):
    """剧透社(star2.cn)这类自建站的列表解析：li > a.main。"""
    out = []
    for m in S2_ITEM_RE.finditer(html or ""):
        href = m.group(1)
        name = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        name = re.sub(r"^【[^】]*】", "", name).strip() or name
        if not href or not name or not href.startswith("/"):
            continue
        out.append({"vod_id": base + href, "vod_name": name,
                    "vod_pic": "", "vod_remarks": ""})
    return out


def star2_category(site, tid, pg):
    base = site["url"].rstrip("/")
    url = f"{base}/{tid}/" if int(pg or 1) == 1 else f"{base}/{tid}/?page={pg}"
    return star2_parse(http_get(site["session"], url, timeout=10), base)


def star2_search(site, key, pg):
    base = site["url"].rstrip("/")
    return star2_parse(http_get(site["session"], f"{base}/search/?keyword={quote(key)}", timeout=10), base)


PK_ITEM_RE = re.compile(
    r'<a href="(/mv/[0-9]+\.html)"[^>]*title="([^"]*)"[^>]*>\s*<img[^>]*src="([^"]*)"', re.S)


def _xesc(s):
    return ((s or "").replace("&amp;", "&").replace("&quot;", '"')
            .replace("&#39;", "'").replace("&lt;", "<").replace("&gt;", ">"))


def pianku_list(site, cat, pg):
    """七味(pianku 模板)分类：/vt/1.html、/vt/2-2.html，条目 /mv/{id}.html。"""
    base = site["url"].rstrip("/")
    url = f"{base}/vt/{cat}.html" if int(pg or 1) == 1 else f"{base}/vt/{cat}-{pg}.html"
    html = http_get(site["session"], url, timeout=15)
    out, seen = [], set()
    for h, name, pic in PK_ITEM_RE.findall(html):
        if h in seen:
            continue
        seen.add(h)
        out.append({"vod_id": base + h, "vod_name": _xesc(name).strip(),
                    "vod_pic": pic, "vod_remarks": ""})
    return out


def maccms_search(site, key, pg):
    tpl = site.get("search_url") or "/index.php/vod/search/page/{p}/wd/{k}.html"
    url = site["url"] + tpl.format(p=pg, k=quote(key))
    html = http_get(site["session"], url)
    soup = parse_doc(html)
    if soup is None:
        return []
    vods = []
    for card in soup.select(".module-search-item"):
        link = card.select_one("a")
        title = card.select_one("h3") or card.select_one(".module-item-title")
        pic = card.select_one("img")
        remark = card.select_one(".video-info-aux") or card.select_one(".module-item-text")
        if link and title:
            vods.append({
                "vod_id": _to_detail_url(_abs(site["url"], link.get("href", ""))),
                "vod_name": title.text(),
                "vod_pic": (pic.get("data-src") or pic.get("src")) if pic else "",
                "vod_remarks": remark.text() if remark else "",
            })
    if not vods:
        vods = maccms_parse_list(site, html)
    return vods


def maccms_detail_pans(site, detail_url):
    html = http_get(site["session"], _to_detail_url(detail_url), timeout=10)
    found = {}
    soup = parse_doc(html)
    if soup is not None:
        for row in soup.select(".module-row-text"):
            link_elem = row.select_one("[data-clipboard-text]")
            if link_elem:
                url = link_elem.get("data-clipboard-text", "")
                for name, rx in PAN_RES:
                    if rx.search(url):
                        found.setdefault(name, [])
                        if url not in found[name]:
                            found[name].append(url)
    if not found:
        found = _extract_pans(html)
    return found, html


# ══ 荟影 hy4k.fun：公开 JSON 接口 + 115 网盘分享（vod_down_url） ═══════════════
HY4K_SITE = "https://www.hy4k.fun"


def hy4k_api(site, params, timeout=12):
    try:
        url = (site.get("url") or HY4K_SITE) + "/api.php/provide/vod/"
        r = site["session"].get(url, params=params, timeout=timeout)
        r.encoding = "utf-8"
        d = r.json()
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _hy4k_pic(u):
    u = (u or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if "img.test.com" in u:
        u = u.replace("http://img.test.com//", HY4K_SITE + "/").replace(
            "http://img.test.com/", HY4K_SITE + "/")
    if u.startswith("http"):
        return u
    return HY4K_SITE + "/" + u.lstrip("/")


def _hy4k_vods(d):
    out = []
    for it in d.get("list") or []:
        vid = it.get("vod_id")
        name = (it.get("vod_name") or "").strip()
        if not vid or not name:
            continue
        pic = _hy4k_pic(it.get("vod_pic"))
        out.append({"vod_id": str(vid), "vod_name": name, "vod_pic": pic,
                    "vod_remarks": str(it.get("vod_remarks") or it.get("vod_total") or ""),
                    "vod_year": str(it.get("vod_year") or "")})
    return out


def hy4k_list(site, cat, pg):
    return _hy4k_vods(hy4k_api(site, {"ac": "detail", "t": str(cat), "pg": int(pg or 1)}))


def hy4k_search(site, key, pg):
    return _hy4k_vods(hy4k_api(site, {"ac": "detail", "wd": str(key), "pg": int(pg or 1)}))


def _hy4k_rank(name):
    """资源排序分：4K 原盘/REMUX 优先，1080P 垫底。"""
    up = (name or "").upper()
    s = 0
    if "2160" in up or "4K" in up or "UHD" in up:
        s += 4
    elif "1080" in up:
        s -= 1
    if "REMUX" in up:
        s += 3
    if "DOVI" in up or "DOLBY VISION" in up:
        s += 1
    return s


def hy4k_detail(site, vid):
    """返回 (标题, 海报, 简介, pans)。pans 里只有 "115" 一类。"""
    d = hy4k_api(site, {"ac": "videolist", "ids": str(vid)})
    items = d.get("list") or []
    if not items:
        return "", "", "", {}
    it = items[0]
    title = (it.get("vod_name") or "").strip()
    pic = _hy4k_pic(it.get("vod_pic"))
    content = re.sub(r"<[^>]+>", "", it.get("vod_content") or "").strip()
    links = []
    for part in (it.get("vod_down_url") or "").split("#"):
        part = part.strip()
        if "$" not in part:
            continue
        _name, url = part.split("$", 1)
        url = url.strip()
        _name = (_name or "").strip()
        if Pan115.SHARE_RE.search(url) and url not in links \
                and not any(str(x).endswith("$" + url) for x in links):
            links.append((_name + "$" + url) if _name else url)
    links.sort(key=lambda x: -_hy4k_rank(str(x).split("$")[0]))
    return title, pic, content, ({"115": links} if links else {})


def maccms_api_list(site, cat_id, pg):
    try:
        url = (f"{site['url']}/index.php/ajax/data?mid=1&tid={quote(str(cat_id))}"
               f"&page={pg}&limit=20")
        data = json.loads(http_get(site["session"], url, timeout=8))
    except Exception:
        return [], []
    if not isinstance(data, dict) or str(data.get("code")) not in ("1", "200"):
        return [], []
    items = data.get("list") or []
    vods = []
    for it in items:
        name = (it.get("vod_name") or "").strip()
        if not name:
            continue
        link = it.get("detail_link") or ""
        if not link:
            vid = it.get("vod_id")
            link = f"/index.php/vod/detail/id/{vid}.html" if vid else ""
        if not link:
            continue
        pic = it.get("vod_pic") or ""
        if pic and not pic.startswith("http"):
            pic = _abs(site["url"], pic)
        vods.append({"vod_id": _to_detail_url(_abs(site["url"], link)),
                     "vod_name": name,
                     "vod_pic": pic,
                     "vod_remarks": it.get("vod_remarks") or (it.get("vod_time") or "")[:10]})
    return vods, items


def _maccms_api_match(items, cat_id):
    if len(items) < 3:
        return False
    want = str(cat_id)
    hit = 0
    for it in items:
        if str(it.get("type_id")) == want or str(it.get("type_id_1")) == want:
            hit += 1
    return hit >= len(items) * 0.9


def maccms_category(site, tid, pg, extend):
    ext = dict(extend or {})
    cat_id = ext.get("cateId") or maccms_categories(site)[0]["v"]
    if site["type"] == "webshare":
        real = resolve_webshare_cat(site, cat_id)
        if real is None:
            return []
        cache = site.setdefault("_api_ok", {})
        key = str(real)
        if cache.get(key) is not False:
            vods, raw = maccms_api_list(site, real, pg)
            if vods and _maccms_api_match(raw, real):
                cache[key] = True
                return vods
            if pg == 1:
                cache[key] = False
    return maccms_category_html(site, tid, pg, extend)


class Spider(Spider):
    def __init__(self):
        self.site = None
        self.sites = []
        self._smap = {}
        self.quark = None
        self.uc = None
        self.proxy = None
        self.native_cloud = False
        self.accel_on = True
        self.fast_filter = True
        self._play_cache = {}
        self._slow_cache = {}
        self._link_cache = {}
        self._proxy_ok_at = 0

    def getDependence(self):
        return []

    def init(self, extend=""):
        try:
            ext = json.loads(extend) if isinstance(extend, str) and extend else (extend or {})
        except Exception:
            ext = {}
        site = dict(SITE)
        site["session"] = make_session()
        # 站点域名可在配置里覆盖：site / site_url 传单个，site_list 传数组，优先于内置列表
        custom = []
        for k in ("site", "site_url", "siteurl", "url", "site_list"):
            v = ext.get(k)
            if isinstance(v, str) and v.strip():
                custom.append(v.strip().rstrip("/"))
            elif isinstance(v, (list, tuple)):
                custom += [str(x).strip().rstrip("/") for x in v if str(x).strip()]
        merged, seen = [], set()
        for u in custom + [x.rstrip("/") for x in SITE["site"]]:
            if u and u not in seen:
                seen.add(u)
                merged.append(u)
        site["site"] = merged
        site["url"] = site["site"][0]
        site["id"] = SITE["key"]
        ck = ext.get(SITE["key"] + "cookie", "")
        if SITE["type"] == "bbs" and ck:
            site["extra_headers"] = {"Cookie": ck}
        # 逐站建自己的 session / 域名表，二小那站吃上面的域名覆盖
        sites, smap = [], {}
        for cfg in AGG_SITES:
            if cfg["key"] == SITE["key"]:
                s = site
            else:
                s = dict(cfg)
                s["session"] = make_session(WOGG_UA if cfg.get("wogg_ua") else MOBILE_UA)
                s["site"] = [x.rstrip("/") for x in cfg.get("site") or [] if x]
                s["url"] = s["site"][0] if s["site"] else ""
                s["id"] = cfg["key"]
                if cfg.get("wogg_ua"):
                    # edgeong 这枚 UA 直连 200，钉住首域名不做 HEAD 探测（探测可能被 567 误判）
                    s["_url_ok"] = True
            sites.append(s)
            smap[s["id"]] = s
        self.sites = sites
        self._smap = smap
        self.site = sites[0]
        # 夸克：默认复用播放器「网络连接 → 夸克网盘」扫码登录的会话（登录态直链，满速档）；
        # 取不到扫码会话才退回匿名预览链。extend 里显式写 quark_cookie 时以配置优先。
        self.quark = QuarkDrive(quark_cookie(ext))
        self.uc = UCDrive()
        self._ext = ext
        # 115：不填账号，自动复用播放器「网络连接 → 115网盘」扫码登录的会话
        self.pan115 = Pan115(cookie115(ext))
        # 本地分块代理：128 路小块并发预取 + 24MB 块缓存，实测夸克预览链聚合约 4.5MB/s
        # （RequestsStreamProxy 4×2MB 仅约 3MB/s）。115/UC 也复用同一代理。
        self.proxy = LocalStreamProxy.instance()
        self.accel_on = str(ext.get("accel", "1")).strip().lower() not in ("0", "false", "no", "off")
        try:
            self.proxy.thread = max(1, min(128, int(ext.get("accel_thread", "96") or 96)))
        except Exception:
            self.proxy.thread = 96
        self.fast_filter = str(ext.get("fast", "1")) == "1"
        self._play_cache = {}
        self._slow_cache = {}
        self._link_cache = {}
        self._proxy_ok_at = 0
        # 播放器原生网盘桥接（可信源）：由宿主在 load 时注入该全局。
        # 不想借宿主账号（也就不再需要白名单）：extend 里加 "native_cloud":"0"，
        # 或在下面把 NATIVE_CLOUD_OFF 改成 True。
        # 代价：115 不受影响（py 自己有 115 登录态，实测 12~20MB/s）；
        #      夸克会掉回匿名预览链，只有 3~5MB/s，4K 原盘会卡。
        native_off = str(ext.get("native_cloud", "1")).strip().lower() in ("0", "off", "false", "no")
        self.native_cloud = (globals().get('_YAOPLAYER_CLOUD_V2') is True) and not native_off and not NATIVE_CLOUD_OFF
        # 观影|4K 的账号（优先级：extend → 源码常量 GY_USER/GY_PASS → guanying-account.json）
        global _GY_CLIENT
        u = str(ext.get("guanying_user") or ext.get("gy_user") or "").strip()
        p = str(ext.get("guanying_pass") or ext.get("gy_pass") or "").strip()
        if not (u and p):
            u, p = _gy_account()
        if (u, p) != (_GY_CRED["user"], _GY_CRED["pass"]):
            _GY_CRED["user"], _GY_CRED["pass"] = u, p
            _GY_CLIENT = None
        elif not _GY_CRED["user"]:
            _GY_CRED["user"], _GY_CRED["pass"] = u, p
        # 115「最近接收」常驻监控：出现新文件 → delay 秒彻底删除 → 清空回收站
        try:
            self._ensure_115_watcher()
        except Exception:
            pass

    def getName(self):
        return "二小聚合4K"

    def _live_sites(self):
        out = []
        for s in self.sites:
            if not s.get("url"):
                continue
            if s.get("_dead") and time.time() < (s.get("_dead_until") or 0):
                continue
            out.append(s)
        return out

    def _pick_cat(self, s, keyword):
        for cid, name in s.get("cats") or []:
            if keyword in (name or ""):
                return str(cid)
        return None

    def _site_list(self, s, cat, pg, ext=None):
        try:
            _ensure_url(s)
            if s.get("_dead") and time.time() < (s.get("_dead_until") or 0):
                return []
            if s.get("kind") == "hy4k":
                return hy4k_list(s, cat, pg)
            if s.get("kind") == "star2":
                return star2_category(s, cat, pg)
            if s.get("kind") == "ainan":
                return _ainan_category(s, cat, pg)
            if s.get("kind") == "gy":
                # 2026-12-14：8 个中文域名全部恢复（浏览器可直开），官网直连实测 0.4s 出 48 条。
                # 反过来把 AinanPlayer 引擎降到兜底 —— 它要扫 3000-4300/5000-5400 一大片端口，
                # 没开的时候会把整条 worker 拖满预算，列表变成空。
                cl = gy_client()
                try:
                    if cl.ensure():
                        v = cl.category(cat, pg)
                        if v:
                            return v
                except Exception:
                    pass
                # TV 版：登录不上就留空，不再去扫 AinanPlayer 端口
                return []
            if s.get("kind") == "pianku":
                if not CF_BYPASS.fresh():
                    return []
                cf_prepare(s)
                return pianku_list(s, cat, pg)
            return maccms_category(s, cat, pg, dict(ext or {}, cateId=str(cat)))
        except Exception:
            return []

    def _site_search(self, s, key, pg):
        try:
            _ensure_url(s)
            if s.get("_dead") and time.time() < (s.get("_dead_until") or 0):
                return []
            if s.get("kind") == "hy4k":
                return hy4k_search(s, key, pg)
            if s.get("kind") == "star2":
                return star2_search(s, key, pg)
            if s.get("kind") == "ainan":
                return _ainan_search(s, key, pg)
            if s.get("kind") == "gy":
                cl = gy_client()
                try:
                    if cl.ensure():
                        v = cl.search(key, pg)
                        if v:
                            return v
                except Exception:
                    pass
                # TV 版：不桥接 AinanPlayer
                return []
            if s.get("no_search"):
                return []
            return maccms_search(s, key, pg)
        except Exception:
            return []

    def _tag(self, s, vods):
        for v in vods:
            v["vod_id"] = s["key"] + "@" + str(v.get("vod_id", ""))
            v["vod_remarks"] = (s["name"] + "·" + (v.get("vod_remarks") or "")).strip("·")
        return vods

    def _home_list(self, budget=4.0):
        ent = getattr(self, "_home_cache", None)
        if ent and time.time() - ent[1] < 300:
            return ent[0]

        cnts = {}
        lock = threading.Lock()

        def one(s):
            try:
                cat = self._pick_cat(s, "电影") or str((s.get("cats") or [("1", "")])[0][0])
                part = self._tag(s, self._site_list(s, cat, 1)[:6])
            except Exception:
                part = []
            with lock:
                cnts[s["key"]] = len(part)
            return part

        vods = []
        ex = ThreadPoolExecutor(max_workers=8)
        try:
            futs = [ex.submit(one, s) for s in self._live_sites()]
            for f in as_completed(futs, timeout=budget):
                try:
                    vods.extend(f.result() or [])
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            ex.shutdown(wait=False)
        vods = vods[:24]
        self._site_cnts = cnts
        self._home_cache = (vods, time.time())
        return vods

    def homeContent(self, filter):
        # 只补纯本地的 url（hy4k / ainan 两个分支只赋字符串、不发请求），
        # 否则这些桥接站 url 为空会被下面的 url 过滤掉（「观影」整类消失）。
        # 普通站点仍然不做 HEAD 探测，首页保持秒回。
        sites = []
        for _s in self.sites:
            if _s.get("kind") == "hy4k" or _s.get("type") == "ainan":
                try:
                    _ensure_url(_s)
                except Exception:
                    pass
            sites.append(_s)
        live = [s for s in sites if s.get("url")
                and not (s.get("_dead") and time.time() < (s.get("_dead_until") or 0))]
        if not live:
            live = self.sites
        try:
            home_vods = self._home_list(budget=1.2)
        except Exception:
            home_vods = []
        # 首页只给 1.2 秒抓列表，_site_cnts 必然是残缺的；按它过滤会把这一轮没抓到的站
        # （二小/玩偶/多多/剧透/观影…）整类删掉，所以这里不再按 cnts 过滤，分类全给。
        classes = [{"type_id": "hot", "type_name": "聚合推荐"},
                   {"type_id": "muou115", "type_name": "115臻享"}]
        for s in live:
            classes.append({"type_id": s["key"], "type_name": s["name"]})
        res = {"class": classes}
        if filter:
            filters = {}
            filters["hot"] = [
                {"key": "cateId", "name": "分类",
                 "value": [{"n": "电影", "v": "movie"}, {"n": "剧集", "v": "series"},
                           {"n": "动漫", "v": "anime"}, {"n": "综艺", "v": "variety"}]},
            ]
            for s in live:
                vals = [{"n": n, "v": str(c)} for c, n in s.get("cats") or []]
                filters[s["key"]] = [{"key": "cateId", "name": "分类",
                                      "value": vals or [{"n": "全部", "v": "1"}]}]
            filters["muou115"] = [{"key": "cateId", "name": "分类",
                                   "value": [{"n": "115臻享", "v": "25"}]}]
            res["filters"] = filters
        res["list"] = home_vods
        return res

    def homeVideoContent(self):
        try:
            return {"list": self._home_list()}
        except Exception:
            return {"list": []}

    def _agg_category(self, std, pg):
        kw = dict(AGG_STD_CATS).get(std, "电影")

        def one(s):
            cat = self._pick_cat(s, kw)
            if not cat:
                return []
            return self._tag(s, self._site_list(s, cat, pg))

        out, seen = [], set()
        try:
            with ThreadPoolExecutor(max_workers=6) as ex:
                for part in ex.map(one, self._live_sites()):
                    for v in part:
                        name = (v.get("vod_name") or "").strip()
                        if not name or name in seen:
                            continue
                        seen.add(name)
                        out.append(v)
        except Exception:
            out = []
        return {"list": out, "page": pg, "pagecount": 999, "limit": 90, "total": 999999}

    def categoryContent(self, tid, pg, filter, extend):
        pg = int(pg or 1)
        ext = dict(extend or {})
        if str(tid) == "hot":
            return self._agg_category(str(ext.get("cateId") or "movie"), pg)
        if str(tid) == "muou115":
            # 木偶站的「115臻享」专区（type_id=25）：整页都是 115 网盘资源
            s = self._smap.get("muou") or self.site
            vods = self._tag(s, self._site_list(s, "25", pg))
            return {"list": vods, "page": pg, "pagecount": 999, "limit": 90, "total": 999999}
        s = self._smap.get(str(tid)) or self.site
        cat = str(ext.get("cateId") or ((s.get("cats") or [("1", "")])[0][0]))
        if s.get("kind") == "pianku":
            # 用户主动点这个站时才去过一次 CF 验证（会短暂拉起本机浏览器，窗口在屏幕外）
            cf_prepare(s)
        # 单站请求同样要有硬预算：观影(gy) 登录墙+PoW 实测 24.67 秒才返回，播放器早判超时了。
        # 这里给 6 秒，超时就先返回空列表，绝不让整条 worker 被卡死。
        box = {}

        def _job():
            try:
                box["v"] = self._tag(s, self._site_list(s, cat, pg))
            except Exception:
                box["v"] = []

        _th = threading.Thread(target=_job, daemon=True)
        _th.start()
        # 观影(gy) 首次要现场解 PoW（2048 位 / t=200000，约 3 秒）+ 拉列表，
        # 4 秒必超；过完验证后 cookie 有效，后续 1 秒内返回。
        _th.join(8.0 if s.get("kind") == "gy" else 4.0)
        vods = box.get("v") or []
        if _th.is_alive():
            _pylog("cat timeout tid=%s pg=%s" % (tid, pg))
        return {"list": vods, "page": pg, "pagecount": 999, "limit": 90, "total": 999999}

    def searchContent(self, key, quick, pg="1"):
        pg = int(pg or 1)

        def one(s):
            try:
                return self._tag(s, self._site_search(s, key, pg))
            except Exception:
                return []

        # 和首页同理：with ThreadPoolExecutor 退出会等所有站跑完（单站请求 15s），
        # 9 个站一轮下来必超过播放器超时。这里给 4 秒总预算，超时先返回已拿到的。
        out = []
        ex = ThreadPoolExecutor(max_workers=6)
        try:
            futs = [ex.submit(one, s) for s in self.sites]
            for f in as_completed(futs, timeout=4.0):
                try:
                    part = f.result() or []
                except Exception:
                    part = []
                out.extend(part)
        except Exception:
            pass
        finally:
            ex.shutdown(wait=False)
        return {"list": out[:80]}

    def detailContent(self, array):
        if not array:
            return {"list": []}
        vod_id = array[0]
        if "@" not in vod_id:
            pans = {}
            for name, rx in PAN_RES:
                if rx.search(vod_id):
                    pans[name] = [vod_id]
            if not pans:
                return {"list": [{"vod_id": vod_id, "vod_name": vod_id, "vod_pic": "",
                                  "vod_play_from": "直连$$$嗅探$$$解析",
                                  "vod_play_url": "播放$%s$$$播放$%s$$$播放$%s" % (vod_id, vod_id, vod_id)}]}
            return {"list": [self._build_vod(vod_id, vod_id, "", "", pans)]}
        key, real_id = vod_id.split("@", 1)
        s = self._smap.get(key) or self.site
        if s.get("kind") == "hy4k":
            try:
                title, pic, content, pans = hy4k_detail(s, real_id)
            except Exception:
                title, pic, content, pans = "", "", "", {}
            if not pans:
                return {"list": [{"vod_id": vod_id, "vod_name": title or "荟影",
                                  "vod_pic": pic, "vod_play_from": "提示",
                                  "vod_play_url": "该片在荟影没有 115 网盘资源$none"}]}
            # 荟影全是 115 原盘/REMUX：不走原生网桥。新版播放器把网盘 ISO 交给自己
            # 的后端时只给 mpv 一个 http://127.0.0.1:xxxx/play/N（丢了 .iso），
            # mpv 按普通视频解封装必然 EBML 失败；这里走 py 自己的代理 + ".iso"
            # 后缀，交给播放器的 auto_iso_loader 用 bd:// 打开。
            return {"list": [self._build_vod(vod_id, title or real_id, pic, content, pans, "荟影")]}
        if s.get("kind") == "gy":
            cl = gy_client()
            title = pic = content = ""
            pans = {}
            mags = []
            cl_ok = cl.ensure()
            if cl_ok:
                try:
                    title, pic, content, pans = cl.detail(real_id)
                    mags = getattr(cl, "last_magnets", None) or []
                except Exception:
                    pans = {}
            if self.native_cloud and pans:
                return {"list": [{"vod_id": vod_id, "vod_name": title or real_id,
                                  "vod_pic": pic, "vod_content": content}],
                        "cloud_shares": self._cloud_shares(pans)}
            if pans:
                vod = self._build_vod(vod_id, title or real_id, pic, content, pans, "观影")
                if vod.get("vod_play_from") != "提示":
                    # 网盘（夸克/UC/115）线路照旧，另挂一条「磁力 → 转 115 播放」
                    if mags:
                        mv = self._build_gy_magnet_vod(vod_id, title or real_id,
                                                       pic, content, mags)
                        if mv.get("vod_play_from") != "提示":
                            vod["vod_play_from"] += "$$$" + mv["vod_play_from"]
                            vod["vod_play_url"] += "$$$" + mv["vod_play_url"]
                    return {"list": [vod]}
            if mags:
                mv = self._build_gy_magnet_vod(vod_id, title or real_id, pic, content, mags)
                if mv.get("vod_play_from") != "提示":
                    return {"list": [mv]}
            # TV 版：不再回退 AinanPlayer 引擎桥，直接走下面的提示
            if not cl_ok:
                msg = ("观影账号没登录成功：请在源配置的 extend 里填 "
                       "{\"guanying_user\":\"账号\",\"guanying_pass\":\"密码\"}"
                       + ("，登录返回：" + (getattr(cl, "last_msg", "") or "未知")
                          if getattr(cl, "last_msg", "") else ""))
            else:
                kinds = getattr(cl, "last_pans_info", None) or []
                if kinds:
                    msg = ("这部片的网盘分享只有「%s」，没有夸克/UC/115，本脚本播不了；"
                           "换一个资源多的片试试" % "/".join(kinds[:6]))
                else:
                    msg = ("这部片在观影站既没有夸克/UC/115 分享，也没有磁力，"
                           "本脚本播不了；换一个资源多的片试试")
            return {"list": [{"vod_id": vod_id, "vod_name": "观影源不可用",
                              "vod_pic": "", "vod_play_from": "提示",
                              "vod_play_url": msg + "$none"}]}
        if s.get("kind") == "ainan":
            try:
                item = _ainan_detail(real_id)
            except Exception:
                item = None
            if item and item.get("vod_play_url"):
                return {"list": [{
                    "vod_id": vod_id,
                    "vod_name": item.get("vod_name") or "",
                    "vod_pic": item.get("vod_pic") or "",
                    "vod_content": item.get("vod_content") or "",
                    "vod_year": item.get("vod_year") or "",
                    "vod_area": item.get("vod_area") or "",
                    "vod_actor": item.get("vod_actor") or "",
                    "vod_director": item.get("vod_director") or "",
                    "vod_play_from": item.get("vod_play_from") or "",
                    "vod_play_url": _ainan_pack(item.get("vod_play_url") or ""),
                }]}
            msg = ("AinanPlayer 没在跑或没点开「观影|4K」，先把它的观影源点一下再回来"
                   if item is None else "这部片在观影站里没有可用的网盘分享")
            return {"list": [{"vod_id": vod_id, "vod_name": "观影源不可用",
                              "vod_pic": "", "vod_play_from": "提示",
                              "vod_play_url": msg + "$none"}]}
        _ensure_url(s)
        if s.get("_dead") and time.time() < (s.get("_dead_until") or 0):
            return {"list": [{"vod_id": vod_id, "vod_name": "站点域名已失效",
                              "vod_pic": "", "vod_play_from": "提示",
                              "vod_play_url": "内置域名全部打不开（403/无法解析），"
                                              "请在配置里用 site 填新域名$none"}]}
        try:
            if s.get("cf"):
                cf_prepare(s)
            pans, raw_html = maccms_detail_pans(s, real_id)
            soup = parse_doc(raw_html)
            hit = (soup.select_one("h1") or soup.select_one("title")) if soup else None
            title = hit.text() if hit else ""
            if not (title or "").strip():
                mm2 = re.search(r"<h1[^>]*>(.*?)</h1>", raw_html or "", re.S)
                if mm2:
                    title = re.sub(r"<[^>]+>", "", mm2.group(1)).strip()
            title = re.sub(r"^【[^】]*】", "", (title or "").strip()).strip()
            pic = ""
            content = ""
            if soup:
                img = soup.select_one(".module-item-pic img") or soup.select_one(".video-cover img")
                if img:
                    pic = img.get("data-src") or img.get("src", "")
                    if pic and s.get("wogg_ua"):
                        pic = _wogg_pic(pic, s["url"])
                info = (soup.select_one(".module-info-introduction-content")
                        or soup.select_one(".vod_content"))
                content = info.text() if info else ""
            if self.native_cloud and pans:
                return {"list": [{"vod_id": vod_id, "vod_name": title or s["name"],
                                  "vod_pic": pic, "vod_content": content}],
                        "cloud_shares": self._cloud_shares(pans)}
            if not pans:
                return {"list": [{"vod_id": vod_id, "vod_name": title or s["name"],
                                  "vod_play_from": "提示",
                                  "vod_play_url": "%s 详情页没有夸克/115 分享，播不了$none" % s["name"]}]}
            vod = self._build_vod(vod_id, title, pic, content, pans, s["name"])
            if vod["vod_play_from"] == "提示":
                vod = self._borrow_vod(vod, title or s["name"], key)
            return {"list": [vod]}
        except Exception:
            return {"list": []}

    def _borrow_vod(self, vod, title, skip_key):
        """本站在线分享失效时，借同一部片其他站的可用分享，线路名标「借」。"""
        t = (title or "").strip()
        if not t:
            return vod
        cands = []
        for s in self.sites:
            k = s["key"]
            if k == skip_key:
                continue
            try:
                _ensure_url(s)
            except Exception:
                pass
            try:
                rs = maccms_search(s, t, 1)
            except Exception:
                continue
            for r in rs[:4]:
                name = (r.get("vod_name") or "").strip()
                if name and (name == t or t[:8] in name or name[:8] in t):
                    cands.append((k, r["vod_id"]))
                    break

        def work(c):
            k, detail = c
            site = self._smap.get(k) or self.site
            try:
                _ensure_url(site)
                pans, _ = maccms_detail_pans(site, detail)
                return k, pans
            except Exception:
                return k, {}

        picks = []
        if cands:
            try:
                with ThreadPoolExecutor(max_workers=4) as ex:
                    for f in [ex.submit(work, c) for c in cands[:4]]:
                        try:
                            picks.append(f.result(timeout=20))
                        except Exception:
                            continue
            except Exception:
                picks = []
        for k, pans in picks:
            if not pans:
                continue
            src = self._smap.get(k) or self.site
            v2 = self._build_vod(vod["vod_id"], vod["vod_name"], vod["vod_pic"],
                                 vod["vod_content"], pans, src["name"] + "借")
            if v2["vod_play_from"] != "提示":
                return v2
        return vod

    def _vod_pan_links(self, real_id):
        ent = self._link_cache.get(real_id)
        if ent and time.time() - ent[1] < 1800:
            return ent[0]
        try:
            pans, _ = maccms_detail_pans(self.site, real_id)
            links = pans.get("夸克") or []
        except Exception:
            links = []
        self._link_cache[real_id] = (links, time.time())
        return links

    def _quark_playable(self, url):
        ent = self._play_cache.get(url)
        if ent and time.time() - ent[1] < (ent[2] if len(ent) > 2 else 6 * 3600):
            return ent[0]
        ok = False
        try:
            items = self.quark.list_videos(url, limit=1)
            if items:
                it = items[0]
                dl = self.quark.download_url_anon(it["pwd_id"], it["fid"], it["share_fid_token"])
                ok = bool(dl)
        except Exception:
            ok = False
        self._play_cache[url] = (ok, time.time(), 6 * 3600 if ok else 600)
        return ok

    def _verify_pan(self, vods, check_play=True):
        def work(v):
            links = self._vod_pan_links(v["vod_id"])
            if not links:
                return False
            if not check_play:
                return True
            for u in links[:2]:
                if self._quark_playable(u):
                    return True
            return False
        with ThreadPoolExecutor(max_workers=16) as ex:
            keep = list(ex.map(work, vods))
        return [v for v, k in zip(vods, keep) if k]

    def isVideoFormat(self, url):
        return url.lower().endswith(VIDEO_EXT)

    def manualVideoCheck(self):
        return False

    def localProxy(self, params):
        return []

    @staticmethod
    def _fmt_size(sz):
        try:
            sz = int(sz or 0)
        except Exception:
            sz = 0
        if sz >= 1073741824:
            return f"{sz / 1073741824:.1f}G"
        if sz > 0:
            return f"{sz / 1048576:.0f}M"
        return ""

    def _hy4k_label(self, fname, size=0, idx=1):
        """荟影资源名太长（整条发布组信息），压成「#1 4K · 原盘 · DV · DTS-HD · 90.4G」"""
        up = (fname or "").upper()
        tags = []
        if "1080P" in up:
            tags.append("1080P")
        elif "2160P" in up or "UHD" in up or "4K" in up:
            tags.append("4K")
        if "REMUX" in up:
            tags.append("REMUX")
        elif "BLU-RAY" in up or "BLURAY" in up or "BLU.RAY" in up:
            tags.append("原盘")
        elif "WEB-DL" in up or "WEBDL" in up or "WEBRIP" in up:
            tags.append("WEB")
        if "DOLBY VISION" in up or "DOVI" in up or re.search(r"(^|[^A-Z])DV([^A-Z]|$)", up):
            tags.append("DV")
        if "HDR10+" in up:
            tags.append("HDR10+")
        elif "HDR10" in up:
            tags.append("HDR10")
        elif "HDR" in up:
            tags.append("HDR")
        for k, v in (("DTS-HD", "DTS-HD"), ("TRUEHD", "TrueHD"), ("ATMOS", "Atmos"),
                     ("EAC3", "EAC3"), ("DDP", "EAC3"), ("AC3", "AC3")):
            if k in up:
                tags.append(v)
                break
        sz = self._fmt_size(size)
        if sz:
            tags.append(sz)
        if not tags:
            return self._ep_display(fname, idx, size)
        return "%02d %s" % (idx, " · ".join(tags))

    def _ep_display(self, fname, idx, size=0):
        raw = (fname or "").strip()
        m = re.search(r"\.(mp4|mkv|avi|ts|m2ts|flv|wmv|mov|rmvb|rm|webm|m4v|mpg|mpeg|iso|m3u8)$", raw, re.I)
        ext = m.group(1).upper() if m else ""
        base = raw[:m.start()] if m else raw
        sz = self._fmt_size(size)
        parts = [base or str(idx)]
        if sz:
            parts.append(sz)
        if ext:
            parts.append(ext)
        return " · ".join(parts)

    @staticmethod
    def _ep_key(fname):
        """从文件名提取集数分组键，兼容 E01 / EP01 / S01E01 / 第1集；提取不到就按文件名单独成组。"""
        m = re.search(r"(?:[Ss]\d{1,2})?[Ee][Pp]?0*(\d{1,3})", fname or "")
        if m:
            return ("ep", int(m.group(1)))
        m = re.search(r"第\s*0*(\d{1,3})\s*集", fname or "")
        if m:
            return ("ep", int(m.group(1)))
        return ("name", (fname or "").lower())

    def _pick_episodes(self, items):
        """同集择优：一集内有 MP4/MKV 等可播放版本就淘汰对应 ISO；
           整集只有 ISO 等镜像格式时保留一个兜底；同一版本取体积最大者。"""
        groups, order = {}, []
        for it in items:
            key = self._ep_key(it.get("file_name", ""))
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(it)
        picked = []
        for key in order:
            grp = groups[key]
            playable = [x for x in grp
                        if (x.get("file_name") or "").lower().endswith(PLAYABLE_EXT)]
            pool = playable or grp
            pool.sort(key=lambda x: int(x.get("size") or 0), reverse=True)
            picked.append(pool[0])
        picked.sort(key=lambda x: (self._ep_key(x.get("file_name", ""))[0] != "ep",
                                   self._ep_key(x.get("file_name", ""))[1]
                                   if self._ep_key(x.get("file_name", ""))[0] == "ep" else 0))
        return picked

    @staticmethod
    def _uniq_links(links, cap):
        """同一部片常挂几十条同分享，按分享 id 去重并限量，免得详情页卡死。"""
        out, seen = [], set()
        for u in links or []:
            m = re.search(r"/s/([0-9a-zA-Z]+)", u or "")
            k = m.group(1) if m else (u or "")
            if not k or k in seen:
                continue
            seen.add(k)
            out.append(u)
            if len(out) >= cap:
                break
        return out

    def _cloud_shares(self, pans):
        """原生桥接只接夸克/115 原始分享链接；UC 暂不支持，不进 cloud_shares。

        注意：本源在白名单内（trusted），detail 必须始终交出非空 cloud_shares，
        否则播放器判 BRIDGE_PROTOCOL_ERROR、整片打不开。
        """
        links = []
        for key in ("夸克", "115"):
            links += pans.get(key) or []
        return self._uniq_links(links, 8)

    def _build_gy_magnet_vod(self, vod_id, title, pic, content, mags):
        """观影站详情：只出「磁力 → 115 离线 → 直链播放」这一条线路。

        顺手查一次 115 离线任务，把状态写进集名（播放器不显示 playerContent 的
        提示，用户只能靠这里知道「这条要等」还是「已经能秒播」）。
        """
        st = {}
        try:
            for t in self._gy_offline().tasks(2):
                st[str(t.get("info_hash") or "").lower()] = t
        except Exception:
            st = {}
        eps = []
        for mg in (mags or [])[:12]:
            mg = str(mg or "").strip()
            if not mg:
                continue
            sd = 0
            msd = re.search(r"[&?]sd=(\d+)", mg)
            if msd:
                try:
                    sd = int(msd.group(1))
                except Exception:
                    sd = 0
            lab = ""
            if "&dn=" in mg:
                try:
                    lab = unquote(mg.split("&dn=")[1].split("&")[0]).strip()
                except Exception:
                    lab = ""
            if not lab:
                lab = "磁力%d" % (len(eps) + 1)
            lab = re.sub(r"[\s$#]+", " ", lab).strip()[:36]
            tag = "·点播即下" if sd > 0 else "·没种"
            t = st.get(_magnet_infohash(mg))
            if t:
                ds = str(t.get("display_status") or "")
                if ds == "finished":
                    tag = "·已缓存▸秒播"
                    try:
                        if not self._gy_offline().find_cached(
                                str(t.get("name") or ""), int(t.get("size") or 0)):
                            tag = "·115有记录▸点一下重下"
                    except Exception:
                        pass
                elif ds == "failed":
                    tag = "·没种"
                elif ds == "downloading":
                    tag = "·115下到%.0f%%" % _off_pct(t)
            payload = base64.b64encode(mg.encode("utf-8")).decode("ascii")
            eps.append("%s%s$M~%s" % (lab, tag, payload))
        if not eps:
            return {"vod_id": vod_id, "vod_name": title, "vod_pic": pic,
                    "vod_content": content, "vod_play_from": "提示",
                    "vod_play_url": "观影这部片没有磁力资源，换个片子试试$none"}
        return {"vod_id": vod_id, "vod_name": title, "vod_pic": pic,
                "vod_content": content,
                "vod_play_from": "观影·磁力%d集#1" % len(eps),
                "vod_play_url": "#".join(eps)}

    def _build_vod(self, vod_id, title, pic, content, pans, sname=""):
        lines = []

        def _lv(drive, link, tmo=4.0):
            """列目录带硬超时：失效分享会内部重试十几轮，能把 detail 拖到 50s+。"""
            box = {}

            def run():
                try:
                    box["v"] = drive.list_videos(link, limit=500)
                except Exception:
                    box["v"] = []

            th = threading.Thread(target=run, daemon=True)
            th.start()
            th.join(tmo)
            return box.get("v") or []

        for link in self._uniq_links(pans.get("夸克") or [], 8):
            items = _lv(self.quark, link)
            if items:
                eps = []
                for i, it in enumerate(self._pick_episodes(items)):
                    lb = self._ep_display(it["file_name"], i + 1, it.get("size"))
                    eps.append(f"{lb}$Q~{it['file_name']}__{it['fid']}+{it['pwd_id']}"
                               f"+{it['share_fid_token']}")
                lines.append((len(eps), "#".join(eps), "夸克", 0))
        for link in self._uniq_links(pans.get("UC") or [], 4):
            items = _lv(self.uc, link)
            if items:
                eps = []
                for i, it in enumerate(self._pick_episodes(items)):
                    lb = self._ep_display(it["file_name"], i + 1, it.get("size"))
                    eps.append(f"{lb}$U~{it['file_name']}__{it['fid']}+{it['pwd_id']}"
                               f"+{it['share_fid_token']}")
                lines.append((len(eps), "#".join(eps), "UC", 0))
        max115 = 10 if sname == "荟影" else 2
        for link in self._uniq_links(pans.get("115") or [], max115):
            ttl = link.split("$")[0].strip() if "$" in link else ""
            link = link.split("$")[-1].strip()
            try:
                info, files = self.pan115.share(link)
            except Exception:
                info, files = None, []
            if files:
                code, pwd = Pan115.parse(link)
                uid = str((info or {}).get("user_id") or "")
                norm = [{"file_name": f.get("name", ""), "fid": f.get("fid", ""),
                         "size": int(f.get("size") or 0), "name": f.get("name", "")}
                        for f in files]
                eps = []
                for i, it in enumerate(self._pick_episodes(norm)):
                    lb = (self._hy4k_label((ttl + " " + it["file_name"]).strip(),
                                           it.get("size"), i + 1)
                          if sname == "荟影" else
                          self._ep_display(it["file_name"], i + 1, it.get("size")))
                    payload = base64.b64encode(json.dumps(
                        dict({"c": code, "p": pwd, "f": it["fid"], "u": uid,
                              "n": it["file_name"], "s": it.get("size", 0)},
                             **({"np": 1} if sname == "荟影" else {})),
                        separators=(",", ":")).encode("utf-8")).decode("ascii")
                    eps.append(f"{lb}$Q3~{payload}")
                lines.append((len(eps), "#".join(eps), "115网盘",
                              _hy4k_rank(ttl) if sname == "荟影" else 0))
        play_from, play_url = [], []
        tag = (sname + "·") if sname else ""
        for i, (cnt, urls, kind, _rk) in enumerate(sorted(lines, key=lambda x: (-x[3], -x[0]))):
            play_from.append(f"{tag}{kind}{cnt}集#{i + 1}")
            play_url.append(urls)
        if not play_from:
            play_from, play_url = (["提示"],
                                   ["%s 没有可用的夸克/UC/115 分享，换其他站试试$none" % (sname or "该站")])
        return {"vod_id": vod_id, "vod_name": title, "vod_pic": pic, "vod_content": content,
                "vod_play_from": "$$$".join(play_from), "vod_play_url": "$$$".join(play_url)}

    def _slow_link(self, url, headers, probe=98304, budget=0.35):
        ent = self._slow_cache.get(url)
        if ent and time.time() - ent[1] < 1800:
            return ent[0]
        slow = True
        try:
            h = dict(headers)
            h["Range"] = "bytes=0-%d" % (probe - 1)
            t0 = time.time()
            r = requests.get(url, headers=h, stream=True, timeout=(6, 10))
            if r.status_code not in (200, 206):
                try:
                    r.close()
                except Exception:
                    pass
            else:
                got = 0
                for c in r.iter_content(32768):
                    if not c:
                        continue
                    got += len(c)
                    if got >= probe:
                        break
                try:
                    r.close()
                except Exception:
                    pass
                slow = got > 0 and (time.time() - t0) > budget
        except Exception:
            pass
        self._slow_cache[url] = (slow, time.time())
        return slow

    def _proxy_alive(self, sid, timeout=5):
        if time.time() - getattr(self, "_proxy_ok_at", 0) < 300:
            return True
        try:
            url = "%s/probe/%s" % (self.proxy.base_url(), sid)
            s = requests.Session()
            s.trust_env = False
            r = s.get(url, timeout=timeout, stream=True)
            ok = r.status_code == 200
            try:
                r.close()
            except Exception:
                pass
            if ok:
                self._proxy_ok_at = time.time()
            return ok
        except Exception:
            return False

    def _quark_fresh_link(self, pwd_id, fid, fid_token=None):
        info = self.quark.download_info(pwd_id, fid, fid_token) if fid_token else {}
        if not info:
            try:
                for it in self.quark.list_videos("https://pan.quark.cn/s/%s" % pwd_id, limit=300):
                    if it.get("fid") == fid:
                        info = self.quark.download_info(pwd_id, fid, it["share_fid_token"])
                        break
            except Exception:
                pass
        dl = (info or {}).get("url") or ""
        if not dl:
            return "", {}, 0
        h = (info or {}).get("headers") or self.quark._cdn_clean_headers()
        return dl, h, int((info or {}).get("size") or 0)

    def _quark_play(self, pwd_id, fid, fid_token, fname=""):
        dl, headers, size = self._quark_fresh_link(pwd_id, fid, fid_token)
        if not dl:
            return {"parse": 0, "msg": "夸克直链获取失败，请重试或换集"}
        direct = {"parse": 0, "url": dl, "header": headers}
        if not self.accel_on or ".m3u8" in dl.lower():
            return direct
        # 客户端链路（dl-pc-*）自带 auth_key，单连接就能跑满，直接交给播放器内核自己拉最快；
        # 预览链（dl-c-*）单连接实测 1MB/s 上下，只能靠本地多连接代理拼带宽。
        # 扩展参数 "quark_proxy" 可强制覆盖：1=总是代理，0=总是直连。
        # 注意：dl-pc 链并非每次都有效（实测同一分享里经常回 403），所以先探一个字节再决定，
        # 探不通就老老实实走代理，绝不把死链丢给播放器。
        fast_link = False
        if "dl-pc" in dl:
            try:
                fast_link = self.quark.stream_alive(dl, timeout=5, headers=headers)
            except Exception:
                fast_link = False
        # 光盘镜像类：代理地址拼 .iso 伪后缀，触发播放器按蓝光 ISO 走主标题分支
        iso_like = (fname or "").lower().endswith(ISO_LIKE_EXT)
        try:
            # 2026-12-20 实测：dl-pc 直链单连接只有 ~100KB/s（CDN 单连接限速），
            # 128 线程本地代理才到 30MB/s。所以默认一律走代理，扩展里 quark_proxy=0 才直连。
            use_proxy = str((self._ext or {}).get("quark_proxy", "1")).strip() != "0"
            if iso_like:
                use_proxy = True
            if not use_proxy:
                return direct
            refresh = lambda: self._quark_fresh_link(pwd_id, fid)[:2]
            sid = self.proxy.register(dl, headers, size, refresh=refresh)
            if not sid:
                return direct
            if iso_like:
                self.proxy.mark_iso(sid)
            # 免账号只拿得到预览链（dl-c-*）：单连接被 CDN 限到 1MB/s 上下，必须靠多连接拼。
            # 实测 6 路≈4MB/s，12 路≈8~10MB/s，再往上开始互相抢（TV 上更明显），
            # 所以默认 12 路 × 4MB 块；扩展参数 quark_conn / quark_bs_mb 可单独调电视端。
            _ext = self._ext or {}
            try:
                _conn = int(str(_ext.get("quark_conn") or "12").strip())
            except Exception:
                _conn = 12
            try:
                _bs = int(str(_ext.get("quark_bs_mb") or "4").strip()) << 20
            except Exception:
                _bs = 4 << 20
            if fast_link and not iso_like:
                # dl-pc 客户端链单流就能吃满，12 路 8MB 大块比 128 个小块少一半 TLS 握手
                self._tune_stream(sid, conn=max(8, min(24, _conn)),
                                  bs=max(2 << 20, _bs), rot=512 << 20)
            elif not iso_like:
                # 预览链（dl-c-*）：单连接被限到 1MB/s 上下，只能靠小块高并发凑带宽
                _it = self.proxy._items.get(sid)
                if _it is not None:
                    _it["freechunk"] = True
                    try:
                        _win = int(str((self._ext or {}).get("quark_win") or "192").strip())
                    except Exception:
                        _win = 128
                    _it["win"] = max(32, min(256, _win))
                    _it["warm"] = True   # 预热和首帧抢同一批连接，交给滑窗自己填
            else:
                self._tune_stream(sid, conn=max(4, min(24, _conn)), bs=max(1 << 20, _bs),
                                  rot=512 << 20)
            # 不再回退直链：新版播放器内核的 https 校验（无根证书）会把 https 直链直接判失败，
            # 这里统一走本地 http 代理，播放器只看到 http://127.0.0.1
            url = "%s/s/%s" % (self.proxy.base_url(), sid)
            if iso_like:
                url += ".iso"
            return {"parse": 0, "url": url,
                    "header": {"User-Agent": headers.get("User-Agent", GUEST_UA)}}
        except Exception:
            return direct

    def _uc_size(self, dl, headers):
        try:
            h = dict(headers or {})
            h["Range"] = "bytes=0-0"
            r = requests.get(dl, headers=h, timeout=10, stream=True)
            cr = r.headers.get("content-range") or ""
            cl = r.headers.get("content-length") or "0"
            try:
                r.close()
            except Exception:
                pass
            if "/" in cr:
                return int(cr.rsplit("/", 1)[-1] or 0)
            return int(cl or 0)
        except Exception:
            return 0

    def _uc_play(self, pwd_id, fid, fid_token, fname=""):
        rst = self.uc.play_anonymous(pwd_id, fid, fid_token)
        dl = rst.get("url") or ""
        if not dl:
            return {"parse": 0, "msg": "UC 直链获取失败，换集或换站"}
        headers = rst.get("header") or {}
        iso_like = (fname or "").lower().endswith(ISO_LIKE_EXT)
        if not self.accel_on or ".m3u8" in dl.lower():
            return {"parse": 0, "url": dl, "header": headers}
        size = self._uc_size(dl, headers)
        try:
            # UC 直链会过期，播放中途失效就是"缓冲掉到 0 → 卡死"，必须能自己换链
            def _refresh():
                r2 = self.uc.play_anonymous(pwd_id, fid, fid_token)
                return (r2.get("url") or ""), (r2.get("header") or headers)

            sid = self.proxy.register(dl, headers, size, refresh=_refresh)
            if not sid:
                return {"parse": 0, "url": dl, "header": headers}
            if iso_like:
                self.proxy.mark_iso(sid)
            # 换链阈值压到 512MB：UC 单链用久会掉速，早换早回满
            self._tune_stream(sid, conn=6, bs=8 << 20, rot=512 << 20)
            url = "%s/s/%s" % (self.proxy.base_url(), sid)
            if iso_like:
                url += ".iso"
            return {"parse": 0, "url": url, "header": {"User-Agent": PC_UA}}
        except Exception:
            return {"parse": 0, "url": dl, "header": headers}

    def _ensure_115_watcher(self):
        """启动常驻监控：只要「最近接收」出现新文件，delay 秒后彻底删除并清空回收站"""
        if getattr(self, "_watcher_on", False):
            return
        self._watcher_on = True
        try:
            t = threading.Thread(target=self._watch_115_recent, daemon=True)
            t.start()
        except Exception:
            pass

    def _watch_115_recent(self):
        """监控 115 的「最近接收 / CDancer助手转存 / 分享」：新视频文件 delay 秒后彻底删除并清空回收站"""
        ext = getattr(self, "_ext", {}) or {}
        if str(ext.get("115_auto_clean", "1")).strip().lower() not in ("1", "on", "true", "yes"):
            return

        def _int(k, dv, lo):
            try:
                return max(lo, int(ext.get(k) or dv))
            except Exception:
                return dv

        interval = _int("115_poll_interval", 5, 3)
        raw_delay = str(ext.get("115_clean_delay") or "10").strip().lower()
        auto_delay = raw_delay in ("auto", "自适应")
        delay = 10 if auto_delay else _int("115_clean_delay", 10, 3)
        pwd = str(ext.get("115_rb_pass") or "888888")
        exts = (".mkv", ".mp4", ".ts", ".m2ts", ".iso", ".avi", ".rmvb", ".rm",
                ".mov", ".wmv", ".flv", ".m4v", ".3gp", ".mpg", ".mpeg", ".webm")
        watch = (("3398435102011812474", "最近接收"),
                 ("0", "根目录(转存落点)"))
        seen = {}          # (cid,fid) -> (首次发现时间, 大小)；-1 = 监控启动前已有，不动
        seen_his = {}      # 最近接收记录 id -> 首次时间；-1 = 启动前已有
        baseline = False
        h_baseline = False
        HIST_URL = "https://webapi.115.com/history/receive_list"
        HIST_DEL = "https://webapi.115.com/history/delete"
        while True:
            try:
                p = self.pan115
                if not p or not p.enabled():
                    fresh = cookie115(ext)
                    if fresh:
                        p = Pan115(fresh)
                        self.pan115 = p
                if p and p.enabled():
                    now = time.time()
                    # —— 最近接收真实列表：网页/手机端「最近接收」就是它 ——
                    try:
                        hh = p._headers()
                        hh["Referer"] = "https://115.com/storage/recentreceive"
                        dj = p.session.get(HIST_URL, params={"offset": 0, "limit": 50, "version": 1},
                                           headers=hh, timeout=20).json()
                        hlist = (dj.get("data") or {}).get("list") or []
                    except Exception:
                        hlist = []
                    hids = {str(x.get("id")): x for x in hlist if x.get("id")}
                    if not h_baseline:
                        for rid in hids:
                            seen_his[rid] = -1
                        h_baseline = True
                    for rid in hids:
                        if rid not in seen_his:
                            seen_his[rid] = now
                    for rid in [r for r in hids
                                if seen_his.get(r, -1) != -1 and now - seen_his[r] >= delay]:
                        x = hids[rid]
                        pfid = str(x.get("file_id") or "")
                        try:
                            if pfid:
                                p.session.post(p.API + "/rb/delete",
                                               data={"pid": str(x.get("parent_id") or "3398435102011812474"),
                                                     "ignore_warn": "0", "fid[0]": pfid,
                                                     "format": "json"}, headers=hh, timeout=25)
                                time.sleep(1)
                            rj = p.session.post(HIST_DEL, data={"id": rid, "format": "json"},
                                                headers=hh, timeout=20)
                            if (rj.json() or {}).get("state"):
                                seen_his.pop(rid, None)
                                p.clean_rb(pwd)
                        except Exception:
                            pass
                    for rid in list(seen_his):
                        if rid not in hids and seen_his[rid] != -1:
                            seen_his.pop(rid, None)
                    cur = {}
                    for cid, _label in watch:
                        for x in (p.recent_files(cid) or []):
                            fid = str(x.get("fid") or "")
                            nm = str(x.get("n") or x.get("fn") or "")
                            if not fid or not fid.isdigit():
                                continue
                            if not nm.lower().endswith(exts):
                                continue
                            cur[(cid, fid)] = (int(x.get("s") or 0), nm)
                    if not baseline:
                        for k in cur:
                            seen[k] = -1
                        baseline = True
                    now = time.time()
                    for k in cur:
                        if k not in seen:
                            seen[k] = (now, cur[k][0])
                    ready = {}
                    for k, v in list(seen.items()):
                        if v == -1 or k not in cur:
                            continue
                        need = delay
                        if auto_delay:
                            need = max(delay, 30 + cur[k][0] // (4 * 1024 * 1024))
                        if now - v[0] >= need:
                            ready.setdefault(k[0], []).append(k[1])
                    for cid, fids in ready.items():
                        data = {"pid": cid, "ignore_warn": "0", "format": "json"}
                        for i, f in enumerate(fids):
                            data["fid[%d]" % i] = f
                        try:
                            r = p.session.post(p.API + "/rb/delete", data=data,
                                               headers=p._headers(), timeout=25)
                            ok = bool((r.json() or {}).get("state"))
                        except Exception:
                            ok = False
                        if ok:
                            time.sleep(2)
                            p.clean_rb(pwd)
                            for f in fids:
                                seen.pop((cid, f), None)
                        else:
                            for f in fids:
                                seen[(cid, f)] = (now - need + 3, cur.get((cid, f), (0, ""))[0])
                    for k in list(seen):
                        if k not in cur and seen[k] != -1:
                            seen.pop(k, None)
            except Exception:
                pass
            time.sleep(interval)

    def _tune_stream(self, sid, conn=4, bs=8 << 20, rot=768 << 20, grid=None):
        """网盘直链走本地代理时的传输参数（ISO 和普通视频都适用）。

        限并发：默认 96 线程会把夸克/115 打成限流，速度在 1~2MB/s 和 20MB/s 之间剧烈抖动。
        放大分块：8MB 以下分块光握手就吃掉一半带宽。
        按流量换链：直链越用越慢，换一条立刻回满。
        预热不在这里关：网格缓存的在途上限（12MB/48 格）已经把预取收敛住，
        头部预热和首帧走的是同一批网格，busy 里会复用，不会再出现"首块被抢空"。
        """
        try:
            it = self.proxy._items.get(sid)
            if it is None:
                return
            it["conn"] = int(conn)
            it["bs"] = int(bs)
            it["rcd"] = 2
            it["rot"] = int(rot)
            if grid:
                it["grid"] = max(65536, int(grid))
            # 夸克/UC（未指定 grid 且 conn>1、非 ISO）：走多连接滑窗，松开每链单请求锁
            if not it.get("iso") and not grid and int(conn) > 1:
                it["multiconn"] = True
            # 115disk UA 的流走"大段直通"，让大 Range 只发一次请求
            if "115disk" in str((it.get("headers") or {}).get("User-Agent") or ""):
                it["passthru"] = True
            if it.get("iso"):
                if "115disk" in str((it.get("headers") or {}).get("User-Agent") or ""):
                    # 扫描层 = 点115 的网格口径（只给 115 用）：ISO 绝不直通
                    # （bd 的开放式 Range 会把整片拉起来、每个 2KB 读都新建一条 115 链，
                    # 既触发 pmt 3-2，也会把播放通道要用的 _url_sem 长期占死）。
                    it["passthru"] = False
                    it["iso_conn"] = 2      # 115 给 2 条并发，bd 扫描是延迟瓶颈
                    it["cmax"] = 256 << 20  # UDF/BDMV 元数据反复回读，别被轮转掉
                    it["pb"] = 24 << 20     # 在途流水线 24MB，2 条连接才一直有活干
                    it["grid"] = 1 << 20    # 1MB 网格：散读只多付一点，缓存覆盖更大
                else:
                    # 夸克/UC 的 ISO：保持原样，只放大缓存装下 bd 的回读
                    it["cmax"] = 64 << 20
        except Exception:
            pass

    _tune_iso = _tune_stream

    def _pan115_play(self, share_url, d=None):
        """115 播放：分享链接或 Q3~ 负载 → 登录态直链 → 本地代理（过期自动换链）"""
        if d is None:
            try:
                info, files = self.pan115.share(share_url)
            except Exception:
                info, files = None, []
            if not files:
                return {"parse": 0, "msg": "115 分享里没有可播放的视频文件"}
            code, pwd = Pan115.parse(share_url)
            d = {"c": code, "p": pwd, "f": files[0]["fid"],
                 "u": str((info or {}).get("user_id") or ""),
                 "n": files[0]["name"], "s": files[0]["size"]}
        if not self.pan115.enabled():
            # 可能刚在播放器里扫码登录完成，这里再取一次
            fresh = cookie115(getattr(self, "_ext", {}) or {})
            if fresh:
                self.pan115 = Pan115(fresh)
        if not self.pan115.enabled():
            return {"parse": 0, "msg": "115 没有登录态：请在播放器「网络连接」里添加 115网盘 "
                                       "并扫码登录（登录后本脚本自动复用，无需填账号）"}
        code, pwd = d.get("c", ""), d.get("p", "")
        fid, uid = d.get("f", ""), d.get("u", "")
        url, err = self.pan115.play_url(code, pwd, fid, uid)
        if not url:
            return {"parse": 0, "msg": "115 直链获取失败：%s（Cookie 可能已失效，重新扫码登录即可）"
                                       % (err or "未知错误")}
        t_play = time.time()
        try:
            self._ensure_115_watcher()
        except Exception:
            pass
        # 115 直链的 pmt 签名把「取链时的 UA」编进去了：play_url 走 proapi 时用的是
        # "Mozilla/5.0 115disk/30.1.0"，下载时若换成 Chrome UA 就整链 403
        # （body 固定 {"message":"115 pmt 3-2","status":403}）。两边必须同一个 UA。
        h = {"User-Agent": "Mozilla/5.0 115disk/30.1.0", "Referer": "https://115.com/"}
        # 实测：同一条 pmt 链并发 2 个请求整链 403；多条不同链并发虽然开头能跑，
        # 但十几秒后会被账号/IP 级连带封掉（缓冲 100%→0% 就再也起不来）。
        # 唯一稳的形态是"单链 + 单连接"，吞吐靠调大单块、加载靠减小网格。
        direct = {"parse": 0, "url": url, "header": h}
        iso_like = (d.get("n") or "").lower().endswith(ISO_LIKE_EXT)
        # 115 普通文件默认「直连 CDN」，与 yao 作者那版 py 同口径：只把直链 + UA(115disk)
        # + Referer 交给播放器，不经过本地代理（代理单链单连接 15MB/s，直连单连接更快）。
        # 想用回代理（缓存+自动换链）就在 extend 里传 "115_proxy":"1"
        # 原盘 ISO 必须走代理：CDN 直链路径不带 .iso，播放器会按普通视频解封装（EBML 直接失败）；
        # 只有代理 URL 末尾挂 ".iso"，auto_iso_loader 才会用 bd:// 打开原盘。ISO 不受开关影响。
        use_proxy = iso_like or ((not d.get("np")) and str(
            (getattr(self, "_ext", {}) or {}).get("115_proxy", "1")).strip().lower()
            in ("1", "on", "true", "yes"))
        if (not self.accel_on and not iso_like) or not use_proxy:
            return direct
        try:
            def _refresh():
                u2, _e2 = self.pan115.play_url(code, pwd, fid, uid)
                return u2, h

            sid = self.proxy.register(url, h, int(d.get("s") or 0), refresh=_refresh)
            if not sid:
                return direct
            if iso_like:
                self.proxy.mark_iso(sid)
            # 2026-12-22 实测（同一条 pmt 链）：conn=6 → 14MB/s，conn=12 → 23MB/s，
            # 16/24 路不再涨（23MB/s 上下），所以钉 12 路 × 8MB 块
            self._tune_stream(sid, conn=12, bs=8 << 20, rot=512 << 20)
            out = "%s/s/%s" % (self.proxy.base_url(), sid)
            if iso_like:
                out += ".iso"
            return {"parse": 0, "url": out, "header": {"User-Agent": PC_UA}}
        except Exception:
            return direct

    def _gy_offline(self):
        off = getattr(self, "_gy_off", None)
        if off is None or not off.enabled():
            try:
                ck = cookie115(getattr(self, "_ext", {}) or {})
            except Exception:
                ck = ""
            off = Pan115Offline(ck)
            self._gy_off = off
        self._gy_stale_clean(off)
        return off

    def _gy_stale_clean(self, off):
        """后台清一次「加了 24 小时还挂在 0%」的僵尸离线任务（每个进程只跑一次）。

        挂到后台线程，不拖慢详情/起播；删了会写 py-debug.log 便于事后核对。
        """
        if getattr(self, "_gy_clean_done", False):
            return
        self._gy_clean_done = True

        def _run():
            try:
                n = off.clean_stale(24, 30)
                _pylog("gy-mag stale-clean done removed=%d" % n)
            except Exception as e:
                _pylog("gy-mag stale-clean err %s" % str(e)[:80])

        try:
            threading.Thread(target=_run, daemon=True).start()
        except Exception:
            pass

    def _gy_magnet_play(self, mag):
        """磁力 → 115 离线（秒存优先）→ 「云下载」文件换直链 → 本地代理播放。

        1. 115 里已经下完 → 立刻换直链播
        2. 正在下 → 文件已落盘就播，否则回报进度让用户等
        3. 没任务 → 做种 0 直接拒绝；否则加种，最多等 20 秒看能不能秒存
        """
        off = self._gy_offline()
        if not off.enabled():
            return {"parse": 0,
                    "msg": "磁力转 115 需要 115 登录态：播放器「网络连接 → 115网盘」扫码登录后再点"}
        sd = 0
        msd = re.search(r"[&?]sd=(\d+)", mag or "")
        if msd:
            try:
                sd = int(msd.group(1))
            except Exception:
                sd = 0
            mag = mag.replace(msd.group(0), "")
        h = _magnet_infohash(mag)
        if not h:
            return {"parse": 0, "msg": "这条磁力里没有 infohash"}
        t = off.find(h)
        _pylog("gy-mag %s sd%d task=%s" % (h[:12], sd,
                                           ((t or {}).get("display_status") or "none")))
        if t is not None and str(t.get("display_status")) == "finished":
            r = self._gy_offline_play(off, t, wait=True)
            if r.get("url"):
                return r
            # 任务挂着 finished，但「云下载」里文件已经被清了 → 删掉重建
            try:
                off.del_task(h)
            except Exception:
                pass
            t = None
        ds = str((t or {}).get("display_status") or "")
        if ds == "failed":
            try:
                off.del_task(h)
            except Exception:
                pass
            t = None
            ds = ""
        if t is not None and ds not in ("finished", "failed"):
            # 已经在 115 里下着：文件落盘了就直接播，没落盘给进度
            r = self._gy_offline_play(off, t)
            if r.get("url"):
                return r
            pct = ""
            try:
                pct = "（%.0f%%）" % _off_pct(t)
            except Exception:
                pct = ""
            return {"parse": 0,
                    "msg": "这条已在 115 离线下载中%s，下完再点就能秒播" % pct}
        if sd <= 0:
            return {"parse": 0,
                    "msg": "这条种子做种 0（没人做种），115 拉不动，没建离线任务"}
        q, tot = off.quota()
        try:
            if isinstance(q, int) and isinstance(tot, int) and q >= tot - 5:
                off.clean_failed(15)
        except Exception:
            pass
        d = off.add(mag)
        ok = isinstance(d, dict) and (d.get("state") or d.get("info_hash"))
        _pylog("gy-mag %s add=%s" % (h[:12], "ok" if ok else str(d)[:60]))
        if not ok:
            emsg = str((d or {}).get("error") or (d or {}).get("msg") or d)[:80] \
                if isinstance(d, dict) else str(d)[:80]
            return {"parse": 0, "msg": "115 加种失败：%s" % (emsg or "未知")}
        deadline = time.time() + 20
        while time.time() < deadline:
            time.sleep(1.2)
            t2 = off.find(h, 1)
            if not t2:
                continue
            if str(t2.get("display_status")) == "finished":
                r = self._gy_offline_play(off, t2, wait=True)
                if r.get("url"):
                    return r
                break
        t3 = off.find(h, 1)
        ds3 = str((t3 or {}).get("display_status") or "")
        if ds3 == "finished":
            return {"parse": 0, "msg": "115 已下完但文件还没落盘，过十几秒再点一次"}
        pct = ""
        try:
            pct = "（%.0f%%）" % _off_pct(t3)
        except Exception:
            pct = ""
        return {"parse": 0, "msg": "115 没秒存，已开始离线下载%s，下完再点就秒播" % pct}

    def _gy_offline_play(self, off, t, wait=False):
        """115 离线任务 → 「云下载」里的视频文件 → proapi 直链 → 本地代理。"""
        name = str(t.get("name") or "")
        size = int(t.get("size") or 0)
        f = off.pick_file(name, size, fresh=bool(wait))
        if wait and not (f or {}).get("pc"):
            # 刚 finished 的种子，115 落盘比状态慢一拍，最多等 8 秒
            for _w in range(4):
                time.sleep(2)
                f = off.pick_file(name, size, fresh=True)
                if (f or {}).get("pc"):
                    break
        pc = str((f or {}).get("pc") or "")
        fname = str((f or {}).get("n") or name)
        fsize = int((f or {}).get("s") or 0) or size
        if not pc:
            return {"parse": 0, "msg": ""}
        url, err = off.file_url(pc)
        if not url:
            return {"parse": 0,
                    "msg": "115 换直链失败：%s（文件可能还在入库，过一会儿再点）" % (err or "未知")}
        h = {"User-Agent": UA115, "Referer": "https://115.com/"}
        direct = {"parse": 0, "url": url, "header": h}
        iso_like = fname.lower().endswith(".iso")
        try:
            def _refresh():
                u2, _e2 = off.file_url(pc)
                return u2, h

            sid = self.proxy.register(url, h, fsize, refresh=_refresh)
            if not sid:
                return direct
            if iso_like:
                self.proxy.mark_iso(sid)
            # 2026-12-22 实测（同一条 pmt 链）：conn=6 → 14MB/s，conn=12 → 23MB/s，
            # 16/24 路不再涨（23MB/s 上下），所以钉 12 路 × 8MB 块
            self._tune_stream(sid, conn=12, bs=8 << 20, rot=512 << 20)
            out = "%s/s/%s" % (self.proxy.base_url(), sid)
            if iso_like:
                out += ".iso"
            return {"parse": 0, "url": out, "header": {"User-Agent": PC_UA}}
        except Exception:
            return direct

    def playerContent(self, flag, play_id, vipFlags):
        if str(flag or "").startswith("观影·"):
            flag = str(flag).split("·", 1)[1]
        if play_id.startswith("M~"):
            try:
                mag = base64.b64decode(play_id[2:]).decode("utf-8")
            except Exception:
                return {"parse": 0, "msg": "磁力参数损坏，重进详情页再点"}
            return self._gy_magnet_play(mag)
        if play_id.startswith("A~"):
            r = _ainan_call("/play", {"flag": str(flag or ""), "id": play_id[2:]}, timeout=60)
            u = (r or {}).get("url") or ""
            if not u:
                return {"parse": 0, "msg": (r or {}).get("message") or "观影线路播放地址获取失败"}
            return {"parse": 0, "url": u, "header": (r.get("header") or {})}
        if flag == "直连":
            return {"parse": 0, "url": play_id}
        if flag == "嗅探":
            return {"parse": 1, "url": play_id}
        if flag == "解析":
            return {"parse": 2, "jx": 1, "url": play_id}
        if play_id.startswith("http"):
            if re.search(r"https?://pan\.quark\.cn/s/", play_id):
                try:
                    items = self.quark.list_videos(play_id)
                except Exception:
                    items = []
                if items:
                    it = items[0]
                    return self._quark_play(it["pwd_id"], it["fid"], it["share_fid_token"])
                return {"parse": 0, "msg": "夸克分享解析失败，请重试"}
            return {"parse": 0, "msg": "仅支持夸克分享免登播放"}
        if play_id.endswith(".htm") or "分享$" in flag + play_id or play_id == "none":
            return {"parse": 0, "msg": "该分享解析失败或未找到可用夸克链接，请重试或换线路"}
        if play_id.startswith("Q~"):
            try:
                rest = play_id[2:]
                head, pwd_id, fid_token = rest.rsplit("+", 2)
                fname, fid = head.split("__", 1) if "__" in head else ("", head)
                rst = self._quark_play(pwd_id, fid, fid_token, fname)
                if rst.get("url"):
                    return rst
                return {"parse": 0, "msg": "夸克线路获取失败，请重试或换集"}
            except Exception as e:
                return {"parse": 0, "msg": f"夸克解析失败: {e}"}
        if play_id.startswith("U~"):
            try:
                rest = play_id[2:]
                head, pwd_id, fid_token = rest.rsplit("+", 2)
                fname, fid = head.split("__", 1) if "__" in head else ("", head)
                rst = self._uc_play(pwd_id, fid, fid_token, fname)
                if rst.get("url"):
                    return rst
                return {"parse": 0, "msg": rst.get("msg") or "UC 线路获取失败，换集或换站"}
            except Exception as e:
                return {"parse": 0, "msg": f"UC 解析失败: {e}"}
        if play_id.startswith("Q3~"):
            try:
                d = json.loads(base64.b64decode(play_id[3:]).decode("utf-8"))
                return self._pan115_play(None, d)
            except Exception as e:
                return {"parse": 0, "msg": f"115 解析失败: {e}"}
        return {"parse": 0, "msg": "无法识别的播放地址"}

