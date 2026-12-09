from datetime import timedelta
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import ComparableOffer, House, PriceRule


class MarketPricesTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create(username="owner", is_superuser=True)
        self.client.force_login(self.user)
        house = House.get()
        house.area_m2, house.base_price = 80, 12000
        house.save()
        self.url = reverse("market_prices") + "?start=2026-12-30&end=2027-01-02&guests=6"

    def offer(self, item, area, total):
        return self.client.post(self.url, dict(area=area, total=total,
            url=f"https://www.avito.ru/sheregesh/doma_dachi_kottedzhi/dom_{item}?tracking=x"))

    def test_comparison_and_price_prefill(self):
        for item, area, total in [(10001, 80, 40000), (10002, 75, 60000), (10003, 90, 80000)]:
            self.assertEqual(self.offer(item, area, total).status_code, 302)
        self.offer(10001, 80, 40000)
        self.assertEqual(ComparableOffer.objects.count(), 3)
        response = self.client.get(self.url)
        self.assertEqual(response.context["nights"], 4)
        self.assertEqual(response.context["mean"], 15000)
        self.assertEqual(response.context["own_total"], 48000)
        self.assertContains(response, "Авито № 10003")
        price = self.client.get(reverse("prices") + "?" + response.context["apply_query"])
        self.assertEqual(price.context["period_form"]["price"].value(), "15000")
        self.assertFalse(PriceRule.objects.exists())
        self.assertNotIn("mean", self.client.get(self.url.replace("guests=6", "guests=4")).context)
        ComparableOffer.objects.filter(item_id="10002").update(checked_at=timezone.now()-timedelta(days=3))
        self.assertNotIn("mean", self.client.get(self.url).context)

    def test_area_access_and_reversed_period(self):
        self.assertContains(self.offer(10001, 110, 50000), "64–96")
        self.assertFalse(ComparableOffer.objects.exists())
        self.assertContains(self.client.get(self.url.replace("2027-01-02","2026-12-29")), "от 1 до 366")
        self.user.is_superuser = False
        self.user.save()
        self.assertEqual(self.client.get(self.url).status_code, 403)
