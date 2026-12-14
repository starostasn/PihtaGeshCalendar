import calendar as pycalendar
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from .booking_money import OperationForm, ReceiveDepositForm, ReturnDepositForm, avito_payments, booking_money_context
from .forms import BookingForm, ChannelForm, HouseForm, PaymentForm, PeriodPriceForm, PriceRuleForm
from .ical import build_export, preview_channel, sync_channel
from .guests import guest_choice_payload
from .models import Booking, Channel, Guest, House, LinkedEvent, Payment, PriceRule, SecurityDeposit, SyncLog
from .permissions import admin_required, forbidden, is_admin
from .platforms import PLATFORMS, platform_key
from .platforms import guide as platform_guide
from .pricing import PriceCalculator
from .services import OverlapError, conflict_pairs, find_overlaps, is_possible_echo, save_booking
from .stats import PRESETS, build_comparison, build_dashboard, resolve_period
from .workdays import day_info, local_years, update_year

MONTH_NAMES = [
    "",
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
]


# ---------------------------------------------------------------- календарь


@dataclass
class Day:
    date: date
    in_month: bool
    is_today: bool
    is_past: bool
    price: int
    workday: dict | None = None
    bookings: list[Booking] = field(default_factory=list)  # занимают ночь с этой даты
    ending: Booking | None = None  # бронь, у которой в этот день выезд

    @property
    def booking(self) -> Booking | None:
        return self.bookings[0] if self.bookings else None

    @property
    def conflict(self) -> bool:
        return len(self.bookings) > 1

    @property
    def is_start(self) -> bool:
        return bool(self.booking and self.booking.check_in == self.date)

    @property
    def show_label(self) -> bool:
        return bool(self.booking and (self.is_start or self.date.weekday() == 0))

    @property
    def label_span(self) -> int:
        """Сколько ячеек до конца брони или до конца недели занимает подпись."""
        if not self.booking:
            return 0
        week_end = self.date + timedelta(days=7 - self.date.weekday())
        return (min(self.booking.check_out, week_end) - self.date).days


def _add_months(year: int, month: int, delta: int) -> tuple[int, int]:
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def _build_month(year: int, month: int, bookings: list[Booking], calc: PriceCalculator, today: date, calendars):
    weeks = []
    for week in pycalendar.Calendar(firstweekday=0).monthdatescalendar(year, month):
        row = []
        for d in week:
            day = Day(
                date=d,
                in_month=d.month == month,
                is_today=d == today,
                is_past=d < today,
                price=calc.night_price(d).price,
                workday=day_info(d, calendars),
            )
            for b in bookings:
                if b.check_in <= d < b.check_out:
                    day.bookings.append(b)
                elif b.check_out == d:
                    day.ending = b
            row.append(day)
        weeks.append(row)
    season = month in (11, 12, 1, 2, 3, 4)  # горнолыжный сезон в Шерегеше — примерно с ноября по апрель
    return {"year": year, "month": month, "title": f"{MONTH_NAMES[month]} {year}", "weeks": weeks,
            "season": season, "revision": calendars[year][0]}


@admin_required
@require_POST
def refresh_workdays(request):
    month = request.POST.get("month", "")
    try:
        start = date.fromisoformat(month + "-01")
        if not 1900 <= start.year <= 2099:
            raise ValueError
    except ValueError:
        return redirect("calendar")
    end_year, _ = _add_months(start.year, start.month, 1)
    for year in range(start.year, end_year + 1):
        if update_year(year):
            messages.success(request, f"Производственный календарь на {year} год обновлён.")
        else:
            messages.warning(request, f"Не удалось обновить календарь на {year} год. Показаны доступные данные.")
    return redirect(f"{reverse('calendar')}?m={month}")


@login_required
def calendar_view(request):
    # Возврат с Авито после «Разрешить», если в приложении Авито адресом возврата указан
    # просто адрес сайта (https://домен/), а не /avito/callback/.
    if ("code" in request.GET or "error" in request.GET) and (
        "avito_oauth_state" in request.session or "state" in request.GET
    ):
        from .avito_views import avito_callback

        return avito_callback(request)
    today = timezone.localdate()
    try:
        y, m = (int(x) for x in request.GET.get("m", "").split("-"))
        date(y, m, 1)
    except (ValueError, TypeError):
        y, m = today.year, today.month

    months_count = 2
    first = date(y, m, 1) - timedelta(days=7)
    ly, lm = _add_months(y, m, months_count)
    last = date(ly, lm, 1) + timedelta(days=7)
    bookings = list(
        Booking.objects.active()
        .overlapping(first, last)
        .select_related("channel", "guest")
        .order_by("check_in", "pk")
    )
    calc = PriceCalculator()
    calendars = local_years(first, last)
    months = [_build_month(*_add_months(y, m, i), bookings, calc, today, calendars) for i in range(months_count)]

    upcoming = (
        Booking.objects.active()
        .filter(check_out__gte=today)
        .select_related("channel", "guest")
        .prefetch_related("payments")
        .order_by("check_in")[:20]
    )
    cleaning_dates = (
        Booking.objects.confirmed()
        .filter(kind=Booking.Kind.BOOKING, check_out__gte=today)
        .order_by("check_in", "check_out")
        .values_list("check_in", "check_out")
        .distinct()
    )
    cleaning_periods = [f"• {start:%d.%m.%Y} — {end:%d.%m.%Y}" for start, end in cleaning_dates]
    conflicts = [
        {"a": a, "b": b, "echo": is_possible_echo(a, b), "same_dates": a.check_in == b.check_in and a.check_out == b.check_out}
        for a, b in conflict_pairs()
    ]
    duplicates_count = sum(1 for c in conflicts if c["same_dates"])
    failing = Channel.objects.filter(is_active=True, last_sync_ok=False)

    return render(
        request,
        "booking/calendar.html",
        {
            "months": months,
            "start_month": f"{y:04d}-{m:02d}",
            "prev_m": "%04d-%02d" % _add_months(y, m, -1),
            "next_m": "%04d-%02d" % _add_months(y, m, 1),
            "weekday_names": ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"],
            "upcoming": upcoming,
            "cleaning_message": "Даты броней\n\n" + "\n".join(cleaning_periods) if cleaning_periods else "",
            "conflicts": conflicts,
            "duplicates_count": duplicates_count,
            "failing_channels": failing,
            "today": today,
            "channels": Channel.objects.all(),
        },
    )


# ---------------------------------------------------------------- брони


def _booking_form_view(request, booking: Booking | None, payment_form: PaymentForm | None = None, money_errors=None):
    house = House.get()
    is_new = booking is None
    if request.method == "POST" and payment_form is None and money_errors is None:
        form = BookingForm(request.POST, instance=booking)
        if form.is_valid():
            obj = form.save(commit=False)
            if is_new:
                obj.created_by = request.user
            try:
                with transaction.atomic():
                    if form.new_guest is not None:
                        form.new_guest.created_by = request.user
                        form.new_guest.save()
                        obj.guest = form.new_guest
                    save_booking(obj)
            except OverlapError as exc:
                for c in exc.conflicts:
                    form.add_error(
                        None,
                        f"Даты пересекаются: {c.source_name}, {c.title}, "
                        f"{c.check_in:%d.%m}–{c.check_out:%d.%m.%Y}",
                    )
            else:
                if is_new:
                    form.save_initial_payment(obj, request.user)
                if form.matched_guest is not None:
                    messages.info(request, f"Телефон уже был в справочнике — бронь привязана к гостю «{form.matched_guest.name}»")
                elif form.new_guest is not None:
                    messages.info(request, f"Гость «{form.new_guest.name}» добавлен в справочник")
                if obj.kind == Booking.Kind.BLOCK:
                    text = "Даты открыты" if obj.is_cancelled else "Даты закрыты"
                else:
                    text = f"Сохранено: {obj.get_status_display().lower()}"
                messages.success(request, text)
                return redirect(f"{reverse('calendar')}?m={obj.check_in:%Y-%m}")
    else:
        initial = {}
        if is_new:
            check_in = parse_date(request.GET.get("check_in", "") or "")
            check_out = parse_date(request.GET.get("check_out", "") or "")
            if check_in and not check_out:
                check_out = check_in + timedelta(days=1)
            if check_in and check_out and check_out > check_in:
                initial.update(check_in=check_in, check_out=check_out)
                initial["total_price"] = PriceCalculator(house).quote(check_in, check_out).total
            if request.GET.get("kind") == Booking.Kind.BLOCK:
                initial["kind"] = Booking.Kind.BLOCK
            guest_id = request.GET.get("guest", "")
            if guest_id.isdigit() and Guest.objects.filter(pk=int(guest_id)).exists():
                initial["guest"] = int(guest_id)
        form = BookingForm(instance=booking, initial=initial)

    selected_guest = None
    guest_value = form["guest"].value()
    if guest_value and str(guest_value).isdigit():
        selected_guest = Guest.objects.filter(pk=int(guest_value)).first()
    if booking is not None and payment_form is None:
        balance = booking.balance_due
        payment_form = PaymentForm(initial={"amount": balance if balance and balance > 0 else None})
    overlaps, linked = [], []
    if booking is not None and not booking.is_cancelled:
        overlaps = find_overlaps(booking.check_in, booking.check_out, exclude_pk=booking.pk)
        linked = list(booking.linked_events.select_related("channel"))
    return render(
        request,
        "booking/booking_form.html",
        {
            "form": form,
            "booking": booking,
            "overlaps": overlaps,
            "linked_events": linked,
            "is_new": is_new,
            "house": house,
            "payment_form": payment_form,
            **(booking_money_context(booking, house) if booking and booking.kind == Booking.Kind.BOOKING else {}),
            **(money_errors or {}),
            "selected_guest": guest_choice_payload(selected_guest),
        },
    )


@login_required
def booking_create(request):
    return _booking_form_view(request, None)


@login_required
def booking_edit(request, pk: int):
    return _booking_form_view(request, get_object_or_404(Booking.objects.select_related("channel", "guest"), pk=pk))


@login_required
@require_POST
def payment_add(request, pk: int):
    booking = get_object_or_404(Booking.objects.select_related("channel"), pk=pk)
    form = PaymentForm(request.POST)
    if not form.is_valid():
        return _booking_form_view(request, booking, payment_form=form)
    payment = form.save(commit=False)
    payment.booking = booking
    payment.created_by = request.user
    payment.save()
    messages.success(request, f"{payment.get_kind_display()} {payment.amount:,} ₽ добавлена".replace(",", "\u00a0"))
    return redirect(f"{reverse('booking_edit', args=[pk])}#payments")


@login_required
@require_POST
@transaction.atomic
def deposit_operation(request, pk, action):
    booking = get_object_or_404(Booking.objects.select_for_update(), pk=pk, kind=Booking.Kind.BOOKING)
    deposit = getattr(booking, "security_deposit", None)
    target = reverse("booking_edit", args=[pk]) + "#security-deposit"
    if action == "receive":
        if deposit:
            messages.info(request, "Получение залога уже записано.")
            return redirect(target)
        form = ReceiveDepositForm(request.POST, prefix="take")
        if form.is_valid():
            data = form.cleaned_data
            SecurityDeposit.objects.create(booking=booking, amount=data["amount"], received_on=data["date"],
                                          received_by=request.user, method=data["method"])
            return redirect(target)
    else:
        if not deposit or deposit.returned is not None:
            messages.info(request, "Открытого залога по этой брони нет.")
            return redirect(target)
        form = ReturnDepositForm(request.POST, prefix="give")
        if form.is_valid():
            data = form.cleaned_data
            returned = data["amount"]
            if returned > deposit.amount:
                form.add_error("amount", "Сумма возврата превышает принятый залог.")
            if data["date"] < deposit.received_on:
                form.add_error("date", "Возврат не может быть раньше получения залога.")
            if returned < deposit.amount and not data["reason"]:
                form.add_error("reason", "Укажите причину удержания.")
            if not form.errors:
                deposit.returned = data["amount"]
                deposit.reason = data["reason"] if deposit.retained else ""
                deposit.returned_on = data["date"]
                deposit.returned_by = request.user
                deposit.save()
                return redirect(target)
    return _booking_form_view(request, booking, money_errors={
        "receive_form" if action == "receive" else "return_form": form,
    })


@login_required
@require_POST
@transaction.atomic
def record_payout(request, pk):
    payment = get_object_or_404(Payment.objects.select_for_update().select_related("booking__channel"), pk=pk)
    booking = payment.booking
    rows = avito_payments(booking, booking.payments.all())
    row = next((p for p in rows if p.pk == pk), None)
    target = reverse("booking_edit", args=[booking.pk]) + "#payments"
    if not row or payment.payout_date:
        return redirect(target)
    form = OperationForm(request.POST)
    if form.is_valid():
        net = form.cleaned_data["amount"]
        if row.expected_net is not None and not row.estimated and net != row.expected_net:
            form.add_error("amount", "Сумма выплаты Авито изменилась. Проверьте сумму в карточке.")
        elif (row.expected_net is None or row.estimated) and net > payment.amount:
            form.add_error("amount", "Поступление превышает сумму платежа.")
        if not form.errors:
            payment.payout_received = net
            payment.payout_date = form.cleaned_data["date"]
            payment.save(update_fields=["payout_received", "payout_date"])
            return redirect(target)
    for errors in form.errors.values():
        for error in errors:
            messages.error(request, error)
    return redirect(target)


@login_required
@require_POST
def linked_event_delete(request, pk: int):
    """Отвязать событие площадки: при следующей синхронизации оно снова станет отдельной бронью."""
    link = get_object_or_404(LinkedEvent.objects.select_related("channel"), pk=pk)
    booking_pk = link.booking_id
    link.delete()
    messages.info(
        request,
        f"Событие «{link.channel.name}» отвязано. После следующей синхронизации оно появится отдельной бронью.",
    )
    return redirect("booking_edit", pk=booking_pk)


@admin_required
@require_POST
def payment_delete(request, pk: int):
    payment = get_object_or_404(Payment, pk=pk)
    booking_pk = payment.booking_id
    payment.delete()
    messages.success(request, "Платёж удалён")
    return redirect(f"{reverse('booking_edit', args=[booking_pk])}#payments")


@login_required
def quote_api(request):
    check_in = parse_date(request.GET.get("check_in", "") or "")
    check_out = parse_date(request.GET.get("check_out", "") or "")
    if not check_in or not check_out or check_out <= check_in or (check_out - check_in).days > 366:
        return JsonResponse({"error": "Неверные даты"}, status=400)
    q = PriceCalculator().quote(check_in, check_out)
    exclude = request.GET.get("exclude")
    overlaps = Booking.objects.active().overlapping(check_in, check_out)
    if exclude and exclude.isdigit():
        overlaps = overlaps.exclude(pk=int(exclude))
    return JsonResponse(
        {
            "total": q.total,
            "nights": q.nights_count,
            "min_stay": q.min_stay,
            "min_stay_ok": q.min_stay_ok,
            "available": not overlaps.exists(),
            "prices": [{"date": n.night.isoformat(), "price": n.price} for n in q.nights],
        }
    )


@login_required
def booking_list(request):
    show = request.GET.get("show", "upcoming")
    today = timezone.localdate()
    qs = Booking.objects.select_related("channel", "guest").prefetch_related("payments")
    if show == "requests":
        qs = qs.filter(status=Booking.Status.REQUEST, check_out__gte=today).order_by("check_in")
    elif show == "debts":
        qs = [
            b
            for b in qs.confirmed().filter(kind=Booking.Kind.BOOKING).order_by("check_in")
            if b.balance_due and b.balance_due > 0
        ]
    elif show == "cancelled":
        qs = qs.filter(status=Booking.Status.CANCELLED).order_by("-updated_at")
    elif show == "past":
        qs = qs.active().filter(check_out__lt=today).order_by("-check_in")
    else:
        show = "upcoming"
        qs = qs.active().filter(check_out__gte=today).order_by("check_in")
    return render(request, "booking/booking_list.html", {"bookings": qs[:200], "show": show})


# ---------------------------------------------------------------- цены


@login_required
def prices_view(request):
    house = House.get()
    house_form = HouseForm(instance=house, prefix="house")
    period_form = PeriodPriceForm(prefix="period", initial={
        "date_from": request.GET.get("start", ""), "date_to": request.GET.get("end", ""),
        "price": request.GET.get("price", ""),
    })
    if request.method == "POST":
        if not is_admin(request.user):
            return forbidden(request, "Цены меняет администратор.")
        if "save_house" in request.POST:
            house_form = HouseForm(request.POST, instance=house, prefix="house")
            if house_form.is_valid():
                house_form.save()
                messages.success(request, "Настройки сохранены")
                return redirect("prices")
        elif "save_period" in request.POST:
            period_form = PeriodPriceForm(request.POST, prefix="period")
            if period_form.is_valid():
                rule = period_form.create_rule()
                messages.success(request, f"Добавлено правило «{rule.name}»")
                return redirect("prices")

    rules = PriceRule.objects.all()
    today = timezone.localdate()
    calc = PriceCalculator(house)
    preview = [calc.night_price(today + timedelta(days=i)) for i in range(14)]
    return render(
        request,
        "booking/prices.html",
        {
            "house_form": house_form,
            "period_form": period_form,
            "comparison_guests": min(6, house.max_guests),
            "rules": rules,
            "preview": preview,
            "today": today,
        },
    )


@admin_required
def rule_edit(request, pk: int | None = None):
    rule = get_object_or_404(PriceRule, pk=pk) if pk else None
    if request.method == "POST":
        form = PriceRuleForm(request.POST, instance=rule)
        if form.is_valid():
            form.save()
            messages.success(request, "Правило сохранено")
            return redirect("prices")
    else:
        initial = {}
        if rule is None and request.GET.get("preset") == "weekend":
            initial = {"name": "Выходные", "weekdays": ["4", "5"], "priority": PriceRule.PRIORITY_WEEKDAYS}
        form = PriceRuleForm(instance=rule, initial=initial)
    return render(request, "booking/rule_form.html", {"form": form, "rule": rule})


@admin_required
@require_POST
def rule_delete(request, pk: int):
    get_object_or_404(PriceRule, pk=pk).delete()
    messages.success(request, "Правило удалено")
    return redirect("prices")


# ---------------------------------------------------------------- площадки


def export_url(channel: Channel) -> str:
    return settings.PUBLIC_BASE_URL.rstrip("/") + reverse("ical_export", args=[channel.export_token])


@admin_required
def channels_view(request):
    channels = list(Channel.objects.all())
    for ch in channels:
        ch.export_url = export_url(ch)
    logs = SyncLog.objects.select_related("channel")[:30]
    local_mode = urlsplit(settings.PUBLIC_BASE_URL).hostname in {"127.0.0.1", "localhost"}
    from .models import AvitoAccount

    return render(
        request,
        "booking/channels.html",
        {
            "channels": channels,
            "logs": logs,
            "local_mode": local_mode,
            "avito": AvitoAccount.get(),
            "yandex_connected": any(platform_key(c.name) == "yandex" and c.import_url for c in channels),
        },
    )


def _channel_page(request, form, channel, preview=None):
    name = form["name"].value() or (channel.name if channel else "")
    return render(
        request,
        "booking/channel_form.html",
        {
            "form": form,
            "channel": channel,
            "export_url": export_url(channel) if channel else "",
            "guide": platform_guide(name),
            "preview": preview,
        },
    )


@admin_required
def channel_edit(request, pk: int | None = None):
    channel = get_object_or_404(Channel, pk=pk) if pk else None
    if request.method == "POST":
        old_url = channel.import_url if channel else ""
        form = ChannelForm(request.POST, instance=channel)
        if form.is_valid():
            channel = form.save()
            if channel.import_url and channel.import_url != old_url:
                messages.success(request, "Ссылка сохранена. Нажмите «Проверить ссылку» — покажем, что придёт с площадки, ничего не меняя.")
                return redirect("channel_edit", pk=channel.pk)
            messages.success(request, "Площадка сохранена")
            return redirect("channels")
        return _channel_page(request, form, channel)

    initial = {}
    key = request.GET.get("platform", "")
    if channel is None and key in PLATFORMS:
        # Площадка могла появиться раньше — например, при загрузке броней из RealtyCalendar
        existing = next((c for c in Channel.objects.all() if platform_key(c.name) == key), None)
        if existing is not None:
            messages.info(request, f"Площадка «{existing.name}» уже есть — допишите в неё ссылку на календарь.")
            return redirect("channel_edit", pk=existing.pk)
        initial = {"name": PLATFORMS[key]["name"], "color": PLATFORMS[key]["color"]}
    elif channel is None:
        initial = {"color": "#8E8E93"}
    elif channel.color.upper() == "#8E8E93" and platform_key(channel.name):
        initial = {"color": PLATFORMS[platform_key(channel.name)]["color"]}  # серый цвет из загрузки → фирменный
    return _channel_page(request, ChannelForm(instance=channel, initial=initial), channel)


@admin_required
@require_POST
def channel_preview(request, pk: int):
    channel = get_object_or_404(Channel, pk=pk)
    form = ChannelForm(instance=channel)
    if not channel.import_url:
        messages.error(request, "Сначала вставьте ссылку на календарь площадки и сохраните")
        return redirect("channel_edit", pk=pk)
    try:
        preview = preview_channel(channel)
    except Exception as exc:  # noqa: BLE001 — показываем любую ошибку площадки как есть
        preview = {"error": str(exc)[:500] or exc.__class__.__name__}
    return _channel_page(request, form, channel, preview)


@admin_required
@require_POST
def channel_sync(request, pk: int):
    channel = get_object_or_404(Channel, pk=pk)
    if not channel.import_url:
        messages.error(request, "Сначала укажите ссылку на календарь площадки")
        return redirect("channels")
    result = sync_channel(channel)
    if result.ok:
        linked = len(result.attached) + len(result.echoed)
        messages.success(
            request,
            f"«{channel.name}»: новых {len(result.created)}, изменено {len(result.updated)}, "
            f"отменено {len(result.cancelled)}" + (f", привязано к уже внесённым {linked}" if linked else ""),
        )
        for w in result.warnings:
            messages.warning(request, w)
    else:
        messages.error(request, f"«{channel.name}»: {result.error}")
    return redirect("channels")


@admin_required
@require_POST
def channel_new_token(request, pk: int):
    from .models import new_token

    channel = get_object_or_404(Channel, pk=pk)
    channel.export_token = new_token()
    channel.save(update_fields=["export_token"])
    messages.warning(request, "Ссылка на наш календарь изменилась — обновите её на площадке!")
    return redirect("channel_edit", pk=pk)


def ical_export(request, token: str):
    """Публичная (по секретной ссылке) выгрузка занятых дат для площадки."""
    channel = Channel.objects.filter(export_token=token).first()
    if channel is None:
        raise Http404()
    Channel.objects.filter(pk=channel.pk).update(last_exported_at=timezone.now())
    resp = HttpResponse(build_export(channel), content_type="text/calendar; charset=utf-8")
    resp["Content-Disposition"] = 'inline; filename="calendar.ics"'
    resp["Cache-Control"] = "no-cache"
    return resp


# ---------------------------------------------------------------- статистика


@login_required
def stats_view(request):
    today = timezone.localdate()
    preset = request.GET.get("period", "this_month")
    date_from = parse_date(request.GET.get("from", "") or "")
    date_to = parse_date(request.GET.get("to", "") or "")
    period = resolve_period(preset, date_from, date_to, today)
    dash = build_dashboard(period, today)
    return render(
        request,
        "booking/stats.html",
        {
            "dash": dash,
            "kpi": dash.kpi,
            "presets": PRESETS,
            "preset": period.preset,
            "date_from": period.start,
            "date_to": period.last_day,
            "chart_data": dash.chart_data(),
            "comparison": build_comparison(today),
            "today": today,
            "sources_height": max(120, 40 * len(dash.sources) + 40),
        },
    )
