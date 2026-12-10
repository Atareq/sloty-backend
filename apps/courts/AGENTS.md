# Courts — Agent Guide

## Responsibility

`apps/courts/` owns court configuration, weekly working hours, child pricing periods, slot grid calculations, and time boundary semantics.

## Domain Invariants

- **Staff Assignments**: `StaffCourtAccess` can only connect a staff profile to courts in its club. Court saves reject a club change that would invalidate existing assignments; assignment saves lock the staff and court rows before validating.
- **Pricing Periods as Price Authority**:
  - `Court.default_price` is legacy migration data and must never be used for slot generation, new booking creation, or rescheduling price calculation.
  - Pricing is defined exclusively by child `CourtWorkingHourPricePeriod` rows tied to `CourtWorkingHour`.
- **Minimum Deposit vs. Lowest Working-Hour Price**:
  - When a court has any configured working-hour prices, `Court.minimum_deposit` must be `<=` the minimum `CourtWorkingHourPricePeriod.price` across **all** weekdays for that court (`0 <= minimum_deposit <= lowest configured price`).
  - Enforced on Court update (`Court.clean` + `CourtUpdateSerializer`), weekly working-hours replacement (`replace_weekly_working_hours`), and individual price-period `full_clean()`.
  - If the court has no working-hour prices yet, the invariant is not enforceable and existing create/configure behavior is preserved.
  - Other courts' prices never affect this court.
- **Pricing Periods Are Opening Windows**:
  - Pricing periods define independent open/priced half-open `[start, end)` intervals. Gaps between them are closed time: they generate no slots and reject bookings with `BOOKING_OUTSIDE_WORKING_HOURS`. Never store a synthetic zero-price period for a gap.
  - Periods must not overlap (`WORKING_HOUR_PRICING_OVERLAP`); adjacent end/start boundaries are valid. Every boundary aligns with `Court.slot_duration_minutes` relative to the weekday's first period start.
  - Gaps are also valid on the existing normalized overnight timeline. `WORKING_HOUR_PRICING_INCOMPLETE` only rejects a period whose start and end are equal; it must never reject a gap.
  - A weekday with no pricing periods (`pricing_periods=[]`) represents a closed day.
- **Midnight & Time Semantics** (`apps/courts/pricing.py`):
  - `time(0, 0)` as an end time represents `24:00` / next-day midnight (`MIDNIGHT_END_MINUTES = 1440`); an end earlier than its start is resolved on the following local date.
  - `normalized_pricing_periods()` and `working_hour_datetime_bounds()` are the canonical schedule conversion path for validation, pricing, slot generation, availability, and reporting.
  - Runtime intervals are timezone-aware local datetimes, including genuine cross-midnight periods such as `23:00–01:00`.
  - Boundaries and durations must strictly align with `slot_duration_minutes`.
- **Weekly Working Hours Replacement**:
  - Working hours and pricing are managed atomically across the week. Direct single-period or single-weekday mutations via the legacy endpoint are rejected with `WORKING_HOURS_USE_WEEKLY_ENDPOINT` (409 Conflict).

## Important Models & Fields

- [`Court`](file:///home/tarek/Desktop/sloty/sloty-backend/apps/courts/models.py):
  - `phone_number`: Optional court contact number. Use the shared
    `django-phonenumber-field` model/serializer fields; it is not an identity
    field.
  - `slot_duration_minutes`: Grid interval for slots (default 60).
  - `requires_digital_payment_reference`: Policy flag requiring reference for digital payments.
  - `minimum_deposit`: Minimum required first payment and late-cancellation retained amount. Must not exceed the court's lowest working-hour price once pricing exists (see Domain Invariants).
  - `internal_hold_expiry_hours`: Duration before unconfirmed `HOLD` bookings become eligible for expiry (default 12).
  - `cancellation_refund_notice_days`: Notice window required for full cancellation refund (null = unconfigured; 0 = until start).
  - `created_by`: Nullable ForeignKey to `Profile` recording the creator's application profile (admin or owner).
- [`CourtWorkingHour`](file:///home/tarek/Desktop/sloty/sloty-backend/apps/courts/models.py):
  - One record per court per weekday (`0` = Saturday to `6` = Friday). Convert Python `date.weekday()` (Monday=0) with `apps.common.weekdays`.
  - Its unique `(court, weekday)` constraint supplies the lookup index; do not add a duplicate non-unique index for the same fields.
- [`CourtWorkingHourPricePeriod`](file:///home/tarek/Desktop/sloty/sloty-backend/apps/courts/models.py):
  - Child periods defining `starts_at`, `ends_at`, and `price`. Stored in clock-time order; consumers normalize them into operational order so a cross-midnight schedule resolves onto one timeline.

## Court Images

`CourtImage` is the explicit bridge from Court to `images.Image`. It uses `SlotyCreatedModel`; its `position` is the sole arrangement source of truth and retrieval is ordered by `(position, id)`. Attached images use `PROTECT`.

The Court-owned image API is `/api/v1/clubs/{club_slug}/courts/{court_id}/images/`
with multipart POST (`image` only), ordered GET, relation DELETE, and PUT to
`images/reorder/` with a complete `image_ids` list. It is Court-scoped through
the Authorization Spine: Admin/Owner may upload, delete, and reorder; Staff
may read assigned-court images only. The response derives public display and
thumbnail URLs from `Image` keys; Django never streams image bytes.

`create_court_image()` appends under a locked Court after successful R2 uploads
and atomic `Image`/`CourtImage` persistence. Deletion always removes the bridge;
if the Image has no remaining Court bridge, it deletes both immutable objects
and only then deletes the orphan row. A storage cleanup failure leaves the
orphan Image for retry through `cleanup_orphan_image()` and never harms an
image still bridged elsewhere.

## Service Layer

- [`apps/courts/pricing.py`](file:///home/tarek/Desktop/sloty/sloty-backend/apps/courts/pricing.py):
  - `calculate_booking_price()`: Calculates agreed booking price from working-hour pricing periods.
  - `time_to_minutes()` / `datetime_for_local_date()`: Enforces timezone-aware Cairo time and midnight end conversions.
- [`apps/courts/services.py`](file:///home/tarek/Desktop/sloty/sloty-backend/apps/courts/services.py):
  - `replace_weekly_working_hours()`: Replaces all working hours and pricing periods for a court atomically. Also enforces `minimum_deposit <=` the lowest price in the proposed weekly payload.
  - `validate_minimum_deposit_against_lowest_price()` / `lowest_working_hour_price_for_court()`: Shared helpers for the deposit-vs-pricing invariant.

## API Boundaries & Key Invariants

- `/api/v1/clubs/{club_slug}/courts/`:
  - Create/Update restricted to Platform Admins and Club Owners. Staff receive 403.
- `/api/v1/clubs/{club_slug}/courts/{court_id}/working-hours/`:
  - Weekly schedule endpoint (`CourtWeeklyWorkingHoursViewSet`).
  - Gated by `can_manage_working_hours`: Platform Admins and Owners only.
- `/api/v1/clubs/{club_slug}/court-working-hours/`:
  - Deprecated legacy endpoint: Read-compatible, but writes reject with `WORKING_HOURS_USE_WEEKLY_ENDPOINT`.

## Authorization & Scoping

> [!NOTE]
> Courts is migrated to the Authorization Spine v2 resource-query foundation (`apps/common/authorization/`). See `AGENTS.md` §5 for the general architecture; this section documents the Courts-specific contract.

- **Model metadata** (`authorization_config`, per `apps/common/authorization/contracts.py`):
  - `Court.authorization_config`: `scopes = {"club": {"path": "club"}, "court": {"path": "self"}}` (Court is itself the court-scope boundary entity — reserved `"self"` path), `default_scope = "court"`, `select_related = ("club",)`.
  - `CourtWorkingHour.authorization_config`: `scopes = {"club": {"path": "court__club"}, "court": {"path": "court"}}`, `default_scope = "court"`, `select_related = ("court", "court__club")`, `prefetch_related = ("pricing_periods",)`.
- **ViewSets**: `CourtViewSet`, `CourtWorkingHourViewSet` (deprecated legacy endpoint), and `CourtWeeklyWorkingHoursViewSet` use `SlotyScopedResourceMixin` + `authorization_scope = ResourceScope.COURT` + `SlotyBasePermission`. `ROLE_PERMISSIONS` gates writes to Platform Admin and Owner; Staff list/retrieve is limited to their assigned courts by generic `scoped_queryset()`.
- **Domain invariant helper** (`apps/courts/authorization.py::can_manage_working_hours`): confirms that only Platform Admin and Owner may replace weekly working hours. It does not implement scope or a second role system.
- **Serializers do not authorize**: serializers validate/transform data only; Profile-based authorization lives in the resolver, matrix, and helper layer.
- **Operational resource, not financial custody**: Court is an operational scope (`Club → Court`) used for booking/working-hours access. It is never a financial custody boundary — settlement/transaction custody is `Club + Collector (user)` only (see root `AGENTS.md` §5).

## Cross-App Dependencies

- Consumed by `apps/bookings/` for price calculation, slot generation, and hold expiry.
- Consumed by `apps/dashboard/` and `apps/reports/` for availability and utilization metrics.

## Testing

- Test suite: [`tests/courts/`](file:///home/tarek/Desktop/sloty/sloty-backend/tests/courts/).
- Key test files:
  - `test_court_api.py`: Court configuration, pricing periods, and weekly replacement (existing API behavior, unchanged by the Spine migration).
  - `test_court_authorization.py`: `authorization_config` contract checks, owner/staff access, cross-club isolation, and working-hours write authority.

## Court Payment Methods (player deposits)

- `CourtPaymentMethod`: `method_type` (`INSTAPAY`, `VODAFONE_CASH`), `receiver_number` (E.164), `receiver_name`, optional `payment_link` (InstaPay only, https), `is_active`. One active method per type per court (conditional unique constraint).
- Rows are immutable except `is_active`. Adding a method of an existing type replaces (deactivates) the active one; reactivating replaces too; deleting a method referenced by a payment proof only deactivates it.
- Player self-booking is ON only when the owner switched `Court.player_booking_enabled` on (Admin/Owner via court `PATCH`; default `False`), `minimum_deposit > 0`, and the court has ≥ 1 active method (`court_accepts_player_bookings`). The owner manages the receiving numbers from the frontend court settings (`payment-methods/` create = replace, `PATCH is_active=false` = turn off).
- `players_count` (total players on the pitch: 10 = خماسي, 12 = سداسي, 14 = سباعي; default 10, range 1–100) is exposed on court list/detail and writable by Admin/Owner via court `PATCH`. The frontend court settings save it with the other court fields.
- `surface_type` (`NATURAL_GRASS` / `ARTIFICIAL_GRASS`, blank = not set) is writable by Admin/Owner via court `PATCH` and is public: discovery items and public availability `court` return it (`null` when blank) so players see the grass type.
- `description` (text, blank allowed; formerly `notes`) is the owner-written court description. It is **public**: public availability `court` returns it (`null` when blank) and the frontend labels the field as visible to players. Never store internal remarks in it. Discovery items return `players_count` but not `description`, to keep cards short.
- API: `GET|POST /api/v1/clubs/{slug}/courts/{court_id}/payment-methods/`, `PATCH|DELETE …/{payment_method_id}/` (PATCH accepts `is_active` only). Admin/Owner write, Staff read (matrix `CourtPaymentMethodViewSet`).
