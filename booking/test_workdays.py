from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import ProductionYear
from .workdays import BUNDLED, day_info, local_years, refresh_year, update_year


class ProductionCalendarTests(TestCase):
    def test_december_and_january_use_their_own_year(self):
        first, last = date(2026, 12, 31), date(2027, 1, 1)
        years = local_years(first, last)
        self.assertIn("04.01", day_info(first, years)["label"])
        self.assertEqual(day_info(last, years)["kind"], "holiday")
        self.assertIn("03.01", day_info(date(2027, 12, 31), years)["label"])
        self.assertEqual(day_info(date(2027, 2, 20), years)["kind"], "short")
        self.assertEqual(day_info(date(2027, 2, 22), years)["kind"], "transfer")
        self.assertEqual(day_info(date(2027, 2, 21), years)["kind"], "weekend")
        self.assertIsNone(day_info(date(2027, 2, 24), years))

    @patch("booking.workdays.requests.get")
    def test_invalid_year_or_incomplete_feed_preserves_saved_data(self, get):
        get.return_value.content = (BUNDLED / "2026.xml").read_bytes()
        refresh_year(2026)
        saved = ProductionYear.objects.get(pk=2026)
        for invalid in [(BUNDLED / "2027.xml").read_bytes(), b'<calendar year="2026" date="2025.10.01"/>']:
            get.return_value.content = invalid
            self.assertFalse(update_year(2026))
            self.assertEqual(ProductionYear.objects.get(pk=2026).days, saved.days)

    @patch("booking.workdays.requests.get", side_effect=AssertionError("network during rendering"))
    def test_calendar_page_offline_and_unknown_year(self, get):
        self.client.force_login(get_user_model().objects.create_user(username="planner"))
        url = reverse("calendar")
        december = self.client.get(url, {"m": "2026-12"})
        self.assertContains(december, "Выходной перенесён с 04.01")
        self.assertContains(december, "Рождество Христово")
        self.assertContains(self.client.get(url, {"m": "2027-12"}), "Переносы на 2028 год не подтверждены")
        self.assertEqual(self.client.post(reverse("refresh_workdays"), {"month":"2026-12"}).status_code, 403)

    @patch("booking.views.timezone.localdate", return_value=date(2027, 3, 6))
    def test_calendar_styles_weekend_dates_and_keeps_holiday_badges(self, localdate):
        self.client.force_login(get_user_model().objects.create_user(username="planner"))
        response = self.client.get(reverse("calendar"), {"m": "2027-03"})
        self.assertContains(response, '<span class="num weekend">6</span>', html=True)
        self.assertContains(response, '<span class="num">8</span>')
        self.assertContains(response, '<span aria-hidden="true" class="wd-mark holiday">★</span>', html=True)
        self.assertNotContains(response, "wd-mark weekend")
        self.assertNotContains(response, 'data-workday="Выходной"')
