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

#region imports
import os
import logging
import json
import sys
import asyncio
import time
import faulthandler
import signal

from discord.abc import GuildChannel, PrivateChannel
from abc import ABC
from datetime import datetime
from pathlib import Path
from logging.handlers import RotatingFileHandler

import aiohttp
import psutil
import discord

from redis import asyncio as aioredis
from redis.exceptions import BusyLoadingError, ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError
from discord.ext import commands
from dulwich.repo import Repo
from thatkitebot.types.state import PartiallyCachedState

from .heartbeat import dump_tasks, heartbeat_loop, wait_for_login_slot
from .extensions import ENABLED_EXTENSIONS
from .tkb_redis.cache import RedisCacheAsync, RedisCacheSync
from .tkb_redis.encryption import MessageCacheCipher
#endregion

BOT_NAME = "ThatKiteBot"
__version__ = "4.1"
__author__ = "ThatRedKite and contributors"

TEMP_DIR = "/tmp/tkb/"
DATA_DIR = "/app/data"
DIR_NAME = "/app/thatkitebot"
LOG_DIR = "/var/log/thatkitebot"

EXTENSIONS = [extension.split(".")[-1] for extension in ENABLED_EXTENSIONS]

# this is a pretty dumb way of doing things, but it works
intents = discord.Intents.all()
intents.presences = False

# set up logging

#region Logging
logger = logging.getLogger("global")
discord_logger = logging.getLogger("discord")

if int(os.getenv("KITEBOT_DEBUG")) == 1:
    logger.setLevel(logging.DEBUG)
else:    
    logger.setLevel(logging.INFO)

if int(os.getenv("DISCORD_DEBUG")) == 1:
    discord_logger.setLevel(logging.DEBUG)
else:    
    discord_logger.setLevel(logging.INFO)

# append and rotate, so the log of a crashed run survives the restart
discord_handler = RotatingFileHandler(filename="/app/data/discord.log", encoding="utf-8", maxBytes=5 * 1024 * 1024, backupCount=3)
global_handler = logging.StreamHandler(sys.stdout)

discord_handler.setFormatter(logging.Formatter("%(asctime)s:%(levelname)s:%(name)s: %(message)s"))
global_handler.setFormatter(logging.Formatter("%(asctime)s:%(levelname)s:%(name)s: %(message)s"))

discord_logger.addHandler(discord_handler)
logger.addHandler(global_handler)
#endregion

# region settings
# check if the init_settings.json file exists and if not, create it
if not Path(os.path.join(DATA_DIR, "init_settings.json")).exists():
    print("No init_settings.json file found. Creating one now.")
    settings_dict_empty = {
        "discord token": "",
        "tenor api key": "",
        "prefix": "+",
        "redis hostname": "thatkitebot_redis",
        "redis cache hostname": "thatkitebot_redis_cache",
    }

    # write the dict as json to the init_settings.json file with the json library
    with open(os.path.join(DATA_DIR, "init_settings.json"), "w") as f:
        # dump the dict as json to the file with an indent of 4 and support for utf-8
        json.dump(settings_dict_empty, f, indent=4, ensure_ascii=False)
    # make the user 1000 the owner of the file, so they can edit it
    os.chown(os.path.join(DATA_DIR, "init_settings.json"), 1000, 1000)

    # exit the program
    exit(1)

class InitSettings:
    def __init__(self, settings_dict: dict, **kwargs):
        # first try to get settings from the dict, then try to get it from kwargs and raise KeyError if that fails
        self.discord_token: str = settings_dict.get("discord token") or kwargs["discord_token"]
        self.tenor_token: str = settings_dict.get("tenor api key") or kwargs["tenor_token"]
        self.prefix: str = settings_dict.get("prefix") or kwargs["prefix"]

        # same as above except with get in both cases to avoid KeyError since these are not guaranteed to be present
        # and can also be given a reasonable default value (unlike the tokens)
        self.redis_hostname: str = settings_dict.get("redis hostname", kwargs.get("redis_hostname", "thatkitebot_redis"))
        self.redis_cache_hostname: str = settings_dict.get("redis cache hostname", kwargs.get("redis_cache_hostname", "thatkitebot_redis_cache"))

# load the init_settings.json file with the json library
with open(os.path.join(DATA_DIR, "init_settings.json"), "r") as f:
    try:
        init_settings = InitSettings(json.load(f))

    except json.decoder.JSONDecodeError:
        print("init_settings.json is not valid json. Please fix it.")
        exit(1)
    
    except KeyError as e:
        print("init_settings.json does not contain all required fields ('discord token', 'tenor api key', 'prefix'). Exiting.")
        exit(1)

#end region


# region bot class
class ThatKiteBot(commands.Bot, ABC):
    def _get_state(self, **options: discord.Any) -> PartiallyCachedState:
        return PartiallyCachedState(
            dispatch=self.dispatch,
            handlers=self._handlers,
            hooks=self._hooks,
            http=self.http,
            loop=self.loop,
            cache=self.sync_cache,
            **options,
    )
    
    def __init__(self, init_settings: InitSettings, help_command=None, description=None, **options):
        self.logger = logger
        self._connection = None
        self.case_insensitive = True

        self.redis_host = init_settings.redis_hostname
        self.redis_host_cache = init_settings.redis_cache_hostname

        self.logger.info("Redis: Trying to connect")
        try:
            conn_pool = aioredis.ConnectionPool(host=self.redis_host, socket_keepalive=False, db=1, decode_responses=True)
            conn_pool_repost = aioredis.ConnectionPool(host=self.redis_host, socket_keepalive=False, db=2, decode_responses=True)
            conn_pool_welcome = aioredis.ConnectionPool(host=self.redis_host, socket_keepalive=False, db=3, decode_responses=True)
            conn_pool_bookmarks = aioredis.ConnectionPool(host=self.redis_host, socket_keepalive=False, db=4, decode_responses=True)
            conn_pool_starboard = aioredis.ConnectionPool(host=self.redis_host, socket_keepalive=False, db=5, decode_responses=True)
            conn_pool_persistent_cache = aioredis.ConnectionPool(host=self.redis_host, socket_keepalive=False, db=6, decode_responses=False)

            # db 0 is free at the moment as it formerly contained the auth stuff
            # this initializes all the different redis connections needed to run kitebot
            self.redis = aioredis.Redis(connection_pool=conn_pool)
            self.redis_repost = aioredis.Redis(connection_pool=conn_pool_repost)
            self.redis_welcomes = aioredis.Redis(connection_pool=conn_pool_welcome)
            self.redis_bookmarks = aioredis.Redis(connection_pool=conn_pool_bookmarks)
            self.redis_starboard = aioredis.Redis(connection_pool=conn_pool_starboard)
            self.persistent_cache = aioredis.Redis(connection_pool=conn_pool_persistent_cache)

            # initialize the async and the normal cache classes and the crypto
            self.message_cache_cipher = MessageCacheCipher()
            self.r_cache = RedisCacheAsync(self, auto_exec=False, host=self.redis_host_cache, persistent_host=self.redis_host)
            self.sync_cache = RedisCacheSync(self, auto_exec=False, host=self.redis_host_cache, persistent_host=self.redis_host)

            # wait until both redis instances accept commands (they might still be starting or loading)
            for attempt in range(30):
                try:
                    self.sync_cache.lut.ping()
                    self.sync_cache.message_cache.ping()
                    break
                except (RedisConnectionError, RedisTimeoutError):
                    if attempt == 29:
                        raise
                    time.sleep(1)

            if self.message_cache_cipher.enabled:
                # we only enter after a restart, old key is gone
                # nuke the DB from orbit
                self.sync_cache.message_cache.flushdb(asynchronous=True)
            
            self.settings_lock = asyncio.Lock()
            self.cache_lock = self.r_cache.lock

            self.logger.info("Redis: Connection successful")

        except (RedisConnectionError, RedisTimeoutError):
            self.logger.critical("Redis: connection failed. Exiting.")
            exit(1)

        # do all the original init stuff
        super().__init__(init_settings.prefix, help_command=help_command, description=description, **options)

        # paths
        self.dir_name = DIR_NAME
        self.data_dir = "/app/data/"
        self.temp_dir = "/tmp/"

        # info
        self.version = __version__
        self.start_time = datetime.now()
        self.pid = os.getpid()
        self.process = psutil.Process(os.getpid())

        r = Repo('.')
        self.git_hash = r.head().decode("utf-8")
        r.close()

        del r

        # settings
        self.debug_mode = int(os.getenv("KITEBOT_DEBUG")) == 1
        self.tenor_token = init_settings.tenor_token
        self.enable_voice = False  # global override for deactivating voice commands
        
        # sessions
        self.aiohttp_session = None  # give the aiohttp session an initial value
        self.process_pool = None
        self.last_online = 0
        
        # bot status info
        self.cpu_usage = 0

        self.events_hour = 0
        self.events_total = 0

        self.command_invokes_hour = 0
        self.command_invokes_total = 0
        

    async def get_or_fetch_channel(self, channel_id: int) -> GuildChannel | PrivateChannel | discord.Thread:
        if (channel := self.get_channel(channel_id)) is not None:
            return channel
        
        if (channel := await super().fetch_channel(channel_id)) is not None:
            return channel
        
        return None
    

    async def get_or_fetch_message(self, message_id: int, channel_id: int=None) -> discord.Message:
        if (message := self.get_message(message_id)) is not None:
            return message
        
        if channel_id and (channel := await self.get_or_fetch_channel(channel_id)) is not None:
            if (message := await channel.fetch_message(message_id)) is not None:
                return message
        
        return None

    async def fetch_channel(self, channel_id: int, /) -> GuildChannel | PrivateChannel | discord.Thread:
        return await self.get_or_fetch_channel(channel_id)
    
    async def mass_delete_raw(self, payload: discord.RawBulkMessageDeleteEvent):
        async with self.cache_lock:
            await self.r_cache.mass_expire_messages(payload.message_ids, payload.guild_id, payload.channel_id)

    async def delete_message_raw(self, payload: discord.RawMessageDeleteEvent):
        async with self.cache_lock:
            await self.r_cache.expire_message_now(payload.message_id, payload.guild_id, payload.channel_id)

           
    # let's use this to set up some stuff that requires asyncio stuff to work
    async def start(self, token: str, *, reconnect: bool = True) -> None:
        # write the heartbeat for the docker healthcheck; keep a reference so it isn't garbage collected
        self.heartbeat_task = asyncio.create_task(heartbeat_loop(self))
        # lets the healthcheck log what every task is waiting on before it kills a bot that stopped responding
        asyncio.get_running_loop().add_signal_handler(signal.SIGUSR2, dump_tasks, self)

        # set up the aiohttp client
        self.logger.info("Starting aiohttp client…")
        headers = {"User-Agent": f"ThatKiteBot/{__version__}"}
        self.aiohttp_session = aiohttp.ClientSession(headers=headers)

        # try to get and set the last online thingies
        for _ in range(0,60):
            try:
                self.last_online = int(await self.redis.get("last") or 0)
            except BusyLoadingError:
                await asyncio.sleep(1)
                continue
            else:
                break

        await self.redis.set("last", int(datetime.now().timestamp()))
        # load the cogs aka extensions
        self.load_extensions(*ENABLED_EXTENSIONS, store=False)
        self.logger.info(f"Loaded {len(ENABLED_EXTENSIONS)} extensions: [{','.join(EXTENSIONS)}]")

        await wait_for_login_slot(self.logger)
        self.logger.info("Logging into Discord…")
        await self.login(token)

        self.logger.info("Trying to connect to Discord…")
        await self.connect(reconnect=reconnect)
#endregion


#region init
def main():
    # lets the healthcheck dump the stack of a hung bot into the docker logs before killing it
    faulthandler.register(signal.SIGUSR1, all_threads=True)

    bot = ThatKiteBot(init_settings=init_settings, intents=intents, max_messages=None)
    logger.info(f"Starting {BOT_NAME} version {__version__} ({bot.git_hash})")

    # try to start the bot with the token from the init_settings.json file and catch any login errors
    try:
        bot.run(init_settings.discord_token)

    except discord.LoginFailure:
        logger.critical("Login failed. Check your token. If you don't have a token, get one from https://discordapp.com/developers/applications/me")
        exit(1)

#endregion
