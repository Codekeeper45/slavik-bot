from __future__ import annotations

import asyncio
from telethon import TelegramClient
from slavik_bot.config import settings


async def main() -> None:
    settings.session_path.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(
        str(settings.session_path),
        settings.telegram_api_id,
        settings.telegram_api_hash,
        device_model=settings.telegram_device_model,
        system_version="Linux ARM64",
        app_version="1.0.0",
    )
    await client.start(phone=lambda: settings.telegram_phone or input("Phone: "))
    me = await client.get_me()
    print(f"Authorized OK: {me.first_name} (@{me.username}, id={me.id})")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
