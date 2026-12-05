import argparse
import asyncio
import logging
import sqlite3

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import ErrorEvent

from archive.web import start_web_server
from config import PROJECT_ROOT, Settings, load_settings
from core import texts as T
from core.logging import configure_logging
from handlers import archive, business, callbacks, commands, inline_video, links, preferences, start
from services.application import Application
from services.http import PublicHttp
from services.runtime import check_configuration, validate_runtime
from services.telegram_setup import configure_telegram
from storage.database import Database
from storage.lock import InstanceLock

logger = logging.getLogger(__name__)


async def main(settings: Settings | None = None, *, expected_bot_username: str | None = None) -> None:
    settings = settings or load_settings()
    if settings.reply_media_experiment and not expected_bot_username:
        raise ValueError(T.DEV_BOT_REQUIRED)
    configure_logging(settings.data_dir / "logs")
    validate_runtime(settings)
    with InstanceLock(settings.data_dir / "app.lock"):
        database = Database(settings.data_dir / "threaddock.sqlite3", settings.data_dir)
        session = (
            AiohttpSession(api=TelegramAPIServer.from_base(settings.api_base, is_local=True))
            if settings.api_base
            else AiohttpSession()
        )
        bot = Bot(settings.token, session=session)
        try:
            identity = await bot.get_me()
            if expected_bot_username and (identity.username or "").casefold() != expected_bot_username.casefold():
                raise ValueError(T.DEV_BOT_MISMATCH)
            database.bind_bot(identity.id)
            webhook = await bot.get_webhook_info()
            if webhook.url:
                raise RuntimeError(T.MAIN_WEBHOOK_CONFLICT)
            async with PublicHttp() as http:
                app = Application(settings, database, bot, http)
                app.archive.bot_username = identity.username or ""
                dispatcher = Dispatcher(app=app)
                ingestion_failed = asyncio.get_running_loop().create_future()
                dispatcher.include_routers(
                    inline_video.router,
                    start.router,
                    archive.router,
                    preferences.router,
                    commands.router,
                    callbacks.router,
                    business.router,
                    links.router,
                )

                @dispatcher.errors()
                async def safe_error(event: ErrorEvent) -> bool:
                    logger.error(
                        "update_failed update=%s type=%s",
                        event.update.update_id,
                        type(event.exception).__name__,
                        exc_info=(type(event.exception), event.exception, event.exception.__traceback__),
                    )
                    if isinstance(event.exception, sqlite3.Error) or (
                        (
                            event.update.business_message
                            or event.update.edited_business_message
                            or event.update.deleted_business_messages
                            or event.update.business_connection
                        )
                        and isinstance(event.exception, (TelegramNetworkError, TelegramServerError, TelegramRetryAfter))
                    ):
                        # Keep polling suspended on this update until shutdown cancels the receiver.
                        ingestion_failed.set_result(None)
                        await asyncio.Future()
                    return True

                await configure_telegram(bot, app.archive.config)
                web_runner = await start_web_server(app.archive)
                app.queue.start()
                app.archive.start()
                polling = asyncio.create_task(
                    dispatcher.start_polling(
                        bot,
                        close_bot_session=False,
                        allowed_updates=dispatcher.resolve_used_update_types(),
                        handle_as_tasks=False,
                    ),
                    name="telegram-polling",
                )
                logger.info("ThreadDock started workers=%s", settings.workers)
                try:
                    done, _ = await asyncio.wait(
                        [polling, *app.queue.tasks, app.archive.task, ingestion_failed],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if ingestion_failed in done:
                        raise RuntimeError("Telegram intake paused before acknowledging an update")
                    if polling not in done:
                        raise RuntimeError("A background service stopped unexpectedly")
                    await polling
                finally:
                    app.accepting = False
                    app.queue.stopping.set()
                    app.archive.stopping.set()
                    polling.cancel()
                    ingestion_failed.cancel()
                    await asyncio.gather(polling, return_exceptions=True)
                    await app.inline_videos.close()
                    await app.queue.close()
                    await app.archive.close()
                    await web_runner.cleanup()
        finally:
            await bot.session.close()
            database.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ThreadDock media bot")
    parser.add_argument("--check", action="store_true", help=T.MAIN_CHECK_DESCRIPTION)
    parser.add_argument("--no-token", action="store_true", help=T.MAIN_NO_TOKEN_DESCRIPTION)
    arguments = parser.parse_args()
    configure_logging()
    if (PROJECT_ROOT / ".env.dev").exists():
        logger.error(T.DEV_LAUNCHER_REQUIRED)
        raise SystemExit(1)
    if arguments.check:
        raise SystemExit(check_configuration(require_token=not arguments.no_token))
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("ThreadDock stopped")
    except (ValueError, RuntimeError) as error:
        logger.error("Startup stopped: %s", error)
        raise SystemExit(1)
    except Exception as error:
        logger.error("Startup failed type=%s", type(error).__name__)
        raise SystemExit(1)
