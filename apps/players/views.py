"""
Players views.

ClubPlayerViewSet — club-scoped list/create/retrieve via Authorization Spine v2.
PlayerProfileViewSet — club-scope-gated access to global profiles,
    list restricted to profiles linked to the current club, including that
    club's ClubPlayer versions and the recommended (last-used) version.
"""

from django.db.models import Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.mixins import CreateModelMixin, ListModelMixin, RetrieveModelMixin
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from apps.common.authorization.mixins import (
    ClubScopedViewMixin,
    SlotyScopedResourceMixin,
)
from apps.common.authorization.permissions import SlotyBasePermission
from apps.common.authorization.querysets import scoped_queryset
from apps.common.authorization.scopes import ResourceScope
from apps.players.filters import (
    ClubPlayerFilterSet,
    ClubPlayerOrderingFilter,
    PlayerProfileFilterSet,
)
from apps.players.models import ClubPlayer, ClubPlayerBlock, PlayerProfile
from apps.players.serializers import (
    ClubPlayerCreateSerializer,
    ClubPlayerSerializer,
    PlayerBlockStatusSerializer,
    PlayerBlockWriteSerializer,
    PlayerProfileCreateSerializer,
    PlayerProfileWithVersionsSerializer,
    PlayerRatingSerializer,
    PlayerRatingWriteSerializer,
    PlayerSummarySerializer,
)
from apps.players.services import (
    block_player,
    build_player_summary,
    find_or_create_player_profile,
    get_or_create_club_player,
    get_player_rating,
    last_used_at_subquery,
    last_used_club_player_id_subquery,
    rate_player,
    unblock_player,
)


@extend_schema_view(
    list=extend_schema(tags=["Players"], responses=ClubPlayerSerializer),
    create=extend_schema(
        tags=["Players"],
        request=ClubPlayerCreateSerializer,
        responses=ClubPlayerSerializer,
    ),
    retrieve=extend_schema(tags=["Players"], responses=ClubPlayerSerializer),
)
class ClubPlayerViewSet(
    SlotyScopedResourceMixin,
    ListModelMixin,
    CreateModelMixin,
    RetrieveModelMixin,
    GenericViewSet,
):
    """
    Club-scoped list/create/retrieve for ClubPlayer records.

    Authorization: ClubPlayer.authorization_config declares default_scope="club".
    scoped_queryset() enforces the club boundary — cross-club row access is
    structurally impossible. SlotyBasePermission + ROLE_PERMISSIONS["ClubPlayerViewSet"]
    gate the create action.

    The PlayerProfile is found-or-created globally by phone_number during
    perform_create; the club FK is injected from the resolved access context.
    """

    authorization_model = ClubPlayer
    authorization_scope = ResourceScope.CLUB
    authorization_select_related = ("player_profile",)
    permission_classes = (SlotyBasePermission,)
    filter_backends = (DjangoFilterBackend, ClubPlayerOrderingFilter)
    http_method_names = ("get", "post", "head", "options")
    filterset_class = ClubPlayerFilterSet
    ordering_fields = ("last_used_at", "created")
    ordering = ("-last_used_at", "id")

    def filter_scoped_queryset(self, queryset):
        club = self.get_access_context().club
        return queryset.annotate(last_used_at=last_used_at_subquery(club))

    def get_serializer_class(self):
        if self.action == "create":
            return ClubPlayerCreateSerializer
        return ClubPlayerSerializer

    def perform_create(self, serializer):
        data = serializer.validated_data
        club = self.get_access_context().club
        display_name = data.get("display_name", "")
        player_number = data.get("player_number")

        profile, _created = find_or_create_player_profile(
            phone_number=data["phone_number"],
            full_name=data.get("full_name", ""),
        )
        club_player, _created = get_or_create_club_player(
            club,
            profile,
            display_name=display_name,
            player_number=player_number,
        )
        serializer.instance = club_player

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        response_data = serializer.to_representation(serializer.instance)
        headers = self.get_success_headers(response_data)
        return Response(response_data, status=status.HTTP_201_CREATED, headers=headers)


@extend_schema_view(
    list=extend_schema(
        tags=["Players"],
        responses=PlayerProfileWithVersionsSerializer,
    ),
    create=extend_schema(
        tags=["Players"],
        request=PlayerProfileCreateSerializer,
        responses=PlayerProfileWithVersionsSerializer,
    ),
    retrieve=extend_schema(
        tags=["Players"], responses=PlayerProfileWithVersionsSerializer
    ),
)
class PlayerProfileViewSet(
    ClubScopedViewMixin,
    ListModelMixin,
    CreateModelMixin,
    RetrieveModelMixin,
    GenericViewSet,
):
    """
    Profile-scope-gated access to global PlayerProfile records.

    List/retrieve include this club's ClubPlayer versions and the
    recommended (last-used, else current) version id so staff can search
    a person and pick a historical club identity when creating a booking.

    List is restricted to profiles that have at least one ClubPlayer in the
    current club — clubs cannot browse profiles that have never been registered
    with them. The profile rows themselves are global (one row per phone number),
    but visibility here is club-bounded.

    Create (POST) is a find-or-create by phone number: if the profile already
    exists globally, the existing record is returned with 200. If it is new,
    201 is returned. This is the mechanism for pre-registering a player before
    booking. Create does not invent a ClubPlayer version by itself.
    """

    permission_classes = (SlotyBasePermission,)
    filter_backends = (DjangoFilterBackend,)
    http_method_names = ("get", "post", "put", "delete", "head", "options")
    filterset_class = PlayerProfileFilterSet

    def get_serializer_class(self):
        if self.action == "create":
            return PlayerProfileCreateSerializer
        if self.action == "summary":
            return PlayerSummarySerializer
        if self.action == "rating":
            return PlayerRatingWriteSerializer
        if self.action in {"block", "unblock"}:
            return PlayerBlockWriteSerializer
        return PlayerProfileWithVersionsSerializer

    def club_bookings(self):
        from apps.bookings.models import Booking

        return scoped_queryset(self.access_context, Booking, scope=ResourceScope.COURT)

    def get_club_player_profile(self, *, allow_blocked=False):
        # 404 unless the player booked or requested here (or is blocked here).
        profile = get_object_or_404(PlayerProfile, pk=self.kwargs["pk"])
        if self.club_bookings().filter(club_player__player_profile=profile).exists():
            return profile
        if (
            allow_blocked
            and ClubPlayerBlock.objects.filter(
                club=self.access_context.club, player_profile=profile
            ).exists()
        ):
            return profile
        raise Http404

    @extend_schema(
        tags=["Players"],
        responses=PlayerSummarySerializer,
        description=(
            "Owner/Admin/Staff. 404 unless the player booked or requested here. "
            "stats and rating average/count cover all clubs."
        ),
    )
    @action(detail=True, methods=["get"])
    def summary(self, request, *args, **kwargs):
        profile = self.get_club_player_profile()
        data = build_player_summary(
            club=self.access_context.club,
            player_profile=profile,
            club_bookings=self.club_bookings(),
        )
        return Response(PlayerSummarySerializer(data).data)

    @extend_schema(
        tags=["Players"],
        request=PlayerRatingWriteSerializer,
        responses=PlayerRatingSerializer,
        description="Owner/Admin. 403 PLAYER_RATING_NOT_ALLOWED if can_rate is false.",
    )
    @action(detail=True, methods=["put"])
    def rating(self, request, *args, **kwargs):
        profile = self.get_club_player_profile()
        serializer = PlayerRatingWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        club = self.access_context.club
        rate_player(
            club=club,
            player_profile=profile,
            stars=serializer.validated_data["stars"],
            actor=self.access_context.profile,
        )
        rating = get_player_rating(club=club, player_profile=profile)
        return Response(PlayerRatingSerializer(rating).data)

    @extend_schema(
        tags=["Players"],
        request=PlayerBlockWriteSerializer,
        responses=PlayerBlockStatusSerializer,
        description="Owner/Admin. Idempotent.",
    )
    @action(detail=True, methods=["post"])
    def block(self, request, *args, **kwargs):
        profile = self.get_club_player_profile(allow_blocked=True)
        serializer = PlayerBlockWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        block_player(
            club=self.access_context.club,
            player_profile=profile,
            actor=self.access_context.profile,
            reason=serializer.validated_data["reason"],
        )
        return Response(PlayerBlockStatusSerializer({"is_blocked": True}).data)

    @extend_schema(
        tags=["Players"],
        request=None,
        responses=PlayerBlockStatusSerializer,
        description="Owner/Admin. Idempotent.",
    )
    @action(detail=True, methods=["delete"], url_path="block")
    def unblock(self, request, *args, **kwargs):
        profile = self.get_club_player_profile(allow_blocked=True)
        unblock_player(club=self.access_context.club, player_profile=profile)
        return Response(PlayerBlockStatusSerializer({"is_blocked": False}).data)

    def _club_player_prefetch(self, club):
        return Prefetch(
            "club_players",
            queryset=ClubPlayer.objects.filter(club=club).order_by("-id"),
            to_attr="club_versions",
        )

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PlayerProfile.objects.none()
        club = self.access_context.club
        return (
            PlayerProfile.objects.filter(club_players__club=club)
            .distinct()
            .annotate(last_used_club_player_id=last_used_club_player_id_subquery(club))
            .prefetch_related(self._club_player_prefetch(club))
            .order_by("id")
        )

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.validated_data
        profile, created = find_or_create_player_profile(
            phone_number=data["phone_number"],
            full_name=data.get("full_name", ""),
        )
        club = self.access_context.club
        profile = (
            PlayerProfile.objects.filter(pk=profile.pk)
            .annotate(last_used_club_player_id=last_used_club_player_id_subquery(club))
            .prefetch_related(self._club_player_prefetch(club))
            .get()
        )
        response_status = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return Response(
            PlayerProfileWithVersionsSerializer(
                profile, context=self.get_serializer_context()
            ).data,
            status=response_status,
        )
