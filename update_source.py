"""抓取各应用官方下载源，生成 Obtainium 自定义源页面。

设计要点（改动见 README 的「版本策略」一节）：

- 每个抓取线程使用独立的 requests.Session；网络等待期间不持锁，也不跨线程
  共享可变 Session 状态。
- 重试与退避由 get_with_retry 的循环统一负责（Session 不开启 urllib3 自动
  重试）；每次尝试前检查本轮总预算，并按剩余时间收紧请求超时。
- 每个来源都有独立截止时间；整轮预算耗尽后 fetch_all 不再等待仍在运行的
  工作线程，单个来源卡住不会拖慢整轮。
- 抓取成功但版本、链接、参考标识和日期都没变时，沿用原来的抓取时间；
  状态文件的 updated_at 也只在内容变化时刷新，避免纯时间戳的每日提交。
- 页面按「尽力而为」发布：某个来源失败时，沿用上一次成功抓到的值并在页面
  上标注，而不是让九个应用一起停在旧版本。
- 退出码区分故障等级：0 全部成功，1 有来源降级但页面已更新，2 无法生成页面，
  3 表示命令行遇到未预期异常（编排层据此避免提交可能不完整的结果）。
- 本地运行时默认只打印结果，不写文件；加 --write 或运行在 GitHub Actions
  中才写入输出文件。
"""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Callable, Mapping, Sequence
from urllib.parse import urlencode

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": USER_AGENT}

DEFAULT_TIMEOUT = 10
DEFAULT_RETRIES = 3
DEFAULT_JOBS = 8
# 这些接口在 GitHub 运行器上时快时慢，历史观测横跨 13 秒到 191 秒：
# 预算只用于兜住「真的卡死」，必须明显高于最慢的正常运行。
DEFAULT_BUDGET = 180
MAX_BUDGET = 600
# 主抓取完成后再独立给官方公告补抓的预算，避免拖长整轮等待。
ANNOUNCEMENT_BUDGET = 30
BACKOFF_BASE = 1.5
BACKOFF_MAX = 8
RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})

DEFAULT_OUTPUT = "index.html"
DEFAULT_STATE = "sources-last-good.json"
DEFAULT_STATUS = "sources-status.json"

# 退出码：0 正常，1 有来源降级（页面仍是本次生成的），2 无法生成页面
EXIT_OK = 0
EXIT_DEGRADED = 1
EXIT_FAILED = 2
# 3 只用于命令行入口捕获到未预期的异常，和正常的「降级」退出码 1 区分开。
EXIT_ERROR = 3

CACHE_DIRS = ("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache")

# 版本号格式白名单：宁可明确报失败，也不把残缺值写进页面
ANCHORED_VERSION_PATTERNS = {
    "原神": r"\d+\.\d+\.\d+",
    "云·原神": r"\d+\.\d+\.\d+",
    "云·星穹铁道": r"\d+\.\d+\.\d+",
    "云·绝区零": r"\d+(\.\d+){0,2}",
    "植物大战僵尸2": r"\d+\.\d+\.\d+",
    "TapTap": r"\d+\.\d+\.\d+-rel#\d+",
    "好游快爆": r"\d+\.\d+\.\d+\.\d+",
}

PAGE_TEMPLATE = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body>
    <h2>我的专属下载源</h2>
{lines}
</body>
</html>
"""

PAGE_LINE_PATTERN = re.compile(
    r"<p\b[^>]*>\s*(?P<name>[^:<]*?):\s*"
    r"<a href=\"(?P<url>[^\"]*)\">v(?P<version>[^<]*)</a>"
    r"\s*\((?P<reference_label>[^:：]*)[:：]\s*(?P<reference>[^)]*)\)"
    r"(?:\s*发行[:：]\s*(?P<released_at>\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2})?))?"
    r"(?:\s*构建[:：]\s*(?P<built_at>\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2})?))?"
    # 降级行末尾会带一个 <span class="stale">…</span>；旧页面也可能没有该标记。
    r"(?P<stale>(?:\s*<span class=\"stale\">[^<]*</span>)?[^<]*)</p>",
    re.DOTALL,
)
PAGE_SOURCE_PATTERN = re.compile(r'<p\b[^>]*data-source="(?P<source>[^"]*)"[^>]*>')
PAGE_FETCHED_PATTERN = re.compile(r'data-fetched-at="(?P<fetched>[^"]*)"')
APK_NAME_PATTERN = re.compile(r"^[^/?#]+\.apk$", re.IGNORECASE)

# 发行日期只能从部分来源的链接里直接取到：
#   米哈游系：下载地址里的 14 位构建时间戳，如 /20260915143557_xxxx/
#   好游快爆：文件名里的 8 位日期，如 HYKB15820420260819wap1.apk
MIHOYO_RELEASE_PATTERN = re.compile(
    r"/(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})"
    r"(?P<hour>\d{2})(?P<minute>\d{2})(?P<second>\d{2})_[A-Za-z0-9]+"
)
KUAIBAO_RELEASE_PATTERN = re.compile(
    r"HYKB\d{6}(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})"
)


class MissingLocationError(RuntimeError):
    """响应缺少 Location 跳转链接。"""


class SourceTimeoutError(RuntimeError):
    """来源超出本轮总预算。"""


@dataclass(frozen=True)
class SourceResult:
    """单个应用的抓取结果。"""

    name: str
    ok: bool
    version: str = ""
    url: str = ""
    reference: str = ""
    reference_label: str = "文件名参考"
    fetched_at: str = ""
    # 官方发行时间（ISO 8601）：来自公告接口或更新日志
    released_at: str = ""
    # 安装包构建/上传时间（ISO 8601）：来自下载链接里的时间戳
    built_at: str = ""
    stale: bool = False
    duration_ms: int = 0
    message: str = ""


@dataclass(frozen=True)
class RedirectSource:
    """通过 302 跳转获取下载地址的来源。"""

    name: str
    api: str
    version_pattern: str = r"_([a-zA-Z0-9\.\-]+)\.apk"
    version_transform: Callable[[str], str] | None = None
    url_override: str | None = None
    version_validate: str | None = None
    reference_label: str = "文件名参考"
    # 仅在确有不兼容的老站点上显式关闭；关闭时每次都会打印告警
    verify: bool = True
    retries: int = DEFAULT_RETRIES
    # 对应官方公告的游戏标识；有值时会去抓「版本更新说明」的发布时间
    announcement_game: str | None = None


REDIRECT_SOURCES = (
    RedirectSource(
        "原神",
        "https://ys-api.mihoyo.com/event/download_porter/link/ys_cn/official/android_default",
        announcement_game="hk4e",
    ),
    RedirectSource(
        "云·原神",
        "https://api-takumi.mihoyo.com/event/download_porter/link/clgm_cn/official/android_web",
        announcement_game="hk4e",
    ),
    RedirectSource(
        "云·星穹铁道",
        "https://act-api-takumi.mihoyo.com/event/download_porter/link/clgm_hkrpg-cn/official/android_default",
        announcement_game="hkrpg",
    ),
    RedirectSource(
        "云·绝区零",
        "https://act-api-takumi.mihoyo.com/event/download_porter/link/clgm_nap-cn/official/android_cloudgame",
        announcement_game="nap",
    ),
    RedirectSource(
        "植物大战僵尸2",
        "https://pvz2download.ditwan.cn/download-service/baokai",
        version_pattern=r"baokai_([\d\.]+)_",
    ),
    RedirectSource(
        "TapTap",
        "https://d.taptap.cn/latest/seo-bing",
        version_transform=lambda version: version.replace("-rel.", "-rel#"),
        url_override="https://d.taptap.cn/latest/seo-bing#taptap_fake.apk",
    ),
)

MIYOUSHE_API = (
    "https://bbs-api.miyoushe.com/misc/wapi/getLatestPkgVer?channel=miyousheluodi"
)
MIYOUSHE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.miyoushe.com/",
}

KUAIBAO_API = "https://d.3839.com/Cj"

# 官方公告接口：getAnnList 不需要签名，直接返回各分类的公告列表。
# timezone 字段为 8，即公告时间都是北京时间。
ANNOUNCEMENT_SOURCES = {
    "hk4e": {
        "api": "https://hk4e-api.mihoyo.com/common/hk4e_cn/announcement/api/getAnnList",
        "params": {
            "game": "hk4e",
            "game_biz": "hk4e_cn",
            "lang": "zh-cn",
            "bundle_id": "hk4e_cn",
            "platform": "pc",
            "region": "cn_gf01",
            "level": "60",
            "uid": "100000000",
        },
    },
    "hkrpg": {
        "api": "https://hkrpg-api.mihoyo.com/common/hkrpg_cn/announcement/api/getAnnList",
        "params": {
            "game": "hkrpg",
            "game_biz": "hkrpg_cn",
            "lang": "zh-cn",
            "bundle_id": "hkrpg_cn",
            "platform": "pc",
            "region": "prod_gf_cn",
            "level": "70",
            "uid": "100000000",
        },
    },
    "nap": {
        "api": "https://announcement-api.mihoyo.com/common/nap_cn/announcement/api/getAnnList",
        "params": {
            "game": "nap",
            "game_biz": "nap_cn",
            "lang": "zh-cn",
            "bundle_id": "nap_cn",
            "platform": "pc",
            "region": "prod_gf_cn",
            "level": "60",
            "uid": "100000000",
        },
    },
}

CHELPER_CHANGELOG_URL = "https://www.yanceymc.cn/api/chelper/CHANGELOG.md"
CHELPER_RELEASE_NOTES_URL = "https://www.yanceymc.cn/chelper_doc/chelper-release-notes"
CHELPER_DOWNLOAD_URL = "https://www.yanceymc.cn/api/chelper/CHelper-latest.apk"

CHELPER_VERSION_LINE = re.compile(
    r"^[vV]?(?P<version>\d+\.\d+\.\d+)"
    r"(?:[ \t]+(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2}))?",
    re.MULTILINE,
)
VERSION_IN_HEADING = re.compile(r"<h[1-3][^>]*>\s*[vV]?(\d+\.\d+\.\d+)")
VERSION_ANYWHERE = re.compile(r"[vV](\d+\.\d+\.\d+)")


def empty_state() -> dict:
    """last-good 状态文件的空结构。"""
    return {"_version": 2, "updated_at": "", "entries": {}}


class ThreadLocalSession:
    """按线程懒创建一个独立的 requests.Session。

    requests.Session 及其 urllib3 连接池不保证跨线程安全。共享一个 Session
    时只能用锁保护整个请求，连网络等待也会被串行化；让每个工作线程持有
    自己的 Session，既不需要长锁，也不会共享可变状态。
    """

    def __init__(self, session_factory: Callable[[], requests.Session]) -> None:
        self._session_factory = session_factory
        self._local = threading.local()

    def get_session(self) -> requests.Session:
        """返回当前线程专属的 Session，首次调用时创建。"""
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._session_factory()
            self._local.session = session
        return session

    def get(self, *args, **kwargs):
        return self.get_session().get(*args, **kwargs)


def build_session(pool_size: int = 1, max_retries: int = 0) -> requests.Session:
    """构造 requests.Session；默认不包含 urllib3 的自动重试。

    urllib3 的 Retry(total=1) 表示「失败后再自动重试 1 次」，不是不重试。
    重试统一由 get_with_retry 的循环负责，这样每次尝试前都能检查总预算。
    max_retries 只留给确实需要客户端内重试的调用方，抓取路径始终用 0。
    """
    retry = Retry(
        total=max_retries,
        connect=max_retries,
        read=max_retries,
        status=max_retries,
        other=0,
        backoff_factor=BACKOFF_BASE,
        backoff_max=BACKOFF_MAX,
        status_forcelist=sorted(RETRYABLE_STATUS_CODES),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=pool_size, pool_maxsize=pool_size)

    session = requests.Session()
    session.headers.update(HEADERS)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


# 每个抓取线程各自懒创建一个单连接 Session。SESSION 只是线程本地会话的
# 分发器，不包含锁；重试一律由 get_with_retry 的循环负责。
SESSION = ThreadLocalSession(build_session)

_deadline_state = threading.local()


def set_active_deadline(deadline: float | None) -> None:
    _deadline_state.deadline = deadline


def active_deadline() -> float | None:
    """当前线程的抓取截止时间；没有预算时返回 None。"""
    return getattr(_deadline_state, "deadline", None)


def remaining_budget(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return deadline - time.monotonic()


def default_backoff(attempt: int) -> float:
    """循环内两次尝试之间的等待（与 Session 策略使用同一组参数）。"""
    return get_retry_delay(attempt, None)


def is_retryable_error(error: Exception) -> bool:
    """只有网络抖动与可重试状态码才值得再试一次；4xx 契约错误立刻失败。

    会话级 SSL 错误也不在这里重试：调用方（例如 CHelper）可能要用
    关闭校验的方式降级，先重试三次只会白等。
    """
    if isinstance(error, requests.exceptions.SSLError):
        return False
    if isinstance(error, requests.exceptions.HTTPError):
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", None)
        return status in RETRYABLE_STATUS_CODES
    return isinstance(error, requests.exceptions.RequestException)


def get_retry_delay(attempt, response=None, base_delay=BACKOFF_BASE, max_delay=BACKOFF_MAX):
    """退避时长。response 可能没有 headers（例如无响应的 HTTPError）。"""
    headers = getattr(response, "headers", None) or {}
    retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return min(float(retry_after), max_delay)
        except (TypeError, ValueError):
            # HTTP-date 形式的 Retry-After 交给指数退避
            pass

    delay = min(base_delay * (2 ** attempt), max_delay)
    return delay + random.uniform(0, 0.5)


def get_with_retry(
    name,
    url,
    *,
    request_headers=None,
    timeout=DEFAULT_TIMEOUT,
    max_retries=DEFAULT_RETRIES,
    allow_redirects=True,
    verify=True,
    require_location=False,
    session=None,
):
    """带重试的 GET，并在两次尝试之间检查本轮总预算。

    - 默认 Session 不开启 urllib3 自动重试：重试由这里的循环负责，这样预算
      一旦耗尽就会立刻收手，也让 max_retries 在任何调用方式下都真实生效。
    - 每次请求的 timeout 都会按剩余预算收紧，避免大 timeout 越过本轮截止时间。
    - 响应缺少 Location 属于业务判据，直接判失败，不再白白重试三次。
    """
    deadline = active_deadline()
    if session is None:
        session = SESSION

    attempts = max(1, max_retries)
    last_error: Exception | None = None

    for attempt in range(attempts):
        request_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SourceTimeoutError(f"{name} 超出本轮总预算")
            if isinstance(timeout, tuple):
                request_timeout = tuple(
                    min(part, remaining) if part is not None else remaining
                    for part in timeout
                )
            else:
                request_timeout = remaining if timeout is None else min(timeout, remaining)

        try:
            res = session.get(
                url,
                headers=request_headers or HEADERS,
                allow_redirects=allow_redirects,
                timeout=request_timeout,
                verify=verify,
            )
            res.raise_for_status()

            if require_location and not res.headers.get("Location"):
                raise MissingLocationError(f"{name} 响应缺少 Location 跳转链接")

            return res
        except MissingLocationError:
            raise
        except requests.exceptions.HTTPError as e:
            if not is_retryable_error(e):
                raise
            last_error = e
        except requests.exceptions.RequestException as e:
            if not is_retryable_error(e):
                raise
            last_error = e

        if attempt == attempts - 1:
            break
        delay = default_backoff(attempt)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SourceTimeoutError(f"{name} 超出本轮总预算")
            delay = min(delay, remaining)
        time.sleep(delay)

    raise last_error if last_error is not None else RuntimeError(f"{name} 请求失败")


def fetch_page(url, *, name="来源", request_headers=None, timeout=DEFAULT_TIMEOUT,
               max_retries=DEFAULT_RETRIES, verify=True):
    """抓取页面并返回 UTF-8 文本。

    HTTPS 证书校验失败时直接抛出 SSLError，由来源抓取函数记为失败并沿用
    上次成功值；不会自动关闭证书校验后重试。
    """
    res = get_with_retry(
        name,
        url,
        request_headers=request_headers,
        timeout=timeout,
        max_retries=max_retries,
        verify=verify,
    )
    res.encoding = "utf-8"
    return res.text


def parse_chelper_changelog(markdown_text: str) -> str | None:
    """从 CHANGELOG.md 里取最新版本号。"""
    match = CHELPER_VERSION_LINE.search(markdown_text)
    return match.group("version") if match else None


def parse_chelper_release_date(markdown_text: str) -> str:
    """取最新版本那一行的日期，形如 `v26.1.0 20260828`。

    只认第一个版本行：如果最新版没有写日期、旧版本写了，不能把旧日期套到
    最新版上。
    """
    match = CHELPER_VERSION_LINE.search(markdown_text)
    if not match or not match.group("year"):
        return ""

    parts = match.groupdict()
    return f"{parts['year']}-{parts['month']}-{parts['day']}"


def parse_chelper_release_notes(page_text: str) -> str | None:
    """兜底方案：从更新日志页静态 HTML 的正文里取版本号。"""
    body = page_text.split("</head>")[-1]
    match = VERSION_IN_HEADING.search(body) or VERSION_ANYWHERE.search(body)
    return match.group(1) if match else None


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def valid_version(version, pattern: str) -> bool:
    """严格匹配：模式必须覆盖整个字符串，避免残缺版本号被当成有效值。"""
    if not version:
        return False
    return re.fullmatch(f"(?:{pattern})", version) is not None


def mihoyo_released_at(url: str) -> str:
    """从米哈游下载地址里取构建时间戳，按北京时间转成 ISO 8601。"""
    match = MIHOYO_RELEASE_PATTERN.search(url)
    if not match:
        return ""

    parts = match.groupdict()
    return (
        f"{parts['year']}-{parts['month']}-{parts['day']}"
        f"T{parts['hour']}:{parts['minute']}:{parts['second']}+08:00"
    )


def kuaibao_released_at(filename: str) -> str:
    """从好游快爆文件名里取日期，返回 YYYY-MM-DD。"""
    match = KUAIBAO_RELEASE_PATTERN.search(filename)
    if not match:
        return ""

    parts = match.groupdict()
    return f"{parts['year']}-{parts['month']}-{parts['day']}"


def released_date(value: str) -> str:
    """取 ISO 字符串的日期部分，用于页面展示。"""
    return value[:10] if value else ""


def released_time(value: str) -> str:
    """取 ISO 字符串里的 HH:MM:SS；只有日期时返回空。"""
    if len(value) >= 19 and value[10] in ("T", " "):
        return value[11:19]
    return ""


def format_moment(value: str) -> str:
    """把 ISO 字符串格式化成 `YYYY-MM-DD HH:MM:SS` 或 `YYYY-MM-DD`。"""
    date = released_date(value)
    clock = released_time(value)
    return f"{date} {clock}" if date and clock else date


_official_release_cache: dict[tuple[str, str], str] = {}
_official_release_lock = threading.Lock()


def parse_announcement_release(payload: Mapping, short_version: str) -> str:
    """从公告接口的 data 里找「短版本号 + 更新说明/更新公告」的发布时间。"""
    timezone_value = payload.get("timezone")
    try:
        offset_hours = int(timezone_value)
    except (TypeError, ValueError):
        offset_hours = 8
    offset = f"{offset_hours:+03d}:00"

    for category in payload.get("list") or []:
        for item in category.get("list") or []:
            title = re.sub(r"<[^>]+>", "", str(item.get("title") or ""))
            # 版本号左侧不能紧挨数字或点、右侧不能紧挨数字，避免 7.1 命中
            # 17.1；同时允许公告标题写完整版本号（如 7.1.0）。
            version_pattern = rf"(?<![\d.]){re.escape(short_version)}(?!\d)"
            if re.search(version_pattern, title) is None:
                continue
            if "更新说明" not in title and "更新公告" not in title:
                continue
            start = str(item.get("start_time") or "")
            if start:
                return start.replace(" ", "T") + offset
    return ""


def fetch_official_release_at(game: str, version: str) -> str:
    """抓官方公告里的版本更新时间；失败或找不到时返回空。

    只在主抓取完成后 best-effort 调用：公告接口慢或不可达时，
    只丢发行时间，绝不影响链接与版本。
    """
    short_version = ".".join(version.split(".")[:2])
    key = (game, short_version)
    with _official_release_lock:
        if key in _official_release_cache:
            return _official_release_cache[key]

    spec = ANNOUNCEMENT_SOURCES.get(game)
    result = ""
    fetched = False
    if spec is not None:
        url = spec["api"] + "?" + urlencode(spec["params"])
        try:
            res = get_with_retry(f"{game} 公告", url, timeout=8, max_retries=1)
            payload = (res.json() or {}).get("data") or {}
            result = parse_announcement_release(payload, short_version)
            fetched = True
        except Exception as e:  # 公告接口不可用时只保留构建时间
            print(f"警告: {game} 更新公告抓取失败: {e}")

    # 请求失败不缓存，否则共享同一公告的第二个来源（例如原神失败后的云·原神）
    # 会直接拿到空值，连补抓的机会都没有。成功但没找到匹配公告才值得缓存。
    if fetched:
        with _official_release_lock:
            _official_release_cache[key] = result
    return result


def attach_official_releases(
    results: Sequence[SourceResult], *, budget: float | None = None
) -> list[SourceResult]:
    """主抓取完成后，在独立预算内 best-effort 补上米哈游系的官方发行时间。"""
    specs = {spec.name: spec for spec in REDIRECT_SOURCES}
    updated: list[SourceResult] = []
    previous_deadline = active_deadline()
    if budget is not None:
        set_active_deadline(time.monotonic() + max(0.0, float(budget)))
    try:
        for result in results:
            spec = specs.get(result.name)
            if not result.ok or spec is None or not spec.announcement_game:
                updated.append(result)
                continue

            released = fetch_official_release_at(spec.announcement_game, result.version)
            updated.append(replace(result, released_at=released) if released else result)
        return updated
    finally:
        set_active_deadline(previous_deadline)


def fetch_miyoushe() -> SourceResult:
    name = "米游社"
    try:
        res = get_with_retry(name, MIYOUSHE_API, request_headers=MIYOUSHE_HEADERS)
        data = res.json()
        version = (data.get("data") or {}).get("version")
        if not version:
            return SourceResult(name=name, ok=False, message=f"{name} 响应异常: {data}")

        url = f"https://download-bbs.miyoushe.com/app/mihoyobbs_{version}_miyousheluodi.apk"
        return SourceResult(
            name=name,
            ok=True,
            version=version,
            url=url,
            reference="mihoyobbs",
            fetched_at=now_iso(),
            message=f"{name} 抓取成功: v{version}",
        )
    except (requests.exceptions.RequestException, SourceTimeoutError) as e:
        return SourceResult(name=name, ok=False, message=f"{name} 抓取报错: {e}")
    except Exception as e:
        return SourceResult(name=name, ok=False, message=f"{name} 数据解析报错: {e}")


def fetch_redirect_source(spec: RedirectSource) -> SourceResult:
    try:
        res = get_with_retry(
            spec.name,
            spec.api,
            allow_redirects=False,
            require_location=True,
            max_retries=spec.retries,
            verify=spec.verify,
        )
    except (requests.exceptions.RequestException, MissingLocationError, SourceTimeoutError) as e:
        return SourceResult(name=spec.name, ok=False, message=f"{spec.name} 抓取报错: {e}")

    real_url = res.headers["Location"]
    filename = real_url.split("/")[-1].split("?")[0]

    match = re.search(spec.version_pattern, real_url)
    if not match:
        return SourceResult(
            name=spec.name,
            ok=False,
            message=f"{spec.name} 版本号解析失败: {real_url}",
        )

    version = match.group(1)
    if spec.version_transform is not None:
        version = spec.version_transform(version)

    pattern = spec.version_validate or ANCHORED_VERSION_PATTERNS.get(spec.name)
    if pattern and not valid_version(version, pattern):
        return SourceResult(
            name=spec.name,
            ok=False,
            message=f"{spec.name} 版本号格式不符预期（{pattern}）: {version}",
        )

    built_at = mihoyo_released_at(real_url)

    return SourceResult(
        name=spec.name,
        ok=True,
        version=version,
        url=spec.url_override or real_url,
        reference=filename,
        reference_label=spec.reference_label,
        fetched_at=now_iso(),
        built_at=built_at,
        message=f"{spec.name} 抓取成功: v{version}",
    )


def fetch_kuaibao() -> SourceResult:
    name = "好游快爆"
    try:
        res = get_with_retry(name, KUAIBAO_API, allow_redirects=False, require_location=True)
    except (requests.exceptions.RequestException, MissingLocationError, SourceTimeoutError) as e:
        return SourceResult(name=name, ok=False, message=f"{name} 抓取报错: {e}")

    real_url = res.headers["Location"]
    filename = real_url.split("/")[-1].split("?")[0]

    match = re.search(r"HYKB(\d{6})", real_url)
    if not match:
        return SourceResult(
            name=name,
            ok=False,
            message=f"{name} 版本号解析失败: {real_url}",
        )

    # 文件名里的 HYKB 后 6 位数字还原成 x.y.z.build，便于 Obtainium 比较版本
    digits = match.group(1)
    version = f"{digits[0]}.{digits[1]}.{digits[2]}.{digits[3:]}"
    if not valid_version(version, ANCHORED_VERSION_PATTERNS[name]):
        return SourceResult(
            name=name,
            ok=False,
            message=f"{name} 版本号格式不符预期: {version}",
        )

    return SourceResult(
        name=name,
        ok=True,
        version=version,
        url=real_url,
        reference=filename,
        fetched_at=now_iso(),
        built_at=kuaibao_released_at(filename),
        message=f"{name} 抓取成功: v{version}",
    )


def fetch_chelper() -> SourceResult:
    name = "CHelper"
    try:
        changelog = fetch_page(
            CHELPER_CHANGELOG_URL,
            name="CHelper",
            timeout=15,
            max_retries=2,
        )

        version = parse_chelper_changelog(changelog)
        released_at = parse_chelper_release_date(changelog) if version else ""
        if not version:
            notes = fetch_page(
                CHELPER_RELEASE_NOTES_URL,
                name="CHelper",
                timeout=15,
                max_retries=2,
            )
            version = parse_chelper_release_notes(notes)

        if not version:
            return SourceResult(name=name, ok=False, message=f"{name} 版本号解析失败")

        return SourceResult(
            name=name,
            ok=True,
            version=version,
            url=CHELPER_DOWNLOAD_URL,
            reference="chelper",
            reference_label="识别标识",
            fetched_at=now_iso(),
            released_at=released_at,
            message=f"{name} 网页抓取成功: v{version}",
        )
    except Exception as e:
        return SourceResult(name=name, ok=False, message=f"{name} 网页抓取报错: {e}")


def build_sources() -> list[tuple[str, Callable[[], SourceResult]]]:
    """按页面输出顺序返回所有来源。"""
    sources: list[tuple[str, Callable[[], SourceResult]]] = [("米游社", fetch_miyoushe)]
    sources += [
        (spec.name, partial(fetch_redirect_source, spec)) for spec in REDIRECT_SOURCES
    ]
    sources.append(("好游快爆", fetch_kuaibao))
    sources.append(("CHelper", fetch_chelper))
    return sources


def _run_source(name: str, fetcher: Callable[[], SourceResult]) -> SourceResult:
    started = time.monotonic()
    try:
        result = fetcher()
    except Exception as e:
        # 单个来源的意外错误不应该影响其它来源
        result = SourceResult(name=name, ok=False, message=f"{name} 发生未知报错: {e}")
    return replace(result, duration_ms=int((time.monotonic() - started) * 1000))


def _run_with_deadline(name, fetcher, deadline_at):
    """把该来源的绝对截止时间放进线程局部，让本线程内的网络调用都能看到。"""
    set_active_deadline(deadline_at)
    try:
        return fetcher()
    finally:
        set_active_deadline(None)


def fetch_all(jobs: int = DEFAULT_JOBS, deadline: float = DEFAULT_BUDGET) -> list[SourceResult]:
    """并发抓取全部来源；返回顺序与 build_sources 一致，永不抛出。

    绝对截止时间直接传给每个工作线程，不依赖 ContextVar 的隐式继承。
    到达整轮预算后不再等待仍在运行的线程：它们会在下一次预算检查或收紧后的
    请求超时处自行退出，本函数只负责把未完成者记为失败并返回。
    """
    sources = build_sources()
    workers = max(1, min(jobs, len(sources)))
    started = time.monotonic()
    budget = max(0.0, float(deadline))
    deadline_at = started + budget
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fetch")

    try:
        futures = [
            (
                name,
                pool.submit(
                    _run_source,
                    name,
                    partial(_run_with_deadline, name, fetcher, deadline_at),
                ),
            )
            for name, fetcher in sources
        ]
        done, _ = wait([future for _, future in futures], timeout=budget)

        results = []
        for name, future in futures:
            if future not in done:
                future.cancel()
                results.append(
                    SourceResult(
                        name=name,
                        ok=False,
                        message=f"{name} 超过 {budget:g} 秒预算，未完成",
                    )
                )
                continue
            try:
                results.append(future.result())
            except Exception as e:
                results.append(SourceResult(name=name, ok=False, message=f"{name} 发生未知报错: {e}"))
        return results
    finally:
        # 不能用 with / shutdown(wait=True)：那会等慢线程跑完，整个预算也就失效了。
        pool.shutdown(wait=False, cancel_futures=True)


def describe_fetched_at(value: str) -> str:
    """把抓取时间写成人类可读的形式；拿不到时间时返回固定说明。"""
    if not value:
        return "上次成功值"
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return value
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone()
    return stamp.strftime("%Y-%m-%d %H:%M")


def latest_fetched_at(results: Sequence[SourceResult]) -> str:
    """返回结果中最近一次实质更新的时间，用于稳定的降级页同步时间。"""
    stamps: list[tuple[datetime, str]] = []
    for result in results:
        value = result.fetched_at
        if not value:
            continue
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        stamps.append((stamp, value))
    return max(stamps, key=lambda item: item[0])[1] if stamps else ""


def render_line(result: SourceResult) -> str:
    name = html.escape(result.name)
    url = html.escape(result.url, quote=True)
    version = html.escape(result.version)
    reference = html.escape(result.reference)
    reference_label = html.escape(result.reference_label)
    source = html.escape(result.name, quote=True)
    fetched_at = html.escape(result.fetched_at, quote=True)
    stamps = []
    released = format_moment(result.released_at)
    built = format_moment(result.built_at)
    if released:
        stamps.append(f"发行: {released}")
    if built:
        stamps.append(f"构建: {built}")
    # 日期必须是可见文本：Obtainium 只在元素文本里找，读不到属性
    release_text = (" " + " ".join(html.escape(s) for s in stamps)) if stamps else ""
    stale = (
        f' <span class="stale">[沿用 {html.escape(describe_fetched_at(result.fetched_at))}]</span>'
        if result.stale
        else ""
    )
    return (
        f'    <p data-source="{source}" data-fetched-at="{fetched_at}">{name}: '
        f'<a href="{url}">v{version}</a> '
        f"({reference_label}: {reference}){release_text}{stale}</p>"
    )


def render_header(results: Sequence[SourceResult], generated_at: str = "") -> str:
    """只在确有降级时输出一行统计，全部成功时页面结构与旧版完全一致。"""
    stale = [r.name for r in results if r.stale]
    if not stale:
        return ""

    stamp = generated_at or now_iso()
    return (
        f"    <p>同步时间：{html.escape(stamp)}，"
        f"{len(stale)} 个来源沿用上次成功值：{html.escape('、'.join(stale))}</p>"
    )


def render_page(results: Sequence[SourceResult], generated_at: str = "") -> str:
    header = render_header(results, generated_at)
    if header:
        header += "\n"
    lines = "".join(f"{render_line(result)}\n" for result in results if result.ok)
    return PAGE_TEMPLATE.format(lines=header + lines)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="抓取应用下载源并生成 Obtainium 自定义源页面")
    parser.add_argument(
        "--write",
        action="store_true",
        help="允许写入输出文件，本地不加此参数时只打印结果",
    )
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help=f"输出文件路径，默认 {DEFAULT_OUTPUT}")
    parser.add_argument(
        "--state",
        default=DEFAULT_STATE,
        help=f"上次成功结果的记录文件，默认 {DEFAULT_STATE}",
    )
    parser.add_argument(
        "--status",
        default=DEFAULT_STATUS,
        help=f"本轮结果快照（供 CI 生成摘要），默认 {DEFAULT_STATUS}",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=DEFAULT_JOBS,
        help=f"并发抓取线程数，默认 {DEFAULT_JOBS}",
    )
    parser.add_argument(
        "--budget",
        type=float,
        default=DEFAULT_BUDGET,
        help=f"整轮抓取总预算（秒），默认 {DEFAULT_BUDGET}",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="任一来源失败都返回 2（旧的「一坏全停」语义）",
    )
    parser.add_argument(
        "--no-cleanup",
        action="store_true",
        help="不清理缓存目录，便于本地反复运行与测试",
    )
    return parser.parse_args(argv)


def write_allowed(args: argparse.Namespace) -> bool:
    return args.write or os.environ.get("GITHUB_ACTIONS") == "true"


def cleanup_caches(base_dir: Path) -> list[str]:
    removed = []
    for name in CACHE_DIRS:
        path = base_dir / name
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            removed.append(name)
    return removed


def normalize_budget(value: float) -> float:
    if value <= 0:
        raise ValueError("--budget 必须是正数")
    return min(float(value), float(MAX_BUDGET))


def normalize_jobs(value: int) -> int:
    return max(1, int(value))


def write_page(output: Path, content: str) -> None:
    """Create parent directories and atomically replace the output file."""
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None

    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=output.parent,
            prefix=f".{output.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
            temporary_path = Path(temporary_file.name)

        temporary_path.replace(output)
    except Exception:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def load_state(path: Path) -> dict:
    """读取 last-good 状态；缺失或损坏都当作「没有历史」处理。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return empty_state()

    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        print(f"警告: {path} 不是合法 JSON，按无历史记录处理")
        return empty_state()

    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        print(f"警告: {path} 结构不符，按无历史记录处理")
        return empty_state()

    state = empty_state()
    state["updated_at"] = str(data.get("updated_at") or "")
    try:
        schema_version = int(data.get("_version", 1))
    except (TypeError, ValueError):
        schema_version = 1

    for name, entry in data["entries"].items():
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "")
        version = str(entry.get("version") or "")
        if not url or not version:
            continue

        released_at = str(entry.get("released_at") or "")
        built_at = str(entry.get("built_at") or "")
        # v1 只有 released_at，且存的是构建时间；迁移到 v2 的 built_at
        if schema_version < 2 and not built_at and released_at:
            built_at, released_at = released_at, ""

        state["entries"][str(name)] = {
            "version": version,
            "url": url,
            "reference": str(entry.get("reference") or ""),
            "reference_label": str(entry.get("reference_label") or "文件名参考"),
            "fetched_at": str(entry.get("fetched_at") or ""),
            "released_at": released_at,
            "built_at": built_at,
        }
    return state


def reference_from_url(url: str) -> str:
    """从直链里推断用于 Obtainium 识别的文件名。"""
    candidate = url.split("?")[0].split("#")[0].rstrip("/").split("/")[-1]
    return candidate if APK_NAME_PATTERN.match(candidate) else ""


def parse_page_entries(page_text: str) -> dict:
    """从已有页面反推上次成功值，作为状态文件丢失时的兜底。

    同时兼容没有 data-* 属性的旧页面：那种情况下名称取自标签文本，
    fetched_at 留空（后续会显示为「同步时间」为生成时刻）。
    """
    entries = {}
    for chunk in page_text.split("<p")[1:]:
        match = PAGE_LINE_PATTERN.search("<p" + chunk)
        if not match:
            continue

        source_match = PAGE_SOURCE_PATTERN.search("<p" + chunk)
        if source_match:
            name = html.unescape(source_match.group("source"))
        else:
            name = html.unescape(match.group("name")).strip()

        fetched_match = PAGE_FETCHED_PATTERN.search("<p" + chunk)
        url = html.unescape(match.group("url"))
        reference = html.unescape(match.group("reference"))

        entries[name] = {
            "version": html.unescape(match.group("version")),
            "url": url,
            # 页面上写的识别标识就是抓取时的原值，优先保留；URL 只作兜底
            "reference": reference or reference_from_url(url),
            "reference_label": html.unescape(match.group("reference_label")) or "文件名参考",
            "fetched_at": html.unescape(fetched_match.group("fetched")) if fetched_match else "",
            "released_at": html.unescape(match.group("released_at") or ""),
            "built_at": html.unescape(match.group("built_at") or ""),
        }
    return entries


def fallback_state(state: Mapping, merged: Sequence[SourceResult]) -> dict:
    entries = {
        result.name: {
            "version": result.version,
            "url": result.url,
            "reference": result.reference,
            "reference_label": result.reference_label,
            "fetched_at": result.fetched_at,
            "released_at": result.released_at,
            "built_at": result.built_at,
        }
        for result in merged
        if result.ok
    }
    previous_entries = state.get("entries") or {}
    previous_updated_at = str(state.get("updated_at") or "")
    if entries == previous_entries and previous_updated_at:
        updated_at = previous_updated_at
    else:
        updated_at = now_iso()
    return {
        "_version": 2,
        "updated_at": updated_at,
        "entries": entries,
    }


STATE_COMPARE_FIELDS = (
    "version",
    "url",
    "reference",
    "reference_label",
    "released_at",
    "built_at",
)


def _matches_stored_result(result: SourceResult, entry: Mapping) -> bool:
    """判断本轮成功结果是否与历史条目在所有实质字段上完全一致。"""
    return all(str(entry.get(field) or "") == getattr(result, field) for field in STATE_COMPARE_FIELDS)


def merge_with_last_good(
    results: Sequence[SourceResult],
    state: Mapping,
) -> tuple[list[SourceResult], list[str]]:
    """抓取失败的来源沿用上次成功值；返回 (合并结果, 沿用者名单)。"""
    entries = state.get("entries") or {}
    merged: list[SourceResult] = []
    stale: list[str] = []

    for result in results:
        if result.ok:
            # 公告接口偶发失败时，同一版本沿用状态文件里的发行/构建时间，
            # 避免页面因为一次网络抖动而丢掉日期；版本不同则不沿用。
            entry = entries.get(result.name)
            if isinstance(entry, Mapping) and str(entry.get("version") or "") == result.version:
                patches = {}
                if not result.released_at and entry.get("released_at"):
                    patches["released_at"] = str(entry["released_at"])
                if not result.built_at and entry.get("built_at"):
                    patches["built_at"] = str(entry["built_at"])
                if patches:
                    result = replace(result, **patches)
            # 只刷新实质字段；没有变化就保留上次的 fetched_at，避免每天仅因
            # 时间戳变化而改写页面。旧条目没有时间戳时则补写本轮时间。
            if (
                isinstance(entry, Mapping)
                and entry.get("fetched_at")
                and _matches_stored_result(result, entry)
            ):
                result = replace(result, fetched_at=str(entry["fetched_at"]))
            merged.append(replace(result, stale=False))
            continue

        entry = entries.get(result.name)
        if not isinstance(entry, Mapping) or not entry.get("url") or not entry.get("version"):
            continue

        stale.append(result.name)
        merged.append(
            SourceResult(
                name=result.name,
                ok=True,
                version=str(entry["version"]),
                url=str(entry["url"]),
                reference=str(entry.get("reference") or ""),
                reference_label=str(entry.get("reference_label") or "文件名参考"),
                fetched_at=str(entry.get("fetched_at") or ""),
                released_at=str(entry.get("released_at") or ""),
                built_at=str(entry.get("built_at") or ""),
                stale=True,
                message=f"{result.name} 本次抓取失败，沿用上次成功值 v{entry['version']}（{result.message}）",
            )
        )

    return merged, stale


def status_snapshot(
    results: Sequence[SourceResult],
    generated_at: str,
    published: bool,
    stale: Sequence[str] = (),
) -> dict:
    """本轮抓取结果的机器可读快照，供 CI 生成摘要，不参与页面渲染。

    记录的是原始抓取结果（不是合并后的页面内容）：`ok` 表示本轮是否抓取
    成功，`stale` 表示失败后是否沿用了上次成功值。这样既能看到哪个来源
    真的坏了，也能统计有多少来源在使用旧数据；耗时用于区分「接口慢」和
    「接口坏了」。
    """
    stale_names = set(stale)
    return {
        "_version": 1,
        "generated_at": generated_at,
        "published": published,
        "sources": [
            {
                "name": result.name,
                "ok": result.ok,
                "stale": result.name in stale_names,
                "version": result.version,
                "url": result.url,
                "released_at": result.released_at,
                "built_at": result.built_at,
                "duration_ms": result.duration_ms,
                "message": result.message,
            }
            for result in results
        ],
    }


def run(args: argparse.Namespace) -> int:
    output = Path(args.output)
    state_path = Path(args.state)
    status_path = Path(args.status)

    results = fetch_all(jobs=normalize_jobs(args.jobs), deadline=normalize_budget(args.budget))
    # 公告接口只用来补「发行时间」，放在主抓取之后，失败也不影响链接与版本
    results = attach_official_releases(results, budget=ANNOUNCEMENT_BUDGET)
    for result in results:
        print(result.message)

    failures = [result for result in results if not result.ok]

    state = load_state(state_path)
    if not state["entries"]:
        try:
            state["entries"] = parse_page_entries(output.read_text(encoding="utf-8"))
        except OSError:
            pass

    merged, stale = merge_with_last_good(results, state)
    generated_at = now_iso()
    # 降级页顶部的“同步时间”取页面数据最近一次实质更新时刻；整轮都沿用
    # 历史值时它保持不变，持续故障期间就不会每天产生仅时间不同的提交。
    page_timestamp = latest_fetched_at(merged) or str(state.get("updated_at") or "") or generated_at

    if not merged:
        if write_allowed(args):
            write_page(
                status_path,
                json.dumps(
                    status_snapshot(results, generated_at, published=False, stale=stale),
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
            )
        print(
            f"本次有 {len(failures)} 个应用抓取失败，且没有可沿用的历史值，"
            f"保留上一次的 {output} 不生成新文件"
        )
        return EXIT_FAILED

    if not write_allowed(args):
        print(f"本地运行不生成 {output}（仅 GitHub Actions 自动更新或加 --write 参数时生成）")
        if failures or stale:
            return EXIT_FAILED if args.strict else EXIT_DEGRADED
        return EXIT_OK

    write_page(output, render_page(merged, page_timestamp))
    write_page(state_path, json.dumps(fallback_state(state, merged), ensure_ascii=False, indent=2) + "\n")
    write_page(
        status_path,
        json.dumps(
            status_snapshot(results, generated_at, published=True, stale=stale),
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )

    if stale:
        print(f"已生成 {output}（{len(stale)} 个来源沿用上次成功值：{'、'.join(stale)}）")
    else:
        print(f"已生成 {output}")

    if failures and not any(result.ok for result in results):
        # 最容易误判的一种情况：页面刚生成，其实一个来源都没抓到
        print(
            f"警告: 本轮 {len(failures)} 个来源全部抓取失败，"
            f"页面内容全部来自上一次成功值，没有任何新数据"
        )

    if stale or failures:
        on_page = {result.name for result in merged}
        missing = [result.name for result in results if not result.ok and result.name not in on_page]
        if missing:
            print(f"注意: {len(missing)} 个应用本次没有出现在页面上：{'、'.join(missing)}")
        return EXIT_FAILED if args.strict else EXIT_DEGRADED
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """纯入口：只解析参数并执行，不产生缓存目录副作用（方便测试与复用）。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):  # 非文本流或不可重配置时忽略
        pass

    return run(parse_args(argv))


def run_cli(argv: Sequence[str] | None = None) -> int:
    """命令行入口：执行后清理本地生成的缓存目录。

    单个来源的异常在 fetch_all 内已经被隔离；能走到这里的未预期异常说明
    程序本身坏了。用独立的退出码报告，避免与「有来源暂时降级」(1) 或
    「无可用数据」(2) 混淆，也避免编排层把它当作可提交的正常结果。
    """
    args = parse_args(argv)
    cleanup = not args.no_cleanup
    try:
        try:
            return run(args)
        except Exception as e:
            print(f"未预期异常: {e!r}", file=sys.stderr)
            traceback.print_exc()
            return EXIT_ERROR
    finally:
        if cleanup:
            for name in cleanup_caches(Path(__file__).resolve().parent):
                print(f"已清理缓存文件夹: {name}")


if __name__ == "__main__":
    sys.exit(run_cli())
