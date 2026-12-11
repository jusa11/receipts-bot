import asyncio
import logging
from contextlib import suppress

from .config import Settings, load_settings
from .telegram import TelegramBot


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings()
    asyncio.run(_serve(settings))


async def _serve(settings: Settings) -> None:
    try:
        import uvicorn
        from .web_api import create_app
    except ModuleNotFoundError as exc:
        if exc.name not in {"uvicorn", "fastapi", "multipart", "pydantic"}:
            raise
        logging.getLogger(__name__).warning(
            "Web dependencies are missing; starting Telegram-only mode. Install requirements.txt to enable the website."
        )
        await TelegramBot(settings).run()
        return

    bot = TelegramBot(settings)
    bot_task = asyncio.create_task(bot.run(), name="telegram-long-polling")
    server = uvicorn.Server(uvicorn.Config(create_app(settings, bot), host="0.0.0.0", port=8000, log_level="info"))
    try:
        await server.serve()
    finally:
        bot_task.cancel()
        with suppress(asyncio.CancelledError):
            await bot_task


if __name__ == "__main__":
    main()
