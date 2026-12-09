import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlencode, urlsplit

from django import forms
from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from .models import AvitoAccount, ComparableOffer, House
from .permissions import admin_required
from . import yandex_market
from .pricing import PriceCalculator


class StayForm(forms.Form):
    start = forms.DateField(label="Первая ночь", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    end = forms.DateField(label="Последняя ночь включительно", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    guests = forms.IntegerField(label="Гостей", min_value=1)

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end"):
            nights = (data["end"] - data["start"]).days + 1
            if not 1 <= nights <= 366 or data["end"] == date.max:
                self.add_error("end", "Выберите период от 1 до 366 ночей.")
        return data


class OfferForm(forms.Form):
    url = forms.URLField(label="Ссылка на объявление Авито", max_length=1000, assume_scheme="https")
    area = forms.IntegerField(label="Площадь дома, м²", min_value=1, max_value=10000)
    total = forms.IntegerField(label="Стоимость за всё проживание, ₽", min_value=1, max_value=999999999)

    def clean_url(self):
        url = urlsplit(self.cleaned_data["url"])
        match = re.fullmatch(r"/sheregesh/[^?#]+_([1-9][0-9]{4,17})/?", url.path, re.IGNORECASE)
        if url.scheme != "https" or url.netloc.lower() not in ("avito.ru", "www.avito.ru", "m.avito.ru") or not match:
            raise forms.ValidationError("Вставьте полную ссылку на объявление в Шерегеше с номером в конце адреса.")
        self.item_id = match[1]
        if AvitoAccount.objects.filter(item_id=int(self.item_id)).exists():
            raise forms.ValidationError("Это собственное объявление дома.")
        return "https://www.avito.ru" + url.path.rstrip("/")


def rubles(value):
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


@admin_required
def compare(request, automatic=False):
    house = House.get()
    params = request.GET
    default_guests = min(6, house.max_guests)
    stay = StayForm(params if params else None, initial={"guests": default_guests})
    stay.fields["guests"].widget.attrs["max"] = house.max_guests
    offer = OfferForm(request.POST if not automatic and request.method == "POST" else None)
    context = dict(stay=stay, offer=offer, house=house, automatic=automatic)
    if not stay.is_valid():
        return render(request, "booking/market_prices.html", context)
    start, end, guests = (stay.cleaned_data[k] for k in ("start", "end", "guests"))
    if guests > house.max_guests:
        stay.add_error("guests", f"Дом рассчитан максимум на {house.max_guests} гостей.")
        return render(request, "booking/market_prices.html", context)
    checkout = end + timedelta(days=1)
    query = urlencode(dict(start=start, end=end, guests=guests))
    records = ComparableOffer.objects.filter(check_in=start, check_out=checkout, guests=guests)
    if not automatic and request.method == "POST" and request.POST.get("action") == "remove":
        records.filter(item_id=request.POST.get("item_id", "")).delete()
        return redirect(reverse("market_prices") + "?" + query)
    area = house.area_m2
    if not area:
        context["missing_area"] = True
        return render(request, "booking/market_prices.html", context)
    low, high = (area*80 + 99)//100, area*120//100
    if not automatic and request.method == "POST" and offer.is_valid():
        if not low <= offer.cleaned_data["area"] <= high:
            offer.add_error("area", f"Подходящая площадь для сравнения: {low}–{high} м².")
        else:
            ComparableOffer.objects.update_or_create(check_in=start, check_out=checkout, guests=guests,
                item_id=offer.item_id, defaults=offer.cleaned_data)
            messages.success(request, "Проверенная цена сохранена.")
            return redirect(reverse("market_prices") + "?" + query)
    own = PriceCalculator(house).quote(start, checkout)
    n = own.nights_count
    eligible = records.filter(area__range=(low, high), checked_at__gte=timezone.now()-timedelta(days=2))
    sample = [] if automatic else sorted(eligible, key=lambda r: (abs(r.area-area), r.item_id))[:5]
    if automatic:
        sample, context["notice"] = yandex_market.search(house, start, checkout, guests, low, high)
    for row in sample:
        row.nightly = rubles(Decimal(row.total)/n)
    context.update(ready=True, start=start, checkout=checkout, guests=guests, nights=n, low=low, high=high,
                   sample=sample, own=rubles(Decimal(own.total)/n), own_total=own.total,
                   min_stay=own.min_stay if not own.min_stay_ok else None,
                   others=None if automatic else records.exclude(pk__in=[r.pk for r in sample]).order_by("-checked_at"),
                   previous=None if automatic else ComparableOffer.objects.exclude(item_id__in=records.values("item_id"))
                       .values("item_id","url").order_by("item_id","url").distinct()[:20])
    if len(sample) >= 3:
        mean = rubles(Decimal(sum(r.total for r in sample))/(n*len(sample)))
        context.update(mean=mean, minimum=min(r.nightly for r in sample), maximum=max(r.nightly for r in sample),
                       apply_query=urlencode(dict(start=start,end=end,price=mean)))
    return render(request, "booking/market_prices.html", context)
