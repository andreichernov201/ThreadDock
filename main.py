import argparse
import asyncio
import logging
from contextlib import nullcontext
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import ErrorEvent

from archive.intake import ArchiveCaptureInterrupted
from archive.web import start_web_server
from config import load_settings
from core import texts as T
from core.logging import configure_logging
from handlers import archive, business, callbacks, chat_tools, commands, inline_video, links, preferences, start
from services.application import Application
from services.http import PublicHttp
from services.local_bot_api import local_api
from services.processes import process_limits
from services.runtime import check_configuration, validate_runtime
from services.telegram_setup import configure_telegram, localize_update, verify_bot_username
from storage.lock import InstanceLock

logger = logging.getLogger(__name__)


def intake_must_retry(event, database_errors) -> bool:
    if isinstance(event.exception, (ArchiveCaptureInterrupted, *database_errors)):
        return True
    update = event.update
    return bool(
        (
            update.business_message
            or update.edited_business_message
            or update.deleted_business_messages
            or update.business_connection
        )
        and isinstance(event.exception, (TelegramNetworkError, TelegramServerError, TelegramRetryAfter))
    )


async def stop_receiver(dispatcher: Dispatcher, polling: asyncio.Task) -> None:
    if polling.done():
        await asyncio.gather(polling, return_exceptions=True)
        return
    # Cancelling start_polling directly strands aiogram's inner receiver tasks
    # (including the deliberately blocked unacknowledged Business update).
    try:
        await dispatcher.stop_polling()
    except RuntimeError:
        # A failed background service may finish before polling even starts.
        if not polling.done():
            polling.cancel()
    await asyncio.gather(polling, return_exceptions=True)


async def main() -> None:
    settings = load_settings()
    storage = validate_runtime(settings)
    configure_logging(settings.data_dir / "logs")
    with (
        InstanceLock(settings.data_dir / "app.lock"),
        InstanceLock(settings.media_disk_spool / ".core.lock") if settings.media_disk_spool else nullcontext(),
        process_limits(network=settings.network_processes, compute=settings.compute_processes),
    ):
        database = storage.open_database(settings)
        session = (
            AiohttpSession(
                api=local_api(settings.api_base, settings.api_files_directory, settings.api_server_files_directory)
            )
            if settings.api_base
            else AiohttpSession()
        )
        vault = None
        bot = Bot(settings.token, session=session)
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
                    settings, database, bot, http, blob_store=storage.blobs, media_root=storage.media_root
                )
                from archive.vault_runtime import VaultRuntime

                vault = VaultRuntime(app.archive)
                app.archive.use_vault(vault)
                if app.archive.config.live_history_transfer:
                    from archive.private_vault_transfer import LiveHistoryTransfers
                    from archive.vault_migrate import source_connection

                    vault.history_transfer = LiveHistoryTransfers(
                        vault, open_source=lambda: source_connection(settings, storage), age=Path("/opt/vault/age")
                    )
                app.archive.bot_username = identity.username or ""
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
                    if intake_must_retry(event, database.error_types):
                        # No update content, bound parameters, file locators or exception attributes.
                        logger.error("ingress_paused error=%s", type(event.exception).__name__)
                        if not ingestion_failed.done():
                            ingestion_failed.set_result(None)
                        await asyncio.Future()
                    logger.error("update_failed type=%s", type(event.exception).__name__)
                    return True

                await configure_telegram(bot, app.archive.config)
                web_runner = await start_web_server(app.archive)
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
                    await stop_receiver(dispatcher, polling)
                    ingestion_failed.cancel()
                    if app.chat_tools is not None:
                        await app.chat_tools.close()
                    await app.inline_videos.close()
                    await app.queue.close()
                    await app.archive.close()
                    await web_runner.cleanup()
        finally:
            if vault is not None:
                vault.db.close()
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
