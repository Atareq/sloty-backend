import re
from datetime import datetime, time, timedelta

from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from apps.bookings.models import Booking
from apps.courts.models import Court
from apps.dashboard.authorization import can_access_court
from apps.profiles.models import Profile
from apps.transactions.models import Transaction


def make_aware_if_needed(value):
    if timezone.is_naive(value):
        return timezone.make_aware(value, timezone.get_current_timezone())
    return value


def day_bounds(date_value):
    start = datetime.combine(date_value, time.min)
    end = start + timedelta(days=1)
    return (
        timezone.make_aware(start, timezone.get_current_timezone()),
        timezone.make_aware(end, timezone.get_current_timezone()),
    )


def parse_query_datetime(value, *, field_name, date_is_end=False):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return make_aware_if_needed(value)

    raw_value = str(value)
    parsed_date = parse_date(raw_value)
    if parsed_date is not None and "T" not in raw_value and " " not in raw_value:
        start, end = day_bounds(parsed_date)
        return end if date_is_end else start

    parsed_datetime = parse_datetime(raw_value)
    if parsed_datetime is not None:
        return make_aware_if_needed(parsed_datetime)

    parsed_date = parse_date(raw_value)
    if parsed_date is not None:
        start, end = day_bounds(parsed_date)
        return end if date_is_end else start

    raise serializers.ValidationError(
        {field_name: "Enter a valid ISO datetime or YYYY-MM-DD date."}
    )


def today_bounds():
    return day_bounds(timezone.localdate())


def month_start():
    today = timezone.localdate()
    return timezone.make_aware(
        datetime.combine(today.replace(day=1), time.min),
        timezone.get_current_timezone(),
    )


class AccessScopedCourtMixin:
    def validate_court_access(self, court):
        access = self.context.get("access_context") or self.context.get("club_access")
        if court is None:
            return None
        if not can_access_court(access, court):
            raise PermissionDenied("You cannot access this court.")
        return court


class AvailabilityQuerySerializer(serializers.Serializer):
    date = serializers.DateField(required=True)


class PublicCourtSearchQuerySerializer(serializers.Serializer):
    court_id = serializers.IntegerField(required=False, min_value=1)
    date = serializers.DateField(required=False)
    times = serializers.CharField(required=False, allow_blank=False)
    # true = only Courts players can book online.
    player_booking = serializers.BooleanField(required=False, default=False)

    def validate_date(self, value):
        today = timezone.localdate()
        if value < today or value > today + timedelta(days=30):
            raise serializers.ValidationError(
                "Date must be between today and 30 days from today."
            )
        return value

    def validate_times(self, value):
        times = value.split(",")
        if len(times) > 5 or any(
            not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", item) for item in times
        ):
            raise serializers.ValidationError(
                "times must contain at most five HH:MM values."
            )
        if len(set(times)) != len(times):
            raise serializers.ValidationError("times must not contain duplicates.")
        return sorted(times)

    def validate(self, attrs):
        if attrs.get("times") and not attrs.get("date"):
            raise serializers.ValidationError({"times": "times requires a date."})
        return attrs


class CalendarQuerySerializer(AccessScopedCourtMixin, serializers.Serializer):
    date = serializers.DateField(required=False)
    date_from = serializers.CharField(required=False, allow_blank=True)
    date_to = serializers.CharField(required=False, allow_blank=True)
    court = serializers.PrimaryKeyRelatedField(
        queryset=Court.objects.all(),
        required=False,
        allow_null=True,
    )
    status = serializers.ChoiceField(
        choices=Booking.Status.choices,
        required=False,
        allow_blank=True,
    )

    def validate(self, attrs):
        if attrs.get("date"):
            attrs["date_from"], attrs["date_to"] = day_bounds(attrs["date"])
        elif not attrs.get("date_from") and not attrs.get("date_to"):
            attrs["date_from"], attrs["date_to"] = today_bounds()
        else:
            if not attrs.get("date_from") or not attrs.get("date_to"):
                raise serializers.ValidationError(
                    "date_from and date_to must be supplied together."
                )
            attrs["date_from"] = parse_query_datetime(
                attrs["date_from"],
                field_name="date_from",
            )
            attrs["date_to"] = parse_query_datetime(
                attrs["date_to"],
                field_name="date_to",
                date_is_end=True,
            )

        if attrs["date_from"] >= attrs["date_to"]:
            raise serializers.ValidationError(
                {"date_to": "date_to must be after date_from."}
            )
        attrs["court"] = self.validate_court_access(attrs.get("court"))
        if attrs.get("status") == "":
            attrs["status"] = None
        return attrs


class DashboardOverviewQuerySerializer(AccessScopedCourtMixin, serializers.Serializer):
    date_from = serializers.CharField(required=False, allow_blank=True)
    date_to = serializers.CharField(required=False, allow_blank=True)
    court = serializers.PrimaryKeyRelatedField(
        queryset=Court.objects.all(),
        required=False,
        allow_null=True,
    )

    def validate(self, attrs):
        default_start, default_end = today_bounds()
        attrs["date_from"] = (
            parse_query_datetime(
                attrs.get("date_from"),
                field_name="date_from",
            )
            or default_start
        )
        attrs["date_to"] = (
            parse_query_datetime(
                attrs.get("date_to"),
                field_name="date_to",
                date_is_end=True,
            )
            or default_end
        )
        if attrs["date_from"] >= attrs["date_to"]:
            raise serializers.ValidationError(
                {"date_to": "date_to must be after date_from."}
            )
        attrs["court"] = self.validate_court_access(attrs.get("court"))
        return attrs


class DashboardSummaryQuerySerializer(AccessScopedCourtMixin, serializers.Serializer):
    SETTLEMENT_STATUS_CHOICES = ("unsettled", "settled")

    date = serializers.DateField(required=False)
    date_from = serializers.CharField(required=False, allow_blank=True)
    date_to = serializers.CharField(required=False, allow_blank=True)
    court = serializers.PrimaryKeyRelatedField(
        queryset=Court.objects.all(),
        required=False,
        allow_null=True,
    )
    collected_by = serializers.PrimaryKeyRelatedField(
        queryset=Profile.objects.all(),
        required=False,
        allow_null=True,
        help_text="Collector Profile ID from Transaction.created_by.",
    )
    payment_method = serializers.ChoiceField(
        choices=Transaction.PaymentMethod.choices,
        required=False,
        allow_blank=True,
        help_text=(
            "Filters period transaction activity only; it does not change "
            "all-method current custody."
        ),
    )
    settlement_status = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Filters period transaction activity only; current custody is "
            "always inherently unsettled."
        ),
    )

    def validate(self, attrs):
        has_date = bool(attrs.get("date"))
        has_date_from = bool(attrs.get("date_from"))
        has_date_to = bool(attrs.get("date_to"))

        if has_date and (has_date_from or has_date_to):
            raise serializers.ValidationError(
                "date cannot be combined with date_from or date_to."
            )

        if has_date:
            attrs["date_from"], attrs["date_to"] = day_bounds(attrs["date"])
        elif has_date_from or has_date_to:
            if not has_date_from or not has_date_to:
                raise serializers.ValidationError(
                    "date_from and date_to must be supplied together."
                )
            attrs["date_from"] = parse_query_datetime(
                attrs["date_from"],
                field_name="date_from",
            )
            attrs["date_to"] = parse_query_datetime(
                attrs["date_to"],
                field_name="date_to",
                date_is_end=True,
            )
        else:
            attrs["date_from"], attrs["date_to"] = today_bounds()

        if attrs["date_from"] >= attrs["date_to"]:
            raise serializers.ValidationError(
                {"date_to": "date_to must be after date_from."}
            )
        attrs["court"] = self.validate_court_access(attrs.get("court"))
        if attrs.get("payment_method") == "":
            attrs["payment_method"] = None
        if attrs.get("settlement_status") == "":
            attrs["settlement_status"] = None
        elif attrs.get("settlement_status") not in (
            None,
            *self.SETTLEMENT_STATUS_CHOICES,
        ):
            raise serializers.ValidationError(
                {
                    "settlement_status": [
                        serializers.ErrorDetail(
                            "Invalid settlement status value.",
                            code="INVALID_SETTLEMENT_STATUS",
                        )
                    ]
                }
            )
        return attrs


class RevenueQuerySerializer(AccessScopedCourtMixin, serializers.Serializer):
    date_from = serializers.CharField(required=False, allow_blank=True)
    date_to = serializers.CharField(required=False, allow_blank=True)
    group_by = serializers.ChoiceField(
        choices=("day", "week", "month"),
        required=False,
        default="day",
    )
    court = serializers.PrimaryKeyRelatedField(
        queryset=Court.objects.all(),
        required=False,
        allow_null=True,
    )
    payment_method = serializers.ChoiceField(
        choices=Transaction.PaymentMethod.choices,
        required=False,
        allow_blank=True,
    )

    def validate(self, attrs):
        _, default_end = today_bounds()
        attrs["date_from"] = (
            parse_query_datetime(
                attrs.get("date_from"),
                field_name="date_from",
            )
            or month_start()
        )
        attrs["date_to"] = (
            parse_query_datetime(
                attrs.get("date_to"),
                field_name="date_to",
                date_is_end=True,
            )
            or default_end
        )
        if attrs["date_from"] >= attrs["date_to"]:
            raise serializers.ValidationError(
                {"date_to": "date_to must be after date_from."}
            )
        attrs["court"] = self.validate_court_access(attrs.get("court"))
        if attrs.get("payment_method") == "":
            attrs["payment_method"] = None
        return attrs


class CourtUtilizationQuerySerializer(serializers.Serializer):
    date_from = serializers.CharField(required=False, allow_blank=True)
    date_to = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        default_start, default_end = today_bounds()
        attrs["date_from"] = (
            parse_query_datetime(
                attrs.get("date_from"),
                field_name="date_from",
            )
            or default_start
        )
        attrs["date_to"] = (
            parse_query_datetime(
                attrs.get("date_to"),
                field_name="date_to",
                date_is_end=True,
            )
            or default_end
        )
        if attrs["date_from"] >= attrs["date_to"]:
            raise serializers.ValidationError(
                {"date_to": "date_to must be after date_from."}
            )
        return attrs


class AvailabilityClubSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    slug = serializers.CharField()
    name = serializers.CharField()


class AvailabilityCourtSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class AvailabilitySlotSerializer(serializers.Serializer):
    start_time = serializers.DateTimeField()
    end_time = serializers.DateTimeField()
    is_available = serializers.BooleanField()
    available = serializers.BooleanField()
    blocking_booking = serializers.IntegerField(allow_null=True)
    blocking_status = serializers.CharField(allow_null=True)
    hold_expires_at = serializers.DateTimeField(allow_null=True)


class AvailabilityResponseSerializer(serializers.Serializer):
    club = AvailabilityClubSerializer()
    court = AvailabilityCourtSerializer()
    date = serializers.DateField()
    is_closed = serializers.BooleanField()
    opens_at = serializers.TimeField(allow_null=True)
    closes_at = serializers.TimeField(allow_null=True)
    slot_duration_minutes = serializers.IntegerField()
    slots = AvailabilitySlotSerializer(many=True)


class PublicAvailabilitySlotSerializer(serializers.Serializer):
    start_time = serializers.DateTimeField()
    end_time = serializers.DateTimeField()
    availability = serializers.ChoiceField(
        choices=("AVAILABLE", "UNAVAILABLE", "PENDING_REVIEW")
    )
    # Filled only when the court accepts player bookings (player_booking != null).
    price = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)


class PublicAvailabilityClubSerializer(AvailabilityClubSerializer):
    phone_number = serializers.CharField(allow_null=True)


class PublicPaymentMethodSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    method_type = serializers.ChoiceField(choices=("INSTAPAY", "VODAFONE_CASH"))
    receiver_number = serializers.CharField()
    receiver_name = serializers.CharField()
    payment_link = serializers.CharField(allow_blank=True)


class PublicPlayerBookingSerializer(serializers.Serializer):
    deposit_amount = serializers.DecimalField(max_digits=10, decimal_places=2)
    payment_methods = PublicPaymentMethodSerializer(many=True)


class PublicAvailabilityCourtSerializer(AvailabilityCourtSerializer):
    # NATURAL_GRASS / ARTIFICIAL_GRASS; null until the owner sets it.
    surface_type = serializers.ChoiceField(
        choices=("NATURAL_GRASS", "ARTIFICIAL_GRASS"), allow_null=True
    )
    # Total players on the pitch: 10 = 5-a-side, 12 = 6-a-side, 14 = 7-a-side.
    players_count = serializers.IntegerField(min_value=1)
    # Owner-written public description; null when blank.
    description = serializers.CharField(allow_null=True)


class PublicAvailabilityResponseSerializer(serializers.Serializer):
    club = PublicAvailabilityClubSerializer()
    court = PublicAvailabilityCourtSerializer()
    date = serializers.DateField()
    is_closed = serializers.BooleanField()
    opens_at = serializers.TimeField(allow_null=True)
    closes_at = serializers.TimeField(allow_null=True)
    slot_duration_minutes = serializers.IntegerField()
    slots = PublicAvailabilitySlotSerializer(many=True)
    player_booking = PublicPlayerBookingSerializer(allow_null=True)


class PublicCourtDiscoveryItemSerializer(serializers.Serializer):
    court_id = serializers.IntegerField(min_value=1)
    court_name = serializers.CharField()
    surface_type = serializers.ChoiceField(
        choices=("NATURAL_GRASS", "ARTIFICIAL_GRASS"), allow_null=True
    )
    players_count = serializers.IntegerField(min_value=1)
    # Same rule as the Public Schedule `player_booking`: players can book online.
    accepts_player_booking = serializers.BooleanField()
    club_slug = serializers.CharField()
    club_name = serializers.CharField()
    governorate = serializers.CharField(allow_null=True)
    city = serializers.CharField(allow_null=True)
    address = serializers.CharField(allow_null=True)
    image_url = serializers.URLField(allow_null=True)
    matching_times = serializers.ListField(
        child=serializers.RegexField(r"^(?:[01]\d|2[0-3]):[0-5]\d$"),
        required=False,
    )


class CalendarItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    court = serializers.IntegerField(allow_null=True)
    court_name = serializers.CharField(allow_blank=True)
    title = serializers.CharField()
    customer_name = serializers.CharField()
    customer_phone = PhoneNumberField(allow_blank=True)
    start_time = serializers.DateTimeField()
    end_time = serializers.DateTimeField()
    status = serializers.CharField()
    source = serializers.CharField()
    total_price = serializers.DecimalField(max_digits=10, decimal_places=2)
    paid_amount = serializers.DecimalField(max_digits=10, decimal_places=2)
    remaining_amount = serializers.DecimalField(max_digits=10, decimal_places=2)
    is_fully_paid = serializers.BooleanField()


class CalendarResponseSerializer(serializers.Serializer):
    date_from = serializers.DateTimeField()
    date_to = serializers.DateTimeField()
    items = CalendarItemSerializer(many=True)


class DashboardOverviewSerializer(serializers.Serializer):
    date_from = serializers.DateTimeField()
    date_to = serializers.DateTimeField()
    court = serializers.IntegerField(allow_null=True)
    booking_counts_by_status = serializers.DictField(child=serializers.IntegerField())
    total_bookings = serializers.IntegerField()
    total_booking_value = serializers.DecimalField(max_digits=12, decimal_places=2)
    total_paid_amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    total_remaining_amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    transaction_total = serializers.DecimalField(max_digits=12, decimal_places=2)
    transaction_count = serializers.IntegerField()
    unsettled_transaction_total_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        help_text=(
            "All-time signed current custody; independent of the response date range."
        ),
    )
    unsettled_transaction_count = serializers.IntegerField(
        help_text="All-time current candidate count, independent of date range."
    )
    staff_with_unsettled_transactions_count = serializers.IntegerField(
        help_text="Collectors with current candidates, including zero-net collectors."
    )
    settled_amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    settled_transaction_count = serializers.IntegerField()
    settled_settlement_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
    )
    settled_settlement_count = serializers.IntegerField()
    court_count = serializers.IntegerField()
    active_court_count = serializers.IntegerField()


class DashboardSummaryClubSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    slug = serializers.CharField()
    name = serializers.CharField()


class DashboardSummaryScopeSerializer(serializers.Serializer):
    role = serializers.CharField()
    court = serializers.IntegerField(allow_null=True)
    court_ids = serializers.ListField(child=serializers.IntegerField())
    financial_visible = serializers.BooleanField()


class DashboardSummaryPeriodSerializer(serializers.Serializer):
    date_from = serializers.DateTimeField()
    date_to = serializers.DateTimeField()


class DashboardSummaryContextSerializer(serializers.Serializer):
    club_id = serializers.IntegerField()
    club_name = serializers.CharField()
    date_from = serializers.DateField()
    date_to = serializers.DateField()
    court = serializers.IntegerField(allow_null=True)
    court_name = serializers.CharField(allow_blank=True, allow_null=True)
    collected_by = serializers.IntegerField(
        allow_null=True,
        help_text="Profile ID recorded as Transaction.created_by.",
    )
    collected_by_name = serializers.CharField(allow_blank=True, allow_null=True)
    payment_method = serializers.CharField(allow_null=True)
    settlement_status = serializers.CharField(allow_null=True)


class DashboardNeedsActionBreakdownSerializer(serializers.Serializer):
    hold_waiting_payment_count = serializers.IntegerField()
    overdue_confirmed_count = serializers.IntegerField()
    remaining_after_slot_end_count = serializers.IntegerField()
    expiring_hold_count = serializers.IntegerField()


class DashboardPaymentMethodTotalSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    refund = serializers.DecimalField(max_digits=12, decimal_places=2)
    count = serializers.IntegerField()


class DashboardStaffUnsettledMoneySerializer(serializers.Serializer):
    collected_by = serializers.IntegerField(
        allow_null=True,
        help_text="Profile ID recorded as Transaction.created_by.",
    )
    collected_by_name = serializers.CharField(allow_blank=True)
    court = serializers.IntegerField(allow_null=True)
    court_name = serializers.CharField(allow_blank=True)
    total_unsettled_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        help_text="All-time signed current custody for this collector.",
    )
    unsettled_transaction_count = serializers.IntegerField(
        help_text="Current candidate count; zero-net rows remain present."
    )
    totals_by_payment_method = serializers.DictField(
        child=serializers.DecimalField(max_digits=12, decimal_places=2)
    )


class DashboardSummaryMetricsSerializer(serializers.Serializer):
    court_count = serializers.IntegerField()
    active_court_count = serializers.IntegerField()
    total_bookings = serializers.IntegerField()
    hold_bookings = serializers.IntegerField()
    confirmed_bookings = serializers.IntegerField()
    completed_bookings = serializers.IntegerField()
    cancelled_bookings = serializers.IntegerField()
    no_show_bookings = serializers.IntegerField()
    expired_bookings = serializers.IntegerField()
    total_booking_value = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    total_paid_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    total_remaining_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    transaction_count = serializers.IntegerField(allow_null=True)
    booking_payment_total = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    booking_refund_total = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    transaction_total = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    unsettled_transaction_count = serializers.IntegerField(
        allow_null=True,
        help_text="All-time current candidate count, independent of date range.",
    )
    unsettled_transaction_total_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
        help_text=(
            "All-time signed current custody; independent of date, payment method, "
            "and settlement-status activity filters."
        ),
    )
    staff_with_unsettled_transactions_count = serializers.IntegerField(
        allow_null=True,
        help_text="Collectors with current candidates, including zero-net collectors.",
    )
    settled_transaction_count = serializers.IntegerField(allow_null=True)
    settled_transaction_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    settled_settlement_count = serializers.IntegerField(allow_null=True)
    settled_settlement_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    needs_action_count = serializers.IntegerField()


class DashboardSummaryCourtSerializer(serializers.Serializer):
    court = serializers.IntegerField()
    court_name = serializers.CharField()
    is_active = serializers.BooleanField()
    total_bookings = serializers.IntegerField()
    hold_bookings = serializers.IntegerField()
    confirmed_bookings = serializers.IntegerField()
    completed_bookings = serializers.IntegerField()
    cancelled_bookings = serializers.IntegerField()
    no_show_bookings = serializers.IntegerField()
    expired_bookings = serializers.IntegerField()
    total_booking_value = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    total_paid_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    total_remaining_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    transaction_count = serializers.IntegerField(allow_null=True)
    transaction_total = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )
    unsettled_transaction_count = serializers.IntegerField(
        allow_null=True,
        help_text="All-time current candidate count for this court.",
    )
    unsettled_transaction_total_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
        help_text="All-time signed current custody for this court.",
    )
    settled_transaction_count = serializers.IntegerField(allow_null=True)
    settled_transaction_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        allow_null=True,
    )


class DashboardSummaryResponseSerializer(serializers.Serializer):
    club = DashboardSummaryClubSerializer()
    scope = DashboardSummaryScopeSerializer()
    period = DashboardSummaryPeriodSerializer()
    context = DashboardSummaryContextSerializer()
    summary = DashboardSummaryMetricsSerializer()
    needs_action_breakdown = DashboardNeedsActionBreakdownSerializer()
    payment_method_totals = serializers.DictField(
        child=DashboardPaymentMethodTotalSerializer(),
        allow_empty=True,
    )
    staff_unsettled_money = DashboardStaffUnsettledMoneySerializer(many=True)
    courts = DashboardSummaryCourtSerializer(many=True)


class RevenueSummaryItemSerializer(serializers.Serializer):
    period = serializers.CharField()
    transaction_total = serializers.DecimalField(max_digits=12, decimal_places=2)
    transaction_count = serializers.IntegerField()
    settled_amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    settled_transaction_count = serializers.IntegerField()
    unsettled_amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    unsettled_transaction_count = serializers.IntegerField()


class RevenueSummarySerializer(serializers.Serializer):
    date_from = serializers.DateTimeField()
    date_to = serializers.DateTimeField()
    group_by = serializers.CharField()
    results = RevenueSummaryItemSerializer(many=True)


class CourtUtilizationItemSerializer(serializers.Serializer):
    court = serializers.IntegerField()
    court_name = serializers.CharField()
    booking_count = serializers.IntegerField()
    booked_minutes = serializers.IntegerField()
    available_minutes = serializers.IntegerField()
    utilization_percentage = serializers.DecimalField(
        max_digits=7,
        decimal_places=2,
    )
    transaction_total = serializers.DecimalField(max_digits=12, decimal_places=2)


class CourtUtilizationSerializer(serializers.Serializer):
    date_from = serializers.DateTimeField()
    date_to = serializers.DateTimeField()
    results = CourtUtilizationItemSerializer(many=True)
