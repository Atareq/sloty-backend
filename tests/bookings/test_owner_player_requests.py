"""
Owner review of player booking requests: the pending-request list, accept
with the received ``deposit_amount``, and the club block on new requests.
"""

from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status

from apps.bookings.models import Booking, BookingPaymentProof
from apps.courts.models import CourtPaymentMethod
from apps.players.models import ClubPlayerBlock, PlayerRating
from apps.transactions.models import Transaction
from tests.bookings.test_player_booking_requests import PlayerBookingTestCase
from tests.profile_factories import (
    create_admin_user,
    create_owner_user,
    create_player_profile,
    create_user,
)


class OwnerPlayerRequestTestCase(PlayerBookingTestCase):
    def setUp(self):
        super().setUp()
        self.second_court = self.create_court(
            self.club,
            "Second",
            minimum_deposit=Decimal("150.00"),
            player_booking_enabled=True,
        )
        CourtPaymentMethod.objects.create(
            court=self.second_court,
            method_type=CourtPaymentMethod.MethodType.VODAFONE_CASH,
            receiver_number="+201007654322",
            receiver_name="Second Court",
        )

    def new_player(self, name="Player"):
        user = create_user()
        profile = create_player_profile(
            str(user.phone_number), full_name=name, user=user
        )
        return user, profile

    def request_slot(self, *, user=None, court=None, hour=20, **overrides):
        court = court or self.court
        method = CourtPaymentMethod.objects.filter(court=court).order_by("id").last()
        self.client.force_authenticate(user or self.player_user)
        response = self.client.post(
            self.request_url(court),
            self.payload(
                start_time=self.time_at(hour).isoformat(),
                end_time=self.time_at(hour + 1).isoformat(),
                payment_method=method.id,
                **overrides,
            ),
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return Booking.objects.get(pk=response.data["id"])

    def list_url(self, club=None):
        return reverse(
            "club-booking-request-list", kwargs={"club_slug": (club or self.club).slug}
        )

    def list_requests(self, user=None, **params):
        self.client.force_authenticate(user or self.owner)
        return self.client.get(self.list_url(), params)

    def accept(self, booking, user=None, **payload):
        self.client.force_authenticate(user or self.owner)
        return self.client.post(
            self.booking_action_url("club-booking-accept-payment-proof", booking),
            payload,
            format="json",
        )


class PendingRequestListTests(OwnerPlayerRequestTestCase):
    def test_returns_only_pending_player_holds_with_the_contract_shape(self):
        pending = self.request_slot(hour=20)
        accepted = self.request_slot(hour=18)
        rejected = self.request_slot(hour=19)
        self.accept(accepted)
        self.client.post(
            self.booking_action_url("club-booking-reject-payment-proof", rejected),
            {"reason": "x"},
            format="json",
        )
        self.create_booking(
            self.court, start_time=self.time_at(10), end_time=self.time_at(11)
        )

        response = self.list_requests()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["count"], 1)
        item = response.data["results"][0]
        self.assertEqual(
            set(item),
            {
                "id",
                "court",
                "start_time",
                "end_time",
                "created",
                "expected_deposit",
                "player",
                "proof",
            },
        )
        self.assertEqual(item["id"], pending.pk)
        self.assertEqual(item["court"], {"id": self.court.id, "name": "Main"})
        self.assertEqual(item["start_time"], self.time_at(20).isoformat())
        self.assertEqual(item["end_time"], self.time_at(21).isoformat())
        self.assertEqual(item["expected_deposit"], "150.00")
        self.assertEqual(
            item["player"],
            {
                "id": self.player_profile.id,
                "name": "Karim Hassan",
                "phone": str(self.player_user.phone_number),
                "rating": {"average": None, "count": 0},
            },
        )
        self.assertEqual(
            item["proof"],
            {
                "method_type": "VODAFONE_CASH",
                "receiver_number": "+201007654321",
                "sender_phone": "+201001234567",
                "receipt_url": (
                    f"https://signed.example/{pending.payment_proof.receipt_key}"
                ),
            },
        )

    def test_nearest_slot_first_then_oldest_request(self):
        late = self.request_slot(hour=21)
        second_court_same_time = self.request_slot(court=self.second_court, hour=20)
        other_user, _ = self.new_player()
        main_court_same_time = self.request_slot(user=other_user, hour=20)
        early = self.request_slot(court=self.second_court, hour=10)

        response = self.list_requests()

        self.assertEqual(
            [item["id"] for item in response.data["results"]],
            [early.pk, second_court_same_time.pk, main_court_same_time.pk, late.pk],
        )

    def test_court_filter(self):
        self.request_slot(hour=20)
        second = self.request_slot(court=self.second_court, hour=20)

        response = self.list_requests(court=self.second_court.id)

        self.assertEqual([item["id"] for item in response.data["results"]], [second.pk])

    def test_rating_average_and_count_cover_all_clubs(self):
        self.request_slot(hour=20)
        other_club = self.create_club("Other Club", slug="other-club")
        PlayerRating.objects.create(
            club=self.club, player_profile=self.player_profile, stars=4
        )
        PlayerRating.objects.create(
            club=other_club, player_profile=self.player_profile, stars=5
        )

        response = self.list_requests()

        self.assertEqual(
            response.data["results"][0]["player"]["rating"],
            {"average": "4.5", "count": 2},
        )

    def test_query_count_does_not_grow_with_rows(self):
        self.request_slot(hour=20)
        self.client.force_authenticate(self.owner)
        with CaptureQueriesContext(connection) as one_row:
            self.client.get(self.list_url())
        for hour in (10, 11, 12):
            user, profile = self.new_player()
            PlayerRating.objects.create(club=self.club, player_profile=profile, stars=3)
            self.request_slot(user=user, hour=hour)
        self.client.force_authenticate(self.owner)
        with CaptureQueriesContext(connection) as four_rows:
            response = self.client.get(self.list_url())

        self.assertEqual(response.data["count"], 4)
        self.assertEqual(len(four_rows), len(one_row))

    def test_staff_reads_only_assigned_courts_admin_reads_all(self):
        main = self.request_slot(hour=20)
        self.request_slot(court=self.second_court, hour=20)

        staff = self.list_requests(user=self.staff)
        admin = self.list_requests(user=create_admin_user())

        self.assertEqual(staff.status_code, status.HTTP_200_OK)
        self.assertEqual([item["id"] for item in staff.data["results"]], [main.pk])
        self.assertEqual(admin.data["count"], 2)

    def test_players_and_other_clubs_cannot_read(self):
        self.request_slot(hour=20)
        other_owner = create_owner_user(
            clubs=(self.create_club("Other Club", slug="other-club"),)
        )

        self.assertEqual(
            self.list_requests(user=self.player_user).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.list_requests(user=other_owner).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.client.force_authenticate(None)
        self.assertEqual(
            self.client.get(self.list_url()).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )


class AcceptWithReceivedDepositTests(OwnerPlayerRequestTestCase):
    def test_transaction_records_the_sent_amount(self):
        booking = self.request_slot(hour=20)

        response = self.accept(booking, deposit_amount="200.00")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["status"], "CONFIRMED")
        self.assertEqual(response.data["paid_amount"], "200.00")
        self.assertEqual(
            Transaction.objects.get(booking=booking).amount, Decimal("200.00")
        )
        # The proof keeps the court's requested deposit.
        self.assertEqual(
            BookingPaymentProof.objects.get(booking=booking).deposit_amount,
            Decimal("150.00"),
        )

    def test_less_than_the_court_deposit_is_accepted(self):
        booking = self.request_slot(hour=20)

        response = self.accept(booking, deposit_amount="100")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            Transaction.objects.get(booking=booking).amount, Decimal("100.00")
        )

    def test_full_price_is_accepted(self):
        booking = self.request_slot(hour=20)

        response = self.accept(booking, deposit_amount="300.00")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["is_fully_paid"])

    def test_default_is_the_requested_deposit(self):
        booking = self.request_slot(hour=20)

        response = self.accept(booking)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            Transaction.objects.get(booking=booking).amount, Decimal("150.00")
        )

    def test_invalid_amounts_are_field_errors_and_change_nothing(self):
        booking = self.request_slot(hour=20)

        for amount in ("0", "-5", "300.01", "abc"):
            with self.subTest(amount=amount):
                response = self.accept(booking, deposit_amount=amount)

                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )
                self.assert_field_error(response, "deposit_amount")

        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.HOLD)
        self.assertEqual(
            booking.payment_proof.review_status,
            BookingPaymentProof.ReviewStatus.PENDING,
        )
        self.assertFalse(Transaction.objects.filter(booking=booking).exists())

    def test_above_price_error_names_the_price_in_arabic(self):
        booking = self.request_slot(hour=20)
        self.client.force_authenticate(self.owner)

        response = self.client.post(
            self.booking_action_url("club-booking-accept-payment-proof", booking),
            {"deposit_amount": "500"},
            format="json",
            HTTP_ACCEPT_LANGUAGE="ar",
        )

        self.assertEqual(
            response.data["field_errors"]["deposit_amount"][0]["message"],
            "المبلغ مينفعش يكون أكبر من سعر الحجز (300 ج.م).",
        )

    def test_court_reference_rule_does_not_apply_to_accept(self):
        self.court.requires_digital_payment_reference = True
        self.court.save(update_fields=["requires_digital_payment_reference"])
        booking = self.request_slot(hour=20)

        response = self.accept(booking, deposit_amount="150")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        transaction = Transaction.objects.get(booking=booking)
        self.assertEqual(transaction.amount, Decimal("150.00"))
        self.assertEqual(transaction.payment_reference, "")

    def test_staff_still_cannot_accept(self):
        booking = self.request_slot(hour=20)

        response = self.accept(booking, user=self.staff, deposit_amount="150")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Transaction.objects.filter(booking=booking).exists())

    def test_booking_no_longer_on_hold_is_locked(self):
        booking = self.request_slot(hour=20)
        Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.CANCELLED)

        response = self.accept(booking, deposit_amount="150")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assert_api_error(response, "TRANSACTION_BOOKING_LOCKED")

    def test_already_decided_request_conflicts(self):
        booking = self.request_slot(hour=20)
        self.accept(booking, deposit_amount="150")

        response = self.accept(booking, deposit_amount="150")

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assert_api_error(response, "PAYMENT_PROOF_ALREADY_REVIEWED")

    def test_reject_is_unchanged(self):
        booking = self.request_slot(hour=20)
        self.client.force_authenticate(self.owner)

        response = self.client.post(
            self.booking_action_url("club-booking-reject-payment-proof", booking),
            {"reason": "التحويل ماوصلش"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["status"], "CANCELLED")
        self.assertEqual(self.list_requests().data["count"], 0)


class BlockedPlayerRequestTests(OwnerPlayerRequestTestCase):
    def block(self, club=None, profile=None):
        return ClubPlayerBlock.objects.create(
            club=club or self.club, player_profile=profile or self.player_profile
        )

    def test_blocked_player_cannot_send_a_request(self):
        self.block()
        self.client.force_authenticate(self.player_user)

        response = self.client.post(
            self.request_url(),
            self.payload(),
            format="multipart",
            HTTP_ACCEPT_LANGUAGE="ar",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_api_error(response, "PLAYER_BLOCKED_BY_CLUB")
        self.assertEqual(
            response.data["message"],
            "مش هتقدر تحجز أونلاين في الملعب ده. كلّم الملعب.",
        )
        self.assertEqual(self.storage.uploads, [])
        self.assertFalse(Booking.objects.filter(source=Booking.Source.PLAYER).exists())

    def test_block_covers_every_court_of_the_club(self):
        self.block()
        self.client.force_authenticate(self.player_user)

        response = self.client.post(
            self.request_url(self.second_court),
            self.payload(payment_method=self.second_court.payment_methods.get().id),
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_api_error(response, "PLAYER_BLOCKED_BY_CLUB")

    def test_another_clubs_block_does_not_apply(self):
        self.block(club=self.create_club("Other Club", slug="other-club"))

        booking = self.request_slot(hour=20)

        self.assertEqual(booking.payment_proof.review_status, "PENDING")

    def test_requests_sent_before_the_block_stay_for_the_owner(self):
        booking = self.request_slot(hour=20)
        self.block()

        listed = self.list_requests()
        accepted = self.accept(booking, deposit_amount="150")

        self.assertEqual([item["id"] for item in listed.data["results"]], [booking.pk])
        self.assertEqual(accepted.status_code, status.HTTP_200_OK, accepted.data)

    def test_unblocked_player_can_request_again(self):
        self.block().delete()

        booking = self.request_slot(hour=20)

        self.assertEqual(booking.status, Booking.Status.HOLD)
