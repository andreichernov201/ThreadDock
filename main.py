import argparse
import asyncio
import logging
import os
from contextlib import nullcontext

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import ErrorEvent

from archive.private_vault_default import vault_started
from archive.web import start_web_server
from config import load_settings
from core import texts as T
from core.logging import configure_logging
from handlers import archive, business, callbacks, chat_tools, commands, inline_video, links, preferences, start
from services.application import Application
from services.http import PublicHttp
from services.processes import process_limits
from services.runtime import check_configuration, validate_runtime
from services.telegram_setup import configure_telegram, localize_update, verify_bot_username
from storage.lock import InstanceLock

logger = logging.getLogger(__name__)


async def main() -> None:
    settings = load_settings()
    storage = validate_runtime(settings)
    configure_logging(settings.data_dir / "logs")
    with (
        InstanceLock(settings.data_dir / "app.lock"),
        process_limits(network=settings.network_processes, compute=settings.compute_processes),
    ):
        database = storage.open_database(settings)
        session = (
            AiohttpSession(api=TelegramAPIServer.from_base(settings.api_base, is_local=True))
            if settings.api_base
            else AiohttpSession()
        )
        bot = Bot(settings.token, session=session)
        vault = None
        try:
            identity = await bot.get_me()
            verify_bot_username(settings.expected_bot_username, identity.username)
            database.bind_bot(identity.id)
            webhook = await bot.get_webhook_info()
            if webhook.url:
                raise RuntimeError(T.MAIN_WEBHOOK_CONFLICT)
            async with (
                PublicHttp(download_timeout=settings.download_timeout)
                if settings.media_mode == "local"
                else nullcontext() as http
            ):
                app = Application(
                    settings,
                    database,
                    bot,
                    http,
                    blob_store=storage.blobs,
                    media_root=storage.media_root,
                    private_archive_default=True,
                )
                app.archive.bot_username = identity.username or ""
                profile = os.environ.get("PRIVATE_VAULT_PROFILE", "")
                pin = os.environ.get("PRIVATE_VAULT_PROFILE_SHA256", "")
                if vault_started(database.connection) and not (profile and pin):
                    raise RuntimeError("An activated Private Vault requires its pinned profile")
                if profile or pin:
                    from archive.private_vault_runtime import prepare_runtime

                    # Explicitly prepared profile must validate; never catch failures and operate a different archive.
                    vault = prepare_runtime(app.archive, profile_path=profile, profile_sha256=pin)
                    if vault is None:
                        raise RuntimeError("The prepared Private Vault did not open")
                dispatcher = Dispatcher(app=app)

                dispatcher.update.outer_middleware(localize_update)
                ingestion_failed = asyncio.get_running_loop().create_future()
                dispatcher.include_routers(
                    inline_video.router,
                    start.router,
                    archive.router,
                    preferences.router,
                    commands.router,
                    callbacks.router,
                    business.router,
                    chat_tools.router,
                    links.router,
                )

                @dispatcher.errors()
                async def safe_error(event: ErrorEvent) -> bool:
                    logger.error(
                        "update_failed type=%s",
                        type(event.exception).__name__,
                        exc_info=(type(event.exception), event.exception, event.exception.__traceback__),
                    )
                    if isinstance(event.exception, database.error_types) or (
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
                web_runner = await start_web_server(app.archive, vault=vault)
                app.queue.start()
                app.inline_videos.start()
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
                    if app.chat_tools is not None:
                        await app.chat_tools.close()
                    await app.inline_videos.close()
                    await app.queue.close()
                    await app.archive.close()
                    await web_runner.cleanup()
        finally:
            if vault is not None:
                vault.close()
            await bot.session.close()
            database.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ThreadDock media bot")
    parser.add_argument("--check", action="store_true", help=T.MAIN_CHECK_DESCRIPTION)
    parser.add_argument("--no-token", action="store_true", help=T.MAIN_NO_TOKEN_DESCRIPTION)
    arguments = parser.parse_args()
    configure_logging()
    if arguments.check:
        raise SystemExit(check_configuration(require_token=not arguments.no_token))
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("ThreadDock stopped")
    except (ValueError, RuntimeError) as error:
        logger.error("Startup stopped type=%s", type(error).__name__)
        raise SystemExit(1)
    except Exception as error:
        logger.error("Startup failed type=%s", type(error).__name__)
        raise SystemExit(1)
