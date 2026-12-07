import importlib
import os
import time

import pytest
from fastapi.testclient import TestClient


class FakePlug:
    def __init__(self, host, mac, alias="Lamp", children=(), refuse_rename=False):
        self.host = host
        self.mac = mac
        self.alias = alias
        self.model = "P300" if children else "P100"
        self.device_type = "Strip" if children else "Plug"
        self.is_on = True
        self.rssi = -50
        self.children = list(children)
        self.device_id = mac
        self.modules = {}
        self.refuse_rename = refuse_rename
        self.updates = 0
        self.fail_updates = False
        self.disconnected = False

    async def update(self):
        self.updates += 1
        if self.fail_updates:
            raise RuntimeError("stuck session")

    async def set_alias(self, alias):
        if self.refuse_rename:
            raise RuntimeError("refused")
        self.alias = alias

    async def disconnect(self):
        self.disconnected = True


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("HISTORY_DB", str(tmp_path / "h.db"))
    monkeypatch.setenv("TAPO_EMAIL", "a@example.com")
    monkeypatch.setenv("TAPO_PASSWORD", "pw")
    from app import main

    main = importlib.reload(main)
    yield main, TestClient(main.app)
    if main.DB is not None:
        main.DB.close()


def add(main, dev, online=True):
    mac = main.norm_mac(dev.mac)
    main.registry.devices[mac] = dev
    if online:
        main.registry.state[mac] = main.registry._snapshot(mac, dev, time.time())
    else:
        main.registry.state[mac] = {"mac": mac, "host": dev.host, "alias": dev.alias,
                                    "online": False, "model": dev.model}
    return mac


def device(client, mac):
    return next(d for d in client.get("/api/devices").json()["devices"] if d["mac"] == mac)


def test_rename_writes_to_the_plug(api):
    main, client = api
    plug = FakePlug("10.0.0.2", "AA:BB:CC:00:00:01")
    mac = add(main, plug)

    r = client.put(f"/api/devices/{mac}/name", json={"name": "  Bench  lamp "}).json()

    assert plug.alias == "Bench lamp"
    assert r == {"name": "Bench lamp", "custom_name": None, "default_name": "Bench lamp",
                 "on_device": True, "note": None}
    assert device(client, mac)["name"] == "Bench lamp"


def test_rename_writes_to_a_strip_socket(api):
    main, client = api
    socket = FakePlug("10.0.0.3", "SOCKET0", alias="Tapo P300_1")
    strip = FakePlug("10.0.0.3", "AA:BB:CC:00:00:02", alias=None, children=[socket])
    mac = add(main, strip)

    r = client.put(f"/api/devices/{mac}/name", json={"name": "Pump", "child_id": "SOCKET0"}).json()

    assert socket.alias == "Pump" and r["on_device"]
    assert device(client, mac)["children"][0]["name"] == "Pump"


def test_rename_falls_back_to_dashboard_when_the_plug_refuses(api):
    main, client = api
    mac = add(main, FakePlug("10.0.0.4", "AA:BB:CC:00:00:03", refuse_rename=True))

    r = client.put(f"/api/devices/{mac}/name", json={"name": "Kettle"}).json()

    assert r["custom_name"] == "Kettle" and not r["on_device"]
    assert "refused" in r["note"]
    assert device(client, mac)["name"] == "Kettle"

    r = client.put(f"/api/devices/{mac}/name", json={"name": ""}).json()
    assert r["custom_name"] is None and r["name"] == "Lamp"


def test_rename_offline_plug_is_dashboard_only(api):
    main, client = api
    plug = FakePlug("10.0.0.5", "AA:BB:CC:00:00:04")
    mac = add(main, plug, online=False)

    r = client.put(f"/api/devices/{mac}/name", json={"name": "Fan"}).json()

    assert plug.alias == "Lamp"
    assert r["custom_name"] == "Fan" and "offline" in r["note"]


def test_hidden_plug_is_not_polled_and_survives_restart(api):
    main, client = api
    plug = FakePlug("10.0.0.6", "AA:BB:CC:00:00:05")
    mac = add(main, plug)

    assert client.put(f"/api/devices/{mac}/hidden", json={"hidden": True}).status_code == 200
    assert device(client, mac)["hidden"] is True
    before = plug.updates
    import asyncio
    asyncio.run(main.registry.poll_once())
    assert plug.updates == before

    from app import layout
    assert mac in layout.hidden(main.DB)

    client.put(f"/api/devices/{mac}/hidden", json={"hidden": False})
    assert device(client, mac)["hidden"] is False
    assert plug.updates > before


def test_hiding_unknown_device_is_404(api):
    _, client = api
    assert client.put("/api/devices/FFFFFFFFFFFF/hidden", json={"hidden": True}).status_code == 404


def test_rediscovery_replaces_a_failing_connection(api, monkeypatch):
    main, _ = api
    stuck = FakePlug("10.0.0.7", "AA:BB:CC:00:00:06")
    healthy = FakePlug("10.0.0.8", "AA:BB:CC:00:00:07")
    mac_stuck, mac_ok = add(main, stuck), add(main, healthy)
    stuck.fail_updates = True
    import asyncio
    asyncio.run(main.registry.poll_once())
    assert main.registry.state[mac_stuck]["online"] is False

    fresh_stuck = FakePlug("10.0.0.7", "AA:BB:CC:00:00:06")
    fresh_ok = FakePlug("10.0.0.8", "AA:BB:CC:00:00:07")

    async def fake_discover(**_):
        return {"10.0.0.7": fresh_stuck, "10.0.0.8": fresh_ok}

    monkeypatch.setattr(main.Discover, "discover", fake_discover)
    asyncio.run(main.registry.discover())

    assert main.registry.devices[mac_stuck] is fresh_stuck and stuck.disconnected
    assert main.registry.devices[mac_ok] is healthy  # warm connection kept
    asyncio.run(main.registry.poll_once())
    assert main.registry.state[mac_stuck]["online"] is True
