"""
Owner review of player requests, player side: the club's player summary,
the per-club rating, and block/unblock under ``player-profiles/{id}/``.
"""

from django.urls import reverse
from rest_framework import status

from apps.bookings.models import Booking
from apps.common.authorization.matrix import is_action_allowed
from apps.common.authorization.roles import Role
from apps.players.models import ClubPlayerBlock, PlayerRating
from apps.profiles.models import Profile
from tests.bookings.test_owner_player_requests import OwnerPlayerRequestTestCase
from tests.profile_factories import create_admin_user, create_owner_user


class PlayerReviewTestCase(OwnerPlayerRequestTestCase):
    def setUp(self):
        super().setUp()
        self.other_club = self.create_club("Other Club", slug="other-club")
        self.other_court = self.create_court(self.other_club, "Away")
        self.other_owner = create_owner_user(clubs=(self.other_club,))
        self.phone = str(self.player_user.phone_number)

    def book(self, court, hour, booking_status, name="Karim Hassan"):
        return self.create_booking(
            court,
            start_time=self.time_at(hour),
            end_time=self.time_at(hour + 1),
            customer_name=name,
            customer_phone=self.phone,
            status=booking_status,
        )

    def url(self, name, profile=None, club=None):
        return reverse(
            f"club-player-profile-{name}",
            kwargs={
                "club_slug": (club or self.club).slug,
                "pk": (profile or self.player_profile).pk,
            },
        )

    def summary(self, user=None, **kwargs):
        self.client.force_authenticate(user or self.owner)
        return self.client.get(self.url("summary", **kwargs))

    def rate(self, stars, user=None, **kwargs):
        self.client.force_authenticate(user or self.owner)
        return self.client.put(
            self.url("rating", **kwargs), {"stars": stars}, format="json"
        )

    def block(self, user=None, payload=None, **kwargs):
        self.client.force_authenticate(user or self.owner)
        return self.client.post(
            self.url("block", **kwargs), payload or {}, format="json"
        )

    def unblock(self, user=None, **kwargs):
        self.client.force_authenticate(user or self.owner)
        return self.client.delete(self.url("block", **kwargs))


class PlayerSummaryTests(PlayerReviewTestCase):
    def test_contract_shape_stats_across_clubs_and_recent_bookings_here(self):
        self.book(self.court, 10, Booking.Status.CONFIRMED)
        self.book(self.court, 11, Booking.Status.COMPLETED)
        self.book(self.court, 12, Booking.Status.NO_SHOW)
        self.book(self.court, 13, Booking.Status.CANCELLED)
        self.book(self.court, 14, Booking.Status.EXPIRED)
        self.book(self.other_court, 10, Booking.Status.COMPLETED)
        self.book(self.other_court, 11, Booking.Status.CANCELLED)
        pending = self.request_slot(hour=20)
        rejected = self.request_slot(hour=21)
        self.client.force_authenticate(self.owner)
        self.client.post(
            self.booking_action_url("club-booking-reject-payment-proof", rejected),
            {"reason": "التحويل ماوصلش"},
            format="json",
        )

        response = self.summary()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            set(response.data),
            {
                "id",
                "name",
                "phone",
                "rating",
                "can_rate",
                "stats",
                "recent_bookings",
                "is_blocked",
            },
        )
        self.assertEqual(response.data["id"], self.player_profile.id)
        self.assertEqual(response.data["name"], "Karim Hassan")
        self.assertEqual(response.data["phone"], self.phone)
        self.assertEqual(
            response.data["rating"], {"average": None, "count": 0, "mine": None}
        )
        self.assertTrue(response.data["can_rate"])
        self.assertFalse(response.data["is_blocked"])
        # bookings = CONFIRMED + COMPLETED (both clubs); the rejected request is
        # not a cancellation; EXPIRED and the pending HOLD count nowhere.
        self.assertEqual(
            response.data["stats"], {"bookings": 3, "no_shows": 1, "cancellations": 2}
        )
        recent = response.data["recent_bookings"]
        self.assertEqual(len(recent), 5)
        self.assertEqual(
            [item["start_time"] for item in recent],
            [self.time_at(hour).isoformat() for hour in (21, 20, 14, 13, 12)],
        )
        self.assertEqual(
            recent[1],
            {
                "id": pending.pk,
                "court_name": "Main",
                "start_time": self.time_at(20).isoformat(),
                "status": "HOLD",
                "review_status": "PENDING",
            },
        )
        self.assertEqual(recent[0]["status"], "CANCELLED")
        self.assertEqual(recent[0]["review_status"], "REJECTED")
        self.assertIsNone(recent[2]["review_status"])

    def test_rating_shows_global_average_and_this_clubs_stars(self):
        self.book(self.court, 10, Booking.Status.COMPLETED)
        PlayerRating.objects.create(
            club=self.club, player_profile=self.player_profile, stars=3
        )
        PlayerRating.objects.create(
            club=self.other_club, player_profile=self.player_profile, stars=4
        )

        response = self.summary()

        self.assertEqual(
            response.data["rating"], {"average": "3.5", "count": 2, "mine": 3}
        )

    def test_a_pending_request_opens_the_profile_but_cannot_be_rated_yet(self):
        self.request_slot(hour=20)
        self.book(self.court, 10, Booking.Status.CANCELLED)

        response = self.summary()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["can_rate"])

    def test_bookings_at_another_club_do_not_count_for_can_rate(self):
        self.request_slot(hour=20)
        self.book(self.other_court, 10, Booking.Status.COMPLETED)

        self.assertFalse(self.summary().data["can_rate"])

    def test_404_unless_the_player_booked_or_requested_here(self):
        self.book(self.other_court, 10, Booking.Status.COMPLETED)

        self.assertEqual(self.summary().status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.summary(user=self.other_owner, club=self.other_club).status_code,
            status.HTTP_200_OK,
        )
        self.client.force_authenticate(self.owner)
        missing = self.client.get(
            reverse(
                "club-player-profile-summary",
                kwargs={"club_slug": self.club.slug, "pk": 999999},
            )
        )
        self.assertEqual(missing.status_code, status.HTTP_404_NOT_FOUND)

    def test_staff_read_within_their_courts(self):
        self.request_slot(court=self.second_court, hour=20)

        hidden = self.summary(user=self.staff)
        self.request_slot(hour=21)
        visible = self.summary(user=self.staff)

        self.assertEqual(hidden.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(visible.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["court_name"] for item in visible.data["recent_bookings"]], ["Main"]
        )

    def test_players_cannot_read(self):
        self.request_slot(hour=20)

        response = self.summary(user=self.player_user)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_existing_profile_retrieve_keeps_its_shape(self):
        self.request_slot(hour=20)
        self.client.force_authenticate(self.owner)

        response = self.client.get(self.url("detail"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("club_player_versions", response.data)
        self.assertNotIn("stats", response.data)


class PlayerRatingTests(PlayerReviewTestCase):
    def test_owner_rates_and_rating_again_replaces_the_stars(self):
        self.book(self.court, 10, Booking.Status.CONFIRMED)

        first = self.rate(4)
        second = self.rate(2)

        self.assertEqual(first.status_code, status.HTTP_200_OK, first.data)
        self.assertEqual(first.data, {"average": "4.0", "count": 1, "mine": 4})
        self.assertEqual(second.data, {"average": "2.0", "count": 1, "mine": 2})
        rating = PlayerRating.objects.get()
        self.assertEqual(rating.club_id, self.club.id)
        self.assertEqual(rating.rated_by_id, Profile.objects.get(user=self.owner).id)

    def test_average_includes_other_clubs(self):
        self.book(self.court, 10, Booking.Status.NO_SHOW)
        PlayerRating.objects.create(
            club=self.other_club, player_profile=self.player_profile, stars=5
        )

        response = self.rate(4)

        self.assertEqual(response.data, {"average": "4.5", "count": 2, "mine": 4})

    def test_cannot_rate_before_a_real_booking_here(self):
        self.request_slot(hour=20)
        self.book(self.other_court, 10, Booking.Status.COMPLETED)
        self.client.force_authenticate(self.owner)

        response = self.client.put(
            self.url("rating"), {"stars": 4}, format="json", HTTP_ACCEPT_LANGUAGE="ar"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_api_error(response, "PLAYER_RATING_NOT_ALLOWED")
        self.assertEqual(response.data["message"], "تقدر تقيّم اللاعب بعد ما يحجز عندك")
        self.assertFalse(PlayerRating.objects.exists())

    def test_stars_must_be_1_to_5(self):
        self.book(self.court, 10, Booking.Status.COMPLETED)

        for stars in (0, 6, "x", None):
            with self.subTest(stars=stars):
                response = self.rate(stars)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assert_field_error(response, "stars")
        self.assertFalse(PlayerRating.objects.exists())

    def test_404_rule(self):
        self.book(self.other_court, 10, Booking.Status.COMPLETED)

        self.assertEqual(self.rate(4).status_code, status.HTTP_404_NOT_FOUND)

    def test_only_owner_and_admin_rate(self):
        self.book(self.court, 10, Booking.Status.COMPLETED)

        self.assertEqual(
            self.rate(4, user=self.staff).status_code, status.HTTP_403_FORBIDDEN
        )
        self.assertEqual(
            self.rate(4, user=self.player_user).status_code, status.HTTP_403_FORBIDDEN
        )
        self.assertEqual(
            self.rate(5, user=create_admin_user()).status_code, status.HTTP_200_OK
        )


class PlayerBlockTests(PlayerReviewTestCase):
    def test_block_is_idempotent_and_keeps_the_private_reason(self):
        self.request_slot(hour=20)

        first = self.block(payload={"reason": "بيحجز ومبيجيش"})
        second = self.block(payload={"reason": "تاني"})

        self.assertEqual(first.status_code, status.HTTP_200_OK, first.data)
        self.assertEqual(first.data, {"is_blocked": True})
        self.assertEqual(second.data, {"is_blocked": True})
        block = ClubPlayerBlock.objects.get()
        self.assertEqual(block.reason, "بيحجز ومبيجيش")
        self.assertEqual(block.blocked_by_id, Profile.objects.get(user=self.owner).id)
        self.assertTrue(self.summary().data["is_blocked"])

    def test_reason_is_optional(self):
        self.request_slot(hour=20)

        response = self.block()

        self.assertEqual(response.data, {"is_blocked": True})
        self.assertEqual(ClubPlayerBlock.objects.get().reason, "")

    def test_unblock_is_idempotent(self):
        self.request_slot(hour=20)
        self.block()

        first = self.unblock()
        second = self.unblock()

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(first.data, {"is_blocked": False})
        self.assertEqual(second.data, {"is_blocked": False})
        self.assertFalse(ClubPlayerBlock.objects.exists())
        self.assertFalse(self.summary().data["is_blocked"])

    def test_block_is_per_club(self):
        self.request_slot(hour=20)
        self.book(self.other_court, 10, Booking.Status.COMPLETED)

        self.block()

        other = self.summary(user=self.other_owner, club=self.other_club)
        self.assertFalse(other.data["is_blocked"])

    def test_404_rule(self):
        self.book(self.other_court, 10, Booking.Status.COMPLETED)

        self.assertEqual(self.block().status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.unblock().status_code, status.HTTP_404_NOT_FOUND)

    def test_only_owner_and_admin_block(self):
        self.request_slot(hour=20)

        self.assertEqual(
            self.block(user=self.staff).status_code, status.HTTP_403_FORBIDDEN
        )
        self.assertEqual(
            self.unblock(user=self.staff).status_code, status.HTTP_403_FORBIDDEN
        )
        self.assertFalse(ClubPlayerBlock.objects.exists())
        admin = create_admin_user()
        self.assertEqual(self.block(user=admin).data, {"is_blocked": True})
        self.assertEqual(self.unblock(user=admin).data, {"is_blocked": False})


class PlayerReviewMatrixTests(PlayerReviewTestCase):
    def test_staff_reads_owner_and_admin_act(self):
        for role in (Role.ADMIN, Role.OWNER, Role.STAFF):
            self.assertTrue(
                is_action_allowed(role, "ClubBookingRequestViewSet", "list")
            )
            self.assertTrue(is_action_allowed(role, "PlayerProfileViewSet", "summary"))
        for role in (Role.ADMIN, Role.OWNER):
            for action in ("rating", "block", "unblock"):
                self.assertTrue(is_action_allowed(role, "PlayerProfileViewSet", action))
        for action in ("rating", "block", "unblock"):
            self.assertFalse(
                is_action_allowed(Role.STAFF, "PlayerProfileViewSet", action)
            )
        self.assertFalse(
            is_action_allowed(Role.PLAYER, "ClubBookingRequestViewSet", "list")
        )
