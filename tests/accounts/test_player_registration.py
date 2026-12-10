"""Player self sign-up: phone + password + name, no email, no OTP."""

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounts.models import User
from apps.players.models import PlayerProfile
from apps.profiles.models import Profile
from tests.profile_factories import (
    create_admin_user,
    create_player_profile,
    next_test_phone,
)


class PlayerRegistrationAPITests(APITestCase):
    def register(self, **overrides):
        payload = {
            "phone_number": overrides.pop("phone_number", next_test_phone()),
            "password": "123456",
            "full_name": "كريم حسن",
        }
        payload.update(overrides)
        return (
            self.client.post(reverse("player-register"), payload, format="json"),
            payload,
        )

    def test_creates_user_and_player_profile_and_returns_tokens(self):
        response, payload = self.register()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(set(response.data), {"access", "refresh"})
        user = User.objects.get(phone_number=payload["phone_number"])
        self.assertEqual(user.email, "")
        self.assertTrue(user.check_password("123456"))
        profile = PlayerProfile.objects.get(phone_number=payload["phone_number"])
        self.assertEqual(profile.user_id, user.id)
        self.assertEqual(profile.role, Profile.Role.PLAYER)
        self.assertEqual(profile.full_name, "كريم حسن")
        self.assertEqual(AccessToken(response.data["access"])["role"], "PLAYER")

    def test_links_existing_staff_created_profile_and_keeps_its_id(self):
        phone = next_test_phone()
        existing = create_player_profile(phone, full_name="")

        response, _payload = self.register(phone_number=phone, full_name="Ahmed")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        existing.refresh_from_db()
        self.assertIsNotNone(existing.user_id)
        self.assertEqual(existing.full_name, "Ahmed")
        self.assertEqual(PlayerProfile.objects.filter(phone_number=phone).count(), 1)

    def test_rejects_phone_that_already_has_an_account(self):
        admin_user = create_admin_user()

        response, _payload = self.register(phone_number=str(admin_user.phone_number))

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "PHONE_ALREADY_REGISTERED")

    def test_password_needs_at_least_six_characters(self):
        response, payload = self.register(password="12345")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["code"], "VALIDATION_ERROR")
        self.assertEqual(
            response.data["field_errors"]["password"][0]["code"], "PASSWORD_TOO_SHORT"
        )
        self.assertFalse(
            User.objects.filter(phone_number=payload["phone_number"]).exists()
        )

    def test_requires_valid_phone_and_name(self):
        response, _payload = self.register(phone_number="123", full_name="   ")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("phone_number", response.data["field_errors"])
        self.assertIn("full_name", response.data["field_errors"])

    def test_ignores_stale_bearer_token(self):
        self.client.credentials(HTTP_AUTHORIZATION="Bearer not-a-real-token")

        response, _payload = self.register()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_player_can_log_in_and_me_returns_player_identity(self):
        _response, payload = self.register()

        login = self.client.post(
            reverse("token_obtain_pair"),
            {"phone_number": payload["phone_number"], "password": "123456"},
            format="json",
        )
        self.assertEqual(login.status_code, status.HTTP_200_OK)

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")
        me = self.client.get(reverse("me"))

        self.assertEqual(me.status_code, status.HTTP_200_OK)
        self.assertEqual(me.data["profile_role"], "PLAYER")
        self.assertEqual(
            me.data["player"],
            {"full_name": "كريم حسن", "phone_number": payload["phone_number"]},
        )

    def test_me_player_block_is_null_for_non_players(self):
        admin_user = create_admin_user()
        self.client.force_authenticate(admin_user)

        me = self.client.get(reverse("me"))

        self.assertIsNone(me.data["player"])
