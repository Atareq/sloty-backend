from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers

from apps.courts.models import (
    Court,
    CourtImage,
    CourtPaymentMethod,
    CourtWorkingHour,
    CourtWorkingHourPricePeriod,
)
from apps.courts.services import (
    get_court_pricing_summary,
    pricing_configured_for_court,
    validate_minimum_deposit_against_lowest_price,
    validate_slot_duration_against_pricing,
)
from apps.images.storage import build_public_image_url


def validate_positive(value, field_name):
    if value <= 0:
        raise serializers.ValidationError({field_name: "Must be greater than 0."})


class ImagePublicSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    display_url = serializers.SerializerMethodField()
    thumbnail_url = serializers.SerializerMethodField()
    width = serializers.IntegerField(read_only=True)
    height = serializers.IntegerField(read_only=True)

    def get_display_url(self, image):
        return build_public_image_url(image.display_key)

    def get_thumbnail_url(self, image):
        return build_public_image_url(image.thumbnail_key)


class CourtImageSerializer(serializers.ModelSerializer):
    image = ImagePublicSerializer(read_only=True)

    class Meta:
        model = CourtImage
        fields = ("id", "position", "image")
        read_only_fields = fields


class CourtImageUploadSerializer(serializers.Serializer):
    # The processing service, not DRF's ImageField, performs the canonical
    # decode/format/size validation and produces both server-owned variants.
    image = serializers.FileField(write_only=True)


class CourtImageReorderSerializer(serializers.Serializer):
    image_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=True,
    )


class CourtWorkingHourPricePeriodSerializer(serializers.ModelSerializer):
    price = serializers.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        model = CourtWorkingHourPricePeriod
        fields = (
            "id",
            "starts_at",
            "ends_at",
            "price",
        )
        read_only_fields = ("id",)


class CourtWorkingHourSerializer(serializers.ModelSerializer):
    pricing_periods = CourtWorkingHourPricePeriodSerializer(many=True, read_only=True)

    class Meta:
        model = CourtWorkingHour
        fields = (
            "id",
            "court",
            "weekday",
            "pricing_periods",
        )
        read_only_fields = ("id", "pricing_periods")
        extra_kwargs = {
            "weekday": {
                "help_text": (
                    "Canonical weekday index (0=Saturday, 1=Sunday, 2=Monday, "
                    "3=Tuesday, 4=Wednesday, 5=Thursday, 6=Friday)."
                )
            }
        }

    def validate(self, attrs):
        access = self.context["access_context"]
        court = attrs.get("court", getattr(self.instance, "court", None))
        weekday = attrs.get("weekday", getattr(self.instance, "weekday", None))
        if (
            self.instance is not None
            and "court" in attrs
            and attrs["court"] != self.instance.court
        ):
            raise serializers.ValidationError(
                {"court": "Existing working hours cannot change court."}
            )
        if court.club_id != access.club.id:
            raise serializers.ValidationError(
                {"court": "Court must belong to the selected club."}
            )

        duplicate = CourtWorkingHour.objects.filter(court=court, weekday=weekday)
        if self.instance is not None:
            duplicate = duplicate.exclude(pk=self.instance.pk)
        if duplicate.exists():
            raise serializers.ValidationError(
                "Working hours already exist for this court and weekday."
            )

        return attrs


class CourtWorkingHourNestedRowSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True, allow_null=True)
    weekday = serializers.ChoiceField(
        choices=CourtWorkingHour.Weekday.choices,
        help_text=(
            "Canonical weekday index (0=Saturday, 1=Sunday, 2=Monday, "
            "3=Tuesday, 4=Wednesday, 5=Thursday, 6=Friday)."
        ),
    )
    pricing_periods = CourtWorkingHourPricePeriodSerializer(many=True, required=False)

    def to_internal_value(self, data):

        forbidden_fields = {"opens_at", "closes_at", "is_closed"}
        submitted_fields = set(data or {})
        if forbidden_fields & submitted_fields:
            raise serializers.ValidationError(
                {
                    field: "This field is no longer accepted."
                    for field in sorted(forbidden_fields & submitted_fields)
                }
            )
        return super().to_internal_value(data)


class CourtWeeklyWorkingHoursSerializer(serializers.Serializer):
    court = serializers.IntegerField(read_only=True)
    court_name = serializers.CharField(read_only=True)
    pricing_configured = serializers.BooleanField(read_only=True)
    working_hours = CourtWorkingHourNestedRowSerializer(many=True)

    def validate_working_hours(self, value):
        weekdays = [row["weekday"] for row in value]
        if len(weekdays) != len(set(weekdays)):
            raise serializers.ValidationError("Duplicate weekdays are not allowed.")
        return value


class CourtListSerializer(serializers.ModelSerializer):
    phone_number = PhoneNumberField(allow_blank=True, allow_null=True, read_only=True)
    pricing_configured = serializers.SerializerMethodField()
    minimum_slot_price = serializers.SerializerMethodField()
    maximum_slot_price = serializers.SerializerMethodField()

    class Meta:
        model = Court
        fields = (
            "id",
            "club",
            "name",
            "phone_number",
            "sport_type",
            "players_count",
            "surface_type",
            "slot_duration_minutes",
            "is_active",
            "requires_digital_payment_reference",
            "minimum_deposit",
            "player_booking_enabled",
            "internal_hold_expiry_hours",
            "cancellation_refund_notice_days",
            "pricing_configured",
            "minimum_slot_price",
            "maximum_slot_price",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.BooleanField())
    def get_pricing_configured(self, obj):
        return pricing_configured_for_court(obj)

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_minimum_slot_price(self, obj):
        return get_court_pricing_summary(obj)["minimum_slot_price"]

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_maximum_slot_price(self, obj):
        return get_court_pricing_summary(obj)["maximum_slot_price"]


class CourtDetailSerializer(serializers.ModelSerializer):
    created_by = serializers.PrimaryKeyRelatedField(read_only=True)
    phone_number = PhoneNumberField(allow_blank=True, allow_null=True, read_only=True)
    working_hours = CourtWorkingHourSerializer(many=True, read_only=True)
    pricing_configured = serializers.SerializerMethodField()
    minimum_slot_price = serializers.SerializerMethodField()
    maximum_slot_price = serializers.SerializerMethodField()

    class Meta:
        model = Court
        fields = (
            "id",
            "club",
            "name",
            "phone_number",
            "sport_type",
            "players_count",
            "surface_type",
            "slot_duration_minutes",
            "is_active",
            "requires_digital_payment_reference",
            "minimum_deposit",
            "player_booking_enabled",
            "internal_hold_expiry_hours",
            "cancellation_refund_notice_days",
            "pricing_configured",
            "minimum_slot_price",
            "maximum_slot_price",
            "description",
            "created_by",
            "created",
            "modified",
            "working_hours",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.BooleanField())
    def get_pricing_configured(self, obj):
        return pricing_configured_for_court(obj)

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_minimum_slot_price(self, obj):
        return get_court_pricing_summary(obj)["minimum_slot_price"]

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_maximum_slot_price(self, obj):
        return get_court_pricing_summary(obj)["maximum_slot_price"]


class CourtCreateSerializer(serializers.ModelSerializer):
    phone_number = PhoneNumberField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = Court
        fields = (
            "id",
            "name",
            "phone_number",
            "sport_type",
            "players_count",
            "surface_type",
            "slot_duration_minutes",
            "is_active",
            "requires_digital_payment_reference",
            "minimum_deposit",
            "player_booking_enabled",
            "internal_hold_expiry_hours",
            "cancellation_refund_notice_days",
            "description",
        )
        read_only_fields = ("id",)

    def validate(self, attrs):
        if "default_price" in self.initial_data:
            raise serializers.ValidationError(
                {"default_price": _("Court default_price is deprecated.")}
            )
        validate_positive(
            attrs.get("slot_duration_minutes", 60),
            "slot_duration_minutes",
        )
        validate_positive(
            attrs.get("internal_hold_expiry_hours", 12),
            "internal_hold_expiry_hours",
        )

        return attrs

    def to_representation(self, instance):
        return CourtDetailSerializer(instance, context=self.context).data


class CourtUpdateSerializer(serializers.ModelSerializer):
    phone_number = PhoneNumberField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = Court
        fields = (
            "name",
            "phone_number",
            "sport_type",
            "players_count",
            "surface_type",
            "slot_duration_minutes",
            "is_active",
            "requires_digital_payment_reference",
            "minimum_deposit",
            "player_booking_enabled",
            "internal_hold_expiry_hours",
            "cancellation_refund_notice_days",
            "description",
        )

    def validate(self, attrs):
        court = self.instance

        if "default_price" in self.initial_data:
            raise serializers.ValidationError(
                {"default_price": _("Court default_price is deprecated.")}
            )
        if "slot_duration_minutes" in attrs:
            validate_positive(attrs["slot_duration_minutes"], "slot_duration_minutes")
            validate_slot_duration_against_pricing(
                court,
                attrs["slot_duration_minutes"],
            )
        if "internal_hold_expiry_hours" in attrs:
            validate_positive(
                attrs["internal_hold_expiry_hours"],
                "internal_hold_expiry_hours",
            )
        if "minimum_deposit" in attrs:
            validate_minimum_deposit_against_lowest_price(
                minimum_deposit=attrs["minimum_deposit"],
                lowest_price=get_court_pricing_summary(court)["minimum_slot_price"],
                field="minimum_deposit",
            )

        return attrs

    def to_representation(self, instance):
        return CourtDetailSerializer(instance, context=self.context).data


class CourtPaymentMethodSerializer(serializers.ModelSerializer):
    receiver_number = PhoneNumberField(read_only=True)

    class Meta:
        model = CourtPaymentMethod
        fields = (
            "id",
            "method_type",
            "receiver_number",
            "receiver_name",
            "payment_link",
            "is_active",
            "created",
        )
        read_only_fields = fields


class CourtPaymentMethodCreateSerializer(serializers.Serializer):
    """Create (or replace) the court's active method of this type."""

    method_type = serializers.ChoiceField(choices=CourtPaymentMethod.MethodType.choices)
    receiver_number = PhoneNumberField()
    receiver_name = serializers.CharField(max_length=120)
    payment_link = serializers.URLField(required=False, allow_blank=True, default="")

    def validate_receiver_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError(
                _("Receiver name is required."), code="required"
            )
        return value

    def validate(self, attrs):
        payment_link = attrs.get("payment_link", "")
        if payment_link:
            if attrs["method_type"] != CourtPaymentMethod.MethodType.INSTAPAY:
                raise serializers.ValidationError(
                    {
                        "payment_link": [
                            _("A payment link is only supported for InstaPay.")
                        ]
                    },
                    code="PAYMENT_LINK_INSTAPAY_ONLY",
                )
            if not payment_link.lower().startswith("https://"):
                raise serializers.ValidationError(
                    {"payment_link": [_("The payment link must start with https://.")]},
                    code="PAYMENT_LINK_HTTPS_REQUIRED",
                )
        return attrs


class CourtPaymentMethodUpdateSerializer(serializers.Serializer):
    """Payment-method rows are immutable except ``is_active``."""

    is_active = serializers.BooleanField()
