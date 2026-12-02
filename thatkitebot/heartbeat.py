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

logger = logging.getLogger("global")


def gateway_alive(bot) -> bool:
    """Checks if the bot is ready and discord recently acknowledged a heartbeat."""
    if bot.is_closed() or not bot.is_ready() or bot.ws is None:
        return False

    # py-cord's public latency property keeps its last value when the acknowledgements stop
    keep_alive = bot.ws._keep_alive
    return keep_alive is not None and time.perf_counter() - keep_alive._last_ack < MAX_ACK_AGE


def write_heartbeat(loop_time: float, gateway_time: float) -> None:
    os.makedirs(TEMP_DIR, exist_ok=True)
    # replace the file atomically so the healthcheck never reads a partial one
    with open(HEARTBEAT_FILE + ".tmp", "w") as f:
        json.dump({"loop": loop_time, "gateway": gateway_time}, f)
    os.replace(HEARTBEAT_FILE + ".tmp", HEARTBEAT_FILE)


async def heartbeat_loop(bot) -> None:
    last_gateway = time.clock_gettime(time.CLOCK_BOOTTIME)
    while True:
        try:
            now = time.clock_gettime(time.CLOCK_BOOTTIME)
            if gateway_alive(bot):
                last_gateway = now
            write_heartbeat(now, last_gateway)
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
