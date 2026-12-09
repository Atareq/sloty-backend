"""
Players serializers.

Read serializers never expose the user FK directly (privacy boundary — callers
should not need to know which User account a player is linked to).
Write serializers use phone_number as the player identity key; the club and
player_profile FKs are always injected by the view layer, never accepted from
request bodies.
"""

from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers

from apps.players.models import ClubPlayer, PlayerProfile


class PlayerProfileSerializer(serializers.ModelSerializer):
    """
    Read serializer for PlayerProfile.

    Exposes has_account (bool) rather than the raw user FK to preserve the
    privacy boundary between authentication identity and player identity.
    full_name is the player's own preferred personal name — not a club label.
    """

    phone_number = PhoneNumberField(read_only=True)
    has_account = serializers.SerializerMethodField(
        help_text="True if this player profile is linked to a user account."
    )

    class Meta:
        model = PlayerProfile
        fields = (
            "id",
            "phone_number",
            "full_name",
            "verified",
            "has_account",
            "created",
            "modified",
        )
        read_only_fields = fields

    def get_has_account(self, obj: PlayerProfile) -> bool:
        return obj.user_id is not None


class PlayerProfileCreateSerializer(serializers.Serializer):
    """
    Write serializer for find-or-create on PlayerProfile.

    Used by PlayerProfileViewSet.create. The view delegates to the service
    layer to perform the actual find-or-create logic.
    """

    phone_number = PhoneNumberField(
        help_text="E.164 phone number (e.g. +201012345678)."
    )
    full_name = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text=(
            "Optional preferred personal name. Only used if a new profile "
            "is created; never overwrites an existing profile."
        ),
    )

    def to_representation(self, instance):
        return PlayerProfileSerializer(instance, context=self.context).data


class ClubPlayerVersionSerializer(serializers.ModelSerializer):
    """Slim read serializer for a ClubPlayer nested under a profile."""

    class Meta:
        model = ClubPlayer
        fields = (
            "id",
            "display_name",
            "player_number",
        )
        read_only_fields = fields


class ClubPlayerSerializer(serializers.ModelSerializer):
    """
    Read serializer for ClubPlayer with nested PlayerProfile.
    """

    player_profile = PlayerProfileSerializer(read_only=True)
    last_used_at = serializers.DateTimeField(
        read_only=True, allow_null=True, default=None
    )

    class Meta:
        model = ClubPlayer
        fields = (
            "id",
            "player_profile",
            "display_name",
            "player_number",
            "last_used_at",
        )
        read_only_fields = fields


class ClubPlayerCreateSerializer(serializers.Serializer):
    """
    Write serializer for creating a ClubPlayer version.

    The caller supplies phone_number to identify (or create) the global
    PlayerProfile. club and player_profile FKs are never accepted from the
    request body — they are injected by perform_create.

    POSTing a new exact display_name for the same phone creates a new
    ClubPlayer; the same exact name reuses the existing row.
    """

    phone_number = PhoneNumberField(
        help_text=(
            "Phone number of the player. Used to find-or-create the global "
            "PlayerProfile."
        )
    )
    full_name = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text=(
            "Optional preferred personal name. Only used if a new "
            "PlayerProfile is created."
        ),
    )
    display_name = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text=(
            "Club-specific display name for this version. Blank uses the "
            "global full_name. Independent from PlayerProfile.full_name."
        ),
    )
    player_number = serializers.IntegerField(
        required=False,
        allow_null=True,
        default=None,
        min_value=0,
        max_value=32767,
        help_text="Optional club-internal jersey or member number.",
    )

    def to_representation(self, instance):
        return ClubPlayerSerializer(instance, context=self.context).data


class PlayerProfileWithVersionsSerializer(PlayerProfileSerializer):
    """
    Player search/list contract: global profile + this club's ClubPlayer
    versions + the recommended version id.

    Recommendation is last-used: the ClubPlayer on this person's latest
    Booking at this club (player_profile_id match). If they have never
    been booked here, fall back to the current roster version.
    """

    club_player_versions = ClubPlayerVersionSerializer(
        many=True, read_only=True, source="club_versions"
    )
    recommended_club_player_id = serializers.SerializerMethodField()

    class Meta(PlayerProfileSerializer.Meta):
        fields = PlayerProfileSerializer.Meta.fields + (
            "club_player_versions",
            "recommended_club_player_id",
        )

    def get_recommended_club_player_id(self, obj) -> int | None:
        last_used_id = getattr(obj, "last_used_club_player_id", None)
        if last_used_id is not None:
            return last_used_id
        versions = getattr(obj, "club_versions", None)
        if versions:
            return versions[0].id
        return None


class PlayerRatingSummarySerializer(serializers.Serializer):
    average = serializers.CharField(allow_null=True)
    count = serializers.IntegerField()


class PlayerRatingSerializer(PlayerRatingSummarySerializer):
    mine = serializers.IntegerField(allow_null=True)


class PlayerRatingWriteSerializer(serializers.Serializer):
    stars = serializers.IntegerField(min_value=1, max_value=5)


class PlayerBlockWriteSerializer(serializers.Serializer):
    reason = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=1000
    )


class PlayerBlockStatusSerializer(serializers.Serializer):
    is_blocked = serializers.BooleanField()


class PlayerStatsSerializer(serializers.Serializer):
    bookings = serializers.IntegerField()
    no_shows = serializers.IntegerField()
    cancellations = serializers.IntegerField()


class PlayerRecentBookingSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    court_name = serializers.CharField()
    start_time = serializers.DateTimeField()
    status = serializers.CharField()
    review_status = serializers.ChoiceField(
        choices=("PENDING", "ACCEPTED", "REJECTED"), allow_null=True
    )


class PlayerSummarySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    phone = PhoneNumberField()
    rating = PlayerRatingSerializer()
    can_rate = serializers.BooleanField()
    stats = PlayerStatsSerializer()
    recent_bookings = PlayerRecentBookingSerializer(many=True)
    is_blocked = serializers.BooleanField()
