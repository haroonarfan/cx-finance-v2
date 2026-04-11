"""
views.py — Driver Dashboard, Claim Flow & Manager Ops Queue
=============================================================
Views by section:

  DRIVER
    driver_dashboard  — GET. Driver's personal job list.
    claim_job         — POST. Claim a CX job; auto-approve or flag for review.

  MANAGER (staff-only)
    manager_queue     — GET. All PENDING_REVIEW jobs, oldest first.
    approve_job       — POST. Transition a job to APPROVED; returns 200 + empty body.
    reject_job        — POST. Transition a job to CANCELLED; returns 200 + empty body.

Security model:
  @driver_required  — login + Driver profile linked to the auth.User.
  @manager_required — login + user.is_staff. Redirects non-staff to their
                      dashboard rather than surfacing a 403 that reveals the URL.

HTMX contract for manager actions:
  Both approve_job and reject_job return an empty HTTP 200. HTMX interprets
  this as "replace the target with nothing", which — combined with
  hx-target="closest article" and hx-swap="outerHTML swap:400ms" — causes
  the card to fade out and be removed from the DOM entirely. No page reload,
  no extra template needed for the success state.
"""

import logging
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, render, redirect
from django.views.decorators.http import require_GET, require_POST

from .models import Driver, EventType, Job, JobEvent, JobStatus

logger = logging.getLogger(__name__)


# =============================================================================
# DECORATORS
# =============================================================================

def driver_required(view_func):
    """
    Extends @login_required with a check that the logged-in user has a
    linked Driver profile.

    If the user is authenticated but has no driver profile (e.g. a manager
    or finance user), they are redirected to the admin index rather than
    the driver dashboard.

    Usage:
        @driver_required
        def my_view(request): ...

    The decorated view receives `request` augmented with `request.driver`
    so that views do not have to re-query for it.
    """
    @login_required
    @wraps(view_func)
    def wrapper(request: HttpRequest, *args, **kwargs):
        try:
            request.driver = request.user.driver_profile
        except Driver.DoesNotExist:
            logger.warning(
                "User %s attempted to access driver view without a driver profile.",
                request.user.username,
            )
            return redirect('admin:index')

        if not request.driver.is_active:
            return render(request, 'jobs/inactive_driver.html', status=403)

        return view_func(request, *args, **kwargs)
    return wrapper


# =============================================================================
# HELPERS
# =============================================================================

def _parse_decimal(raw: str, field_name: str) -> tuple[Decimal | None, str | None]:
    """
    Safely parses a string to Decimal.
    Returns (value, None) on success, (None, error_message) on failure.
    """
    try:
        value = Decimal(raw.strip())
        if value < 0:
            return None, f"{field_name} cannot be negative."
        return value, None
    except (InvalidOperation, AttributeError):
        return None, f"{field_name} must be a valid number (e.g. 85.50)."


def _determine_initial_status(driver_price: Decimal, cx_price: Decimal) -> str:
    """
    Auto-approval decision.
    If driver_price <= cx_price  → APPROVED  (the job is self-funding)
    If driver_price >  cx_price  → PENDING_REVIEW (manager must sign off)
    """
    return JobStatus.APPROVED if driver_price <= cx_price else JobStatus.PENDING_REVIEW


def _determine_event_type(initial_status: str) -> str:
    """Maps the initial status to the correct opening JobEvent type."""
    return (
        EventType.APPROVED
        if initial_status == JobStatus.APPROVED
        else EventType.SUBMITTED_REVIEW
    )


# =============================================================================
# VIEWS
# =============================================================================

@driver_required
@require_GET
def driver_dashboard(request: HttpRequest) -> HttpResponse:
    """
    Renders the driver's personal dashboard.

    Queryset is ordered by newest first and uses ActiveJobManager (default),
    so soft-deleted jobs are silently excluded without any explicit filter.

    Context:
        driver  — the Driver instance linked to the logged-in user.
        jobs    — all non-deleted jobs claimed by this driver, newest first.
        statuses — JobStatus choices for use in template filters/legends.
    """
    jobs = (
        Job.objects
        .filter(claimed_by=request.driver)
        .select_related('claimed_by', 'approved_by')
        .order_by('-claimed_at')
    )

    context = {
        'driver': request.driver,
        'jobs':   jobs,
        'job_status': JobStatus,   # Expose enum to template for comparisons.
    }
    return render(request, 'jobs/driver_dashboard.html', context)


@driver_required
@require_POST
def claim_job(request: HttpRequest) -> HttpResponse:
    """
    Handles the "Claim a Job" form submission via HTMX hx-post.

    Flow:
        1. Validate and parse POST fields.
        2. Check that load_id is not already claimed.
        3. Create the Job record.
        4. Determine initial status (auto-approve vs pending review).
        5. Transition the job from CLAIMED to its initial status.
        6. Return a rendered _job_card.html partial for HTMX to swap
           into the job list — no full page reload.

    On validation failure, returns a 400 with a small error partial that
    HTMX swaps into the form error slot.

    Business rule — hidden margins:
        cx_price is NEVER submitted by the driver form. Drivers must not
        see our CX rate or they will demand 100% of the margin.
        For now, cx_price is hardcoded to a mock value so the auto-approval
        logic continues to function during development. Once CX API integration
        is built, this will be replaced by a live lookup against load_id.

    Request body (application/x-www-form-urlencoded):
        load_id      str   — the CX Load ID
        driver_price str   — driver's expected pay (decimal, e.g. "85.00")
        # cx_price is intentionally absent — fetched from CX, never from driver

    Returns:
        200 + _job_card.html partial  on success
        400 + _form_error.html partial on validation failure
        409 + _form_error.html partial if load_id already exists
    """
    # ---- 1. Parse & validate inputs ----------------------------------------

    load_id      = request.POST.get('load_id', '').strip()
    dp_price_raw = request.POST.get('driver_price', '').strip()

    # TEMPORARY — mock CX price until live CX API lookup is implemented.
    # Replace this line with:  cx_price = cx_api.get_job_price(load_id)
    cx_price = Decimal('100.00')

    errors: list[str] = []

    if not load_id:
        errors.append("Load ID is required.")

    driver_price, err = _parse_decimal(dp_price_raw, 'Driver Price')
    if err:
        errors.append(err)

    if errors:
        return render(
            request,
            'jobs/_form_error.html',
            {'errors': errors},
            status=400,
        )

    # ---- 2. Duplicate load_id check ----------------------------------------

    if Job.all_objects.filter(load_id=load_id).exists():
        return render(
            request,
            'jobs/_form_error.html',
            {'errors': [f"Load ID '{load_id}' has already been claimed."]},
            status=409,
        )

    # ---- 3. Create the Job (status starts at CLAIMED per model default) -----

    job = Job.objects.create(
        load_id=load_id,
        cx_price=cx_price,
        driver_price=driver_price,
        claimed_by=request.driver,
        # Display cache fields are blank for now — will be populated by the
        # CX sync task once it is built. We store what we have immediately.
        company_name='',
        pickup_location='',
        dropoff_location='',
    )

    # Write the opening CLAIMED event before any transition.
    JobEvent.objects.create(
        job=job,
        actor=request.user,
        event_type=EventType.JOB_CLAIMED,
        from_status=JobStatus.CLAIMED,
        to_status=JobStatus.CLAIMED,
        note=f"Job claimed by {request.driver.display_name}.",
    )

    # ---- 4 & 5. Auto-approve or flag for review -----------------------------

    initial_status = _determine_initial_status(driver_price, cx_price)
    event_type     = _determine_event_type(initial_status)

    note = (
        "Auto-approved: driver price is within CX rate."
        if initial_status == JobStatus.APPROVED
        else (
            f"Flagged for review: driver price (£{driver_price:.2f}) "
            f"exceeds CX price (£{cx_price:.2f}) "
            f"by £{(driver_price - cx_price):.2f}."
        )
    )

    job.transition_to(
        new_status=initial_status,
        actor=request.user,
        note=note,
    )

    logger.info(
        "Job %s claimed by driver %s → initial status: %s",
        load_id,
        request.driver.display_name,
        initial_status,
    )

    # ---- 6. Return HTMX partial --------------------------------------------

    # Re-fetch with select_related so the template has everything it needs
    # without extra queries.
    job.refresh_from_db()

    context = {
        'job':        job,
        'job_status': JobStatus,
        'is_new':     True,     # Template uses this to trigger the CSS entry animation.
    }
    return render(request, 'jobs/_job_card.html', context, status=200)


# =============================================================================
# MANAGER DECORATOR
# =============================================================================

def manager_required(view_func):
    """
    Restricts a view to authenticated staff users (is_staff=True).

    Chosen over a raw @user_passes_test(lambda u: u.is_staff) because:
      1. We can log the access attempt for auditing.
      2. We redirect non-staff drivers to their own dashboard rather than
         to the login page (which would confuse an already-logged-in driver).
      3. A named decorator is self-documenting at the call site — more
         legible than an anonymous lambda in every view signature.

    Usage:
        @manager_required
        def my_view(request): ...
    """
    @login_required
    @wraps(view_func)
    def wrapper(request: HttpRequest, *args, **kwargs):
        if not request.user.is_staff:
            logger.warning(
                "Non-staff user %s attempted to access manager view: %s",
                request.user.username,
                request.path,
            )
            # Redirect to driver dashboard — don't 403, which confirms the URL.
            return redirect('jobs:driver_dashboard')
        return view_func(request, *args, **kwargs)
    return wrapper


# =============================================================================
# MANAGER VIEWS
# =============================================================================

@manager_required
@require_GET
def manager_queue(request: HttpRequest) -> HttpResponse:
    """
    Renders the Ops Queue — all jobs currently awaiting manager review.

    Ordering: oldest claimed_at first (ascending). Managers work through
    backlog in FIFO order so no driver waits indefinitely while newer jobs
    jump the queue.

    select_related fetches claimed_by (Driver) and claimed_by.user in a
    single JOIN — the template needs driver.display_name and the optional
    portal username without firing per-row queries.

    Context:
        pending_jobs  — QuerySet of Job in PENDING_REVIEW, oldest first.
        job_status    — JobStatus enum for template comparisons.
        queue_count   — integer count, computed once to avoid hitting the
                        DB again for the counter badge in the template.
    """
    pending_jobs = (
        Job.objects
        .filter(status=JobStatus.PENDING_REVIEW)
        .select_related('claimed_by', 'claimed_by__user', 'approved_by')
        .order_by('claimed_at')          # Oldest first — FIFO review order.
    )

    context = {
        'pending_jobs': pending_jobs,
        'job_status':   JobStatus,
        'queue_count':  pending_jobs.count(),
    }
    return render(request, 'jobs/manager_queue.html', context)


@manager_required
@require_POST
def approve_job(request: HttpRequest, job_id: int) -> HttpResponse:
    """
    Approves a single PENDING_REVIEW job.

    Returns an empty HTTP 200 body on success. HTMX uses this empty response
    to remove the card from the DOM (outerHTML swap to nothing).

    Returns HTTP 409 if the transition is invalid (e.g. job was already
    actioned by another manager in a concurrent session). The 409 lets
    HTMX surface the error rather than silently doing nothing.

    URL arg:
        job_id  — integer PK of the Job to approve.
    """
    job = get_object_or_404(Job, pk=job_id, status=JobStatus.PENDING_REVIEW)

    try:
        job.transition_to(
            new_status=JobStatus.APPROVED,
            actor=request.user,
            note="Approved via Ops Queue.",
        )
    except ValidationError as exc:
        logger.error(
            "Manager %s failed to approve Job %s (pk=%s): %s",
            request.user.username, job.load_id, job_id, exc,
        )
        return HttpResponse(str(exc), status=409)

    logger.info(
        "Manager %s approved Job %s (pk=%s).",
        request.user.username, job.load_id, job_id,
    )
    # Empty 200 — HTMX swaps the card to nothing, removing it from the DOM.
    return HttpResponse(status=200)


@manager_required
@require_POST
def reject_job(request: HttpRequest, job_id: int) -> HttpResponse:
    """
    Rejects (cancels) a single PENDING_REVIEW job.

    Identical contract to approve_job: empty 200 on success, 409 on a
    state-machine violation. The driver's job disappears from their
    dashboard via ActiveJobManager on next load (CANCELLED jobs remain
    in the DB but are not soft-deleted — they appear with a Cancelled badge
    on the driver's own history if we build that view later).

    URL arg:
        job_id  — integer PK of the Job to reject/cancel.
    """
    job = get_object_or_404(Job, pk=job_id, status=JobStatus.PENDING_REVIEW)

    try:
        job.transition_to(
            new_status=JobStatus.CANCELLED,
            actor=request.user,
            note="Rejected via Ops Queue.",
        )
    except ValidationError as exc:
        logger.error(
            "Manager %s failed to reject Job %s (pk=%s): %s",
            request.user.username, job.load_id, job_id, exc,
        )
        return HttpResponse(str(exc), status=409)

    logger.info(
        "Manager %s rejected Job %s (pk=%s).",
        request.user.username, job.load_id, job_id,
    )
    return HttpResponse(status=200)


# =============================================================================
# MANAGER — PRICE CORRECTION VIEWS
# =============================================================================
#
# Three views cooperate to implement the inline edit pattern:
#
#   correction_form         GET   Swaps card-lower div to show the edit form.
#   correction_cancel       GET   Swaps card-lower div back to the default view.
#   correct_and_approve_job POST  Validates, saves, transitions, returns 200.
#
# HTMX target anatomy for these views:
#
#   ┌─ <article id="review-card-{pk}"> ─────────────────────────────┐
#   │  [header]                                                      │
#   │  [body]                                                        │
#   │  ┌─ <div id="card-lower-{pk}"> ──────────────────────────┐    │
#   │  │  [financial strip]                                     │    │
#   │  │  [action footer: Reject | Correct Price | Approve]     │    │
#   │  └────────────────────────────────────────────────────────┘    │
#   └────────────────────────────────────────────────────────────────┘
#
# correction_form swaps innerHTML of #card-lower-{pk} → edit form.
# correction_cancel swaps it back → _card_lower_default.html.
# correct_and_approve_job targets the whole <article> → empty 200 removes card.
#
# =============================================================================


@manager_required
@require_GET
def correction_form(request: HttpRequest, job_id: int) -> HttpResponse:
    """
    Returns the inline price-correction form partial.

    Swapped into #card-lower-{job_id} by the "Correct Price" button's hx-get.
    Replaces the financial strip and action footer with a single-field form
    + Cancel and Correct & Approve buttons.

    The full <article> card shell is untouched — only its lower section changes.
    """
    job = get_object_or_404(Job, pk=job_id, status=JobStatus.PENDING_REVIEW)
    return render(
        request,
        'jobs/_price_correction_form.html',
        {'job': job},
    )


@manager_required
@require_GET
def correction_cancel(request: HttpRequest, job_id: int) -> HttpResponse:
    """
    Cancels the inline edit, restoring the default card lower section.

    Swapped into #card-lower-{job_id} by the "Cancel" link in the edit form.
    Renders the identical template used by _manager_review_card.html's
    {% include %} — single source of truth, no duplication.
    """
    job = get_object_or_404(Job, pk=job_id, status=JobStatus.PENDING_REVIEW)
    return render(
        request,
        'jobs/_card_lower_default.html',
        {'job': job, 'job_status': JobStatus},
    )


@manager_required
@require_POST
def correct_and_approve_job(request: HttpRequest, job_id: int) -> HttpResponse:
    """
    Validates a new driver price, updates the job record, and approves it.

    Audit trail (critical):
        The correction is recorded in two places:
        1. django-simple-history captures the field-level diff on job.save(),
           showing the exact before/after value of driver_price.
        2. transition_to() writes a JobEvent whose note explicitly states
           the old price, the new price, and who made the change — giving
           the finance team a clear, human-readable correction record without
           needing to parse history diffs.

    HTMX contract (success):
        Returns empty HTTP 200. HTMX targets closest <article> and swaps
        outerHTML to nothing — card fades out identically to Approve/Reject.

    HTMX contract (validation failure):
        Returns HTTP 400 with _form_error.html partial. The form element
        uses hx-target-error="#correction-error-{pk}" so the error lands
        inside the edit form without disturbing the rest of the card.

    Request body:
        new_driver_price  str  — decimal string, e.g. "95.00"
    """
    job = get_object_or_404(Job, pk=job_id, status=JobStatus.PENDING_REVIEW)

    raw = request.POST.get('new_driver_price', '').strip()
    new_price, err = _parse_decimal(raw, 'Corrected Driver Price')

    if err:
        return render(
            request,
            'jobs/_form_error.html',
            {'errors': [err]},
            status=400,
        )

    if new_price == job.driver_price:
        return render(
            request,
            'jobs/_form_error.html',
            {'errors': [
                f"£{new_price:.2f} is already the current driver price. "
                "Use Approve directly, or enter a different amount."
            ]},
            status=400,
        )

    old_price = job.driver_price

    # ── Update the financial fact ─────────────────────────────────────────
    # simple-history will snapshot the driver_price diff automatically on save().
    job.driver_price = new_price
    job.save(update_fields=['driver_price'])

    # ── Transition with an explicit audit note ────────────────────────────
    correction_note = (
        f"Price corrected from £{old_price:.2f} to £{new_price:.2f} "
        f"and approved by {request.user.get_full_name() or request.user.username}."
    )
    try:
        job.transition_to(
            new_status=JobStatus.APPROVED,
            actor=request.user,
            note=correction_note,
        )
    except Exception as exc:
        logger.error(
            "correct_and_approve_job: transition failed for Job %s (pk=%s): %s",
            job.load_id, job_id, exc,
        )
        # Roll back the price change if the transition itself fails.
        job.driver_price = old_price
        job.save(update_fields=['driver_price'])
        return render(
            request,
            'jobs/_form_error.html',
            {'errors': [f"Could not approve job: {exc}"]},
            status=409,
        )

    logger.info(
        "Manager %s corrected driver_price on Job %s from £%s to £%s and approved.",
        request.user.username, job.load_id, old_price, new_price,
    )

    # Empty 200 — HTMX removes the card from the queue.
    return HttpResponse(status=200)