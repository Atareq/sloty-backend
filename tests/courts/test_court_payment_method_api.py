"""Court receiving accounts for player deposits (Admin/Owner write, Staff read)."""

from django.urls import reverse
from rest_framework import status

from apps.courts.models import CourtPaymentMethod
from tests.bookings.test_booking_api import BookingAPITestCase
from tests.profile_factories import create_owner_user, create_user, grant_staff_court


class CourtPaymentMethodAPITests(BookingAPITestCase):
    def setUp(self):
        super().setUp()
        self.club = self.create_club("Pay Club", slug="pay-club")
        self.court = self.create_court(self.club, "Main")
        self.owner = create_owner_user(clubs=(self.club,))
        self.staff = create_user()
        grant_staff_court(self.staff, self.court)

    def list_url(self):
        return reverse(
            "club-court-payment-method-list",
            kwargs={"club_slug": self.club.slug, "court_id": self.court.id},
        )

    def detail_url(self, method):
        return reverse(
            "club-court-payment-method-detail",
            kwargs={
                "club_slug": self.club.slug,
                "court_id": self.court.id,
                "payment_method_id": method.id,
            },
        )

    def create_method(self, user=None, **overrides):
        self.client.force_authenticate(user or self.owner)
        data = {
            "method_type": "VODAFONE_CASH",
            "receiver_number": "01007654321",
            "receiver_name": "Main Court",
        }
        data.update(overrides)
        return self.client.post(self.list_url(), data, format="json")

    def test_owner_adds_method_with_normalized_number(self):
        response = self.create_method()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["receiver_number"], "+201007654321")
        self.assertTrue(response.data["is_active"])

    def test_adding_same_type_replaces_the_active_method(self):
        first = self.create_method()
        second = self.create_method(receiver_number="01011112222")

        self.assertEqual(second.status_code, status.HTTP_201_CREATED)
        old = CourtPaymentMethod.objects.get(pk=first.data["id"])
        self.assertFalse(old.is_active)
        self.assertEqual(
            CourtPaymentMethod.objects.filter(court=self.court, is_active=True).count(),
            1,
        )

    def test_payment_link_is_instapay_only_and_https(self):
        wallet_link = self.create_method(payment_link="https://ipn.eg/S/x")
        http_link = self.create_method(
            method_type="INSTAPAY", payment_link="http://ipn.eg/S/x"
        )
        ok = self.create_method(
            method_type="INSTAPAY", payment_link="https://ipn.eg/S/x"
        )

        self.assertEqual(wallet_link.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("payment_link", wallet_link.data["field_errors"])
        self.assertEqual(http_link.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(ok.status_code, status.HTTP_201_CREATED)

    def test_staff_can_list_but_not_change(self):
        self.create_method()
        self.client.force_authenticate(self.staff)

        listed = self.client.get(self.list_url())
        created = self.create_method(user=self.staff)

        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        self.assertEqual(len(listed.data), 1)
        self.assertEqual(created.status_code, status.HTTP_403_FORBIDDEN)

    def test_reactivating_replaces_the_current_active_method(self):
        first = CourtPaymentMethod.objects.get(pk=self.create_method().data["id"])
        second = CourtPaymentMethod.objects.get(
            pk=self.create_method(receiver_number="01011112222").data["id"]
        )

        response = self.client.patch(
            self.detail_url(first), {"is_active": True}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(first.is_active)
        self.assertFalse(second.is_active)

    def test_unused_method_is_deleted(self):
        method = CourtPaymentMethod.objects.get(pk=self.create_method().data["id"])

        response = self.client.delete(self.detail_url(method))

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(CourtPaymentMethod.objects.filter(pk=method.pk).exists())
