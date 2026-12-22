"""Turning the Purobot Ultra's camera (`patchers/ptz.py`).

A turn is a shell command for the box's own `ctrl`, not a `thing/service`
publish, so the parts that matter are: only the T6 is offered it, every button
reaches the helper with its own verb, the box runs only a helper whose MD5
matches, and both delivery paths (Home Assistant and the panel) send it as a
`run_cmd` instead of publishing a service nobody handles. Where the camera
points comes back in the box's own state, as `cameraPosition`.
"""
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from petkit_local.devices.base import Device, Refused
from petkit_local.devices.ble import BLERegistry
from petkit_local.devices.registry import DeviceRegistry
from petkit_local.devices.state_parsers import normalize_property_params, parse_state_report
from petkit_local.ha.categories import get_entities_for_device
from petkit_local.ha.commands import ALL_ACTIONS, CAMERA_PTZ
from petkit_local.ha.discovery import build_discovery_payload
from petkit_local.ha.entities.buttons import LITTER_T6_CAMERA_BUTTONS
from petkit_local.ha.publisher import HAPublisher
from petkit_local.patchers import ptz
from petkit_local.patchers.common import (
    cleanup_staged, download_base_for, get_staged_path, stage_file,
)
from petkit_local.patchers.verify import elf_arch
from petkit_local.web.hub import EventHub
from petkit_local.web.panel import create_panel_app
from tests._fakes import FakeMessage, FakeMqttClient

API_URL = "http://192.168.1.20:8080/"
CAMERA_KEYS = {e.key for e in LITTER_T6_CAMERA_BUTTONS}

#: Each camera button and the helper verb it must send.
BUTTON_VERBS = {
    "camera_flip": "flip",
    "camera_turn_left": "left",
    "camera_turn_right": "right",
    "camera_nudge_left": "step-left",
    "camera_nudge_right": "step-right",
    "camera_stop": "stop",
}

#: Each helper verb and the (type, ptz_dir) `ctrl`'s 0x1004 handler takes for it.
VERB_MESSAGES = {
    "flip": (2, 0),
    "left": (1, -1),
    "right": (1, 1),
    "stop": (1, 0),
    "step-left": (0, -1),
    "step-right": (0, 1),
}


class FakeBridge:
    """The two methods `send_ptz` and the router call on the real bridge."""

    def __init__(self) -> None:
        self.user_get: list[tuple[int, dict]] = []
        self.services: list[tuple[int, str, dict]] = []

    async def publish_user_get(self, device, payload):
        self.user_get.append((device.petkit_id, payload))
        return True

    async def publish_to_device(self, device, suffix, payload):
        self.services.append((device.petkit_id, suffix, payload))


@pytest.fixture
def unstage():
    """Drop whatever a test staged, so /tmp/petkit_patcher stays as found."""
    ids: list[int] = []
    yield ids
    for device_id in ids:
        cleanup_staged(ptz.HELPER_NAME, device_id)


def _t6(petkit_id: int = 4321, mqtt: bool = False) -> Device:
    d = Device(device_type="t6", petkit_id=petkit_id, serial_number="SN")
    d.mqtt_connected = mqtt
    return d


# --- the shipped helper ---

def test_the_helper_is_a_static_mips_binary_matching_its_readme():
    data = ptz.helper_bytes()
    assert elf_arch(data) == "mips"
    # ELF32 little-endian, an executable (e_type 2) for MIPS (e_machine 8)...
    assert data[4:6] == b"\x01\x01"
    assert struct.unpack_from("<HH", data, 16) == (2, 8)
    # ...and static: no program header asks for an interpreter (PT_INTERP, 3)
    # or dynamic linking (PT_DYNAMIC, 2). It must need nothing of the box's.
    phoff = struct.unpack_from("<I", data, 28)[0]
    phentsize, phnum = struct.unpack_from("<HH", data, 42)
    types = {struct.unpack_from("<I", data, phoff + i * phentsize)[0] for i in range(phnum)}
    assert not types & {2, 3}
    readme = (Path(ptz.HELPER_LOCAL).parent / "README.md").read_text()
    assert hashlib.sha256(data).hexdigest() in readme, \
        "ptz-mipsel changed without its SHA-256 in web/static/bin/README.md"


def test_the_helper_lives_in_ram_under_a_name_that_tracks_its_contents():
    path = ptz.helper_device_path()
    assert path.startswith("/tmp/")
    assert hashlib.sha256(ptz.helper_bytes()).hexdigest()[:8] in path


# --- the command ---

@pytest.mark.skipif(not all(shutil.which(t) for t in ("sh", "md5sum", "grep")),
                    reason="needs sh, md5sum and grep, as the box has")
def test_the_box_runs_only_a_helper_whose_md5_matches(tmp_path, monkeypatch):
    """The real command under `sh`, with a stand-in helper and `wget`."""
    good = b"#!/bin/sh\necho ran $1\n"
    helper = tmp_path / "helper"
    served = tmp_path / "served"
    fetches = tmp_path / "fetches"
    monkeypatch.setattr(ptz, "helper_bytes", lambda: good)
    monkeypatch.setattr(ptz, "helper_device_path", lambda: str(helper))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Called as `wget -q -O <file> <url>`.
    (bin_dir / "wget").write_text(f'#!/bin/sh\necho "$4" >> {fetches}\ncp {served} "$3"\n')
    (bin_dir / "wget").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    cmd = ptz.build_ptz_command("flip", "http://h/patcher/download/5")

    def press() -> str:
        return subprocess.run(["sh", "-c", cmd], env=env, capture_output=True,
                              text=True, check=False).stdout

    def fetched() -> int:
        return len(fetches.read_text().splitlines()) if fetches.exists() else 0

    served.write_bytes(b"#!/bin/sh\necho swapped\n")   # tampered on the way
    assert press() == "" and not helper.exists()
    served.write_bytes(good)
    assert press() == "ran flip\n" and fetched() == 2
    assert press() == "ran flip\n" and fetched() == 2  # the kept copy, checked again
    helper.write_bytes(b"#!/bin/sh\necho stale\n")     # a copy that no longer matches
    assert press() == "ran flip\n" and fetched() == 3
    assert fetches.read_text().splitlines() == [f"http://h/patcher/download/5/{ptz.HELPER_NAME}"] * 3
    # No half-downloaded `.<pid>` file is ever left behind.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bin", "fetches", "helper", "served"]


def test_the_command_survives_every_layer_it_crosses():
    """No quotes or backslashes: it travels as a JSON string inside a heartbeat
    body or an MQTT payload before reaching `system()`, and the SSH patcher's
    notes record what quoting did across those layers. It also fits the 512
    bytes ctrl's topic-side run_cmd allows, in case it is ever routed there."""
    cmd = ptz.build_ptz_command("step-right", "http://192.168.100.200:65535/patcher/download/1234567890")
    assert not set(cmd) & {"'", '"', "\\"}
    assert len(cmd) < 512


@pytest.mark.parametrize("api_url, base", [
    ("http://192.168.1.20:8080/", "http://192.168.1.20:8080/patcher/download/5"),
    ("http://pk.lan/", "http://pk.lan:80/patcher/download/5"),
    ("", None),
    ("nonsense", None),
    ("http://pk.lan:notaport/", None),   # urlparse raises on .port
    ("http://pk.lan:70000/", None),
    ("http://[::1/", None),              # urlparse itself raises
])
def test_the_download_base_comes_from_api_url_or_not_at_all(api_url, base):
    assert download_base_for(api_url, 5) == base


# --- the entities ---

def test_only_the_t6_gets_camera_controls():
    controls = CAMERA_KEYS | {"camera_position"}
    for dtype in ("t3", "t4", "t5", "t7", "d4h", "d4sh", "w7h"):
        d = Device(device_type=dtype, petkit_id=1, serial_number="SN")
        keys = {e.key for e in get_entities_for_device(d)}
        assert not keys & controls, f"{dtype} offered a camera turn"
    t6 = {e.key for e in get_entities_for_device(_t6())}
    assert controls <= t6


@pytest.mark.parametrize("key, verb", sorted(BUTTON_VERBS.items()))
def test_each_camera_button_sends_its_own_verb(key, verb):
    assert ALL_ACTIONS[key](_t6()) == (CAMERA_PTZ, {"ptz": verb})


def test_the_buttons_and_the_helper_agree_on_every_verb():
    assert set(BUTTON_VERBS) == CAMERA_KEYS
    assert set(BUTTON_VERBS.values()) == set(ptz.ACTIONS) == set(VERB_MESSAGES)
    # And the helper's source sends each verb as the message `ctrl` expects.
    # The shipped binary is built from it reproducibly; see its README.
    src = (Path(ptz.HELPER_LOCAL).parent / "ptz.c").read_text()
    table = {verb: (int(t), int(d)) for verb, t, d in re.findall(
        r'strcmp\(a, "([a-z-]+)"\)\)\s*\{ m\.type = (-?\d); m\.dir = (-?\d); \}', src)}
    assert table == VERB_MESSAGES


def test_where_the_camera_points_reads_from_either_transport_as_a_third():
    # `ctrl` writes `cameraPosition` into every state it sends, so a state report
    # and a property post must both carry it, or the sensor goes blank on one.
    assert parse_state_report("t6", {"cameraPosition": 1})["cameraPosition"] == 1
    assert normalize_property_params("t6", {"cameraPosition": 2})["cameraPosition"] == 2

    from jinja2 import Template
    e = next(e for e in get_entities_for_device(_t6()) if e.key == "camera_position")
    p = build_discovery_payload(entity=e, device_id=1, device_type="t6", device_name="dev",
                                serial_number="SN", state_topic="petkit-local/1/state")

    def shown(value):
        return Template(p["value_template"]).render(value_json={"state": {"cameraPosition": value}})

    assert [shown(v) for v in (0, 1, 2)] == ["Left", "Middle", "Right"]
    assert shown(255) == "255"  # ctrl's out-of-range code stays visible


# --- send_ptz ---

async def test_a_device_on_mqtt_gets_the_command_on_user_get(unstage):
    d = _t6(mqtt=True)
    unstage.append(d.petkit_id)
    bridge = FakeBridge()

    transport, cmd = await ptz.send_ptz(d, "flip", bridge, API_URL)

    assert transport == "mqtt"
    assert bridge.user_get == [(d.petkit_id, {"msgType": 0, "user_cmd": {"run_cmd": cmd}})]
    assert f"http://192.168.1.20:8080/patcher/download/{d.petkit_id}/{ptz.HELPER_NAME}" in cmd
    # The helper the box will fetch is staged, byte for byte.
    staged = get_staged_path(ptz.HELPER_NAME, d.petkit_id)
    assert staged and Path(staged).read_bytes() == ptz.helper_bytes()
    assert d.command_queue == []


async def test_a_device_on_the_heartbeat_gets_it_queued(unstage):
    d = _t6(mqtt=False)
    unstage.append(d.petkit_id)

    transport, cmd = await ptz.send_ptz(d, "stop", None, API_URL)

    assert transport == "heartbeat"
    assert [json.loads(c) for c in d.command_queue] == [
        {"msgType": 0, "user_cmd": {"run_cmd": cmd}}]


async def test_a_stale_staged_helper_is_replaced_before_the_box_fetches_it(unstage):
    # A /tmp that outlived an update, or a write cut short: the route would
    # serve bytes the command's MD5 makes the box refuse.
    d = _t6()
    unstage.append(d.petkit_id)
    stage_file(ptz.HELPER_NAME, b"the helper from before an update", d.petkit_id)

    await ptz.send_ptz(d, "stop", None, API_URL)

    staged = get_staged_path(ptz.HELPER_NAME, d.petkit_id)
    assert staged and Path(staged).read_bytes() == ptz.helper_bytes()


@pytest.mark.parametrize("device_type, action, api_url", [
    ("t5", "flip", API_URL),                 # no turning camera
    ("t6", "spin", API_URL),                 # not a helper verb
    ("t6", ["flip"], API_URL),               # not even a string (a raw panel payload)
    ("t6", "flip", ""),                      # no address for the box to fetch from
    ("t6", "flip", "nonsense"),
    ("t6", "flip", "http://pk.lan:notaport/"),
])
async def test_what_cannot_be_turned_is_refused_and_nothing_is_sent(device_type, action, api_url):
    d = Device(device_type=device_type, petkit_id=99, serial_number="SN")
    bridge = FakeBridge()
    with pytest.raises(Refused):
        await ptz.send_ptz(d, action, bridge, api_url)
    assert bridge.user_get == [] and d.command_queue == []


# --- the two delivery paths ---

async def _press_in_home_assistant(key: str, bridge: FakeBridge | None) -> Device:
    """Publish a T6 to a fake Home Assistant and press one of its buttons."""
    reg = DeviceRegistry()
    dev = reg.get_or_create(petkit_id=1, device_type="t6", serial_number="SN")
    dev.mqtt_connected = bridge is not None
    pub = HAPublisher(reg, {"api_url": API_URL})
    pub._client = FakeMqttClient()
    pub._connected = True
    if bridge is not None:
        pub.set_command_sink(bridge)
    await pub.publish_discovery(dev)

    index = pub._commands._entity_index[1]
    suffix = next(s for s, e in index.items() if e.key == key)
    await pub._commands.handle_command(
        FakeMessage(f"petkit-local/1/cmd/{suffix}", key.encode()))
    return dev


async def test_home_assistant_sends_a_run_cmd_not_a_service(unstage):
    unstage.append(1)
    bridge = FakeBridge()

    await _press_in_home_assistant("camera_flip", bridge)

    assert len(bridge.user_get) == 1
    assert bridge.user_get[0][1]["user_cmd"]["run_cmd"].endswith(" flip")
    assert bridge.services == [], "a camera turn was published as a thing/service"


async def test_home_assistant_queues_a_turn_when_the_device_broker_is_off(unstage):
    # `--no-mqtt` wires no bridge at all. The router has the add-on's address
    # from the config, so the press still goes out, by heartbeat.
    unstage.append(1)

    dev = await _press_in_home_assistant("camera_stop", None)

    assert [json.loads(c)["user_cmd"]["run_cmd"].endswith(" stop")
            for c in dev.command_queue] == [True]


async def test_the_panel_queues_it_when_the_device_has_no_session(unstage):
    reg = DeviceRegistry()
    dev = reg.get_or_create(petkit_id=1, device_type="t6", serial_number="SN")
    unstage.append(1)
    app = create_panel_app(reg, BLERegistry(), EventHub(), {"api_url": API_URL}, None)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        r = await client.post("/api/devices/1/command",
                              data=json.dumps({"action": "camera_turn_left"}))
        body = await r.json()
    finally:
        await client.close()

    assert body["ok"] and body["delivered"] == "heartbeat-queue"
    assert body["suffix"] == CAMERA_PTZ
    assert body["envelope"]["run_cmd"].endswith(" left")
    assert [json.loads(c)["user_cmd"]["run_cmd"] for c in dev.command_queue] == [
        body["envelope"]["run_cmd"]]


async def test_the_panel_refuses_a_turn_for_a_model_without_one():
    reg = DeviceRegistry()
    reg.get_or_create(petkit_id=1, device_type="t5", serial_number="SN")
    app = create_panel_app(reg, BLERegistry(), EventHub(), {"api_url": API_URL}, None)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        r = await client.post("/api/devices/1/command",
                              data=json.dumps({"action": "camera_flip"}))
        assert r.status == 400
    finally:
        await client.close()
