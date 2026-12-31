import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from weakref import WeakValueDictionary

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject


class ChatIsolation(BaseMiddleware):
    """Serialize updates for each destination within one dispatcher."""

    def __init__(self) -> None:
        self._locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def lock_for(self, chat_id: int) -> asyncio.Lock:
        # Holders and waiters keep the lock alive until the chat becomes idle.
        lock = self._locks.get(chat_id)
        if lock is None:
            lock = self._locks[chat_id] = asyncio.Lock()
        return lock

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        chat = data["event_context"].chat
        if chat is None:
            # Inline callbacks resolve their destination from a stored intent.
            return await handler(event, data)
        async with self.lock_for(chat.id):
            return await handler(event, data)
