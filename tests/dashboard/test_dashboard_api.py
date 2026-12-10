from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

import yaml
from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.bookings.models import Booking
from apps.clubs.models import Club
from apps.courts.models import (
    Court,
    CourtImage,
    CourtPaymentMethod,
    CourtWorkingHour,
    CourtWorkingHourPricePeriod,
)
from apps.images.models import Image
from apps.profiles.models import Profile, StaffProfile
from apps.settlements.models import Settlement, SettlementTransaction
from apps.transactions.models import Transaction
from tests.booking_factories import persist_booking
from tests.profile_factories import (
    ProfileIdentityMixin,
    grant_owner_club,
    grant_staff_court,
)


class DashboardAPITestCase(ProfileIdentityMixin, APITestCase):
    password = "test-pass-123"

    def assert_field_error(self, response, field):
        self.assertEqual(response.data["success"], False)
        self.assertEqual(response.data["code"], "VALIDATION_ERROR")
        self.assertIn(field, response.data["field_errors"])

    def create_user(self, phone_number=None, **extra_fields) -> User:
        extra_fields.setdefault("password", getattr(self, "password", "test-pass-123"))
        from tests.profile_factories import create_user as factory_create_user

        return factory_create_user(phone_number=phone_number, **extra_fields)

    def create_club(self, name: str, slug: str, **extra_fields) -> Club:
        data = {
            "name": name,
            "slug": slug,
            "governorate": "ASSIUT",
            "city": "ASSIUT_MARKAZ",
        }
        data.update(extra_fields)
        return Club.objects.create(**data)

    def create_court(self, club: Club, name: str, **extra_fields) -> Court:
        data = {
            "club": club,
            "name": name,
            "default_price": Decimal("300.00"),
            "slot_duration_minutes": 60,
        }
        data.update(extra_fields)
        # Working hours are usually seeded next; keep deposit >= lowest price.
        data.setdefault("minimum_deposit", data["default_price"])
        return Court.objects.create(**data)

    def time_at(self, hour: int, minute: int = 0):
        return timezone.datetime(
            2026, 7, 6, hour, minute, tzinfo=timezone.get_current_timezone()
        )

    def create_working_hours(
        self,
        court: Court,
        *,
        opens_at=time(8, 0),
        closes_at=time(12, 0),
        is_closed=False,
    ):
        for weekday in CourtWorkingHour.Weekday.values:
            working_hour = CourtWorkingHour.objects.create(court=court, weekday=weekday)
            if not is_closed:
                CourtWorkingHourPricePeriod.objects.create(
                    working_hour=working_hour,
                    starts_at=opens_at,
                    ends_at=closes_at,
                    price=court.default_price,
                )

    def create_booking(self, court: Court, **extra_fields) -> Booking:
        extra_fields.setdefault("start_time", self.time_at(9))
        extra_fields.setdefault("end_time", self.time_at(10))
        extra_fields.setdefault("customer_name", "Dashboard Customer")
        extra_fields.setdefault("customer_phone", "+201000000001")
        return persist_booking(court, **extra_fields)

    def create_transaction(self, booking: Booking, **extra_fields) -> Transaction:
        created = extra_fields.pop("created", self.time_at(13))
        data = {
            "booking": booking,
            "amount": Decimal("100.00"),
            "payment_method": Transaction.PaymentMethod.CASH,
        }
        data.update(extra_fields)
        transaction_obj = Transaction.objects.create(**data)
        Transaction.objects.filter(pk=transaction_obj.pk).update(created=created)
        transaction_obj.refresh_from_db()
        return transaction_obj

    def create_settlement(self, club: Club, **extra_fields) -> Settlement:
        created = extra_fields.pop("created", self.time_at(14))
        extra_fields.pop("period_start", None)
        extra_fields.pop("period_end", None)
        extra_fields.pop("status", None)
        extra_fields.pop("transaction_count", None)
        extra_fields.pop("settled_at", None)
        extra_fields.pop("modified", None)
        data = {
            "club": club,
            "total_amount": Decimal("100.00"),
        }
        data.update(extra_fields)
        settlement = Settlement.objects.create(**data)
        Settlement.objects.filter(pk=settlement.pk).update(created=created)
        settlement.refresh_from_db()
        return settlement

    def availability_url(self, club, court):
        return reverse(
            "club-court-availability",
            kwargs={"club_slug": club.slug, "court_id": court.id},
        )

    def public_availability_url(self, club, court):
        return reverse(
            "public-court-availability",
            kwargs={"club_slug": club.slug, "court_id": court.id},
        )

    def calendar_url(self, club):
        return reverse("club-calendar", kwargs={"club_slug": club.slug})

    def overview_url(self, club):
        return reverse("club-dashboard-overview", kwargs={"club_slug": club.slug})

    def summary_url(self, club):
        return reverse("club-dashboard-summary", kwargs={"club_slug": club.slug})

    def revenue_url(self, club):
        return reverse("club-dashboard-revenue", kwargs={"club_slug": club.slug})

    def utilization_url(self, club):
        return reverse(
            "club-dashboard-court-utilization", kwargs={"club_slug": club.slug}
        )

    def range_params(self):
        return {
            "date_from": self.time_at(0).isoformat(),
            "date_to": self.time_at(23).isoformat(),
        }


class DashboardDataMixin:

    def setUp(self):
        self.platform_admin = self.create_platform_admin()
        self.owner = self.create_user()
        self.staff = self.create_user()
        self.other_staff = self.create_user()
        self.club = self.create_club("Dashboard Club", "dashboard-club")
        self.other_club = self.create_club("Other Dashboard Club", "other-dashboard")
        self.court = self.create_court(self.club, "Dashboard Court 1")
        self.other_court = self.create_court(self.club, "Dashboard Court 2")
        self.cross_club_court = self.create_court(self.other_club, "Cross Court")
        self.create_working_hours(self.court)
        self.create_working_hours(self.other_court)
        self.create_working_hours(self.cross_club_court)
        grant_owner_club(self.owner, self.club)
        grant_staff_court(self.staff, self.court)
        grant_staff_court(self.other_staff, self.cross_club_court)
        self.hold = self.create_booking(
            self.court,
            customer_name="Hold Customer",
            customer_phone="+201000000101",
            start_time=self.time_at(9),
            end_time=self.time_at(10),
            status=Booking.Status.HOLD,
        )
        Booking.objects.filter(pk=self.hold.pk).update(hold_expires_at=self.time_at(21))
        self.hold.refresh_from_db()
        self.confirmed = self.create_booking(
            self.court,
            customer_name="Confirmed Customer",
            customer_phone="+201000000102",
            start_time=self.time_at(10),
            end_time=self.time_at(11),
            status=Booking.Status.CONFIRMED,
        )
        self.completed = self.create_booking(
            self.court,
            customer_name="Completed Customer",
            customer_phone="+201000000103",
            start_time=self.time_at(11),
            end_time=self.time_at(12),
            status=Booking.Status.COMPLETED,
        )
        self.cancelled = self.create_booking(
            self.court,
            customer_name="Cancelled Customer",
            customer_phone="+201000000104",
            start_time=self.time_at(8),
            end_time=self.time_at(9),
            status=Booking.Status.CANCELLED,
        )
        self.no_show = self.create_booking(
            self.court,
            customer_name="No Show Customer",
            customer_phone="+201000000105",
            start_time=self.time_at(8),
            end_time=self.time_at(9),
            status=Booking.Status.NO_SHOW,
        )
        self.expired = self.create_booking(
            self.court,
            customer_name="Expired Customer",
            customer_phone="+201000000106",
            start_time=self.time_at(8),
            end_time=self.time_at(9),
            status=Booking.Status.EXPIRED,
        )
        self.other_court_booking = self.create_booking(
            self.other_court,
            customer_name="Other Court Customer",
            customer_phone="+201000000107",
            start_time=self.time_at(9),
            end_time=self.time_at(10),
            status=Booking.Status.CONFIRMED,
        )
        self.cross_club_booking = self.create_booking(
            self.cross_club_court,
            customer_name="Cross Club Customer",
            customer_phone="+201000000108",
            start_time=self.time_at(9),
            end_time=self.time_at(10),
            status=Booking.Status.CONFIRMED,
        )
        self.pending_transaction = self.create_transaction(
            self.confirmed,
            amount=Decimal("100.00"),
            created_by=self.staff.profile,
            created=self.time_at(13),
        )
        self.settled_transaction = self.create_transaction(
            self.completed,
            amount=Decimal("300.00"),
            created_by=self.staff.profile,
            created=self.time_at(13, 10),
        )
        self.unsettled_transaction = self.create_transaction(
            self.other_court_booking,
            amount=Decimal("80.00"),
            payment_method=Transaction.PaymentMethod.DIGITAL_WALLET,
            payment_reference="DASH-DIGITAL-001",
            created_by=self.staff.profile,
            created=self.time_at(13, 20),
        )
        self.settled_settlement = self.create_settlement(
            self.club,
            court=self.court,
            total_amount=Decimal("400.00"),
            settled_by=self.platform_admin.profile,
            created=self.time_at(14, 10),
        )
        SettlementTransaction.objects.create(
            settlement=self.settled_settlement,
            transaction=self.pending_transaction,
            amount=self.pending_transaction.amount,
        )
        SettlementTransaction.objects.create(
            settlement=self.settled_settlement,
            transaction=self.settled_transaction,
            amount=self.settled_transaction.amount,
        )


class AvailabilityTests(DashboardDataMixin, DashboardAPITestCase):

    @freeze_time("2026-07-01 08:00:00")
    def test_public_availability_is_anonymous_and_sanitized(self):
        response = self.client.get(
            self.public_availability_url(self.club, self.court), {"date": "2026-07-06"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["slots"]), 4)
        slot = response.data["slots"][0]
        self.assertEqual(set(slot), {"start_time", "end_time", "availability", "price"})
        self.assertEqual(slot["availability"], "AVAILABLE")
        # Prices are public only for courts that accept player bookings.
        self.assertIsNone(slot["price"])
        self.assertIsNone(response.data["player_booking"])
        payload = response.content.decode()
        # "player_booking" / "payment_methods" are intentional public self-booking
        # configuration (deposit + receiving accounts), so the generic substrings
        # "booking" and "payment" are no longer forbidden; private values are.
        for private_value in (
            "blocking_booking",
            "blocking_status",
            "blocking_source",
            "hold_expires_at",
            "customer_name",
            "customer_phone",
            "notes",
            "payment_reference",
            "transaction",
            "staff",
            "recurring_context",
            "HOLD",
            "CONFIRMED",
            "COMPLETED",
            "NO_SHOW",
            "Hold Customer",
            "+201000000101",
            "DASH-CASH-001",
        ):
            self.assertNotIn(private_value, payload)

    def test_public_availability_and_discovery_show_the_grass_type(self):
        self.court.surface_type = "NATURAL_GRASS"
        self.court.save(update_fields=["surface_type"])

        availability = self.client.get(
            self.public_availability_url(self.club, self.court), {"date": "2026-07-06"}
        )
        discovery = self.client.get(reverse("public-court-discovery"), {"page": 1})

        self.assertEqual(availability.status_code, status.HTTP_200_OK)
        self.assertEqual(
            availability.data["court"],
            {
                "id": self.court.id,
                "name": self.court.name,
                "surface_type": "NATURAL_GRASS",
                "players_count": 10,
                "description": None,
            },
        )
        self.assertEqual(discovery.data["results"][0]["surface_type"], "NATURAL_GRASS")

    def test_public_availability_shows_the_court_size_and_description(self):
        self.court.players_count = 14
        self.court.description = "ملعب مغطى وفيه إضاءة ليلية"
        self.court.save(update_fields=["players_count", "description"])

        availability = self.client.get(
            self.public_availability_url(self.club, self.court), {"date": "2026-07-06"}
        )
        discovery = self.client.get(reverse("public-court-discovery"), {"page": 1})

        self.assertEqual(availability.status_code, status.HTTP_200_OK)
        self.assertEqual(availability.data["court"]["players_count"], 14)
        self.assertEqual(
            availability.data["court"]["description"], "ملعب مغطى وفيه إضاءة ليلية"
        )
        discovered = next(
            item
            for item in discovery.data["results"]
            if item["court_id"] == self.court.id
        )
        self.assertEqual(discovered["players_count"], 14)
        # Discovery cards stay short: the description is only on the schedule.
        self.assertNotIn("description", discovered)

    def test_anonymous_rejected(self):
        response = self.client.get(
            self.availability_url(self.club, self.court), {"date": "2026-07-06"}
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_staff_rejected_for_other_court(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(
            self.availability_url(self.club, self.other_court), {"date": "2026-07-06"}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_inactive_court_returns_clear_error(self):
        self.client.force_authenticate(user=self.platform_admin)
        self.court.is_active = False
        self.court.save(update_fields=["is_active"])
        response = self.client.get(
            self.availability_url(self.club, self.court), {"date": "2026-07-06"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_field_error(response, "court")

    def test_date_required(self):
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.availability_url(self.club, self.court))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_field_error(response, "date")

    def test_working_hours_generate_slots_and_block_blocking_bookings(self):
        self.client.force_authenticate(user=self.platform_admin)
        with patch("django.utils.timezone.now", return_value=self.time_at(7)):
            response = self.client.get(
                self.availability_url(self.club, self.court), {"date": "2026-07-06"}
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["slots"]), 4)
        self.assertEqual(response.data["slots"][0]["is_available"], True)
        self.assertEqual(response.data["slots"][0]["available"], True)
        self.assertIsNone(response.data["slots"][0]["blocking_status"])
        self.assertEqual(response.data["slots"][1]["is_available"], False)
        self.assertEqual(response.data["slots"][1]["blocking_status"], "HOLD")
        self.assertEqual(
            response.data["slots"][1]["hold_expires_at"],
            timezone.localtime(self.hold.hold_expires_at).isoformat(),
        )
        self.assertEqual(response.data["slots"][2]["is_available"], False)
        self.assertEqual(response.data["slots"][2]["blocking_status"], "CONFIRMED")
        self.assertIsNone(response.data["slots"][2]["hold_expires_at"])
        self.assertEqual(response.data["slots"][3]["is_available"], False)
        self.assertEqual(response.data["slots"][3]["blocking_status"], "COMPLETED")

    def test_closed_day_returns_no_slots(self):
        CourtWorkingHour.objects.filter(
            court=self.court, weekday=CourtWorkingHour.Weekday.TUESDAY
        ).delete()
        CourtWorkingHour.objects.create(
            court=self.court, weekday=CourtWorkingHour.Weekday.TUESDAY
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.availability_url(self.club, self.court), {"date": "2026-07-07"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["is_closed"])
        self.assertEqual(response.data["slots"], [])

    def test_slot_duration_minutes_respected(self):
        short_court = self.create_court(
            self.club, "Thirty Minute Court", slot_duration_minutes=30
        )
        working_hour = CourtWorkingHour.objects.create(
            court=short_court, weekday=CourtWorkingHour.Weekday.MONDAY
        )
        CourtWorkingHourPricePeriod.objects.create(
            working_hour=working_hour,
            starts_at=time(8, 0),
            ends_at=time(9, 0),
            price=short_court.default_price,
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.availability_url(self.club, short_court), {"date": "2026-07-06"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["slots"]), 2)

    def test_slots_in_the_last_48_hours_remain_available_for_historical_booking(self):
        free_court = self.create_court(self.club, "Elapsed Slot Court")
        self.create_working_hours(free_court)
        self.client.force_authenticate(user=self.platform_admin)
        with patch("django.utils.timezone.now", return_value=self.time_at(9, 30)):
            response = self.client.get(
                self.availability_url(self.club, free_court), {"date": "2026-07-06"}
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        slots = response.data["slots"]
        self.assertEqual(len(slots), 4)
        self.assertTrue(slots[0]["available"])
        self.assertTrue(slots[0]["is_available"])
        self.assertTrue(slots[1]["available"])
        self.assertTrue(slots[2]["available"])
        self.assertTrue(slots[3]["available"])

        with patch(
            "django.utils.timezone.now",
            return_value=self.time_at(9, 30) + timedelta(days=80),
        ):
            historical_day = self.client.get(
                self.availability_url(self.club, free_court), {"date": "2026-07-06"}
            )
        self.assertTrue(all(slot["available"] for slot in historical_day.data["slots"]))


@override_settings(IMAGES_PUBLIC_BASE_URL="https://images.sloty.test")
class PublicCourtDiscoveryTests(DashboardAPITestCase):
    def setUp(self):
        self.club = self.create_club("Discovery Club", "discovery-club")
        self.court = self.create_court(self.club, "Alpha Court")
        self.create_working_hours(self.court)

    def discovery_url(self):
        return reverse("public-court-discovery")

    def search_url(self):
        return reverse("public-court-search")

    def create_image(self, court, *, key, position):
        image = Image.objects.create(
            display_key=f"images/{key}/display.webp",
            thumbnail_key=f"images/{key}/thumbnail.webp",
            width=1200,
            height=800,
        )
        return CourtImage.objects.create(court=court, image=image, position=position)

    def test_discovery_is_anonymous_paginated_public_and_stably_ordered(self):
        self.create_image(self.court, key="first", position=1)
        self.create_image(self.court, key="later", position=2)
        second = self.create_court(self.club, "Bravo Court")
        self.create_working_hours(second)
        inactive_court = self.create_court(self.club, "Hidden Court", is_active=False)
        inactive_club = self.create_club("Hidden Club", "hidden-club", is_active=False)
        self.create_court(inactive_club, "Hidden Club Court")

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.discovery_url(), {"page": 1})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(queries), 2)
        self.assertEqual(response.data["count"], 2)
        self.assertIsNone(response.data["next"])
        self.assertEqual(response.data["previous"], None)
        self.assertEqual(
            [item["court_name"] for item in response.data["results"]],
            ["Alpha Court", "Bravo Court"],
        )
        item = response.data["results"][0]
        self.assertEqual(
            set(item),
            {
                "court_id",
                "court_name",
                "surface_type",
                "players_count",
                "accepts_player_booking",
                "club_slug",
                "club_name",
                "governorate",
                "city",
                "address",
                "image_url",
            },
        )
        # Not set by the owner yet.
        self.assertIsNone(item["surface_type"])
        self.assertEqual(item["players_count"], 10)
        self.assertFalse(item["accepts_player_booking"])
        self.assertEqual(item["club_slug"], self.club.slug)
        self.assertEqual(item["governorate"], "أسيوط")
        self.assertEqual(item["city"], "مركز أسيوط")
        self.assertEqual(
            item["image_url"], "https://images.sloty.test/images/first/display.webp"
        )
        self.assertNotIn(
            inactive_court.id,
            {item["court_id"] for item in response.data["results"]},
        )

    def test_search_court_only_hides_inactive_or_unknown_courts(self):
        active = self.client.get(self.search_url(), {"court_id": self.court.id})
        self.assertEqual(active.status_code, status.HTTP_200_OK)
        self.assertEqual(active.data["count"], 1)
        self.assertEqual(active.data["results"][0]["court_id"], self.court.id)

        self.court.is_active = False
        self.court.save(update_fields=["is_active"])
        hidden = self.client.get(self.search_url(), {"court_id": self.court.id})
        unknown = self.client.get(self.search_url(), {"court_id": 999999})
        self.assertEqual(hidden.status_code, status.HTTP_200_OK)
        self.assertEqual(unknown.status_code, status.HTTP_200_OK)
        self.assertEqual(hidden.data["results"], [])
        self.assertEqual(unknown.data["results"], [])

    def test_discovery_uses_standard_pagination_without_repeating_courts(self):
        for index in range(20):
            self.create_court(self.club, f"Court {index:02}")

        first_page = self.client.get(self.discovery_url(), {"page": 1})
        last_page = self.client.get(self.discovery_url(), {"page": 2})

        self.assertEqual(first_page.status_code, status.HTTP_200_OK)
        self.assertEqual(last_page.status_code, status.HTTP_200_OK)
        self.assertEqual(first_page.data["count"], 21)
        self.assertIsNotNone(first_page.data["next"])
        self.assertIsNone(last_page.data["next"])
        self.assertEqual(
            set(item["court_id"] for item in first_page.data["results"])
            & set(item["court_id"] for item in last_page.data["results"]),
            set(),
        )

    def test_discovery_returns_null_image_url_when_the_cdn_is_not_configured(self):
        self.create_image(self.court, key="without-cdn", position=0)

        with override_settings(IMAGES_PUBLIC_BASE_URL=""):
            response = self.client.get(self.discovery_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["results"][0]["image_url"])

    def test_search_reuses_exact_slot_availability_and_returns_requested_matches(self):
        today = timezone.localdate()
        second = self.create_court(
            self.club,
            "Ninety Minute Court",
            slot_duration_minutes=90,
        )
        self.create_working_hours(second, opens_at=time(8), closes_at=time(11))
        booking_start = timezone.make_aware(
            datetime.combine(today, time(10)), timezone.get_current_timezone()
        )
        self.create_booking(
            self.court,
            start_time=booking_start,
            end_time=booking_start + timedelta(hours=1),
        )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                self.search_url(),
                {"date": today.isoformat(), "times": "09:00,10:00,11:00"},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual(len(queries), 4)
        results = {item["court_id"]: item for item in response.data["results"]}
        self.assertEqual(results[self.court.id]["matching_times"], ["09:00", "11:00"])
        self.assertNotIn(second.id, results)

        day_only = self.client.get(self.search_url(), {"date": today.isoformat()})
        self.assertEqual(day_only.status_code, status.HTTP_200_OK)
        day_only_results = {item["court_id"]: item for item in day_only.data["results"]}
        self.assertIn(self.court.id, day_only_results)
        self.assertNotIn("matching_times", day_only_results[self.court.id])

    def make_bookable(self, court):
        court.player_booking_enabled = True
        court.minimum_deposit = Decimal("150.00")
        court.save(update_fields=["player_booking_enabled", "minimum_deposit"])
        return CourtPaymentMethod.objects.create(
            court=court,
            method_type=CourtPaymentMethod.MethodType.INSTAPAY,
            receiver_number="+201012345678",
            receiver_name="Ahmed",
        )

    def test_discovery_flags_courts_players_can_book_online(self):
        bookable = self.create_court(self.club, "Bookable Court")
        self.make_bookable(bookable)
        switch_only = self.create_court(self.club, "Switch Only Court")
        switch_only.player_booking_enabled = True
        switch_only.minimum_deposit = Decimal("150.00")
        switch_only.save(update_fields=["player_booking_enabled", "minimum_deposit"])
        inactive_method_court = self.create_court(self.club, "Old Number Court")
        method = self.make_bookable(inactive_method_court)
        method.is_active = False
        method.save(update_fields=["is_active"])

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.discovery_url(), {"page": 1})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # The flag is annotated, so it adds no query per court.
        self.assertEqual(len(queries), 2)
        flags = {
            item["court_name"]: item["accepts_player_booking"]
            for item in response.data["results"]
        }
        self.assertEqual(
            flags,
            {
                "Alpha Court": False,
                "Bookable Court": True,
                "Old Number Court": False,
                "Switch Only Court": False,
            },
        )

    def test_search_keeps_only_courts_players_can_book_online(self):
        bookable = self.create_court(self.club, "Bookable Court")
        self.create_working_hours(bookable)
        self.make_bookable(bookable)

        only_bookable = self.client.get(self.search_url(), {"player_booking": "true"})
        self.assertEqual(only_bookable.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["court_id"] for item in only_bookable.data["results"]], [bookable.id]
        )
        self.assertTrue(only_bookable.data["results"][0]["accepts_player_booking"])

        with_date = self.client.get(
            self.search_url(),
            {"player_booking": "true", "date": timezone.localdate().isoformat()},
        )
        self.assertEqual(with_date.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["court_id"] for item in with_date.data["results"]], [bookable.id]
        )

        everything = self.client.get(self.search_url(), {"player_booking": "false"})
        self.assertEqual(everything.data["count"], 2)

    def test_search_rejects_invalid_public_parameters(self):
        today = timezone.localdate().isoformat()
        cases = (
            {"court_id": "not-an-id"},
            {"date": today, "times": "09:00,10:00,11:00,12:00,13:00,14:00"},
            {"date": today, "times": "9:00"},
            {"times": "10:00"},
            {"date": (timezone.localdate() + timedelta(days=31)).isoformat()},
            {"player_booking": "maybe"},
        )
        for params in cases:
            with self.subTest(params=params):
                response = self.client.get(self.search_url(), params)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assert_field_error(
                    response,
                    next(iter(response.data["field_errors"])),
                )


class CalendarTests(DashboardDataMixin, DashboardAPITestCase):

    def test_anonymous_rejected(self):
        response = self.client.get(self.calendar_url(self.club), {"date": "2026-07-06"})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_staff_sees_assigned_court_items_only(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.calendar_url(self.club), {"date": "2026-07-06"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(
            self.other_court_booking.id, {item["id"] for item in response.data["items"]}
        )
        self.assertIn(
            self.confirmed.id, {item["id"] for item in response.data["items"]}
        )

    def test_date_range_court_status_and_cross_club_scoping(self):
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.calendar_url(self.club),
            {
                **self.range_params(),
                "court": self.court.id,
                "status": Booking.Status.CONFIRMED,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {item["id"] for item in response.data["items"]}
        self.assertEqual(ids, {self.confirmed.id})
        self.assertNotIn(self.cross_club_booking.id, ids)
        item = response.data["items"][0]
        self.assertEqual(item["paid_amount"], "100.00")
        self.assertEqual(item["remaining_amount"], "200.00")
        self.assertFalse(item["is_fully_paid"])

    def test_date_filter_defaults_to_single_day(self):
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.calendar_url(self.club), {"date": "2026-07-06"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(
            self.cross_club_booking.id, {item["id"] for item in response.data["items"]}
        )

    def test_logically_expired_hold_is_omitted_from_calendar(self):
        Booking.objects.filter(pk=self.hold.pk).update(
            hold_expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.calendar_url(self.club), {"date": "2026-07-06"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {item["id"] for item in response.data["items"]}
        self.assertNotIn(self.hold.id, ids)
        self.assertIn(self.confirmed.id, ids)
        self.hold.refresh_from_db()
        self.assertEqual(self.hold.status, Booking.Status.HOLD)

    def test_working_hours_change_affects_slots_but_keeps_existing_booking(self):
        booking = self.create_booking(
            self.court,
            customer_name="Earlier Booking",
            customer_phone="+201000001901",
            start_time=self.time_at(8),
            end_time=self.time_at(9),
            status=Booking.Status.CONFIRMED,
        )
        for working_hour in self.court.working_hours.all():
            working_hour.pricing_periods.all().delete()
            CourtWorkingHourPricePeriod.objects.create(
                working_hour=working_hour,
                starts_at=time(10, 0),
                ends_at=time(12, 0),
                price=self.court.default_price,
            )

        self.client.force_authenticate(user=self.platform_admin)
        calendar = self.client.get(self.calendar_url(self.club), {"date": "2026-07-06"})
        availability = self.client.get(
            self.availability_url(self.club, self.court), {"date": "2026-07-06"}
        )

        self.assertEqual(calendar.status_code, status.HTTP_200_OK)
        self.assertIn(booking.id, {item["id"] for item in calendar.data["items"]})
        self.assertEqual(availability.status_code, status.HTTP_200_OK)
        self.assertEqual(availability.data["opens_at"], "10:00:00")
        self.assertTrue(
            all(
                slot["start_time"] >= self.time_at(10).isoformat()
                for slot in availability.data["slots"]
            )
        )

    def test_deleting_working_hours_closes_availability_but_keeps_booking(self):
        booking = self.create_booking(
            self.court,
            customer_name="Historical Booking",
            customer_phone="+201000001902",
            start_time=self.time_at(8),
            end_time=self.time_at(9),
            status=Booking.Status.CONFIRMED,
        )
        self.court.working_hours.all().delete()
        self.client.force_authenticate(user=self.platform_admin)

        calendar = self.client.get(self.calendar_url(self.club), {"date": "2026-07-06"})
        availability = self.client.get(
            self.availability_url(self.club, self.court), {"date": "2026-07-06"}
        )

        self.assertEqual(calendar.status_code, status.HTTP_200_OK)
        self.assertIn(booking.id, {item["id"] for item in calendar.data["items"]})
        self.assertEqual(availability.status_code, status.HTTP_200_OK)
        self.assertTrue(availability.data["is_closed"])
        self.assertEqual(availability.data["slots"], [])

    def test_active_hold_remains_on_calendar_before_deadline(self):
        self.client.force_authenticate(user=self.platform_admin)
        with patch("django.utils.timezone.now", return_value=self.time_at(7)):
            response = self.client.get(
                self.calendar_url(self.club), {"date": "2026-07-06"}
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {item["id"] for item in response.data["items"]}
        self.assertIn(self.hold.id, ids)

    def test_calendar_keeps_club_player_version_after_roster_change(self):
        from apps.players.models import ClubPlayer

        self.client.force_authenticate(user=self.platform_admin)
        v1 = ClubPlayer.objects.create(
            club=self.club,
            player_profile=self.confirmed.club_player.player_profile,
            display_name="Ahmed Ali",
            player_number=7,
        )
        self.confirmed.club_player = v1
        self.confirmed.save(update_fields=["club_player"])
        ClubPlayer.objects.create(
            club=self.club,
            player_profile=self.confirmed.club_player.player_profile,
            display_name="Ahmed Salah",
            player_number=10,
        )
        response = self.client.get(self.calendar_url(self.club), {"date": "2026-07-06"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item = next(
            (row for row in response.data["items"] if row["id"] == self.confirmed.id)
        )
        self.assertEqual(item["title"], "Ahmed Ali")
        self.assertEqual(item["customer_name"], "Ahmed Ali")
        self.assertEqual(item["customer_phone"], "+201000000102")
        self.assertNotEqual(item["customer_name"], "Ahmed Salah")


class DashboardOverviewTests(DashboardDataMixin, DashboardAPITestCase):

    def test_anonymous_rejected(self):
        response = self.client.get(self.overview_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_overview_metrics_and_cross_club_scoping(self):
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.overview_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["booking_counts_by_status"]["HOLD"], 1)
        self.assertEqual(response.data["booking_counts_by_status"]["CONFIRMED"], 2)
        self.assertEqual(response.data["total_bookings"], 7)
        self.assertEqual(response.data["total_booking_value"], "2100.00")
        self.assertEqual(response.data["total_paid_amount"], "480.00")
        self.assertEqual(response.data["total_remaining_amount"], "1620.00")
        self.assertEqual(response.data["transaction_total"], "480.00")
        self.assertEqual(response.data["transaction_count"], 3)
        self.assertEqual(response.data["unsettled_transaction_count"], 1)
        self.assertEqual(response.data["unsettled_transaction_total_amount"], "80.00")
        self.assertEqual(response.data["staff_with_unsettled_transactions_count"], 1)
        self.assertEqual(response.data["settled_amount"], "400.00")
        self.assertEqual(response.data["settled_settlement_amount"], "400.00")
        self.assertEqual(response.data["court_count"], 2)
        self.assertEqual(response.data["active_court_count"], 2)
        self.assertNotIn("unsettled_transaction_amount", response.data)
        self.assertNotIn("pending_settlement_count", response.data)
        self.assertNotIn("pending_settlement_amount", response.data)

    def test_court_filter_works(self):
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.overview_url(self.club),
            {**self.range_params(), "court": self.court.id},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["court"], self.court.id)
        self.assertEqual(response.data["transaction_total"], "400.00")
        self.assertEqual(response.data["unsettled_transaction_count"], 0)
        self.assertEqual(response.data["staff_with_unsettled_transactions_count"], 0)
        self.assertEqual(response.data["court_count"], 1)


class DashboardSummaryTests(DashboardDataMixin, DashboardAPITestCase):

    def test_anonymous_rejected(self):
        response = self.client.get(self.summary_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_staff_gets_assigned_court_operational_summary_only(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.summary_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["scope"]["role"], "STAFF")
        self.assertEqual(response.data["scope"]["court_ids"], [self.court.id])
        self.assertEqual(response.data["context"]["court"], self.court.id)
        self.assertEqual(response.data["context"]["court_name"], self.court.name)
        self.assertFalse(response.data["scope"]["financial_visible"])
        self.assertEqual(response.data["summary"]["total_bookings"], 6)
        self.assertEqual(response.data["summary"]["confirmed_bookings"], 1)
        self.assertIsNone(response.data["summary"]["total_booking_value"])
        self.assertIsNone(response.data["summary"]["transaction_total"])
        self.assertIsNone(
            response.data["summary"]["staff_with_unsettled_transactions_count"]
        )
        self.assertEqual(len(response.data["courts"]), 1)
        self.assertEqual(response.data["courts"][0]["court"], self.court.id)
        self.assertIsNone(response.data["courts"][0]["total_paid_amount"])

    def test_other_club_and_no_membership_users_are_rejected(self):
        no_membership_user = self.create_user()
        for user in (self.other_staff, no_membership_user):
            self.client.force_authenticate(user=user)
            response = self.client.get(self.summary_url(self.club), self.range_params())
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_date_query_filters_one_day_and_default_uses_today(self):
        self.client.force_authenticate(user=self.platform_admin)
        date_response = self.client.get(
            self.summary_url(self.club), {"date": "2026-07-06"}
        )
        default_response = self.client.get(self.summary_url(self.club))
        self.assertEqual(date_response.status_code, status.HTTP_200_OK)
        self.assertEqual(date_response.data["summary"]["total_bookings"], 7)
        self.assertEqual(default_response.status_code, status.HTTP_200_OK)
        self.assertIn("date_from", default_response.data["period"])
        self.assertIn("date_to", default_response.data["period"])

    def test_booking_metrics_use_booking_date_and_transactions_use_created_date(self):
        booking_occurs_later = self.create_booking(
            self.court,
            customer_name="Future Booking Paid Today",
            customer_phone="+201000000201",
            start_time=timezone.datetime(
                2026, 8, 20, 20, 0, tzinfo=timezone.get_current_timezone()
            ),
            end_time=timezone.datetime(
                2026, 8, 20, 21, 0, tzinfo=timezone.get_current_timezone()
            ),
            status=Booking.Status.CONFIRMED,
        )
        booking_occurs_in_range = self.create_booking(
            self.court,
            customer_name="Today Booking Paid Yesterday",
            customer_phone="+201000000202",
            start_time=timezone.datetime(
                2026, 8, 17, 20, 0, tzinfo=timezone.get_current_timezone()
            ),
            end_time=timezone.datetime(
                2026, 8, 17, 21, 0, tzinfo=timezone.get_current_timezone()
            ),
            status=Booking.Status.CONFIRMED,
        )
        self.create_transaction(
            booking_occurs_later,
            amount=Decimal("300.00"),
            created_by=self.staff.profile,
            created=timezone.datetime(
                2026, 8, 17, 14, 0, tzinfo=timezone.get_current_timezone()
            ),
        )
        self.create_transaction(
            booking_occurs_in_range,
            amount=Decimal("200.00"),
            created_by=self.staff.profile,
            created=timezone.datetime(
                2026, 8, 16, 14, 0, tzinfo=timezone.get_current_timezone()
            ),
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.summary_url(self.club),
            {"date_from": "2026-08-17", "date_to": "2026-08-17"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summary = response.data["summary"]
        self.assertEqual(summary["total_bookings"], 1)
        self.assertEqual(summary["confirmed_bookings"], 1)
        self.assertEqual(summary["total_booking_value"], "300.00")
        self.assertEqual(summary["total_paid_amount"], "200.00")
        self.assertEqual(summary["total_remaining_amount"], "100.00")
        self.assertEqual(summary["transaction_count"], 1)
        self.assertEqual(summary["booking_payment_total"], "300.00")
        self.assertEqual(summary["booking_refund_total"], "0.00")
        self.assertEqual(summary["transaction_total"], "300.00")

    def test_date_range_validation(self):
        self.client.force_authenticate(user=self.platform_admin)
        reversed_response = self.client.get(
            self.summary_url(self.club),
            {
                "date_from": self.time_at(12).isoformat(),
                "date_to": self.time_at(10).isoformat(),
            },
        )
        mixed_response = self.client.get(
            self.summary_url(self.club),
            {
                "date": "2026-07-06",
                "date_from": self.time_at(0).isoformat(),
                "date_to": self.time_at(23).isoformat(),
            },
        )
        partial_response = self.client.get(
            self.summary_url(self.club), {"date_from": self.time_at(0).isoformat()}
        )
        self.assertEqual(reversed_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_field_error(reversed_response, "date_to")
        self.assertEqual(mixed_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(partial_response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cross_club_court_filter_rejected(self):
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.summary_url(self.club),
            {**self.range_params(), "court": self.cross_club_court.id},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_summary_booking_transaction_and_settlement_totals(self):
        other_club_settlement = self.create_settlement(
            self.other_club,
            court=self.cross_club_court,
            total_amount=Decimal("999.00"),
            created=self.time_at(14),
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.summary_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summary = response.data["summary"]
        self.assertEqual(summary["total_bookings"], 7)
        self.assertEqual(summary["hold_bookings"], 1)
        self.assertEqual(summary["confirmed_bookings"], 2)
        self.assertEqual(summary["completed_bookings"], 1)
        self.assertEqual(summary["cancelled_bookings"], 1)
        self.assertEqual(summary["no_show_bookings"], 1)
        self.assertEqual(summary["expired_bookings"], 1)
        self.assertEqual(summary["total_booking_value"], "2100.00")
        self.assertEqual(summary["total_paid_amount"], "480.00")
        self.assertEqual(summary["total_remaining_amount"], "1620.00")
        self.assertEqual(summary["transaction_count"], 3)
        self.assertEqual(summary["booking_payment_total"], "480.00")
        self.assertEqual(summary["booking_refund_total"], "0.00")
        self.assertEqual(summary["transaction_total"], "480.00")
        self.assertEqual(summary["unsettled_transaction_count"], 1)
        self.assertEqual(summary["unsettled_transaction_total_amount"], "80.00")
        self.assertEqual(summary["staff_with_unsettled_transactions_count"], 1)
        self.assertEqual(summary["settled_transaction_count"], 2)
        self.assertEqual(summary["settled_transaction_amount"], "400.00")
        self.assertEqual(summary["settled_settlement_count"], 1)
        self.assertEqual(summary["settled_settlement_amount"], "400.00")
        self.assertNotIn("unsettled_transaction_amount", summary)
        self.assertNotIn("pending_settlement_count", summary)
        self.assertNotIn("pending_settlement_amount", summary)
        self.assertNotEqual(
            summary["settled_settlement_amount"], other_club_settlement.total_amount
        )
        courts = {item["court"]: item for item in response.data["courts"]}
        self.assertEqual(courts[self.court.id]["total_bookings"], 6)
        self.assertEqual(courts[self.court.id]["transaction_total"], "400.00")
        self.assertEqual(courts[self.court.id]["unsettled_transaction_count"], 0)
        self.assertEqual(
            courts[self.court.id]["unsettled_transaction_total_amount"], "0.00"
        )
        self.assertEqual(courts[self.other_court.id]["total_bookings"], 1)
        self.assertEqual(courts[self.other_court.id]["transaction_total"], "80.00")
        self.assertEqual(courts[self.other_court.id]["unsettled_transaction_count"], 1)
        self.assertEqual(
            courts[self.other_court.id]["unsettled_transaction_total_amount"], "80.00"
        )
        court_total = sum((item["total_bookings"] for item in response.data["courts"]))
        self.assertEqual(summary["total_bookings"], court_total)

    def test_summary_returns_home_page_unsettled_sections(self):
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.summary_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["context"]["club_id"], self.club.id)
        self.assertEqual(
            response.data["payment_method_totals"][Transaction.PaymentMethod.CASH],
            {"amount": "400.00", "refund": "0.00", "count": 2},
        )
        self.assertEqual(
            response.data["payment_method_totals"][
                Transaction.PaymentMethod.DIGITAL_WALLET
            ],
            {"amount": "80.00", "refund": "0.00", "count": 1},
        )
        self.assertEqual(
            response.data["payment_method_totals"][Transaction.PaymentMethod.OTHER],
            {"amount": "0.00", "refund": "0.00", "count": 0},
        )
        self.assertEqual(len(response.data["staff_unsettled_money"]), 1)
        staff_money = response.data["staff_unsettled_money"][0]
        self.assertEqual(staff_money["collected_by"], self.staff.profile.id)
        self.assertIsNone(staff_money["court"])
        self.assertEqual(staff_money["court_name"], "")
        self.assertEqual(staff_money["total_unsettled_amount"], "80.00")
        self.assertEqual(staff_money["unsettled_transaction_count"], 1)
        self.assertEqual(
            staff_money["totals_by_payment_method"][
                Transaction.PaymentMethod.DIGITAL_WALLET
            ],
            "80.00",
        )

    def test_payment_method_totals_include_net_amount_refund_and_count(self):
        selected_at = timezone.datetime(
            2026, 8, 17, 14, 0, tzinfo=timezone.get_current_timezone()
        )
        self.create_transaction(
            self.confirmed,
            amount=Decimal("500.00"),
            created_by=self.staff.profile,
            created=selected_at,
        )
        self.create_transaction(
            self.confirmed,
            amount=Decimal("300.00"),
            created_by=self.staff.profile,
            created=selected_at + timedelta(minutes=5),
        )
        self.create_transaction(
            self.confirmed,
            transaction_type=Transaction.Type.REFUND,
            amount=Decimal("-200.00"),
            created_by=self.staff.profile,
            created=selected_at + timedelta(minutes=10),
        )
        self.create_transaction(
            self.confirmed,
            transaction_type=Transaction.Type.REFUND,
            amount=Decimal("-100.00"),
            created_by=self.staff.profile,
            created=selected_at - timedelta(days=1),
        )
        self.create_transaction(
            self.confirmed,
            amount=Decimal("700.00"),
            created_by=self.staff.profile,
            created=selected_at + timedelta(minutes=15),
            is_cancelled=True,
            cancelled_by=self.platform_admin.profile,
            cancelled_at=selected_at + timedelta(minutes=16),
            cancellation_reason="Excluded from dashboard totals",
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.summary_url(self.club),
            {"date_from": "2026-08-17", "date_to": "2026-08-17"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        cash_totals = response.data["payment_method_totals"][
            Transaction.PaymentMethod.CASH
        ]
        self.assertEqual(
            cash_totals, {"amount": "600.00", "refund": "200.00", "count": 3}
        )
        self.assertEqual(response.data["summary"]["transaction_count"], 3)
        self.assertEqual(response.data["summary"]["booking_payment_total"], "800.00")
        self.assertEqual(response.data["summary"]["booking_refund_total"], "200.00")
        self.assertEqual(response.data["summary"]["transaction_total"], "600.00")

    def test_summary_filters_transaction_metrics_without_filtering_booking_counts(self):
        self.create_transaction(
            self.confirmed,
            amount=Decimal("20.00"),
            payment_method=Transaction.PaymentMethod.CASH,
            created_by=self.staff.profile,
            created=self.time_at(13) - timedelta(days=2),
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.summary_url(self.club),
            {
                **self.range_params(),
                "collected_by": self.staff.profile.id,
                "payment_method": Transaction.PaymentMethod.DIGITAL_WALLET,
                "settlement_status": "unsettled",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summary = response.data["summary"]
        self.assertEqual(summary["total_bookings"], 7)
        self.assertEqual(summary["transaction_count"], 1)
        self.assertEqual(summary["transaction_total"], "80.00")
        self.assertEqual(summary["unsettled_transaction_count"], 2)
        self.assertEqual(summary["unsettled_transaction_total_amount"], "100.00")
        self.assertEqual(summary["staff_with_unsettled_transactions_count"], 1)
        self.assertEqual(
            response.data["context"]["collected_by"], self.staff.profile.id
        )
        self.assertEqual(
            response.data["context"]["payment_method"],
            Transaction.PaymentMethod.DIGITAL_WALLET,
        )
        self.assertEqual(response.data["context"]["settlement_status"], "unsettled")

    def test_summary_current_custody_is_all_time_while_activity_uses_period(self):
        old_unsettled = self.create_transaction(
            self.confirmed,
            amount=Decimal("20.00"),
            created_by=self.owner.profile,
            created=self.time_at(13) - timedelta(days=2),
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.summary_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summary = response.data["summary"]
        self.assertEqual(summary["transaction_count"], 3)
        self.assertEqual(summary["transaction_total"], "480.00")
        self.assertEqual(summary["unsettled_transaction_count"], 2)
        self.assertEqual(summary["unsettled_transaction_total_amount"], "100.00")
        self.assertEqual(summary["staff_with_unsettled_transactions_count"], 2)
        self.assertIn(
            old_unsettled.created_by_id,
            {item["collected_by"] for item in response.data["staff_unsettled_money"]},
        )

    def test_collector_filter_and_response_use_profile_id(self):
        for index in range(Profile.objects.count() + 1):
            self.create_user()
        collector_user = self.create_user()
        collector = StaffProfile.objects.create(
            user=collector_user,
            role=Profile.Role.STAFF,
            club=self.club,
        )
        self.assertNotEqual(collector.id, collector_user.id)
        self.create_transaction(
            self.confirmed,
            amount=Decimal("25.00"),
            created_by=collector,
        )
        self.client.force_authenticate(user=self.platform_admin)

        response = self.client.get(
            self.summary_url(self.club),
            {**self.range_params(), "collected_by": collector.id},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["context"]["collected_by"], collector.id)
        self.assertEqual(
            [row["collected_by"] for row in response.data["staff_unsettled_money"]],
            [collector.id],
        )

        account_only_user = self.create_user()
        while Profile.objects.filter(pk=account_only_user.id).exists():
            account_only_user = self.create_user(
                f"dashboard-account-only-{User.objects.count()}"
            )
        user_id_response = self.client.get(
            self.summary_url(self.club),
            {**self.range_params(), "collected_by": account_only_user.id},
        )
        self.assertEqual(user_id_response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_locked_mohamed_dataset_separates_period_activity_from_current_custody(
        self,
    ):
        mohamed = self.create_user()
        mohamed_profile = grant_staff_court(mohamed, self.court)
        booking = self.create_booking(
            self.court,
            customer_name="Mohamed custody dataset",
            customer_phone="+201000000333",
            status=Booking.Status.CONFIRMED,
        )
        self.create_transaction(
            booking,
            amount=Decimal("500.00"),
            created_by=mohamed_profile,
            created=self.time_at(12) - timedelta(days=10),
        )
        self.create_transaction(
            booking,
            amount=Decimal("900.00"),
            created_by=mohamed_profile,
            created=self.time_at(12),
        )
        self.create_transaction(
            booking,
            transaction_type=Transaction.Type.REFUND,
            amount=Decimal("-150.00"),
            created_by=mohamed_profile,
            created=self.time_at(12, 5),
        )
        self.create_transaction(
            booking,
            amount=Decimal("300.00"),
            created_by=mohamed_profile,
            created=self.time_at(12, 10),
            is_cancelled=True,
            cancelled_by=self.platform_admin.profile,
            cancelled_at=self.time_at(12, 11),
            cancellation_reason="Excluded correction",
        )
        settled_payment = self.create_transaction(
            booking,
            amount=Decimal("400.00"),
            created_by=mohamed_profile,
            created=self.time_at(12, 15),
        )
        settlement = self.create_settlement(
            self.club,
            court=self.court,
            total_amount=settled_payment.amount,
            settled_by=self.platform_admin.profile,
            created=self.time_at(13, 30),
        )
        SettlementTransaction.objects.create(
            settlement=settlement,
            transaction=settled_payment,
            amount=settled_payment.amount,
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.summary_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summary = response.data["summary"]
        self.assertEqual(summary["transaction_count"], 6)
        self.assertEqual(summary["transaction_total"], "1630.00")
        self.assertEqual(summary["unsettled_transaction_count"], 4)
        self.assertEqual(summary["unsettled_transaction_total_amount"], "1330.00")
        mohamed_row = next(
            (
                item
                for item in response.data["staff_unsettled_money"]
                if item["collected_by"] == mohamed.profile.id
            )
        )
        self.assertEqual(mohamed_row["unsettled_transaction_count"], 3)
        self.assertEqual(mohamed_row["total_unsettled_amount"], "1250.00")

    def test_summary_needs_action_breakdown_excludes_completed_remaining_amount(self):
        completed_with_remaining = self.create_booking(
            self.court,
            customer_name="Completed Remaining",
            customer_phone="+201000000109",
            start_time=self.time_at(16),
            end_time=self.time_at(17),
            status=Booking.Status.COMPLETED,
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.summary_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summary = response.data["summary"]
        breakdown = response.data["needs_action_breakdown"]
        self.assertEqual(summary["needs_action_count"], 4)
        self.assertEqual(breakdown["hold_waiting_payment_count"], 1)
        self.assertEqual(breakdown["overdue_confirmed_count"], 2)
        self.assertEqual(breakdown["remaining_after_slot_end_count"], 2)
        self.assertEqual(breakdown["expiring_hold_count"], 0)
        self.assertNotEqual(completed_with_remaining.status, Booking.Status.CONFIRMED)

    def test_summary_needs_action_excludes_expired_outside_selected_period(self):
        historical_expired = self.create_booking(
            self.court,
            customer_name="Old Expired",
            customer_phone="+201000000119",
            start_time=self.time_at(8) - timedelta(days=2),
            end_time=self.time_at(9) - timedelta(days=2),
            status=Booking.Status.EXPIRED,
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.summary_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["summary"]["needs_action_count"], 4)
        self.assertNotEqual(
            historical_expired.start_time.date(), self.time_at(8).date()
        )

    def test_summary_unsettled_metrics_count_distinct_users_in_scope(self):
        owner_unsettled = self.create_transaction(
            self.confirmed,
            amount=Decimal("200.00"),
            created_by=self.owner.profile,
            created=self.time_at(13, 40),
        )
        self.create_transaction(
            self.other_court_booking,
            amount=Decimal("20.00"),
            created_by=self.staff.profile,
            created=self.time_at(13, 45),
        )
        settled_only_user = self.create_user()
        settled_only_profile = grant_staff_court(settled_only_user, self.court)
        settled_only_transaction = self.create_transaction(
            self.confirmed,
            amount=Decimal("400.00"),
            created_by=settled_only_profile,
            created=self.time_at(13, 50),
        )
        settled_only_settlement = self.create_settlement(
            self.club,
            court=self.court,
            total_amount=settled_only_transaction.amount,
            settled_by=self.platform_admin.profile,
            created=self.time_at(14, 20),
        )
        SettlementTransaction.objects.create(
            settlement=settled_only_settlement,
            transaction=settled_only_transaction,
            amount=settled_only_transaction.amount,
        )
        cancelled_only_user = self.create_user()
        cancelled_only_profile = grant_staff_court(cancelled_only_user, self.court)
        self.create_transaction(
            self.confirmed,
            amount=Decimal("70.00"),
            created_by=cancelled_only_profile,
            created=self.time_at(13, 55),
            is_cancelled=True,
            cancelled_by=self.platform_admin.profile,
            cancelled_at=timezone.now(),
            cancellation_reason="Cancelled-only collector",
        )
        self.create_transaction(
            self.cross_club_booking,
            amount=Decimal("999.00"),
            created_by=self.other_staff.profile,
            created=self.time_at(13, 58),
        )
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.summary_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summary = response.data["summary"]
        self.assertEqual(summary["unsettled_transaction_count"], 3)
        self.assertEqual(summary["unsettled_transaction_total_amount"], "300.00")
        self.assertEqual(summary["staff_with_unsettled_transactions_count"], 2)
        court_response = self.client.get(
            self.summary_url(self.club), {**self.range_params(), "court": self.court.id}
        )
        self.assertEqual(court_response.status_code, status.HTTP_200_OK)
        court_summary = court_response.data["summary"]
        self.assertEqual(court_summary["unsettled_transaction_count"], 1)
        self.assertEqual(
            court_summary["unsettled_transaction_total_amount"],
            f"{owner_unsettled.amount:.2f}",
        )
        self.assertEqual(court_summary["staff_with_unsettled_transactions_count"], 1)


class RevenueTests(DashboardDataMixin, DashboardAPITestCase):

    def test_staff_rejected(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.revenue_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_group_by_day_week_and_month(self):
        self.client.force_authenticate(user=self.platform_admin)
        for group_by in ("day", "week", "month"):
            response = self.client.get(
                self.revenue_url(self.club),
                {**self.range_params(), "group_by": group_by},
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.data["group_by"], group_by)
            self.assertEqual(response.data["results"][0]["transaction_total"], "480.00")
            self.assertEqual(response.data["results"][0]["settled_amount"], "400.00")
            self.assertEqual(response.data["results"][0]["unsettled_amount"], "80.00")

    def test_court_and_payment_method_filters_work(self):
        self.client.force_authenticate(user=self.platform_admin)
        court_response = self.client.get(
            self.revenue_url(self.club), {**self.range_params(), "court": self.court.id}
        )
        method_response = self.client.get(
            self.revenue_url(self.club),
            {
                **self.range_params(),
                "payment_method": Transaction.PaymentMethod.DIGITAL_WALLET,
            },
        )
        self.assertEqual(court_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            court_response.data["results"][0]["transaction_total"], "400.00"
        )
        self.assertEqual(method_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            method_response.data["results"][0]["transaction_total"], "80.00"
        )


class CourtUtilizationTests(DashboardDataMixin, DashboardAPITestCase):

    def test_staff_rejected(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.utilization_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_utilization_metrics(self):
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.utilization_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = {item["court"]: item for item in response.data["results"]}
        self.assertEqual(set(results), {self.court.id, self.other_court.id})
        self.assertEqual(results[self.court.id]["booking_count"], 2)
        self.assertEqual(results[self.court.id]["booked_minutes"], 120)
        self.assertEqual(results[self.court.id]["available_minutes"], 240)
        self.assertEqual(results[self.court.id]["utilization_percentage"], "50.00")
        self.assertEqual(results[self.court.id]["transaction_total"], "400.00")
        self.assertEqual(results[self.other_court.id]["booked_minutes"], 60)
        self.assertEqual(
            results[self.other_court.id]["utilization_percentage"], "25.00"
        )
        self.assertEqual(self.hold.status, Booking.Status.HOLD)

    def test_active_hold_counts_in_utilization_before_deadline(self):
        self.client.force_authenticate(user=self.platform_admin)
        with patch("django.utils.timezone.now", return_value=self.time_at(7)):
            response = self.client.get(
                self.utilization_url(self.club), self.range_params()
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = {item["court"]: item for item in response.data["results"]}
        self.assertEqual(results[self.court.id]["booking_count"], 3)
        self.assertEqual(results[self.court.id]["booked_minutes"], 180)
        self.assertEqual(results[self.court.id]["utilization_percentage"], "75.00")
        self.hold.refresh_from_db()
        self.assertEqual(self.hold.status, Booking.Status.HOLD)

    def test_zero_working_hours_avoids_division_by_zero(self):
        court = self.create_court(self.club, "No Hours Court")
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(self.utilization_url(self.club), self.range_params())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result = next(
            (item for item in response.data["results"] if item["court"] == court.id)
        )
        self.assertEqual(result["available_minutes"], 0)
        self.assertEqual(result["utilization_percentage"], "0.00")


class DashboardSchemaRegressionTests(DashboardDataMixin, DashboardAPITestCase):

    def test_schema_and_docs_include_sprint_8_endpoints(self):
        schema_response = self.client.get(reverse("schema"))
        docs_response = self.client.get(reverse("swagger-ui"))
        schema = schema_response.content.decode()
        schema_doc = yaml.safe_load(schema)
        self.assertEqual(schema_response.status_code, status.HTTP_200_OK)
        self.assertEqual(docs_response.status_code, status.HTTP_200_OK)
        self.assertIn("/api/v1/clubs/{club_slug}/calendar/", schema)
        self.assertIn("/api/v1/clubs/{club_slug}/dashboard/overview/", schema)
        self.assertIn("/api/v1/clubs/{club_slug}/dashboard/summary/", schema)
        self.assertIn("/api/v1/clubs/{club_slug}/dashboard/revenue/", schema)
        self.assertIn("/api/v1/clubs/{club_slug}/dashboard/court-utilization/", schema)
        self.assertIn(
            "/api/v1/clubs/{club_slug}/courts/{court_id}/availability/", schema
        )
        self.assertIn(
            "/api/v1/public/clubs/{club_slug}/courts/{court_id}/availability/", schema
        )
        self.assertIn("PublicAvailabilityResponse", schema_doc["components"]["schemas"])
        summary_fields = schema_doc["components"]["schemas"]["DashboardSummaryMetrics"][
            "properties"
        ]
        staff_fields = schema_doc["components"]["schemas"][
            "DashboardStaffUnsettledMoney"
        ]["properties"]
        self.assertIn(
            "All-time signed current custody",
            summary_fields["unsettled_transaction_total_amount"]["description"],
        )
        self.assertIn(
            "zero-net collectors",
            summary_fields["staff_with_unsettled_transactions_count"]["description"],
        )
        self.assertTrue(staff_fields["court"]["nullable"])
        self.assertIn(
            "All-time signed current custody",
            staff_fields["total_unsettled_amount"]["description"],
        )

    def test_seed_demo_data_supports_sprint_8_manual_testing(self):
        call_command("seed_demo_data", verbosity=0)
        call_command("seed_demo_data", verbosity=0)
        platform_admin = User.objects.get(email="platform_admin@example.com")
        booking = (
            Booking.objects.filter(
                club__slug="testing", status__in=Booking.BLOCKING_STATUSES
            )
            .select_related("club", "court")
            .first()
        )
        self.client.force_authenticate(user=platform_admin)
        response = self.client.get(
            self.availability_url(booking.club, booking.court),
            {"date": booking.start_time.date().isoformat()},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(
            any((not slot["is_available"] for slot in response.data["slots"]))
        )
        self.assertTrue(any((slot["is_available"] for slot in response.data["slots"])))
        self.assertTrue(
            Transaction.objects.filter(
                club__slug="testing", settlement_line__isnull=True
            ).exists()
        )
        self.assertTrue(AuditLog.objects.filter(club__slug="testing").exists())


class DashboardQueryScalingTests(DashboardDataMixin, DashboardAPITestCase):

    def test_summary_query_count_does_not_grow_with_extra_bookings(self):
        self.client.force_authenticate(user=self.platform_admin)
        params = self.range_params()
        with CaptureQueriesContext(connection) as first:
            first_response = self.client.get(self.summary_url(self.club), params)
        for hour in range(13, 21):
            self.create_booking(
                self.court,
                customer_phone=f"+2010000080{hour}",
                start_time=self.time_at(hour % 24),
                end_time=self.time_at(hour % 24 + 1 if hour % 24 < 23 else 23),
                status=Booking.Status.CONFIRMED,
            )
        with CaptureQueriesContext(connection) as second:
            second_response = self.client.get(self.summary_url(self.club), params)
        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(first), len(second))

    def test_current_custody_query_count_is_bounded_for_one_vs_thirty_collectors(self):
        self.client.force_authenticate(user=self.platform_admin)
        params = self.range_params()
        with CaptureQueriesContext(connection) as first:
            first_response = self.client.get(self.summary_url(self.club), params)
        for index in range(1, 30):
            collector = self.create_user()
            collector_profile = grant_staff_court(collector, self.court)
            booking = self.create_booking(
                self.court,
                customer_phone=f"+201000007{index:03d}",
                status=Booking.Status.CONFIRMED,
            )
            self.create_transaction(
                booking, amount=Decimal("10.00"), created_by=collector_profile
            )
        with CaptureQueriesContext(connection) as second:
            second_response = self.client.get(self.summary_url(self.club), params)
        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(first_response.data["staff_unsettled_money"]), 1)
        self.assertEqual(len(second_response.data["staff_unsettled_money"]), 30)
        self.assertEqual(len(first), len(second))


class DashboardMidnightWorkingHourTests(DashboardDataMixin, DashboardAPITestCase):

    def setUp(self):
        super().setUp()
        self.midnight_court = self.create_court(self.club, "Midnight Court")
        working_hour = CourtWorkingHour.objects.create(
            court=self.midnight_court, weekday=CourtWorkingHour.Weekday.MONDAY
        )
        CourtWorkingHourPricePeriod.objects.create(
            working_hour=working_hour,
            starts_at=time(18, 0),
            ends_at=time(0, 0),
            price=Decimal("300.00"),
        )

    @freeze_time("2026-07-01 08:00:00")
    def test_availability_generates_slots_ending_at_midnight(self):
        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.availability_url(self.club, self.midnight_court),
            {"date": "2026-07-06"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        slots = response.data["slots"]
        self.assertEqual(len(slots), 6)
        last_slot = slots[-1]
        self.assertEqual(last_slot["start_time"], self.time_at(23).isoformat())
        self.assertEqual(
            last_slot["end_time"], (self.time_at(23) + timedelta(hours=1)).isoformat()
        )
        self.assertTrue(last_slot["is_available"])
        public_response = self.client.get(
            self.public_availability_url(self.club, self.midnight_court),
            {"date": "2026-07-06"},
        )
        self.assertEqual(public_response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(public_response.data["slots"]), 6)
        self.assertEqual(public_response.data["slots"][-1]["availability"], "AVAILABLE")

    def test_utilization_counts_available_minutes_to_midnight(self):
        self.client.force_authenticate(user=self.platform_admin)
        self.create_booking(
            self.midnight_court,
            start_time=self.time_at(23),
            end_time=self.time_at(23) + timedelta(hours=1),
            status=Booking.Status.CONFIRMED,
        )
        response = self.client.get(
            self.utilization_url(self.club),
            {"date_from": "2026-07-06", "date_to": "2026-07-06"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result = next(
            (
                item
                for item in response.data["results"]
                if item["court"] == self.midnight_court.id
            )
        )
        self.assertEqual(result["available_minutes"], 360)
        self.assertEqual(result["booked_minutes"], 60)
        self.assertEqual(result["utilization_percentage"], "16.67")

    def test_availability_skips_gap_between_pricing_periods(self):
        gap_court = self.create_court(self.club, "Gap Court")
        working_hour = CourtWorkingHour.objects.create(
            court=gap_court, weekday=CourtWorkingHour.Weekday.MONDAY
        )
        CourtWorkingHourPricePeriod.objects.bulk_create(
            [
                CourtWorkingHourPricePeriod(
                    working_hour=working_hour,
                    starts_at=time(1),
                    ends_at=time(5),
                    price=Decimal("250.00"),
                ),
                CourtWorkingHourPricePeriod(
                    working_hour=working_hour,
                    starts_at=time(12),
                    ends_at=time(18),
                    price=Decimal("150.00"),
                ),
            ]
        )
        expected_starts = [
            self.time_at(hour).isoformat() for hour in (1, 2, 3, 4, *range(12, 18))
        ]

        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.availability_url(self.club, gap_court), {"date": "2026-07-06"}
        )
        public_response = self.client.get(
            self.public_availability_url(self.club, gap_court), {"date": "2026-07-06"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["is_closed"])
        self.assertEqual(
            [slot["start_time"] for slot in response.data["slots"]], expected_starts
        )
        self.assertTrue(all(slot["is_available"] for slot in response.data["slots"]))
        self.assertEqual(public_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [slot["start_time"] for slot in public_response.data["slots"]],
            expected_starts,
        )

    def test_availability_uses_contiguous_cross_midnight_pricing_periods(self):
        overnight_court = self.create_court(self.club, "Overnight Court")
        working_hour = CourtWorkingHour.objects.create(
            court=overnight_court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        CourtWorkingHourPricePeriod.objects.bulk_create(
            [
                CourtWorkingHourPricePeriod(
                    working_hour=working_hour,
                    starts_at=time(23),
                    ends_at=time(1),
                    price=Decimal("200.00"),
                ),
                CourtWorkingHourPricePeriod(
                    working_hour=working_hour,
                    starts_at=time(1),
                    ends_at=time(5),
                    price=Decimal("300.00"),
                ),
            ]
        )

        self.client.force_authenticate(user=self.platform_admin)
        response = self.client.get(
            self.availability_url(self.club, overnight_court),
            {"date": "2026-07-06"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [slot["start_time"] for slot in response.data["slots"]],
            [
                (self.time_at(23) + timedelta(hours=index)).isoformat()
                for index in range(6)
            ],
        )
        self.assertEqual(
            len({slot["start_time"] for slot in response.data["slots"]}), 6
        )
