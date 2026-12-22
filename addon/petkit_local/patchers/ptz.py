"""Turning the Purobot Ultra's camera.

The T6's camera sits on a motor (kernel module `pk_motor`, `/dev/motor`) and
turns horizontally through 180°: left and right, plus a one-press flip to one
end or the other. PetKit's app does it during a live view by sending
`{"cmd":"ptz_ctrl","payload":{"type":T,"ptz_dir":D}}` over Agora RTM. That never
touches PetKit's servers or any topic this add-on speaks. The box's own `agora`
process receives it and hands it to `ctrl` (read from T6 firmware, 2026-12-22):

* `agora`: the RTM handler copies `type`, `ptz_dir` and the app user's id into
  12 bytes and calls `dispatch_send_msg(0x1004, 2, &payload, 12)`, which writes
  `u16 msg_id, u16 src module` and the payload to the POSIX message queue
  `/msg_dispatch_%u` — here `/msg_dispatch_2`.
* `ctrl` registers as dispatch module 2 and installs
  `dispatch_set_handler(0x1004, dispatch_handler_pk_motor_ptz_ctrl)`. It is the
  process that holds `/dev/motor`, and it counts the camera's position itself:
  2500 steps span the 180°, step 0 at the left end. Type 0 moves 70 steps
  (about 5°). Type 1 moves 1000 (72°) from rest, or adds 500 to a turn already
  running that way, so no single turn crosses the range; direction 0 stops.
  Type 2 calls `pk_motor_turn_rotaring_camera`, which drives to 0° or 180°,
  alternating. It refuses while privacy mode has the motor locked or a
  cleaning cycle owns it, and answers on module 7 (agora's queue), so that
  answer goes nowhere once Local Camera Streaming has replaced agora.

`ctrl` also takes 0x1023 mode 5, which drives straight to an angle (what the
flip uses inside), but that path checks none of the locks above, so nothing
here sends it.

Neither half survives leaving the cloud: the box is told it has no Agora account
(`dev_video_device_info`), and Local Camera Streaming swaps `agora` for
`tserver`. So the same message is put on the queue from the box's own shell, by
`web/static/bin/ptz-mipsel` (a 57 KB static helper built from `ptz.c` beside
it), run through `user_cmd.run_cmd`. That works on an unpatched box: it is how
every patcher reaches one.

Nothing is installed. The first press after a boot has the box fetch the helper
into `/tmp` from the patcher download route, and every later press finds it
there. A reboot clears it, which is the whole uninstall. The file name carries
the helper's digest, so an add-on update that changes the helper is fetched
afresh instead of being shadowed by an older copy.

Where the camera points comes back in every state the box reports, as
`cameraPosition`: which third of the 180° (0 left, 1 middle, 2 right, from
`ctrl`'s `pk_motor_curr_location`). The Camera Position sensor reads it; the
step count itself is not reported.

Confirmed on a T6 (2026-12-22, two runs): `flip` swung the camera from one end
of its travel to the other; `left` and `right` each turned it part of the way,
and in the second run neither reached the end; `step-left` and `step-right`
nudged it; `stop` halted a turn.
"""
from __future__ import annotations

import hashlib
import logging
import os
from functools import lru_cache
from typing import Any

from petkit_local.devices.base import Device, Refused
from petkit_local.patchers.common import (
    download_base_for, get_staged_path, send_run_cmd, stage_file,
)

log = logging.getLogger(__name__)

#: The models whose camera turns. Only the T6 has been read and tested; the T7
#: also reports a `rotateAngle`, but nothing of its firmware has been read.
PTZ_DEVICE_TYPES = frozenset({"t6"})

#: The helper's verbs, as `ptz.c` spells them. `left`/`right` start a turn of
#: 1000 motor steps, `step-left`/`step-right` move 70, `stop` ends a turn, and
#: `flip` drives the camera to one end of its travel, alternating.
ACTIONS = frozenset({"left", "right", "stop", "flip", "step-left", "step-right"})

#: The helper as shipped, and the name the box downloads it under.
HELPER_NAME = "ptz-mipsel"
HELPER_LOCAL = os.path.join(os.path.dirname(__file__), "..", "web", "static", "bin", HELPER_NAME)


@lru_cache(maxsize=1)
def helper_bytes() -> bytes:
    """The shipped helper binary, read once."""
    with open(HELPER_LOCAL, "rb") as f:
        return f.read()


def helper_device_path() -> str:
    """Where the box keeps the helper: RAM-backed `/tmp`, named by its digest."""
    return f"/tmp/petkit_ptz_{hashlib.sha256(helper_bytes()).hexdigest()[:8]}"


def build_ptz_command(action: str, download_base: str) -> str:
    """The shell command that turns the camera, fetching the helper if needed.

    The download goes to a name unique to this run (`$$`, the shell's pid) and
    is renamed into place only once it is complete and executable, so a press
    that arrives while another one is still downloading can neither run nor
    keep a half-written file. A failed download removes its own leftovers.
    """
    path = helper_device_path()
    part = f"{path}.$$"
    return (f"[ -x {path} ] || (wget -q -O {part} {download_base}/{HELPER_NAME} "
            f"&& chmod +x {part} && mv {part} {path} || rm -f {part}); "
            f"{path} {action}")


async def send_ptz(device: Device, action: str, bridge: Any, api_url: str) -> tuple[str, str]:
    """Turn `device`'s camera.

    Args:
        bridge: The MQTT bridge, or None to queue for the HTTP heartbeat; see
            `common.send_run_cmd`, which picks between them.
        api_url: This add-on's base URL, which is where the box fetches the
            helper from.

    Returns:
        ``(transport, command)``: how the command left ("mqtt" or "heartbeat")
        and the shell command that was sent.

    Raises:
        Refused: The model has no turning camera, the action is unknown, or
            there is no address to give the box for the helper.
    """
    if device.device_type not in PTZ_DEVICE_TYPES:
        raise Refused(f"{device.device_type} has no turning camera")
    if action not in ACTIONS:
        raise Refused(f"unknown camera action {action!r}")
    base = download_base_for(api_url, device.petkit_id)
    if base is None:
        raise Refused("api_url names no host, so the device cannot fetch the helper")

    # Staged on demand rather than at startup: staging lives in /tmp, which an
    # add-on restart empties, and this is the one place that needs it.
    if get_staged_path(HELPER_NAME, device.petkit_id) is None:
        stage_file(HELPER_NAME, helper_bytes(), device.petkit_id)

    command = build_ptz_command(action, base)
    transport = await send_run_cmd(device, command, bridge)
    log.info("Camera %s for device %d sent over %s", action, device.petkit_id, transport)
    return transport, command
