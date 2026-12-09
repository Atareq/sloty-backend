from django.urls import path

from apps.players.views import ClubPlayerViewSet, PlayerProfileViewSet

# ClubPlayer — club-scoped CRUD
club_player_list = ClubPlayerViewSet.as_view(
    {
        "get": "list",
        "post": "create",
    }
)
club_player_detail = ClubPlayerViewSet.as_view(
    {
        "get": "retrieve",
    }
)

# PlayerProfile — club-scope-gated global profile access
player_profile_list = PlayerProfileViewSet.as_view(
    {
        "get": "list",
        "post": "create",
    }
)
player_profile_detail = PlayerProfileViewSet.as_view(
    {
        "get": "retrieve",
    }
)
# Owner review of player requests (same player-profiles/{id}/ path)
player_profile_summary = PlayerProfileViewSet.as_view({"get": "summary"})
player_profile_rating = PlayerProfileViewSet.as_view({"put": "rating"})
player_profile_block = PlayerProfileViewSet.as_view(
    {
        "post": "block",
        "delete": "unblock",
    }
)

urlpatterns = [
    # Club-scoped player roster
    path(
        "clubs/<slug:club_slug>/players/",
        club_player_list,
        name="club-player-list",
    ),
    path(
        "clubs/<slug:club_slug>/players/<int:pk>/",
        club_player_detail,
        name="club-player-detail",
    ),
    # Global player profiles (Profile-scope-gated; list is club-linked only)
    path(
        "clubs/<slug:club_slug>/player-profiles/",
        player_profile_list,
        name="club-player-profile-list",
    ),
    path(
        "clubs/<slug:club_slug>/player-profiles/<int:pk>/",
        player_profile_detail,
        name="club-player-profile-detail",
    ),
    path(
        "clubs/<slug:club_slug>/player-profiles/<int:pk>/summary/",
        player_profile_summary,
        name="club-player-profile-summary",
    ),
    path(
        "clubs/<slug:club_slug>/player-profiles/<int:pk>/rating/",
        player_profile_rating,
        name="club-player-profile-rating",
    ),
    path(
        "clubs/<slug:club_slug>/player-profiles/<int:pk>/block/",
        player_profile_block,
        name="club-player-profile-block",
    ),
]
