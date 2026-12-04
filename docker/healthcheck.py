"""
Docker healthcheck for the bot, run as its own process so it still works when the bot hangs.

Docker does not restart unhealthy containers on its own. If the bot is beyond saving, this kills it, the container
exits and the restart policy brings it back. Needs `init: true`, because PID 1 can't be killed from inside.
Keep this free of imports from the bot.
"""

import json
import os
import signal
import sys
import time

HEARTBEAT_FILE = "/tmp/tkb/heartbeat"

START_GRACE = 300  # time the bot has to write its first heartbeat
LOOP_TIMEOUT = 120  # event loop did not run for this long
GATEWAY_UNHEALTHY = 120  # no connection to discord, only report it
GATEWAY_TIMEOUT = 600  # no connection to discord and py-cord did not manage to reconnect
REST_UNHEALTHY = 180  # requests to the discord API hang, only report it
REST_TIMEOUT = 600  # requests to the discord API hang, the bot looks online but can't reply


def find_bot() -> int | None:
    """Returns the PID of the bot, which is the direct child of the init process."""
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read().split(b"\0")
        except (OSError, IndexError):
            continue  # process is already gone

        if ppid == 1 and b"thatkitebot" in cmdline:
            return int(pid)

    return None


def started_at(pid: int) -> float:
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")


def read_heartbeat() -> dict | None:
    try:
        with open(HEARTBEAT_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def evaluate(now: float, started: float, heartbeat: dict | None) -> tuple[str, str]:
    """Returns "ok", "unhealthy" or "kill" and the reason."""
    # a heartbeat from before the process started belongs to the previous run
    if heartbeat is None or heartbeat["loop"] < started - 1:
        age = now - started
        return ("kill" if age > START_GRACE else "unhealthy"), f"no heartbeat {age:.0f}s after start"

    loop_age = now - heartbeat["loop"]
    if loop_age > LOOP_TIMEOUT:
        return "kill", f"event loop stalled for {loop_age:.0f}s"

    gateway_age = now - heartbeat["gateway"]
    if gateway_age > GATEWAY_TIMEOUT:
        return "kill", f"not connected to discord for {gateway_age:.0f}s"
    if gateway_age > GATEWAY_UNHEALTHY:
        return "unhealthy", f"not connected to discord for {gateway_age:.0f}s"

    # heartbeats from before the REST probe existed don't have this
    if "rest" in heartbeat:
        rest_age = now - heartbeat["rest"]
        if rest_age > REST_TIMEOUT:
            return "kill", f"no request to the discord API completed for {rest_age:.0f}s"
        if rest_age > REST_UNHEALTHY:
            return "unhealthy", f"no request to the discord API completed for {rest_age:.0f}s"

    return "ok", "ok"


def main() -> int:
    pid = find_bot()
    if pid is None:
        print("bot process not found")
        return 1

    result, reason = evaluate(time.clock_gettime(time.CLOCK_BOOTTIME), started_at(pid), read_heartbeat())
    print(reason)

    if result == "kill":
        message = f"HEALTHCHECK: {reason}, dumping stack and killing the bot\n"
        try:
            # also write to the bot's stderr, so the reason shows up in the docker logs
            with open(f"/proc/{pid}/fd/2", "w") as f:
                f.write(message)
        except OSError:
            pass
        if "event loop" not in reason:
            # the event loop still runs, so the bot can log what each asyncio task is waiting on
            os.kill(pid, signal.SIGUSR2)
            time.sleep(2)
        os.kill(pid, signal.SIGUSR1)  # faulthandler dumps the stack of every thread
        time.sleep(1)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    return 0 if result == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
