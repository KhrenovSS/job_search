"""The reminder about the Claude login in the noon digest (v9.66, decision #96)."""

import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from hh_scout.config import TZ
from hh_scout.llm.bridge_client import BridgeClient
from hh_scout.pipeline.ranker import login_notice
from tests.test_bridge_cmd import cmdline
from tests.test_instant_leads import _db, _FakeBot, _settings

END = datetime(2027, 1, 19, 10, 41, 20, tzinfo=timezone.utc)   # 13:41 in Moscow


def _noon(day: int) -> datetime:
    return datetime(2027, 1, day, 12, 0, tzinfo=TZ)


@pytest.mark.parametrize("day, head", [
    (16, "Вход Claude истекает через 3 дня — 19.01 в 13:41."),
    (17, "Вход Claude истекает через 2 дня — 19.01 в 13:41."),
    (18, "Завтра истекает вход Claude — 19.01 в 13:41."),
    (19, "Сегодня истекает вход Claude — в 13:41."),
    (20, "Вход Claude истёк 19.01 в 13:41."),
])
def test_wording_by_day(day, head):
    text = login_notice(END, _noon(day))
    assert text.startswith(f"🔑 {head}\n") and "claude auth login" in text


def test_silent_earlier_and_without_a_date():
    assert login_notice(END, _noon(15)) == ""
    assert login_notice(None, _noon(19)) == ""


def test_already_over_by_noon():
    assert "истёк сегодня в 09:10" in login_notice(datetime(2027, 1, 19, 6, 10, tzinfo=timezone.utc), _noon(19))


def test_days_are_counted_in_moscow_not_in_utc():
    end = datetime(2027, 1, 18, 21, 30, tzinfo=timezone.utc)   # already 19.01, 00:30 in Moscow
    assert "Завтра истекает вход Claude — 19.01 в 00:30" in login_notice(end, _noon(18))


def test_the_date_is_read_from_the_cli_status():
    assert cmdline.login_expiry('{"loggedIn": true, "loginExpiresAt": "2027-01-19T10:41:20.969Z"}') == "2027-01-19T10:41:20.969Z"
    assert cmdline.login_expiry('{"loggedIn": false}') is None
    for bad in ("", "Not logged in", "[]"):
        with pytest.raises(ValueError):
            cmdline.login_expiry(bad)


@pytest.mark.parametrize("value, expected", [("2027-01-19T10:41:20Z", END), (None, None)])
def test_client_reads_the_bridge(monkeypatch, value, expected):
    def get(url, headers, timeout):
        assert url.endswith("/login") and headers["X-Bridge-Token"] == "secret"
        return httpx.Response(200, json={"login_expires_at": value}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    assert BridgeClient(_settings(bridge_token="secret")).login_expires_at() == expected


def _header(login_expires) -> str:
    from hh_scout.bot.digest import send_digest

    bot = _FakeBot()
    asyncio.run(send_digest(bot, _db(), _settings(), chat_id=1, evaluate=False, login_expires=login_expires))
    return bot.messages[0]


def test_the_noon_message_carries_the_reminder():
    assert _header(lambda: datetime.now(timezone.utc)).splitlines()[-2].startswith("🔑 ")
    assert "🔑" not in _header(None)


def test_a_failed_check_does_not_cost_the_digest():
    def boom():
        raise httpx.ConnectError("bridge is down")

    text = _header(boom)
    assert text and "🔑" not in text
