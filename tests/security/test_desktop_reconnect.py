"""デスクトップの自動再接続と時間の上限を確認する（REQ-017）。画面の動作は test_desktop_reconnect_e2e で確かめる。"""
import os
import re
import shutil
import subprocess
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.conftest import PASSWORD
from tests.fakes import ORIGIN, settings_for
from tests.security.test_desktop import DESKTOP, PATH, dana, desktop_db, open_socket, starts  # noqa: F401
from vm_portal import app as app_module
from vm_portal import auth
from vm_portal.app import COOKIE, create_app
from vm_portal.config import REPO_ROOT, ConfigError, Settings
from vm_portal.console import RFB_VERSION

RESUME = f"{PATH}?start=false"
STATIC = REPO_ROOT / "src" / "vm_portal" / "static"
BASE_ENV = {
    "PVE_API_URL": "https://pve:8006", "PVE_TOKEN_ID": "id", "PVE_TOKEN_SECRET": "secret",
    "PVE_CA_FILE": "ca.pem", "PORTAL_ORIGIN": "https://portal:8443", "PORTAL_DB": "x.sqlite3",
}
BAD_HOURS = ["0", "25", "-1", "1.5", "abc", "012", "0x10", "1e1", "١٢", "12;id", "$(id)", "`id`", "12 13", "12\n13"]
LIMITS = ["PORTAL_SESSION_HOURS", "PORTAL_CONSOLE_HOURS"]


def actions(db):
    return [entry["action"] for entry in db.audit_entries()]


# 自動の再接続では VM を起動しない
@pytest.mark.parametrize("status", ["stopped", "paused", "suspended"])
def test_resume_does_not_start_or_grant(dana, desktop_db, fake_pve, status):
    fake_pve.vms[DESKTOP]["status"] = status
    response = dana.post(RESUME)
    assert response.status_code == 409
    assert response.json() == {"error": "not_running"}
    assert starts(fake_pve) == []
    assert not {"desktop.start", "desktop.console.grant"} & set(actions(desktop_db))


def test_resume_connects_to_running_desktop(dana, fake_pve):
    response = dana.post(RESUME)
    assert response.status_code == 201
    assert list(response.json()) == ["path"]
    with open_socket(dana, response.json()["path"]) as socket:
        assert socket.receive_bytes() == RFB_VERSION
    assert starts(fake_pve) == []


@pytest.mark.parametrize("url", [PATH, f"{PATH}?start=true"])
def test_asking_still_starts_the_desktop(dana, fake_pve, url):
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    response = dana.post(url)
    assert response.status_code == 202
    assert response.json() == {"state": "starting"}
    assert len(starts(fake_pve)) == 1


@pytest.mark.parametrize("url", [PATH, RESUME])
def test_asking_again_after_it_ran_reaches_pve(dana, fake_pve, url):
    # 起動してから止められた VM への依頼は、前回の依頼のすぐ後でも届く
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    assert dana.post(PATH).status_code == 202
    fake_pve.vms[DESKTOP]["status"] = "running"
    assert dana.post(url).status_code == 201
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    assert dana.post(PATH).status_code == 202
    assert len(starts(fake_pve)) == 2


def test_body_does_not_change_start(dana, fake_pve):
    # 入力は問い合わせの start だけ。本文は読まない
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    assert dana.post(PATH, json={"start": False}).status_code == 202
    assert len(starts(fake_pve)) == 1


@pytest.mark.parametrize("value", ["maybe", "2", "", "false;id"])
def test_invalid_start_is_rejected_without_pve_access(dana, fake_pve, value):
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    fake_pve.calls.clear()
    response = dana.post(f"{PATH}?start={value}")
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_request"}
    assert fake_pve.calls == []


def test_resume_does_not_widen_who_can_connect(client, login, desktop_db, fake_pve):
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    alice, erin = login("alice"), login("erin")
    fake_pve.calls.clear()
    assert client.post(RESUME).status_code == 401
    assert alice.post(RESUME).status_code == 403
    assert erin.post(RESUME).status_code == 404
    assert fake_pve.calls == []


def test_resume_cannot_choose_a_vm(dana, fake_pve):
    fake_pve.vms[9003] = {"name": "other", "status": "running"}
    response = dana.post(f"{RESUME}&vmid=9003")
    assert response.status_code == 201
    with open_socket(dana, response.json()["path"]) as socket:
        assert socket.receive_bytes() == RFB_VERSION
    assert f"/qemu/{DESKTOP}/vncwebsocket" in fake_pve.consoles[0][0]


def test_resume_does_not_reveal_the_vm(dana, fake_pve):
    fake_pve.vms[DESKTOP]["status"] = "stopped"
    text = dana.post(RESUME).text
    for word in (str(DESKTOP), "tenant-a-vm"):
        assert word not in text


# 時間の上限
def test_limits_default_to_twelve_hours():
    settings = Settings.from_env(BASE_ENV)
    assert settings.session_hours == 12
    assert settings.console_max_seconds == 12 * 3600


def test_limits_can_be_changed():
    settings = Settings.from_env({**BASE_ENV, "PORTAL_SESSION_HOURS": "24", "PORTAL_CONSOLE_HOURS": "1"})
    assert settings.session_hours == 24
    assert settings.console_max_seconds == 3600


@pytest.mark.parametrize("name", LIMITS)
def test_empty_limit_uses_the_default(name):
    settings = Settings.from_env({**BASE_ENV, name: " "})
    assert settings.session_hours == 12
    assert settings.console_max_seconds == 12 * 3600


@pytest.mark.parametrize("name", LIMITS)
@pytest.mark.parametrize("value", BAD_HOURS)
def test_bad_limit_refuses_to_start(name, value):
    with pytest.raises(ConfigError) as error:
        Settings.from_env({**BASE_ENV, name: value})
    assert name in str(error.value)
    assert value not in str(error.value)


def test_session_limit_reaches_cookie_and_database(tmp_path, fake_pve, db, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    settings = replace(settings_for(tmp_path), session_hours=3)
    app = create_app(settings, pve=fake_pve.client(), db=db, pve_ha=fake_pve.ha_client())
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        response = client.post("/api/login", json={"username": "alice", "password": PASSWORD})
        assert response.status_code == 200
        assert "Max-Age=10800" in response.headers["set-cookie"]
        session = auth.token_hash(response.cookies[COOKIE])
        # 期限の直前まで有効で、期限で無効になる。操作しても延びない。httpx が期限で Cookie を捨てるので DB を直接見る
        monkeypatch.setattr(time, "time", lambda: now + 10799)
        assert client.get("/api/me").status_code == 200
        assert db.session_user(session) is not None
        monkeypatch.setattr(time, "time", lambda: now + 10801)
        assert db.session_user(session) is None


def test_console_limit_reaches_the_relay(tmp_path, fake_pve, desktop_db, monkeypatch):
    seen = []

    async def relay(_browser, _upstream, _before, max_seconds, _allowed, _recheck):
        seen.append(max_seconds)

    monkeypatch.setattr(app_module, "relay", relay)
    fake_pve.vms[DESKTOP]["status"] = "running"
    settings = replace(settings_for(tmp_path), console_max_seconds=7200)
    app = create_app(settings, pve=fake_pve.client(), db=desktop_db, pve_ha=fake_pve.ha_client())
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        assert client.post("/api/login", json={"username": "dana", "password": PASSWORD}).status_code == 200
        path = client.post(PATH).json()["path"]
        with open_socket(client, path) as socket:
            socket.receive_bytes()
            socket.send_bytes(RFB_VERSION)
            socket.receive_bytes()
            socket.send_bytes(bytes([1]))
            socket.receive_bytes()
            with pytest.raises(WebSocketDisconnect):
                socket.receive_bytes()
    assert seen == [7200]


# deploy.sh は portal.env を書く前に値を確かめる。portal.env はポータルの検証より先にシェルで読まれる
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash がありません")
@pytest.mark.parametrize("name", LIMITS)
@pytest.mark.parametrize("value", ["0", "25", "1.5", "$(id)", "`id`", "12;echo", "012", "1 2", "2 4"])
def test_deploy_refuses_bad_limit_before_touching_anything(tmp_path, name, value):
    env_file = tmp_path / "deploy.env"
    env_file.write_text(f"PVE_API_URL=https://a:8006\n{name}={value}\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", "scripts/deploy.sh"], cwd=REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PORTAL_DEPLOY_ENV": env_file.as_posix()},
    )
    assert result.returncode == 1
    assert name in result.stderr
    assert "portal.env" not in result.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash がありません")
@pytest.mark.parametrize("line,expected", [
    ("PORTAL_SESSION_HOURS=1\n", "1"),
    ("PORTAL_SESSION_HOURS=24\n", "24"),
    ("PORTAL_SESSION_HOURS=9\r\n", "9"),
    ("PORTAL_SESSION_HOURS=\n", ""),
    ("OTHER=1\n", ""),
])
def test_deploy_reads_the_limit_as_written(tmp_path, line, expected):
    # deploy.sh の関数をそのまま使う。全体を動かすと配備先へ接続する
    env_file = tmp_path / "deploy.env"
    env_file.write_bytes(line.encode("utf-8"))
    script = (
        "set -euo pipefail; source <(sed -n '/^value()/p; /^limit_hours()/,/^}/p' scripts/deploy.sh);"
        f" ENV_FILE='{env_file.as_posix()}'; limit_hours PORTAL_SESSION_HOURS"
    )
    result = subprocess.run(
        ["bash", "-c", script], cwd=REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


def test_deploy_writes_the_checked_limits():
    text = (REPO_ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    assert 'echo "PORTAL_SESSION_HOURS=$SESSION_HOURS"' in text
    assert 'echo "PORTAL_CONSOLE_HOURS=$CONSOLE_HOURS"' in text


# クリップボードの UI を追加しない（所有者の決定 Q5）
@pytest.mark.parametrize("name", ["desktop.js", "desktop.html"])
def test_desktop_screen_has_no_clipboard(name):
    text = (STATIC / name).read_text(encoding="utf-8")
    assert not re.search(r"clipboard|クリップボード", text, re.IGNORECASE)


def test_only_the_resume_path_skips_the_start():
    # 自動の再接続と利用者の操作で要求を分ける。実際の動作は E2E で確かめる
    assert "?start=false" in (STATIC / "desktop.js").read_text(encoding="utf-8")
    assert "start=" not in (STATIC / "console.js").read_text(encoding="utf-8")
