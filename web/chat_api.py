"""Compatibility shim re-exporting web.modules.chatbot.api."""

from web.modules.chatbot.api.router import ChatJSONResponse, ChatMountContext, mount_chat

__all__ = ["ChatJSONResponse", "ChatMountContext", "mount_chat"]
