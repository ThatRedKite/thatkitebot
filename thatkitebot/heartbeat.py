#region license
"""
MIT License

Copyright (c) 2019-present The Kitebot Team

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
#endregion

"""
Writes the heartbeat that docker/healthcheck.py reads.

CLOCK_BOOTTIME is used because the healthcheck compares it to the start time of the process in /proc.
"""

import asyncio
import json
import logging
import os
import time

TEMP_DIR = "/tmp/tkb"
HEARTBEAT_FILE = os.path.join(TEMP_DIR, "heartbeat")
LOGIN_FILE = os.path.join(TEMP_DIR, "last_login")

INTERVAL = 15  # seconds between two heartbeats
MAX_ACK_AGE = 90  # discord acknowledges a heartbeat roughly every 41 seconds
MIN_LOGIN_INTERVAL = 90  # discord resets the token after 1000 logins per day, 90s allows 960
REST_PROBE_INTERVAL = 60  # seconds between two test requests to the discord API
REST_PROBE_TIMEOUT = 30  # a test request taking longer than this is logged
GLOBAL_LOCK_TIMEOUT = 300  # global rate limits last seconds, a lock held for minutes is stuck

logger = logging.getLogger("global")


def gateway_alive(bot) -> bool:
    """Checks if the bot is ready and discord recently acknowledged a heartbeat."""
    if bot.is_closed() or not bot.is_ready() or bot.ws is None:
        return False

    # py-cord's public latency property keeps its last value when the acknowledgements stop
    keep_alive = bot.ws._keep_alive
    return keep_alive is not None and time.perf_counter() - keep_alive._last_ack < MAX_ACK_AGE


def write_heartbeat(loop_time: float, gateway_time: float, rest_time: float) -> None:
    os.makedirs(TEMP_DIR, exist_ok=True)
    # replace the file atomically so the healthcheck never reads a partial one
    with open(HEARTBEAT_FILE + ".tmp", "w") as f:
        json.dump({"loop": loop_time, "gateway": gateway_time, "rest": rest_time}, f)
    os.replace(HEARTBEAT_FILE + ".tmp", HEARTBEAT_FILE)


def _now() -> float:
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class RestProbe:
    """
    Checks that requests to the discord API still complete.

    The gateway can stay connected while every API request hangs, so the bot looks online but never replies.
    """

    def __init__(self, bot):
        self.bot = bot
        self.last_ok = _now()
        self.global_lock_since: float | None = None

    def release_stuck_global_lock(self) -> None:
        # py-cord clears this event during a global rate limit and only sets it again after sleeping.
        # if the sleeping request is cancelled, it stays cleared and every later request waits forever.
        global_over: asyncio.Event = self.bot.http._global_over
        if global_over.is_set():
            self.global_lock_since = None
            return

        if self.global_lock_since is None:
            self.global_lock_since = _now()
        elif _now() - self.global_lock_since > GLOBAL_LOCK_TIMEOUT:
            logger.error(f"The global rate limit lock was held for over {GLOBAL_LOCK_TIMEOUT}s, releasing it")
            global_over.set()
            self.global_lock_since = None

    async def _request(self) -> None:
        from discord.http import Route

        try:
            await self.bot.http.request(Route("GET", "/gateway"))
        except Exception as e:
            # an error response still means requests get through
            logger.debug(f"REST probe got an error response: {e!r}")
        self.last_ok = _now()

    async def run(self) -> None:
        while True:
            # never cancel the request: cancelling it during a global rate limit is what leaves py-cord stuck
            request = asyncio.create_task(self._request(), name="rest-probe-request")
            done, _ = await asyncio.wait({request}, timeout=REST_PROBE_TIMEOUT)
            if not done:
                logger.warning(f"A request to the discord API did not complete within {REST_PROBE_TIMEOUT}s")
                await request

            await asyncio.sleep(REST_PROBE_INTERVAL)


def _await_chain(coro) -> list[str]:
    """Follows a coroutine through everything it awaits, down to the line that is actually waiting."""
    frames = []
    while coro is not None and len(frames) < 30:
        frame = getattr(coro, "cr_frame", None) or getattr(coro, "ag_frame", None) or getattr(coro, "gi_frame", None)
        if frame is not None:
            frames.append(f'  File "{frame.f_code.co_filename}", line {frame.f_lineno}, in {frame.f_code.co_name}')
        coro = getattr(coro, "cr_await", None) or getattr(coro, "ag_await", None) or getattr(coro, "gi_yieldfrom", None)
    return frames


def dump_tasks(bot) -> None:
    """Logs every asyncio task and where it is waiting, to find out what a hung bot is stuck on."""
    tasks = asyncio.all_tasks()
    lines = [f"ASYNCIO TASK DUMP: {len(tasks)} tasks, global rate limit over: {bot.http._global_over.is_set()}"]
    for task in tasks:
        lines.append(f"--- {task.get_name()}")
        lines.extend(_await_chain(task.get_coro()))
    logger.error("\n".join(lines))


async def heartbeat_loop(bot) -> None:
    last_gateway = _now()
    probe = RestProbe(bot)
    # keep a reference so the task isn't garbage collected
    probe_task = asyncio.create_task(probe.run(), name="rest-probe")

    while True:
        try:
            now = _now()
            if gateway_alive(bot):
                last_gateway = now
            probe.release_stuck_global_lock()
            if probe_task.done():
                logger.error("The REST probe stopped, restarting it", exc_info=None if probe_task.cancelled() else probe_task.exception())
                probe_task = asyncio.create_task(probe.run(), name="rest-probe")
            write_heartbeat(now, last_gateway, probe.last_ok)
        except Exception:
            logger.exception("Failed to write the heartbeat")

        await asyncio.sleep(INTERVAL)


async def wait_for_login_slot(logger) -> None:
    """Delays the login if the previous one was very recent, so a crash loop can't exhaust the login limit."""
    try:
        with open(LOGIN_FILE) as f:
            elapsed = time.time() - float(f.read())
    except (OSError, ValueError):
        elapsed = MIN_LOGIN_INTERVAL

    if 0 <= elapsed < MIN_LOGIN_INTERVAL:
        logger.warning(f"Last login was {elapsed:.0f}s ago, waiting {MIN_LOGIN_INTERVAL - elapsed:.0f}s before logging in again")
        await asyncio.sleep(MIN_LOGIN_INTERVAL - elapsed)

    try:
        os.makedirs(TEMP_DIR, exist_ok=True)
        with open(LOGIN_FILE, "w") as f:
            f.write(str(time.time()))
    except OSError:
        logger.exception("Failed to store the login time")
