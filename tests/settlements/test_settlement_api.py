from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import yaml
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.bookings.models import Booking
from apps.clubs.models import Club
from apps.courts.models import Court
from apps.settlements.filters import SettlementFilter
from apps.settlements.models import Settlement, SettlementTransaction
from apps.settlements.views import SettlementViewSet
from apps.transactions.models import Transaction
from tests.booking_factories import persist_booking
from tests.profile_factories import (
    ProfileIdentityMixin,
    grant_owner_club,
    grant_staff_court,
)


class SettlementAPITestCase(ProfileIdentityMixin, APITestCase):
    password = "test-pass-123"

    def create_user(self, phone_number=None, **extra_fields) -> User:
        extra_fields.setdefault("password", getattr(self, "password", "test-pass-123"))
        from tests.profile_factories import create_user as factory_create_user

        return factory_create_user(phone_number=phone_number, **extra_fields)

    def create_user_id_without_profile(self, *_unused) -> int:
        from apps.profiles.models import Profile

        candidate = self.create_user()
        while Profile.objects.filter(pk=candidate.id).exists():
            candidate = self.create_user()
        return candidate.id

    def create_club(self, name: str, slug: str | None = None, **extra_fields) -> Club:
        data = {"name": name, "governorate": "ASSIUT", "city": "ASSIUT_MARKAZ"}
        if slug is not None:
            data["slug"] = slug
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
        return Court.objects.create(**data)

    def time_at(self, hour: int):
        day_start = timezone.datetime(
            2026, 7, 2, 0, 0, tzinfo=timezone.get_current_timezone()
        )
        return day_start + timedelta(hours=hour)

    def create_booking(self, court: Court, **extra_fields) -> Booking:
        extra_fields.setdefault("start_time", self.time_at(20))
        extra_fields.setdefault("end_time", self.time_at(21))
        extra_fields.setdefault("customer_name", "Settlement Customer")
        extra_fields.setdefault("customer_phone", "+201000000001")
        extra_fields.setdefault("status", Booking.Status.CONFIRMED)
        return persist_booking(court, **extra_fields)

    def create_transaction(self, booking: Booking, **extra_fields) -> Transaction:
        created = extra_fields.pop("created", self.time_at(12))
        data = {
            "booking": booking,
            "amount": Decimal("50.00"),
            "payment_method": Transaction.PaymentMethod.CASH,
        }
        data.update(extra_fields)
        transaction_obj = Transaction.objects.create(**data)
        Transaction.objects.filter(pk=transaction_obj.pk).update(created=created)
        transaction_obj.refresh_from_db()
        return transaction_obj

    def create_settlement(self, club: Club, **extra_fields) -> Settlement:
        extra_fields.pop("period_start", None)
        extra_fields.pop("period_end", None)
        extra_fields.pop("status", None)
        extra_fields.pop("transaction_count", None)
        extra_fields.pop("settled_at", None)
        extra_fields.pop("modified", None)
        data = {
            "club": club,
            "total_amount": Decimal("50.00"),
        }
        data.update(extra_fields)
        return Settlement.objects.create(**data)

    def settlement_list_url(self, club):
        return reverse("club-settlement-list", kwargs={"club_slug": club.slug})

    def settlement_preview_url(self, club):
        return reverse("club-settlement-preview", kwargs={"club_slug": club.slug})

    def settlement_unsettled_summary_url(self, club):
        return reverse(
            "club-settlement-unsettled-summary", kwargs={"club_slug": club.slug}
        )

    def settlement_detail_url(self, club, settlement_obj):
        return reverse(
            "club-settlement-detail",
            kwargs={"club_slug": club.slug, "pk": settlement_obj.pk},
        )

    def booking_action_url(self, club, booking, action):
        return reverse(
            f"club-booking-{action}", kwargs={"club_slug": club.slug, "pk": booking.pk}
        )

    def settlement_payload(self, **extra_fields):
        data = {}
        data.update(extra_fields)
        return data

    def list_ids(self, response):
        return {item["id"] for item in response.data["results"]}

    def assert_field_error(self, response, field):
        self.assertEqual(response.data["success"], False)
        self.assertEqual(response.data["code"], "VALIDATION_ERROR")
        self.assertIn(field, response.data["field_errors"])

    def assert_api_error(self, response, code):
        self.assertEqual(response.data["success"], False)
        self.assertEqual(response.data["code"], code)
        self.assertIn("message", response.data)


class SettlementModelTests(SettlementAPITestCase):

    def setUp(self):
        self.club = self.create_club("Model Club", slug="settlement-model")
        self.court = self.create_court(self.club, "Model Court")
        self.booking = self.create_booking(self.court)
        self.transaction_obj = self.create_transaction(self.booking)

    def test_settlement_can_be_created(self):
        settlement = self.create_settlement(self.club, court=self.court)
        self.assertEqual(settlement.club, self.club)
        self.assertIsNotNone(settlement.created)

    def test_settlement_transaction_link_is_established(self):
        settlement = self.create_settlement(self.club, court=self.court)
        line = SettlementTransaction.objects.create(
            settlement=settlement,
            transaction=self.transaction_obj,
            amount=self.transaction_obj.amount,
        )
        self.assertEqual(line.transaction, self.transaction_obj)
        self.assertEqual(self.transaction_obj.settlement_line, line)

    def test_same_transaction_cannot_be_linked_to_two_settlements(self):
        first = self.create_settlement(self.club, court=self.court)
        second = self.create_settlement(self.club, court=self.court)
        SettlementTransaction.objects.create(
            settlement=first,
            transaction=self.transaction_obj,
            amount=self.transaction_obj.amount,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            SettlementTransaction.objects.create(
                settlement=second,
                transaction=self.transaction_obj,
                amount=self.transaction_obj.amount,
            )

    def test_derived_period_and_count_from_transactions(self):
        settlement = self.create_settlement(self.club, court=self.court)
        self.assertEqual(settlement.transaction_count, 0)
        self.assertIsNone(settlement.period_start)
        self.assertIsNone(settlement.period_end)

        t2 = self.create_transaction(self.booking, created=self.time_at(16))
        SettlementTransaction.objects.create(
            settlement=settlement,
            transaction=self.transaction_obj,
            amount=self.transaction_obj.amount,
        )
        SettlementTransaction.objects.create(
            settlement=settlement,
            transaction=t2,
            amount=t2.amount,
        )
        self.assertEqual(settlement.transaction_count, 2)
        self.assertEqual(settlement.period_start, self.transaction_obj.created)
        self.assertEqual(settlement.period_end, t2.created)

    def test_zero_amount_settlement_transaction_is_invalid(self):
        settlement = self.create_settlement(self.club, court=self.court)
        line = SettlementTransaction(
            settlement=settlement,
            transaction=self.transaction_obj,
            amount=Decimal("0.00"),
        )
        with self.assertRaises(DjangoValidationError):
            line.full_clean()


class SettlementAccessTests(SettlementAPITestCase):

    def setUp(self):
        self.platform_admin = self.create_platform_admin()
        self.owner = self.create_user()
        self.staff = self.create_user()
        self.other_user = self.create_user()
        self.club = self.create_club("Access Club", slug="settlement-access")
        self.other_club = self.create_club(
            "Other Access Club", slug="other-settlement-access"
        )
        self.court = self.create_court(self.club, "Access Court")
        self.other_court = self.create_court(self.other_club, "Other Access Court")
        self.staff_profile = grant_staff_court(self.staff, self.court)
        self.booking = self.create_booking(self.court)
        self.create_transaction(self.booking, created_by=self.staff_profile)
        self.settlement = self.create_settlement(self.club, court=self.court)
        grant_owner_club(self.owner, self.club)
        grant_staff_court(self.staff, self.court)
        grant_owner_club(self.other_user, self.other_club)

    def test_anonymous_cannot_access_settlements(self):
        response = self.client.get(self.settlement_list_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_platform_admin_can_list_preview_and_create(self):
        self.client.force_authenticate(user=self.platform_admin)
        list_response = self.client.get(self.settlement_list_url(self.club))
        preview_response = self.client.get(
            self.settlement_preview_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
        )
        create_response = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
            format="json",
        )
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(preview_response.status_code, status.HTTP_200_OK)
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)

    def test_owner_can_access_settlements(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(self.settlement_list_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_staff_can_view_own_settlements_only(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.settlement_list_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_unrelated_club_member_cannot_access_selected_club_settlements(self):
        self.client.force_authenticate(user=self.other_user)
        response = self.client.get(self.settlement_list_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class SettlementPreviewCreateTests(SettlementAPITestCase):

    def setUp(self):
        self.platform_admin = self.create_platform_admin()
        self.owner = self.create_user()
        self.staff = self.create_user(first_name="Ahmed", last_name="Ali")
        self.other_staff = self.create_user()
        self.inactive_staff = self.create_user()
        self.club = self.create_club("Preview Club", slug="settlement-preview")
        self.other_club = self.create_club("Other Preview Club", slug="other-preview")
        self.court = self.create_court(self.club, "Preview Court")
        self.same_club_other_court = self.create_court(self.club, "Preview Other Court")
        self.other_court = self.create_court(self.other_club, "Other Preview Court")
        grant_owner_club(self.owner, self.club)
        grant_staff_court(self.staff, self.court)
        grant_staff_court(self.other_staff, self.other_court)
        grant_staff_court(self.inactive_staff, self.court)
        self.inactive_staff.profile.is_enabled = False
        self.inactive_staff.profile.save(update_fields=["is_enabled"])
        self.booking = self.create_booking(self.court, customer_phone="+201000000010")
        self.second_booking = self.create_booking(
            self.court,
            customer_phone="+201000000011",
            start_time=self.time_at(21),
            end_time=self.time_at(22),
        )
        self.other_court_booking = self.create_booking(
            self.same_club_other_court,
            customer_phone="+201000000012",
            start_time=self.time_at(23),
            end_time=self.time_at(24),
        )
        self.other_club_booking = self.create_booking(
            self.other_court,
            customer_phone="+201000000013",
            start_time=self.time_at(25),
            end_time=self.time_at(26),
        )
        self.first_transaction = self.create_transaction(
            self.booking,
            amount=Decimal("50.00"),
            created=self.time_at(11),
            payment_reference="PREVIEW-1",
            created_by=self.staff.profile,
        )
        self.second_transaction = self.create_transaction(
            self.second_booking,
            amount=Decimal("75.00"),
            created=self.time_at(12),
            payment_reference="PREVIEW-2",
            created_by=self.staff.profile,
        )
        self.other_court_transaction = self.create_transaction(
            self.other_court_booking,
            amount=Decimal("25.00"),
            created=self.time_at(12),
            payment_reference="PREVIEW-OTHER-COURT",
            created_by=self.staff.profile,
        )
        self.other_club_transaction = self.create_transaction(
            self.other_club_booking,
            amount=Decimal("90.00"),
            created=self.time_at(12),
            payment_reference="PREVIEW-OTHER-CLUB",
            created_by=self.other_staff.profile,
        )
        self.owner_booking = self.create_booking(
            self.court,
            customer_phone="+201000000018",
            start_time=self.time_at(35),
            end_time=self.time_at(36),
        )
        self.owner_second_booking = self.create_booking(
            self.same_club_other_court,
            customer_phone="+201000000019",
            start_time=self.time_at(37),
            end_time=self.time_at(38),
        )
        self.owner_settled_booking = self.create_booking(
            self.court,
            customer_phone="+201000000020",
            start_time=self.time_at(39),
            end_time=self.time_at(40),
        )
        self.owner_cancelled_booking = self.create_booking(
            self.court,
            customer_phone="+201000000021",
            start_time=self.time_at(41),
            end_time=self.time_at(42),
        )
        self.platform_admin_booking = self.create_booking(
            self.court,
            customer_phone="+201000000022",
            start_time=self.time_at(43),
            end_time=self.time_at(44),
        )
        self.owner_transaction = self.create_transaction(
            self.owner_booking,
            amount=Decimal("80.00"),
            created=self.time_at(13),
            payment_reference="PREVIEW-OWNER-SELF",
            created_by=self.owner.profile,
        )
        self.owner_second_transaction = self.create_transaction(
            self.owner_second_booking,
            amount=Decimal("90.00"),
            created=self.time_at(14),
            payment_reference="PREVIEW-OWNER-SELF-2",
            created_by=self.owner.profile,
        )
        self.owner_settled_transaction = self.create_transaction(
            self.owner_settled_booking,
            amount=Decimal("100.00"),
            created=self.time_at(15),
            payment_reference="PREVIEW-OWNER-SETTLED",
            created_by=self.owner.profile,
        )
        self.owner_cancelled_transaction = self.create_transaction(
            self.owner_cancelled_booking,
            amount=Decimal("110.00"),
            created=self.time_at(16),
            payment_reference="PREVIEW-OWNER-CANCELLED",
            is_cancelled=True,
            cancelled_by=self.platform_admin.profile,
            cancelled_at=timezone.now(),
            cancellation_reason="Owner correction",
            created_by=self.owner.profile,
        )
        self.platform_admin_transaction = self.create_transaction(
            self.platform_admin_booking,
            amount=Decimal("120.00"),
            created=self.time_at(17),
            payment_reference="PREVIEW-ADMIN-SELF",
            created_by=self.platform_admin.profile,
        )
        self.already_settled = self.create_transaction(
            self.booking,
            amount=Decimal("30.00"),
            created=self.time_at(13),
            payment_reference="PREVIEW-SETTLED",
            created_by=self.staff.profile,
        )
        self.cancelled_transaction = self.create_transaction(
            self.booking,
            amount=Decimal("40.00"),
            created=self.time_at(12),
            payment_reference="PREVIEW-CANCELED",
            is_cancelled=True,
            cancelled_by=self.platform_admin.profile,
            cancelled_at=timezone.now(),
            cancellation_reason="Wrong settlement amount",
            created_by=self.staff.profile,
        )
        settlement = self.create_settlement(
            self.club,
            court=self.court,
            settled_by=self.staff.profile,
            total_amount=self.already_settled.amount,
        )
        SettlementTransaction.objects.create(
            settlement=settlement,
            transaction=self.already_settled,
            amount=self.already_settled.amount,
        )
        owner_settlement = self.create_settlement(
            self.club,
            court=self.court,
            settled_by=self.owner.profile,
            total_amount=self.owner_settled_transaction.amount,
        )
        SettlementTransaction.objects.create(
            settlement=owner_settlement,
            transaction=self.owner_settled_transaction,
            amount=self.owner_settled_transaction.amount,
        )
        self.client.force_authenticate(user=self.platform_admin)

    def test_preview_returns_correct_count_and_total(self):
        response = self.client.get(
            self.settlement_preview_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["transaction_count"], 3)
        self.assertEqual(response.data["total_amount"], "150.00")
        self.assertEqual(response.data["collected_by"], self.staff.profile.id)
        self.assertEqual(response.data["collected_by_name"], "Ahmed Ali")
        self.assertFalse(response.data["is_self_preview"])
        self.assertTrue(response.data["can_approve"])
        self.assertFalse(response.data["approval_required"])
        self.assertEqual(
            response.data["totals_by_payment_method"][Transaction.PaymentMethod.CASH],
            "150.00",
        )
        self.assertEqual(
            {item["id"] for item in response.data["transactions"]},
            {
                self.first_transaction.id,
                self.second_transaction.id,
                self.other_court_transaction.id,
            },
        )
        preview_item = next(
            (
                item
                for item in response.data["transactions"]
                if item["id"] == self.first_transaction.id
            )
        )
        self.assertEqual(preview_item["booking_customer_name"], "Settlement Customer")
        self.assertEqual(
            preview_item["booking_customer_phone"],
            str(self.booking.club_player.player_profile.phone_number),
        )
        self.assertIsNotNone(preview_item["booking_start_time"])
        self.assertIsNotNone(preview_item["booking_end_time"])

    def test_preview_without_collected_by_defaults_to_request_user(self):
        response = self.client.get(self.settlement_preview_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["collected_by"], self.platform_admin.profile.id)
        self.assertTrue(response.data["is_self_preview"])

    def test_preview_does_not_require_period_start_or_period_end(self):
        response = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff.profile.id},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_preview_excludes_cancelled_transactions(self):
        response = self.client.get(
            self.settlement_preview_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        transaction_ids = {item["id"] for item in response.data["transactions"]}
        self.assertNotIn(self.cancelled_transaction.id, transaction_ids)

    def test_preview_excludes_already_settled_transactions(self):
        response = self.client.get(
            self.settlement_preview_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        transaction_ids = {item["id"] for item in response.data["transactions"]}
        self.assertNotIn(self.already_settled.id, transaction_ids)

    def test_preview_supports_optional_court_filter(self):
        response = self.client.get(
            self.settlement_preview_url(self.club),
            self.settlement_payload(
                collected_by=self.staff.profile.id,
                court=self.same_club_other_court.id,
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["court"], self.same_club_other_court.id)
        self.assertEqual(response.data["court_name"], self.same_club_other_court.name)
        self.assertEqual(response.data["transaction_count"], 3)
        self.assertEqual(response.data["total_amount"], "150.00")
        self.assertEqual(
            {item["id"] for item in response.data["transactions"]},
            {
                self.first_transaction.id,
                self.second_transaction.id,
                self.other_court_transaction.id,
            },
        )

    def test_preview_does_not_create_or_mutate_records(self):
        before_settlements = Settlement.objects.count()
        before_lines = SettlementTransaction.objects.count()
        before_audits = AuditLog.objects.count()
        transaction_ids = [self.first_transaction.id, self.second_transaction.id]
        before_linked_ids = set(
            SettlementTransaction.objects.filter(
                transaction_id__in=transaction_ids
            ).values_list("transaction_id", flat=True)
        )
        response = self.client.get(
            self.settlement_preview_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(Settlement.objects.count(), before_settlements)
        self.assertEqual(SettlementTransaction.objects.count(), before_lines)
        self.assertEqual(AuditLog.objects.count(), before_audits)
        after_linked_ids = set(
            SettlementTransaction.objects.filter(
                transaction_id__in=transaction_ids
            ).values_list("transaction_id", flat=True)
        )
        self.assertEqual(after_linked_ids, before_linked_ids)

    def test_preview_excludes_transactions_created_by_other_users(self):
        response = self.client.get(
            self.settlement_preview_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        transaction_ids = {item["id"] for item in response.data["transactions"]}
        self.assertNotIn(self.other_club_transaction.id, transaction_ids)

    def test_preview_respects_selected_club_scope(self):
        response = self.client.get(
            self.settlement_preview_url(self.other_club),
            self.settlement_payload(collected_by=self.other_staff.profile.id),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["transaction_count"], 1)
        self.assertEqual(response.data["total_amount"], "90.00")

    def test_preview_rejects_user_from_another_club(self):
        response = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.other_staff.profile.id},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_field_error(response, "collected_by")

    def test_preview_rejects_user_without_club_profile_scope(self):
        response = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.inactive_staff.profile.id},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_field_error(response, "collected_by")

    def test_staff_can_preview_himself_without_user_param(self):
        before_settlements = Settlement.objects.count()
        before_lines = SettlementTransaction.objects.count()
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.settlement_preview_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["collected_by"], self.staff.profile.id)
        self.assertTrue(response.data["is_self_preview"])
        self.assertFalse(response.data["can_approve"])
        self.assertTrue(response.data["approval_required"])
        self.assertEqual(response.data["transaction_count"], 3)
        self.assertEqual(response.data["total_amount"], "150.00")
        self.assertEqual(Settlement.objects.count(), before_settlements)
        self.assertEqual(SettlementTransaction.objects.count(), before_lines)

    def test_preview_uses_signed_booking_refund_amounts(self):
        self.create_transaction(
            self.second_booking,
            transaction_type=Transaction.Type.REFUND,
            amount=Decimal("-25.00"),
            created=self.time_at(13),
            payment_reference="PREVIEW-REFUND",
            created_by=self.staff.profile,
        )
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.settlement_preview_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["transaction_count"], 4)
        self.assertEqual(response.data["booking_payments"], "150.00")
        self.assertEqual(response.data["booking_refunds"], "-25.00")
        self.assertEqual(response.data["total_amount"], "125.00")
        refund_item = next(
            (item for item in response.data["transactions"] if item["kind"] == "REFUND")
        )
        self.assertEqual(refund_item["amount"], "-25.00")

    def test_staff_cannot_preview_another_user(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.owner.profile.id},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_can_preview_any_active_club_user(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff.profile.id},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["collected_by"], self.staff.profile.id)
        self.assertFalse(response.data["is_self_preview"])
        self.assertTrue(response.data["can_approve"])
        self.assertFalse(response.data["approval_required"])

    def test_create_settlement_from_unsettled_transactions(self):
        response = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(
                collected_by=self.staff.profile.id, notes="Collected cash from Ahmed"
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        settlement = Settlement.objects.get(id=response.data["id"])
        self.assertIsNone(settlement.court)
        self.assertEqual(settlement.settled_by, self.platform_admin.profile)
        self.assertEqual(settlement.period_start, self.first_transaction.created)
        self.assertLessEqual(settlement.period_end, timezone.now())
        self.assertEqual(settlement.total_amount, Decimal("150.00"))
        self.assertEqual(settlement.transaction_count, 3)
        self.assertEqual(settlement.notes, "Collected cash from Ahmed")
        self.assertEqual(settlement.lines.count(), 3)
        self.assertEqual(response.data["settled_by"], self.platform_admin.profile.id)

    def test_create_excludes_already_settled_transactions(self):
        response = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        transaction_ids = set(
            Settlement.objects.get(id=response.data["id"]).lines.values_list(
                "transaction_id", flat=True
            )
        )
        self.assertNotIn(self.already_settled.id, transaction_ids)
        self.assertNotIn(self.cancelled_transaction.id, transaction_ids)

    def test_preview_defaults_to_request_user_and_creates_nothing(self):
        before_settlements = Settlement.objects.count()
        before_lines = SettlementTransaction.objects.count()
        before_audits = AuditLog.objects.count()
        response = self.client.get(self.settlement_preview_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["collected_by"], self.platform_admin.profile.id)
        self.assertEqual(Settlement.objects.count(), before_settlements)
        self.assertEqual(SettlementTransaction.objects.count(), before_lines)
        self.assertEqual(AuditLog.objects.count(), before_audits)

    def test_create_settled_by_is_not_client_controlled(self):
        response = self.client.post(
            self.settlement_list_url(self.club),
            {
                "collected_by": self.staff.profile.id,
                "settled_by": self.other_staff.profile.id,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        settlement = Settlement.objects.get(id=response.data["id"])
        self.assertEqual(settlement.settled_by, self.platform_admin.profile)

    def test_create_does_not_require_period_start_or_period_end(self):
        response = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_creation_with_no_unsettled_transactions_returns_400(self):
        for transaction_obj in (
            self.first_transaction,
            self.second_transaction,
            self.other_court_transaction,
        ):
            SettlementTransaction.objects.create(
                settlement=self.create_settlement(
                    self.club,
                    settled_by=self.staff.profile,
                    period_start=self.time_at(15),
                    period_end=self.time_at(16),
                    total_amount=transaction_obj.amount,
                ),
                transaction=transaction_obj,
                amount=transaction_obj.amount,
            )
        response = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assert_api_error(response, "NO_UNSETTLED_TRANSACTIONS")
        self.assertNotIn("transactions", response.data)

    def test_owner_can_settle_another_user(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_owner_can_preview_settlement_for_himself(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.owner.profile.id},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["collected_by"], self.owner.profile.id)
        self.assertEqual(response.data["transaction_count"], 2)
        self.assertEqual(response.data["total_amount"], "170.00")
        self.assertTrue(response.data["is_self_preview"])
        self.assertTrue(response.data["can_approve"])
        self.assertFalse(response.data["approval_required"])
        self.assertEqual(
            {item["id"] for item in response.data["transactions"]},
            {self.owner_transaction.id, self.owner_second_transaction.id},
        )
        self.assertNotIn(
            self.owner_settled_transaction.id,
            {item["id"] for item in response.data["transactions"]},
        )
        self.assertNotIn(
            self.owner_cancelled_transaction.id,
            {item["id"] for item in response.data["transactions"]},
        )

    def test_owner_can_create_settlement_for_himself(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(
                collected_by=self.owner.profile.id, notes="Owner self-settlement"
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        settlement = Settlement.objects.get(id=response.data["id"])
        self.assertEqual(settlement.settled_by, self.owner.profile)
        self.assertEqual(settlement.total_amount, Decimal("170.00"))
        self.assertEqual(settlement.transaction_count, 2)
        self.assertEqual(settlement.notes, "Owner self-settlement")
        self.assertEqual(
            set(settlement.lines.values_list("transaction_id", flat=True)),
            {self.owner_transaction.id, self.owner_second_transaction.id},
        )
        self.assertNotIn(
            self.owner_settled_transaction.id,
            set(settlement.lines.values_list("transaction_id", flat=True)),
        )
        self.assertNotIn(
            self.owner_cancelled_transaction.id,
            set(settlement.lines.values_list("transaction_id", flat=True)),
        )

    def test_platform_admin_can_preview_settlement_for_himself(self):
        response = self.client.get(
            self.settlement_preview_url(self.club),
            self.settlement_payload(collected_by=self.platform_admin.profile.id),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["collected_by"], self.platform_admin.profile.id)
        self.assertEqual(response.data["transaction_count"], 1)
        self.assertEqual(response.data["total_amount"], "120.00")
        self.assertEqual(
            {item["id"] for item in response.data["transactions"]},
            {self.platform_admin_transaction.id},
        )

    def test_platform_admin_can_create_settlement_for_himself(self):
        response = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(collected_by=self.platform_admin.profile.id),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        settlement = Settlement.objects.get(id=response.data["id"])
        self.assertEqual(settlement.settled_by, self.platform_admin.profile)
        self.assertEqual(
            set(settlement.lines.values_list("transaction_id", flat=True)),
            {self.platform_admin_transaction.id},
        )

    def test_staff_cannot_settle(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.post(
            self.settlement_list_url(self.club),
            {"collected_by": self.owner.profile.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_can_preview_himself_without_post(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.settlement_preview_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["collected_by"], self.staff.profile.id)
        self.assertFalse(response.data["can_approve"])

    def test_own_empty_custody_preview_is_an_empty_200(self):
        empty_staff = self.create_user()
        grant_staff_court(empty_staff, self.court)
        self.client.force_authenticate(user=empty_staff)

        default = self.client.get(self.settlement_preview_url(self.club))
        explicit = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": empty_staff.profile.id},
        )

        for response in (default, explicit):
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            self.assertEqual(response.data["collected_by"], empty_staff.profile.id)
            self.assertTrue(response.data["is_self_preview"])
            self.assertEqual(response.data["transaction_count"], 0)
            self.assertEqual(response.data["total_amount"], "0.00")
            self.assertEqual(response.data["net_amount"], "0.00")
            self.assertEqual(response.data["transactions"], [])
            self.assertIsNone(response.data["period_start"])
            self.assertEqual(
                set(response.data["totals_by_payment_method"].values()), {"0.00"}
            )

    def test_empty_preview_of_another_collector_and_empty_create_stay_409(self):
        empty_staff = self.create_user()
        grant_staff_court(empty_staff, self.court)
        self.client.force_authenticate(user=self.owner)

        preview = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": empty_staff.profile.id},
            HTTP_ACCEPT_LANGUAGE="ar",
        )
        create = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(collected_by=empty_staff.profile.id),
            format="json",
        )

        self.assertEqual(preview.status_code, status.HTTP_409_CONFLICT)
        self.assert_api_error(preview, "NO_UNSETTLED_TRANSACTIONS")
        self.assertEqual(
            preview.data["message"], "مفيش مبالغ محتاجة تتسلّم من الموظف ده."
        )
        self.assertEqual(create.status_code, status.HTTP_409_CONFLICT)
        self.assert_api_error(create, "NO_UNSETTLED_TRANSACTIONS")

    def test_settled_transactions_cannot_be_included_again(self):
        first_response = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
            format="json",
        )
        second_response = self.client.post(
            self.settlement_list_url(self.club),
            self.settlement_payload(collected_by=self.staff.profile.id),
            format="json",
        )
        self.assertEqual(first_response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second_response.status_code, status.HTTP_409_CONFLICT)
        self.assert_api_error(second_response, "NO_UNSETTLED_TRANSACTIONS")
        self.assertNotIn("transactions", second_response.data)


class SettlementCurrentCustodyContractTests(SettlementAPITestCase):

    def setUp(self):
        self.owner = self.create_user()
        self.staff = self.create_user(first_name="Mohamed", last_name="Ahmed")
        self.club = self.create_club("Custody Club", slug="custody-contract")
        self.court = self.create_court(
            self.club, "Custody Court", cancellation_refund_notice_days=0
        )
        self.other_court = self.create_court(self.club, "Custody Other Court")
        grant_owner_club(self.owner, self.club)
        grant_staff_court(self.staff, self.court)
        booking = self.create_booking(self.court, customer_name="Mohamed Custody")
        self.old_payment = self.create_transaction(
            booking,
            amount=Decimal("500.00"),
            payment_method=Transaction.PaymentMethod.CASH,
            created=timezone.now() - timedelta(days=10),
            created_by=self.staff.profile,
            payment_reference="CUSTODY-OLD",
        )
        self.recent_payment = self.create_transaction(
            booking,
            amount=Decimal("900.00"),
            payment_method=Transaction.PaymentMethod.DIGITAL_WALLET,
            created=timezone.now(),
            created_by=self.staff.profile,
            payment_reference="CUSTODY-RECENT",
        )
        self.recent_refund = self.create_transaction(
            booking,
            transaction_type=Transaction.Type.REFUND,
            amount=Decimal("-150.00"),
            payment_method=Transaction.PaymentMethod.BANK_TRANSFER,
            created=timezone.now(),
            created_by=self.staff.profile,
            payment_reference="CUSTODY-REFUND",
        )
        self.cancelled_payment = self.create_transaction(
            booking,
            amount=Decimal("300.00"),
            payment_method=Transaction.PaymentMethod.OTHER,
            created=timezone.now(),
            created_by=self.staff.profile,
            payment_reference="CUSTODY-CANCELLED",
            is_cancelled=True,
            cancelled_by=self.owner.profile,
            cancelled_at=timezone.now(),
            cancellation_reason="Correction",
        )
        self.settled_payment = self.create_transaction(
            booking,
            amount=Decimal("400.00"),
            created=timezone.now(),
            created_by=self.staff.profile,
            payment_reference="CUSTODY-SETTLED",
        )
        settlement = self.create_settlement(
            self.club,
            total_amount=self.settled_payment.amount,
            settled_by=self.owner.profile,
        )
        SettlementTransaction.objects.create(
            settlement=settlement,
            transaction=self.settled_payment,
            amount=self.settled_payment.amount,
        )

    def test_every_consumer_uses_the_same_exact_signed_candidate_ids(self):
        expected_ids = {
            self.old_payment.id,
            self.recent_payment.id,
            self.recent_refund.id,
        }
        for user in (self.staff, self.owner):
            self.client.force_authenticate(user=user)
            preview = self.client.get(
                self.settlement_preview_url(self.club),
                {"collected_by": self.staff.profile.id},
            )
            self.assertEqual(preview.status_code, status.HTTP_200_OK)
            self.assertEqual(
                {row["id"] for row in preview.data["transactions"]}, expected_ids
            )
            self.assertEqual(preview.data["transaction_count"], 3)
            self.assertEqual(preview.data["net_amount"], "1250.00")
            self.assertEqual(preview.data["total_amount"], "1250.00")
        for user in (self.owner,):
            self.client.force_authenticate(user=user)
            summary = self.client.get(
                self.settlement_unsettled_summary_url(self.club),
                {"collected_by": self.staff.profile.id},
            )
            self.assertEqual(summary.status_code, status.HTTP_200_OK)
            self.assertEqual(summary.data["results"][0]["transaction_count"], 3)
            self.assertEqual(summary.data["results"][0]["net_amount"], "1250.00")
        self.client.force_authenticate(user=self.owner)
        created = self.client.post(
            self.settlement_list_url(self.club),
            {"collected_by": self.staff.profile.id},
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            set(
                Settlement.objects.get(pk=created.data["id"]).lines.values_list(
                    "transaction_id", flat=True
                )
            ),
            expected_ids,
        )
        self.assertEqual(created.data["transaction_count"], 3)
        self.assertEqual(created.data["total_amount"], "1250.00")

    def test_court_scope_applies_only_when_explicit_and_authorized(self):
        other_booking = self.create_booking(
            self.other_court, customer_name="Other Court Custody"
        )
        other_court_transaction = self.create_transaction(
            other_booking,
            amount=Decimal("75.00"),
            created_by=self.staff.profile,
            payment_reference="CUSTODY-OTHER-COURT",
        )
        self.client.force_authenticate(user=self.owner)
        all_courts = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff.profile.id},
        )
        selected_court = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff.profile.id, "court": self.court.id},
        )
        self.assertEqual(all_courts.status_code, status.HTTP_200_OK)
        self.assertEqual(selected_court.status_code, status.HTTP_200_OK)
        self.assertIn(
            other_court_transaction.id,
            {row["id"] for row in all_courts.data["transactions"]},
        )
        self.assertIn(
            other_court_transaction.id,
            {row["id"] for row in selected_court.data["transactions"]},
        )
        self.assertEqual(
            {row["id"] for row in all_courts.data["transactions"]},
            {row["id"] for row in selected_court.data["transactions"]},
        )

    def test_canonical_candidate_function_has_no_period_or_method_parameters(self):
        import inspect

        from apps.settlements.services import create, preview

        self.assertEqual(
            set(inspect.signature(preview).parameters),
            {"club", "collected_by", "court", "allow_empty"},
        )
        self.assertEqual(
            set(inspect.signature(create).parameters),
            {"club", "collected_by", "court", "settled_by", "notes"},
        )

    def test_financial_eligibility_requires_club_scope(self):
        import inspect

        from apps.transactions.services import settlement_eligible_transactions

        parameters = inspect.signature(settlement_eligible_transactions).parameters
        self.assertEqual(set(parameters), {"club"})
        self.assertIs(parameters["club"].default, inspect.Parameter.empty)


class SettlementNegativeCustodyFlowTests(SettlementAPITestCase):

    def setUp(self):
        self.owner = self.create_user()
        self.staff = self.create_user()
        self.club = self.create_club("Negative Custody Club", slug="negative-custody")
        self.court = self.create_court(
            self.club,
            "Negative Custody Court",
            cancellation_refund_notice_days=0,
            minimum_deposit=Decimal("50.00"),
        )
        grant_owner_club(self.owner, self.club)
        grant_staff_court(self.staff, self.court)

    def test_valid_settlement_then_full_refund_reaches_negative_current_custody(self):
        booking = self.create_booking(
            self.court,
            customer_name="Negative Custody Customer",
            start_time=timezone.now() + timedelta(days=10),
            end_time=timezone.now() + timedelta(days=10, hours=1),
            total_price=Decimal("500.00"),
            status=Booking.Status.CONFIRMED,
        )
        payment = self.create_transaction(
            booking,
            amount=Decimal("500.00"),
            created_by=self.staff.profile,
            payment_reference="NEGATIVE-CUSTODY-PAYMENT",
        )
        self.client.force_authenticate(user=self.owner)
        settlement_response = self.client.post(
            self.settlement_list_url(self.club),
            {"collected_by": self.staff.profile.id},
            format="json",
        )
        self.assertEqual(settlement_response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            SettlementTransaction.objects.filter(transaction=payment).exists()
        )
        self.client.force_authenticate(user=self.staff)
        cancellation = self.client.post(
            self.booking_action_url(self.club, booking, "cancel"),
            {
                "reason": "Customer cancelled within full-refund policy",
                "refund_payment_method": Transaction.PaymentMethod.CASH,
            },
            format="json",
        )
        self.assertEqual(cancellation.status_code, status.HTTP_200_OK)
        refund = Transaction.objects.get(
            booking=booking, transaction_type=Transaction.Type.REFUND
        )
        self.assertEqual(refund.amount, Decimal("-500.00"))
        self.assertEqual(refund.created_by, self.staff.profile)
        self.assertFalse(hasattr(refund, "settlement_line"))
        preview = self.client.get(self.settlement_preview_url(self.club))
        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        self.assertEqual(preview.data["transaction_count"], 1)
        self.assertEqual(preview.data["net_amount"], "-500.00")
        self.assertEqual(
            {row["id"] for row in preview.data["transactions"]}, {refund.id}
        )


class SettlementImmutabilityFilterPatternTests(SettlementAPITestCase):

    def setUp(self):
        self.platform_admin = self.create_platform_admin()
        self.staff = self.create_user()
        self.creator = self.create_user()
        self.settler = self.create_user()
        self.other_settler = self.create_user()
        self.club = self.create_club("Filter Club", slug="settlement-filter")
        self.other_club = self.create_club("Other Filter Club", slug="other-filter")
        self.court = self.create_court(self.club, "Filter Court")
        self.same_club_other_court = self.create_court(self.club, "Filter Other Court")
        self.other_court = self.create_court(self.other_club, "Other Filter Court")
        grant_staff_court(self.staff, self.court)
        grant_staff_court(self.creator, self.same_club_other_court)
        grant_staff_court(self.settler, self.same_club_other_court)
        grant_staff_court(self.other_settler, self.other_court)
        self.first_settlement = self.create_settlement(
            self.club,
            court=self.court,
            settled_by=self.creator.profile,
        )
        self.t1 = self.create_transaction(
            self.create_booking(self.court),
            created=self.time_at(10),
            created_by=self.staff.profile,
        )
        SettlementTransaction.objects.create(
            settlement=self.first_settlement,
            transaction=self.t1,
            amount=self.t1.amount,
        )

        self.second_settlement = self.create_settlement(
            self.club,
            court=self.same_club_other_court,
            settled_by=self.settler.profile,
        )
        self.t2 = self.create_transaction(
            self.create_booking(self.same_club_other_court),
            created=self.time_at(16),
            created_by=self.creator.profile,
        )
        SettlementTransaction.objects.create(
            settlement=self.second_settlement,
            transaction=self.t2,
            amount=self.t2.amount,
        )

        self.other_settlement = self.create_settlement(
            self.other_club,
            court=self.other_court,
            settled_by=self.other_settler.profile,
        )
        self.client.force_authenticate(user=self.platform_admin)

    def test_patch_put_and_delete_are_not_allowed(self):
        detail_url = self.settlement_detail_url(self.club, self.first_settlement)
        patch_response = self.client.patch(detail_url, {"notes": "x"}, format="json")
        put_response = self.client.put(detail_url, {"notes": "x"}, format="json")
        delete_response = self.client.delete(detail_url)
        self.assertEqual(patch_response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(put_response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(
            delete_response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED
        )

    def test_filter_by_court(self):
        response = self.client.get(
            self.settlement_list_url(self.club), {"court": self.court.id}
        )
        self.assertEqual(self.list_ids(response), {self.first_settlement.id})

    def test_filter_by_period_from_and_period_to(self):
        period_from_response = self.client.get(
            self.settlement_list_url(self.club),
            {"period_from": self.time_at(14).isoformat()},
        )
        period_to_response = self.client.get(
            self.settlement_list_url(self.club),
            {"period_to": self.time_at(15).isoformat()},
        )
        self.assertEqual(
            self.list_ids(period_from_response), {self.second_settlement.id}
        )
        self.assertEqual(self.list_ids(period_to_response), {self.first_settlement.id})

    def test_filter_by_settled_by(self):
        creator_response = self.client.get(
            self.settlement_list_url(self.club),
            {"settled_by": self.creator.profile.id},
        )
        settler_response = self.client.get(
            self.settlement_list_url(self.club),
            {"settled_by": self.settler.profile.id},
        )
        self.assertEqual(self.list_ids(creator_response), {self.first_settlement.id})
        self.assertEqual(self.list_ids(settler_response), {self.second_settlement.id})

    def test_settled_by_filter_uses_profile_id(self):
        from apps.profiles.models import Profile

        for index in range(Profile.objects.count() + 1):
            self.create_user()
        actor_user = self.create_user()
        actor_profile = grant_staff_court(actor_user, self.court)
        settlement = self.create_settlement(
            self.club,
            court=self.court,
            settled_by=actor_profile,
        )
        self.assertNotEqual(actor_profile.id, actor_user.id)

        profile_response = self.client.get(
            self.settlement_list_url(self.club), {"settled_by": actor_profile.id}
        )
        account_only_user_id = self.create_user_id_without_profile(
            "settlement-settled-by-account-only"
        )
        user_id_response = self.client.get(
            self.settlement_list_url(self.club), {"settled_by": account_only_user_id}
        )
        self.assertEqual(self.list_ids(profile_response), {settlement.id})
        self.assertEqual(self.list_ids(user_id_response), set())

    def test_collected_by_filter_uses_transaction_creator_profile_id(self):
        from apps.profiles.models import Profile

        for index in range(Profile.objects.count() + 1):
            self.create_user()
        collector_user = self.create_user()
        collector_profile = grant_staff_court(collector_user, self.court)
        transaction_obj = self.create_transaction(
            self.create_booking(self.court),
            created_by=collector_profile,
        )
        settlement = self.create_settlement(
            self.club,
            court=self.court,
            settled_by=self.creator.profile,
        )
        SettlementTransaction.objects.create(
            settlement=settlement,
            transaction=transaction_obj,
            amount=transaction_obj.amount,
        )
        self.assertNotEqual(collector_profile.id, collector_user.id)

        profile_id_response = self.client.get(
            self.settlement_list_url(self.club),
            {"collected_by": collector_profile.id},
        )
        account_only_user_id = self.create_user_id_without_profile(
            "settlement-collected-by-account-only"
        )
        user_id_response = self.client.get(
            self.settlement_list_url(self.club),
            {"collected_by": account_only_user_id},
        )
        self.assertEqual(self.list_ids(profile_id_response), {settlement.id})
        self.assertEqual(self.list_ids(user_id_response), set())

    def test_filter_by_collected_by(self):
        staff_response = self.client.get(
            self.settlement_list_url(self.club),
            {"collected_by": self.staff.profile.id},
        )
        creator_response = self.client.get(
            self.settlement_list_url(self.club),
            {"collected_by": self.creator.profile.id},
        )
        self.assertEqual(self.list_ids(staff_response), {self.first_settlement.id})
        self.assertEqual(self.list_ids(creator_response), {self.second_settlement.id})

    def test_settlement_detail_includes_settled_by(self):
        response = self.client.get(
            self.settlement_detail_url(self.club, self.first_settlement)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["settled_by"], self.creator.profile.id)
        self.assertEqual(
            response.data["settled_by_name"], self.creator.get_display_name()
        )
        self.assertEqual(response.data["court_name"], self.court.name)

    def test_settled_by_name_uses_full_name_then_phone(self):
        self.settler.first_name = "Mohamed"
        self.settler.last_name = "Ahmed"
        self.settler.save(update_fields=["first_name", "last_name"])
        list_response = self.client.get(
            self.settlement_list_url(self.club),
            {"settled_by": self.settler.profile.id},
        )
        detail_response = self.client.get(
            self.settlement_detail_url(self.club, self.second_settlement)
        )
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            list_response.data["results"][0]["settled_by_name"], "Mohamed Ahmed"
        )
        self.assertEqual(detail_response.data["settled_by_name"], "Mohamed Ahmed")
        self.settler.first_name = ""
        self.settler.last_name = ""
        self.settler.save(update_fields=["first_name", "last_name"])
        phone_response = self.client.get(
            self.settlement_detail_url(self.club, self.second_settlement)
        )
        self.assertEqual(
            phone_response.data["settled_by_name"],
            self.settler.get_display_name(),
        )

    def test_filters_respect_club_access_and_ignore_club_query_param(self):
        response = self.client.get(
            self.settlement_list_url(self.club), {"club": self.other_club.id}
        )
        self.assertEqual(
            self.list_ids(response),
            {self.first_settlement.id, self.second_settlement.id},
        )
        self.assertNotIn(self.other_settlement.id, self.list_ids(response))

    def test_staff_filter_request_returns_own_settlements(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.settlement_list_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.list_ids(response), {self.first_settlement.id})

    def test_settlement_route_resolves_to_viewset(self):
        match = resolve("/api/v1/clubs/example-club/settlements/")
        self.assertIs(match.func.cls, SettlementViewSet)

    def test_settlement_viewset_uses_django_filter_backend(self):
        self.assertEqual(SettlementViewSet.filter_backends, (DjangoFilterBackend,))
        self.assertIs(SettlementViewSet.filterset_class, SettlementFilter)

    def test_settlement_viewset_does_not_manually_parse_filter_query_params(self):
        repo_root = Path(__file__).resolve().parents[2]
        view_source = (repo_root / "apps" / "settlements" / "views.py").read_text()
        self.assertNotIn("request.query_params.get", view_source)
        self.assertNotIn("parse_date", view_source)
        self.assertNotIn("parse_datetime", view_source)

    def test_settlement_viewset_uses_spine_v2_mixin(self):
        repo_root = Path(__file__).resolve().parents[2]
        view_source = (repo_root / "apps" / "settlements" / "views.py").read_text()
        self.assertIn("SlotyScopedResourceMixin", view_source)
        self.assertIn("SlotyBasePermission", view_source)
        self.assertNotIn("ClubScopedViewMixin", view_source)
        self.assertNotIn("Settlement.objects.filter", view_source)
        self.assertNotIn("scoped_settlements_queryset", view_source)

    def test_no_forbidden_role_or_permission_files_were_introduced(self):
        repo_root = Path(__file__).resolve().parents[2]
        user_fields = {field.name for field in User._meta.get_fields()}
        self.assertNotIn("role", user_fields)
        self.assertNotIn("club", user_fields)
        self.assertNotIn("court", user_fields)
        self.assertNotIn(
            "CourtStaffAssignment",
            (repo_root / "apps" / "courts" / "models.py").read_text(),
        )
        self.assertFalse(
            (repo_root / "apps" / "settlements" / "permissions.py").exists()
        )
        self.assertFalse(
            (repo_root / "apps" / "transactions" / "permissions.py").exists()
        )


class SettlementSeedSchemaTests(SettlementAPITestCase):

    def test_seed_demo_data_creates_settlement_examples_idempotently(self):
        call_command("seed_demo_data", verbosity=0)
        counts = {
            "settlements": Settlement.objects.count(),
            "lines": SettlementTransaction.objects.count(),
            "unsettled": Transaction.objects.filter(
                settlement_line__isnull=True
            ).count(),
        }
        call_command("seed_demo_data", verbosity=0)
        self.assertEqual(Settlement.objects.count(), counts["settlements"])
        self.assertEqual(SettlementTransaction.objects.count(), counts["lines"])
        self.assertEqual(
            Transaction.objects.filter(settlement_line__isnull=True).count(),
            counts["unsettled"],
        )
        self.assertTrue(Settlement.objects.filter(club__slug="testing").exists())
        self.assertTrue(
            Transaction.objects.filter(
                club__slug="testing",
                settlement_line__isnull=True,
                payment_reference__in=[
                    "TESTING-UNSETTLED-001",
                    "TESTING-UNSETTLED-002",
                ],
            ).exists()
        )

    def test_schema_and_docs_return_200_and_include_settlement_endpoints(self):
        schema_response = self.client.get(reverse("schema"))
        docs_response = self.client.get(reverse("swagger-ui"))
        schema = schema_response.content.decode()
        schema_doc = yaml.safe_load(schema)
        self.assertEqual(schema_response.status_code, status.HTTP_200_OK)
        self.assertEqual(docs_response.status_code, status.HTTP_200_OK)
        self.assertIn(
            "/api/v1/clubs/{club_slug}/settlements/unsettled-summary/", schema
        )
        self.assertIn("booking_customer_name", schema)
        self.assertIn("court_name", schema)
        self.assertIn("settled_by_name", schema)
        components = schema_doc["components"]["schemas"]
        preview_fields = components["SettlementPreviewResponse"]["properties"]
        summary_fields = components["SettlementUnsettledSummaryRow"]["properties"]
        self.assertIn("net_amount", preview_fields)
        self.assertIn("net_amount", summary_fields)
        self.assertIn("booking_payments", summary_fields)
        self.assertIn("booking_refunds", summary_fields)


class SettlementQueryScalingTests(SettlementAPITestCase):

    def setUp(self):
        self.platform_admin = self.create_platform_admin()
        self.club = self.create_club("Settlement Query Club", slug="settlement-query")
        self.court = self.create_court(self.club, "Settlement Query Court")
        self.client.force_authenticate(user=self.platform_admin)

    def add_preview_candidate(self, index):
        booking = self.create_booking(
            self.court,
            customer_name=f"Preview Customer {index}",
            customer_phone=f"+2010000090{index:02d}",
            start_time=self.time_at(8 + index % 10),
            end_time=self.time_at(9 + index % 10),
        )
        return self.create_transaction(
            booking,
            created_by=self.platform_admin.profile,
            payment_reference=f"PREVIEW-Q-{index}",
        )

    def test_settlement_list_query_count_does_not_grow_with_rows(self):
        self.create_settlement(self.club, court=self.court)
        with CaptureQueriesContext(connection) as first:
            first_response = self.client.get(self.settlement_list_url(self.club))
        for index in range(9):
            self.create_settlement(self.club, court=self.court, notes=f"extra-{index}")
        with CaptureQueriesContext(connection) as second:
            second_response = self.client.get(self.settlement_list_url(self.club))
        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        self.assertEqual(first_response.data["count"], 1)
        self.assertEqual(second_response.data["count"], 10)
        self.assertEqual(len(first), len(second))

    def test_settlement_preview_query_count_does_not_grow_with_candidates(self):
        self.add_preview_candidate(0)
        with CaptureQueriesContext(connection) as first:
            first_response = self.client.get(
                self.settlement_preview_url(self.club),
                {"collected_by": self.platform_admin.profile.id},
            )
        for index in range(1, 30):
            self.add_preview_candidate(index)
        with CaptureQueriesContext(connection) as second:
            second_response = self.client.get(
                self.settlement_preview_url(self.club),
                {"collected_by": self.platform_admin.profile.id},
            )
        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        self.assertEqual(first_response.data["transaction_count"], 1)
        self.assertEqual(second_response.data["transaction_count"], 30)
        self.assertEqual(len(first), len(second))

    def test_settlement_detail_query_count_does_not_grow_with_line_customer_fields(
        self,
    ):
        first_booking = self.create_booking(
            self.court, customer_name="First Customer", customer_phone="+201000009101"
        )
        first_transaction = self.create_transaction(
            first_booking,
            created_by=self.platform_admin.profile,
            payment_reference="DETAIL-Q-1",
        )
        first_settlement = self.create_settlement(
            self.club,
            court=self.court,
            settled_by=self.platform_admin.profile,
        )
        SettlementTransaction.objects.create(
            settlement=first_settlement,
            transaction=first_transaction,
            amount=first_transaction.amount,
        )
        with CaptureQueriesContext(connection) as first:
            first_response = self.client.get(
                self.settlement_detail_url(self.club, first_settlement)
            )
        many_settlement = self.create_settlement(
            self.club,
            court=self.court,
            settled_by=self.platform_admin.profile,
            notes="many-lines",
        )
        for index in range(12):
            booking = self.create_booking(
                self.court,
                customer_name=f"Customer {index}",
                customer_phone=f"+2010000092{index:02d}",
                start_time=self.time_at(8 + index % 10),
                end_time=self.time_at(9 + index % 10),
            )
            transaction_obj = self.create_transaction(
                booking,
                created_by=self.platform_admin.profile,
                payment_reference=f"DETAIL-Q-M-{index}",
            )
            SettlementTransaction.objects.create(
                settlement=many_settlement,
                transaction=transaction_obj,
                amount=transaction_obj.amount,
            )
        with CaptureQueriesContext(connection) as second:
            second_response = self.client.get(
                self.settlement_detail_url(self.club, many_settlement)
            )
        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(first_response.data["lines"]), 1)
        self.assertEqual(len(second_response.data["lines"]), 12)
        self.assertEqual(
            first_response.data["lines"][0]["booking_customer_name"], "First Customer"
        )
        self.assertEqual(len(first), len(second))


class SettlementUnsettledSummaryTests(SettlementAPITestCase):

    def setUp(self):
        self.platform_admin = self.create_platform_admin()
        self.owner = self.create_user(first_name="Owner", last_name="One")
        self.staff = self.create_user(first_name="Mohamed", last_name="Ahmed")
        self.other_staff = self.create_user(first_name="Ahmed", last_name="Ali")
        self.club = self.create_club("Summary Club", slug="unsettled-summary")
        self.other_club = self.create_club("Other Summary Club", slug="other-unsettled")
        self.court = self.create_court(self.club, "Summary Court")
        self.other_court = self.create_court(self.other_club, "Other Summary Court")
        grant_owner_club(self.owner, self.club)
        grant_staff_court(self.staff, self.court)
        grant_staff_court(self.other_staff, self.court)
        self.booking = self.create_booking(
            self.court, customer_name="Summary Customer", customer_phone="+201012345678"
        )
        self.staff_cash = self.create_transaction(
            self.booking,
            amount=Decimal("800.00"),
            payment_method=Transaction.PaymentMethod.CASH,
            created=self.time_at(11),
            created_by=self.staff.profile,
            payment_reference="SUM-CASH",
        )
        self.staff_wallet = self.create_transaction(
            self.booking,
            amount=Decimal("450.00"),
            payment_method=Transaction.PaymentMethod.DIGITAL_WALLET,
            created=self.time_at(12),
            created_by=self.staff.profile,
            payment_reference="SUM-WALLET",
        )
        self.staff_refund = self.create_transaction(
            self.booking,
            amount=Decimal("-100.00"),
            transaction_type=Transaction.Type.REFUND,
            created=self.time_at(13),
            created_by=self.staff.profile,
            payment_reference="SUM-REFUND",
        )
        self.other_staff_tx = self.create_transaction(
            self.booking,
            amount=Decimal("200.00"),
            created=self.time_at(14),
            created_by=self.other_staff.profile,
            payment_reference="SUM-OTHER-STAFF",
        )
        self.owner_tx = self.create_transaction(
            self.booking,
            amount=Decimal("500.00"),
            created=self.time_at(15),
            created_by=self.owner.profile,
            payment_reference="SUM-OWNER",
        )
        other_booking = self.create_booking(
            self.other_court, customer_phone="+201000009999"
        )
        self.create_transaction(
            other_booking,
            amount=Decimal("999.00"),
            created_by=self.owner.profile,
            payment_reference="SUM-OTHER-CLUB",
        )

    def test_owner_sees_grouped_unsettled_collectors_with_signed_totals(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(self.settlement_unsettled_summary_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        by_id = {row["collected_by"]: row for row in response.data["results"]}
        self.assertEqual(
            set(by_id),
            {self.staff.profile.id, self.other_staff.profile.id, self.owner.profile.id},
        )
        staff_row = by_id[self.staff.profile.id]
        self.assertEqual(staff_row["collected_by_name"], "Mohamed Ahmed")
        self.assertEqual(staff_row["transaction_count"], 3)
        self.assertEqual(staff_row["booking_payments"], "1250.00")
        self.assertEqual(staff_row["booking_refunds"], "-100.00")
        self.assertEqual(staff_row["total_amount"], "1150.00")
        self.assertEqual(staff_row["totals_by_payment_method"]["CASH"], "700.00")
        self.assertEqual(
            staff_row["totals_by_payment_method"]["DIGITAL_WALLET"], "450.00"
        )
        self.assertEqual(staff_row["totals_by_payment_method"]["BANK_TRANSFER"], "0.00")
        self.assertEqual(staff_row["totals_by_payment_method"]["OTHER"], "0.00")
        self.assertFalse(staff_row["is_self"])
        self.assertTrue(staff_row["can_approve"])
        period_start = staff_row["period_start"]
        if isinstance(period_start, str):
            period_start = parse_datetime(period_start)
        self.assertEqual(period_start, self.staff_cash.created)
        period_end = staff_row["period_end"]
        if isinstance(period_end, str):
            period_end = parse_datetime(period_end)
        self.assertEqual(period_end, self.staff_refund.created)
        owner_row = by_id[self.owner.profile.id]
        self.assertTrue(owner_row["is_self"])
        self.assertTrue(owner_row["can_approve"])

    def test_summary_matches_the_trusted_preview_calculation(self):
        self.client.force_authenticate(user=self.owner)
        preview = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff.profile.id},
        )
        summary = self.client.get(
            self.settlement_unsettled_summary_url(self.club),
            {"collected_by": self.staff.profile.id},
        )
        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        self.assertEqual(summary.status_code, status.HTTP_200_OK)
        summary_row = summary.data["results"][0]
        for field in (
            "period_start",
            "period_end",
            "transaction_count",
            "total_amount",
            "net_amount",
            "booking_payments",
            "booking_refunds",
            "totals_by_payment_method",
        ):
            self.assertEqual(summary_row[field], preview.data[field])

    def test_summary_court_input_does_not_narrow_club_wide_custody(self):
        second_court = self.create_court(self.club, "Second Summary Court")
        second_booking = self.create_booking(
            second_court,
            customer_name="Cross Court Summary Customer",
            customer_phone="+201012345679",
        )
        cross_court_transaction = self.create_transaction(
            second_booking,
            amount=Decimal("50.00"),
            created=self.time_at(16),
            created_by=self.staff.profile,
            payment_reference="SUM-CROSS-COURT",
        )
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(
            self.settlement_unsettled_summary_url(self.club),
            {
                "collected_by": self.staff.profile.id,
                "court": self.court.id,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        staff_row = response.data["results"][0]
        self.assertEqual(staff_row["transaction_count"], 4)
        self.assertEqual(staff_row["total_amount"], "1200.00")
        period_end = staff_row["period_end"]
        if isinstance(period_end, str):
            period_end = parse_datetime(period_end)
        self.assertEqual(period_end, cross_court_transaction.created)

    def test_old_unsettled_transaction_remains_visible_days_later(self):
        old_created = timezone.now() - timedelta(days=4)
        Transaction.objects.filter(pk=self.staff_cash.pk).update(created=old_created)
        self.staff_cash.refresh_from_db()
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(self.settlement_unsettled_summary_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        staff_row = next(
            (
                row
                for row in response.data["results"]
                if row["collected_by"] == self.staff.profile.id
            )
        )
        self.assertEqual(staff_row["total_amount"], "1150.00")
        self.assertEqual(staff_row["transaction_count"], 3)

    def test_zero_net_collector_remains_visible_but_zero_candidate_collector_does_not(
        self,
    ):
        zero_net_collector = self.create_user()
        no_candidates_collector = self.create_user()
        for collector in (zero_net_collector, no_candidates_collector):
            grant_staff_court(collector, self.court)
        self.create_transaction(
            self.booking,
            amount=Decimal("100.00"),
            payment_method=Transaction.PaymentMethod.CASH,
            created_by=zero_net_collector.profile,
            payment_reference="SUM-ZERO-PAYMENT",
        )
        self.create_transaction(
            self.booking,
            transaction_type=Transaction.Type.REFUND,
            amount=Decimal("-100.00"),
            payment_method=Transaction.PaymentMethod.DIGITAL_WALLET,
            created_by=zero_net_collector.profile,
            payment_reference="SUM-ZERO-REFUND",
        )
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(self.settlement_unsettled_summary_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        by_id = {row["collected_by"]: row for row in response.data["results"]}
        self.assertIn(zero_net_collector.profile.id, by_id)
        self.assertEqual(by_id[zero_net_collector.profile.id]["transaction_count"], 2)
        self.assertEqual(by_id[zero_net_collector.profile.id]["net_amount"], "0.00")
        self.assertEqual(
            by_id[zero_net_collector.profile.id]["totals_by_payment_method"]["CASH"],
            "100.00",
        )
        self.assertEqual(
            by_id[zero_net_collector.profile.id]["totals_by_payment_method"][
                "DIGITAL_WALLET"
            ],
            "-100.00",
        )
        self.assertNotIn(no_candidates_collector.profile.id, by_id)
        empty = self.client.get(
            self.settlement_unsettled_summary_url(self.club),
            {"collected_by": no_candidates_collector.profile.id},
        )
        self.assertEqual(empty.status_code, status.HTTP_200_OK)
        self.assertEqual(empty.data["results"], [])

    def test_user_filter_validates_access_and_club(self):
        self.client.force_authenticate(user=self.owner)
        filtered = self.client.get(
            self.settlement_unsettled_summary_url(self.club),
            {"collected_by": self.staff.profile.id},
        )
        self.assertEqual(filtered.status_code, status.HTTP_200_OK)
        self.assertEqual(len(filtered.data["results"]), 1)
        self.assertEqual(
            filtered.data["results"][0]["collected_by"], self.staff.profile.id
        )
        outsider = self.create_user()
        grant_staff_court(outsider, self.other_court)
        other_club = self.client.get(
            self.settlement_unsettled_summary_url(self.club),
            {"collected_by": outsider.profile.id},
        )
        self.assertEqual(other_club.status_code, status.HTTP_400_BAD_REQUEST)
        self.client.force_authenticate(user=self.staff)
        owner_money = self.client.get(
            self.settlement_unsettled_summary_url(self.club),
            {"collected_by": self.owner.profile.id},
        )
        self.assertEqual(owner_money.status_code, status.HTTP_403_FORBIDDEN)

    def test_does_not_create_settlements_or_duplicate_mutation_routes(self):
        before = Settlement.objects.count()
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(self.settlement_unsettled_summary_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(Settlement.objects.count(), before)
        repo_root = Path(__file__).resolve().parents[2]
        urls_source = (repo_root / "apps" / "settlements" / "urls.py").read_text()
        self.assertIn("unsettled-summary", urls_source)
        self.assertNotIn("receive-money", urls_source)
        self.assertNotIn("approve-custody", urls_source)


class SettlementUnsettledSummaryQueryScalingTests(SettlementAPITestCase):

    def setUp(self):
        self.platform_admin = self.create_platform_admin()
        self.club = self.create_club("Summary Query Club", slug="summary-query")
        self.court = self.create_court(self.club, "Summary Query Court")
        self.client.force_authenticate(user=self.platform_admin)

    def add_collector(self, index):
        user = self.create_user(first_name="Collector", last_name=str(index))
        collector_profile = grant_staff_court(user, self.court)
        booking = self.create_booking(
            self.court,
            customer_phone=f"+2010000081{index:02d}",
            start_time=self.time_at(8 + index % 10),
            end_time=self.time_at(9 + index % 10),
        )
        self.create_transaction(
            booking,
            created_by=collector_profile,
            payment_reference=f"SUM-SCALE-{index}",
        )
        return collector_profile

    def test_query_count_does_not_grow_per_collector(self):
        self.add_collector(0)
        with CaptureQueriesContext(connection) as first:
            first_response = self.client.get(
                self.settlement_unsettled_summary_url(self.club)
            )
        for index in range(1, 30):
            self.add_collector(index)
        with CaptureQueriesContext(connection) as second:
            second_response = self.client.get(
                self.settlement_unsettled_summary_url(self.club)
            )
        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(first_response.data["results"]), 1)
        self.assertEqual(len(second_response.data["results"]), 30)
        self.assertLessEqual(len(second) - len(first), 2)
        self.assertLess(len(second), len(first) + 30)


class FinancialCustodyDomainInvariantsTests(SettlementAPITestCase):
    """
    Comprehensive tests for the Financial Custody Domain Spine:
    Financial Scope = Club + optional Collector, NOT Court.
    """

    def setUp(self):
        self.club = self.create_club("Financial Spine Club", slug="financial-spine")
        self.other_club = self.create_club(
            "Other Financial Club", slug="other-financial"
        )
        self.court_a = self.create_court(self.club, "Court A")
        self.court_b = self.create_court(self.club, "Court B")
        self.court_c = self.create_court(self.club, "Court C")
        self.other_club_court = self.create_court(self.other_club, "Other Club Court")
        self.owner = self.create_user()
        self.staff_a = self.create_user()
        self.staff_b = self.create_user()
        self.other_club_staff = self.create_user()
        grant_owner_club(self.owner, self.club)
        grant_staff_court(self.staff_a, self.court_a)
        grant_staff_court(self.staff_b, self.court_b)
        grant_staff_court(self.other_club_staff, self.other_club_court)
        self.booking_a = self.create_booking(
            self.court_a, customer_name="Booking Court A"
        )
        self.booking_b = self.create_booking(
            self.court_b, customer_name="Booking Court B"
        )
        self.booking_c = self.create_booking(
            self.court_c, customer_name="Booking Court C"
        )
        self.other_club_booking = self.create_booking(
            self.other_club_court, customer_name="Other Club Booking"
        )
        self.t1 = self.create_transaction(
            self.booking_a,
            amount=Decimal("100.00"),
            created_by=self.staff_a.profile,
            payment_reference="SPINE-T1",
        )
        self.t2 = self.create_transaction(
            self.booking_b,
            amount=Decimal("150.00"),
            created_by=self.staff_a.profile,
            payment_reference="SPINE-T2",
        )
        self.t3 = self.create_transaction(
            self.booking_c,
            amount=Decimal("200.00"),
            created_by=self.staff_a.profile,
            payment_reference="SPINE-T3",
        )
        self.t_staff_b = self.create_transaction(
            self.booking_b,
            amount=Decimal("300.00"),
            created_by=self.staff_b.profile,
            payment_reference="SPINE-STAFF-B",
        )
        self.t_other_club = self.create_transaction(
            self.other_club_booking,
            amount=Decimal("500.00"),
            created_by=self.other_club_staff.profile,
            payment_reference="SPINE-OTHER-CLUB",
        )

    def test_1_staff_self_preview_includes_transactions_across_all_courts(self):
        """
        Staff self-preview must include all transactions collected by Staff
        in this Club, across all courts.
        """
        self.client.force_authenticate(user=self.staff_a)
        response = self.client.get(self.settlement_preview_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["transaction_count"], 3)
        self.assertEqual(response.data["total_amount"], "450.00")
        self.assertEqual(response.data["net_amount"], "450.00")
        transaction_ids = {tx["id"] for tx in response.data["transactions"]}
        self.assertEqual(transaction_ids, {self.t1.id, self.t2.id, self.t3.id})

    def test_2_owner_preview_matches_staff_self_preview_exactly(self):
        """
        Owner previewing Staff A must resolve to the exact same transaction set
        and net_amount as Staff A self-preview.
        """
        self.client.force_authenticate(user=self.staff_a)
        staff_preview = self.client.get(self.settlement_preview_url(self.club))
        self.client.force_authenticate(user=self.owner)
        owner_preview = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff_a.profile.id},
        )
        self.assertEqual(staff_preview.status_code, status.HTTP_200_OK)
        self.assertEqual(owner_preview.status_code, status.HTTP_200_OK)
        self.assertEqual(
            staff_preview.data["transaction_count"],
            owner_preview.data["transaction_count"],
        )
        self.assertEqual(
            staff_preview.data["net_amount"], owner_preview.data["net_amount"]
        )
        self.assertEqual(
            {tx["id"] for tx in staff_preview.data["transactions"]},
            {tx["id"] for tx in owner_preview.data["transactions"]},
        )

    def test_4_collector_isolation(self):
        """Staff A preview must not receive transactions collected by Staff B."""
        self.client.force_authenticate(user=self.staff_a)
        preview_a = self.client.get(self.settlement_preview_url(self.club))
        self.assertEqual(preview_a.status_code, status.HTTP_200_OK)
        ids_a = {tx["id"] for tx in preview_a.data["transactions"]}
        self.assertNotIn(self.t_staff_b.id, ids_a)
        self.client.force_authenticate(user=self.staff_b)
        preview_b = self.client.get(self.settlement_preview_url(self.club))
        self.assertEqual(preview_b.status_code, status.HTTP_200_OK)
        ids_b = {tx["id"] for tx in preview_b.data["transactions"]}
        self.assertEqual(ids_b, {self.t_staff_b.id})

    def test_5_club_isolation(self):
        """Transactions from another Club must never appear in Current Custody."""
        self.client.force_authenticate(user=self.owner)
        preview = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff_a.profile.id},
        )
        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        ids = {tx["id"] for tx in preview.data["transactions"]}
        self.assertNotIn(self.t_other_club.id, ids)
        from apps.settlements import services

        club_calc = services.preview(club=self.club, collected_by=None)
        club_txs = {t["id"] for t in club_calc["transactions"]}
        self.assertNotIn(self.t_other_club.id, club_txs)

    def test_6_no_collector_includes_all_eligible_unsettled_transactions_in_club(self):
        """
        collected_by=None must include all eligible unsettled transactions in the
        scoped Club across all courts.
        """
        from apps.settlements import services

        club_calc = services.preview(club=self.club, collected_by=None)
        all_club_unsettled = {t["id"] for t in club_calc["transactions"]}
        self.assertEqual(
            all_club_unsettled, {self.t1.id, self.t2.id, self.t3.id, self.t_staff_b.id}
        )
        self.assertEqual(club_calc["transaction_count"], 4)
        self.assertEqual(club_calc["net_amount"], Decimal("750.00"))

    def test_7_settlement_mutation_consumes_same_candidate_source_as_preview(self):
        """
        Settlement create consumes the exact same eligible transactions as
        preview.
        """
        self.client.force_authenticate(user=self.owner)
        preview = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff_a.profile.id},
        )
        preview_ids = {tx["id"] for tx in preview.data["transactions"]}
        self.assertEqual(preview_ids, {self.t1.id, self.t2.id, self.t3.id})
        create_response = self.client.post(
            self.settlement_list_url(self.club),
            {"collected_by": self.staff_a.profile.id},
            format="json",
        )
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)
        settlement_obj = Settlement.objects.get(pk=create_response.data["id"])
        settled_ids = set(settlement_obj.lines.values_list("transaction_id", flat=True))
        self.assertEqual(settled_ids, preview_ids)
        self.assertEqual(settlement_obj.total_amount, Decimal("450.00"))

    def test_8_transaction_listing_is_club_scoped_for_staff(self):
        """
        Staff A can list their transactions across the club's courts.

        The staff collector restriction remains in place, so another staff
        member's transaction is not exposed.
        """
        self.client.force_authenticate(user=self.staff_a)
        transactions_url = reverse(
            "club-transaction-list", kwargs={"club_slug": self.club.slug}
        )
        response = self.client.get(transactions_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        accessible_tx_ids = {row["id"] for row in response.data["results"]}
        self.assertIn(self.t1.id, accessible_tx_ids)
        self.assertIn(self.t2.id, accessible_tx_ids)
        self.assertIn(self.t3.id, accessible_tx_ids)
        self.assertNotIn(self.t_staff_b.id, accessible_tx_ids)

    def test_9_no_court_restriction_in_custody(self):
        """
        Current custody for a collector contains transactions across multiple
        courts even if court is provided.
        """
        self.client.force_authenticate(user=self.owner)
        preview = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff_a.profile.id, "court": self.court_a.id},
        )
        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        tx_ids = {tx["id"] for tx in preview.data["transactions"]}
        self.assertEqual(tx_ids, {self.t1.id, self.t2.id, self.t3.id})
        self.assertEqual(preview.data["transaction_count"], 3)
        self.assertEqual(preview.data["total_amount"], "450.00")

    def test_10_preview_is_strictly_side_effect_free(self):
        """
        Preview must not create Settlements, SettlementTransactions, or mutate
        financial state.
        """
        settlements_count_before = Settlement.objects.count()
        lines_count_before = SettlementTransaction.objects.count()
        booking_statuses_before = {b.id: b.status for b in Booking.objects.all()}
        self.client.force_authenticate(user=self.staff_a)
        response = self.client.get(self.settlement_preview_url(self.club))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(Settlement.objects.count(), settlements_count_before)
        self.assertEqual(SettlementTransaction.objects.count(), lines_count_before)
        for booking in Booking.objects.all():
            self.assertEqual(booking.status, booking_statuses_before[booking.id])
        self.assertFalse(
            Transaction.objects.filter(
                id__in=[self.t1.id, self.t2.id, self.t3.id],
                settlement_line__isnull=False,
            ).exists()
        )

    def test_11_repeated_preview_consistency(self):
        """
        Two successive previews with no intervening mutations must return
        identical transaction sets and net amounts.
        """
        self.client.force_authenticate(user=self.owner)
        preview_1 = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff_a.profile.id},
        )
        preview_2 = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff_a.profile.id},
        )
        self.assertEqual(preview_1.status_code, status.HTTP_200_OK)
        self.assertEqual(preview_2.status_code, status.HTTP_200_OK)
        self.assertEqual(
            preview_1.data["transaction_count"], preview_2.data["transaction_count"]
        )
        self.assertEqual(preview_1.data["net_amount"], preview_2.data["net_amount"])
        self.assertEqual(
            {tx["id"] for tx in preview_1.data["transactions"]},
            {tx["id"] for tx in preview_2.data["transactions"]},
        )


class SettlementProfileFirstContractTests(SettlementAPITestCase):
    """
    Contract tests verifying Profile-first settlement custody and simplification:
    - Transaction.created_by = staff.profile
    - Settlement.settled_by = owner.profile
    - AuditLog.actor = owner.profile
    - Preview / create parity
    - RequestAccessContext has no user property
    - RequestAccessContext exposes the resolved Profile as its business identity
    """

    def setUp(self):
        self.owner = self.create_user()
        self.staff = self.create_user()
        self.club = self.create_club("Contract Club", slug="contract-club")
        self.court = self.create_court(self.club, "Contract Court")
        grant_owner_club(self.owner, self.club)
        grant_staff_court(self.staff, self.court)
        self.booking = self.create_booking(
            self.court, customer_name="Profile Contract Customer"
        )
        self.tx1 = self.create_transaction(
            self.booking,
            amount=Decimal("200.00"),
            payment_method=Transaction.PaymentMethod.CASH,
            created_by=self.staff.profile,
            payment_reference="CONTRACT-TX-1",
        )
        self.tx2 = self.create_transaction(
            self.booking,
            amount=Decimal("150.00"),
            payment_method=Transaction.PaymentMethod.DIGITAL_WALLET,
            created_by=self.staff.profile,
            payment_reference="CONTRACT-TX-2",
        )

    def test_staff_collected_and_owner_settled_profile_custody_and_audit(self):
        self.assertEqual(self.tx1.created_by, self.staff.profile)
        self.assertEqual(self.tx2.created_by, self.staff.profile)

        self.client.force_authenticate(user=self.owner)
        preview_res = self.client.get(
            self.settlement_preview_url(self.club),
            {"collected_by": self.staff.profile.id},
        )
        self.assertEqual(preview_res.status_code, status.HTTP_200_OK)
        self.assertEqual(preview_res.data["collected_by"], self.staff.profile.id)
        self.assertEqual(preview_res.data["transaction_count"], 2)
        self.assertEqual(preview_res.data["total_amount"], "350.00")
        self.assertEqual(preview_res.data["net_amount"], "350.00")
        preview_tx_ids = {t["id"] for t in preview_res.data["transactions"]}
        self.assertEqual(preview_tx_ids, {self.tx1.id, self.tx2.id})

        create_res = self.client.post(
            self.settlement_list_url(self.club),
            {"collected_by": self.staff.profile.id, "notes": "Contract settlement"},
            format="json",
        )
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(create_res.data["settled_by"], self.owner.profile.id)
        self.assertEqual(create_res.data["total_amount"], "350.00")
        self.assertEqual(create_res.data["transaction_count"], 2)

        settlement = Settlement.objects.get(pk=create_res.data["id"])
        self.assertEqual(settlement.settled_by, self.owner.profile)
        settled_tx_ids = set(settlement.lines.values_list("transaction_id", flat=True))
        self.assertEqual(settled_tx_ids, preview_tx_ids)

        audit_log = AuditLog.objects.filter(
            action=AuditLog.Action.SETTLEMENT_CREATED,
            entity_type="Settlement",
            entity_id=settlement.id,
        ).first()
        self.assertIsNotNone(audit_log)
        self.assertEqual(audit_log.actor, self.owner.profile)

    def test_request_access_context_has_no_user_property(self):
        from apps.common.authorization.context import RequestAccessContext

        self.assertFalse(hasattr(RequestAccessContext, "user"))
