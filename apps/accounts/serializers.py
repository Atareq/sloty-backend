from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers, status
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.serializers import (
    TokenObtainPairSerializer,
    TokenRefreshSerializer,
)

from apps.accounts.models import User
from apps.clubs.models import Club
from apps.common.exceptions import SlotyAPIException
from apps.profiles.models import Profile


def get_token_name(user):
    return user.get_display_name()


def get_profile_for_token_context(*, user, club):
    profile = getattr(user, "profile", None)
    if profile is None or not profile.is_enabled:
        return None
    if profile.role == Profile.Role.ADMIN:
        return profile
    if (
        profile.role == Profile.Role.OWNER
        and getattr(profile, "owner_profile", None)
        and profile.owner_profile.clubs.filter(pk=club.pk).exists()
    ):
        return profile
    staff_profile = getattr(profile, "staff_profile", None)
    if (
        profile.role == Profile.Role.STAFF
        and staff_profile is not None
        and staff_profile.club_id == club.pk
    ):
        return profile
    return None


def build_token_claims(*, user, club_slug=None):
    claims = {
        "user_id": user.id,
        "role": "",
        "name": get_token_name(user),
    }

    profile = getattr(user, "profile", None)
    if profile is not None and profile.is_enabled:
        claims["role"] = profile.role

    if not club_slug:
        return claims

    try:
        club = Club.objects.get(slug=club_slug)
    except Club.DoesNotExist as exc:
        raise serializers.ValidationError(
            {"club_slug": "Invalid club context."}
        ) from exc

    if profile and profile.is_enabled and profile.role == Profile.Role.ADMIN:
        claims["club_id"] = club.id
        return claims

    profile = get_profile_for_token_context(user=user, club=club)
    if profile is None:
        raise SlotyAPIException(
            status_code=status.HTTP_403_FORBIDDEN,
            code="CLUB_ACCESS_REVOKED",
            message="Your access to the selected club is no longer active.",
            details={
                "club_slug": club.slug,
            },
        )

    claims["role"] = profile.role
    claims["club_id"] = club.id
    if profile.role == Profile.Role.STAFF:
        court_ids = list(
            profile.staff_profile.court_accesses.values_list("court_id", flat=True)
        )
        if len(court_ids) == 1:
            claims["court_id"] = court_ids[0]
    return claims


class SlotyTokenObtainPairSerializer(TokenObtainPairSerializer):
    club_slug = serializers.SlugField(required=False, allow_blank=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields[self.username_field] = PhoneNumberField()

    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        for key, value in build_token_claims(user=user).items():
            token[key] = value
        return token

    def validate(self, attrs):
        club_slug = attrs.pop("club_slug", "")
        super().validate(attrs)

        claims = build_token_claims(user=self.user, club_slug=club_slug or None)
        refresh = self.get_token(self.user)
        for key, value in claims.items():
            refresh[key] = value

        return {
            "refresh": str(refresh),
            "access": str(refresh.access_token),
        }


class SlotyTokenRefreshSerializer(TokenRefreshSerializer):
    """Preserve SimpleJWT refresh behavior while revalidating the user state."""

    def validate(self, attrs):
        refresh = self.token_class(attrs["refresh"])
        JWTAuthentication().get_user(refresh)
        return super().validate(attrs)


class PasswordChangeSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True, trim_whitespace=False)
    new_password = serializers.CharField(write_only=True, trim_whitespace=False)
    new_password_confirmation = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
    )

    def validate_current_password(self, value):
        if not self.context["request"].user.check_password(value):
            raise serializers.ValidationError("Current password is incorrect.")
        return value

    def validate(self, attrs):
        if attrs["new_password"] != attrs["new_password_confirmation"]:
            raise serializers.ValidationError(
                {"new_password_confirmation": "Passwords do not match."}
            )

        try:
            validate_password(attrs["new_password"], self.context["request"].user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"new_password": exc.messages}) from exc

        return attrs

    def save(self, **kwargs):
        user = self.context["request"].user
        user.set_password(self.validated_data["new_password"])
        user.save(update_fields=["password"])
        return user


class AccountCreatorSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class PlayerIdentitySerializer(serializers.Serializer):
    full_name = serializers.CharField()
    phone_number = PhoneNumberField()


class UserMeSerializer(serializers.ModelSerializer):
    account_created_by = serializers.SerializerMethodField()
    player = serializers.SerializerMethodField()
    profile_role = serializers.CharField(
        source="profile.role", read_only=True, allow_null=True
    )
    phone_number = PhoneNumberField(read_only=True)

    class Meta:
        model = User
        fields = (
            "id",
            "phone_number",
            "email",
            "first_name",
            "last_name",
            "is_active",
            "profile_role",
            "account_created_by",
            "player",
        )
        read_only_fields = fields

    @extend_schema_field(PlayerIdentitySerializer(allow_null=True))
    def get_player(self, obj):
        """Return the player's own identity for PLAYER accounts, else null."""
        profile = getattr(obj, "profile", None)
        if profile is None or profile.role != Profile.Role.PLAYER:
            return None
        player_profile = getattr(profile, "player_profile", None)
        if player_profile is None:
            return None
        return PlayerIdentitySerializer(player_profile).data

    @extend_schema_field(AccountCreatorSerializer(allow_null=True))
    def get_account_created_by(self, obj):
        profile = getattr(obj, "profile", None)
        creator = getattr(profile, "created_by", None)
        if creator is None:
            return None
        creator_user = creator.user
        return AccountCreatorSerializer(
            {
                "id": creator.id,
                "name": get_token_name(creator_user) if creator_user else str(creator),
            }
        ).data


class UserListSerializer(serializers.ModelSerializer):
    created_by = serializers.PrimaryKeyRelatedField(
        source="profile.created_by", read_only=True
    )
    profile_role = serializers.CharField(
        source="profile.role", read_only=True, allow_null=True
    )
    phone_number = PhoneNumberField(read_only=True)

    class Meta:
        model = User
        fields = (
            "id",
            "phone_number",
            "email",
            "first_name",
            "last_name",
            "is_active",
            "profile_role",
            "created_by",
        )
        read_only_fields = fields


class UserCreateSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True)
    phone_number = PhoneNumberField(required=True)

    class Meta:
        model = User
        fields = (
            "id",
            "phone_number",
            "password",
            "email",
            "first_name",
            "last_name",
            "is_active",
        )
        read_only_fields = ("id",)
        extra_kwargs = {
            "email": {"required": True},
        }

    def validate(self, attrs):
        forbidden_fields = {
            "role",
            "club",
            "court",
            "membership",
            "memberships",
        }
        submitted_forbidden_fields = forbidden_fields.intersection(self.initial_data)
        if submitted_forbidden_fields:
            raise serializers.ValidationError(
                {
                    field_name: "This field is not accepted by this endpoint."
                    for field_name in sorted(submitted_forbidden_fields)
                }
            )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        password = validated_data.pop("password")
        validated_data.pop("created_by_profile", None)
        return User.objects.create_user(
            password=password,
            is_staff=False,
            is_superuser=False,
            **validated_data,
        )

    def to_representation(self, instance):
        return UserListSerializer(instance, context=self.context).data


class UserUpdateSerializer(serializers.ModelSerializer):
    phone_number = PhoneNumberField(required=False)

    class Meta:
        model = User
        fields = (
            "email",
            "first_name",
            "last_name",
            "phone_number",
            "is_active",
        )

    def validate(self, attrs):
        request = self.context.get("request")
        profile = getattr(getattr(request, "user", None), "profile", None)
        if profile and profile.role == Profile.Role.OWNER:
            submitted_fields = set(self.initial_data or {})
            forbidden_fields = submitted_fields - {"is_active"}
            if forbidden_fields:
                raise serializers.ValidationError(
                    {
                        field: "Club Owners may update only is_active."
                        for field in sorted(forbidden_fields)
                    }
                )
        return attrs

    def to_representation(self, instance):
        return UserListSerializer(instance, context=self.context).data


PLAYER_PASSWORD_MIN_LENGTH = 6


class PlayerRegistrationSerializer(serializers.Serializer):
    """
    Self sign-up for players: phone + password + own name.

    Creates the authentication ``User`` and links it to the global
    ``PlayerProfile`` for that phone (find-or-create). A profile created earlier
    by club staff keeps its id and booking history. Email is not collected.
    """

    phone_number = PhoneNumberField()
    password = serializers.CharField(write_only=True, trim_whitespace=False)
    full_name = serializers.CharField(max_length=255, trim_whitespace=True)

    def validate_password(self, value):
        if len(value) < PLAYER_PASSWORD_MIN_LENGTH:
            raise serializers.ValidationError(
                _("Password must be at least 6 characters."),
                code="PASSWORD_TOO_SHORT",
            )
        return value

    def validate_full_name(self, value):
        if not value.strip():
            raise serializers.ValidationError(_("Name is required."), code="required")
        return value.strip()

    def create(self, validated_data):
        from apps.players.services import (
            find_or_create_player_profile,
            link_player_to_user,
        )

        phone_number = validated_data["phone_number"]
        with transaction.atomic():
            if User.objects.filter(phone_number=phone_number).exists():
                raise SlotyAPIException(
                    status_code=status.HTTP_409_CONFLICT,
                    code="PHONE_ALREADY_REGISTERED",
                    message=_("This phone number already has an account."),
                )
            user = User.objects.create_user(
                phone_number=phone_number,
                password=validated_data["password"],
            )
            player_profile, _created = find_or_create_player_profile(
                phone_number=str(phone_number),
                full_name=validated_data["full_name"],
            )
            player_profile = link_player_to_user(player_profile, user)
            # The player owns their preferred personal name (clubs never edit it).
            if player_profile.full_name != validated_data["full_name"]:
                player_profile.full_name = validated_data["full_name"]
                player_profile.save(update_fields=["full_name", "modified"])
        return user

    def to_representation(self, user):
        refresh = SlotyTokenObtainPairSerializer.get_token(user)
        return {"refresh": str(refresh), "access": str(refresh.access_token)}


class TokenPairSerializer(serializers.Serializer):
    refresh = serializers.CharField()
    access = serializers.CharField()
