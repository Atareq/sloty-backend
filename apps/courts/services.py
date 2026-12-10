import logging
from uuid import uuid4

from django.db import transaction
from django.db.models import Exists, Max, OuterRef
from django.db.models.deletion import ProtectedError
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers, status

from apps.common.exceptions import SlotyAPIException
from apps.courts.models import (
    Court,
    CourtImage,
    CourtPaymentMethod,
    CourtWorkingHour,
    CourtWorkingHourPricePeriod,
)
from apps.courts.pricing import is_valid_period_bounds, normalized_pricing_periods
from apps.images.models import Image
from apps.images.processing import ImageProcessingError, process_image
from apps.images.storage import ImageStorageError, get_image_storage

logger = logging.getLogger(__name__)


def format_time(value):
    return value.isoformat() if value is not None else None


def coded_error(field, message, code):
    return serializers.ValidationError(
        {field: [serializers.ErrorDetail(message, code=code)]}
    )


def default_closed_working_hour(court, weekday):
    return {
        "id": None,
        "court": court.id,
        "weekday": weekday,
        "pricing_periods": [],
    }


def serialize_price_period(period):
    return {
        "id": period.id,
        "starts_at": format_time(period.starts_at),
        "ends_at": format_time(period.ends_at),
        "price": f"{period.price:.2f}",
    }


def serialize_weekly_working_hours(court):
    existing_by_weekday = {
        working_hour.weekday: working_hour for working_hour in court.working_hours.all()
    }
    rows = []
    for weekday in CourtWorkingHour.Weekday.values:
        working_hour = existing_by_weekday.get(weekday)
        if working_hour is None:
            rows.append(default_closed_working_hour(court, weekday))
            continue
        rows.append(
            {
                "id": working_hour.id,
                "court": court.id,
                "weekday": working_hour.weekday,
                "pricing_periods": [
                    serialize_price_period(period)
                    for period in working_hour.pricing_periods.all()
                ],
            }
        )
    return rows


def validate_pricing_periods_for_row(*, court, row):
    pricing_periods = row.get("pricing_periods", [])

    if not pricing_periods:
        return

    normalized_periods = normalized_pricing_periods(pricing_periods)
    day_start = normalized_periods[0][1]
    previous_end = day_start
    for period, start, end in normalized_periods:
        starts_at = period["starts_at"]
        ends_at = period["ends_at"]
        price = period["price"]
        if not is_valid_period_bounds(starts_at, ends_at):
            raise coded_error(
                "pricing_periods",
                _("Pricing-period start and end times must differ."),
                "WORKING_HOUR_PRICING_INCOMPLETE",
            )
        if price < 0:
            raise coded_error(
                "pricing_periods",
                _("Price must be greater than or equal to zero."),
                "INVALID_WORKING_HOUR_PRICE",
            )
        if (start - day_start) % court.slot_duration_minutes or (
            end - day_start
        ) % court.slot_duration_minutes:
            raise coded_error(
                "pricing_periods",
                _("Pricing-period boundaries must align with the court slot duration."),
                "PRICING_PERIOD_NOT_ALIGNED_WITH_SLOT_DURATION",
            )
        if start < previous_end:
            raise coded_error(
                "pricing_periods",
                _("Pricing periods must not overlap."),
                "WORKING_HOUR_PRICING_OVERLAP",
            )
        previous_end = end


def validate_weekly_working_hours_payload(*, court, working_hours):
    for row in working_hours:
        validate_pricing_periods_for_row(court=court, row=row)


def pricing_configured_for_working_hour(working_hour):
    pricing_periods = [
        {
            "starts_at": period.starts_at,
            "ends_at": period.ends_at,
            "price": period.price,
        }
        for period in working_hour.pricing_periods.all()
    ]
    if not pricing_periods:
        return True
    try:
        validate_pricing_periods_for_row(
            court=working_hour.court,
            row={
                "weekday": working_hour.weekday,
                "pricing_periods": pricing_periods,
            },
        )
    except serializers.ValidationError:
        return False
    return True


def pricing_configured_for_court(court):
    open_rows = [
        row for row in court.working_hours.all() if list(row.pricing_periods.all())
    ]
    if not open_rows:
        return False
    return all(pricing_configured_for_working_hour(row) for row in open_rows)


def get_court_pricing_summary(court):
    cached = getattr(court, "_sloty_pricing_summary", None)
    if cached is not None:
        return cached
    prices = [
        period.price
        for working_hour in court.working_hours.all()
        for period in working_hour.pricing_periods.all()
    ]
    cached = {
        "minimum_slot_price": min(prices) if prices else None,
        "maximum_slot_price": max(prices) if prices else None,
    }
    court._sloty_pricing_summary = cached
    return cached


def lowest_working_hour_price_for_court(court):
    """
    Return the minimum CourtWorkingHourPricePeriod.price for ``court``, or
    None when the court has no configured working-hour prices yet.
    """
    if getattr(court, "pk", None) is None:
        return None
    cached = getattr(court, "_prefetched_objects_cache", None)
    if cached is not None and "working_hours" in cached:
        return get_court_pricing_summary(court)["minimum_slot_price"]
    return (
        CourtWorkingHourPricePeriod.objects.filter(working_hour__court_id=court.pk)
        .order_by("price")
        .values_list("price", flat=True)
        .first()
    )


def lowest_price_from_weekly_payload(working_hours):
    prices = [
        period["price"]
        for row in working_hours
        for period in row.get("pricing_periods", [])
    ]
    return min(prices) if prices else None


def minimum_deposit_above_lowest_price_message(lowest_price) -> str:
    price_val = (
        int(lowest_price) if lowest_price == int(lowest_price) else float(lowest_price)
    )
    return (
        f"الحد الأدنى للعربون لا يمكن أن يزيد عن {price_val} ج.م، "
        "لأنه أقل سعر حجز للملعب."
    )


def validate_minimum_deposit_against_lowest_price(
    *,
    minimum_deposit,
    lowest_price,
    field="minimum_deposit",
):
    """
    Enforce: 0 <= minimum_deposit <= MIN(configured working-hour prices).

    When ``lowest_price`` is None (no pricing configured yet), the invariant
    is not enforceable and validation is a no-op.
    """
    if lowest_price is None:
        return
    if minimum_deposit > lowest_price:
        price_val = (
            int(lowest_price)
            if lowest_price == int(lowest_price)
            else float(lowest_price)
        )
        raise SlotyAPIException(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="MINIMUM_DEPOSIT_ABOVE_LOWEST_WORKING_HOUR_PRICE",
            message=minimum_deposit_above_lowest_price_message(lowest_price),
            details={
                "lowest_working_hour_price": price_val,
                "currency": "EGP",
            },
        )


def validate_slot_duration_against_pricing(court, slot_duration_minutes):
    for working_hour in court.working_hours.all():
        periods = list(working_hour.pricing_periods.all())
        if not periods:
            continue
        normalized_periods = normalized_pricing_periods(periods)
        day_start = normalized_periods[0][1]
        for _period, start, end in normalized_periods:
            if (start - day_start) % slot_duration_minutes or (
                end - day_start
            ) % slot_duration_minutes:
                raise coded_error(
                    "slot_duration_minutes",
                    _(
                        "Existing pricing periods are not compatible "
                        "with this slot duration."
                    ),
                    "SLOT_DURATION_CONFLICTS_WITH_PRICING",
                )


def replace_weekly_working_hours(*, court, working_hours):
    by_weekday = {row["weekday"]: row for row in working_hours}
    saved = []
    with transaction.atomic():
        locked_court = (
            Court.objects.select_for_update()
            .prefetch_related("working_hours__pricing_periods")
            .get(pk=court.pk)
        )
        validate_weekly_working_hours_payload(
            court=locked_court,
            working_hours=working_hours,
        )
        validate_minimum_deposit_against_lowest_price(
            minimum_deposit=locked_court.minimum_deposit,
            lowest_price=lowest_price_from_weekly_payload(working_hours),
            field="pricing_periods",
        )
        for weekday in CourtWorkingHour.Weekday.values:
            row = by_weekday.get(
                weekday,
                {
                    "weekday": weekday,
                    "pricing_periods": [],
                },
            )
            working_hour, _created = CourtWorkingHour.objects.update_or_create(
                court=locked_court,
                weekday=weekday,
                defaults={},
            )
            saved.append(working_hour)
        CourtWorkingHourPricePeriod.objects.filter(working_hour__in=saved).delete()
        periods = []
        for working_hour in saved:
            row = by_weekday.get(working_hour.weekday, {"pricing_periods": []})
            for period in row.get("pricing_periods", []):
                periods.append(
                    CourtWorkingHourPricePeriod(
                        working_hour=working_hour,
                        starts_at=period["starts_at"],
                        ends_at=period["ends_at"],
                        price=period["price"],
                    )
                )
        CourtWorkingHourPricePeriod.objects.bulk_create(periods)
    return saved


def _image_keys():
    asset_id = uuid4()
    return (
        f"images/{asset_id}/display.webp",
        f"images/{asset_id}/thumbnail.webp",
    )


def _cleanup_uploaded_objects(storage, keys):
    for key in keys:
        try:
            storage.delete_image_object(key)
        except ImageStorageError:
            logger.exception("Image cleanup failed for key %s.", key)


def _image_storage_unavailable():
    return SlotyAPIException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code="IMAGE_STORAGE_UNAVAILABLE",
        message=_("Image storage is temporarily unavailable."),
    )


def create_court_image(*, court, uploaded_file):
    """Process one source upload, write immutable variants, then persist its bridge."""
    try:
        processed = process_image(uploaded_file)
    except ImageProcessingError as exc:
        raise SlotyAPIException(
            status_code=status.HTTP_400_BAD_REQUEST,
            code=exc.code,
            message=_(exc.message),
        ) from exc

    display_key, thumbnail_key = _image_keys()
    try:
        storage = get_image_storage()
    except ImageStorageError as exc:
        raise _image_storage_unavailable() from exc
    try:
        storage.upload_image_object(key=display_key, content=processed.display_bytes)
    except ImageStorageError as exc:
        raise _image_storage_unavailable() from exc

    try:
        storage.upload_image_object(
            key=thumbnail_key,
            content=processed.thumbnail_bytes,
        )
    except ImageStorageError as exc:
        _cleanup_uploaded_objects(storage, (display_key,))
        raise _image_storage_unavailable() from exc

    try:
        with transaction.atomic():
            locked_court = Court.objects.select_for_update().get(pk=court.pk)
            max_position = CourtImage.objects.filter(court=locked_court).aggregate(
                max_position=Max("position")
            )["max_position"]
            next_position = 0 if max_position is None else max_position + 1
            image = Image.objects.create(
                display_key=display_key,
                thumbnail_key=thumbnail_key,
                width=processed.width,
                height=processed.height,
            )
            return CourtImage.objects.create(
                court=locked_court,
                image=image,
                position=next_position,
            )
    except Exception:
        _cleanup_uploaded_objects(storage, (display_key, thumbnail_key))
        raise


def reorder_court_images(*, court, image_ids):
    """Atomically apply a complete CourtImage ID ordering as contiguous positions."""
    if len(image_ids) != len(set(image_ids)):
        raise SlotyAPIException(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="INVALID_COURT_IMAGE_ORDER",
            message=_("Each court image may appear only once in the order."),
        )

    with transaction.atomic():
        locked_court = Court.objects.select_for_update().get(pk=court.pk)
        court_images = list(
            CourtImage.objects.select_for_update()
            .filter(court=locked_court)
            .order_by("id")
        )
        by_id = {court_image.id: court_image for court_image in court_images}
        if set(image_ids) != set(by_id):
            raise SlotyAPIException(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="INVALID_COURT_IMAGE_ORDER",
                message=_("The order must include exactly this court's images."),
            )
        ordered = [by_id[image_id] for image_id in image_ids]
        for position, court_image in enumerate(ordered):
            court_image.position = position
        if ordered:
            CourtImage.objects.bulk_update(ordered, ["position"])
    return ordered


def delete_court_image(*, court, court_image):
    """Detach one Court image and clean a now-orphaned universal image when safe."""
    with transaction.atomic():
        locked_court = Court.objects.select_for_update().get(pk=court.pk)
        locked_court_image = (
            CourtImage.objects.select_for_update()
            .select_related("image")
            .get(pk=court_image.pk, court=locked_court)
        )
        image_id = locked_court_image.image_id
        locked_court_image.delete()

    return cleanup_orphan_image(image_id=image_id)


def cleanup_orphan_image(*, image_id):
    """Remove a no-longer-bridged image's objects and row; safe to retry."""
    # The image row is locked while its remaining known bridges are checked and
    # its immutable objects are removed.  A storage failure intentionally leaves
    # the unattached Image row in place for a later retry.
    with transaction.atomic():
        image = Image.objects.select_for_update().get(pk=image_id)
        if image.court_images.exists():
            return False
        try:
            storage = get_image_storage()
        except ImageStorageError:
            logger.exception("Orphan image cleanup cannot initialize image storage.")
            return False
        try:
            storage.delete_image_object(image.display_key)
            storage.delete_image_object(image.thumbnail_key)
        except ImageStorageError:
            logger.exception("Orphan image cleanup failed for image %s.", image.pk)
            return False
        image.delete()
    return True


# ---------------------------------------------------------------------------
# Court payment methods (player self-booking)
# ---------------------------------------------------------------------------


def active_court_payment_methods(court):
    """Active receiving accounts shown to players, InstaPay first."""
    return CourtPaymentMethod.objects.filter(court=court, is_active=True).order_by(
        "method_type", "id"
    )


def court_accepts_player_bookings(court, *, methods=None) -> bool:
    """
    Player self-booking is ON only when the owner switched it on
    (``player_booking_enabled``), the deposit is positive and the court has an
    active payment method.
    """
    if not court.player_booking_enabled:
        return False
    if court.minimum_deposit is None or court.minimum_deposit <= 0:
        return False
    if methods is None:
        return active_court_payment_methods(court).exists()
    return bool(methods)


def court_has_active_payment_method():
    """``Exists`` for a Court queryset: at least one active receiving account."""
    return Exists(
        CourtPaymentMethod.objects.filter(court_id=OuterRef("pk"), is_active=True)
    )


def courts_accepting_player_bookings(queryset):
    """
    Queryset form of :func:`court_accepts_player_bookings` (keep the two in sync):
    switch on, positive deposit, and an active payment method.
    """
    return queryset.filter(
        court_has_active_payment_method(),
        player_booking_enabled=True,
        minimum_deposit__gt=0,
    )


def _lock_court(court):
    return court.__class__.objects.select_for_update().get(pk=court.pk)


def create_court_payment_method(
    *, court, method_type, receiver_number, receiver_name, payment_link=""
):
    """
    Add the court's active method of ``method_type``.

    An existing active method of the same type is deactivated in the same
    transaction ("change the number" = replace), keeping old proofs intact.
    """
    with transaction.atomic():
        _lock_court(court)
        CourtPaymentMethod.objects.filter(
            court=court, method_type=method_type, is_active=True
        ).update(is_active=False)
        return CourtPaymentMethod.objects.create(
            court=court,
            method_type=method_type,
            receiver_number=receiver_number,
            receiver_name=receiver_name,
            payment_link=payment_link or "",
        )


def set_court_payment_method_active(*, payment_method, is_active):
    """Turn a method on/off. Turning one on replaces the active one of its type."""
    with transaction.atomic():
        _lock_court(payment_method.court)
        locked = CourtPaymentMethod.objects.select_for_update().get(
            pk=payment_method.pk
        )
        if is_active and not locked.is_active:
            CourtPaymentMethod.objects.filter(
                court_id=locked.court_id,
                method_type=locked.method_type,
                is_active=True,
            ).update(is_active=False)
        if locked.is_active != is_active:
            locked.is_active = is_active
            locked.save(update_fields=["is_active", "modified"])
        return locked


def delete_court_payment_method(*, payment_method):
    """
    Delete an unused method; a method referenced by payment proofs is only
    deactivated so its history stays exact.
    """
    with transaction.atomic():
        locked = CourtPaymentMethod.objects.select_for_update().get(
            pk=payment_method.pk
        )
        try:
            with transaction.atomic():
                locked.delete()
        except ProtectedError:
            if locked.is_active:
                locked.is_active = False
                locked.save(update_fields=["is_active", "modified"])
