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

The box runs the helper only after its MD5 matches the one carried in the same
command, checked on the download before it is kept and on every copy before it
runs. So a download that was swapped on the network, cut short, or served stale
is never executed: the helper is exactly as trusted as the `run_cmd` naming it,
which can already run anything on the box. MD5 because it is the only digest
the T6's busybox has (no `sha256sum`), and PetKit's own update scripts check
their images with it too; replacing one fixed, known file would take a second
preimage, which MD5's known weaknesses do not give.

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


def helper_md5() -> str:
    """The MD5 the box checks the helper against before it runs it.

    Not `common.md5hex`, which is documented as a transfer check only: this one
    guards what the box executes (see the module docstring for why MD5).
    """
    return hashlib.md5(helper_bytes()).hexdigest()


def build_ptz_command(action: str, download_base: str) -> str:
    """The shell command that turns the camera, fetching the helper if needed.

    `$P` is the helper's place on the box and `$M` its MD5. A copy already
    there runs only if `md5sum` finds `$M`; otherwise it is fetched again. The
    download goes to a name unique to this run (`$$`, the shell's pid) and is
    renamed into place only once it is complete, matches `$M` and is
    executable, so a press that arrives mid-download can neither run nor keep a
    half-written file, and a failed or mismatched download removes itself. The
    final check runs on the copy about to execute. `grep` is not anchored with
    `^`: the 32-character hash cannot occur in the file name after it.
    """
    return (f"P={helper_device_path()}; M={helper_md5()}; "
            f"md5sum $P | grep -q $M || (wget -q -O $P.$$ {download_base}/{HELPER_NAME} "
            f"&& md5sum $P.$$ | grep -q $M && chmod +x $P.$$ && mv $P.$$ $P "
            f"|| rm -f $P.$$); "
            f"md5sum $P | grep -q $M && $P {action}")


def _holds(path: str, data: bytes) -> bool:
    """Whether the file at `path` is exactly `data`; unreadable counts as no."""
    try:
        with open(path, "rb") as f:
            return f.read() == data
    except OSError:
        return False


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
        Refused: The model has no turning camera, the action is unknown (or
            not even a string, as a raw panel payload can make it), or there is
            no usable address to give the box for the helper.
    """
    if device.device_type not in PTZ_DEVICE_TYPES:
        raise Refused(f"{device.device_type} has no turning camera")
    if not isinstance(action, str) or action not in ACTIONS:
        raise Refused(f"unknown camera action {action!r}")
    base = download_base_for(api_url, device.petkit_id)
    if base is None:
        raise Refused("api_url has no usable host and port, so the box cannot fetch the helper")

    # Staged on demand rather than at startup: staging lives in /tmp, which an
    # add-on restart usually empties, and this is the one place that needs it.
    # Staged again whenever the copy there is not the shipped helper (a /tmp
    # that outlived an update, or a write cut short), so the route never serves
    # bytes the command's MD5 would make the box refuse.
    data = helper_bytes()
    staged = get_staged_path(HELPER_NAME, device.petkit_id)
    if staged is None or not _holds(staged, data):
        stage_file(HELPER_NAME, data, device.petkit_id)

    command = build_ptz_command(action, base)
    transport = await send_run_cmd(device, command, bridge)
    log.info("Camera %s for device %d sent over %s", action, device.petkit_id, transport)
    return transport, command
