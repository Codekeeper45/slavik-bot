"""Keep the forum topic if a Telegram reply loses its parent during generation."""
from contextvars import ContextVar

from telethon import TelegramClient, utils
from telethon.tl.functions.messages import SendMediaRequest, SendMessageRequest, SendMultiMediaRequest
from telethon.tl.types import InputReplyToMessage


def topic_root(thread_id, reply_to):
    """Telegram requires top_msg_id only for a reply below a non-General root."""
    root = int(thread_id or 0)
    return root if root > 1 and reply_to and int(reply_to) != root else None


# Telethon builds the reply header internally, including for uploaded albums.
# Scope the extra field to this send, never to the shared client or the chat.
_route: ContextVar[tuple[int, int, int] | None] = ContextVar("forum_route", default=None)


async def send_in_topic(send, chat_id, *args, thread_id, reply_to=None, **kwargs):
    root = int(thread_id or 0)
    reply_to = reply_to or (root if root > 1 else None)
    top = topic_root(root, reply_to)
    token = _route.set((int(chat_id), int(reply_to), top) if top else None)
    try:
        return await send(chat_id, *args, reply_to=reply_to, **kwargs)
    finally:
        _route.reset(token)


class ForumClient(TelegramClient):
    async def __call__(self, request, *args, **kwargs):
        route = _route.get()
        if route and isinstance(request, (SendMessageRequest, SendMediaRequest, SendMultiMediaRequest)):
            chat_id, parent, root = route
            header = request.reply_to
            if (utils.get_peer_id(request.peer) != chat_id
                    or not isinstance(header, InputReplyToMessage)
                    or header.reply_to_msg_id != parent):
                raise ValueError("Forum reply destination changed during send")
            header.top_msg_id = root
        return await super().__call__(request, *args, **kwargs)
