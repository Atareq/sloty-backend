from django.urls import path
from rest_framework.routers import DefaultRouter

from apps.accounts.views import (
    MeAPIView,
    PasswordChangeAPIView,
    PlayerRegistrationAPIView,
    UserViewSet,
)

router = DefaultRouter()
router.register("users", UserViewSet, basename="user")

urlpatterns = [
    path(
        "auth/password/change/",
        PasswordChangeAPIView.as_view(),
        name="password-change",
    ),
    path(
        "auth/player/register/",
        PlayerRegistrationAPIView.as_view(),
        name="player-register",
    ),
    path("me/", MeAPIView.as_view(), name="me"),
    *router.urls,
]
