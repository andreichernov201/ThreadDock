import io
import logging
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.logging import SafeFormatter, log_context
from core.models import Destination
from services.application import Application
from tests.support import DatabaseFixture


class LoggingTests(unittest.TestCase):
    def test_traceback_keeps_locations_without_exception_contents(self):
        token = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
        try:
            raise RuntimeError(f"secret https://cdn.example/file?token={token}")
        except RuntimeError:
            record = logging.LogRecord("test", logging.ERROR, __file__, 1, "failure", (), sys.exc_info())
        formatted = SafeFormatter("%(message)s %(context)s").format(record)
        self.assertIn("test_logging.py:", formatted)
        self.assertIn("exception=RuntimeError", formatted)
        self.assertNotIn(token, formatted)
        self.assertNotIn("cdn.example", formatted)
        self.assertIsNotNone(record.exc_info)

    def test_public_worker_diagnostics_only_include_stage_records(self):
        from worker.__main__ import enable_media_diagnostics

        names = (
            "services.media_stages",
            "services.local_media",
            "services.media",
            "services.http",
            "services.processes",
        )
        loggers = [logging.getLogger(name) for name in names]
        original = [(list(logger.handlers), logger.level, logger.propagate) for logger in loggers]
        stream = io.StringIO()
        try:
            with patch("sys.stderr", stream):
                enable_media_diagnostics()
            loggers[1].info("raw transport text contains sensitive content")
            loggers[0].info("media_stage stage=video_prepare outcome=error")
            loggers[1].info("media_stage stage=instagram_cobalt_fallback code=source_temporary")
        finally:
            for logger, (handlers, level, propagate) in zip(loggers, original, strict=True):
                logger.handlers[:] = handlers
                logger.setLevel(level)
                logger.propagate = propagate
        self.assertIn("stage=video_prepare outcome=error", stream.getvalue())
        self.assertIn("stage=instagram_cobalt_fallback code=source_temporary", stream.getvalue())
        self.assertNotIn("sensitive content", stream.getvalue())

    def test_context_redaction_and_no_log_injection(self):
        record = logging.LogRecord(
            "test", logging.INFO, __file__, 1, "url=https://example.org/secret\nforged", (), None
        )
        formatter = SafeFormatter("%(message)s %(context)s")
        with log_context(job=42, stage="download"):
            first = formatter.format(record)
            self.assertEqual(first, formatter.format(record))
            self.assertIn("job=42 stage=download", first)
            self.assertIn("\\n", first)
            self.assertNotIn("example.org", first)
        self.assertNotIn("job=42", formatter.format(record))

    def test_transport_and_context_do_not_include_personal_payloads(self):
        formatter = SafeFormatter("%(message)s %(context)s")
        for name in ("aiogram.event", "aiohttp.server", "asyncio", "curl_cffi"):
            record = logging.LogRecord(name, logging.ERROR, __file__, 1, "%s", ("fixture-body",), None)
            record.exc_text = "fixture-exception"
            record.stack_info = "fixture-stack"
            with log_context(job=7, chat=12345, message=76543, media="fixture-key", body="fixture-text"):
                self.assertEqual(formatter.format(record), "transport_diagnostic job=7")


class SubmissionLoggingTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_submit_does_not_log_telegram_ids_or_link(self):
        app = Application(self.settings, self.database, SimpleNamespace(id=123), None)
        destination = Destination(233445566, 99887766, 233445566)
        with self.assertLogs("services.application", level="INFO") as output:
            count, errors = app.submit(destination, "https://youtu.be/synthetic")
        self.assertEqual((count, errors), (1, []))
        self.assertIn("queued=1", output.output[0])
        for marker in ("233445566", "99887766", "synthetic"):
            self.assertNotIn(marker, " ".join(output.output))
