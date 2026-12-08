# Dashboard — Agent Guide

## Responsibility

`apps/dashboard/` owns read-only operational and financial analytics, schedule calendars, court availability endpoints, and public availability views. It contains no database models or migrations.

## Domain Invariants

- **Operational vs. Financial Access Separation**:
  - Operational metrics (court availability, calendar, summary operational cards) are accessible to Staff for their assigned court.
  - Financial endpoints (`overview`, `revenue`, `court-utilization`) are restricted to Platform Admins and Owners; Staff receive 403 from `ROLE_PERMISSIONS["DashboardViewSet"]`.
  - The `/dashboard/summary/` endpoint supports both: Staff receive operational counts, while all financial fields are set to `null` (`can_view_financial_summary() == False`). This is a read-model presentation rule, not a second security engine.
- **Unsettled Transactions Authority**:
  - Dashboard settlement metrics are computed from live unsettled transactions (`is_cancelled=False` and `settlement_line IS NULL`), **never** from `Settlement.status=PENDING`.
  - Current Custody starts from `apps.transactions.services.settlement_eligible_transactions()` and only adds dashboard presentation narrowing such as non-null collector and an explicit court.
  - Collector identity and custody grouping use `Transaction.created_by` (`Profile`). `collected_by` accepts and returns a Profile ID; names may be read from `Profile.user`.
  - Field naming: Counts must never be named `amount`. `staff_with_unsettled_transactions_count` represents distinct collectors with unsettled candidates.
- **Date Authority Rules**:
  - Booking activity metrics use occurrence dates (`Booking.start_time`).
  - Transaction revenue and payment method metrics use server recording dates (`Transaction.created`).
  - Current Custody metrics are **all-time state** and strictly ignore dashboard date range filters.
- **Clickable Dashboard Card Mappings**:
  - Every summary card must map to a corresponding list endpoint with matching filters (e.g., `needs_action_count` maps to `GET .../bookings/?needs_action=true`).
- **Sanitized Public Availability Endpoint**:
  - `GET /api/v1/public/clubs/{club_slug}/courts/{court_id}/availability/` is the deliberate public availability contract.
  - It exposes only public club/court info, date, and `AVAILABLE`/`UNAVAILABLE` status.
  - It must **never** leak customer information, booking IDs, internal statuses, transactions, prices, notes, or recurrence details.
  - Availability uses the stored HOLD deadline as booking overlap does: a HOLD blocks a slot only while `hold_expires_at > now`.
  - Calendar items and court-utilization occupancy use the same helper (`exclude_logically_expired_holds`). Dashboard summary `hold_bookings` still counts persisted `HOLD` rows, including those not yet cleaned up.
- **Schedule boundaries**: Availability and court-utilization resolve working hours through `apps.courts.pricing.working_hour_datetime_bounds()`, using timezone-aware half-open `[start, end)` intervals. Adjacent pricing periods do not duplicate a slot; cross-midnight periods retain their next-day end.
- **Public Court Discovery**: `GET /public/courts/` and `/public/courts/search/` are anonymous, paginated public read models. They include only active Club/Court rows and expose public identity, Arabic location names, address, the first ordered Court image URL, `surface_type`, `players_count`, and `accepts_player_booking` (same rule as the Public Schedule `player_booking`: switch on, deposit > 0, active payment method; annotated with one `Exists` subquery, never a per-court query). `/public/courts/search/?player_booking=true` keeps only those Courts and combines with `court_id`, `date` and `times`; the rule's queryset form is `courts_accepting_player_bookings()` in `apps/courts/services.py`, next to `court_accepts_player_bookings()`. Date searches reuse `build_court_availability_payload()` with batched weekday/pricing and blocking-booking reads; requested `HH:MM` values match exact available slot starts, never a separately implemented availability rule.

## Service Layer

- [`apps/dashboard/services.py`](file:///home/tarek/Desktop/sloty/sloty-backend/apps/dashboard/services.py):
  - `build_court_availability_payload()`: Computes schedule slots and blocking bookings.
    Slots in the previous 48 hours remain available when unoccupied and priced,
    so staff can create historical bookings. Booking creation remains subject
    to the booking service's schedule, pricing, and overlap validation.
  - `build_calendar_payload()` / `get_calendar_items()`: Aggregates day/week booking blocks for operational display. Customer `title` / `customer_name` / `customer_phone` are read from `Booking.club_player` (exact version) via `apps.bookings.identity`.
  - `build_dashboard_summary_payload()`: Enforces operational vs. financial access splitting.
  - `build_dashboard_overview_payload()`, `build_dashboard_revenue_payload()`, `build_court_utilization_payload()`.

## API Boundaries & Key Invariants

- `/api/v1/clubs/{club_slug}/courts/{court_id}/availability/`: Authenticated court slot availability.
- `/api/v1/public/clubs/{club_slug}/courts/{court_id}/availability/`: Sanitized public availability. Slot `availability` is `AVAILABLE | UNAVAILABLE | PENDING_REVIEW` (`PENDING_REVIEW` = blocked by a player request waiting for the owner; staff HOLDs stay `UNAVAILABLE`). Already-started slots and weekly-reserved slots are `UNAVAILABLE`. `court { id, name, surface_type, players_count, description }` is always public (`surface_type` / `description` are `null` when blank; discovery items carry `surface_type`, `players_count` and `accepts_player_booking`, never `description`). `club.phone_number`, `player_booking { deposit_amount, payment_methods[] }` and slot `price` are public ONLY for courts that accept player bookings (`player_booking` is null otherwise and `price` is null). Never expose customer names/phones, booking notes, booking IDs, statuses, or payment proofs.
- `/api/v1/clubs/{club_slug}/calendar/`: Operational calendar endpoint.
- `/api/v1/clubs/{club_slug}/dashboard/summary/`: Combined operational/financial summary.
- `/api/v1/clubs/{club_slug}/dashboard/overview/`: High-level operations overview.
- `/api/v1/clubs/{club_slug}/dashboard/revenue/`: Financial revenue breakdowns.
- `/api/v1/clubs/{club_slug}/dashboard/court-utilization/`: Utilization percentages and hours.

## Authorization & Scoping (Authorization Spine)

Dashboard is a **read model**. There is no Dashboard table, so authenticated endpoints compose `ClubScopedViewMixin` + `SlotyBasePermission` (`permission_view_name="DashboardViewSet"`). They do **not** use `SlotyScopedResourceMixin`. Public availability stays `AllowAny`.

Authorized source querysets are built **before** aggregation via source-domain `authorization_config`:

| Endpoint | WHO (matrix) | Source boundary |
| :--- | :--- | :--- |
| `availability` | All club roles | Court in URL; Staff unassigned court → 403 |
| `calendar` | All club roles | Booking Club + Court |
| `summary` | All club roles | Bookings/courts Club + Court; financial fields null for Staff; custody Club + optional Collector Profile (`collected_by` Profile ID; explicit `court`/`collected_by` filters only) |
| `overview` / `revenue` / `court_utilization` | Admin / Owner | Bookings & period transactions Club + Court (all club courts for these roles); custody Club + optional Collector Profile; settled settlement totals Club (never collector narrowing) |

Do not apply Transaction Staff `created_by` narrowing to dashboard financial aggregations. Do not apply Settlement collector narrowing to dashboard settlement totals. Do not implicitly court-scope custody from Staff assignment.

Dashboard views use Spine source querysets. They do not write presence state.

## Cross-App Dependencies

- Aggregates data across `apps.bookings`, `apps.courts`, `apps.transactions`, and `apps.settlements`. Calendar identity uses `apps.bookings.identity` (ClubPlayer).

## Testing

- Run with the project-standard command: `pytest -n 4 --reuse-db tests/dashboard/`. Retry a failed node sequentially only if the parallel run reports a failure (see root `AGENTS.md` §8).
- Test suite: [`tests/dashboard/`](file:///home/tarek/Desktop/sloty/sloty-backend/tests/dashboard/).
- Key test files:
  - `test_dashboard_api.py`: availability, summary role filtering, revenue, calendar.
  - `test_dashboard_authorization.py`: Spine composition, club isolation of totals, Staff court vs Owner custody.
