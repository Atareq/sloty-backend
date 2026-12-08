from django.db.models import Subquery
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.generics import RetrieveAPIView
from rest_framework.mixins import ListModelMixin, RetrieveModelMixin, UpdateModelMixin
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import GenericViewSet
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from apps.accounts.filters import UserFilter
from apps.accounts.models import User
from apps.accounts.permissions import CanAccessUsers
from apps.accounts.serializers import (
    PasswordChangeSerializer,
    PlayerRegistrationSerializer,
    SlotyTokenObtainPairSerializer,
    SlotyTokenRefreshSerializer,
    TokenPairSerializer,
    UserListSerializer,
    UserMeSerializer,
    UserUpdateSerializer,
)
from apps.profiles.models import Profile


class SlotyTokenObtainPairView(TokenObtainPairView):
    serializer_class = SlotyTokenObtainPairSerializer


class SlotyTokenRefreshView(TokenRefreshView):
    serializer_class = SlotyTokenRefreshSerializer


@extend_schema(
    tags=["Accounts"], request=PasswordChangeSerializer, responses={204: None}
)
class PasswordChangeAPIView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request, *args, **kwargs):
        serializer = PasswordChangeSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(
    tags=["Accounts"],
    request=PlayerRegistrationSerializer,
    responses={201: TokenPairSerializer},
    description=(
        "Player self sign-up with phone + password + name. Links the new account "
        "to the existing PlayerProfile for that phone (or creates it) and returns "
        "a JWT pair, so the player is logged in immediately."
    ),
)
class PlayerRegistrationAPIView(APIView):
    permission_classes = (AllowAny,)
    # Ignore any stale Bearer token: sign-up is always anonymous.
    authentication_classes = ()

    def post(self, request, *args, **kwargs):
        serializer = PlayerRegistrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)


@extend_schema(tags=["Accounts"], responses=UserMeSerializer)
class MeAPIView(RetrieveAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = UserMeSerializer

    def get_object(self):
        return User.objects.select_related(
            "profile__created_by__user", "profile__player_profile"
        ).get(pk=self.request.user.pk)


@extend_schema_view(
    list=extend_schema(tags=["Accounts"], responses=UserListSerializer),
    retrieve=extend_schema(tags=["Accounts"], responses=UserListSerializer),
    partial_update=extend_schema(
        tags=["Accounts"],
        request=UserUpdateSerializer,
        responses=UserListSerializer,
    ),
)
class UserViewSet(
    ListModelMixin,
    RetrieveModelMixin,
    UpdateModelMixin,
    GenericViewSet,
):
    queryset = User.objects.select_related("profile__created_by").order_by("id")
    permission_classes = (CanAccessUsers,)
    filter_backends = (DjangoFilterBackend,)
    filterset_class = UserFilter
    http_method_names = ("get", "patch", "head", "options")

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return User.objects.none()

        user = self.request.user
        if not (user and user.is_authenticated):
            return User.objects.none()

        profile = getattr(user, "profile", None)
        if profile and profile.is_enabled and profile.role == Profile.Role.ADMIN:
            return User.objects.select_related("profile__created_by").order_by("id")
        if not profile or not profile.is_enabled or profile.role != Profile.Role.OWNER:
            return User.objects.none()
        owned_club_ids = profile.owner_profile.clubs.values("id")
        staff_user_ids = Profile.objects.filter(
            role=Profile.Role.STAFF,
            is_enabled=True,
            staff_profile__club_id__in=owned_club_ids,
        ).values("user_id")

        return (
            User.objects.filter(id__in=Subquery(staff_user_ids))
            .select_related("profile__created_by")
            .order_by("id")
        )

    def get_serializer_class(self):
        if self.action in {"partial_update", "update"}:
            return UserUpdateSerializer
        return UserListSerializer
