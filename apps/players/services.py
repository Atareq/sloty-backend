"""
Players service layer.

All public functions are pure — they perform no role checks. Role enforcement
lives in ViewSets and the authorization matrix. Services own transactions,
multi-model writes, and data integrity invariants.
"""

from decimal import ROUND_HALF_UP, Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, F, IntegerField, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils.translation import gettext_lazy as _
from phonenumber_field.phonenumber import to_python
from rest_framework import status

from apps.common.exceptions import SlotyAPIException
from apps.players.models import ClubPlayer, ClubPlayerBlock, PlayerProfile, PlayerRating
from apps.profiles.models import Profile


def find_or_create_player_profile(
    phone_number: str,
    full_name: str = "",
) -> tuple[PlayerProfile, bool]:
    """
    Find an existing PlayerProfile by phone, or create a new one.

    Phone number is the global identity key. Same phone always returns the
    same profile. Different phone always creates/returns a different
    profile. There is no name-based matching and no merging. If a profile
    already exists, the existing record is returned unchanged — callers
    must not assume that passing full_name will update an existing
    profile's preferred personal name.

    Returns:
        (PlayerProfile, created: bool)
    """
    phone_obj = to_python(phone_number)
    if phone_obj and phone_obj.is_valid():
        normalized_phone = phone_obj.as_e164
    else:
        normalized_phone = str(phone_number or "").strip()

    try:
        with transaction.atomic():
            profile, created = PlayerProfile.objects.get_or_create(
                phone_number=normalized_phone,
                defaults={"full_name": full_name, "role": Profile.Role.PLAYER},
            )
        return profile, created
    except (IntegrityError, ValidationError):
        try:
            return PlayerProfile.objects.get(phone_number=normalized_phone), False
        except PlayerProfile.DoesNotExist:
            raise


def get_current_club_player(club, player_profile) -> ClubPlayer | None:
    """
    Return the last-used ClubPlayer for (club, player_profile).

    Recency is the latest Booking.club_player. If no booking exists,
    falls back to the latest ClubPlayer row for that club/profile.
    This is recommendation, not identity equality.
    """
    from apps.bookings.models import Booking

    booking = (
        Booking.objects.filter(
            club=club,
            club_player_id__isnull=False,
            club_player__player_profile=player_profile,
        )
        .select_related("club_player")
        .order_by("-created", "-id")
        .first()
    )
    if booking is not None:
        return booking.club_player

    return (
        ClubPlayer.objects.filter(
            club=club,
            player_profile=player_profile,
        )
        .order_by("-id")
        .first()
    )


def last_used_club_player_id_subquery(club):
    """
    Subquery: ClubPlayer id on the latest Booking for OuterRef PlayerProfile
    at this club. Recency is Booking.created, not a field on ClubPlayer.
    """
    from apps.bookings.models import Booking

    return Subquery(
        Booking.objects.filter(
            club=club,
            club_player_id__isnull=False,
            club_player__player_profile_id=OuterRef("pk"),
        )
        .order_by("-created", "-id")
        .values("club_player_id")[:1]
    )


def last_used_at_subquery(club):
    """
    Subquery: created datetime on the latest Booking for OuterRef ClubPlayer
    at this club. Recency is Booking.created, not a field on ClubPlayer.
    """
    from apps.bookings.models import Booking

    return Subquery(
        Booking.objects.filter(
            club=club,
            club_player_id=OuterRef("pk"),
        )
        .order_by("-created", "-id")
        .values("created")[:1]
    )


def get_last_used_club_player(club, player_profile) -> ClubPlayer | None:
    """
    Return the ClubPlayer last attached to a Booking for this
    (club, player_profile).

    Latest booking is ordered by Booking.created, then id. The booking's
    club_player.player_profile_id is the match key — that ClubPlayer row
    is the last-used version. Returns None when this person has no
    club-scoped booking with a resolved club_player.
    """
    from apps.bookings.models import Booking

    booking = (
        Booking.objects.filter(
            club=club,
            club_player_id__isnull=False,
            club_player__player_profile=player_profile,
        )
        .select_related("club_player")
        .order_by("-created", "-id")
        .first()
    )
    if booking is None:
        return None
    return booking.club_player


def get_or_create_club_player(
    club,
    player_profile: PlayerProfile,
    display_name: str,
    player_number: int | None = None,
) -> tuple[ClubPlayer, bool]:
    """
    Return the ClubPlayer for the exact identity triple, or create it.

    Identity is (club, player_profile, display_name) after strip. A different
    exact name is a different ClubPlayer. Concurrent unique races reload the
    existing row.
    """
    submitted_name = (display_name or "").strip()
    existing = ClubPlayer.objects.filter(
        club=club,
        player_profile=player_profile,
        display_name=submitted_name,
    ).first()
    if existing is not None:
        return existing, False
    try:
        with transaction.atomic(savepoint=True):
            club_player, created = ClubPlayer.objects.get_or_create(
                club=club,
                player_profile=player_profile,
                display_name=submitted_name,
                defaults={"player_number": player_number},
            )
        return club_player, created
    except (IntegrityError, ValidationError):
        return (
            ClubPlayer.objects.get(
                club=club,
                player_profile=player_profile,
                display_name=submitted_name,
            ),
            False,
        )


def get_preferred_club_player(club, player_profile) -> ClubPlayer | None:
    """
    Return the current/recommended ClubPlayer identity for (club, player_profile).
    """
    return get_current_club_player(club, player_profile)


def link_player_to_user(player_profile: PlayerProfile, user) -> PlayerProfile:
    """
    Link a PlayerProfile to an authenticated User account.

    Idempotent: no-op if already linked to the same user.
    Raises SlotyAPIException if the profile is already linked to a different user
    (account-linking conflict must be resolved explicitly — not silently overwritten).

    Returns the updated PlayerProfile.
    """
    with transaction.atomic():
        locked_profile = PlayerProfile.objects.select_for_update().get(
            pk=player_profile.pk
        )
        if locked_profile.role != Profile.Role.PLAYER:
            raise SlotyAPIException(
                status_code=409,
                code="PLAYER_PROFILE_ROLE_INVALID",
                message="This profile is not a player profile.",
            )
        if locked_profile.user_id is not None:
            if locked_profile.user_id == user.pk:
                return locked_profile
            raise SlotyAPIException(
                status_code=409,
                code="PLAYER_ALREADY_LINKED",
                message=(
                    "This player profile is already linked to a different "
                    "user account."
                ),
            )
        if getattr(user, "profile", None) is not None:
            raise SlotyAPIException(
                status_code=409,
                code="USER_ALREADY_HAS_PROFILE",
                message="This user account is already linked to a profile.",
            )
        locked_profile.user = user
        locked_profile.save(update_fields=["user", "modified"])
    return locked_profile


def format_rating_average(value) -> str | None:
    if value is None:
        return None
    return str(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def annotate_player_rating(queryset, player_profile_path: str):
    """Adds player_rating_average / player_rating_count (all clubs) without N+1."""
    ratings = (
        PlayerRating.objects.filter(player_profile_id=OuterRef(player_profile_path))
        .order_by()
        .values("player_profile_id")
    )
    return queryset.annotate(
        player_rating_average=Subquery(
            ratings.annotate(value=Avg("stars")).values("value")[:1]
        ),
        player_rating_count=Coalesce(
            Subquery(
                ratings.annotate(value=Count("id")).values("value")[:1],
                output_field=IntegerField(),
            ),
            Value(0),
        ),
    )


def get_player_rating(*, club, player_profile) -> dict:
    summary = PlayerRating.objects.filter(player_profile=player_profile).aggregate(
        average=Avg("stars"), count=Count("id")
    )
    mine = (
        PlayerRating.objects.filter(club=club, player_profile=player_profile)
        .values_list("stars", flat=True)
        .first()
    )
    return {
        "average": format_rating_average(summary["average"]),
        "count": summary["count"],
        "mine": mine,
    }


def player_can_be_rated(*, club, player_profile) -> bool:
    from apps.bookings.models import Booking

    return Booking.objects.filter(
        club=club,
        club_player__player_profile=player_profile,
        status__in=(
            Booking.Status.CONFIRMED,
            Booking.Status.COMPLETED,
            Booking.Status.NO_SHOW,
        ),
    ).exists()


def is_player_blocked(*, club, player_profile) -> bool:
    return ClubPlayerBlock.objects.filter(
        club=club, player_profile=player_profile
    ).exists()


def player_booking_stats(player_profile) -> dict:
    """Counts across all clubs; a rejected player request is not a cancellation."""
    from apps.bookings.models import Booking, BookingPaymentProof

    not_rejected = Q(payment_proof__isnull=True) | Q(
        payment_proof__review_status__in=(
            BookingPaymentProof.ReviewStatus.PENDING,
            BookingPaymentProof.ReviewStatus.ACCEPTED,
        )
    )
    return Booking.objects.filter(club_player__player_profile=player_profile).aggregate(
        bookings=Count(
            "id",
            filter=Q(status__in=(Booking.Status.CONFIRMED, Booking.Status.COMPLETED)),
        ),
        no_shows=Count("id", filter=Q(status=Booking.Status.NO_SHOW)),
        cancellations=Count(
            "id", filter=Q(status=Booking.Status.CANCELLED) & not_rejected
        ),
    )


def build_player_summary(*, club, player_profile, club_bookings) -> dict:
    """``club_bookings`` is the caller's authorized Booking queryset for this club."""
    recent = (
        club_bookings.filter(club_player__player_profile=player_profile)
        .select_related("court")
        .annotate(proof_review_status=F("payment_proof__review_status"))
        .order_by("-start_time", "-id")[:5]
    )
    club_player = get_current_club_player(club, player_profile)
    name = (club_player.display_name or "").strip() if club_player else ""
    return {
        "id": player_profile.id,
        "name": name or player_profile.full_name,
        "phone": player_profile.phone_number,
        "rating": get_player_rating(club=club, player_profile=player_profile),
        "can_rate": player_can_be_rated(club=club, player_profile=player_profile),
        "stats": player_booking_stats(player_profile),
        "recent_bookings": [
            {
                "id": booking.id,
                "court_name": booking.court.name,
                "start_time": booking.start_time,
                "status": booking.status,
                "review_status": booking.proof_review_status,
            }
            for booking in recent
        ],
        "is_blocked": is_player_blocked(club=club, player_profile=player_profile),
    }


def rate_player(*, club, player_profile, stars: int, actor) -> PlayerRating:
    if not player_can_be_rated(club=club, player_profile=player_profile):
        raise SlotyAPIException(
            status_code=status.HTTP_403_FORBIDDEN,
            code="PLAYER_RATING_NOT_ALLOWED",
            message=_("You can rate the player after they book with you."),
        )
    defaults = {"stars": stars, "rated_by": actor}
    try:
        with transaction.atomic():
            rating, _created = PlayerRating.objects.update_or_create(
                club=club, player_profile=player_profile, defaults=defaults
            )
    except IntegrityError:
        # A concurrent first rating won the unique insert; update it instead.
        rating, _created = PlayerRating.objects.update_or_create(
            club=club, player_profile=player_profile, defaults=defaults
        )
    return rating


def block_player(*, club, player_profile, actor, reason: str = "") -> ClubPlayerBlock:
    try:
        with transaction.atomic():
            block, _created = ClubPlayerBlock.objects.get_or_create(
                club=club,
                player_profile=player_profile,
                defaults={"blocked_by": actor, "reason": (reason or "").strip()},
            )
    except IntegrityError:
        block = ClubPlayerBlock.objects.get(club=club, player_profile=player_profile)
    return block


def unblock_player(*, club, player_profile) -> None:
    ClubPlayerBlock.objects.filter(club=club, player_profile=player_profile).delete()
