from datetime import date, time
from decimal import Decimal

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.clubs.models import Club
from apps.courts.models import Court, CourtWorkingHour, CourtWorkingHourPricePeriod
from apps.profiles.models import AdminProfile, Profile
from tests.profile_factories import grant_owner_club, grant_staff_court


class CourtAPITestCase(APITestCase):
    password = "test-pass-123"

    def create_user(self, phone_number=None, **extra_fields) -> User:
        extra_fields.setdefault("password", getattr(self, "password", "test-pass-123"))
        from tests.profile_factories import create_user as factory_create_user

        return factory_create_user(phone_number=phone_number, **extra_fields)

    def create_platform_admin(self, **extra_fields) -> User:
        user = self.create_user(**extra_fields)
        AdminProfile.objects.create(user=user, role=Profile.Role.ADMIN)
        return user

    def create_club(self, name: str, slug: str | None = None, **extra_fields) -> Club:
        data = {
            "name": name,
            "governorate": "ASSIUT",
            "city": "ASSIUT_MARKAZ",
        }
        if slug is not None:
            data["slug"] = slug
        data.update(extra_fields)
        return Club.objects.create(**data)

    def create_court(self, club: Club, name: str, **extra_fields) -> Court:
        data = {
            "club": club,
            "name": name,
            "default_price": "250.00",
        }
        data.update(extra_fields)
        return Court.objects.create(**data)

    def create_price_period(self, working_hour, starts_at, ends_at, price="250.00"):
        return CourtWorkingHourPricePeriod.objects.create(
            working_hour=working_hour,
            starts_at=starts_at,
            ends_at=ends_at,
            price=price,
        )

    def court_list_url(self, club):
        return reverse("club-court-list", kwargs={"club_slug": club.slug})

    def court_detail_url(self, club, court):
        return reverse(
            "club-court-detail",
            kwargs={"club_slug": club.slug, "pk": court.pk},
        )

    def working_hour_list_url(self, club):
        return reverse(
            "club-court-working-hour-list",
            kwargs={"club_slug": club.slug},
        )

    def working_hour_detail_url(self, club, working_hour):
        return reverse(
            "club-court-working-hour-detail",
            kwargs={"club_slug": club.slug, "pk": working_hour.pk},
        )

    def nested_working_hour_url(self, club, court):
        return reverse(
            "club-court-nested-working-hour-list",
            kwargs={"club_slug": club.slug, "court_id": court.pk},
        )

    def list_ids(self, response):
        return {item["id"] for item in response.data["results"]}

    def field_error_code(self, response, field):
        return response.data["field_errors"][field][0]["code"]


class CourtAPITests(CourtAPITestCase):
    def setUp(self):
        self.platform_admin = self.create_platform_admin()
        self.owner = self.create_user()
        self.other_owner = self.create_user()
        self.staff = self.create_user()
        self.club = self.create_club("Court Club", slug="court-club")
        self.other_club = self.create_club("Other Court Club", slug="other-court-club")
        grant_owner_club(self.owner, self.club)
        grant_owner_club(self.other_owner, self.other_club)

    def authenticate_platform_admin(self):
        self.client.force_authenticate(user=self.platform_admin)

    def post_court(self, club, **extra_fields):
        data = {
            "name": "Court 1",
            "sport_type": Court.SportType.FOOTBALL,
        }
        data.update(extra_fields)
        return self.client.post(self.court_list_url(club), data, format="json")

    def test_club_scoped_courts_route_works(self):
        court = self.create_court(self.club, "Route Court")
        self.authenticate_platform_admin()

        response = self.client.get(self.court_list_url(self.club))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.list_ids(response), {court.id})

    def test_platform_admin_can_create_court(self):
        self.authenticate_platform_admin()

        response = self.post_court(self.club)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        court = Court.objects.get(name="Court 1")
        self.assertEqual(court.club, self.club)
        self.assertEqual(court.created_by_id, self.platform_admin.profile.pk)
        self.assertEqual(court.default_price, 0)
        self.assertFalse(response.data["pricing_configured"])
        self.assertIsNone(response.data["minimum_slot_price"])
        self.assertIsNone(response.data["maximum_slot_price"])

    def test_court_can_be_created_with_phone_number(self):
        self.authenticate_platform_admin()

        response = self.post_court(self.club, phone_number="+201011112222")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        court = Court.objects.get(name="Court 1")
        self.assertEqual(str(court.phone_number), "+201011112222")
        self.assertEqual(response.data["phone_number"], "+201011112222")

    def test_court_can_exist_without_phone_number(self):
        self.authenticate_platform_admin()

        response = self.post_court(self.club)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        court = Court.objects.get(name="Court 1")
        self.assertIsNone(court.phone_number)
        self.assertIsNone(response.data["phone_number"])

    def test_court_phone_number_uses_project_validation(self):
        self.authenticate_platform_admin()

        response = self.post_court(self.club, phone_number="invalid-phone-number")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("phone_number", response.data["field_errors"])

    def test_court_response_returns_pricing_summary(self):
        court = self.create_court(self.club, "Priced Court")
        working_hour = CourtWorkingHour.objects.create(
            court=court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        self.create_price_period(working_hour, "08:00", "10:00", "200.00")
        self.create_price_period(working_hour, "10:00", "12:00", "300.00")
        self.authenticate_platform_admin()

        response = self.client.get(self.court_detail_url(self.club, court))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("default_price", response.data)
        self.assertTrue(response.data["pricing_configured"])
        self.assertEqual(response.data["minimum_slot_price"], Decimal("200.00"))
        self.assertEqual(response.data["maximum_slot_price"], Decimal("300.00"))

    def test_owner_can_create_court_inside_owned_club(self):
        self.client.force_authenticate(user=self.owner)

        response = self.post_court(self.club, name="Owner Court")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_owner_cannot_create_court_inside_unrelated_club(self):
        self.client.force_authenticate(user=self.owner)

        response = self.post_court(self.other_club, name="Blocked Court")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_cannot_create_court(self):
        court = self.create_court(self.club, "Staff Assigned Court")
        grant_staff_court(self.staff, court)
        self.client.force_authenticate(user=self.staff)

        response = self.post_court(self.club, name="Staff Court")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_court_default_price_is_deprecated_for_create(self):
        self.authenticate_platform_admin()

        response = self.post_court(self.club, default_price="300.00")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_slot_duration_must_be_positive(self):
        self.authenticate_platform_admin()

        response = self.post_court(self.club, slot_duration_minutes=0)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_court_default_flags(self):
        court = self.create_court(self.club, "Default Court")

        self.assertEqual(court.internal_hold_expiry_hours, 12)
        self.assertFalse(court.requires_digital_payment_reference)

    def test_delete_court_is_not_allowed(self):
        court = self.create_court(self.club, "No Delete Court")
        self.authenticate_platform_admin()

        response = self.client.delete(self.court_detail_url(self.club, court))

        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_court_can_be_deactivated_with_patch(self):
        court = self.create_court(self.club, "Deactivate Court")
        self.authenticate_platform_admin()

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"is_active": False},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        court.refresh_from_db()
        self.assertFalse(court.is_active)

    def test_owner_can_list_courts_only_inside_selected_owned_club(self):
        owned_court = self.create_court(self.club, "Owned Court")
        other_court = self.create_court(self.other_club, "Other Court")
        self.client.force_authenticate(user=self.owner)

        owned_response = self.client.get(self.court_list_url(self.club))
        unrelated_response = self.client.get(self.court_list_url(self.other_club))

        self.assertEqual(owned_response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.list_ids(owned_response), {owned_court.id})
        self.assertEqual(unrelated_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertNotIn(other_court.id, self.list_ids(owned_response))

    def test_staff_can_see_assigned_court_only(self):
        assigned_court = self.create_court(self.club, "Staff Court")
        other_court = self.create_court(self.club, "Hidden Staff Court")
        grant_staff_court(self.staff, assigned_court)
        self.client.force_authenticate(user=self.staff)

        response = self.client.get(self.court_list_url(self.club))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.list_ids(response), {assigned_court.id})
        self.assertNotIn(other_court.id, self.list_ids(response))

    def test_default_price_is_deprecated_for_update(self):
        court = self.create_court(self.club, "Al Nasr Price Court")
        self.client.force_authenticate(user=self.owner)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"default_price": "400.00"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_owner_can_update_court_name(self):
        court = self.create_court(self.club, "Owner Name Court")
        self.client.force_authenticate(user=self.owner)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"name": "Owner Updated Court"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        court.refresh_from_db()
        self.assertEqual(court.name, "Owner Updated Court")

    def test_owner_can_update_court_phone_number(self):
        court = self.create_court(self.club, "Owner Phone Court")
        self.client.force_authenticate(user=self.owner)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"phone_number": "+201022223333"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        court.refresh_from_db()
        self.assertEqual(str(court.phone_number), "+201022223333")
        self.assertEqual(response.data["phone_number"], "+201022223333")

    def test_court_retrieve_and_list_expose_phone_number(self):
        court = self.create_court(
            self.club,
            "Phone Court",
            phone_number="+201033334444",
        )
        self.authenticate_platform_admin()

        detail_response = self.client.get(self.court_detail_url(self.club, court))
        list_response = self.client.get(self.court_list_url(self.club))

        self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_response.data["phone_number"], "+201033334444")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            list_response.data["results"][0]["phone_number"], "+201033334444"
        )

    def test_staff_cannot_update_courts(self):
        court = self.create_court(self.club, "Staff Price Court")
        grant_staff_court(self.staff, court)
        self.client.force_authenticate(user=self.staff)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"name": "Staff Blocked"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_cannot_update_court_phone_number(self):
        court = self.create_court(self.club, "Staff Phone Court")
        grant_staff_court(self.staff, court)
        self.client.force_authenticate(user=self.staff)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"phone_number": "+201044445555"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        court.refresh_from_db()
        self.assertIsNone(court.phone_number)

    def test_owner_can_switch_player_booking_on_and_off(self):
        court = self.create_court(self.club, "Player Booking Court")
        self.client.force_authenticate(user=self.owner)
        self.assertFalse(court.player_booking_enabled)

        on_response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"player_booking_enabled": True},
            format="json",
        )

        self.assertEqual(on_response.status_code, status.HTTP_200_OK)
        self.assertTrue(on_response.data["player_booking_enabled"])
        court.refresh_from_db()
        self.assertTrue(court.player_booking_enabled)

        off_response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"player_booking_enabled": False},
            format="json",
        )

        self.assertEqual(off_response.status_code, status.HTTP_200_OK)
        court.refresh_from_db()
        self.assertFalse(court.player_booking_enabled)

    def test_staff_cannot_switch_player_booking(self):
        court = self.create_court(self.club, "Staff Player Booking Court")
        grant_staff_court(self.staff, court)
        self.client.force_authenticate(user=self.staff)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"player_booking_enabled": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        court.refresh_from_db()
        self.assertFalse(court.player_booking_enabled)

    def test_court_retrieve_and_list_expose_player_booking_switch(self):
        court = self.create_court(
            self.club, "Switch Court", player_booking_enabled=True
        )
        grant_staff_court(self.staff, court)
        self.client.force_authenticate(user=self.staff)

        detail_response = self.client.get(self.court_detail_url(self.club, court))
        list_response = self.client.get(self.court_list_url(self.club))

        self.assertTrue(detail_response.data["player_booking_enabled"])
        self.assertTrue(list_response.data["results"][0]["player_booking_enabled"])

    def test_owner_can_update_players_count_and_it_is_exposed(self):
        court = self.create_court(self.club, "Players Court")
        self.client.force_authenticate(user=self.owner)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"players_count": 12},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["players_count"], 12)
        court.refresh_from_db()
        self.assertEqual(court.players_count, 12)
        list_response = self.client.get(self.court_list_url(self.club))
        self.assertEqual(list_response.data["results"][0]["players_count"], 12)

    def test_players_count_must_be_between_1_and_100(self):
        court = self.create_court(self.club, "Players Range Court")
        self.client.force_authenticate(user=self.owner)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"players_count": 0},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        court.refresh_from_db()
        self.assertEqual(court.players_count, 10)

    def test_owner_sets_grass_type_and_it_is_exposed(self):
        court = self.create_court(self.club, "Grass Court")
        self.client.force_authenticate(user=self.owner)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"surface_type": "NATURAL_GRASS"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["surface_type"], "NATURAL_GRASS")
        court.refresh_from_db()
        self.assertEqual(court.surface_type, "NATURAL_GRASS")
        list_response = self.client.get(self.court_list_url(self.club))
        self.assertEqual(
            list_response.data["results"][0]["surface_type"], "NATURAL_GRASS"
        )

        cleared = self.client.patch(
            self.court_detail_url(self.club, court),
            {"surface_type": ""},
            format="json",
        )
        self.assertEqual(cleared.status_code, status.HTTP_200_OK)
        self.assertEqual(cleared.data["surface_type"], "")

    def test_owner_writes_the_court_description(self):
        court = self.create_court(self.club, "Described Court")
        self.client.force_authenticate(user=self.owner)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"description": "ملعب مغطى وفيه إضاءة ليلية"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["description"], "ملعب مغطى وفيه إضاءة ليلية")
        self.assertNotIn("notes", response.data)
        court.refresh_from_db()
        self.assertEqual(court.description, "ملعب مغطى وفيه إضاءة ليلية")

        cleared = self.client.patch(
            self.court_detail_url(self.club, court),
            {"description": ""},
            format="json",
        )
        self.assertEqual(cleared.status_code, status.HTTP_200_OK)
        self.assertEqual(cleared.data["description"], "")

    def test_grass_type_rejects_unknown_values(self):
        court = self.create_court(self.club, "Bad Grass Court")
        self.client.force_authenticate(user=self.owner)

        response = self.client.patch(
            self.court_detail_url(self.club, court),
            {"surface_type": "CLAY"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        court.refresh_from_db()
        self.assertEqual(court.surface_type, "")

    def test_staff_can_retrieve_only_assigned_court(self):
        assigned_court = self.create_court(self.club, "Assigned Detail Court")
        other_court = self.create_court(self.club, "Other Detail Court")
        grant_staff_court(self.staff, assigned_court)
        self.client.force_authenticate(user=self.staff)

        assigned_response = self.client.get(
            self.court_detail_url(self.club, assigned_court)
        )
        unrelated_response = self.client.get(
            self.court_detail_url(self.club, other_court)
        )

        self.assertEqual(assigned_response.status_code, status.HTTP_200_OK)
        self.assertEqual(assigned_response.data["id"], assigned_court.id)
        self.assertEqual(unrelated_response.status_code, status.HTTP_404_NOT_FOUND)


class CourtWorkingHourAPITests(CourtAPITestCase):
    def setUp(self):
        self.owner = self.create_user()
        self.other_owner = self.create_user()
        self.staff = self.create_user()
        self.club = self.create_club("Hours Club", slug="hours-club")
        self.other_club = self.create_club("Other Hours Club", slug="other-hours-club")
        grant_owner_club(self.owner, self.club)
        grant_owner_club(self.other_owner, self.other_club)
        self.court = self.create_court(self.club, "Hours Court")
        self.other_court = self.create_court(self.other_club, "Other Hours Court")

    def post_hours(self, club, court, **extra_fields):
        data = {
            "court": court.id,
            "weekday": CourtWorkingHour.Weekday.MONDAY,
        }
        data.update(extra_fields)
        return self.client.post(
            self.working_hour_list_url(club),
            data,
            format="json",
        )

    def weekly_payload(self, *rows):
        return {"working_hours": list(rows)}

    def open_row(self, weekday=CourtWorkingHour.Weekday.MONDAY, **extra_fields):
        data = {
            "weekday": weekday,
            "pricing_periods": [
                {
                    "starts_at": "10:00:00",
                    "ends_at": "16:00:00",
                    "price": "200.00",
                },
                {
                    "starts_at": "16:00:00",
                    "ends_at": "22:00:00",
                    "price": "300.00",
                },
            ],
        }
        data.update(extra_fields)
        return data

    def closed_row(self, weekday=CourtWorkingHour.Weekday.TUESDAY, **extra_fields):
        data = {
            "weekday": weekday,
            "pricing_periods": [],
        }
        data.update(extra_fields)
        return data

    def test_individual_working_hour_create_uses_weekly_endpoint_error(self):
        self.client.force_authenticate(user=self.owner)

        response = self.post_hours(self.club, self.court)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "WORKING_HOURS_USE_WEEKLY_ENDPOINT")

    def test_individual_working_hour_patch_uses_weekly_endpoint_error(self):
        working_hour = CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        self.client.force_authenticate(user=self.owner)

        response = self.client.patch(
            self.working_hour_detail_url(self.club, working_hour),
            {"opens_at": "11:00:00"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "WORKING_HOURS_USE_WEEKLY_ENDPOINT")

    def test_owner_cannot_manage_unrelated_court_working_hours(self):
        self.client.force_authenticate(user=self.owner)

        response = self.post_hours(self.club, self.other_court)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_staff_can_list_but_not_manage_working_hours_for_assigned_court(self):
        grant_staff_court(self.staff, self.court)
        working_hour = CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.TUESDAY,
        )
        self.client.force_authenticate(user=self.staff)

        list_response = self.client.get(self.working_hour_list_url(self.club))
        create_response = self.post_hours(
            self.club,
            self.court,
            weekday=CourtWorkingHour.Weekday.WEDNESDAY,
        )

        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.list_ids(list_response), {working_hour.id})
        self.assertEqual(create_response.status_code, status.HTTP_403_FORBIDDEN)

    def test_nested_get_returns_selected_court_weekly_schedule(self):
        CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        CourtWorkingHour.objects.create(
            court=self.other_court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        self.client.force_authenticate(user=self.owner)

        response = self.client.get(self.nested_working_hour_url(self.club, self.court))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["court"], self.court.id)
        self.assertEqual(response.data["court_name"], self.court.name)
        self.assertEqual(len(response.data["working_hours"]), 7)
        monday = next(
            item
            for item in response.data["working_hours"]
            if item["weekday"] == CourtWorkingHour.Weekday.MONDAY
        )
        self.assertNotIn("opens_at", monday)
        self.assertNotIn("closes_at", monday)
        self.assertNotIn("is_closed", monday)
        self.assertEqual(monday["pricing_periods"], [])

    def test_nested_get_rejects_court_from_another_club(self):
        self.client.force_authenticate(user=self.owner)

        response = self.client.get(
            self.nested_working_hour_url(self.club, self.other_court)
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_staff_can_read_assigned_nested_working_hours_only(self):
        CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        grant_staff_court(self.staff, self.court)
        self.client.force_authenticate(user=self.staff)

        assigned_response = self.client.get(
            self.nested_working_hour_url(self.club, self.court)
        )
        other_response = self.client.get(
            self.nested_working_hour_url(self.club, self.other_court)
        )

        self.assertEqual(assigned_response.status_code, status.HTTP_200_OK)
        self.assertEqual(other_response.status_code, status.HTTP_404_NOT_FOUND)

    def test_nested_put_updates_full_weekly_schedule(self):
        CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        self.client.force_authenticate(user=self.owner)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(
                self.open_row(CourtWorkingHour.Weekday.MONDAY),
                self.closed_row(CourtWorkingHour.Weekday.TUESDAY),
            ),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(CourtWorkingHour.objects.filter(court=self.court).count(), 7)
        monday = CourtWorkingHour.objects.get(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        tuesday = CourtWorkingHour.objects.get(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.TUESDAY,
        )
        self.assertEqual(monday.pricing_periods.count(), 2)
        self.assertEqual(tuesday.pricing_periods.count(), 0)

    def test_nested_get_returns_nested_pricing_periods_and_configured_flag(self):
        working_hour = CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        self.create_price_period(working_hour, "10:00", "22:00", "250.00")
        self.client.force_authenticate(user=self.owner)

        response = self.client.get(self.nested_working_hour_url(self.club, self.court))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["pricing_configured"])
        monday = next(
            item
            for item in response.data["working_hours"]
            if item["weekday"] == CourtWorkingHour.Weekday.MONDAY
        )
        self.assertEqual(monday["pricing_periods"][0]["price"], "250.00")

    def test_nested_put_accepts_weekday_with_empty_pricing_as_closed(self):
        self.client.force_authenticate(user=self.owner)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row(pricing_periods=[])),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        monday = CourtWorkingHour.objects.get(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        self.assertEqual(monday.pricing_periods.count(), 0)

    def test_nested_put_rejects_removed_working_hour_fields(self):
        self.client.force_authenticate(user=self.owner)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(
                self.open_row(
                    opens_at="10:00:00",
                    closes_at="22:00:00",
                    is_closed=False,
                )
            ),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_nested_put_accepts_separated_pricing_periods_with_closed_gap(self):
        self.client.force_authenticate(user=self.owner)
        periods = [
            {"starts_at": "01:00:00", "ends_at": "05:00:00", "price": "250.00"},
            {"starts_at": "12:00:00", "ends_at": "18:00:00", "price": "150.00"},
        ]

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row(pricing_periods=periods)),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        monday = CourtWorkingHour.objects.get(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        self.assertEqual(
            list(
                monday.pricing_periods.order_by("starts_at").values_list(
                    "starts_at", "ends_at", "price"
                )
            ),
            [
                (time(1, 0), time(5, 0), Decimal("250.00")),
                (time(12, 0), time(18, 0), Decimal("150.00")),
            ],
        )
        returned_monday = next(
            row
            for row in response.data["working_hours"]
            if row["weekday"] == CourtWorkingHour.Weekday.MONDAY
        )
        self.assertEqual(
            [
                (row["starts_at"], row["ends_at"], row["price"])
                for row in returned_monday["pricing_periods"]
            ],
            [("01:00:00", "05:00:00", "250.00"), ("12:00:00", "18:00:00", "150.00")],
        )

    def test_nested_put_half_open_boundary_matrix(self):
        def periods(*bounds):
            return [
                {"starts_at": f"{start}:00", "ends_at": f"{end}:00", "price": "200.00"}
                for start, end in bounds
            ]

        allowed = (
            periods(("08:00", "12:00"), ("12:00", "15:00")),
            periods(("12:00", "15:00"), ("15:00", "19:00")),
            periods(("08:00", "12:00"), ("12:00", "15:00"), ("15:00", "19:00")),
            periods(("08:00", "12:00"), ("15:00", "19:00")),
            periods(("00:00", "01:00"), ("01:00", "05:00")),
            periods(("05:00", "09:00"), ("09:00", "12:00")),
            periods(("23:00", "01:00"), ("01:00", "05:00")),
        )
        overlapping = (
            periods(("08:00", "12:00"), ("11:00", "15:00")),
            periods(("08:00", "12:00"), ("08:00", "12:00")),
            periods(("08:00", "12:00"), ("10:00", "13:00")),
            periods(("10:00", "15:00"), ("14:00", "18:00")),
            periods(("23:00", "02:00"), ("01:00", "05:00")),
        )
        self.client.force_authenticate(user=self.owner)

        for pricing_periods in allowed:
            with self.subTest(allowed=pricing_periods):
                response = self.client.put(
                    self.nested_working_hour_url(self.club, self.court),
                    self.weekly_payload(self.open_row(pricing_periods=pricing_periods)),
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
        for pricing_periods in overlapping:
            with self.subTest(overlapping=pricing_periods):
                response = self.client.put(
                    self.nested_working_hour_url(self.club, self.court),
                    self.weekly_payload(self.open_row(pricing_periods=pricing_periods)),
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(
                    self.field_error_code(response, "pricing_periods"),
                    "WORKING_HOUR_PRICING_OVERLAP",
                )

    def test_nested_put_updates_non_contiguous_periods_independently(self):
        self.client.force_authenticate(user=self.owner)
        period_a = {"starts_at": "08:00:00", "ends_at": "12:00:00", "price": "300.00"}

        def put(*pricing_periods):
            return self.client.put(
                self.nested_working_hour_url(self.club, self.court),
                self.weekly_payload(
                    self.open_row(pricing_periods=list(pricing_periods))
                ),
                format="json",
            )

        def stored_periods():
            return list(
                CourtWorkingHourPricePeriod.objects.filter(
                    working_hour__court=self.court,
                    working_hour__weekday=CourtWorkingHour.Weekday.MONDAY,
                )
                .order_by("starts_at")
                .values_list("starts_at", "ends_at")
            )

        self.assertEqual(put(period_a).status_code, status.HTTP_200_OK)
        response = put(
            period_a,
            {"starts_at": "15:00:00", "ends_at": "19:00:00", "price": "500.00"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        expected = [(time(8, 0), time(12, 0)), (time(15, 0), time(19, 0))]
        self.assertEqual(stored_periods(), expected)

        overlap = put(
            period_a,
            {"starts_at": "11:00:00", "ends_at": "19:00:00", "price": "500.00"},
        )

        self.assertEqual(overlap.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.field_error_code(overlap, "pricing_periods"),
            "WORKING_HOUR_PRICING_OVERLAP",
        )
        self.assertEqual(stored_periods(), expected)

    def test_nested_put_updates_keep_back_to_back_periods_and_reject_overlap(self):
        self.client.force_authenticate(user=self.owner)

        def put(prices, second_start="12:00:00"):
            return self.client.put(
                self.nested_working_hour_url(self.club, self.court),
                self.weekly_payload(
                    self.open_row(
                        pricing_periods=[
                            {
                                "starts_at": "08:00:00",
                                "ends_at": "12:00:00",
                                "price": prices[0],
                            },
                            {
                                "starts_at": second_start,
                                "ends_at": "15:00:00",
                                "price": prices[1],
                            },
                            {
                                "starts_at": "15:00:00",
                                "ends_at": "19:00:00",
                                "price": prices[2],
                            },
                        ]
                    )
                ),
                format="json",
            )

        def stored_periods():
            return list(
                CourtWorkingHourPricePeriod.objects.filter(
                    working_hour__court=self.court,
                    working_hour__weekday=CourtWorkingHour.Weekday.MONDAY,
                )
                .order_by("starts_at")
                .values_list("starts_at", "ends_at", "price")
            )

        self.assertEqual(put(("300.00", "400.00", "500.00")).status_code, 200)
        self.assertEqual(put(("310.00", "410.00", "510.00")).status_code, 200)
        expected = [
            (time(8, 0), time(12, 0), Decimal("310.00")),
            (time(12, 0), time(15, 0), Decimal("410.00")),
            (time(15, 0), time(19, 0), Decimal("510.00")),
        ]
        self.assertEqual(stored_periods(), expected)

        response = put(("320.00", "420.00", "520.00"), second_start="11:00:00")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.field_error_code(response, "pricing_periods"),
            "WORKING_HOUR_PRICING_OVERLAP",
        )
        self.assertEqual(stored_periods(), expected)

    def test_single_period_full_clean_uses_row_overlap_rules(self):
        from django.core.exceptions import ValidationError

        working_hour = CourtWorkingHour.objects.create(
            court=self.court, weekday=CourtWorkingHour.Weekday.MONDAY
        )
        self.create_price_period(working_hour, "08:00", "12:00", "300.00")
        second = self.create_price_period(working_hour, "12:00", "15:00", "400.00")

        second.starts_at = time(11, 0)
        with self.assertRaises(ValidationError) as raised:
            second.full_clean()
        self.assertEqual(
            raised.exception.error_dict["starts_at"][0].code,
            "WORKING_HOUR_PRICING_OVERLAP",
        )

        gap_period = CourtWorkingHourPricePeriod(
            working_hour=working_hour,
            starts_at=time(17, 0),
            ends_at=time(19, 0),
            price=Decimal("500.00"),
        )
        gap_period.full_clean()

    def test_nested_put_rejects_pricing_overlap_and_misalignment(self):
        scenarios = (
            (
                "WORKING_HOUR_PRICING_OVERLAP",
                [
                    {
                        "starts_at": "10:00:00",
                        "ends_at": "16:00:00",
                        "price": "200.00",
                    },
                    {
                        "starts_at": "15:00:00",
                        "ends_at": "22:00:00",
                        "price": "300.00",
                    },
                ],
            ),
            (
                "PRICING_PERIOD_NOT_ALIGNED_WITH_SLOT_DURATION",
                [
                    {
                        "starts_at": "10:00:00",
                        "ends_at": "10:30:00",
                        "price": "200.00",
                    },
                    {
                        "starts_at": "10:30:00",
                        "ends_at": "22:00:00",
                        "price": "300.00",
                    },
                ],
            ),
        )
        self.client.force_authenticate(user=self.owner)

        for expected_code, pricing_periods in scenarios:
            with self.subTest(expected_code=expected_code):
                response = self.client.put(
                    self.nested_working_hour_url(self.club, self.court),
                    self.weekly_payload(self.open_row(pricing_periods=pricing_periods)),
                    format="json",
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(
                    self.field_error_code(response, "pricing_periods"),
                    expected_code,
                )

    def test_nested_put_rejects_duplicate_weekday(self):
        self.client.force_authenticate(user=self.owner)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(
                self.open_row(CourtWorkingHour.Weekday.MONDAY),
                self.open_row(CourtWorkingHour.Weekday.MONDAY),
            ),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_nested_put_rejects_invalid_weekday(self):
        self.client.force_authenticate(user=self.owner)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row(weekday=99)),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_nested_put_rejects_zero_length_pricing_period(self):
        self.client.force_authenticate(user=self.owner)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(
                self.open_row(
                    pricing_periods=[
                        {
                            "starts_at": "22:00:00",
                            "ends_at": "22:00:00",
                            "price": "200.00",
                        }
                    ]
                ),
            ),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_nested_put_accepts_closed_day_with_null_times(self):
        self.client.force_authenticate(user=self.owner)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.closed_row(CourtWorkingHour.Weekday.FRIDAY)),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        friday = CourtWorkingHour.objects.get(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.FRIDAY,
        )
        self.assertEqual(friday.pricing_periods.count(), 0)

    def test_nested_put_rejects_court_from_another_club(self):
        self.client.force_authenticate(user=self.owner)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.other_court),
            self.weekly_payload(self.open_row()),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_unauthorized_user_cannot_manage_nested_working_hours(self):
        self.client.force_authenticate(user=self.other_owner)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row()),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_cannot_manage_nested_working_hours(self):
        grant_staff_court(self.staff, self.court)
        self.client.force_authenticate(user=self.staff)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row()),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_can_manage_nested_working_hours(self):
        CourtWorkingHour.objects.filter(court=self.court).delete()
        self.client.force_authenticate(user=self.owner)

        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row()),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_nested_put_accepts_pricing_periods_ending_at_midnight(self):
        self.client.force_authenticate(user=self.owner)
        periods = [
            {
                "starts_at": "10:00:00",
                "ends_at": "18:00:00",
                "price": "200.00",
            },
            {
                "starts_at": "18:00:00",
                "ends_at": "00:00:00",
                "price": "300.00",
            },
        ]
        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row(pricing_periods=periods)),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        monday = CourtWorkingHour.objects.get(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        saved_periods = list(monday.pricing_periods.order_by("starts_at"))
        self.assertEqual(len(saved_periods), 2)
        self.assertEqual(saved_periods[0].starts_at, time(10, 0))
        self.assertEqual(saved_periods[0].ends_at, time(18, 0))
        self.assertEqual(saved_periods[1].starts_at, time(18, 0))
        self.assertEqual(saved_periods[1].ends_at, time(0, 0))

    def test_nested_put_gap_rules_around_midnight(self):
        self.client.force_authenticate(user=self.owner)
        same_day_gap = [
            {"starts_at": "10:00:00", "ends_at": "00:00:00", "price": "200.00"},
            {"starts_at": "00:00:00", "ends_at": "02:00:00", "price": "300.00"},
        ]
        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row(pricing_periods=same_day_gap)),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # The canonical overnight timeline also allows closed gaps.
        gap_after_overnight = (
            [
                {"starts_at": "22:00:00", "ends_at": "01:00:00", "price": "200.00"},
                {"starts_at": "02:00:00", "ends_at": "04:00:00", "price": "300.00"},
            ],
            [
                {"starts_at": "10:00:00", "ends_at": "12:00:00", "price": "200.00"},
                {"starts_at": "23:00:00", "ends_at": "01:00:00", "price": "300.00"},
            ],
        )
        for periods in gap_after_overnight:
            with self.subTest(periods=periods):
                response = self.client.put(
                    self.nested_working_hour_url(self.club, self.court),
                    self.weekly_payload(self.open_row(pricing_periods=periods)),
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_nested_put_uses_half_open_period_boundaries(self):
        self.client.force_authenticate(user=self.owner)
        valid_period_sets = (
            [
                {"starts_at": "01:00:00", "ends_at": "05:00:00", "price": "200.00"},
                {"starts_at": "05:00:00", "ends_at": "09:00:00", "price": "300.00"},
            ],
            [
                {"starts_at": "00:00:00", "ends_at": "01:00:00", "price": "200.00"},
                {"starts_at": "01:00:00", "ends_at": "05:00:00", "price": "300.00"},
            ],
            [
                {"starts_at": "05:00:00", "ends_at": "09:00:00", "price": "200.00"},
                {"starts_at": "09:00:00", "ends_at": "12:00:00", "price": "300.00"},
            ],
        )
        for periods in valid_period_sets:
            with self.subTest(periods=periods):
                response = self.client.put(
                    self.nested_working_hour_url(self.club, self.court),
                    self.weekly_payload(self.open_row(pricing_periods=periods)),
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_nested_put_rejects_overlapping_or_identical_pricing_periods(self):
        self.client.force_authenticate(user=self.owner)
        invalid_period_sets = (
            [
                {"starts_at": "01:00:00", "ends_at": "05:00:00", "price": "200.00"},
                {"starts_at": "04:00:00", "ends_at": "09:00:00", "price": "300.00"},
            ],
            [
                {"starts_at": "01:00:00", "ends_at": "05:00:00", "price": "200.00"},
                {"starts_at": "01:00:00", "ends_at": "05:00:00", "price": "300.00"},
            ],
        )
        for periods in invalid_period_sets:
            with self.subTest(periods=periods):
                response = self.client.put(
                    self.nested_working_hour_url(self.club, self.court),
                    self.weekly_payload(self.open_row(pricing_periods=periods)),
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(
                    self.field_error_code(response, "pricing_periods"),
                    "WORKING_HOUR_PRICING_OVERLAP",
                )

    def test_nested_put_rejects_misaligned_midnight_pricing_period(self):
        self.court.slot_duration_minutes = 45
        self.court.save(update_fields=["slot_duration_minutes"])
        self.client.force_authenticate(user=self.owner)
        periods = [
            {
                "starts_at": "10:00:00",
                "ends_at": "00:00:00",
                "price": "200.00",
            },
        ]
        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row(pricing_periods=periods)),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "PRICING_PERIOD_NOT_ALIGNED_WITH_SLOT_DURATION",
            str(response.data),
        )

    def test_nested_get_unconfigured_returns_seven_closed_days(self):
        self.client.force_authenticate(user=self.owner)
        self.assertEqual(self.court.working_hours.count(), 0)

        response = self.client.get(self.nested_working_hour_url(self.club, self.court))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["working_hours"]), 7)
        self.assertFalse(response.data["pricing_configured"])
        for row in response.data["working_hours"]:
            self.assertEqual(row["pricing_periods"], [])

    def test_nested_get_configured_all_closed_returns_200(self):
        self.client.force_authenticate(user=self.owner)
        for weekday in CourtWorkingHour.Weekday.values:
            CourtWorkingHour.objects.create(court=self.court, weekday=weekday)

        response = self.client.get(self.nested_working_hour_url(self.club, self.court))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["pricing_configured"])
        self.assertEqual(len(response.data["working_hours"]), 7)
        for row in response.data["working_hours"]:
            self.assertEqual(row["pricing_periods"], [])

    def test_nested_put_replaces_existing_weekly_configuration(self):
        self.client.force_authenticate(user=self.owner)
        CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.MONDAY,
        )
        response_initial = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row(CourtWorkingHour.Weekday.MONDAY)),
            format="json",
        )
        self.assertEqual(response_initial.status_code, status.HTTP_200_OK)
        monday_wh = CourtWorkingHour.objects.get(
            court=self.court, weekday=CourtWorkingHour.Weekday.MONDAY
        )
        self.assertEqual(monday_wh.pricing_periods.count(), 2)

        single_period_row = {
            "weekday": CourtWorkingHour.Weekday.MONDAY,
            "pricing_periods": [
                {
                    "starts_at": "12:00:00",
                    "ends_at": "18:00:00",
                    "price": "350.00",
                }
            ],
        }
        response_replaced = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(single_period_row),
            format="json",
        )
        self.assertEqual(response_replaced.status_code, status.HTTP_200_OK)
        monday_wh.refresh_from_db()
        self.assertEqual(monday_wh.pricing_periods.count(), 1)
        period = monday_wh.pricing_periods.first()
        self.assertEqual(period.price, Decimal("350.00"))
        self.assertEqual(period.starts_at, time(12, 0))
        self.assertEqual(period.ends_at, time(18, 0))

    def test_nested_put_closed_day_with_empty_pricing_periods(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            {
                "working_hours": [
                    {
                        "weekday": CourtWorkingHour.Weekday.SATURDAY,
                        "pricing_periods": [],
                    },
                    self.open_row(CourtWorkingHour.Weekday.SUNDAY),
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        sat_wh = CourtWorkingHour.objects.get(
            court=self.court, weekday=CourtWorkingHour.Weekday.SATURDAY
        )
        self.assertEqual(sat_wh.pricing_periods.count(), 0)

    def test_nested_working_hours_saturday_first_mapping_calendar_week(self):
        from datetime import date

        from apps.common.weekdays import to_python_weekday, to_sloty_weekday

        calendar_week = [
            (date(2026, 9, 19), 0, CourtWorkingHour.Weekday.SATURDAY),
            (date(2026, 9, 20), 1, CourtWorkingHour.Weekday.SUNDAY),
            (date(2026, 9, 21), 2, CourtWorkingHour.Weekday.MONDAY),
            (date(2026, 9, 22), 3, CourtWorkingHour.Weekday.TUESDAY),
            (date(2026, 9, 23), 4, CourtWorkingHour.Weekday.WEDNESDAY),
            (date(2026, 9, 24), 5, CourtWorkingHour.Weekday.THURSDAY),
            (date(2026, 9, 25), 6, CourtWorkingHour.Weekday.FRIDAY),
        ]
        for cal_date, expected_sloty_wd, enum_val in calendar_week:
            sloty_wd = to_sloty_weekday(cal_date.weekday())
            self.assertEqual(sloty_wd, expected_sloty_wd)
            self.assertEqual(sloty_wd, enum_val)
            self.assertEqual(to_python_weekday(sloty_wd), cal_date.weekday())

    def test_staff_cannot_put_nested_working_hours(self):
        grant_staff_court(self.staff, self.court)
        self.client.force_authenticate(user=self.staff)

        put_resp = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload(self.open_row()),
            format="json",
        )
        self.assertEqual(put_resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_model_clean_accepts_midnight_end_boundary(self):
        working_hour = CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.TUESDAY,
        )
        period = CourtWorkingHourPricePeriod(
            working_hour=working_hour,
            starts_at=time(18, 0),
            ends_at=time(0, 0),
            price="200.00",
        )
        # Should not raise
        period.full_clean()
        period.save()
        self.assertEqual(period.ends_at, time(0, 0))

    def test_model_clean_rejects_zero_duration_at_midnight(self):
        from django.core.exceptions import ValidationError

        working_hour = CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.WEDNESDAY,
        )
        period = CourtWorkingHourPricePeriod(
            working_hour=working_hour,
            starts_at=time(0, 0),
            ends_at=time(0, 0),
            price="200.00",
        )
        with self.assertRaises(ValidationError):
            period.full_clean()

    def test_db_constraint_rejects_zero_duration_at_midnight(self):
        from django.db import IntegrityError

        working_hour = CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.THURSDAY,
        )
        with self.assertRaises(IntegrityError):
            CourtWorkingHourPricePeriod.objects.create(
                working_hour=working_hour,
                starts_at=time(0, 0),
                ends_at=time(0, 0),
                price="200.00",
            )

    def test_early_morning_start_from_midnight_is_valid(self):
        # 00:00 -> 06:00 is a valid normal same-day start
        working_hour = CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.FRIDAY,
        )
        period = CourtWorkingHourPricePeriod(
            working_hour=working_hour,
            starts_at=time(0, 0),
            ends_at=time(6, 0),
            price="150.00",
        )
        period.full_clean()
        period.save()
        self.assertEqual(period.starts_at, time(0, 0))
        self.assertEqual(period.ends_at, time(6, 0))

    def test_model_clean_accepts_overnight_period(self):

        working_hour = CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.SATURDAY,
        )
        period = CourtWorkingHourPricePeriod(
            working_hour=working_hour,
            starts_at=time(18, 0),
            ends_at=time(1, 0),
            price="200.00",
        )
        period.full_clean()
        period.save()

    def test_overnight_periods_resolve_to_contiguous_aware_intervals(self):
        from apps.courts.pricing import working_hour_datetime_bounds

        working_hour = CourtWorkingHour.objects.create(
            court=self.court,
            weekday=CourtWorkingHour.Weekday.WEDNESDAY,
        )
        self.create_price_period(working_hour, time(23, 0), time(1, 0))
        self.create_price_period(working_hour, time(1, 0), time(5, 0))

        starts_at, ends_at, intervals = working_hour_datetime_bounds(
            working_hour, date(2026, 9, 23)
        )

        self.assertEqual(starts_at.date(), date(2026, 9, 23))
        self.assertEqual(ends_at.date(), date(2026, 9, 24))
        self.assertEqual(intervals[0][2], intervals[1][1])


class CourtMinimumDepositPricingInvariantTests(CourtAPITestCase):
    """
    0 <= minimum_deposit <= MIN(all CourtWorkingHourPricePeriod.price for that court).
    """

    def setUp(self):
        self.owner = self.create_user()
        self.club = self.create_club("Deposit Club", slug="deposit-club")
        self.other_club = self.create_club("Other Deposit Club", slug="other-deposit")
        grant_owner_club(self.owner, self.club)
        self.court = self.create_court(self.club, "Deposit Court")
        self.other_court = self.create_court(self.other_club, "Other Deposit Court")
        self.client.force_authenticate(user=self.owner)

    def seed_multi_day_prices(self, court, weekday_prices):
        """weekday_prices: mapping weekday -> price string/Decimal."""
        for weekday, price in weekday_prices.items():
            working_hour = CourtWorkingHour.objects.create(court=court, weekday=weekday)
            self.create_price_period(
                working_hour, time(10, 0), time(16, 0), price=price
            )

    def weekly_payload_for_prices(self, weekday_prices):
        rows = []
        for weekday, price in weekday_prices.items():
            rows.append(
                {
                    "weekday": weekday,
                    "pricing_periods": [
                        {
                            "starts_at": "10:00:00",
                            "ends_at": "16:00:00",
                            "price": str(price),
                        }
                    ],
                }
            )
        return {"working_hours": rows}

    def test_deposit_zero_allowed_when_lowest_price_200(self):
        self.seed_multi_day_prices(
            self.court,
            {
                CourtWorkingHour.Weekday.MONDAY: "200.00",
                CourtWorkingHour.Weekday.TUESDAY: "250.00",
            },
        )
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"minimum_deposit": "0.00"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.court.refresh_from_db()
        self.assertEqual(self.court.minimum_deposit, Decimal("0.00"))

    def test_deposit_below_lowest_price_allowed(self):
        self.seed_multi_day_prices(
            self.court,
            {
                CourtWorkingHour.Weekday.MONDAY: "200.00",
                CourtWorkingHour.Weekday.TUESDAY: "300.00",
            },
        )
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"minimum_deposit": "100.00"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.court.refresh_from_db()
        self.assertEqual(self.court.minimum_deposit, Decimal("100.00"))

    def test_deposit_equal_to_lowest_price_allowed(self):
        self.seed_multi_day_prices(
            self.court,
            {
                CourtWorkingHour.Weekday.SATURDAY: "300.00",
                CourtWorkingHour.Weekday.SUNDAY: "250.00",
                CourtWorkingHour.Weekday.MONDAY: "200.00",
                CourtWorkingHour.Weekday.TUESDAY: "250.00",
            },
        )
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"minimum_deposit": "200.00"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.court.refresh_from_db()
        self.assertEqual(self.court.minimum_deposit, Decimal("200.00"))

    def test_deposit_above_lowest_price_fails(self):
        self.seed_multi_day_prices(
            self.court,
            {
                CourtWorkingHour.Weekday.MONDAY: "200.00",
                CourtWorkingHour.Weekday.TUESDAY: "300.00",
                CourtWorkingHour.Weekday.WEDNESDAY: "250.00",
            },
        )
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"minimum_deposit": "201.00"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(response.data["success"])
        self.assertEqual(
            response.data["code"],
            "MINIMUM_DEPOSIT_ABOVE_LOWEST_WORKING_HOUR_PRICE",
        )
        self.assertEqual(
            response.data["message"],
            "الحد الأدنى للعربون لا يمكن أن يزيد عن 200 ج.م، لأنه أقل سعر حجز للملعب.",
        )
        self.assertEqual(
            response.data.get("details"),
            {"lowest_working_hour_price": 200, "currency": "EGP"},
        )
        self.assertNotIn("lowest working-hour price", str(response.data))
        self.court.refresh_from_db()
        self.assertEqual(self.court.minimum_deposit, Decimal("0.00"))

    def test_deposit_above_lowest_price_dynamic_arabic_message_150(self):
        self.seed_multi_day_prices(
            self.court,
            {
                CourtWorkingHour.Weekday.MONDAY: "150.00",
                CourtWorkingHour.Weekday.TUESDAY: "250.00",
            },
        )
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"minimum_deposit": "151.00"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(response.data["success"])
        self.assertEqual(
            response.data["code"],
            "MINIMUM_DEPOSIT_ABOVE_LOWEST_WORKING_HOUR_PRICE",
        )
        expected_message = (
            "الحد الأدنى للعربون لا يمكن أن يزيد عن 150 ج.م، لأنه أقل سعر حجز للملعب."
        )
        self.assertEqual(response.data["message"], expected_message)
        self.assertIn("150", response.data["message"])
        self.assertNotIn("200", response.data["message"])
        self.assertEqual(
            response.data.get("details"),
            {"lowest_working_hour_price": 150, "currency": "EGP"},
        )
        self.assertNotIn("lowest working-hour price", str(response.data))

    def test_deposit_zero_allowed_when_lowest_price_zero(self):
        self.seed_multi_day_prices(
            self.court,
            {
                CourtWorkingHour.Weekday.MONDAY: "0.00",
                CourtWorkingHour.Weekday.TUESDAY: "100.00",
            },
        )
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"minimum_deposit": "0.00"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.court.refresh_from_db()
        self.assertEqual(self.court.minimum_deposit, Decimal("0.00"))

    def test_positive_deposit_rejected_when_lowest_price_zero(self):
        self.seed_multi_day_prices(
            self.court,
            {
                CourtWorkingHour.Weekday.MONDAY: "0.00",
                CourtWorkingHour.Weekday.TUESDAY: "100.00",
            },
        )
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"minimum_deposit": "1.00"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["code"],
            "MINIMUM_DEPOSIT_ABOVE_LOWEST_WORKING_HOUR_PRICE",
        )
        self.assertEqual(
            response.data.get("details"),
            {"lowest_working_hour_price": 0, "currency": "EGP"},
        )

    def test_no_working_hour_prices_allows_any_non_negative_deposit(self):
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"minimum_deposit": "50.00"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.court.refresh_from_db()
        self.assertEqual(self.court.minimum_deposit, Decimal("50.00"))

    def test_weekly_put_rejects_prices_that_lower_lowest_below_deposit(self):
        self.court.minimum_deposit = Decimal("200.00")
        self.court.save(update_fields=["minimum_deposit"])
        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload_for_prices(
                {
                    CourtWorkingHour.Weekday.MONDAY: "199.00",
                    CourtWorkingHour.Weekday.FRIDAY: "300.00",
                }
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["code"],
            "MINIMUM_DEPOSIT_ABOVE_LOWEST_WORKING_HOUR_PRICE",
        )
        self.assertEqual(
            response.data.get("details"),
            {"lowest_working_hour_price": 199, "currency": "EGP"},
        )
        self.assertFalse(
            CourtWorkingHourPricePeriod.objects.filter(
                working_hour__court=self.court
            ).exists()
        )

    def test_weekly_put_accepts_prices_when_deposit_does_not_exceed_lowest(self):
        self.court.minimum_deposit = Decimal("200.00")
        self.court.save(update_fields=["minimum_deposit"])
        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload_for_prices(
                {
                    CourtWorkingHour.Weekday.MONDAY: "200.00",
                    CourtWorkingHour.Weekday.SATURDAY: "300.00",
                    CourtWorkingHour.Weekday.SUNDAY: "250.00",
                }
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        prices = list(
            CourtWorkingHourPricePeriod.objects.filter(
                working_hour__court=self.court
            ).values_list("price", flat=True)
        )
        self.assertEqual(min(prices), Decimal("200.00"))

    def test_weekly_put_allows_configuring_pricing_when_court_deposit_is_zero(self):
        # Default court creation has minimum_deposit = 0.00.
        # Adding working hours with positive prices must succeed.
        self.assertEqual(self.court.minimum_deposit, Decimal("0.00"))
        response = self.client.put(
            self.nested_working_hour_url(self.club, self.court),
            self.weekly_payload_for_prices(
                {
                    CourtWorkingHour.Weekday.MONDAY: "200.00",
                    CourtWorkingHour.Weekday.FRIDAY: "250.00",
                }
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        prices = list(
            CourtWorkingHourPricePeriod.objects.filter(
                working_hour__court=self.court
            ).values_list("price", flat=True)
        )
        self.assertEqual(min(prices), Decimal("200.00"))

    def test_unrelated_court_updates_pass_when_deposit_is_zero(self):
        self.seed_multi_day_prices(
            self.court,
            {
                CourtWorkingHour.Weekday.MONDAY: "200.00",
                CourtWorkingHour.Weekday.TUESDAY: "300.00",
            },
        )
        self.assertEqual(self.court.minimum_deposit, Decimal("0.00"))
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"name": "Renamed Court"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.court.refresh_from_db()
        self.assertEqual(self.court.name, "Renamed Court")

        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"is_active": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.court.refresh_from_db()
        self.assertFalse(self.court.is_active)

    def test_other_court_pricing_does_not_affect_this_court(self):
        self.seed_multi_day_prices(
            self.other_court,
            {CourtWorkingHour.Weekday.MONDAY: "50.00"},
        )
        self.seed_multi_day_prices(
            self.court,
            {
                CourtWorkingHour.Weekday.MONDAY: "200.00",
                CourtWorkingHour.Weekday.TUESDAY: "300.00",
            },
        )
        # 100.00 <= 200.00 (this court's lowest) -> passes,
        # even though other court has 50.00
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"minimum_deposit": "100.00"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.court.refresh_from_db()
        self.assertEqual(self.court.minimum_deposit, Decimal("100.00"))

        # 201.00 > 200.00 -> fails
        response = self.client.patch(
            self.court_detail_url(self.club, self.court),
            {"minimum_deposit": "201.00"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["code"],
            "MINIMUM_DEPOSIT_ABOVE_LOWEST_WORKING_HOUR_PRICE",
        )
        self.assertEqual(
            response.data.get("details"),
            {"lowest_working_hour_price": 200, "currency": "EGP"},
        )

    def test_model_clean_rejects_deposit_above_lowest_price(self):
        from django.core.exceptions import ValidationError

        self.seed_multi_day_prices(
            self.court,
            {CourtWorkingHour.Weekday.MONDAY: "200.00"},
        )
        self.court.minimum_deposit = Decimal("201.00")
        with self.assertRaises(ValidationError) as raised:
            self.court.full_clean()
        self.assertIn("minimum_deposit", raised.exception.message_dict)
        self.assertEqual(
            raised.exception.message_dict["minimum_deposit"][0],
            "الحد الأدنى للعربون لا يمكن أن يزيد عن 200 ج.م، لأنه أقل سعر حجز للملعب.",
        )

    def test_price_period_full_clean_rejects_lowering_lowest_below_deposit(self):
        from django.core.exceptions import ValidationError

        self.court.minimum_deposit = Decimal("200.00")
        self.court.save(update_fields=["minimum_deposit"])
        working_hour = CourtWorkingHour.objects.create(
            court=self.court, weekday=CourtWorkingHour.Weekday.MONDAY
        )
        period = CourtWorkingHourPricePeriod(
            working_hour=working_hour,
            starts_at=time(10, 0),
            ends_at=time(16, 0),
            price=Decimal("199.00"),
        )
        with self.assertRaises(ValidationError) as raised:
            period.full_clean()
        self.assertIn("price", raised.exception.message_dict)
        self.assertEqual(
            raised.exception.message_dict["price"][0],
            "الحد الأدنى للعربون لا يمكن أن يزيد عن 199 ج.م، لأنه أقل سعر حجز للملعب.",
        )
