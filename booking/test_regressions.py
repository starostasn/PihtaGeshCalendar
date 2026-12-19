"""Сквозные сценарии на синтетических данных. Площадки и Telegram не вызываются."""
from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from .avito import AvitoClient, apply_bookings, push_changes
from .expenses import monthly_results, remaining_investment, stage
from .ical import FeedEvent, apply_feed, build_export, parse_feed
from .importer import revert_batch
from .models import Booking, Channel, Expense, ImportBatch, Payment, PriceRule, SecurityDeposit
from .pricing import PriceCalculator
from .tests import FakeAvito, avito_booking, connected_account, d


class FinanceRegressions(TestCase):
    def setUp(self):
        self.manager = get_user_model().objects.create_user("manager")
        self.client.force_login(self.manager)

    def test_payout_deposit_and_sync_keep_rent_and_commission_separate(self):
        channel = Channel.objects.create(name="Авито", commission_percent=12)
        account = connected_account(channel)
        raw = avito_booking(51, 2, 4, price=25000, prepay=10000, tax=1500)
        apply_bookings(account, [raw])
        booking = Booking.objects.get(avito_booking_id=51)
        payment = booking.payments.get()
        today = timezone.localdate()
        self.client.post(reverse("record_payout", args=[payment.pk]), {"amount": 8500, "date": today})
        self.client.post(reverse("deposit_receive", args=[booking.pk]), {
            "take-date": today, "take-amount": 10000, "take-method": "sbp",
        })
        self.client.post(reverse("deposit_return", args=[booking.pk]), {
            "give-date": today, "give-amount": 7500, "give-reason": "Ремонт",
        })
        apply_bookings(account, [raw])
        booking.refresh_from_db()
        self.assertEqual(booking.security_deposit.retained, 2500)
        self.assertEqual(booking.payments.get().payout_received, 8500)
        self.assertEqual((booking.paid, booking.balance_due, booking.commission), (10000, 15000, 1500))
        reports = [
            row for year in range(booking.check_in.year, booking.check_out.year + 1)
            for row in monthly_results(year, Expense.objects.none())
        ]
        self.assertEqual(sum(row["profit"] for row in reports), 23500)

    def test_future_or_invalid_deposit_cannot_create_or_close_a_record(self):
        booking = Booking.objects.create(check_in=d(1), check_out=d(3))
        receive = reverse("deposit_receive", args=[booking.pk])
        give = reverse("deposit_return", args=[booking.pk])
        for amount, day in [(0, d(0)), (-1, d(0)), (1000, d(1))]:
            self.client.post(receive, {"take-date": day, "take-amount": amount, "take-method": "cash"})
        self.assertFalse(SecurityDeposit.objects.exists())
        self.client.post(receive, {"take-date": d(0), "take-amount": 1000, "take-method": "cash"})
        for amount, day in [(-1, d(0)), (1000, d(1))]:
            self.client.post(give, {"give-date": day, "give-amount": amount, "give-reason": "Ошибка"})
            self.assertIsNone(SecurityDeposit.objects.get().returned)

    def test_money_operations_require_login_and_post(self):
        booking = Booking.objects.create(check_in=d(1), check_out=d(3))
        payment = Payment.objects.create(booking=booking, amount=8000)
        urls = [
            reverse("deposit_receive", args=[booking.pk]), reverse("deposit_return", args=[booking.pk]),
            reverse("record_payout", args=[payment.pk]),
        ]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 405)
        self.client.post(urls[-1], {"amount": 7000, "date": d(0)})
        self.client.logout()
        for url in urls:
            self.assertRedirects(self.client.post(url), reverse("login") + "?next=" + url, fetch_redirect_response=False)
        payment.refresh_from_db()
        self.assertIsNone(payment.payout_date)
        self.assertFalse(SecurityDeposit.objects.exists())

    @patch("booking.expenses.timezone.localdate", return_value=date(2026, 3, 10))
    def test_investment_requires_known_tax_and_excludes_current_month(self, today):
        january = date(2026, 1, 1)
        Booking.objects.create(check_in=january, check_out=date(2026, 1, 3), total_price=10000, commission_amount=700)
        Expense.objects.create(kind="build", state="posted", amount=50000, year_only=2018)
        Expense.objects.create(kind="run", state="posted", period=january, amount=Decimal("300.50"))
        Expense.objects.create(kind="build", state="posted", period=date(2026, 3, 1), amount=9999)
        entries = Expense.objects.filter(state="posted")
        self.assertIsNone(remaining_investment(entries))
        Expense.objects.create(kind="tax", state="posted", period=january, amount=0)
        self.assertEqual(remaining_investment(entries), Decimal("41000.50"))

    def test_revert_enrichment_preserves_later_edits_and_manual_money(self):
        booking = Booking.objects.create(check_in=d(-4), check_out=d(-2), total_price=13500)
        batch = ImportBatch.objects.create(
            filename="example.xls", status="applied",
            enriched=[{"booking": booking.pk, "changes": {"total_price": 12000}}],
        )
        Payment.objects.create(booking=booking, amount=12000, import_batch=batch)
        manual = Payment.objects.create(booking=booking, amount=1500)
        deposit = SecurityDeposit.objects.create(booking=booking, amount=4000, received_on=d(-4), method="cash")
        revert_batch(batch)
        booking.refresh_from_db()
        self.assertEqual(booking.total_price, 13500)
        self.assertEqual(booking.payments.get(), manual)
        self.assertEqual(booking.security_deposit, deposit)

    def test_reimport_keeps_user_edits_and_skipped_rows(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "Строительство дома 2025"
        sheet["D10"] = "Копилка"
        for index in (12, 13):
            for col, value in enumerate([index, "май", "Ремонт", 250], 1):
                sheet.cell(index, col, value)
        upload = BytesIO()
        book.save(upload)
        self.assertEqual(stage(upload), (2, 0, 2))
        Expense.objects.filter(source__endswith="12").update(amount=300, period=date(2025, 6, 1))
        Expense.objects.filter(source__endswith="13").update(state="skipped")
        self.assertEqual(stage(upload), (0, 2, 0))
        entry = Expense.objects.get(state="posted")
        self.assertEqual((entry.amount, entry.period), (300, date(2025, 6, 1)))
        self.assertEqual(Expense.objects.filter(state="skipped").count(), 1)


class CalendarRegressions(TestCase):
    def test_leap_night_and_rule_tie_do_not_change_arrival_minimum(self):
        start = date(2028, 2, 28)
        last = date(2028, 2, 29)
        older = PriceRule.objects.create(name="База", price=5000, min_stay=2)
        newer = PriceRule.objects.create(name="Только 29-е", price=7000, min_stay=4, date_from=last, date_to=last)
        PriceRule.objects.filter(pk=newer.pk).update(created_at=older.created_at)
        quote = PriceCalculator().quote(start, date(2028, 3, 1))
        self.assertEqual((quote.nights_count, quote.total, quote.min_stay, quote.min_stay_ok), (2, 12000, 2, True))

    def test_ical_uid_rotation_preserves_money_and_hides_details(self):
        channel = Channel.objects.create(name="Канал")
        booking = Booking.objects.create(channel=channel, check_in=d(3), check_out=d(6), external_uid="old")
        Payment.objects.create(booking=booking, amount=12345, comment="private-payment")
        SecurityDeposit.objects.create(booking=booking, amount=5555, received_on=d(0), method="cash",
                                       returned=0, returned_on=d(0), reason="private-reason")
        event = FeedEvent("new", d(3), d(6))
        apply_feed(channel, [event])
        apply_feed(channel, [event])
        booking.refresh_from_db()
        self.assertEqual((booking.external_uid, booking.paid, booking.security_deposit.retained), ("new", 12345, 5555))
        self.assertEqual(Booking.objects.count(), 1)
        self.assertEqual(parse_feed(build_export(channel)), [])
        exported = build_export()
        self.assertEqual([e.summary for e in parse_feed(exported)], ["Занято"])
        self.assertNotIn(b"private-", exported)

    def test_avito_pending_nights_are_omitted_from_price_push(self):
        account = connected_account(Channel.objects.create(name="Авито"))
        account.push_prices = True
        apply_bookings(account, [avito_booking(74, 3, 5, status="pending")])
        fake = FakeAvito()
        push_changes(account, AvitoClient(account, fake))

        def published(offset):
            day = d(offset).isoformat()
            return any(row["date_from"] <= day <= row["date_to"] for row in fake.prices["prices"])

        self.assertEqual([published(i) for i in range(2, 6)], [True, False, False, True])
        apply_bookings(account, [avito_booking(74, 3, 5, status="canceled")])
        push_changes(account, AvitoClient(account, fake))
        self.assertTrue(all(published(i) for i in range(2, 6)))

    def test_manager_cannot_trigger_sync_or_disconnect_channel(self):
        account = connected_account(Channel.objects.create(name="Авито"))
        self.client.force_login(get_user_model().objects.create_user("manager"))
        with patch("booking.avito_views.sync_avito") as sync:
            for name in ("avito_sync", "avito_check", "avito_connect_client", "avito_disconnect"):
                self.assertEqual(self.client.post(reverse(name)).status_code, 403)
            sync.assert_not_called()
        account.refresh_from_db()
        self.assertTrue(account.is_connected)
