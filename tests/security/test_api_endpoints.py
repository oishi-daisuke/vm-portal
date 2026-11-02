"""PVE API の接続先を複数にしたときの切り替え。二重の実行と内部情報の漏えいを起こさないことを固定する。"""
import asyncio
import dataclasses
import logging
import os
import shutil
import socket
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.fakes import ORIGIN, TOKEN_SECRET, FakePve, settings_for
from vm_portal import admin, protection
from vm_portal import app as app_module
from vm_portal import pve as pve_module
from vm_portal.app import create_app
from vm_portal.config import REPO_ROOT, ConfigError, Settings, parse_api_urls
from vm_portal.pve import PveClient, PveError, PveHaClient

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
    httpx.WriteError("broken"), httpx.WriteTimeout("timeout"), httpx.PoolTimeout("timeout"),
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


def test_node_cut_off_from_the_others_is_left_behind():
    """使用中のノードだけが他のノードへ届かないとき、読み取りが次へ移って回復する。"""
    endpoints = Endpoints(first=595)
    client = client_for(endpoints)

    async def scenario():
        await client.version()
        return client.base_url
    assert run(scenario()) == SECOND


def test_write_stops_at_the_first_endpoint_that_may_have_received_it():
    """2 番目で結果が分からなくなったら、3 番目へ送らない。"""
    endpoints = Endpoints(first=httpx.ConnectError("refused"), second=httpx.ReadTimeout("timeout"))
    with pytest.raises(PveError):
        run(client_for(endpoints, (FIRST, SECOND, THIRD))._request("POST", "/nodes/n/qemu/1/status/start"))
    assert endpoints.hosts() == ["first", "second"]


def test_redirect_is_not_followed_with_the_token():
    hosts = []

    def handle(request):
        hosts.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://attacker.invalid:8006/api2/json/version"})

    client = PveClient((FIRST,), "id", "secret", transport=httpx.MockTransport(handle))
    with pytest.raises(PveError):
        run(client.version())
    assert hosts == ["first.invalid"]


def test_error_text_does_not_name_the_endpoint():
    down = httpx.ConnectError("refused")
    with pytest.raises(PveError) as error:
        run(client_for(Endpoints(first=down, second=down)).version())
    assert "invalid" not in str(error.value)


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


def test_late_success_after_two_switches_keeps_the_last_endpoint():
    release, arrived = None, None
    down = {"first"}

    async def handle(request):
        host = request.url.host.split(".")[0]
        if host in down:
            raise httpx.ConnectError("refused")
        if request.url.path.endswith("/slow"):
            arrived.set()
            await release.wait()
        return httpx.Response(200, json=OK)

    client = PveClient((FIRST, SECOND, THIRD), "id", "secret", transport=httpx.MockTransport(handle))

    async def scenario():
        nonlocal release, arrived
        release, arrived = asyncio.Event(), asyncio.Event()
        # 1 番目で断られ、2 番目で応答を待つ
        slow = asyncio.create_task(client._request("GET", "/slow"))
        await arrived.wait()
        down.add("second")
        await client.version()
        assert client.base_url == THIRD
        release.set()
        await slow
        return client.base_url
    assert run(scenario()) == THIRD


# 実際のソケット。httpx の更新で例外の対応が変わったら、ここで分かる
async def listener(replies, name, respond):
    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        replies.append(name)
        if respond:
            body = b'{"data": null}'
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
            await writer.drain()
        writer.close()
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"


def refused_url():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


def test_real_refused_connection_moves_a_write_to_the_next_endpoint():
    async def scenario():
        replies = []
        server, url = await listener(replies, "good", True)
        async with server:
            client = PveClient((refused_url(), url), "id", "secret")
            await client._request("POST", "/x", data={"a": 1})
            await client.aclose()
        return replies
    assert run(scenario()) == ["good"]


def test_real_cut_after_delivery_does_not_resend_the_write():
    async def scenario():
        replies = []
        cut, cut_url = await listener(replies, "cut", False)
        good, good_url = await listener(replies, "good", True)
        async with cut, good:
            client = PveClient((cut_url, good_url), "id", "secret")
            with pytest.raises(PveError) as error:
                await client._request("POST", "/x", data={"a": 1})
            await client.aclose()
        return replies, error.value
    replies, error = run(scenario())
    assert replies == ["cut"]
    assert not error.definitive


# 待ち時間
def test_connect_wait_is_short_only_when_there_is_somewhere_to_switch():
    single, several = PveClient((FIRST,), "id", "secret"), PveClient((FIRST, SECOND), "id", "secret")
    assert single._http.timeout.connect == 15 and single._http.timeout.read == 15
    assert several._http.timeout.connect == 5 and several._http.timeout.read == 15


# 設定からクライアントへの配線
def test_app_gives_every_endpoint_to_both_clients(tmp_path, db):
    settings = dataclasses.replace(
        settings_for(tmp_path), pve_api_urls=(FIRST, SECOND), pve_ca_file="", pve_ha_token_secret="secret",
    )
    app = create_app(settings, db=db)
    assert app.state.pve._urls == (FIRST, SECOND)
    assert app.state.pve_ha._urls == (FIRST, SECOND)


def test_admin_cli_gives_every_endpoint_to_both_clients(tmp_path, monkeypatch):
    settings = dataclasses.replace(
        settings_for(tmp_path), pve_api_urls=(FIRST, SECOND), pve_ca_file="", pve_ha_token_secret="secret",
    )
    seen = []

    class Recorder:
        def __init__(self, urls, *_args):
            seen.append(urls)

        async def token_privileges(self):
            return frozenset()

        async def privileges(self):
            return {}

        async def aclose(self):
            pass

    monkeypatch.setattr(admin.Settings, "from_env", classmethod(lambda _cls: settings))
    monkeypatch.setattr(admin, "PveClient", Recorder)
    monkeypatch.setattr(admin, "PveHaClient", Recorder)
    access = admin.PveAccess()
    access.privileges()
    access.ha_privileges()
    assert seen == [(FIRST, SECOND), (FIRST, SECOND)]


# ないと判断して記録を消すときは、全接続先に聞く。孤立したノードは古い内容を返す
RULE = {"rule": "r1", "type": "resource-affinity"}


class RuleRecords:
    def __init__(self):
        self.deleted = []

    def rules(self, _tenant_id):
        return [{"id": "r1"}]

    def delete_rule(self, rule_id):
        self.deleted.append(rule_id)


def forget_rules(behaviors, urls=(FIRST, SECOND)):
    def handle(request):
        behavior = behaviors[request.url.host.split(".")[0]]
        if isinstance(behavior, Exception):
            raise behavior
        return httpx.Response(200, json={"data": behavior})

    records = RuleRecords()
    client = PveHaClient(urls, "id", "secret", transport=httpx.MockTransport(handle))
    run(protection._forget_stale_rules(SimpleNamespace(pve_ha=client, db=records), 1))
    return records.deleted


def test_rule_missing_only_on_one_endpoint_is_kept():
    assert forget_rules({"first": [RULE], "second": []}) == []
    assert forget_rules({"first": [], "second": [RULE]}) == []


def test_rule_is_kept_while_an_endpoint_cannot_answer():
    """切り替え先だけが空を返しても消さない。"""
    assert forget_rules({"first": httpx.ConnectError("refused"), "second": []}) == []


def test_rule_is_kept_when_endpoints_were_narrowed_at_startup():
    """残りのノードが孤立していても、全接続先に聞けないので消さない。"""
    def handle(request):
        return httpx.Response(200, json={"data": []})

    records = RuleRecords()
    client = PveHaClient((FIRST, SECOND), "id", "secret", transport=httpx.MockTransport(handle))
    client.keep_endpoints([1])
    run(protection._forget_stale_rules(SimpleNamespace(pve_ha=client, db=records), 1))
    assert records.deleted == []


def test_postponed_forgetting_is_logged(caplog):
    with caplog.at_level(logging.WARNING):
        forget_rules({"first": httpx.ConnectError("refused"), "second": []})
    assert "ルールの記録を残します" in caplog.text
    assert "invalid" not in caplog.text


def test_stopped_node_is_not_asked_while_nothing_needs_forgetting():
    """HA のロックを持ったまま、止まったノードで毎回待たない。"""
    hosts = []

    def handle(request):
        hosts.append(request.url.host)
        return httpx.Response(200, json={"data": [RULE]})

    client = PveHaClient((FIRST, SECOND), "id", "secret", transport=httpx.MockTransport(handle))
    run(protection._forget_stale_rules(SimpleNamespace(pve_ha=client, db=RuleRecords()), 1))
    assert hosts == ["first.invalid"]


def test_failure_on_the_endpoint_in_use_still_reaches_the_caller():
    with pytest.raises(PveError):
        forget_rules({"first": httpx.ConnectError("refused"), "second": httpx.ConnectError("refused")})


def test_rule_missing_on_every_endpoint_is_forgotten():
    assert forget_rules({"first": [], "second": []}) == ["r1"]
    assert forget_rules({"first": []}, urls=(FIRST,)) == ["r1"]


class DeleteRecords:
    def __init__(self):
        self.released = []
        self.results = []

    def release(self, vmid, _reservation):
        self.released.append(vmid)
        return True

    def cancel_deleting(self, _vmid, _reservation):
        pass

    def audit(self, _actor, _action, result, **_details):
        self.results.append(result)


def finish_delete(behaviors, monkeypatch):
    """タスクが分からない削除の確定を、VM の有無だけで進める。"""
    def handle(request):
        if request.url.path.endswith("/access/permissions"):
            return httpx.Response(200, json={"data": {"/vms/7": {"VM.Audit": 0}}})
        behavior = behaviors[request.url.host.split(".")[0]]
        if isinstance(behavior, Exception):
            raise behavior
        return httpx.Response(200, json={"data": behavior})

    async def no_rules(*_args):
        pass

    monkeypatch.setattr(protection, "forget_vm_rules", no_rules)
    records = DeleteRecords()
    state = SimpleNamespace(
        pve=PveClient((FIRST, SECOND), "id", "secret", transport=httpx.MockTransport(handle)), db=records,
        settings=SimpleNamespace(vm_task_seconds=0.1, vm_poll_seconds=0.001),
    )
    row = {"vmid": 7, "reservation": "r", "tenant": "t", "task_upid": None, "node": None}
    run(app_module._finish_delete(state, row, "actor"))
    return records


VM_SEVEN = [{"vmid": 7}]


def test_vm_missing_only_on_one_endpoint_is_not_released(monkeypatch):
    assert finish_delete({"first": VM_SEVEN, "second": []}, monkeypatch).released == []
    assert finish_delete({"first": [], "second": VM_SEVEN}, monkeypatch).released == []


def test_vm_is_not_released_while_an_endpoint_cannot_answer(monkeypatch):
    records = finish_delete({"first": httpx.ConnectError("refused"), "second": []}, monkeypatch)
    assert records.released == []
    assert records.results == ["timeout"]


def test_vm_is_not_released_when_endpoints_were_narrowed_at_startup(monkeypatch):
    def handle(request):
        if request.url.path.endswith("/access/permissions"):
            return httpx.Response(200, json={"data": {"/vms/7": {"VM.Audit": 0}}})
        return httpx.Response(200, json={"data": []})

    async def no_rules(*_args):
        pass

    monkeypatch.setattr(protection, "forget_vm_rules", no_rules)
    records = DeleteRecords()
    client = PveClient((FIRST, SECOND), "id", "secret", transport=httpx.MockTransport(handle))
    client.keep_endpoints([1])
    state = SimpleNamespace(pve=client, db=records, settings=SimpleNamespace(vm_task_seconds=0.1, vm_poll_seconds=0.001))
    row = {"vmid": 7, "reservation": "r", "tenant": "t", "task_upid": None, "node": None}
    run(app_module._finish_delete(state, row, "actor"))
    assert records.released == []


def test_vm_missing_on_every_endpoint_is_released(monkeypatch):
    records = finish_delete({"first": [], "second": []}, monkeypatch)
    assert records.released == [7]
    assert records.results == ["ok"]


# デスクトップの起動を重ねて送らない
def start_desktop_twice(failure):
    posts = []

    def handle(request):
        if request.method == "POST":
            posts.append(request.url.host)
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, json={"errors": "refused"})
        return httpx.Response(200, json={"data": [{"type": "qemu", "vmid": 1, "node": "n"}]})

    state = SimpleNamespace(
        pve=PveClient((FIRST, SECOND), "id", "secret", transport=httpx.MockTransport(handle)), desktop_starts={},
    )

    async def scenario():
        for _ in range(2):
            try:
                await app_module._start_desktop(state, 1, "stopped", lambda *_args: None)
            except PveError:
                pass
    run(scenario())
    return posts


def test_desktop_start_is_not_repeated_when_the_answer_is_lost():
    assert start_desktop_twice(httpx.ReadTimeout("timeout")) == ["first.invalid"]


def test_desktop_start_can_be_retried_after_a_refusal():
    assert start_desktop_twice(500) == ["first.invalid", "first.invalid"]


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


def test_endpoint_unverified_at_startup_is_never_used(tmp_path, db):
    """起動時に確かめられなかったノードへ切り替えると、REQ-006 を確かめずに依頼を送ることになる。"""
    endpoints = versions(second=httpx.ConnectError("refused"))
    client = client_with_fake(endpoints)
    with TestClient(create_app(settings_for(tmp_path), pve=client, db=db), base_url=ORIGIN):
        pass
    requested = []

    def handle(request):
        requested.append(request.url.host)
        raise httpx.ConnectError("refused")

    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    with pytest.raises(PveError):
        run(client._request("POST", "/nodes/n/qemu/1/status/start"))
    assert requested == ["first.invalid"]


def test_narrowed_endpoints_are_tried_in_order_without_the_excluded_one():
    endpoints = Endpoints()
    client = client_for(endpoints, (FIRST, SECOND, THIRD))
    client.keep_endpoints([0, 2])

    async def scenario():
        endpoints.behaviors = {"first": httpx.ConnectError("refused")}
        await client.version()
        endpoints.calls.clear()
        endpoints.behaviors = {"third": httpx.ConnectError("refused")}
        await client.version()
    run(scenario())
    assert endpoints.hosts() == ["third", "first"]


def test_excluded_endpoint_is_not_tried_even_when_the_others_are_down():
    down = httpx.ConnectError("refused")
    endpoints = Endpoints()
    client = client_for(endpoints, (FIRST, SECOND, THIRD))
    client.keep_endpoints([0, 2])

    async def scenario():
        endpoints.behaviors = {"first": down}
        await client.version()
        endpoints.calls.clear()
        endpoints.behaviors = {"first": down, "third": down}
        with pytest.raises(PveError):
            await client.version()
    run(scenario())
    assert endpoints.hosts() == ["third", "first"]


@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), 401])
def test_first_usable_endpoint_is_used_from_the_start(tmp_path, db, failure):
    """認証で断られるノードも、起動時の確認で切り替え先から外れる。"""
    client = client_with_fake(versions(first=failure))
    with TestClient(create_app(settings_for(tmp_path), pve=client, db=db), base_url=ORIGIN):
        pass
    assert client.base_url == SECOND


def test_ha_client_uses_the_same_verified_endpoints(tmp_path, db):
    client = client_with_fake(versions(first=httpx.ConnectError("refused")))
    ha = PveHaClient((FIRST, SECOND), "id", "secret", transport=httpx.MockTransport(FakePve().handle_ha))
    with TestClient(create_app(settings_for(tmp_path), pve=client, db=db, pve_ha=ha), base_url=ORIGIN):
        pass
    assert ha.base_url == SECOND


def test_log_position_stays_the_same_after_narrowing(caplog):
    endpoints = Endpoints(first=OK, second=httpx.ConnectError("refused"))
    client = client_for(endpoints, (FIRST, SECOND, THIRD))
    client.keep_endpoints([0, 2])

    async def scenario():
        endpoints.behaviors = {"first": httpx.ConnectError("refused")}
        await client.version()
    with caplog.at_level(logging.WARNING):
        run(scenario())
    assert "3 番目" in caplog.text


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


def test_underscore_and_real_addresses_are_accepted():
    value = "https://pve_1:8006,https://192.0.2.1:8006"
    assert parse_api_urls(value) == tuple(value.split(","))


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
    "https://a:8006?",
    "https://a:8006#",
    "https://a:8006/?",
    "\x01https://a:8006",
    "\x1bhttps://a:8006",
    "HTTPS://a:8006",
    "https://[v1.x]:8006",
    "https://[::1]$(id):8006",
    "https://a:0",
    "https://-rf:8006",
    "https://[:::]:8006",
    "https://[1.2.3]:8006",
    "https://999.1.1.1:8006",
    "https://1.2.3:8006",
])
def test_bad_urls_are_refused_without_echoing_the_value(value):
    with pytest.raises(ConfigError) as error:
        parse_api_urls(value)
    if len(value) > len("https://"):  # 案内の文には https:// がある
        assert value not in str(error.value)


# deploy.sh は portal.env を書く前に値を確かめる。portal.env はポータルの検証より先にシェルで読まれる
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash がありません")
@pytest.mark.parametrize("value", [
    "https://a:8006;echo${IFS}injected", "https://$(id):8006", "https://`id`:8006", "http://a:8006", "",
    "https://a:8006,http://b:8006", "https://a:8006,ftp://b", "https://a:8006/path", "https://a:8006,",
])
def test_deploy_refuses_bad_url_before_touching_anything(tmp_path, value):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(f"PVE_API_URL={value}\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", "scripts/deploy.sh"], cwd=REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PORTAL_DEPLOY_ENV": env_file.as_posix()},
    )
    assert result.returncode == 1
    assert "PVE_API_URL" in result.stderr


def test_settings_read_the_list():
    settings = Settings.from_env({
        "PVE_API_URL": f"{FIRST},{SECOND}", "PVE_TOKEN_ID": "id", "PVE_TOKEN_SECRET": "secret",
        "PVE_CA_FILE": "ca.pem", "PORTAL_ORIGIN": "https://portal:8443", "PORTAL_DB": "x.sqlite3",
    })
    assert settings.pve_api_urls == (FIRST, SECOND)
