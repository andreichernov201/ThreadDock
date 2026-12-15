"""Manual download with the exact pipeline used by the Telegram bot."""

import argparse
import asyncio
from contextlib import nullcontext

from config import load_settings
from core import texts as T
from core.errors import MediaError
from services.cookies import local_scope
from services.http import PublicHttp
from services.links import LinkError
from services.pipeline import MediaPipeline
from services.runtime import validate_runtime
from storage.lock import InstanceLock


async def download(url: str, *, use_cookies: bool = False) -> None:
    settings = load_settings(require_token=False)
    storage = validate_runtime(settings, require_token=False)
    with InstanceLock(settings.data_dir / "app.lock"):
        database = storage.open_database(settings)
        try:
            async with (
                PublicHttp(download_timeout=settings.download_timeout)
                if settings.media_mode == "local"
                else nullcontext() as http
            ):
                pipeline = MediaPipeline(settings, database, http, media_root=storage.media_root)
                pipeline.clean_work()
                bundle = await pipeline.fetch(url, scope=local_scope(settings, use_cookies=use_cookies))
                for asset in bundle.items("video"):
                    print(T.DOWNLOAD_VIDEO_PATH.format(value1=asset.path(bundle.directory)))
                print(
                    T.DOWNLOAD_PHOTO_SUMMARY.format(
                        value1=len(bundle.originals), value2=T.COMMON_PRESENT if bundle.audio else T.COMMON_ABSENT
                    )
                )
        finally:
            database.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=T.DOWNLOAD_DOWNLOAD_DESCRIPTION)
    parser.add_argument("url")
    parser.add_argument("--use-cookies", action="store_true", help=T.DOWNLOAD_USE_COOKIES)
    args = parser.parse_args()
    try:
        asyncio.run(download(args.url, use_cookies=args.use_cookies))
    except (MediaError, LinkError, ValueError, RuntimeError) as error:
        print(str(error))
        raise SystemExit(1)
    except KeyboardInterrupt:
        print(T.DOWNLOAD_DOWNLOAD_STOPPED)
        raise SystemExit(130)
