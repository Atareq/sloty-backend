"""
Player self-booking: player HOLD + private payment proof, guards, public
PENDING_REVIEW, and Owner/Admin-only accept/reject.
"""

from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from freezegun import freeze_time
from PIL import Image as PillowImage
from rest_framework import status

from apps.bookings.models import Booking, BookingPaymentProof
from apps.bookings.services import expire_due_hold_bookings
from apps.courts.models import CourtPaymentMethod
from apps.images.storage import ImageStorageError
from apps.profiles.models import Profile
from apps.transactions.models import Transaction
from tests.bookings.test_booking_api import BookingAPITestCase
from tests.profile_factories import (
    create_admin_user,
    create_owner_user,
    create_player_profile,
    create_user,
    grant_staff_court,
    next_test_phone,
)


class FakePaymentProofStorage:
    def __init__(self, fail_upload=False):
        self.fail_upload = fail_upload
        self.uploads = []
        self.deletions = []

    def upload_payment_proof_object(self, *, key, content):
        if self.fail_upload:
            raise ImageStorageError("upload failed")
        self.uploads.append(key)

    def delete_payment_proof_object(self, key):
        self.deletions.append(key)

    def presigned_payment_proof_url(self, key):
        return f"https://signed.example/{key}"


def receipt_image():
    buffer = BytesIO()
    PillowImage.new("RGB", (60, 120), "white").save(buffer, format="JPEG")
    return SimpleUploadedFile(
        "receipt.jpg", buffer.getvalue(), content_type="image/jpeg"
    )


# 2026-05-19 12:00 Cairo: the fixture day (Wednesday 2026-05-20) is in the future.
@freeze_time("2026-05-19 09:00:00")
class PlayerBookingTestCase(BookingAPITestCase):
    def setUp(self):
        super().setUp()
        self.club = self.create_club("Player Club", slug="player-club")
        self.court = self.create_court(
            self.club,
            "Main",
            minimum_deposit=Decimal("150.00"),
            player_booking_enabled=True,
        )
        self.instapay = CourtPaymentMethod.objects.create(
            court=self.court,
            method_type=CourtPaymentMethod.MethodType.INSTAPAY,
            receiver_number="+201012345678",
            receiver_name="Ahmed",
        )
        self.wallet = CourtPaymentMethod.objects.create(
            court=self.court,
            method_type=CourtPaymentMethod.MethodType.VODAFONE_CASH,
            receiver_number="+201007654321",
            receiver_name="Main Court",
        )
        self.player_user = create_user()
        self.player_profile = create_player_profile(
            str(self.player_user.phone_number), full_name="Karim", user=self.player_user
        )
        self.owner = create_owner_user(clubs=(self.club,))
        self.staff = create_user()
        grant_staff_court(self.staff, self.court)
        self.storage = FakePaymentProofStorage()
        patcher = patch(
            "apps.images.storage.get_payment_proof_storage", return_value=self.storage
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def request_url(self, court=None):
        court = court or self.court
        return reverse(
            "player-booking-request-create",
            kwargs={"player_club_slug": court.club.slug, "player_court_id": court.id},
        )

    def payload(self, **overrides):
        data = {
            "client_request_id": str(uuid4()),
            "start_time": self.time_at(20).isoformat(),
            "end_time": self.time_at(21).isoformat(),
            "customer_name": "Karim Hassan",
            "notes": "10 players",
            "payment_method": self.wallet.id,
            "sender_phone": "+201001234567",
            "receipt_image": receipt_image(),
        }
        data.update(overrides)
        return data

    def submit(self, user=None, **overrides):
        self.client.force_authenticate(user or self.player_user)
        return self.client.post(
            self.request_url(), self.payload(**overrides), format="multipart"
        )

    def create_pending_request(self):
        response = self.submit()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return Booking.objects.get(pk=response.data["id"])

    def booking_action_url(self, name, booking):
        return reverse(name, kwargs={"club_slug": self.club.slug, "pk": booking.pk})

    def public_availability(self):
        self.client.force_authenticate(None)
        return self.client.get(
            reverse(
                "public-court-availability",
                kwargs={"club_slug": self.club.slug, "court_id": self.court.id},
            ),
            {"date": "2026-05-20"},
        )


class PlayerBookingRequestCreateTests(PlayerBookingTestCase):
    def test_creates_player_hold_that_never_expires_with_pending_proof(self):
        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["review_status"], "PENDING")
        self.assertEqual(response.data["booking_status"], "HOLD")
        self.assertEqual(response.data["deposit_amount"], "150.00")
        self.assertEqual(
            response.data["payment_method"]["method_type"], "VODAFONE_CASH"
        )
        booking = Booking.objects.get(pk=response.data["id"])
        self.assertEqual(booking.source, Booking.Source.PLAYER)
        self.assertEqual(booking.status, Booking.Status.HOLD)
        self.assertIsNone(booking.hold_expires_at)
        self.assertEqual(booking.created_by_id, self.player_profile.id)
        # The account phone is the customer identity, never a client value.
        self.assertEqual(
            str(booking.club_player.player_profile.phone_number),
            str(self.player_user.phone_number),
        )
        proof = booking.payment_proof
        self.assertEqual(proof.review_status, BookingPaymentProof.ReviewStatus.PENDING)
        self.assertEqual(proof.deposit_amount, Decimal("150.00"))
        self.assertEqual(str(proof.sender_phone), "+201001234567")
        self.assertEqual(self.storage.uploads, [proof.receipt_key])
        self.assertTrue(proof.receipt_key.startswith("payment-proofs/"))

    def test_same_request_id_is_idempotent_without_a_second_upload(self):
        request_id = str(uuid4())
        first = self.submit(client_request_id=request_id)
        second = self.submit(client_request_id=request_id)

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(first.data["id"], second.data["id"])
        self.assertEqual(len(self.storage.uploads), 1)

    def test_another_player_cannot_reuse_a_request_id(self):
        request_id = str(uuid4())
        self.submit(client_request_id=request_id)
        other_user = create_user()
        create_player_profile(str(other_user.phone_number), user=other_user)

        response = self.submit(user=other_user, client_request_id=request_id)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "BOOKING_CLIENT_REQUEST_MISMATCH")

    def test_court_without_active_methods_does_not_accept_player_bookings(self):
        CourtPaymentMethod.objects.filter(court=self.court).update(is_active=False)

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "PLAYER_BOOKING_DISABLED")

    def test_court_switched_off_by_owner_does_not_accept_player_bookings(self):
        self.court.player_booking_enabled = False
        self.court.save(update_fields=["player_booking_enabled"])

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "PLAYER_BOOKING_DISABLED")
        self.assertEqual(self.storage.uploads, [])

    def test_inactive_payment_method_is_rejected(self):
        self.wallet.is_active = False
        self.wallet.save(update_fields=["is_active"])

        response = self.submit(payment_method=self.wallet.id)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "PAYMENT_METHOD_UNAVAILABLE")

    def test_started_slot_is_rejected(self):
        with freeze_time("2026-05-20 17:30:00"):  # 20:30 Cairo
            response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "PLAYER_BOOKING_SLOT_STARTED")

    def test_players_request_exactly_one_slot(self):
        response = self.submit(end_time=self.time_at(22).isoformat())

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("end_time", response.data["field_errors"])

    def test_taken_slot_fails_and_the_uploaded_receipt_is_deleted(self):
        self.create_booking(self.court)

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "BOOKING_SLOT_UNAVAILABLE")
        self.assertEqual(self.storage.deletions, self.storage.uploads)
        self.assertFalse(BookingPaymentProof.objects.exists())

    def test_invalid_image_is_rejected_before_upload(self):
        bad = SimpleUploadedFile(
            "receipt.jpg", b"not an image", content_type="image/jpeg"
        )

        response = self.submit(receipt_image=bad)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.storage.uploads, [])

    def test_storage_failure_returns_503_and_creates_nothing(self):
        self.storage.fail_upload = True

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["code"], "IMAGE_STORAGE_UNAVAILABLE")
        self.assertFalse(Booking.objects.filter(source=Booking.Source.PLAYER).exists())

    def test_only_players_can_create_requests(self):
        self.assertEqual(
            self.submit(user=self.owner).status_code, status.HTTP_403_FORBIDDEN
        )
        self.assertEqual(
            self.submit(user=self.staff).status_code, status.HTTP_403_FORBIDDEN
        )
        self.client.force_authenticate(None)
        anonymous = self.client.post(
            self.request_url(), self.payload(), format="multipart"
        )
        self.assertEqual(anonymous.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_player_lists_and_reads_only_own_requests(self):
        mine = self.create_pending_request()
        other_user = create_user()
        create_player_profile(str(other_user.phone_number), user=other_user)
        self.submit(
            user=other_user,
            start_time=self.time_at(21).isoformat(),
            end_time=self.time_at(22).isoformat(),
        )

        self.client.force_authenticate(self.player_user)
        listed = self.client.get(reverse("player-booking-request-list"))
        detail = self.client.get(
            reverse("player-booking-request-detail", kwargs={"pk": mine.pk})
        )
        other_booking = Booking.objects.exclude(pk=mine.pk).get(
            source=Booking.Source.PLAYER
        )
        forbidden = self.client.get(
            reverse("player-booking-request-detail", kwargs={"pk": other_booking.pk})
        )

        self.assertEqual([item["id"] for item in listed.data["results"]], [mine.pk])
        self.assertEqual(detail.data["review_status"], "PENDING")
        self.assertEqual(forbidden.status_code, status.HTTP_404_NOT_FOUND)


class PlayerBookingPublicAvailabilityTests(PlayerBookingTestCase):
    def slot_at(self, response, hour):
        target = self.time_at(hour).isoformat()
        return next(
            slot for slot in response.data["slots"] if slot["start_time"] == target
        )

    def test_exposes_deposit_methods_and_slot_price_for_enabled_courts(self):
        response = self.public_availability()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["player_booking"]["deposit_amount"], "150.00")
        self.assertEqual(
            [
                m["method_type"]
                for m in response.data["player_booking"]["payment_methods"]
            ],
            ["INSTAPAY", "VODAFONE_CASH"],
        )
        self.assertEqual(self.slot_at(response, 20)["price"], "300.00")

    def test_pending_player_request_shows_pending_review_staff_hold_stays_unavailable(
        self,
    ):
        self.create_pending_request()
        self.create_booking(
            self.court, start_time=self.time_at(21), end_time=self.time_at(22)
        )

        response = self.public_availability()

        self.assertEqual(self.slot_at(response, 20)["availability"], "PENDING_REVIEW")
        self.assertEqual(self.slot_at(response, 21)["availability"], "UNAVAILABLE")
        self.assertNotIn("Karim", response.content.decode())

    def test_court_switched_off_hides_player_booking_and_prices(self):
        self.court.player_booking_enabled = False
        self.court.save(update_fields=["player_booking_enabled"])

        response = self.public_availability()

        self.assertIsNone(response.data["player_booking"])
        self.assertIsNone(self.slot_at(response, 20)["price"])
        self.assertEqual(self.slot_at(response, 20)["availability"], "AVAILABLE")

    def test_court_without_deposit_hides_player_booking(self):
        self.court.minimum_deposit = Decimal("0.00")
        self.court.save(update_fields=["minimum_deposit"])

        response = self.public_availability()

        self.assertIsNone(response.data["player_booking"])
        self.assertIsNone(self.slot_at(response, 20)["price"])


class PlayerBookingGuardTests(PlayerBookingTestCase):
    def test_normal_actions_are_blocked_until_the_owner_decides(self):
        booking = self.create_pending_request()
        self.client.force_authenticate(self.owner)

        responses = [
            self.client.post(
                self.booking_action_url("club-booking-cancel", booking),
                {"reason": "x"},
                format="json",
            ),
            self.client.patch(
                reverse(
                    "club-booking-detail",
                    kwargs={"club_slug": self.club.slug, "pk": booking.pk},
                ),
                {"notes": "edited"},
                format="json",
            ),
            self.client.post(
                reverse("club-transaction-list", kwargs={"club_slug": self.club.slug}),
                {
                    "booking": booking.pk,
                    "amount": "150.00",
                    "payment_method": "CASH",
                },
                format="json",
            ),
        ]

        for response in responses:
            self.assertEqual(
                response.status_code, status.HTTP_409_CONFLICT, response.data
            )
            self.assertEqual(response.data["code"], "PLAYER_BOOKING_REVIEW_REQUIRED")

    def test_expiry_job_never_ends_a_player_hold(self):
        booking = self.create_pending_request()
        Booking.objects.filter(pk=booking.pk).update(hold_expires_at=self.time_at(9))

        with freeze_time("2026-05-21 09:00:00"):
            expire_due_hold_bookings()

        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.HOLD)

    def test_staff_cannot_create_player_source_bookings(self):
        self.client.force_authenticate(self.staff)

        response = self.client.post(
            reverse("club-booking-list", kwargs={"club_slug": self.club.slug}),
            {
                "court": self.court.id,
                "start_time": self.time_at(20).isoformat(),
                "end_time": self.time_at(21).isoformat(),
                "customer_name": "X",
                "customer_phone": next_test_phone(),
                "source": "PLAYER",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("source", response.data["field_errors"])

    def test_staff_schedule_and_detail_expose_the_pending_proof(self):
        booking = self.create_pending_request()
        self.client.force_authenticate(self.staff)

        detail = self.client.get(
            reverse(
                "club-booking-detail",
                kwargs={"club_slug": self.club.slug, "pk": booking.pk},
            )
        )
        slots = self.client.get(
            reverse("club-booking-slots", kwargs={"club_slug": self.club.slug}),
            {"court": self.court.id, "date": "2026-05-20"},
        )

        proof = detail.data["payment_proof"]
        self.assertEqual(proof["review_status"], "PENDING")
        self.assertEqual(proof["method_type"], "VODAFONE_CASH")
        self.assertEqual(proof["receiver_number"], "+201007654321")
        self.assertEqual(
            proof["receipt_url"],
            f"https://signed.example/{booking.payment_proof.receipt_key}",
        )
        player_slot = next(
            slot
            for slot in slots.data["slots"]
            if slot.get("booking") and slot["booking"]["id"] == booking.pk
        )
        self.assertEqual(player_slot["booking"]["payment_review_status"], "PENDING")

    def test_referenced_payment_method_is_deactivated_not_deleted(self):
        self.create_pending_request()
        self.client.force_authenticate(self.owner)

        response = self.client.delete(
            reverse(
                "club-court-payment-method-detail",
                kwargs={
                    "club_slug": self.club.slug,
                    "court_id": self.court.id,
                    "payment_method_id": self.wallet.id,
                },
            )
        )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.wallet.refresh_from_db()
        self.assertFalse(self.wallet.is_active)


class PlayerPaymentProofReviewTests(PlayerBookingTestCase):
    def test_owner_accepts_deposit_under_owner_custody(self):
        booking = self.create_pending_request()
        self.client.force_authenticate(self.owner)

        response = self.client.post(
            self.booking_action_url("club-booking-accept-payment-proof", booking),
            {"payment_reference": "VF-123"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["status"], "CONFIRMED")
        self.assertEqual(response.data["payment_proof"]["review_status"], "ACCEPTED")
        transaction = Transaction.objects.get(booking=booking)
        owner_profile = Profile.objects.get(user=self.owner)
        self.assertEqual(transaction.created_by_id, owner_profile.id)
        self.assertEqual(transaction.amount, Decimal("150.00"))
        self.assertEqual(
            transaction.payment_method, Transaction.PaymentMethod.DIGITAL_WALLET
        )
        proof = BookingPaymentProof.objects.get(booking=booking)
        self.assertEqual(proof.terminated_by_id, owner_profile.id)

    def test_instapay_deposit_is_recorded_as_bank_transfer(self):
        response = self.submit(payment_method=self.instapay.id)
        booking = Booking.objects.get(pk=response.data["id"])
        self.client.force_authenticate(self.owner)

        self.client.post(
            self.booking_action_url("club-booking-accept-payment-proof", booking),
            {},
            format="json",
        )

        self.assertEqual(
            Transaction.objects.get(booking=booking).payment_method,
            Transaction.PaymentMethod.BANK_TRANSFER,
        )

    def test_owner_rejects_with_reason(self):
        booking = self.create_pending_request()
        self.client.force_authenticate(self.owner)

        response = self.client.post(
            self.booking_action_url("club-booking-reject-payment-proof", booking),
            {"reason": "التحويل مش واضح"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["status"], "CANCELLED")
        self.assertEqual(response.data["termination_reason"], "التحويل مش واضح")
        self.assertEqual(response.data["payment_proof"]["review_status"], "REJECTED")
        self.assertFalse(Transaction.objects.filter(booking=booking).exists())

    def test_reject_requires_a_reason(self):
        booking = self.create_pending_request()
        self.client.force_authenticate(self.owner)

        response = self.client.post(
            self.booking_action_url("club-booking-reject-payment-proof", booking),
            {"reason": ""},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_staff_can_neither_accept_nor_reject(self):
        booking = self.create_pending_request()
        self.client.force_authenticate(self.staff)

        accept = self.client.post(
            self.booking_action_url("club-booking-accept-payment-proof", booking),
            {},
            format="json",
        )
        reject = self.client.post(
            self.booking_action_url("club-booking-reject-payment-proof", booking),
            {"reason": "x"},
            format="json",
        )

        self.assertEqual(accept.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(reject.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_proof_is_decided_only_once(self):
        booking = self.create_pending_request()
        self.client.force_authenticate(create_admin_user())
        url = self.booking_action_url("club-booking-accept-payment-proof", booking)

        self.client.post(url, {}, format="json")
        again = self.client.post(url, {}, format="json")

        self.assertEqual(again.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(again.data["code"], "PAYMENT_PROOF_ALREADY_REVIEWED")

    def test_player_sees_the_decision(self):
        booking = self.create_pending_request()
        self.client.force_authenticate(self.owner)
        self.client.post(
            self.booking_action_url("club-booking-reject-payment-proof", booking),
            {"reason": "Slot closed"},
            format="json",
        )

        self.client.force_authenticate(self.player_user)
        detail = self.client.get(
            reverse("player-booking-request-detail", kwargs={"pk": booking.pk})
        )

        self.assertEqual(detail.data["review_status"], "REJECTED")
        self.assertEqual(detail.data["booking_status"], "CANCELLED")
        self.assertEqual(detail.data["termination_reason"], "Slot closed")

    def test_player_sees_the_amount_that_arrived_and_the_club_phone(self):
        self.club.phone_number = "+201011112222"
        self.club.save(update_fields=["phone_number"])
        booking = self.create_pending_request()
        self.client.force_authenticate(self.player_user)
        pending = self.client.get(reverse("player-booking-request-list"))
        self.client.force_authenticate(self.owner)
        self.client.post(
            self.booking_action_url("club-booking-accept-payment-proof", booking),
            {"deposit_amount": "100.00"},
            format="json",
        )

        self.client.force_authenticate(self.player_user)
        listed = self.client.get(reverse("player-booking-request-list"))

        self.assertEqual(pending.data["results"][0]["paid_amount"], "0.00")
        item = listed.data["results"][0]
        self.assertEqual(item["deposit_amount"], "150.00")
        self.assertEqual(item["paid_amount"], "100.00")
        self.assertEqual(
            item["club"],
            {
                "slug": "player-club",
                "name": "Player Club",
                "phone_number": "+201011112222",
            },
        )

    def test_club_phone_is_null_when_unset(self):
        booking = self.create_pending_request()
        self.client.force_authenticate(self.player_user)

        detail = self.client.get(
            reverse("player-booking-request-detail", kwargs={"pk": booking.pk})
        )

        self.assertIsNone(detail.data["club"]["phone_number"])

    def test_missing_request_returns_arabic_not_found(self):
        self.client.force_authenticate(self.player_user)

        response = self.client.get(
            reverse("player-booking-request-detail", kwargs={"pk": 999999}),
            HTTP_ACCEPT_LANGUAGE="ar",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.data["code"], "NOT_FOUND")
        self.assertEqual(response.data["message"], "العنصر ده مش موجود.")
