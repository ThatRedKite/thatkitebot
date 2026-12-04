#region License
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
import asyncio
import logging
from datetime import timedelta
from typing import Optional, Union
from threading import Lock

import discord.state
import discord
from redis import asyncio as aioredis
import redis as syncredis
from redis.backoff import NoBackoff
from redis.retry import Retry

from thatkitebot.base.channels import get_channel

from .exceptions import *
from .util import compress_data, decompress_data
from .serialization import channel_to_dict, guild_to_dict, user_to_dict, message_to_dict
from .settings import RedisFlags

from thatkitebot.types.message import Message
#endregion

logger = logging.getLogger("global")

# the sync client runs on the event loop, so it has to give up quickly
SYNC_OPTIONS = dict(socket_timeout=2, socket_connect_timeout=2, retry=Retry(NoBackoff(), 1))

class LUT_Keys(discord.Enum):
    AUTHOR = "id_to_author"
    CHANNEL = "id_to_channel"
    GUILD = "id_to_guild"
    CHANNEL_TO_GUILD = "channel_to_guild"


#region async class
class RedisCacheAsync:
    def __init__(self,bot: discord.Bot, auto_exec=False, **kwargs):
        
        self.bot = bot
        self.auto_exec = auto_exec

        self.autoexpire: timedelta = timedelta(weeks=2)
        self.persistent_host = kwargs.get("persistent_host", "thatkitebot_redis")
        self.host = kwargs.get("host", "thatkitebot_redis_cache") 
        
        self.lut            =   aioredis.Redis(host=self.persistent_host, db=15, decode_responses=False)
        self.user_flags     =   aioredis.Redis(host=self.persistent_host, db=1, decode_responses=False)
        self.message_cache  =   aioredis.Redis(host=self.host, db=0, decode_responses=False)
        self.guild_cache    =   aioredis.Redis(host=self.host, db=1, decode_responses=False)
        self.channel_cache  =   aioredis.Redis(host=self.host, db=2, decode_responses=False)
        self.user_cache     =   aioredis.Redis(host=self.host, db=3, decode_responses=False)
        
        self.id_pipeline        =   self.lut.pipeline(transaction=True)
        self.message_pipeline   =   self.message_cache.pipeline(transaction=False)
        self.channel_pipeline   =   self.channel_cache.pipeline(transaction=True)
        self.guild_pipeline     =   self.guild_cache.pipeline(transaction=True)
        self.user_pipeline      =   self.user_cache.pipeline(transaction=True)

        self.lock = asyncio.Lock()
        self._pipeline_sources = {
            "id_pipeline": self.lut,
            "message_pipeline": self.message_cache,
            "channel_pipeline": self.channel_cache,
            "guild_pipeline": self.guild_cache,
            "user_pipeline": self.user_cache,
        }
        self._pipeline_locks = {name: asyncio.Lock() for name in self._pipeline_sources}

    async def _execute(self, name: str):
        """
        Commits the pending commands of a pipeline.
        The pipeline is replaced first, because executing one pipeline from multiple tasks at once leaks connections.
        The lock makes sure that everything queued before this call is committed when it returns.
        """
        async with self._pipeline_locks[name]:
            pipeline = getattr(self, name)
            if not pipeline.command_stack:
                return []

            setattr(self, name, self._pipeline_sources[name].pipeline(transaction=pipeline.is_transaction))
            return await pipeline.execute()


    @property
    def _pipelines(self):
        return [self.id_pipeline, self.message_pipeline, self.channel_pipeline, self.guild_pipeline, self.user_pipeline]
    
    @property
    def _connections(self):
        return [self.lut, self.guild_cache, self.channel_cache, self.guild_cache, self.user_cache]
    

    def _clear_all_pipelines(self):
        for pipeline in self._pipelines:
            pipeline.command_stack.clear()

    async def exec(self):    
        for name in self._pipeline_locks:
            try:
                await self._execute(name)
            except Exception as e:
                logger.error(f"REDIS: Failed to commit {name}: {repr(e)}")

    async def compressed_write_hash(self, pipeline, name: str, key: str, dict_data:dict):
        return await pipeline.hset(name, key, compress_data(dict_data))
    
    async def compressed_read_hash(self, redis: aioredis.Redis, name: str, key: str) -> dict:
        if data_compressed := await redis.hget(name, key):
            return decompress_data(data_compressed)
    
    async def compressed_write_key(self, pipeline, key: str, dict_data:dict):
        data = compress_data(dict_data)
        if pipeline is self.message_pipeline:
            data = self.bot.message_cache_cipher.encrypt(data, key)
        return await pipeline.set(key, data)
    
    async def compressed_read_key(self, redis: aioredis.Redis, key: str) -> dict:
        if data_compressed := await redis.get(key):
            if redis is self.message_cache:
                data_compressed = self.bot.message_cache_cipher.decrypt(data_compressed, key)
                if data_compressed is None:
                    return None
            return decompress_data(data_compressed)
    
    async def add_user(self, user: discord.User):
        await self.compressed_write_key(self.user_cache, str(user.id), user_to_dict(user))
        
    async def clear_users(self):
        await self.user_cache.delete("users")

    async def get_user_object(self, user_id: int):
        # exectue the write pipeline to commit any pending changes before reading 
        # User Pipeline
        await self._execute("user_pipeline")

        if data := await self.compressed_read_key(self.user_cache, str(user_id)):
            # reconstruct the color thingy
            return self.state.create_user(data)
        else:
            # on cache miss, get the user from the API and add it to the cache
            new_user = self.state.create_user(await self.state.http.get_user(user_id))
            # add user to the cache
            await self.add_user(new_user)
            return new_user

    async def get_user_dict(self, user_id: int):
        # exectue the write pipeline to commit any pending changes before reading 
        # User Pipeline 
        await self._execute("user_pipeline")

        if data := await self.compressed_read_key(self.user_cache, str(user_id)):
            return data
        else:
            data = await self.state.http.get_user(user_id)
            await self.compressed_write_key(self.user_cache, str(user_id), data)
            return data

    async def update_message_raw(self, payload: discord.RawMessageUpdateEvent):
        if (message_data := await self.get_message_dict(payload.message_id)) is not None:
            message_data.update(payload.data)
            await self.add_message_dict(message_data)

    async def get_author_id(self, message_id: Union[int, str]):
        # exectue the write pipeline to commit any pending changes before reading
        # ID pipeline
        await self._execute("id_pipeline")

        raw = await self.lut.hget(LUT_Keys.AUTHOR.value, str(message_id))
        if raw is not None:
            return int(raw.decode("ASCII"))
        else:
            return None

    async def _get_ids(self, message_id, guild_id, channel_id, author_id) -> tuple[int]:
        if not guild_id:
            guild_id = await self.get_guild_id(message_id)

        if not author_id:
            author_id = await self.get_author_id(message_id)

        if not channel_id:
            channel_id = await self.get_channel_id(message_id)

        return (guild_id, author_id, channel_id)

    async def get_channel_id(self, message_id: Union[int, str]):
        # exectue the write pipeline to commit any pending changes before reading
        # ID pipeline
        await self._execute("id_pipeline")

        raw = await self.lut.hget(LUT_Keys.CHANNEL.value, str(message_id))
        if raw is not None:
            return int(raw.decode("ASCII"))
        else:
            return None

    async def get_guild_id(self, message_id: Union[int, str]):
        # exectue the write pipeline to commit any pending changes before reading 
        # uses ID pipeline
        await self._execute("id_pipeline")

        raw = await self.lut.hget(LUT_Keys.GUILD.value, str(message_id))
        if raw is not None:
            return int(raw.decode("ASCII"))
        else:
            return None

    async def get_guild_id_from_channel_id(self, channel_id):
        # exectue the write pipeline to commit any pending changes before reading 
        # uses ID pipeline

        await self._execute("id_pipeline")
        raw = await self.lut.hget(LUT_Keys.CHANNEL_TO_GUILD.value, str(channel_id))
        if raw is not None:
            return int(raw.decode("ASCII"))
        else:
            return None

    async def channel_history_iter(self, channel, user_id: int = None, limit: int = 100):
        
        # exectue the write pipeline to commit any pending changes before reading 
        # ID pipeline, Message pipeline, Channel Pipeline, User Pipeline

        self.bot.sync_cache.exec()
        await self._execute("id_pipeline")
        await self._execute("message_pipeline")
        await self._execute("channel_pipeline")
        await self._execute("user_pipeline")

        if user_id:
            scan_pattern = f"{channel.guild.id}:{user_id}:{channel.id}:*"
        else:
            scan_pattern = f"{channel.guild.id}:*:{channel.id}:*"

        counter = 0
        async for key in self.message_cache.scan_iter(scan_pattern):
            if limit is None or counter < limit:
                ids: str = key.decode("ASCII")
                gid, uid, cid, mid = ids.split(":")
                message_data = await self.get_message_dict(mid, gid, cid, uid, fetch=False)
                # None is returned if we can't decrypt the message, so we need to skip it explicitly
                if message_data is None:
                    continue
                message = self.bot._connection.create_message(channel=channel, data=message_data)
                if message is None:
                    continue
                yield message

            else:
                break
            counter += 1

    async def expire_message_now(self, message_id: int, guild_id: Optional[int]=None, channel_id: Optional[int]=None, author_id: Optional[int]=None):
        # Commit pending writes before shortening the TTL so any queued commands don't reset it
        await self._execute("message_pipeline")
        await self._execute("id_pipeline")
        guild_id, author_id, channel_id = await self._get_ids(message_id, guild_id, channel_id, author_id)

        if guild_id and author_id and channel_id:
            entry_name = f"{guild_id}:{author_id}:{channel_id}:{message_id}"

            # expire message in 
            await self.message_cache.expire(entry_name, timedelta(seconds=15), lt=True)

            # clean up the LUT
            await self.id_pipeline.hdel(LUT_Keys.AUTHOR.value, str(message_id))
            await self.id_pipeline.hdel(LUT_Keys.CHANNEL.value, str(message_id))
            await self.id_pipeline.hdel(LUT_Keys.GUILD.value, str(message_id))
            await self._execute("message_pipeline")
            await self._execute("id_pipeline")

    async def mass_expire_messages(self, message_ids: list[int], guild_id: int, channel_id: int):
        names = []

        for message_id in message_ids:
            if author_id := await self.get_author_id(message_id):
                names.append(f"{guild_id}:{author_id}:{channel_id}:{message_id}")
                await self.id_pipeline.hdel(LUT_Keys.AUTHOR.value, str(message_id))
                await self.id_pipeline.hdel(LUT_Keys.CHANNEL.value, str(message_id))
                await self.id_pipeline.hdel(LUT_Keys.GUILD.value, str(message_id))
            else:
                continue

        if names:
            # redis cache needs the list unpacked
            await self.message_pipeline.delete(*names)
        await self._execute("message_pipeline")
        await self._execute("id_pipeline")

    async def get_message_dict(self, message_id: int, guild_id: Optional[int]=None, channel_id: Optional[int]=None, author_id: Optional[int]=None, fetch=True) -> Optional[dict]:
        await self._execute("id_pipeline")
        await self._execute("message_pipeline")

        guild_id, author_id, channel_id = await self._get_ids(message_id, guild_id, channel_id, author_id)
                
        if guild_id and author_id and channel_id and message_id:
            # if we got the message data from the cache, cool
            if (message_data := await self.compressed_read_key(self.message_cache, f"{guild_id}:{author_id}:{channel_id}:{message_id}")) is not None:
                message_data.update({"channel_id": int(channel_id)})
                return message_data

        return None
    
    async def add_message_dict(self, message_data: dict, ignore_type: bool = False) -> None:
        if message_data["type"] not in (0, 19, 20, 21, 23) and not ignore_type:
            return
        
        message_id = int(message_data.get("id"))
        author_id = int(message_data.get("author").get("id"))
        guild_id = int(message_data.get("guild_id", 0))
        channel_id = int(message_data.get("channel_id", 0))

        assert None not in (message_id, guild_id, channel_id, author_id)
                      
        try:
            if await RedisFlags.get_user_flag(self.user_flags, author_id, RedisFlags.UserFlagEnum.DO_NOT_CACHE):
                return
        except InvalidUserException:
            return
       
        entry_name = f"{guild_id}:{author_id}:{channel_id}:{message_id}"

        await self.compressed_write_key(self.message_pipeline, entry_name, message_data)
        await self.message_pipeline.expire(entry_name, self.autoexpire)
        await self.id_pipeline.hset(LUT_Keys.AUTHOR.value, mapping={str(message_id): str(author_id)})
        await self.id_pipeline.hset(LUT_Keys.CHANNEL.value, mapping={str(message_id): str(channel_id)})
        await self.id_pipeline.hset(LUT_Keys.GUILD.value, mapping={str(message_id): str(guild_id)})
        await self.id_pipeline.hset(LUT_Keys.CHANNEL_TO_GUILD.value, mapping={str(channel_id): str(guild_id)})


    async def add_message_object(self, message: Message):
        try:
            await self.add_message_dict(message.__dict__())
        except NotImplementedError:
            pass
        
    async def add_channel_object(self, channel: discord.abc.GuildChannel):
        channel_data = channel_to_dict(channel)

        # Channel Pipeline & ID Pipeline
        await self.compressed_write_key(self.channel_pipeline, str(channel.id), channel_data)

        # update the look up table
        await self.id_pipeline.hset("channel_to_guild", str(channel.id), channel_data["guild"]["id"])

    async def get_channel_object(self, channel_id: int, guild_id: int, fetch=True):
        # exectue the write pipeline to commit any pending changes before reading 

        # ID Pipeline, Channel Pipeline, Guild Pipeline
        await self._execute("channel_pipeline")
        await self._execute("id_pipeline")
        await self._execute("guild_pipeline")
        
        if channel_data := await self.get_channel_dict(channel_id, fetch):
            if guild := await self.get_guild_object(guild_id, fetch):
                return get_channel(self.bot, channel_data, guild)

        return None

    async def get_channel_dict(self, channel_id: int, fetch=True) -> dict:
        # exectue the write pipeline to commit any pending changes before reading 
        # Channel Pipeline
        await self._execute("channel_pipeline")
        if channel_data := await self.compressed_read_key(self.channel_cache, str(channel_id)):
            return channel_data
        
        if fetch:
            # add it to the cache
            channel_data = await self.state.http.get_channel(channel_id)
            # add it to the cache
            await self.compressed_write_key(self.channel_pipeline, str(channel_id), channel_data)
            await self.id_pipeline.hset("channel_to_guild", str(channel_id), str(channel_data.get("guild_id", 0)))
            return channel_data

    async def add_guild_by_id(self, guild_id: int, sync_channels=False) -> discord.Guild:
        # get the guild data from the API
        guild_data = await self.state.http.get_guild(guild_id)

        # Guild Pipeline
        await self._execute("guild_pipeline")
        await self.compressed_write_key(self.guild_pipeline, str(guild_id), guild_data)

        # return the guild object for good measure as well
        return discord.Guild(data=guild_data, state=self.state)
    
    async def add_guild_object(self, guild: discord.Guild, sync_channels=False, sync_members=False):

        # Guild Pipeline
        await self.compressed_write_key(self.guild_pipeline, str(guild.id), guild_to_dict(guild))
        
        if sync_channels:
            for channel in guild.channels:
                await self.add_channel_object(channel)
                
        if sync_members:
            for member in guild.members:
                await self.add_user(member._user)

    async def get_guild_dict(self, guild_id: int, with_counts=False, fetch=True) -> dict:
        # exectue the write pipeline to commit any pending changes before reading 
        # Guild Pipeline
        await self._execute("guild_pipeline")

        if data := await self.compressed_read_key(self.guild_cache, str(guild_id)):
            return data
        
        if fetch:
            try:
                guild_data = await self.state.http.get_guild(guild_id, with_counts=with_counts)
                await self.compressed_write_key(self.guild_cache, str(guild_id), guild_data)
                return guild_data
                
            except:
                return None
            
        return None

    def get_pipeline_stats(self):
        return dict(
            id_pipeline=len(self.id_pipeline.command_stack),
            message_pipeline=len(self.message_pipeline.command_stack),
            channel_pipeline=len(self.channel_pipeline.command_stack),
            user_pipeline=len(self.user_pipeline.command_stack),
            guild_pipeline=len(self.guild_pipeline.command_stack),
        )

#endregion

class RedisCacheSyncPartial:
    def __init__(self, bot, auto_exec=False, **kwargs):
        self.bot = bot
        self.auto_exec = auto_exec
        self.autoexpire: timedelta = timedelta(weeks=2)
        
        self.persistent_host = kwargs.get("persistent_host", "thatkitebot_redis")
        self.host = kwargs.get("host", "thatkitebot_redis_cache") 

        self.lut            =   syncredis.Redis(host=self.persistent_host, db=15, decode_responses=False, **SYNC_OPTIONS)
        self.user_flags     =   syncredis.Redis(host=self.persistent_host, db=1, decode_responses=False, **SYNC_OPTIONS)
        self.message_cache  =   syncredis.Redis(host=self.host, db=0, decode_responses=False, **SYNC_OPTIONS)

        self.id_pipeline        =   self.lut.pipeline(transaction=True)
        self.message_pipeline   =   self.message_cache.pipeline(transaction=False)

        self.lock = Lock()

    @property
    def _pipelines(self):
        return [self.id_pipeline, self.message_pipeline]

    def exec(self):
        for pipeline in self._pipelines:
            pipeline.execute()

    def update_message(self, data_new: dict) -> None:
        if (message_id := data_new.get("id")) is None:
            return
        if (data_old := self.get_message_dict(message_id)) is not None:

            data_old.update(data_new)
            self.add_message_dict(data_old)

    def compressed_write_hash(self, pipeline, name: str, key: str, dict_data:dict):
        return pipeline.hset(name, key, compress_data(dict_data))
    
    def compressed_read_hash(self, redis: aioredis.Redis, name: str, key: str) -> dict:
        if data_compressed := redis.hget(name, key):
            return decompress_data(data_compressed)
    
    def compressed_write_key(self, pipeline, key: str, dict_data:dict):
        data = compress_data(dict_data)
        if pipeline is self.message_pipeline:
            data = self.bot.message_cache_cipher.encrypt(data, key)
        return pipeline.set(key, data)
    
    def compressed_read_key(self, redis: aioredis.Redis, key: str) -> dict:
        if data_compressed := redis.get(key):
            if redis is self.message_cache:
                data_compressed = self.bot.message_cache_cipher.decrypt(data_compressed, key)
                if data_compressed is None:
                    return None
            return decompress_data(data_compressed)

        return None

    def expire_message_now(self, message_id: int, guild_id: Optional[int]=None, channel_id: Optional[int]=None, author_id: Optional[int]=None):
        self.message_pipeline.execute()
        self.id_pipeline.execute()

        guild_id, author_id, channel_id = self._get_ids(message_id, guild_id, channel_id, author_id)

        if message_id:
            # this has to happen before the LUT cleanup, a retry couldn't find the author otherwise
            if guild_id and author_id and channel_id:
                entry_name = f"{guild_id}:{author_id}:{channel_id}:{message_id}"
                # expire message in 10 seconds
                self.message_cache.expire(entry_name, timedelta(seconds=10), lt=True)

            # clean up the LUT 
            self.id_pipeline.hdel(LUT_Keys.AUTHOR.value, str(message_id))
            self.id_pipeline.hdel(LUT_Keys.CHANNEL.value, str(message_id))
            self.id_pipeline.hdel(LUT_Keys.GUILD.value, str(message_id))

        self.message_pipeline.execute()
        self.id_pipeline.execute()
    
    def _get_ids(self, message_id, guild_id, channel_id, author_id) -> tuple[int]:
        if not guild_id:
            guild_id = self.get_guild_id(message_id)

        if not author_id:
            author_id = self.get_author_id(message_id)

        if not channel_id:
            channel_id = self.get_channel_id(message_id)

        return (guild_id, author_id, channel_id)

    def get_author_id(self, message_id: Union[int, str]):
        # exectue the write pipeline to commit any pending changes before reading
        # ID pipeline
        self.id_pipeline.execute()

        raw = self.lut.hget(LUT_Keys.AUTHOR.value, str(message_id))
        if raw is not None:
            return int(raw.decode("ASCII"))
        else:
            return None

    def get_channel_id(self, message_id: Union[int, str]):
        # exectue the write pipeline to commit any pending changes before reading
        # ID pipeline
        self.id_pipeline.execute()

        raw = self.lut.hget(LUT_Keys.CHANNEL.value, str(message_id))
        if raw is not None:
            return int(raw.decode("ASCII"))
        else:
            return None

    def get_guild_id(self, message_id: Union[int, str]):
        # exectue the write pipeline to commit any pending changes before reading 
        # uses ID pipeline
        self.id_pipeline.execute()

        raw = self.lut.hget(LUT_Keys.GUILD.value, str(message_id))
        if raw is not None:
            return int(raw.decode("ASCII"))
        else:
            return None

    def get_guild_id_from_channel_id(self, channel_id):
        # exectue the write pipeline to commit any pending changes before reading 
        # uses ID pipeline

        self.id_pipeline.execute()
        raw = self.lut.hget(LUT_Keys.CHANNEL_TO_GUILD.value, str(channel_id))
        if raw is not None:
            return int(raw.decode("ASCII"))
        else:
            return None

    def get_message_dict(self, message_id: int, guild_id: Optional[int]=None, channel_id: Optional[int]=None, author_id: Optional[int]=None, fetch=True) -> Optional[dict]:
        self.id_pipeline.execute()
        self.message_pipeline.execute()
    
        guild_id, author_id, channel_id = self._get_ids(message_id, guild_id, channel_id, author_id)
                
        if guild_id and author_id and channel_id and message_id:
            # if we got the message data from the cache, cool
            if (message_data := self.compressed_read_key(self.message_cache, f"{guild_id}:{author_id}:{channel_id}:{message_id}")) is not None:
                return message_data

        return None
    
    def add_message_dict(self, message_data: dict, ignore_type: bool = False):
        if message_data["type"] not in (0, 19, 20, 21, 23) and not ignore_type:
            return
        
        message_id = int(message_data.get("id"))
        author_id = int(message_data.get("author").get("id"))
        guild_id = int(message_data.get("guild_id", 0))
        channel_id = int(message_data.get("channel_id", 0))
        
        try:
            if RedisFlags.get_user_flag_sync(self.user_flags, author_id, RedisFlags.UserFlagEnum.DO_NOT_CACHE):
                return
        except InvalidUserException:
            return
        
        assert None not in (message_id, guild_id, channel_id, author_id)

        entry_name = f"{guild_id}:{author_id}:{channel_id}:{message_id}"
    
        self.compressed_write_key(self.message_pipeline, entry_name, message_data)
    
        self.message_pipeline.expire(entry_name, self.autoexpire)
                                           
        self.id_pipeline.hset(LUT_Keys.AUTHOR.value, mapping={str(message_id): str(author_id)})
        self.id_pipeline.hset(LUT_Keys.CHANNEL.value, mapping={str(message_id): str(channel_id)})
        self.id_pipeline.hset(LUT_Keys.GUILD.value, mapping={str(message_id): str(guild_id)})
        self.id_pipeline.hset(LUT_Keys.CHANNEL_TO_GUILD.value, mapping={str(channel_id): str(guild_id)})

    def add_message_object(self, message: Message):
        try:
            self.add_message_dict(message.__dict__())
            del message
        except NotImplementedError:
            pass # ignore
    
#region sync class
class RedisCacheSync(RedisCacheSyncPartial):
    def __init__(self, bot, auto_exec=False, **kwargs):
        self.state: discord.state.ConnectionState = bot._connection
        self.bot = bot

        self.auto_exec = auto_exec

        self.autoexpire: timedelta = timedelta(weeks=2)

        self.persistent_host = kwargs.get("persistent_host", "thatkitebot_redis")
        self.host = kwargs.get("host", "thatkitebot_redis_cache") 
        
        self.lut            =   syncredis.Redis(host=self.persistent_host, db=15, decode_responses=False, **SYNC_OPTIONS)
        self.user_flags     =   syncredis.Redis(host=self.persistent_host, db=1, decode_responses=False, **SYNC_OPTIONS)
        self.message_cache  =   syncredis.Redis(host=self.host, db=0, decode_responses=False, **SYNC_OPTIONS)
        self.guild_cache    =   syncredis.Redis(host=self.host, db=1, decode_responses=False, **SYNC_OPTIONS)
        self.channel_cache  =   syncredis.Redis(host=self.host, db=2, decode_responses=False, **SYNC_OPTIONS)
        self.user_cache     =   syncredis.Redis(host=self.host, db=3, decode_responses=False, **SYNC_OPTIONS)

        self.id_pipeline        =   self.lut.pipeline(transaction=True)
        self.message_pipeline   =   self.message_cache.pipeline(transaction=False)
        self.channel_pipeline   =   self.channel_cache.pipeline(transaction=True)
        self.guild_pipeline     =   self.guild_cache.pipeline(transaction=True)
        self.user_pipeline      =   self.user_cache.pipeline(transaction=True)

        self.lock = Lock()
    
    @property
    def _pipelines(self):
        return [self.id_pipeline, self.message_pipeline, self.user_pipeline, self.guild_pipeline, self.channel_pipeline]

    def add_user(self, user: discord.User):
        self.compressed_write_key(self.user_cache, str(user.id), user_to_dict(user))       

    def get_user_object(self, user_id: int):
        # exectue the write pipeline to commit any pending changes before reading 
        # User Pipeline
        self.user_pipeline.execute()

        if data := self.compressed_read_key(self.user_cache, str(user_id)):
            # reconstruct the color thingy
            return discord.User(state=self.state, data=data)
        
        return None

    def get_user_dict(self, user_id: int):
        # exectue the write pipeline to commit any pending changes before reading 
        # User Pipeline 
        self.user_pipeline.execute()

        if data := self.compressed_read_key(self.user_cache, str(user_id)):
            return data
        
        return None

    def add_channel_object(self, channel: discord.abc.GuildChannel):
        channel_data = channel_to_dict(channel)

        # Channel Pipeline & ID Pipeline
        self.compressed_write_key(self.channel_pipeline, str(channel.id), channel_data)

        # update the look up table
        self.id_pipeline.hset(LUT_Keys.CHANNEL_TO_GUILD.value, str(channel.id), channel_data["guild"]["id"])

    def get_channel_object(self, channel_id: int, guild_id: Optional[int]):
        # exectue the write pipeline to commit any pending changes before reading 

        # ID Pipeline, Channel Pipeline, Guild Pipeline

        self.channel_pipeline.execute()
        self.id_pipeline.execute()
        self.guild_pipeline.execute()
        
        if (channel_data := self.get_channel_dict(channel_id)):
            if guild := self.get_guild_object(guild_id):
                return get_channel(self.bot, channel_data, guild)
    
        return None
    
    def get_channel_dict(self, channel_id: int) -> dict:
        # exectue the write pipeline to commit any pending changes before reading 
        # Channel Pipeline
        self.channel_pipeline.execute()

        if channel_data := self.compressed_read_key(self.channel_cache, str(channel_id)):
            return channel_data
        
    def get_guild_dict(self, guild_id: int, with_counts=False) -> dict:
        # exectue the write pipeline to commit any pending changes before reading 
        # Guild Pipeline
        self.guild_pipeline.execute()

        if data := self.compressed_read_key(self.guild_cache, str(guild_id)):
            return data
        
        return None

    def get_guild_object(self, guild_id: int, with_counts=False, fetch=True):
        guild_data = self.get_guild_dict(guild_id)
        return discord.Guild(data=guild_data,state=self.state)
    
    def add_guild_object(self, guild: discord.Guild, sync_channels=False, sync_members=False):

        # Guild Pipeline
        self.compressed_write_key(self.guild_pipeline, str(guild.id), guild_to_dict(guild))
        
        if sync_channels:
            for channel in guild.channels:
                self.add_channel_object(channel)
                
        if sync_members:
            for member in guild.members:
                self.add_user(member._user)

    def get_guild_dict(self, guild_id: int) -> dict:
        # exectue the write pipeline to commit any pending changes before reading 
        # Guild Pipeline
        self.guild_pipeline.execute()

        if data := self.compressed_read_key(self.guild_cache, str(guild_id)):
            return data
        
        return None
    
    def mass_expire_messages(self, message_ids: list[int], guild_id: int, channel_id: int):
        names = []
        cached_ids = []

        for message_id in message_ids:
            if author_id := self.get_author_id(message_id):
                names.append(f"{guild_id}:{author_id}:{channel_id}:{message_id}")
                cached_ids.append(str(message_id))

        if names:
            # this has to happen before the LUT cleanup, a retry couldn't find the authors otherwise
            self.message_pipeline.delete(*names)
            self.message_pipeline.execute(raise_on_error=False)

            for key in (LUT_Keys.AUTHOR, LUT_Keys.CHANNEL, LUT_Keys.GUILD):
                self.id_pipeline.hdel(key.value, *cached_ids)
            self.id_pipeline.execute()
#endregion
