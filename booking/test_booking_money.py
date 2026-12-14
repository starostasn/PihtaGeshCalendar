from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .avito import _ensure_prepayment
from .merge import MergeError, merge_bookings
from .models import Booking, Channel, House, Payment, SecurityDeposit


class BookingMoneyTests(TestCase):
    def setUp(self):
        self.manager = get_user_model().objects.create_user("manager")
        self.client.force_login(self.manager)
        self.today = timezone.localdate()
        self.booking = Booking.objects.create(check_in=self.today, check_out=self.today + timedelta(days=2),
                                              total_price=25000)
        self.card = reverse("booking_edit", args=[self.booking.pk])

    def take(self, amount=10000):
        return self.client.post(reverse("deposit_receive", args=[self.booking.pk]), {
            "take-date": self.today, "take-amount": amount, "take-method": "cash",
        })

    def give(self, amount, reason="", date=None):
        return self.client.post(reverse("deposit_return", args=[self.booking.pk]), {
            "give-date": date or self.today, "give-amount": amount, "give-reason": reason,
        })

    def test_partial_refund_keeps_debt_and_audit(self):
        House.objects.update_or_create(pk=House.get().pk, defaults={"deposit": 10000})
        self.assertEqual(self.client.get(self.card).context["receive_form"]["amount"].value(), 10000)
        self.assertEqual(self.take().status_code, 302)
        self.take(500)
        self.assertContains(self.give(10001), "превышает")
        self.assertContains(self.give(7500), "Укажите причину удержания")
        self.assertContains(self.give(10000, date=self.today - timedelta(days=1)), "раньше получения")
        self.assertEqual(self.give(7500, "Дверца шкафа").status_code, 302)
        self.give(10000)
        deposit = SecurityDeposit.objects.get(booking=self.booking)
        self.assertEqual((deposit.amount, deposit.returned, deposit.retained), (10000, 7500, 2500))
        self.assertEqual((deposit.received_by, deposit.returned_by), (self.manager, self.manager))
        self.assertContains(self.client.get(self.card), "Дверца шкафа")
        self.assertEqual(self.booking.balance_due, 25000)

    def test_full_return(self):
        self.take()
        self.assertEqual(self.give(10000).status_code, 302)
        self.assertEqual(SecurityDeposit.objects.get().retained, 0)

    def test_full_retention(self):
        self.take()
        self.assertContains(self.give(0, "  "), "Укажите причину")
        self.give(0, "Ущерб")
        self.assertEqual(SecurityDeposit.objects.get().retained, 10000)
        self.assertNotContains(self.client.get(self.card), "Подтвердить возврат")

    def test_avito_receipt_is_not_another_guest_payment(self):
        self.booking.avito_booking_id = 123
        self.booking.commission_amount = 1500
        self.booking.avito_data = {"safe_deposit": {"owner_amount": 8500, "tax": 1500, "total_amount": 10000}}
        self.booking.save()
        _ensure_prepayment(self.booking, 10000, self.today)
        payment = self.booking.payments.get()
        row, = self.client.get(self.card).context["avito_payments"]
        self.assertEqual((row.expected_net, row.avito_fee, row.estimated), (8500, 1500, False))
        url = reverse("record_payout", args=[payment.pk])
        self.client.post(url, {"date": self.today, "amount": 8000})
        payment.refresh_from_db()
        self.assertIsNone(payment.payout_date)
        self.client.post(url, {"date": self.today, "amount": 8500})
        self.client.post(url, {"date": self.today, "amount": 5000})
        _ensure_prepayment(self.booking, 10000, self.today)
        row, = self.client.get(self.card).context["avito_payments"]
        self.assertEqual((row.payout_received, row.payout_date), (8500, self.today))
        self.assertEqual(self.booking.balance_due, 15000)

    def test_manual_platform_payment_estimates_and_can_record_actual(self):
        self.booking.channel = Channel.objects.create(name="Авито", commission_percent=6)
        self.booking.save()
        Payment.objects.create(booking=self.booking, amount=5000, method=Payment.Method.CASH)
        p = Payment.objects.create(booking=self.booking, amount=10000, method=Payment.Method.PLATFORM)
        row, = self.client.get(self.card).context["avito_payments"]
        self.assertEqual((row.estimated, row.expected_net), (True, 8500))
        self.client.post(reverse("record_payout", args=[p.pk]), {"amount": 8300, "date": self.today})
        row, = self.client.get(self.card).context["avito_payments"]
        self.assertEqual((row.estimated, row.avito_fee, row.payout_received), (False, 1700, 8300))
        self.assertEqual(self.booking.commission, 1700)

    def test_merge_preserves_deposit_history(self):
        duplicate = Booking.objects.create(check_in=self.today, check_out=self.today + timedelta(days=2))
        deposit = SecurityDeposit.objects.create(booking=duplicate, amount=8000, received_on=self.today, method="cash")
        merged = merge_bookings(self.booking, duplicate)
        deposit.refresh_from_db()
        self.assertEqual(deposit.booking_id, merged.pk)
        other = Booking.objects.create(check_in=self.today, check_out=self.today + timedelta(days=2))
        SecurityDeposit.objects.create(booking=other, amount=5000, received_on=self.today, method="cash")
        with self.assertRaises(MergeError):
            merge_bookings(merged, other)
        self.assertEqual(SecurityDeposit.objects.count(), 2)
