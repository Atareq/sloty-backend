from django.urls import path

from apps.bookings.views import (
    BookingAttemptViewSet,
    BookingViewSet,
    ClubBookingRequestViewSet,
    PlayerBookingRequestViewSet,
)

booking_list = BookingViewSet.as_view(
    {
        "get": "list",
        "post": "create",
    }
)
booking_slots = BookingViewSet.as_view({"get": "slots"})
booking_detail = BookingViewSet.as_view(
    {
        "get": "retrieve",
        "patch": "partial_update",
    }
)
booking_cancel = BookingViewSet.as_view({"post": "cancel"})
booking_accept_payment_proof = BookingViewSet.as_view({"post": "accept_payment_proof"})
booking_reject_payment_proof = BookingViewSet.as_view({"post": "reject_payment_proof"})
player_booking_request_list = PlayerBookingRequestViewSet.as_view({"get": "list"})
player_booking_request_detail = PlayerBookingRequestViewSet.as_view({"get": "retrieve"})
player_booking_request_create = PlayerBookingRequestViewSet.as_view({"post": "create"})
club_booking_request_list = ClubBookingRequestViewSet.as_view({"get": "list"})
booking_cancellation_preview = BookingViewSet.as_view({"post": "cancellation_preview"})
booking_complete = BookingViewSet.as_view({"post": "complete"})
booking_no_show = BookingViewSet.as_view({"post": "no_show"})
booking_reschedule = BookingViewSet.as_view({"post": "reschedule"})
booking_expire = BookingViewSet.as_view({"post": "expire"})
booking_end_recurrence = BookingViewSet.as_view({"post": "end_recurrence"})
booking_recurrence_next = BookingViewSet.as_view({"get": "recurrence_next"})
booking_attempt_list = BookingAttemptViewSet.as_view({"get": "list"})
booking_attempt_detail = BookingAttemptViewSet.as_view({"get": "retrieve"})
booking_attempt_dismiss = BookingAttemptViewSet.as_view({"post": "dismiss"})

urlpatterns = [
    path(
        "player/booking-requests/",
        player_booking_request_list,
        name="player-booking-request-list",
    ),
    path(
        "player/booking-requests/<int:pk>/",
        player_booking_request_detail,
        name="player-booking-request-detail",
    ),
    path(
        "player/clubs/<slug:player_club_slug>/courts/<int:player_court_id>/"
        "booking-requests/",
        player_booking_request_create,
        name="player-booking-request-create",
    ),
    path(
        "clubs/<slug:club_slug>/booking-requests/",
        club_booking_request_list,
        name="club-booking-request-list",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/payment-proof/accept/",
        booking_accept_payment_proof,
        name="club-booking-accept-payment-proof",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/payment-proof/reject/",
        booking_reject_payment_proof,
        name="club-booking-reject-payment-proof",
    ),
    path(
        "clubs/<slug:club_slug>/booking-attempts/",
        booking_attempt_list,
        name="club-booking-attempt-list",
    ),
    path(
        "clubs/<slug:club_slug>/booking-attempts/<int:pk>/",
        booking_attempt_detail,
        name="club-booking-attempt-detail",
    ),
    path(
        "clubs/<slug:club_slug>/booking-attempts/<int:pk>/dismiss/",
        booking_attempt_dismiss,
        name="club-booking-attempt-dismiss",
    ),
    path("clubs/<slug:club_slug>/bookings/", booking_list, name="club-booking-list"),
    path(
        "clubs/<slug:club_slug>/bookings/slots/",
        booking_slots,
        name="club-booking-slots",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/",
        booking_detail,
        name="club-booking-detail",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/cancel/",
        booking_cancel,
        name="club-booking-cancel",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/cancellation-preview/",
        booking_cancellation_preview,
        name="club-booking-cancellation-preview",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/complete/",
        booking_complete,
        name="club-booking-complete",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/no-show/",
        booking_no_show,
        name="club-booking-no-show",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/reschedule/",
        booking_reschedule,
        name="club-booking-reschedule",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/expire/",
        booking_expire,
        name="club-booking-expire",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/end-recurrence/",
        booking_end_recurrence,
        name="club-booking-end-recurrence",
    ),
    path(
        "clubs/<slug:club_slug>/bookings/<int:pk>/recurrence-next/",
        booking_recurrence_next,
        name="club-booking-recurrence-next",
    ),
]
