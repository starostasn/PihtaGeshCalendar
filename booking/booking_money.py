"""Payment details in a booking card. A security deposit is separate from rent."""
from django import forms
from django.utils import timezone

from .forms import DateInput
from .models import Payment
from .platforms import platform_key


class OperationForm(forms.Form):
    amount = forms.IntegerField(label="Сумма, ₽", min_value=0, max_value=2147483647)
    date = forms.DateField(label="Дата", widget=DateInput())

    def clean_date(self):
        day = self.cleaned_data["date"]
        if day > timezone.localdate():
            raise forms.ValidationError("Укажите сегодняшнюю или прошедшую дату.")
        return day


class ReceiveDepositForm(OperationForm):
    amount = forms.IntegerField(label="Сумма залога, ₽", min_value=1, max_value=2147483647)
    method = forms.ChoiceField(label="Способ получения", choices=Payment.Method.choices)


class ReturnDepositForm(OperationForm):
    reason = forms.CharField(label="Причина удержания", required=False, max_length=300)


def avito_payments(booking, payments):
    """Match the API commission only to its own prepayment, never to direct payments."""
    linked_id = f"avito:{booking.avito_booking_id}:prepay" if booking.avito_booking_id else None
    avito_channel = platform_key(booking.source_name) == "avito"
    rows = [p for p in payments if p.kind == Payment.Kind.PAYMENT and p.method == Payment.Method.PLATFORM
            and (p.external_id == linked_id or avito_channel or p.payout_date)]
    for p in rows:
        linked = p.external_id == linked_id
        safe = (booking.avito_data.get("safe_deposit") or {}) if linked else {}
        net = safe.get("owner_amount")
        if type(net) is not int or net < 0:
            net = None
        fee = booking.commission_amount if linked else None
        estimated = False
        if fee is None and net is not None and net <= p.amount:
            fee = p.amount - net
        if fee is None and p.payout_received is not None and p.payout_received <= p.amount:
            fee = p.amount - p.payout_received
        if (fee is None and net is None and len(rows) == 1 and booking.total_price
                and booking.channel and booking.channel.commission_percent > 0):
            fee = booking.commission
            estimated = True
        if net is None and fee is not None and fee <= p.amount:
            net = p.amount - fee
        p.avito_fee = fee
        p.estimated = estimated
        p.expected_net = net
    return rows


def booking_money_context(booking, house):
    payments = list(booking.payments.all())
    deposit = getattr(booking, "security_deposit", None)
    return {
        "payments": payments,
        "avito_payments": avito_payments(booking, payments),
        "deposit": deposit,
        "receive_form": ReceiveDepositForm(prefix="take", initial={
            "amount": house.deposit, "date": timezone.localdate(), "method": Payment.Method.TRANSFER,
        }),
        "return_form": ReturnDepositForm(prefix="give", initial={
            "amount": deposit.amount if deposit else None, "date": timezone.localdate(),
        }),
        "payment_today": timezone.localdate(),
    }
