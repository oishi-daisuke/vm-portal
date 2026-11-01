"""PVE API の接続先を複数にしたときの切り替え。二重の実行と内部情報の漏えいを起こさないことを固定する。"""
import asyncio
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.fakes import ORIGIN, TOKEN_SECRET, FakePve, settings_for
from vm_portal import pve as pve_module
from vm_portal.app import create_app
from vm_portal.config import ConfigError, Settings, parse_api_urls
from vm_portal.pve import PveClient, PveError

FIRST = "https://first.invalid:8006"
SECOND = "https://second.invalid:8006"
THIRD = "https://third.invalid:8006"
OK = {"data": {"version": "9.2.25"}}


class Endpoints:
    """接続先ごとの応答を決める。届いた依頼を順に記録する。"""

    def __init__(self, **behaviors):
        self.behaviors = behaviors
        self.calls = []

    def handle(self, request):
        host = request.url.host.split(".")[0]
        self.calls.append((host, request.method, request.url.path))
        behavior = self.behaviors.get(host, OK)
        if isinstance(behavior, Exception):
            raise behavior
        if isinstance(behavior, int):
            return httpx.Response(behavior, json={"errors": "refused"})
        return httpx.Response(200, json=behavior)

    def hosts(self):
        return [call[0] for call in self.calls]


def client_for(endpoints, urls=(FIRST, SECOND)):
    return PveClient(urls, "svc@pve!portal-vm", TOKEN_SECRET, transport=httpx.MockTransport(endpoints.handle))


def run(coroutine):
    return asyncio.run(coroutine)


# 読み取りの切り替え
@pytest.mark.parametrize("failure", [
    httpx.ConnectError("refused"), httpx.ConnectTimeout("timeout"), httpx.ReadTimeout("timeout"),
    httpx.ReadError("reset"), httpx.RemoteProtocolError("closed"),
])
def test_read_moves_to_next_endpoint_on_transport_failure(failure):
    endpoints = Endpoints(first=failure)
    assert run(client_for(endpoints).version()) == "9.2.25"
    assert endpoints.hosts() == ["first", "second"]


@pytest.mark.parametrize("status", [501, 503, 595, 596])
def test_read_moves_to_next_endpoint_on_proxy_status(status):
    endpoints = Endpoints(first=status)
    assert run(client_for(endpoints).version()) == "9.2.25"
    assert endpoints.hosts() == ["first", "second"]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500])
def test_read_stays_on_endpoint_when_pve_answered(status):
    """PVE が答えた拒否は、どのノードでも同じ。トークンを他のノードへ無駄に送らない。"""
    endpoints = Endpoints(first=status)
    with pytest.raises(PveError) as error:
        run(client_for(endpoints).version())
    assert error.value.status == status
    assert endpoints.hosts() == ["first"]


def test_switched_endpoint_stays_in_use():
    endpoints = Endpoints(first=httpx.ConnectError("refused"))
    client = client_for(endpoints)

    async def twice():
        await client.version()
        await client.version()
    run(twice())
    assert endpoints.hosts() == ["first", "second", "second"]


def test_later_failure_wraps_around_to_first_endpoint():
    endpoints = Endpoints(first=httpx.ConnectError("refused"))
    client = client_for(endpoints)

    async def scenario():
        await client.version()
        endpoints.behaviors = {"second": httpx.ConnectError("refused")}
        await client.version()
    run(scenario())
    assert endpoints.hosts() == ["first", "second", "second", "first"]


def test_all_endpoints_down_raises_and_keeps_position():
    down = httpx.ConnectError("refused")
    endpoints = Endpoints(first=down, second=down, third=down)
    client = client_for(endpoints, (FIRST, SECOND, THIRD))

    async def scenario():
        with pytest.raises(PveError):
            await client.version()
        endpoints.behaviors = {"second": 500}
        return await client.version()
    assert run(scenario()) == "9.2.25"
    assert endpoints.hosts() == ["first", "second", "third", "first"]


def test_last_status_is_kept_when_all_endpoints_fail():
    endpoints = Endpoints(first=httpx.ConnectError("refused"), second=503)
    with pytest.raises(PveError) as error:
        run(client_for(endpoints).version())
    assert error.value.status == 503


def test_late_success_does_not_undo_a_switch():
    """切り替えの前に送った依頼が後から成功しても、止まったノードへ戻さない。"""
    release = None

    async def handle(request):
        host = request.url.host.split(".")[0]
        if request.url.path.endswith("/slow"):
            await release.wait()
            return httpx.Response(200, json=OK)
        if host == "first":
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json=OK)

    client = PveClient((FIRST, SECOND), "id", "secret", transport=httpx.MockTransport(handle))

    async def scenario():
        nonlocal release
        release = asyncio.Event()
        slow = asyncio.create_task(client._request("GET", "/slow"))
        await asyncio.sleep(0)
        await client.version()
        release.set()
        await slow
        return client.base_url
    assert run(scenario()) == SECOND


# 変更の依頼を二重に送らない
@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), httpx.ConnectTimeout("timeout")])
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_write_moves_only_when_never_delivered(method, failure):
    endpoints = Endpoints(first=failure)
    run(client_for(endpoints)._request(method, "/nodes/n/qemu/1/status/start"))
    assert endpoints.hosts() == ["first", "second"]


@pytest.mark.parametrize("failure", [
    httpx.ReadTimeout("timeout"), httpx.ReadError("reset"), httpx.RemoteProtocolError("closed"),
    httpx.WriteError("broken"), httpx.WriteTimeout("timeout"),
])
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_write_is_not_resent_when_it_may_have_been_delivered(method, failure):
    endpoints = Endpoints(first=failure)
    with pytest.raises(PveError) as error:
        run(client_for(endpoints)._request(method, "/nodes/n/qemu/1/status/start"))
    assert not error.value.definitive  # 呼び出し側は結果が分からないものとして扱う
    assert endpoints.hosts() == ["first"]


@pytest.mark.parametrize("status", [401, 403, 500, 501, 503, 595, 596])
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_write_is_not_resent_after_a_response(method, status):
    endpoints = Endpoints(first=status)
    with pytest.raises(PveError) as error:
        run(client_for(endpoints)._request(method, "/nodes/n/qemu/1/status/start"))
    assert error.value.status == status
    assert endpoints.hosts() == ["first"]


def test_power_is_not_repeated_when_the_answer_is_lost():
    """VM の操作として、応答が切れた電源の依頼を他のノードへ送らない。"""
    calls = []

    def handle(request):
        host = request.url.host.split(".")[0]
        calls.append((host, request.method))
        if request.method == "POST":
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, json={"data": [{"type": "qemu", "vmid": 1, "node": "n"}]})

    client = PveClient((FIRST, SECOND), "id", "secret", transport=httpx.MockTransport(handle))
    with pytest.raises(PveError):
        run(client.power(1, "start"))
    assert calls == [("first", "GET"), ("first", "POST")]


# コンソール
def test_console_connects_to_the_switched_endpoint(monkeypatch):
    urls = []

    async def fake_connect(url, **options):
        urls.append(url)
        return object()

    def handle(request):
        if request.url.host.startswith("first"):
            raise httpx.ConnectError("refused")
        if request.method == "POST":
            return httpx.Response(200, json={"data": {"port": 5900, "ticket": "ticket"}})
        return httpx.Response(200, json={"data": [{"type": "qemu", "vmid": 1, "node": "n"}]})

    monkeypatch.setattr(pve_module, "connect", fake_connect)
    client = PveClient((FIRST, SECOND), "id", "secret", transport=httpx.MockTransport(handle))
    run(client.open_console(1))
    assert len(urls) == 1 and urls[0].startswith("wss://second.invalid:8006/api2/json/nodes/n/qemu/1/vncwebsocket?")


# 起動時の確認
def versions(first=OK, second=OK):
    return Endpoints(first=first, second=second)


def start(tmp_path, db, endpoints):
    app = create_app(settings_for(tmp_path), pve=client_with_fake(endpoints), db=db)
    with TestClient(app, base_url=ORIGIN):
        pass


def client_with_fake(endpoints):
    """バージョンは接続先ごとの応答を返し、他は正常な PVE として答える。"""
    fake = FakePve()

    def handle(request):
        if request.url.path.endswith("/version"):
            return endpoints.handle(request)
        return fake.handle(request)
    return PveClient((FIRST, SECOND), "svc@pve!portal-vm", TOKEN_SECRET, transport=httpx.MockTransport(handle))


def test_startup_refuses_old_pve_on_any_endpoint(tmp_path, db):
    """切り替え先も REQ-006 の対象にする。"""
    with pytest.raises(RuntimeError):
        start(tmp_path, db, versions(second={"data": {"version": "9.1.9"}}))


def test_startup_refuses_old_pve_when_first_is_down(tmp_path, db):
    with pytest.raises(RuntimeError):
        start(tmp_path, db, versions(first=httpx.ConnectError("refused"), second={"data": {"version": "8.4.18"}}))


@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), 401, 503])
def test_startup_warns_about_unusable_endpoint_without_naming_it(tmp_path, db, caplog, failure):
    with caplog.at_level(logging.WARNING):
        start(tmp_path, db, versions(second=failure))
    assert "2 番目" in caplog.text
    assert "second.invalid" not in caplog.text


@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), 401])
def test_startup_succeeds_when_only_a_later_endpoint_answers(tmp_path, db, caplog, failure):
    with caplog.at_level(logging.WARNING):
        start(tmp_path, db, versions(first=failure))
    assert "1 番目" in caplog.text


def test_startup_refuses_when_no_endpoint_answers(tmp_path, db):
    down = httpx.ConnectError("refused")
    with pytest.raises(PveError):
        start(tmp_path, db, versions(first=down, second=down))


def test_startup_stays_quiet_when_all_endpoints_are_usable(tmp_path, db, caplog):
    with caplog.at_level(logging.WARNING):
        start(tmp_path, db, versions())
    assert "番目" not in caplog.text


def test_startup_does_not_change_the_endpoint_in_use(tmp_path, db):
    client = client_with_fake(versions(first=httpx.ConnectError("refused")))
    with TestClient(create_app(settings_for(tmp_path), pve=client, db=db), base_url=ORIGIN):
        pass
    assert client.base_url == FIRST


# 切り替えの記録
def test_switch_is_logged_by_position(caplog):
    endpoints = Endpoints(first=httpx.ConnectError("refused"))
    with caplog.at_level(logging.WARNING):
        run(client_for(endpoints).version())
    assert "2 番目" in caplog.text
    assert "invalid" not in caplog.text


# 漏えい
def test_response_during_failover_hides_endpoints(tmp_path, db, password_hash):
    fake = FakePve()

    def handle(request):
        if request.url.host.startswith("first"):
            raise httpx.ConnectError("refused")
        return fake.handle(request)

    client = PveClient((FIRST, SECOND), "svc@pve!portal-vm", TOKEN_SECRET, transport=httpx.MockTransport(handle))
    with TestClient(create_app(settings_for(tmp_path), pve=client, db=db), base_url=ORIGIN, headers={"Origin": ORIGIN}) as browser:
        assert browser.post("/api/login", json={"username": "alice", "password": "correct-horse-battery"}).status_code == 200
        response = browser.get("/api/vms")
        assert response.status_code == 200
        assert "9001" in response.text
        for word in ("first.invalid", "second.invalid", "8006"):
            assert word not in response.text


# 設定
def test_single_url_keeps_working():
    assert parse_api_urls("https://pve:8006/") == ("https://pve:8006",)


def test_multiple_urls_keep_their_order():
    value = "https://c.example.invalid:8006,https://a.example.invalid:8006,https://[2001:db8::1]:8006"
    assert parse_api_urls(value) == tuple(value.split(","))


def test_duplicates_and_empty_items_are_dropped():
    assert parse_api_urls("https://a:8006,,https://a:8006/,") == ("https://a:8006",)


@pytest.mark.parametrize("value", [
    "",
    ",",
    "http://pve:8006",
    "https://a:8006,http://b:8006",
    "ftp://pve",
    "https://",
    "https://:8006",
    "https://user:pw@pve:8006",
    "https://a:8006, https://b:8006",
    "https://a:8006 https://b:8006",
    "https://a:8006\nhttps://b:8006",
    "https://pve:8006/api",
    "https://pve:8006?x=1",
    "https://pve:8006#x",
    "https://pve:port",
    "https://pve:99999",
    "https://$(id):8006",
    "https://a;id:8006",
    "https://[fe80::1%25eth0]:8006",
])
def test_bad_urls_are_refused_without_echoing_the_value(value):
    with pytest.raises(ConfigError) as error:
        parse_api_urls(value)
    if len(value) > len("https://"):  # 案内の文には https:// がある
        assert value not in str(error.value)


def test_settings_read_the_list():
    settings = Settings.from_env({
        "PVE_API_URL": f"{FIRST},{SECOND}", "PVE_TOKEN_ID": "id", "PVE_TOKEN_SECRET": "secret",
        "PVE_CA_FILE": "ca.pem", "PORTAL_ORIGIN": "https://portal:8443", "PORTAL_DB": "x.sqlite3",
    })
    assert settings.pve_api_urls == (FIRST, SECOND)
