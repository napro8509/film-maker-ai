"""Remote access from a phone through `tailscale serve`: PIN login, lockout, what stays Mac-only, confirmations."""

import json
import stat

import pytest
from fastapi.testclient import TestClient

from filmmaker import desktop
from filmmaker.web import remote, server

HOST = "mac.tail1234.ts.net"
PIN = "246810"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "SETTINGS_PATH", tmp_path / "cfg" / "settings.json")
    monkeypatch.setenv("FILMMAKER_SETTINGS", str(tmp_path / "cfg" / "settings.json"))
    monkeypatch.setattr(remote, "detect_host", lambda: "")
    app = server.create_app(tmp_path / "ws", token="tok")
    mac = TestClient(app, base_url="http://127.0.0.1", headers={"x-token": "tok"})
    phone = TestClient(app, base_url=f"https://{HOST}", headers={"x-token": "tok", "x-forwarded-for": "100.1.2.3"})
    return app, mac, phone


def enable(mac, **extra):
    r = mac.put("/api/remote", json={"enabled": True, "host": f"https://{HOST}/", "pin": PIN, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def sign_in(phone):
    r = phone.post("/remote/login", json={"pin": PIN})
    assert r.status_code == 200, r.text
    return r


def test_off_by_default(env):
    _, mac, phone = env
    assert mac.get("/api/remote").json()["enabled"] is False
    assert phone.get("/").status_code == 403
    assert phone.post("/remote/login", json={"pin": PIN}).status_code == 403


@pytest.mark.parametrize("body", [{"enabled": True}, {"enabled": True, "host": HOST},
                                  {"host": "evil.example.com"}, {"pin": "123"}, {"port": 80}])
def test_bad_configuration_is_refused(env, body):
    _, mac, _ = env
    assert mac.put("/api/remote", json=body).status_code == 400
    assert mac.get("/api/remote").json()["enabled"] is False


def test_pin_is_hashed_and_file_private(env):
    app, mac, _ = env
    enable(mac)
    path = app.state.remote.path
    assert PIN not in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "pin" not in mac.get("/api/remote").json()


def test_token_is_only_given_after_login(env):
    _, mac, phone = env
    enable(mac)
    page = phone.get("/")
    assert page.status_code == 200 and "Đăng nhập" in page.text and "tok" not in page.text.split("<body>")[1]
    assert 'name="token"' not in page.text
    denied = phone.get("/api/projects")
    assert denied.status_code == 401 and denied.json()["detail"]["reason"] == "remote_login"
    cookie = sign_in(phone).headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
    html = phone.get("/").text
    assert 'content="tok"' in html and '<meta name="remote" content="1">' in html
    assert phone.get("/api/projects").status_code == 200
    assert '<meta name="remote" content="">' in mac.get("/").text


def test_proxy_headers_never_count_as_local(env):
    """A proxy that rewrites Host to 127.0.0.1 must not skip the PIN."""
    app, mac, _ = env
    enable(mac)
    for header in ("x-forwarded-for", "x-forwarded-host", "forwarded", "tailscale-user-login"):
        c = TestClient(app, base_url="http://127.0.0.1", headers={header: "x", "x-token": "tok"})
        assert c.get("/api/projects").status_code == 403, header
    other = TestClient(app, base_url="https://other.tail1234.ts.net")
    assert other.get("/").status_code == 403


def test_still_needs_the_api_token(env):
    _, mac, phone = env
    enable(mac)
    sign_in(phone)
    assert phone.put("/api/settings", json={"theme": "dark"}, headers={"x-token": "no"}).status_code == 403


def test_lockout_after_wrong_pins(env):
    app, mac, phone = env
    enable(mac)
    now = [1000.0]
    app.state.remote.clock = lambda: now[0]
    for _ in range(remote.MAX_FAILS - 1):
        assert phone.post("/remote/login", json={"pin": "000000"}).status_code == 401
    assert phone.post("/remote/login", json={"pin": "000000"}).status_code == 429
    assert phone.post("/remote/login", json={"pin": PIN}).status_code == 429
    now[0] += remote.LOCK_SECONDS + 1
    sign_in(phone)


def test_sessions_end(env):
    app, mac, phone = env
    now = [1000.0]
    app.state.remote.clock = lambda: now[0]
    enable(mac)
    sign_in(phone)
    now[0] += remote.SESSION_DAYS * 86400 + 1
    assert phone.get("/api/projects").status_code == 401
    sign_in(phone)
    assert phone.post("/api/remote/logout").status_code == 200
    assert phone.get("/api/projects").status_code == 401
    sign_in(phone)
    mac.put("/api/remote", json={"logout_all": True})
    assert phone.get("/api/projects").status_code == 401
    sign_in(phone)
    mac.put("/api/remote", json={"enabled": False})
    assert phone.get("/api/projects").status_code == 403


def test_sessions_survive_a_restart(env, tmp_path):
    _, mac, phone = env
    enable(mac)
    sign_in(phone)
    again = TestClient(server.create_app(tmp_path / "ws", token="tok2"), base_url=f"https://{HOST}",
                       cookies=dict(phone.cookies))
    assert again.get("/api/projects").status_code == 200


@pytest.mark.parametrize("method,path,body", [
    ("put", "/api/settings", {"anthropic_api_key": "sk-x"}),
    ("put", "/api/settings", {"theme": "dark", "profile": "x"}),
    ("post", "/api/env/login", None),
    ("post", "/api/muse/login", None),
    ("post", "/api/backups/restore", {}),
    ("put", "/api/remote", {"pin": "999999999"}),
    ("post", "/api/projects/abc/reveal", {}),
])
def test_mac_only_actions(env, method, path, body):
    _, mac, phone = env
    enable(mac)
    sign_in(phone)
    r = phone.request(method.upper(), path, json=body, headers={"x-remote-confirm": "1"})
    assert r.status_code == 403 and r.json()["detail"]["reason"] == "remote_forbidden", r.text


def test_theme_and_status_from_phone(env):
    _, mac, phone = env
    enable(mac)
    sign_in(phone)
    assert phone.put("/api/settings", json={"theme": "dark"}).status_code == 200
    assert phone.get("/api/remote").json() == {"remote": True}


def test_delete_needs_confirmation_only_from_phone(env):
    _, mac, phone = env
    enable(mac)
    sign_in(phone)
    pid = mac.post("/api/projects", json={"title": "Phim thử"}).json()["id"]
    r = phone.delete(f"/api/projects/{pid}")
    assert r.status_code == 428 and r.json()["detail"]["reason"] == "remote_confirm"
    assert mac.get(f"/api/projects/{pid}").status_code == 200
    assert phone.delete(f"/api/projects/{pid}", headers={"x-remote-confirm": "1"}).status_code == 200


@pytest.mark.parametrize("path,body,asks", [
    ("/api/projects/a/run", {"action": "video"}, True),
    ("/api/projects/a/run", {"action": "make"}, True),
    ("/api/projects/a/run", {"action": "keyframes"}, False),
    ("/api/projects/a/run", None, True),
    ("/api/projects/a/publish", {"platforms": ["youtube"]}, True),
    ("/api/projects/a/publish", {"dry_run": True}, False),
    ("/api/projects/a/autopilot", {}, True),
    ("/api/projects/autopilot", {}, True),
    ("/api/clones/k/run", {}, True),
    ("/api/clones/k/redo", {}, True),
    ("/api/jobs/j/stop", None, False),
])
def test_which_posts_ask_first(path, body, asks):
    assert bool(remote.confirmation("POST", path, body)) is asks


def test_every_confirmed_route_exists(env):
    app, _, _ = env
    paths = {getattr(r, "path", "") for r in app.routes}
    assert {"/api/projects/{pid}/run", "/api/projects/{pid}/publish", "/api/projects/{pid}/autopilot",
            "/api/projects/autopilot", "/api/clones/{kid}/run", "/api/clones/{kid}/redo"} <= paths


def test_desktop_uses_fixed_port_only_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("FILMMAKER_SETTINGS", str(tmp_path / "settings.json"))
    monkeypatch.setattr(desktop, "_free_port", lambda: 1111)
    monkeypatch.setattr(desktop, "_notify", lambda *a: None)
    assert desktop._pick_port() == 1111
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    remote.config_path().write_text(json.dumps({"enabled": True, "port": port}))
    assert desktop._pick_port() == port
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", port))
        busy.listen()
        assert desktop._pick_port() == 1111


def test_keep_awake_follows_the_switch(env, monkeypatch):
    app, mac, _ = env
    calls = []
    monkeypatch.setattr(app.state.remote.awake, "set", calls.append)
    enable(mac)
    assert calls == []  # not a real server: never spawn caffeinate
    app.state.remote.activate()
    mac.put("/api/remote", json={"enabled": False})
    assert calls == [True, False]
