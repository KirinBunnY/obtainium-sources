"""update_source.py 的离线单元测试，不访问网络。"""

import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import update_source as us

class FakeResponse:
    def __init__(self, *, status_code=200, headers=None, payload=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"HTTP {self.status_code}", response=self
            )

    def json(self):
        if self._payload is None:
            raise ValueError("响应不是 JSON")
        return self._payload


class FakeSession:
    """替换共享 Session；记录收到的关键字参数，便于断言 verify/allow_redirects。"""

    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.fixture
def fake_session(monkeypatch):
    def install(response):
        session = FakeSession(response)
        monkeypatch.setattr(us, "SESSION", session)
        return session

    return install


def sample_result(name="米游社", version="2.115.0", url="https://example.com/a.apk"):
    return us.SourceResult(
        name=name,
        ok=True,
        version=version,
        url=url,
        reference="mihoyobbs",
        fetched_at="2026-09-12T06:30:00+08:00",
    )


def write_state(path, entries, updated_at="2026-09-10T06:30:00+08:00"):
    path.write_text(
        json.dumps(
            {"_version": 1, "updated_at": updated_at, "entries": entries},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def run_args(tmp_path, *extra):
    return [
        "--write",
        "--output",
        str(tmp_path / "index.html"),
        "--state",
        str(tmp_path / "state.json"),
        "--status",
        str(tmp_path / "status.json"),
        "--no-cleanup",
        *extra,
    ]


# --- 解析与渲染 ---------------------------------------------------------


def test_budget_timeout_is_reported_as_fetch_error_not_parse_error(monkeypatch):
    def raise_timeout(*args, **kwargs):
        raise us.SourceTimeoutError("超出本轮总预算")

    monkeypatch.setattr(us, "get_with_retry", raise_timeout)

    result = us.fetch_miyoushe()

    assert not result.ok
    assert "抓取报错" in result.message
    assert "超出本轮总预算" in result.message
    assert "未知报错" not in result.message
    assert "解析报错" not in result.message


def test_miyoushe_builds_download_url_from_api_version(monkeypatch):
    monkeypatch.setattr(
        us,
        "get_with_retry",
        lambda *args, **kwargs: FakeResponse(payload={"data": {"version": "2.115.0"}}),
    )

    result = us.fetch_miyoushe()

    assert result.ok
    assert result.url == (
        "https://download-bbs.miyoushe.com/app/mihoyobbs_2.115.0_miyousheluodi.apk"
    )
    assert result.reference == "mihoyobbs"


def test_miyoushe_empty_payload_is_failure(monkeypatch):
    monkeypatch.setattr(
        us,
        "get_with_retry",
        lambda *args, **kwargs: FakeResponse(payload={"data": None}),
    )

    result = us.fetch_miyoushe()

    assert not result.ok
    assert "响应异常" in result.message


def test_render_page_keeps_obtainium_compatible_layout():
    result = us.SourceResult(
        name="米游社",
        ok=True,
        version="2.115.0",
        url="https://example.com/mihoyobbs.apk",
        reference="mihoyobbs",
        fetched_at="2026-09-12T06:30:00+08:00",
    )

    assert us.render_page([result]) == (
        "<!DOCTYPE html>\n"
        "<html>\n"
        '<head><meta charset="utf-8"></head>\n'
        "<body>\n"
        "    <h2>我的专属下载源</h2>\n"
        '    <p data-source="米游社" data-fetched-at="2026-09-12T06:30:00+08:00">'
        '米游社: <a href="https://example.com/mihoyobbs.apk">v2.115.0</a> '
        "(文件名参考: mihoyobbs)</p>\n"
        "\n"
        "</body>\n"
        "</html>\n"
    )


def test_render_page_without_fallbacks_has_no_extra_header():
    page = us.render_page([sample_result()])

    assert "同步时间" not in page
    assert page.count("<p") == 1


def test_render_page_marks_and_summarizes_fallbacks():
    stale = us.SourceResult(
        name="原神",
        ok=True,
        version="7.0.0",
        url="https://example.com/yuanshen_7.0.0.apk",
        reference="yuanshen_7.0.0.apk",
        fetched_at="2026-09-10T06:30:00+08:00",
        stale=True,
    )

    page = us.render_page([sample_result(), stale], "2026-09-12T06:31:00+08:00")

    assert "同步时间：2026-09-12T06:31:00+08:00" in page
    assert "1 个来源沿用上次成功值：原神" in page
    expected_stale = us.describe_fetched_at("2026-09-10T06:30:00+08:00")
    assert f"[沿用 {expected_stale}]" in page
    assert 'data-source="原神" data-fetched-at="2026-09-10T06:30:00+08:00"' in page
    # 新增的只是属性与状态字，链接与括号内容保持原样
    assert '原神: <a href="https://example.com/yuanshen_7.0.0.apk">v7.0.0</a>' in page
    assert "(文件名参考: yuanshen_7.0.0.apk)" in page


def test_stale_marker_without_timestamp_says_so():
    """旧页面兜底时拿不到抓取时间，不能渲染出空白说明。"""
    entry = us.SourceResult(
        name="原神",
        ok=True,
        version="7.0.0",
        url="https://example.com/yuanshen_7.0.0.apk",
        reference="yuanshen_7.0.0.apk",
        stale=True,
    )

    assert "[沿用 上次成功值]" in us.render_line(entry)
    assert us.describe_fetched_at("") == "上次成功值"
    # 显示时会转成本地时区，所以不能写死某个时区的墙钟时间
    expected = (
        datetime.fromisoformat("2026-09-10T06:30:00+08:00")
        .astimezone()
        .strftime("%Y-%m-%d %H:%M")
    )
    assert us.describe_fetched_at("2026-09-10T06:30:00+08:00") == expected


def test_render_line_shows_release_date_only_when_known():
    with_date = us.replace(sample_result(), released_at="2026-09-15T14:35:57+08:00")
    built_only = us.replace(sample_result(), built_at="2026-09-15T14:35:57+08:00")
    date_only = us.replace(sample_result(), released_at="2026-08-19")
    without_date = sample_result()

    assert " 发行: 2026-09-15 14:35:57" in us.render_line(with_date)
    assert " 构建: 2026-09-15 14:35:57" in us.render_line(built_only)
    assert "发行:" not in us.render_line(built_only)
    assert " 发行: 2026-08-19" in us.render_line(date_only)
    assert "发行:" not in us.render_line(without_date)


def test_latest_fetched_at_compares_timestamps_as_instants():
    earlier = us.SourceResult(name="较早", ok=True, fetched_at="2026-10-01T10:00:00+08:00")
    later = us.SourceResult(name="较晚", ok=True, fetched_at="2026-10-01T03:00:00+00:00")
    invalid = us.SourceResult(name="无效", ok=True, fetched_at="not-a-time")
    missing = us.SourceResult(name="缺失", ok=True)

    assert us.latest_fetched_at([earlier, later, invalid, missing]) == later.fetched_at
    assert us.latest_fetched_at([invalid, missing]) == ""


def test_render_page_escapes_untrusted_values():
    results = [
        us.SourceResult(
            name="原神",
            ok=True,
            version="1.0",
            url='https://example.com/a.apk?a=1&b="2"',
            reference="a.apk",
            reference_label="文件名<参考>",
            fetched_at='2026"09',
        )
    ]

    page = us.render_page(results)

    assert "&amp;" in page
    assert "&quot;" in page
    assert 'a=1&amp;b=&quot;2&quot;' in page
    assert '"2"' not in page
    assert "文件名&lt;参考&gt;" in page
    assert page.count("<p") == 1


# --- 网络层重试 ---------------------------------------------------------


def test_get_retry_delay_tolerates_response_without_headers():
    """P0-1：无响应的 HTTPError 不能再抛 AttributeError。"""
    delay = us.get_retry_delay(0, requests.exceptions.HTTPError("no response"))

    assert 1.5 <= delay <= 2.5


def test_get_retry_delay_honours_retry_after_header():
    response = FakeResponse(headers={"Retry-After": "5"})

    assert us.get_retry_delay(0, response) == 5.0


def test_get_retry_delay_ignores_http_date_retry_after():
    response = FakeResponse(headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})

    delay = us.get_retry_delay(0, response)

    assert 1.5 <= delay <= 2.5


def test_session_retry_policy_covers_retryable_status_codes():
    """默认抓取会话不做隐式重试，显式配置时策略本身也正确。"""
    retry = us.build_session().get_adapter("https://example.com").max_retries

    # total 表示「失败后再试几次」：0 才是真的不自动重试，交给外层循环。
    assert retry.total == 0
    assert retry.connect == 0
    assert retry.read == 0
    assert retry.status == 0
    assert set(us.RETRYABLE_STATUS_CODES).issubset(set(retry.status_forcelist))
    assert retry.allowed_methods == frozenset({"GET"})
    assert retry.raise_on_status is False
    assert retry.respect_retry_after_header is True

    configured = us.build_session(max_retries=2).get_adapter("https://example.com").max_retries
    assert configured.total == 2
    assert configured.connect == 2
    assert configured.read == 2
    assert configured.status == 2


def test_build_session_pool_size_matches_requested_pool():
    adapter = us.build_session(pool_size=4).get_adapter("https://example.com")

    assert adapter._pool_maxsize == 4


def test_thread_local_session_is_one_per_thread():
    created = []

    def factory():
        created.append(object())
        return created[-1]

    sessions = us.ThreadLocalSession(factory)
    main_session = sessions.get_session()
    assert sessions.get_session() is main_session

    seen = []
    worker = threading.Thread(target=lambda: seen.append(sessions.get_session()))
    worker.start()
    worker.join()

    assert len(created) == 2
    assert seen[0] is not main_session
    # 主线程仍然拿回自己的那一个，不会被工作线程覆盖
    assert sessions.get_session() is main_session


def test_get_with_retry_requires_location_without_retrying(fake_session):
    session = fake_session(FakeResponse(status_code=302, headers={}))

    with pytest.raises(us.MissingLocationError):
        us.get_with_retry("测试来源", "https://example.com", require_location=True)

    assert len(session.calls) == 1


def test_get_with_retry_passes_verification_flag(fake_session):
    session = fake_session(FakeResponse(headers={"Location": "https://example.com/a.apk"}))

    us.get_with_retry(
        "测试来源",
        "https://example.com",
        allow_redirects=False,
        verify=False,
        require_location=True,
    )

    _, kwargs = session.calls[0]
    assert kwargs["verify"] is False
    assert kwargs["allow_redirects"] is False


def test_get_with_retry_raises_for_client_error(fake_session):
    fake_session(FakeResponse(status_code=404))

    with pytest.raises(requests.exceptions.HTTPError):
        us.get_with_retry("测试来源", "https://example.com")


# --- 并发与预算 ---------------------------------------------------------


def test_fetch_all_keeps_declared_order(monkeypatch):
    def make_fetcher(name):
        return lambda: us.SourceResult(name=name, ok=True, message=name)

    monkeypatch.setattr(
        us,
        "build_sources",
        lambda: [(name, make_fetcher(name)) for name in ["甲", "乙", "丙", "丁"]],
    )

    results = us.fetch_all(jobs=4)

    assert [result.name for result in results] == ["甲", "乙", "丙", "丁"]


def test_fetch_all_turns_crash_into_failure(monkeypatch):
    def boom():
        raise RuntimeError("explode")

    monkeypatch.setattr(us, "build_sources", lambda: [("坏来源", boom)])

    results = us.fetch_all(jobs=1)

    assert len(results) == 1
    assert not results[0].ok
    assert "explode" in results[0].message


def test_fetch_all_marks_slow_source_as_failed_but_keeps_others(monkeypatch):
    """卡住的来源不会拖住其它来源：预算一到就返回，并把它记为失败。"""
    release = threading.Event()

    def slow():
        release.wait(5)
        return us.SourceResult(name="慢来源", ok=True, message="慢来源")

    def quick():
        return us.SourceResult(name="快来源", ok=True, message="快来源")

    monkeypatch.setattr(us, "build_sources", lambda: [("慢来源", slow), ("快来源", quick)])

    started = time.monotonic()
    try:
        results = us.fetch_all(jobs=2, deadline=0.2)
    finally:
        elapsed = time.monotonic() - started
        release.set()

    assert [r.name for r in results] == ["慢来源", "快来源"]
    assert not results[0].ok
    assert "0.2 秒预算" in results[0].message
    assert "预算" in results[0].message
    assert results[1].ok
    # 旧实现会被 with ThreadPoolExecutor 的隐式 join 拖住 5 秒
    assert elapsed < 1.5


def test_fetch_all_passes_deadline_to_worker_thread(monkeypatch):
    """预算必须进入工作线程；主线程设置它不会自动被线程池继承。"""
    seen = {}

    def peek():
        seen["deadline"] = us.active_deadline()
        return us.SourceResult(name="查看", ok=True)

    monkeypatch.setattr(us, "build_sources", lambda: [("查看", peek)])
    us.set_active_deadline(None)
    before = time.monotonic()
    results = us.fetch_all(jobs=1, deadline=2)
    after = time.monotonic()

    assert results[0].ok
    assert seen["deadline"] is not None
    assert before + 2 <= seen["deadline"] <= after + 2
    assert us.active_deadline() is None


def test_get_with_retry_clips_request_timeout_to_remaining_budget(fake_session):
    session = fake_session(FakeResponse())
    us.set_active_deadline(time.monotonic() + 0.6)
    try:
        us.get_with_retry("测试来源", "https://example.com", timeout=10)
        us.get_with_retry("测试来源", "https://example.com", timeout=(8, 9))
    finally:
        us.set_active_deadline(None)

    scalar_timeout = session.calls[0][1]["timeout"]
    tuple_timeout = session.calls[1][1]["timeout"]
    assert 0 < scalar_timeout <= 0.6001
    assert isinstance(tuple_timeout, tuple) and len(tuple_timeout) == 2
    assert all(0 < part <= 0.6001 for part in tuple_timeout)


def test_get_with_retry_stops_when_budget_is_exhausted(fake_session):
    """预算已在网络调用之间被检查：耗尽后立刻收手，不再重试。"""
    session = fake_session(FakeResponse(status_code=503))
    us.set_active_deadline(time.monotonic() - 1)
    try:
        with pytest.raises(us.SourceTimeoutError):
            us.get_with_retry("测试来源", "https://example.com")
    finally:
        us.set_active_deadline(None)

    assert session.calls == []


def test_get_with_retry_does_not_retry_client_errors(fake_session):
    """4xx 是契约错误，重试没有意义。"""
    session = fake_session(FakeResponse(status_code=404))

    with pytest.raises(requests.exceptions.HTTPError):
        us.get_with_retry("测试来源", "https://example.com", max_retries=3, session=session)

    assert len(session.calls) == 1


def test_get_with_retry_retries_retryable_status(fake_session):
    """5xx 会重试，且第二次不再退避等待。"""
    session = fake_session(FakeResponse(status_code=503))
    sleeps = []
    original_sleep = us.time.sleep
    us.time.sleep = sleeps.append
    try:
        with pytest.raises(requests.exceptions.HTTPError):
            us.get_with_retry("测试来源", "https://example.com", max_retries=2, session=session)
    finally:
        us.time.sleep = original_sleep

    assert len(session.calls) == 2
    assert len(sleeps) == 1


def test_is_retryable_error_classification():
    retryable = requests.exceptions.HTTPError(
        "503", response=FakeResponse(status_code=503)
    )
    client_error = requests.exceptions.HTTPError(
        "404", response=FakeResponse(status_code=404)
    )

    assert us.is_retryable_error(retryable)
    assert not us.is_retryable_error(client_error)
    assert us.is_retryable_error(requests.exceptions.ConnectionError("boom"))
    assert not us.is_retryable_error(requests.exceptions.SSLError("cert"))


def test_build_sources_covers_every_app():
    names = [name for name, _ in us.build_sources()]

    assert names == ["米游社"]


# --- 状态文件与降级 -----------------------------------------------------


def test_state_roundtrip(tmp_path):
    state_path = tmp_path / "state.json"
    result = us.replace(
        sample_result(),
        released_at="2026-09-23T07:00:00+08:00",
        built_at="2026-09-15T14:35:57+08:00",
    )
    us.write_page(state_path, json.dumps(us.fallback_state({}, [result]), ensure_ascii=False))

    state = us.load_state(state_path)

    assert state["updated_at"]
    assert state["entries"]["米游社"]["version"] == "2.115.0"
    assert state["entries"]["米游社"]["url"] == "https://example.com/a.apk"
    assert state["entries"]["米游社"]["released_at"] == "2026-09-23T07:00:00+08:00"
    assert state["entries"]["米游社"]["built_at"] == "2026-09-15T14:35:57+08:00"


def test_fallback_state_only_advances_updated_at_when_entries_change(monkeypatch):
    result = sample_result()
    baseline = us.fallback_state({}, [result])
    state = {
        "_version": 2,
        "updated_at": "2026-09-10T06:30:00+08:00",
        "entries": baseline["entries"],
    }
    monkeypatch.setattr(us, "now_iso", lambda: "2026-10-02T06:30:00+08:00")

    unchanged = us.fallback_state(state, [result])
    changed = us.fallback_state(state, [us.replace(result, version="2.116.0")])

    assert unchanged["entries"] == state["entries"]
    assert unchanged["updated_at"] == state["updated_at"]
    assert changed["updated_at"] == "2026-10-02T06:30:00+08:00"


def test_legacy_state_moves_old_release_time_into_build_time(tmp_path):
    """v1 的 released_at 存的是构建时间，升级后要迁移到 built_at。"""
    state_path = tmp_path / "state.json"
    write_state(
        state_path,
        {"米游社": {"url": "https://example.com/a.apk", "version": "1.0.0",
                    "released_at": "2026-09-15T14:35:57+08:00"}},
    )

    entry = us.load_state(state_path)["entries"]["米游社"]

    assert entry["released_at"] == ""
    assert entry["built_at"] == "2026-09-15T14:35:57+08:00"


def test_corrupt_state_is_ignored(tmp_path, capsys):
    state_path = tmp_path / "state.json"
    state_path.write_text("{ this is not json", encoding="utf-8")

    assert us.load_state(state_path)["entries"] == {}
    assert "警告" in capsys.readouterr().out


def test_load_state_drops_incomplete_entries(tmp_path):
    state_path = tmp_path / "state.json"
    write_state(
        state_path,
        {
            "有链接无版本": {"url": "https://example.com/a.apk"},
            "有版本无链接": {"version": "1.0.0"},
            "完好": {"url": "https://example.com/b.apk", "version": "1.0.0"},
        },
    )

    entries = us.load_state(state_path)["entries"]

    assert set(entries) == {"完好"}
    assert entries["完好"]["reference_label"] == "文件名参考"


def test_merge_with_last_good_keeps_fresh_and_marks_stale():
    results = [
        sample_result("米游社", version="2.116.0"),
        us.SourceResult(name="原神", ok=False, message="原神 抓取报错"),
        us.SourceResult(name="新应用", ok=False, message="新应用 抓取报错"),
    ]
    state = {
        "entries": {
            "原神": {
                "version": "7.0.0",
                "url": "https://example.com/yuanshen_7.0.0.apk",
                "reference": "yuanshen_7.0.0.apk",
                "reference_label": "文件名参考",
                "fetched_at": "2026-09-10T06:30:00+08:00",
            }
        }
    }

    merged, stale = us.merge_with_last_good(results, state)

    assert [r.name for r in merged] == ["米游社", "原神"]
    assert merged[0].version == "2.116.0"
    assert not merged[0].stale
    assert merged[1].stale
    assert merged[1].version == "7.0.0"
    assert merged[1].fetched_at == "2026-09-10T06:30:00+08:00"
    assert stale == ["原神"]


def test_merge_preserves_fetched_at_when_all_rendered_fields_are_unchanged():
    old = us.replace(
        sample_result(),
        released_at="2026-09-23T07:00:00+08:00",
        built_at="2026-09-15T14:35:57+08:00",
    )
    entries = us.fallback_state({}, [old])["entries"]
    fresh = us.replace(old, fetched_at="2026-10-02T06:30:00+08:00")

    merged, stale = us.merge_with_last_good([fresh], {"entries": entries})

    assert merged[0].fetched_at == old.fetched_at
    assert stale == []


def test_merge_backfills_fetched_at_when_the_old_entry_has_none():
    old = us.replace(sample_result(), fetched_at="")
    entries = us.fallback_state({}, [old])["entries"]
    fresh = us.replace(old, fetched_at="2026-10-02T06:30:00+08:00")

    merged, _ = us.merge_with_last_good([fresh], {"entries": entries})

    assert merged[0].fetched_at == fresh.fetched_at


@pytest.mark.parametrize(
    "changes",
    [
        {"version": "2.116.0"},
        {"url": "https://example.com/changed.apk"},
        {"reference": "changed_reference"},
        {"reference_label": "识别标识"},
        {"released_at": "2026-10-01T07:00:00+08:00"},
        {"built_at": "2026-09-30T14:35:57+08:00"},
    ],
)
def test_merge_refreshes_fetched_at_when_a_rendered_field_changes(changes):
    old = us.replace(
        sample_result(),
        released_at="2026-09-23T07:00:00+08:00",
        built_at="2026-09-15T14:35:57+08:00",
    )
    entries = us.fallback_state({}, [old])["entries"]
    fresh = us.replace(old, fetched_at="2026-10-02T06:30:00+08:00", **changes)

    merged, _ = us.merge_with_last_good([fresh], {"entries": entries})

    assert merged[0].fetched_at == fresh.fetched_at


def test_merge_without_history_drops_failed_sources():
    results = [us.SourceResult(name="原神", ok=False, message="原神 抓取报错")]

    merged, stale = us.merge_with_last_good(results, us.empty_state())

    assert merged == []
    assert stale == []


def test_merge_carries_release_time_for_the_same_version():
    """公告接口偶发失败时，同版本要沿用状态里的发行时间。"""
    results = [
        us.SourceResult(
            name="云·星穹铁道",
            ok=True,
            version="4.6.0",
            url="https://example.com/a.apk",
            built_at="2026-09-16T16:12:37+08:00",
        )
    ]
    state = {
        "entries": {
            "云·星穹铁道": {
                "version": "4.6.0",
                "url": "https://example.com/a.apk",
                "released_at": "2026-09-28T07:00:00+08:00",
                "built_at": "2026-09-16T16:12:37+08:00",
            }
        }
    }

    merged, stale = us.merge_with_last_good(results, state)

    assert merged[0].released_at == "2026-09-28T07:00:00+08:00"
    assert merged[0].built_at == "2026-09-16T16:12:37+08:00"
    assert not merged[0].stale
    assert stale == []


def test_merge_keeps_fresh_release_time_and_ignores_state_for_other_versions():
    result = us.SourceResult(
        name="云·星穹铁道",
        ok=True,
        version="4.7.0",
        url="https://example.com/a.apk",
        released_at="2026-10-01T07:00:00+08:00",
    )
    state = {
        "entries": {
            "云·星穹铁道": {
                "version": "4.6.0",
                "url": "https://example.com/old.apk",
                "released_at": "2026-09-28T07:00:00+08:00",
            }
        }
    }

    merged, _ = us.merge_with_last_good([result], state)

    # 版本不同，绝不能把旧版本的发行时间套到新版本上
    assert merged[0].released_at == "2026-10-01T07:00:00+08:00"


def test_parse_page_entries_recovers_values_from_an_existing_page():
    """状态文件丢失时，从已有页面反推上次成功值。"""
    page = us.render_page([sample_result("米游社", version="2.115.0")])

    entries = us.parse_page_entries(page)

    assert entries["米游社"]["version"] == "2.115.0"
    assert entries["米游社"]["url"] == "https://example.com/a.apk"
    assert entries["米游社"]["reference"] == "mihoyobbs"
    assert entries["米游社"]["fetched_at"] == "2026-09-12T06:30:00+08:00"


def test_parse_page_entries_recovers_release_date():
    """页面上的发行/构建时间都要能反推回来。"""
    result = us.replace(
        sample_result(),
        released_at="2026-09-23T07:00:00+08:00",
        built_at="2026-09-15T14:35:57+08:00",
    )

    entries = us.parse_page_entries(us.render_page([result]))

    assert entries["米游社"]["released_at"] == "2026-09-23 07:00:00"
    assert entries["米游社"]["built_at"] == "2026-09-15 14:35:57"


def test_parse_page_entries_recovers_fresh_and_stale_rows():
    """带 [沿用 …] 标记的行和正常行一样，都必须能反推回历史值。"""
    fresh = sample_result("米游社", version="2.116.0")
    stale = us.replace(
        sample_result("原神", version="7.0.0", url="https://example.com/yuanshen_7.0.0.apk"),
        stale=True,
    )
    page = us.render_page([fresh, stale], generated_at="2026-10-01T06:30:00+08:00")

    entries = us.parse_page_entries(page)

    assert set(entries) == {"米游社", "原神"}
    assert entries["米游社"]["version"] == "2.116.0"
    assert entries["原神"]["version"] == "7.0.0"
    assert entries["原神"]["url"] == "https://example.com/yuanshen_7.0.0.apk"
    assert entries["原神"]["reference"] == "mihoyobbs"
    assert entries["原神"]["fetched_at"] == "2026-09-12T06:30:00+08:00"


def test_parse_page_entries_reads_the_legacy_page_format():
    """仓库里已提交的旧页面没有 data-* 属性，兜底必须也能读懂它。"""
    legacy_page = (
        "<!DOCTYPE html>\n<html>\n<head><meta charset=\"utf-8\"></head>\n<body>\n"
        "    <h2>我的专属下载源</h2>\n"
        '    <p>原神: <a href="https://example.com/x/yuanshen_7.0.0.apk">v7.0.0</a> '
        "(文件名参考: yuanshen_7.0.0.apk)</p>\n"
        '    <p>CHelper: <a href="https://example.com/CHelper-latest.apk">v26.1.0</a> '
        "(识别标识: chelper)</p>\n"
        "\n</body>\n</html>\n"
    )

    entries = us.parse_page_entries(legacy_page)

    assert set(entries) == {"原神", "CHelper"}
    assert entries["原神"]["version"] == "7.0.0"
    assert entries["原神"]["url"] == "https://example.com/x/yuanshen_7.0.0.apk"
    assert entries["原神"]["reference"] == "yuanshen_7.0.0.apk"
    assert entries["原神"]["fetched_at"] == ""
    assert entries["CHelper"]["reference_label"] == "识别标识"
    assert entries["CHelper"]["reference"] == "chelper"


def test_parse_page_entries_ignores_unrelated_paragraphs():
    page = "<p>这一行不是应用条目</p>\n" + us.render_page([sample_result()])

    assert set(us.parse_page_entries(page)) == {"米游社"}


def test_reference_from_url_accepts_only_apk_names():
    assert us.reference_from_url("https://e.com/a/app_1.2.3.apk") == "app_1.2.3.apk"
    assert us.reference_from_url("https://e.com/a/app_1.2.3.apk?x=1") == "app_1.2.3.apk"
    assert us.reference_from_url("https://d.taptap.cn/latest/seo-bing#taptap_fake.apk") == ""
    assert us.reference_from_url("https://e.com/download") == ""


def test_cleanup_caches_removes_only_cache_dirs(tmp_path):
    for name in ("__pycache__", ".pytest_cache"):
        (tmp_path / name).mkdir()
    (tmp_path / "keep.txt").write_text("keep", encoding="utf-8")

    removed = us.cleanup_caches(tmp_path)

    assert set(removed) == {"__pycache__", ".pytest_cache"}
    assert not (tmp_path / "__pycache__").exists()
    assert (tmp_path / "keep.txt").exists()


# --- 退出码与写入策略 ---------------------------------------------------


def test_main_writes_output_and_state_when_all_sources_succeed(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    results = [sample_result()]
    monkeypatch.setattr(us, "fetch_all", lambda *args, **kwargs: results)
    output = tmp_path / "index.html"
    state = tmp_path / "state.json"

    code = us.main(run_args(tmp_path))

    assert code == us.EXIT_OK
    assert output.read_text(encoding="utf-8") == us.render_page(results)
    assert json.loads(state.read_text(encoding="utf-8"))["entries"]["米游社"]["version"] == "2.115.0"


def test_main_does_not_rewrite_timestamps_when_source_data_is_unchanged(monkeypatch, tmp_path):
    clock = {"now": "2026-10-01T06:30:00+08:00"}
    current_results = [sample_result()]
    monkeypatch.setattr(us, "now_iso", lambda: clock["now"])
    monkeypatch.setattr(us, "fetch_all", lambda *args, **kwargs: current_results)
    output = tmp_path / "index.html"
    state = tmp_path / "state.json"

    assert us.main(run_args(tmp_path)) == us.EXIT_OK
    first_page = output.read_text(encoding="utf-8")
    first_state = state.read_text(encoding="utf-8")

    clock["now"] = "2026-10-02T06:30:00+08:00"
    current_results = [
        us.replace(sample_result(), fetched_at="2026-10-02T06:30:00+08:00")
    ]
    assert us.main(run_args(tmp_path)) == us.EXIT_OK

    assert output.read_text(encoding="utf-8") == first_page
    assert state.read_text(encoding="utf-8") == first_state
    snapshot = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert snapshot["generated_at"] == "2026-10-02T06:30:00+08:00"


def test_main_refreshes_timestamps_when_a_source_actually_changes(monkeypatch, tmp_path):
    clock = {"now": "2026-10-01T06:30:00+08:00"}
    current_results = [
        us.replace(sample_result(), fetched_at="2026-10-01T06:30:00+08:00")
    ]
    monkeypatch.setattr(us, "now_iso", lambda: clock["now"])
    monkeypatch.setattr(us, "fetch_all", lambda *args, **kwargs: current_results)
    output = tmp_path / "index.html"
    state = tmp_path / "state.json"

    assert us.main(run_args(tmp_path)) == us.EXIT_OK

    clock["now"] = "2026-10-02T06:30:00+08:00"
    current_results = [
        us.replace(
            sample_result(),
            version="2.116.0",
            url="https://example.com/b.apk",
            fetched_at="2026-10-02T06:30:00+08:00",
        )
    ]
    assert us.main(run_args(tmp_path)) == us.EXIT_OK

    page = output.read_text(encoding="utf-8")
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert "v2.116.0" in page
    assert 'data-fetched-at="2026-10-02T06:30:00+08:00"' in page
    assert saved["updated_at"] == "2026-10-02T06:30:00+08:00"
    assert saved["entries"]["米游社"]["fetched_at"] == "2026-10-02T06:30:00+08:00"


def test_repeated_outage_does_not_churn_page_or_state_timestamps(monkeypatch, tmp_path):
    clock = {"now": "2026-10-01T06:30:00+08:00"}
    current_results = [
        us.replace(sample_result(), fetched_at="2026-10-01T06:30:00+08:00")
    ]
    monkeypatch.setattr(us, "now_iso", lambda: clock["now"])
    monkeypatch.setattr(us, "fetch_all", lambda *args, **kwargs: current_results)
    output = tmp_path / "index.html"
    state = tmp_path / "state.json"

    assert us.main(run_args(tmp_path)) == us.EXIT_OK

    clock["now"] = "2026-10-02T06:30:00+08:00"
    current_results = [us.SourceResult(name="米游社", ok=False, message="米游社 抓取报错")]
    assert us.main(run_args(tmp_path)) == us.EXIT_DEGRADED
    degraded_page = output.read_text(encoding="utf-8")
    degraded_state = state.read_text(encoding="utf-8")
    assert "同步时间：2026-10-01T06:30:00+08:00" in degraded_page
    assert "沿用" in degraded_page

    clock["now"] = "2026-10-03T06:30:00+08:00"
    assert us.main(run_args(tmp_path)) == us.EXIT_DEGRADED

    assert output.read_text(encoding="utf-8") == degraded_page
    assert state.read_text(encoding="utf-8") == degraded_state
    snapshot = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert snapshot["generated_at"] == "2026-10-03T06:30:00+08:00"


def test_main_creates_output_parent_directories(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(
        us, "fetch_all", lambda *args, **kwargs: [us.SourceResult(name="米游社", ok=True, version="1.0.0")]
    )
    output = tmp_path / "nested" / "build" / "index.html"

    code = us.main(["--write", "--output", str(output), "--state", str(tmp_path / "s.json")])

    assert code == us.EXIT_OK
    assert output.exists()


def test_main_publishes_page_when_one_source_fails(monkeypatch, tmp_path):
    """P1-2/P1-3 的核心：一个来源失败不再让九个应用一起停更。"""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    state = tmp_path / "state.json"
    write_state(
        state,
        {
            "原神": {
                "version": "7.0.0",
                "url": "https://example.com/yuanshen_7.0.0.apk",
                "reference": "yuanshen_7.0.0.apk",
                "fetched_at": "2026-09-10T06:30:00+08:00",
            }
        },
    )
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [
            sample_result("米游社", version="2.116.0"),
            us.SourceResult(name="原神", ok=False, message="原神 抓取报错"),
        ],
    )
    output = tmp_path / "index.html"

    code = us.main(run_args(tmp_path))

    assert code == us.EXIT_DEGRADED
    page = output.read_text(encoding="utf-8")
    assert "v2.116.0" in page
    assert "v7.0.0" in page
    expected_stale = us.describe_fetched_at("2026-09-10T06:30:00+08:00")
    assert f"[沿用 {expected_stale}]" in page


def test_main_refuses_to_write_when_no_source_succeeds(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [us.SourceResult(name="原神", ok=False, message="原神 抓取报错")],
    )
    output = tmp_path / "index.html"
    output.write_text("旧内容", encoding="utf-8")

    code = us.main(run_args(tmp_path))

    assert code == us.EXIT_FAILED
    assert output.read_text(encoding="utf-8") == "旧内容"


def test_main_returns_failed_when_only_failures_and_history(tmp_path, monkeypatch):
    """页面里已无可用条目时，即使状态文件有历史也不能发布空页面。"""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [us.SourceResult(name="原神", ok=False, message="原神 抓取报错")],
    )
    state = tmp_path / "state.json"
    write_state(state, {"米游社": {"url": "https://example.com/a.apk", "version": "1.0.0"}})

    code = us.main(run_args(tmp_path))

    assert code == us.EXIT_FAILED
    assert not (tmp_path / "index.html").exists()


def test_strict_mode_escalates_degraded_to_failed(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    state = tmp_path / "state.json"
    write_state(state, {"原神": {"url": "https://example.com/a.apk", "version": "7.0.0"}})
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [
            sample_result(),
            us.SourceResult(name="原神", ok=False, message="原神 抓取报错"),
        ],
    )

    code = us.main(run_args(tmp_path, "--strict"))

    assert code == us.EXIT_FAILED


@pytest.mark.parametrize(
    ("strict", "expected"),
    [(False, us.EXIT_DEGRADED), (True, us.EXIT_FAILED)],
)
def test_dry_run_reports_degraded_without_writing(monkeypatch, tmp_path, strict, expected):
    """只看不写时也要如实报告降级；--strict 不能因为没加 --write 就返回成功。"""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    state = tmp_path / "state.json"
    write_state(state, {"原神": {"url": "https://example.com/a.apk", "version": "7.0.0"}})
    before = state.read_text(encoding="utf-8")
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [
            sample_result(),
            us.SourceResult(name="原神", ok=False, message="原神 抓取报错"),
        ],
    )
    output = tmp_path / "index.html"
    status = tmp_path / "status.json"
    args = [
        "--output",
        str(output),
        "--state",
        str(state),
        "--status",
        str(status),
        "--no-cleanup",
    ]
    if strict:
        args.append("--strict")

    code = us.main(args)

    assert code == expected
    assert not output.exists()
    assert not status.exists()
    assert state.read_text(encoding="utf-8") == before


def test_dry_run_does_not_write_status_when_nothing_publishes(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [us.SourceResult(name="原神", ok=False, message="原神 抓取报错")],
    )
    output = tmp_path / "index.html"
    status = tmp_path / "status.json"

    code = us.main(
        [
            "--output",
            str(output),
            "--state",
            str(tmp_path / "state.json"),
            "--status",
            str(status),
            "--no-cleanup",
        ]
    )

    assert code == us.EXIT_FAILED
    assert not output.exists()
    assert not status.exists()


def test_github_actions_environment_enables_write(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(us, "fetch_all", lambda *args, **kwargs: [sample_result()])
    output = tmp_path / "index.html"

    code = us.main(["--output", str(output), "--state", str(tmp_path / "s.json")])

    assert code == us.EXIT_OK
    assert output.exists()


def test_main_skips_write_without_flag(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(us, "fetch_all", lambda *args, **kwargs: [sample_result()])
    output = tmp_path / "index.html"

    code = us.main(["--output", str(output), "--state", str(tmp_path / "s.json")])

    assert code == us.EXIT_OK
    assert not output.exists()


def test_write_page_keeps_old_file_when_replace_fails(monkeypatch, tmp_path):
    output = tmp_path / "index.html"
    output.write_text("旧内容", encoding="utf-8")

    def fail_replace(self, target):
        raise OSError("replace failed")

    monkeypatch.setattr(us.Path, "replace", fail_replace)

    with pytest.raises(OSError, match="replace failed"):
        us.write_page(output, "新内容")

    assert output.read_text(encoding="utf-8") == "旧内容"
    assert list(tmp_path.glob("*.tmp")) == []


# --- 参数与入口 ---------------------------------------------------------


def test_normalize_budget_rejects_non_positive_and_caps():
    assert us.normalize_budget(30) == 30
    assert us.normalize_budget(10_000) == us.MAX_BUDGET
    with pytest.raises(ValueError):
        us.normalize_budget(0)


def test_normalize_jobs_floors_at_one():
    assert us.normalize_jobs(0) == 1
    assert us.normalize_jobs(-5) == 1
    assert us.normalize_jobs(4) == 4


def test_main_does_not_clean_caches(monkeypatch, tmp_path):
    """P2-1：入口不再产生删除缓存目录的副作用。"""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(us, "fetch_all", lambda *args, **kwargs: [sample_result()])
    calls = []
    monkeypatch.setattr(us, "cleanup_caches", lambda base: calls.append(base) or [])

    us.main(["--output", str(tmp_path / "index.html"), "--state", str(tmp_path / "s.json")])

    assert calls == []


def test_status_snapshot_records_duration_and_published_flag(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(us, "fetch_all", lambda *args, **kwargs: [sample_result()])
    status = tmp_path / "status.json"

    us.main(run_args(tmp_path))

    snapshot = json.loads(status.read_text(encoding="utf-8"))
    assert snapshot["published"] is True
    assert isinstance(snapshot["sources"][0]["duration_ms"], int)


def test_run_warns_when_every_source_falls_back(monkeypatch, tmp_path, capsys):
    """提交是绿的但页面全是旧数据——这种最容易被误读的情况必须显式警告。"""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    state = tmp_path / "state.json"
    write_state(state, {"原神": {"url": "https://example.com/a.apk", "version": "7.0.0"}})
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [us.SourceResult(name="原神", ok=False, message="原神 抓取报错")],
    )

    code = us.main(run_args(tmp_path))

    out = capsys.readouterr().out
    assert code == us.EXIT_DEGRADED
    assert "全部抓取失败" in out
    assert "没有任何新数据" in out


def test_run_does_not_warn_when_at_least_one_source_is_fresh(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    state = tmp_path / "state.json"
    write_state(state, {"原神": {"url": "https://example.com/a.apk", "version": "7.0.0"}})
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [
            sample_result(),
            us.SourceResult(name="原神", ok=False, message="原神 抓取报错"),
        ],
    )

    us.main(run_args(tmp_path))

    assert "全部抓取失败" not in capsys.readouterr().out


def test_default_budget_is_generous_enough_for_slow_runners():
    """历史观测里成功运行最慢约 191 秒，预算必须高于它，否则会把正常运行判死。"""
    assert us.DEFAULT_BUDGET >= 180


def test_status_snapshot_is_written_for_ci_summary(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [
            sample_result("米游社", version="2.116.0"),
            us.SourceResult(name="原神", ok=False, message="原神 抓取报错"),
        ],
    )
    status = tmp_path / "status.json"

    us.main(run_args(tmp_path))

    snapshot = json.loads(status.read_text(encoding="utf-8"))
    assert snapshot["generated_at"]
    assert snapshot["published"] is True
    assert [(s["name"], s["ok"]) for s in snapshot["sources"]] == [
        ("米游社", True),
        ("原神", False),
    ]
    # 抓取结果（而不是合并结果）进入快照，便于 CI 报告哪个来源坏了
    assert snapshot["sources"][1]["message"] == "原神 抓取报错"


def test_status_snapshot_is_written_even_when_nothing_publishes(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [us.SourceResult(name="原神", ok=False, message="原神 抓取报错")],
    )
    status = tmp_path / "status.json"

    code = us.main(run_args(tmp_path))

    assert code == us.EXIT_FAILED
    snapshot = json.loads(status.read_text(encoding="utf-8"))
    assert snapshot["published"] is False
    assert snapshot["sources"][0]["ok"] is False


def test_status_snapshot_marks_source_that_fell_back_to_history(monkeypatch, tmp_path):
    """原始抓取 ok=False，但页面用了历史值——这两个事实都要能看出来。"""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    state = tmp_path / "state.json"
    write_state(
        state,
        {
            "原神": {
                "version": "7.0.0",
                "url": "https://example.com/yuanshen_7.0.0.apk",
                "reference": "yuanshen_7.0.0.apk",
                "fetched_at": "2026-09-10T06:30:00+08:00",
            }
        },
    )
    monkeypatch.setattr(
        us,
        "fetch_all",
        lambda *args, **kwargs: [
            sample_result(),
            us.SourceResult(name="原神", ok=False, message="原神 抓取报错"),
        ],
    )

    code = us.main(run_args(tmp_path))

    assert code == us.EXIT_DEGRADED
    snapshot = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    sources = {source["name"]: source for source in snapshot["sources"]}
    assert snapshot["published"] is True
    assert sources["米游社"]["ok"] is True
    assert sources["米游社"]["stale"] is False
    assert sources["原神"]["ok"] is False
    assert sources["原神"]["stale"] is True
    assert sources["原神"]["message"] == "原神 抓取报错"


def test_run_cli_maps_unexpected_exception_to_distinct_exit_code(monkeypatch, capsys):
    def boom(args):
        raise RuntimeError("boom")

    monkeypatch.setattr(us, "run", boom)

    code = us.run_cli(["--no-cleanup"])

    assert code == us.EXIT_ERROR == 3
    assert "boom" in capsys.readouterr().err
