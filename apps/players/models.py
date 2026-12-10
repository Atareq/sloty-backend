"""
PlayerProfile — global customer identity (keyed by phone number).
ClubPlayer    — club-local representation of a player.

Identity boundary:
  PlayerProfile is GLOBAL — no authorization_config. Phone uniqueness is the
  identity constraint; it is not club-scoped at the row level. Access is gated
  by Profile scope at the API layer (club access required to call any
  endpoint), but the player profile row itself is shared across clubs.

  ClubPlayer IS club-scoped. It declares authorization_config with
  default_scope="club" and is served exclusively through the Authorization
  Spine v2 (SlotyScopedResourceMixin + scoped_queryset). Clubs cannot read or
  write each other's ClubPlayer rows.

  ClubPlayer identity is club + player_profile + exact display_name.
  Historical Booking.club_player relationships remain intact. Last-used
  recency is derived from the latest Booking, not from a version chain.

PlayerRating / ClubPlayerBlock key on (club, player_profile), not ClubPlayer:
  a player can have several ClubPlayer rows in one club.
"""

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from phonenumber_field.modelfields import PhoneNumberField

from apps.clubs.models import Club
from apps.common.models import SlotyCreatedModel, SlotyTimeStampedModel
from apps.profiles.models import Profile


class PlayerProfile(Profile):
    """
    Global customer identity record.

    A player does not need a user account. Phone number is the unique identity
    key. Same phone = same PlayerProfile. Different phone = different
    PlayerProfile. There is no name-based matching, no automatic merging,
    and no identity transfer when a phone number changes.

    full_name is the player's own preferred personal name. Clubs do not
    control it and it is never auto-synchronized with ClubPlayer.display_name.

    The inherited Profile.user field may be populated later to link the player
    to an account (account linking phase — separate task).

    This model does NOT declare authorization_config because it has no club
    boundary at the DB row level. Access control is enforced at the API layer
    via Profile club-scope checks.
    """

    phone_number = PhoneNumberField(
        unique=True,
        db_index=True,
        help_text="Global identity key. Must be unique across all players.",
    )
    full_name = models.CharField(
        max_length=255,
        blank=True,
        help_text=(
            "Player's own preferred personal name. Clubs do not overwrite "
            "this; club-local naming lives on ClubPlayer.display_name and "
            "is never auto-synchronized with this field."
        ),
    )
    verified = models.BooleanField(
        default=False,
        help_text=(
            "Verification state is independent from authentication. "
            "A player is not verified until an explicit verification step runs."
        ),
    )

    class Meta:
        default_related_name = "player_profile"
        indexes = [
            models.Index(fields=["phone_number"]),
        ]

    def __str__(self) -> str:
        return f"PlayerProfile({self.phone_number})"


class ClubPlayer(models.Model):
    """
    Club-local representation of a player.

    Each club controls its own naming and numbering of a player independently.
    The same PlayerProfile may have different display_name and player_number
    values at different clubs — both are valid and expected.

    Identity is club + player_profile + exact display_name. A different exact
    name is a different ClubPlayer. Historical Booking.club_player
    relationships remain intact. Last-used recency is derived from bookings.

    Authorization Spine v2: default_scope="club".
    """

    club = models.ForeignKey(
        Club,
        on_delete=models.CASCADE,
        related_name="club_players",
    )
    player_profile = models.ForeignKey(
        PlayerProfile,
        on_delete=models.CASCADE,
        related_name="club_players",
    )
    display_name = models.CharField(
        max_length=255,
        blank=True,
        help_text=(
            "Club-specific name for this player. Independent from "
            "PlayerProfile.full_name and never auto-synchronized with it."
        ),
    )
    player_number = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Club-internal jersey or member number.",
    )

    authorization_config = {
        "scopes": {
            "club": {"path": "club"},
        },
        "default_scope": "club",
        "select_related": ("club", "player_profile"),
        "prefetch_related": (),
    }

    class Meta:
        indexes = [
            models.Index(fields=["club"]),
            models.Index(fields=["player_profile"]),
            models.Index(fields=["club", "player_profile"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["club", "player_profile", "display_name"],
                name="unique_club_player_identity",
            ),
        ]

    def __str__(self) -> str:
        label = self.display_name or str(self.player_profile)
        return f"ClubPlayer({self.club_id}, {label})"


class PlayerRating(SlotyTimeStampedModel):
    """One club's 1-5 stars for a player; rating again replaces them."""

    club = models.ForeignKey(
        Club,
        on_delete=models.CASCADE,
        related_name="player_ratings",
    )
    player_profile = models.ForeignKey(
        PlayerProfile,
        on_delete=models.CASCADE,
        related_name="ratings",
    )
    stars = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)],
    )
    rated_by = models.ForeignKey(
        Profile,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="given_player_ratings",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["club", "player_profile"],
                name="unique_player_rating_per_club",
            ),
            models.CheckConstraint(
                check=Q(stars__gte=1) & Q(stars__lte=5),
                name="player_rating_stars_1_to_5",
            ),
        ]

    def __str__(self) -> str:
        return f"PlayerRating({self.club_id}, {self.player_profile_id}, {self.stars})"


class ClubPlayerBlock(SlotyCreatedModel):
    """The player cannot send online requests to this club; unblock deletes it."""

    club = models.ForeignKey(
        Club,
        on_delete=models.CASCADE,
        related_name="player_blocks",
    )
    player_profile = models.ForeignKey(
        PlayerProfile,
        on_delete=models.CASCADE,
        related_name="club_blocks",
    )
    reason = models.TextField(blank=True)
    blocked_by = models.ForeignKey(
        Profile,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="player_blocks_made",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["club", "player_profile"],
                name="unique_club_player_block",
            ),
        ]

    def __str__(self) -> str:
        return f"ClubPlayerBlock({self.club_id}, {self.player_profile_id})"
