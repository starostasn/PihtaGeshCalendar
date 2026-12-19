"""Проверки фоновых команд без сети, реальных токенов или базы дома."""
import sqlite3
from contextlib import closing
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import call, patch

import requests
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from . import workdays, yandex_market
from .management.commands import backup_db, sync_loop
from .models import ProductionYear
from .notify import send_telegram


class OperationTests(SimpleTestCase):
    @override_settings(AVITO_PUSH_CHECK_SECONDS=30)
    def test_worker_schedules_push_between_full_cycles_and_stops(self):
        events = []
        with patch.object(sync_loop, "signal") as signals, patch.object(sync_loop, "time") as clock, \
                patch.object(sync_loop, "close_old_connections"), \
                patch.object(sync_loop.Command, "_full_sync", side_effect=lambda: events.append("full")), \
                patch.object(sync_loop, "push_avito_changes", side_effect=lambda: events.append("push")):
            clock.monotonic.side_effect = [0, 29, 30, 60]

            def tick(seconds):
                if clock.sleep.call_count == 4:
                    signals.signal.call_args_list[0].args[1]()

            clock.sleep.side_effect = tick
            call_command("sync_loop", interval=60)
        self.assertEqual(events, ["full", "push", "full"])
        self.assertEqual(clock.sleep.call_count, 4)

    def test_backup_is_readable_and_rotates_only_database_copies(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "example.sqlite3"
            backups = root / "backups"
            backups.mkdir()
            old = backups / "db-20000101-000000.sqlite3"
            old.touch()
            other = backups / "keep.txt"
            other.touch()
            with closing(sqlite3.connect(source)) as live:
                live.execute("PRAGMA journal_mode=WAL")
                live.execute("CREATE TABLE stays (nights INTEGER)")
                live.execute("INSERT INTO stays VALUES (4)")
                live.commit()
                config = SimpleNamespace(DATA_DIR=root, DATABASES={"default": {"NAME": source}})
                with patch.object(backup_db, "settings", config):
                    call_command("backup_db", keep=1, stdout=StringIO())
            self.assertFalse(old.exists())
            self.assertTrue(other.exists())
            copy, = backups.glob("db-*.sqlite3")
            with closing(sqlite3.connect(copy)) as restored:
                self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(restored.execute("SELECT nights FROM stays").fetchall(), [(4,)])

    @patch("booking.management.commands.sync_loop.close_old_connections")
    def test_worker_recovers_on_next_cycle(self, close_connections):
        with patch.object(sync_loop, "sync_all", side_effect=[RuntimeError("test"), {}]) as feeds, \
                patch.object(sync_loop, "refresh_due") as holidays, \
                patch.object(sync_loop, "sync_avito", return_value=None) as avito:
            with self.assertLogs(sync_loop.log, level="ERROR"):
                sync_loop.Command._run(sync_loop.Command._full_sync)
            sync_loop.Command._run(sync_loop.Command._full_sync)
        self.assertEqual((close_connections.call_count, holidays.call_count, feeds.call_count), (2, 2, 2))
        avito.assert_called_once_with()

    @patch("booking.management.commands.sync_calendars.sync_avito", return_value=None)
    @patch("booking.management.commands.sync_calendars.sync_all", return_value={})
    def test_manual_sync_without_channels(self, feeds, avito):
        output = StringIO()
        call_command("sync_calendars", stdout=output)
        self.assertIn("Нет площадок", output.getvalue())
        self.assertIn("не подключено", output.getvalue())
        feeds.assert_called_once_with()
        avito.assert_called_once_with()

    @override_settings(TELEGRAM_BOT_TOKEN="test", TELEGRAM_CHAT_ID="123")
    @patch("booking.notify.requests.post")
    def test_telegram_timeout_does_not_stop_sync(self, post):
        post.side_effect = requests.Timeout("test")
        with self.assertLogs("booking.notify", level="WARNING"):
            self.assertFalse(send_telegram("Сбой"))
        post.side_effect = None
        self.assertTrue(send_telegram("Восстановлено"))
        self.assertEqual(post.call_args.kwargs["json"]["chat_id"], "123")

    @override_settings(TELEGRAM_BOT_TOKEN="test")
    @patch("booking.management.commands.telegram_chat_id.requests.get")
    def test_telegram_chat_id_deduplicates_updates(self, get):
        chat = {"id": 123, "username": "demo"}
        get.return_value.json.return_value = {"result": [
            {"message": {"chat": chat}}, {"edited_message": {"chat": chat}}, {},
        ]}
        output = StringIO()
        call_command("telegram_chat_id", stdout=output)
        self.assertEqual(output.getvalue().count("TELEGRAM_CHAT_ID=123"), 1)

    @patch("booking.yandex_market.sleep")
    @patch("booking.yandex_market.requests.get")
    def test_incomplete_search_never_returns_partial_prices(self, get, sleep):
        get.return_value.json.return_value = {"complete": False, "hotel_snippets": [{"name": "Дом"}]}
        with self.assertRaises(yandex_market.SearchUnavailable):
            yandex_market.fetch("search", "test", adults=6)
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once()
        get.return_value.json.side_effect = [{"complete": False}, {"complete": True, "rooms": []}]
        self.assertEqual(yandex_market.fetch("hotel/offers", "test")["rooms"], [])

    def test_comparison_rejects_unusable_rates(self):
        snippet = {"name": "Шале", "hotel_id": 1, "landing_url": "https://example.com/1"}
        room = {"name": "Коттедж", "area": {"value": 80, "unit": "SQUARE_METERS"}, "offers": [
            {"is_corporate": True, "price": {"currency": "RUB", "value": 300}},
            {"price": {"currency": "EUR", "value": 100}},
            {"price": {"currency": "RUB", "value": 0}},
        ]}
        self.assertIsNone(yandex_market.find_house(snippet, [room], 64, 96, 80))
        room["offers"].append({"price": {"currency": "RUB", "value": 24000}})
        self.assertEqual(yandex_market.find_house(snippet, [room], 64, 96, 80).total, 24000)
        snippet["landing_url"] = "http://example.com/1"
        self.assertIsNone(yandex_market.find_house(snippet, [room], 64, 96, 80))


class WorkdayRefreshTests(TestCase):
    @patch("booking.workdays.requests.get")
    def test_older_revision_cannot_replace_saved_days(self, get):
        saved = ProductionYear.objects.create(year=2026, revision=date(2026, 12, 31), days={"01.01": ["holiday", "★", "Праздник"]})
        get.return_value.content = (workdays.BUNDLED / "2026.xml").read_bytes()
        with self.assertRaisesRegex(ValueError, "старую редакцию"):
            workdays.refresh_year(2026)
        self.assertEqual(ProductionYear.objects.get(pk=saved.pk).days, saved.days)

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                                            "LOCATION": "workday-refresh-test"}})
    @patch("booking.workdays.timezone.localdate", return_value=date(2026, 12, 31))
    @patch("booking.workdays.update_year", return_value=False)
    def test_fresh_year_and_repeated_refresh_are_skipped(self, update, today):
        ProductionYear.objects.create(year=2026, revision=today.return_value, days={})
        workdays.refresh_due()
        workdays.refresh_due()
        self.assertEqual(update.call_args_list, [call(2025), call(2027)])
