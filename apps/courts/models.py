from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from phonenumber_field.modelfields import PhoneNumberField

from apps.clubs.models import Club
from apps.common.models import SlotyCreatedModel, SlotyTimeStampedModel
from apps.courts.pricing import is_valid_period_bounds


class Court(SlotyTimeStampedModel):
    class SportType(models.TextChoices):
        FOOTBALL = "FOOTBALL", "Football"
        PADEL = "PADEL", "Padel"
        TENNIS = "TENNIS", "Tennis"

    class SurfaceType(models.TextChoices):
        NATURAL_GRASS = "NATURAL_GRASS", "Natural grass"
        ARTIFICIAL_GRASS = "ARTIFICIAL_GRASS", "Artificial grass"

    club = models.ForeignKey(
        Club,
        on_delete=models.CASCADE,
        related_name="courts",
    )
    # Total players on the pitch: 10 = 5-a-side, 12 = 6-a-side, 14 = 7-a-side.
    players_count = models.PositiveIntegerField(
        default=10,
        validators=[
            MinValueValidator(1),
            MaxValueValidator(100),
        ],
    )
    name = models.CharField(max_length=255)
    # Pitch surface shown to players; blank = the owner has not set it yet.
    surface_type = models.CharField(
        max_length=32,
        choices=SurfaceType.choices,
        blank=True,
        default="",
    )
    phone_number = PhoneNumberField(blank=True, null=True)
    sport_type = models.CharField(
        max_length=32,
        choices=SportType.choices,
        default=SportType.FOOTBALL,
    )
    default_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    slot_duration_minutes = models.PositiveIntegerField(
        default=60,
        validators=[MinValueValidator(1)],
    )
    is_active = models.BooleanField(default=True)
    requires_digital_payment_reference = models.BooleanField(default=False)
    minimum_deposit = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    player_booking_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Owner switch for player self-booking. Players can request a "
            "booking only when this is on, minimum_deposit > 0 and the court "
            "has an active payment method."
        ),
    )
    internal_hold_expiry_hours = models.PositiveIntegerField(
        default=12,
        validators=[MinValueValidator(1)],
        help_text="OnHold period without payment",
    )
    cancellation_refund_notice_days = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        validators=[MaxValueValidator(30)],
        help_text=(
            "Null means the cancellation refund policy is not configured. "
            "0 means refundable until the affected occurrence starts. "
            "1-30 is the required calendar-day notice."
        ),
    )
    # Public court description, shown to players on the Public Schedule.
    description = models.TextField(blank=True)
    created_by = models.ForeignKey(
        "profiles.Profile",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="created_courts",
    )

    # Authorization Spine v2 resource-query contract (apps/common/authorization/).
    # Court is the court-scope boundary entity itself, hence the reserved
    # "self" path. See apps/common/authorization/contracts.py for the
    # required shape (scopes / default_scope / select_related / prefetch_related).
    authorization_config = {
        "scopes": {
            "club": {"path": "club"},
            "court": {"path": "self"},
        },
        "default_scope": "court",
        "select_related": ("club",),
        "prefetch_related": (),
    }

    def __str__(self) -> str:
        return f"{self.club} - {self.name}"

    def clean(self):
        super().clean()
        if self.pk and self.club_id:
            if self.staff_court_accesses.exclude(
                staff_profile__club_id=self.club_id
            ).exists():
                raise ValidationError(
                    {"club": "Assigned staff must belong to the court's club."}
                )
        if self.pk and self.minimum_deposit is not None:
            # Lazy import avoids a models ↔ services import cycle at module load.
            from apps.courts.services import (
                lowest_working_hour_price_for_court,
                minimum_deposit_above_lowest_price_message,
            )

            lowest_price = lowest_working_hour_price_for_court(self)
            if lowest_price is not None and self.minimum_deposit > lowest_price:
                raise ValidationError(
                    {
                        "minimum_deposit": minimum_deposit_above_lowest_price_message(
                            lowest_price
                        )
                    }
                )

    def save(self, *args, **kwargs):
        if not self.pk:
            return super().save(*args, **kwargs)
        with transaction.atomic():
            Court.objects.select_for_update().filter(pk=self.pk).first()
            self.clean()
            return super().save(*args, **kwargs)


class CourtImage(SlotyCreatedModel):
    court = models.ForeignKey(
        Court,
        on_delete=models.CASCADE,
        related_name="court_images",
    )
    image = models.ForeignKey(
        "images.Image",
        on_delete=models.PROTECT,
        related_name="court_images",
    )
    position = models.PositiveIntegerField()

    class Meta:
        ordering = ("position", "id")
        constraints = [
            models.UniqueConstraint(
                fields=["court", "image"],
                name="unique_court_image",
            )
        ]


class CourtWorkingHour(models.Model):
    # Every court can have weekday-specific pricing periods.
    class Weekday(models.IntegerChoices):
        SATURDAY = 0, "Saturday"
        SUNDAY = 1, "Sunday"
        MONDAY = 2, "Monday"
        TUESDAY = 3, "Tuesday"
        WEDNESDAY = 4, "Wednesday"
        THURSDAY = 5, "Thursday"
        FRIDAY = 6, "Friday"

    court = models.ForeignKey(
        Court,
        on_delete=models.CASCADE,
        related_name="working_hours",
        db_index=False,
    )
    weekday = models.PositiveSmallIntegerField(choices=Weekday.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["court", "weekday"],
                name="unique_court_weekday_working_hour",
            ),
        ]

    # Authorization Spine v2 resource-query contract. Club boundary is
    # reached through the owning Court; court scope is the direct FK.
    authorization_config = {
        "scopes": {
            "club": {"path": "court__club"},
            "court": {"path": "court"},
        },
        "default_scope": "court",
        "select_related": ("court", "court__club"),
        "prefetch_related": ("pricing_periods",),
    }

    def __str__(self) -> str:
        return f"{self.court} - {self.get_weekday_display()}"


class CourtWorkingHourPricePeriod(models.Model):
    working_hour = models.ForeignKey(
        CourtWorkingHour,
        on_delete=models.CASCADE,
        related_name="pricing_periods",
        db_index=False,
    )
    starts_at = models.TimeField()
    ends_at = models.TimeField()
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )

    class Meta:
        ordering = ("starts_at", "id")
        constraints = [
            models.CheckConstraint(
                check=~models.Q(starts_at=models.F("ends_at")),
                name="court_price_period_non_empty",
            ),
            models.CheckConstraint(
                check=models.Q(price__gte=Decimal("0.00")),
                name="court_price_period_price_non_negative",
            ),
        ]
        indexes = [
            models.Index(fields=["working_hour", "starts_at"]),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if (
            self.starts_at
            and self.ends_at
            and not is_valid_period_bounds(self.starts_at, self.ends_at)
        ):
            errors["starts_at"] = "starts_at and ends_at must not be equal."
        if self.price is not None and self.price < Decimal("0.00"):
            errors["price"] = "Price must be greater than or equal to zero."
        if self.price is not None and self.working_hour_id is not None and not errors:
            court = self.working_hour.court
            sibling_prices = list(
                CourtWorkingHourPricePeriod.objects.filter(
                    working_hour__court_id=court.pk
                )
                .exclude(pk=self.pk)
                .values_list("price", flat=True)
            )
            sibling_prices.append(self.price)
            lowest_price = min(sibling_prices)
            if court.minimum_deposit > lowest_price:
                from apps.courts.services import (
                    minimum_deposit_above_lowest_price_message,
                )

                errors["price"] = minimum_deposit_above_lowest_price_message(
                    lowest_price
                )
        if (
            self.working_hour_id is not None
            and self.starts_at is not None
            and self.ends_at is not None
            and self.price is not None
            and not errors
        ):
            # Editing one period must not bypass the weekly row rules.
            from rest_framework import serializers

            from apps.courts.services import validate_pricing_periods_for_row

            siblings = CourtWorkingHourPricePeriod.objects.filter(
                working_hour_id=self.working_hour_id
            ).exclude(pk=self.pk)
            row_periods = [
                {"starts_at": starts_at, "ends_at": ends_at, "price": price}
                for starts_at, ends_at, price in siblings.values_list(
                    "starts_at", "ends_at", "price"
                )
            ]
            row_periods.append(
                {
                    "starts_at": self.starts_at,
                    "ends_at": self.ends_at,
                    "price": self.price,
                }
            )
            try:
                validate_pricing_periods_for_row(
                    court=self.working_hour.court,
                    row={"pricing_periods": row_periods},
                )
            except serializers.ValidationError as exc:
                detail = exc.detail["pricing_periods"][0]
                errors["starts_at"] = ValidationError(str(detail), code=detail.code)
        if errors:
            raise ValidationError(errors)

    def __str__(self) -> str:
        return f"{self.working_hour} - {self.starts_at}-{self.ends_at}"


class CourtPaymentMethod(SlotyTimeStampedModel):
    """
    A receiving account a player transfers the court deposit to.

    Player self-booking is ON for a court when it has at least one active
    payment method and ``Court.minimum_deposit > 0`` (no separate toggle).

    Rows are immutable except ``is_active``: changing a number creates a new
    active row and deactivates the old one, so ``BookingPaymentProof`` rows keep
    pointing at the exact number the player used (no snapshot fields needed).
    """

    class MethodType(models.TextChoices):
        INSTAPAY = "INSTAPAY", "InstaPay"
        VODAFONE_CASH = "VODAFONE_CASH", "Vodafone Cash"

    court = models.ForeignKey(
        Court,
        on_delete=models.CASCADE,
        related_name="payment_methods",
    )
    method_type = models.CharField(max_length=32, choices=MethodType.choices)
    receiver_number = PhoneNumberField()
    receiver_name = models.CharField(max_length=120)
    payment_link = models.URLField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("method_type", "-created", "-id")
        constraints = [
            models.UniqueConstraint(
                fields=["court", "method_type"],
                condition=models.Q(is_active=True),
                name="unique_active_court_payment_method_type",
            ),
            models.CheckConstraint(
                check=models.Q(payment_link="") | models.Q(method_type="INSTAPAY"),
                name="court_payment_link_instapay_only",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.court} - {self.method_type} ({self.receiver_number})"
