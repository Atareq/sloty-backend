from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.mixins import (
    CreateModelMixin,
    ListModelMixin,
    RetrieveModelMixin,
    UpdateModelMixin,
)
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from apps.bookings.filters import (
    BookingAttemptFilter,
    BookingFilter,
    BookingRequestFilter,
)
from apps.bookings.models import Booking, BookingAttempt, BookingPaymentProof
from apps.bookings.serializers import (
    BookingAttemptDetailSerializer,
    BookingAttemptDismissSerializer,
    BookingAttemptListSerializer,
    BookingCancellationPreviewResponseSerializer,
    BookingCancelSerializer,
    BookingCompleteSerializer,
    BookingCreateSerializer,
    BookingDetailSerializer,
    BookingEndRecurrenceSerializer,
    BookingExpireSerializer,
    BookingListSerializer,
    BookingNoShowSerializer,
    BookingRecurrenceNextSerializer,
    BookingRescheduleSerializer,
    BookingSlotQuerySerializer,
    BookingSlotsResponseSerializer,
    BookingUpdateSerializer,
    ClubBookingRequestSerializer,
    PaymentProofAcceptSerializer,
    PaymentProofRejectSerializer,
    PlayerBookingRequestCreateSerializer,
    PlayerBookingRequestSerializer,
)
from apps.bookings.services import (
    accept_player_payment_proof,
    build_cancellation_preview,
    cancel_booking,
    complete_booking,
)
from apps.bookings.services import (
    create_player_booking_request as create_player_booking_request_service,
)
from apps.bookings.services import (
    dismiss_booking_attempt,
    end_booking_recurrence,
    expire_booking,
    generate_booking_slots,
    no_show_booking,
    preview_recurrence_next,
    reject_player_payment_proof,
    reschedule_booking,
)
from apps.common.authorization.mixins import (
    ClubScopedViewMixin,
    SlotyScopedResourceMixin,
)
from apps.common.authorization.permissions import SlotyBasePermission
from apps.common.authorization.roles import Role
from apps.common.authorization.scopes import ResourceScope
from apps.courts.models import Court
from apps.players.models import PlayerProfile
from apps.players.services import annotate_player_rating
from apps.transactions.services import annotate_booking_paid_amount


@extend_schema_view(
    list=extend_schema(
        tags=["Bookings"],
        responses=BookingListSerializer,
    ),
    create=extend_schema(
        tags=["Bookings"],
        request=BookingCreateSerializer,
        responses={
            status.HTTP_201_CREATED: BookingDetailSerializer,
            status.HTTP_200_OK: BookingDetailSerializer,
        },
    ),
    retrieve=extend_schema(tags=["Bookings"], responses=BookingDetailSerializer),
    partial_update=extend_schema(
        tags=["Bookings"],
        request=BookingUpdateSerializer,
        responses=BookingDetailSerializer,
    ),
)
class BookingViewSet(
    SlotyScopedResourceMixin,
    ListModelMixin,
    CreateModelMixin,
    RetrieveModelMixin,
    UpdateModelMixin,
    GenericViewSet,
):
    """
    Authorization: club boundary + Booking.authorization_config (court scope)
    resolve the authorized queryset (Staff limited to assigned court(s);
    Owner/Admin see all club courts). Bookings are not creator-scoped.
    SlotyBasePermission + ROLE_PERMISSIONS["BookingViewSet"] gate actions.
    """

    authorization_model = Booking
    authorization_scope = ResourceScope.COURT
    authorization_select_related = (
        "last_status_changed_by__user",
        "payment_proof__payment_method",
        "payment_proof__terminated_by__user",
    )
    permission_classes = (SlotyBasePermission,)
    filter_backends = (DjangoFilterBackend,)
    filterset_class = BookingFilter
    http_method_names = ("get", "post", "patch", "head", "options")

    def initial(self, request, *args, **kwargs):
        if request.method.lower() not in self.http_method_names:
            raise MethodNotAllowed(request.method)
        super().initial(request, *args, **kwargs)

    def filter_scoped_queryset(self, queryset):
        return annotate_booking_paid_amount(queryset).order_by("start_time", "id")

    def get_serializer_class(self):
        if self.action == "list":
            return BookingListSerializer
        if self.action == "create":
            return BookingCreateSerializer
        if self.action == "slots":
            return BookingSlotQuerySerializer
        if self.action in {"partial_update", "update"}:
            return BookingUpdateSerializer
        if self.action == "cancel":
            return BookingCancelSerializer
        if self.action == "cancellation_preview":
            return BookingCancelSerializer
        if self.action == "complete":
            return BookingCompleteSerializer
        if self.action == "no_show":
            return BookingNoShowSerializer
        if self.action == "reschedule":
            return BookingRescheduleSerializer
        if self.action == "expire":
            return BookingExpireSerializer
        if self.action == "end_recurrence":
            return BookingEndRecurrenceSerializer
        if self.action == "recurrence_next":
            return BookingRecurrenceNextSerializer
        if self.action == "accept_payment_proof":
            return PaymentProofAcceptSerializer
        if self.action == "reject_payment_proof":
            return PaymentProofRejectSerializer
        return BookingDetailSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if not getattr(self, "swagger_fake_view", False):
            context["access_context"] = self.access_context
            context["club_access"] = self.access_context
        return context

    def lifecycle_response(self, booking):
        serializer = BookingDetailSerializer(
            booking, context=self.get_serializer_context()
        )
        return Response(serializer.data)

    def validate_action_payload(self):
        serializer = self.get_serializer(data=self.request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        response_status = (
            status.HTTP_200_OK
            if getattr(serializer.instance, "_sloty_idempotency_reused", False)
            else status.HTTP_201_CREATED
        )
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=response_status, headers=headers)

    def get_lifecycle_context(self):
        return self.get_access_context(), self.get_object()

    @extend_schema(
        tags=["Bookings"],
        parameters=[BookingSlotQuerySerializer],
        responses=BookingSlotsResponseSerializer,
        description=(
            "Returns backend-generated availability. Clients should render "
            "available (and may read its is_available compatibility alias) "
            "and use the timezone-aware ISO-8601 slot "
            "start_time/end_time values as returned. A HOLD blocks only while "
            "hold_expires_at is in the future; working-hours changes affect "
            "future generated slots and do not hide existing bookings."
        ),
    )
    @action(detail=False, methods=["get"])
    def slots(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=self.request.GET)
        serializer.is_valid(raise_exception=True)
        access = self.get_access_context()
        data = generate_booking_slots(access=access, **serializer.validated_data)
        return Response(data)

    @extend_schema(
        tags=["Bookings"],
        request=BookingCancelSerializer,
        responses=BookingDetailSerializer,
    )
    @action(detail=True, methods=["post"])
    def cancel(self, request, *args, **kwargs):
        data = self.validate_action_payload()
        access, booking = self.get_lifecycle_context()
        booking = cancel_booking(
            access=access,
            booking=booking,
            actor=access.profile,
            reason=data.get("reason", ""),
            refund_payment_method=data.get("refund_payment_method"),
            refund_reference=data.get("refund_reference", ""),
            refund_notes=data.get("refund_notes", ""),
        )
        return self.lifecycle_response(booking)

    @extend_schema(
        tags=["Bookings"],
        request=PaymentProofAcceptSerializer,
        responses=BookingDetailSerializer,
        description=(
            "Owner/Admin only. Accept a player's deposit proof: records the "
            "deposit under the reviewer (owner custody) and confirms the booking. "
            "Optional deposit_amount: > 0 and <= total_price."
        ),
    )
    @action(detail=True, methods=["post"], url_path="payment-proof/accept")
    def accept_payment_proof(self, request, *args, **kwargs):
        data = self.validate_action_payload()
        access, booking = self.get_lifecycle_context()
        booking = accept_player_payment_proof(
            access=access,
            booking=booking,
            actor=access.profile,
            payment_reference=data.get("payment_reference", ""),
            deposit_amount=data.get("deposit_amount"),
        )
        return self.lifecycle_response(self.get_object())

    @extend_schema(
        tags=["Bookings"],
        request=PaymentProofRejectSerializer,
        responses=BookingDetailSerializer,
        description=(
            "Owner/Admin only. Reject a player's deposit proof: cancels the "
            "booking with the reason (the owner returns the transfer outside Sloty)."
        ),
    )
    @action(detail=True, methods=["post"], url_path="payment-proof/reject")
    def reject_payment_proof(self, request, *args, **kwargs):
        data = self.validate_action_payload()
        access, booking = self.get_lifecycle_context()
        reject_player_payment_proof(
            access=access,
            booking=booking,
            actor=access.profile,
            reason=data["reason"],
        )
        return self.lifecycle_response(self.get_object())

    @extend_schema(
        tags=["Bookings"],
        request=None,
        responses=BookingCancellationPreviewResponseSerializer,
    )
    @action(detail=True, methods=["post"], url_path="cancellation-preview")
    def cancellation_preview(self, request, *args, **kwargs):
        access, booking = self.get_lifecycle_context()
        data = build_cancellation_preview(access=access, booking=booking)
        serializer = BookingCancellationPreviewResponseSerializer(data)
        return Response(serializer.data)

    @extend_schema(
        tags=["Bookings"],
        request=BookingCompleteSerializer,
        responses=BookingDetailSerializer,
        description=(
            "Complete a CONFIRMED booking. Remaining amount must already be "
            "zero. confirm_collect_remaining_cash is a deprecated no-op and "
            "does not create a cash transaction."
        ),
    )
    @action(detail=True, methods=["post"])
    def complete(self, request, *args, **kwargs):
        data = self.validate_action_payload()
        access, booking = self.get_lifecycle_context()
        booking = complete_booking(
            access=access,
            booking=booking,
            actor=access.profile,
            confirm_collect_remaining_cash=data["confirm_collect_remaining_cash"],
            continue_recurring=data.get("continue_recurring"),
            next_deposit_payment_method=data.get("next_deposit_payment_method"),
            next_deposit_payment_reference=data.get(
                "next_deposit_payment_reference", ""
            ),
            next_deposit_notes=data.get("next_deposit_notes", ""),
        )
        return self.lifecycle_response(booking)

    @extend_schema(
        tags=["Bookings"],
        request=BookingNoShowSerializer,
        responses=BookingDetailSerializer,
    )
    @action(detail=True, methods=["post"], url_path="no-show")
    def no_show(self, request, *args, **kwargs):
        data = self.validate_action_payload()
        access, booking = self.get_lifecycle_context()
        booking = no_show_booking(
            access=access,
            booking=booking,
            actor=access.profile,
            reason=data.get("reason", ""),
        )
        return self.lifecycle_response(booking)

    @extend_schema(
        tags=["Bookings"],
        request=BookingRescheduleSerializer,
        responses=BookingDetailSerializer,
    )
    @action(detail=True, methods=["post"])
    def reschedule(self, request, *args, **kwargs):
        data = self.validate_action_payload()
        access, booking = self.get_lifecycle_context()
        booking = reschedule_booking(
            access=access,
            booking=booking,
            actor=access.profile,
            court=data["court"],
            start_time=data["start_time"],
            end_time=data["end_time"],
            reason=data.get("reason", ""),
        )
        return self.lifecycle_response(booking)

    @extend_schema(
        tags=["Bookings"],
        request=BookingExpireSerializer,
        responses=BookingDetailSerializer,
    )
    @action(detail=True, methods=["post"])
    def expire(self, request, *args, **kwargs):
        self.validate_action_payload()
        access, booking = self.get_lifecycle_context()
        booking = expire_booking(access=access, booking=booking, actor=access.profile)
        return self.lifecycle_response(booking)

    @extend_schema(
        tags=["Bookings"],
        request=BookingEndRecurrenceSerializer,
        responses=BookingDetailSerializer,
    )
    @action(detail=True, methods=["post"], url_path="end-recurrence")
    def end_recurrence(self, request, *args, **kwargs):
        data = self.validate_action_payload()
        access, booking = self.get_lifecycle_context()
        booking = end_booking_recurrence(
            access=access,
            booking=booking,
            actor=access.profile,
            reason=data.get("reason", ""),
        )
        return self.lifecycle_response(booking)

    @extend_schema(
        tags=["Bookings"],
        request=None,
        responses=BookingRecurrenceNextSerializer,
        description=(
            "Read-only preview of the next weekly occurrence for an ACTIVE "
            "recurring CONFIRMED booking. Uses the same date, price, deposit, "
            "and availability rules as complete with continue_recurring=true. "
            "Does not mutate. Completion revalidates."
        ),
    )
    @action(detail=True, methods=["get"], url_path="recurrence-next")
    def recurrence_next(self, request, *args, **kwargs):
        access, booking = self.get_lifecycle_context()
        data = preview_recurrence_next(access=access, booking=booking)
        serializer = BookingRecurrenceNextSerializer(data)
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(
        tags=["Booking Attempts"],
        responses=BookingAttemptListSerializer,
    ),
    retrieve=extend_schema(
        tags=["Booking Attempts"],
        responses=BookingAttemptDetailSerializer,
    ),
)
class BookingAttemptViewSet(
    SlotyScopedResourceMixin,
    ListModelMixin,
    RetrieveModelMixin,
    GenericViewSet,
):
    """
    Authorization: club+court via BookingAttempt.authorization_config.
    Staff are additionally restricted to attempted_by=context.profile in
    filter_scoped_queryset(). Dismiss remains attempter-only for every role.
    """

    authorization_model = BookingAttempt
    authorization_scope = ResourceScope.COURT
    authorization_select_related = ("attempted_by__user",)
    permission_classes = (SlotyBasePermission,)
    filter_backends = (DjangoFilterBackend,)
    filterset_class = BookingAttemptFilter
    http_method_names = ("get", "post", "head", "options")

    def initial(self, request, *args, **kwargs):
        if request.method.lower() not in self.http_method_names:
            raise MethodNotAllowed(request.method)
        super().initial(request, *args, **kwargs)

    def filter_scoped_queryset(self, queryset):
        context = self.get_access_context()
        if context.role == Role.STAFF:
            queryset = queryset.filter(attempted_by=context.profile)
        return queryset.order_by("-created", "-id")

    def check_object_permission(self, request, obj) -> bool:
        if self.action == "dismiss":
            context = self.get_access_context()
            return (
                context is not None
                and context.profile is not None
                and obj.attempted_by_id == context.profile.id
            )
        return True

    def get_serializer_class(self):
        if self.action == "list":
            return BookingAttemptListSerializer
        if self.action == "dismiss":
            return BookingAttemptDismissSerializer
        return BookingAttemptDetailSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if not getattr(self, "swagger_fake_view", False):
            context["access_context"] = self.access_context
            context["club_access"] = self.access_context
        return context

    @extend_schema(
        tags=["Booking Attempts"],
        request=BookingAttemptDismissSerializer,
        responses=BookingAttemptDetailSerializer,
    )
    @action(detail=True, methods=["post"])
    def dismiss(self, request, *args, **kwargs):
        access = self.get_access_context()
        attempt = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        attempt = dismiss_booking_attempt(
            access=access,
            attempt=attempt,
            actor=access.profile,
        )
        return Response(
            BookingAttemptDetailSerializer(
                attempt,
                context=self.get_serializer_context(),
            ).data
        )


@extend_schema_view(
    list=extend_schema(
        tags=["Bookings"],
        responses=ClubBookingRequestSerializer,
        description="Pending player requests, nearest slot first.",
    ),
)
class ClubBookingRequestViewSet(
    SlotyScopedResourceMixin,
    ListModelMixin,
    GenericViewSet,
):
    authorization_model = Booking
    authorization_scope = ResourceScope.COURT
    authorization_select_related = ("payment_proof__payment_method",)
    permission_classes = (SlotyBasePermission,)
    filter_backends = (DjangoFilterBackend,)
    filterset_class = BookingRequestFilter
    serializer_class = ClubBookingRequestSerializer
    http_method_names = ("get", "head", "options")

    def filter_scoped_queryset(self, queryset):
        queryset = queryset.filter(
            status=Booking.Status.HOLD,
            payment_proof__review_status=BookingPaymentProof.ReviewStatus.PENDING,
        )
        return annotate_player_rating(
            queryset, "club_player__player_profile_id"
        ).order_by("start_time", "created", "id")


@extend_schema_view(
    list=extend_schema(tags=["Player"], responses=PlayerBookingRequestSerializer),
    retrieve=extend_schema(tags=["Player"], responses=PlayerBookingRequestSerializer),
    create=extend_schema(
        tags=["Player"],
        request=PlayerBookingRequestCreateSerializer,
        responses={
            status.HTTP_201_CREATED: PlayerBookingRequestSerializer,
            status.HTTP_200_OK: PlayerBookingRequestSerializer,
        },
        description=(
            "Logged-in player requests one slot: multipart with the transfer "
            "screenshot. Creates a HOLD (source PLAYER) that never expires and "
            "waits for the Owner/Admin decision."
        ),
    ),
)
class PlayerBookingRequestViewSet(ClubScopedViewMixin, GenericViewSet):
    """
    Players have no club membership, so this view resolves the GLOBAL scope
    (URL kwargs are ``player_club_slug``/``player_court_id``, not the club
    scope kwargs) and
    SlotyBasePermission allows only ROLE_PERMISSIONS[PLAYER]. Querysets are
    always the player's own PLAYER-source bookings.
    """

    # The default lookup kwargs ("club_slug"/"court_id") are deliberately absent
    # from these URLs, so the mixin resolves the GLOBAL scope for players.
    permission_classes = (SlotyBasePermission,)
    parser_classes = (MultiPartParser, FormParser, JSONParser)
    serializer_class = PlayerBookingRequestSerializer

    def get_player_profile(self):
        profile = self.get_access_context().profile
        return get_object_or_404(PlayerProfile, pk=profile.pk)

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Booking.objects.none()
        return (
            annotate_booking_paid_amount(
                Booking.objects.filter(
                    created_by_id=self.get_access_context().profile.pk,
                    source=Booking.Source.PLAYER,
                    payment_proof__isnull=False,
                )
            )
            .select_related(
                "club",
                "court",
                "club_player__player_profile",
                "payment_proof__payment_method",
            )
            .order_by("-created", "-id")
        )

    def list(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(
                PlayerBookingRequestSerializer(page, many=True).data
            )
        return Response(PlayerBookingRequestSerializer(queryset, many=True).data)

    def retrieve(self, request, *args, **kwargs):
        booking = get_object_or_404(self.get_queryset(), pk=kwargs["pk"])
        return Response(PlayerBookingRequestSerializer(booking).data)

    def create(self, request, *args, **kwargs):
        court = get_object_or_404(
            Court.objects.select_related("club"),
            pk=kwargs["player_court_id"],
            club__slug=kwargs["player_club_slug"],
        )
        serializer = PlayerBookingRequestCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        booking = create_player_booking_request_service(
            player_profile=self.get_player_profile(),
            court=court,
            start_time=data["start_time"],
            end_time=data["end_time"],
            customer_name=data["customer_name"],
            notes=data.get("notes", ""),
            payment_method_id=data["payment_method"],
            sender_phone=data["sender_phone"],
            receipt_file=data["receipt_image"],
            client_request_id=data["client_request_id"],
        )
        reused = getattr(booking, "_sloty_idempotency_reused", False)
        booking = self.get_queryset().get(pk=booking.pk)
        return Response(
            PlayerBookingRequestSerializer(booking).data,
            status=status.HTTP_200_OK if reused else status.HTTP_201_CREATED,
        )
