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
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
 
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, render, redirect
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django.urls import reverse
 
from .models import Driver, EventType, Job, JobEvent, JobStatus, PayoutBatch, PayoutBatchStatus
 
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
def delete_job(request: HttpRequest, job_id: int) -> HttpResponse:
    """
    Soft-deletes a single PENDING_REVIEW job from the Ops Queue.

    Replaces the old 'Reject' flow. The job is moved to the deletion bin
    and disappears from all active dashboards, freeing up the load_id.

    Returns an empty HTTP 200 body on success so HTMX can fade the card out.
    """
    job = get_object_or_404(Job, pk=job_id, status=JobStatus.PENDING_REVIEW)

    if job.is_deleted:
        return HttpResponse(status=200)

    actor_name = request.user.get_full_name() or request.user.username
    job.soft_delete(
        actor=request.user,
        note=f"Soft-deleted from Ops Queue by {actor_name}.",
    )

    logger.info(
        "Manager %s soft-deleted Job %s (pk=%s) from Ops Queue.",
        request.user.username, job.load_id, job_id,
    )
    # Empty 200 — HTMX swaps the card to nothing, removing it from the DOM.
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
"""
Finance Dashboard Views
================================================================

New additions:
  • _SECTION_CONFIGS      — module-level config dict; single source of truth
                            for all section-specific values (status, labels,
                            HX-Trigger event names). Consumed by both
                            _do_bulk_transition and finance_section_refresh.

  • _FINANCE_REVERSE_TRANSITIONS
                          — backward step map for the revert feature.
                            Deliberately kept separate from VALID_TRANSITIONS;
                            reverting is a manager override, not a normal flow.

  • _build_section_context — pure helper that builds the _finance_section.html
                            context dict from a section_id + driver filter.
                            DRY: both the bulk views and the refresh view use it.

  • finance_section_refresh (GET)
                          — lightweight GET view that re-renders one section
                            partial. Called by sections' hx-trigger listeners
                            when they receive the HX-Trigger event fired by a
                            sibling section's successful bulk action.

  • job_management_modal  (GET)  — returns the inline management modal partial.
  • revert_job_status     (POST) — manager override: steps a job one status back.
                                   Bypasses VALID_TRANSITIONS deliberately;
                                   writes a JobEvent manually for full audit.
  • finance_soft_delete   (POST) — soft-deletes a job from the finance dashboard.

HX-Trigger / cross-section sync contract:
  bulk_mark_cx_paid      succeeds → fires 'refresh-section-cx-paid' header
  bulk_mark_ready_to_pay succeeds → fires 'refresh-section-ready' header
  bulk_mark_paid_out     succeeds → no next section (PAID_OUT is terminal)

  Each section's <section> element listens for its own refresh event:
    hx-trigger="refresh-section-{id} from:body"
    hx-get="/finance/section/{id}/"
    hx-swap="outerHTML"
  When the event fires, HTMX fetches a fresh render of just that section.

HX-Refresh contract (modal actions):
  revert_job_status  and  finance_soft_delete  return HX-Refresh: true.
  This is the safest response: either action can move a job across sections
  or remove it entirely, so a full dashboard reload guarantees a clean state.
"""

# ─── Additional imports (all already present in views.py) ─────────────────────
# from decimal import Decimal
# from django.db.models import Sum
# from .models import Driver, EventType, Job, JobEvent, JobStatus


# =============================================================================
# MODULE-LEVEL CONSTANTS
# =============================================================================

# Maps section_id (as it appears in URLs and template IDs) to its full config.
# Every finance view that needs to know about a section reads from here —
# no magic strings scattered across view bodies.
_SECTION_CONFIGS: dict[str, dict] = {
    'approved': {
        'status':          JobStatus.APPROVED,
        'title':           'Approved — Awaiting CX Payment',
        'action_url_name': 'jobs:bulk_mark_cx_paid',
        'action_label':    'Mark CX Paid',
        'action_color':    'blue',
        # HX-Trigger event to fire on success — tells the NEXT section to refresh.
        'success_trigger': 'refresh-section-cx-paid',
    },
    'cx-paid': {
        'status':          JobStatus.CX_PAID,
        'title':           'CX Paid — Awaiting Driver Payment',
        'action_url_name': 'jobs:bulk_mark_ready_to_pay',
        'action_label':    'Mark Ready to Pay',
        'action_color':    'purple',
        'success_trigger': 'refresh-section-ready',
    },
    'ready': {
        'status':          JobStatus.READY_TO_PAY,
        'title':           'Ready to Pay — Pending Disbursement',
        'action_url_name': 'jobs:bulk_mark_paid_out',
        'action_label':    'Mark Paid Out',
        'action_color':    'emerald',
        # PAID_OUT is terminal — no downstream section exists to refresh.
        'success_trigger': None,
    },
}

# Backward step map for the status revert feature.
# Kept separate from VALID_TRANSITIONS — a revert is a deliberate manager
# override that bypasses the forward-only state machine. If we need to revert
# further back in future (PENDING_REVIEW → CLAIMED), add it here only.
_FINANCE_REVERSE_TRANSITIONS: dict[str, str] = {
    JobStatus.PAID_OUT:     JobStatus.READY_TO_PAY,
    JobStatus.READY_TO_PAY: JobStatus.CX_PAID,
    JobStatus.CX_PAID:      JobStatus.APPROVED,
    JobStatus.APPROVED:     JobStatus.PENDING_REVIEW,
}


# =============================================================================
# SHARED HELPERS
# =============================================================================

def _build_section_context(
    section_id: str,
    selected_driver_id: str = '',
    *,
    bulk_errors: list | None = None,
    success_count: int = 0,
) -> dict:
    """
    Builds and returns the complete context dict for _finance_section.html.

    Performs the DB query for remaining jobs in the section's status,
    applies the driver filter if provided, and aggregates the section total.

    Called by both _do_bulk_transition (returns section after acting on it)
    and finance_section_refresh (returns section in response to HX-Trigger).

    Args:
        section_id:         One of 'approved' | 'cx-paid' | 'ready'.
        selected_driver_id: Driver PK as string, or '' for no filter.
        bulk_errors:        Per-job error messages from the previous action.
        success_count:      Number of jobs transitioned in the previous action.
    """
    from django.db.models import Sum

    config = _SECTION_CONFIGS[section_id]

    qs = (
        Job.objects
        .filter(status=config['status'])
        .select_related('claimed_by', 'approved_by')
        .order_by('claimed_at')
    )

    if selected_driver_id:
        try:
            qs = qs.filter(claimed_by_id=int(selected_driver_id))
        except (ValueError, TypeError):
            selected_driver_id = ''

    section_total = qs.aggregate(t=Sum('driver_price'))['t'] or Decimal('0.00')

    return {
        'section_jobs':        qs,
        'section_total':       section_total,
        'section_id':          section_id,
        'section_title':       config['title'],
        'action_url':          config['action_url_name'],
        'action_label':        config['action_label'],
        'action_color':        config['action_color'],
        'selected_driver_id':  selected_driver_id,
        'bulk_errors':         bulk_errors or [],
        'success_count':       success_count,
    }


# =============================================================================
# FINANCE DASHBOARD
# =============================================================================

@manager_required
@require_GET
def finance_dashboard(request: HttpRequest) -> HttpResponse:
    """
    Finance reconciliation dashboard.

    Renders three status sections side-by-side (stacked on mobile):
      APPROVED      — approved but CX haven't paid us yet
      CX_PAID       — CX has paid; we now owe the driver
      READY_TO_PAY  — confirmed ready for driver disbursement

    Supports optional driver filtering via ?driver=<pk> GET param.
    The selected_driver_id is passed into each section partial so that
    hx-trigger-driven refresh GETs preserve the filter without JS.

    Context:
      approved_jobs      — QuerySet[Job] — APPROVED
      cx_paid_jobs       — QuerySet[Job] — CX_PAID
      ready_jobs         — QuerySet[Job] — READY_TO_PAY
      approved_total     — Decimal: Σ driver_price for approved_jobs
      cx_paid_total      — Decimal: Σ driver_price for cx_paid_jobs
      ready_total        — Decimal: Σ driver_price for ready_jobs
      pipeline_total     — Decimal: aggregate liability, all three sections
      drivers            — Drivers with finance-pipeline jobs (filter dropdown)
      selected_driver_id — str: active filter PK, or ''
      job_status         — JobStatus enum for template comparisons
    """
    from django.db.models import Sum

    driver_id = request.GET.get('driver', '').strip()

    finance_statuses = [JobStatus.APPROVED, JobStatus.CX_PAID, JobStatus.READY_TO_PAY]

    base_qs = (
        Job.objects
        .filter(status__in=finance_statuses)
        .select_related('claimed_by', 'approved_by')
        .order_by('claimed_at')
    )

    if driver_id:
        try:
            base_qs = base_qs.filter(claimed_by_id=int(driver_id))
        except (ValueError, TypeError):
            driver_id = ''

    approved_jobs = base_qs.filter(status=JobStatus.APPROVED)
    cx_paid_jobs  = base_qs.filter(status=JobStatus.CX_PAID)
    ready_jobs    = base_qs.filter(status=JobStatus.READY_TO_PAY)

    zero = Decimal('0.00')
    approved_total = approved_jobs.aggregate(t=Sum('driver_price'))['t'] or zero
    cx_paid_total  = cx_paid_jobs.aggregate(t=Sum('driver_price'))['t'] or zero
    ready_total    = ready_jobs.aggregate(t=Sum('driver_price'))['t'] or zero

    # Drivers with finance-pipeline work for the filter dropdown.
    # Explicit is_deleted=False because FK traversal bypasses ActiveJobManager.
    drivers_with_work = (
        Driver.objects
        .filter(jobs__status__in=finance_statuses, jobs__is_deleted=False)
        .distinct()
        .order_by('display_name')
    )

    context = {
        'approved_jobs':      approved_jobs,
        'cx_paid_jobs':       cx_paid_jobs,
        'ready_jobs':         ready_jobs,
        'approved_total':     approved_total,
        'cx_paid_total':      cx_paid_total,
        'ready_total':        ready_total,
        'pipeline_total':     approved_total + cx_paid_total + ready_total,
        'drivers':            drivers_with_work,
        'selected_driver_id': driver_id,
        'job_status':         JobStatus,
    }
    return render(request, 'jobs/finance_dashboard.html', context)


# =============================================================================
# SECTION REFRESH VIEW  (GET — driven by HX-Trigger events)
# =============================================================================

@manager_required
@require_GET
def finance_section_refresh(request: HttpRequest, section_id: str) -> HttpResponse:
    """
    Re-renders a single finance section partial in response to an HX-Trigger
    event fired by a sibling section's successful bulk action.

    HTMX wires this automatically: each <section> element has:
      hx-trigger="refresh-section-{id} from:body"
      hx-get="/finance/section/{id}/?driver=..."
      hx-swap="outerHTML"

    When a bulk action in the approved section fires HX-Trigger:
    refresh-section-cx-paid, the cx-paid section's listener fires this GET,
    and HTMX replaces the stale section with the freshly queried one.

    The ?driver= param is baked into the hx-get URL at render time by the
    template, so the filter is preserved across cross-section refreshes
    without any JavaScript involvement.

    URL arg:
        section_id — one of 'approved' | 'cx-paid' | 'ready'
    """
    if section_id not in _SECTION_CONFIGS:
        from django.http import Http404
        raise Http404(f"Unknown finance section: {section_id!r}")

    driver_id = request.GET.get('driver', '').strip()
    ctx = _build_section_context(section_id, driver_id)
    return render(request, 'jobs/_finance_section.html', ctx)


# =============================================================================
# BULK TRANSITION ENGINE
# =============================================================================

def _do_bulk_transition(
    request: HttpRequest,
    *,
    from_section_id: str,
    from_status: str,
    to_status: str,
    audit_note: str,
) -> HttpResponse:
    """
    Shared engine for all three bulk finance transition views.

    Processes each selected job individually through job.transition_to() so
    that VALID_TRANSITIONS is enforced per job and a JobEvent is written for
    every single state change. Never uses bulk_update() — partial failures
    are caught per-job and reported without aborting the rest of the batch.

    On success, adds an HX-Trigger response header that tells the downstream
    section to refresh itself via its own hx-trigger listener. This is the
    fix for the cross-section sync bug: the source section is updated via
    the direct outerHTML swap; the destination section is updated via the
    HX-Trigger event.

    Args:
        from_section_id: The section_id whose config to use (e.g. 'approved').
        from_status:     Status the jobs must currently be in.
        to_status:       Status to transition them into.
        audit_note:      Note written to JobEvent; supports {actor} placeholder.
    """
    job_ids_raw        = request.POST.getlist('job_ids')
    selected_driver_id = request.POST.get('selected_driver_id', '').strip()

    errors: list[str] = []
    success_count: int = 0
    actor_name = request.user.get_full_name() or request.user.username

    if not job_ids_raw:
        errors.append("No jobs selected. Tick at least one row and try again.")
    else:
        # Fetch only jobs still in the expected status.
        # Concurrent sessions or webhooks may have already advanced some.
        jobs_to_transition = (
            Job.objects
            .filter(pk__in=job_ids_raw, status=from_status)
            .select_related('claimed_by')
        )

        for job in jobs_to_transition:
            try:
                job.transition_to(
                    new_status=to_status,
                    actor=request.user,
                    note=audit_note.format(actor=actor_name),
                )
                success_count += 1
            except ValidationError as exc:
                errors.append(f"Job {job.load_id}: {exc}")
                logger.error(
                    "Finance bulk: Job %s (pk=%s) %s→%s failed for %s: %s",
                    job.load_id, job.pk, from_status, to_status,
                    request.user.username, exc,
                )

    if success_count:
        logger.info(
            "Finance: %s transitioned %d job(s) %s → %s.",
            actor_name, success_count, from_status, to_status,
        )

    # Re-render the source section (now contains only remaining jobs).
    ctx = _build_section_context(
        from_section_id,
        selected_driver_id,
        bulk_errors=errors,
        success_count=success_count,
    )
    response = render(request, 'jobs/_finance_section.html', ctx)

    # Fire HX-Trigger to prompt the downstream section to refresh itself.
    # Only fire if we actually moved jobs — no point refreshing if nothing changed.
    trigger_event = _SECTION_CONFIGS[from_section_id]['success_trigger']
    if trigger_event and success_count > 0:
        response['HX-Trigger'] = trigger_event

    return response


# =============================================================================
# BULK ACTION VIEWS
# =============================================================================

@manager_required
@require_POST
def bulk_mark_cx_paid(request: HttpRequest) -> HttpResponse:
    """
    Bulk-transitions APPROVED → CX_PAID.

    Business meaning: "CX has paid us for these jobs."
    Each job gets a JobEvent(CX_PAYMENT_RECEIVED) via transition_to().
    On success, fires HX-Trigger: refresh-section-cx-paid so the CX_PAID
    section refreshes itself automatically.
    """
    return _do_bulk_transition(
        request,
        from_section_id='approved',
        from_status=JobStatus.APPROVED,
        to_status=JobStatus.CX_PAID,
        audit_note="CX payment received. Marked CX Paid by {actor}.",
    )


@manager_required
@require_POST
def bulk_mark_ready_to_pay(request: HttpRequest) -> HttpResponse:
    """
    Bulk-transitions CX_PAID → READY_TO_PAY.

    Business meaning: "Reconciled and confirmed ready to pay the driver."
    Each job gets a JobEvent(MARKED_READY) via transition_to().
    On success, fires HX-Trigger: refresh-section-ready.
    """
    return _do_bulk_transition(
        request,
        from_section_id='cx-paid',
        from_status=JobStatus.CX_PAID,
        to_status=JobStatus.READY_TO_PAY,
        audit_note="Reconciled and marked Ready to Pay by {actor}.",
    )


@manager_required
@require_POST
def bulk_mark_paid_out(request: HttpRequest) -> HttpResponse:
    """
    Bulk-transitions READY_TO_PAY → PAID_OUT.

    Terminal finance step: "Driver has been paid."
    Each job gets a JobEvent(DRIVER_PAID) via transition_to().
    No HX-Trigger fired — PAID_OUT is terminal; no downstream section exists.
    """
    return HttpResponseBadRequest(
        "Payouts must be processed through the Payroll Dashboard."
    )
    return _do_bulk_transition(
        request,
        from_section_id='ready',
        from_status=JobStatus.READY_TO_PAY,
        to_status=JobStatus.PAID_OUT,
        audit_note="Driver paid out by {actor}.",
    )


# =============================================================================
# JOB MANAGEMENT MODAL VIEWS
# =============================================================================

@manager_required
@require_GET
def job_management_modal(request: HttpRequest, job_id: int) -> HttpResponse:
    """
    Returns the job management modal partial for a specific job.

    Fetched by hx-get on the load_id link in the finance table.
    Swapped into #modal-container by HTMX.

    The modal exposes two destructive actions:
      Revert Status   — steps the job one status backwards (manager override).
      Soft Delete     — moves the job to the 30-day deletion bin.

    Context:
      job              — Job instance
      job_status       — JobStatus enum
      revert_to_status — target status if revert is valid, or None
      revert_to_label  — human-readable label for revert_to_status
      can_revert       — bool: True if a backward transition is defined
    """
    job = get_object_or_404(Job, pk=job_id)

    revert_to_status = _FINANCE_REVERSE_TRANSITIONS.get(job.status)
    status_labels    = dict(JobStatus.choices)

    context = {
        'job':              job,
        'job_status':       JobStatus,
        'revert_to_status': revert_to_status,
        'revert_to_label':  status_labels.get(revert_to_status, '') if revert_to_status else '',
        'can_revert':       revert_to_status is not None,
    }
    return render(request, 'jobs/_job_management_modal.html', context)


@manager_required
@require_POST
def revert_job_status(request: HttpRequest, job_id: int) -> HttpResponse:
    """
    Steps a job one status backwards — a deliberate manager override.

    WHY THIS BYPASSES transition_to():
        VALID_TRANSITIONS only defines forward paths (the happy path).
        A revert is an exceptional correction, not a routine flow step.
        We deliberately skip transition_to()'s guard and write the JobEvent
        manually. The audit trail is therefore MORE explicit — the note
        records that this is a bypass, who did it, and what changed.

    Cleared side-effects on revert:
        If reverting APPROVED → PENDING_REVIEW, we clear approved_by so the
        job re-enters the ops queue in a clean state for re-review.

    Returns:
        HX-Refresh: true — safest response. A revert can move a job across
        finance sections or back into the ops queue, so a full reload is the
        only way to guarantee the dashboard reflects the new state correctly.
    """
    job = get_object_or_404(Job, pk=job_id)

    new_status = _FINANCE_REVERSE_TRANSITIONS.get(job.status)
    if not new_status:
        return HttpResponse(
            f"No revert target defined for status '{job.status}'.",
            status=400,
        )

    old_status  = job.status
    actor_name  = request.user.get_full_name() or request.user.username
    status_labels = dict(JobStatus.choices)

    # ── Apply the revert directly ──────────────────────────────────────────────
    # Deliberate bypass of VALID_TRANSITIONS (see docstring).
    # simple-history will snapshot the field diff automatically on save().
    job.status = new_status

    # Clear the approver stamp when walking back past APPROVED, so the job
    # re-enters the review queue cleanly without a stale approved_by value.
    if old_status == JobStatus.APPROVED and new_status == JobStatus.PENDING_REVIEW:
        job.approved_by = None

    job.save()

    # ── Write explicit audit event ─────────────────────────────────────────────
    JobEvent.objects.create(
        job=job,
        actor=request.user,
        event_type=EventType.NOTE_ADDED,
        from_status=old_status,
        to_status=new_status,
        note=(
            f"Status manually reverted from "
            f"'{status_labels[old_status]}' to '{status_labels[new_status]}' "
            f"by {actor_name}. Manager override — bypasses normal state machine."
        ),
    )

    logger.info(
        "Finance: Manager %s reverted Job %s (pk=%s) from %s → %s.",
        request.user.username, job.load_id, job_id, old_status, new_status,
    )

    response = HttpResponse(status=200)
    response['HX-Refresh'] = 'true'
    return response


@manager_required
@require_POST
def finance_soft_delete(request: HttpRequest, job_id: int) -> HttpResponse:
    """
    Soft-deletes a job from the Finance Dashboard.

    Calls job.soft_delete() which sets is_deleted=True, stamps deleted_at/
    deleted_by, and writes a JobEvent(SOFT_DELETED). The job immediately
    disappears from all standard queries via ActiveJobManager.

    Returns:
        HX-Refresh: true — the simplest correct response. Soft-deleting
        removes the job from the current section and potentially from other
        views, so a full reload is safer than a targeted partial swap.
    """
    job = get_object_or_404(Job, pk=job_id)

    if job.is_deleted:
        logger.warning(
            "Finance: Manager %s attempted to soft-delete Job %s (pk=%s) "
            "which is already deleted.",
            request.user.username, job.load_id, job_id,
        )
        response = HttpResponse(status=200)
        response['HX-Refresh'] = 'true'
        return response

    actor_name = request.user.get_full_name() or request.user.username
    job.soft_delete(
        actor=request.user,
        note=f"Soft-deleted from Finance Dashboard by {actor_name}.",
    )

    logger.info(
        "Finance: Manager %s soft-deleted Job %s (pk=%s).",
        request.user.username, job.load_id, job_id,
    )

    response = HttpResponse(status=200)
    response['HX-Refresh'] = 'true'
    return response
 
# ── Date range helpers ────────────────────────────────────────────────────────
 
def _date_range_this_month() -> tuple[date, date]:
    today = timezone.localdate()
    return today.replace(day=1), today
 
 
def _date_range_last_month() -> tuple[date, date]:
    today = timezone.localdate()
    first_of_this = today.replace(day=1)
    last_of_prev = first_of_this - timedelta(days=1)
    return last_of_prev.replace(day=1), last_of_prev
 
 
def _date_range_this_year() -> tuple[date, date]:
    today = timezone.localdate()
    return today.replace(month=1, day=1), today


 # =============================================================================
# AUTHENTICATION VIEWS
# =============================================================================
 
def _dashboard_url_for_user(user) -> str:
    """
    Returns the correct post-login redirect URL for a given user.
 
    Role routing:
        is_staff == True  → manager_queue  (Ops Queue is the manager's home)
        is_staff == False → driver_dashboard
 
    Centralised here so login_view and any future SSO callback can share
    the same routing logic without duplication.
    """
    from django.urls import reverse
    if user.is_staff:
        return reverse('jobs:manager_queue')
    return reverse('jobs:driver_dashboard')
 
 
def login_view(request: HttpRequest) -> HttpResponse:
    """
    Custom login view supporting both standard form POST and HTMX POST.
 
    HTMX contract:
        Request:  hx-post to /login/, hx-target="#login-error"
        Success:  HttpResponse(status=200) with HX-Redirect header.
                  HTMX sees the header and triggers a full browser navigation
                  to the dashboard URL — clean history entry, no SPA weirdness.
        Failure:  HttpResponse(status=401) with _login_error.html partial.
                  HTMX swaps the partial into #login-error. The form stays
                  in place; the user sees the error without a page reload.
 
    Standard POST (no HTMX, e.g. JS disabled):
        Success:  Standard HttpResponseRedirect to dashboard URL.
        Failure:  Re-renders login.html with form errors inline.
 
    Already-authenticated users are redirected to their dashboard immediately
    (GET or POST) — they should never see the login form.
    """
    from .forms import FleetAuthForm
 
    # Already logged in — send them home.
    if request.user.is_authenticated:
        return redirect(_dashboard_url_for_user(request.user))
 
    is_htmx = bool(request.headers.get('HX-Request'))
 
    if request.method == 'POST':
        form = FleetAuthForm(request, data=request.POST)
 
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            redirect_url = _dashboard_url_for_user(user)
 
            logger.info(
                "User %s logged in → redirecting to %s",
                user.username, redirect_url,
            )
 
            if is_htmx:
                # HX-Redirect instructs HTMX to perform a full client-side
                # navigation. This is intentional — we want a clean page load
                # at the dashboard, not an innerHTML swap of the login card.
                response = HttpResponse(status=200)
                response['HX-Redirect'] = redirect_url
                return response
 
            return redirect(redirect_url)
 
        # ── Authentication failed ─────────────────────────────────────────
        logger.warning(
            "Failed login attempt for username: %r (HTMX=%s)",
            request.POST.get('username', ''),
            is_htmx,
        )
 
        if is_htmx:
            # Return only the error partial — HTMX swaps it into #login-error.
            # Status 401 is returned so hx-target-error catches it correctly
            # (hx-target handles 2xx; hx-target-error handles 4xx/5xx).
            return render(
                request,
                'jobs/_login_error.html',
                {'form': form},
                status=200,
            )
 
        # Standard POST fallback: re-render the full page with errors.
        return render(request, 'jobs/login.html', {'form': form}, status=401)
 
    # ── GET — render the blank login form ─────────────────────────────────
    form = FleetAuthForm(request)
    return render(request, 'jobs/login.html', {'form': form})
 
 
def logout_view(request: HttpRequest) -> HttpResponse:
    """
    Logs the user out and redirects to the login page.
 
    Accepts both GET and POST (Django's LogoutView requires POST by default
    in newer versions, but we support both for simplicity during development).
    The logout link in base.html should use a POST form for CSRF safety in
    production; GET is acceptable during development.
    """
    username = request.user.username if request.user.is_authenticated else 'anonymous'
    logout(request)
    logger.info("User %s logged out.", username)
    return redirect('jobs:login')
 

# =============================================================================
# PAYROLL DASHBOARD
# =============================================================================
#
# View architecture:
#
#   payroll_dashboard       GET  Full page shell. Renders pending tab by default.
#   payroll_pending         GET  Tab partial: READY_TO_PAY jobs grouped by driver.
#   payroll_history         GET  Tab partial: PayoutBatch records with filters.
#   generate_payout_batch   POST Create batch; HX-Refresh on success.
#   batch_detail_panel      GET  Inline detail partial for a single batch.
#   mark_batch_paid         POST Mark batch status=PAID_OUT; partial card update.
#
# Tab HTMX contract:
#   Tab buttons use hx-get to load their respective partial into #tab-content.
#   hx-push-url="true" keeps the URL in sync so the active tab is bookmarkable.
#   The active tab state (amber underline) is managed by CSS on the server-rendered
#   response — the partial includes the tab bar so the active state re-renders.
#
# =============================================================================

def _build_pending_groups(jobs_qs) -> list[dict]:
    """
    Groups a queryset of READY_TO_PAY jobs by driver.

    Computes per-driver financial totals using each driver's individual
    commission_rate — this is why we can't use a simple ORM GROUP BY with
    a global rate. The grouping is done in Python after a single DB fetch.

    Returns a list of dicts (one per driver) ordered by driver display_name:
        driver            — Driver instance
        jobs              — list of Job instances
        job_count         — int
        total_driver_gross — Decimal
        total_commission  — Decimal
        total_net_payout  — Decimal (= total_driver_gross - total_commission)
        total_variance    — Decimal (informational; not in net_payout)
    """
    TWO = Decimal('0.01')
    groups: dict[int, dict] = {}

    for job in jobs_qs:
        pk = job.claimed_by_id
        if pk not in groups:
            groups[pk] = {
                'driver':             job.claimed_by,
                'jobs':               [],
                'job_count':          0,
                'total_driver_gross': Decimal('0'),
                'total_commission':   Decimal('0'),
                'total_net_payout':   Decimal('0'),
                'total_variance':     Decimal('0'),
            }
        g = groups[pk]
        g['jobs'].append(job)
        g['job_count']          += 1
        g['total_driver_gross'] += job.driver_price
        g['total_commission']   += job.commission_revenue   # uses driver.commission_rate
        g['total_net_payout']   += job.driver_net_payout
        g['total_variance']     += job.variance_bonus

    # Quantize totals to 2dp.
    for g in groups.values():
        for key in ('total_driver_gross', 'total_commission',
                    'total_net_payout', 'total_variance'):
            g[key] = g[key].quantize(Decimal('0.01'))

    return sorted(groups.values(), key=lambda g: g['driver'].display_name)


def _parse_history_filters(request: HttpRequest) -> dict:
    """
    Parses GET params for the history tab filter bar.
    Mirrors _parse_filter_params() but targets PayoutBatch.created_at.
    """
    preset       = request.GET.get('date_preset', 'this_month')
    driver_id_raw = request.GET.get('driver_id', '')

    if preset == 'last_month':
        date_from, date_to = _date_range_last_month()
    elif preset == 'this_year':
        date_from, date_to = _date_range_this_year()
    elif preset == 'custom':
        try:
            date_from = date.fromisoformat(request.GET.get('date_from', ''))
            date_to   = date.fromisoformat(request.GET.get('date_to', ''))
        except ValueError:
            date_from, date_to = _date_range_this_month()
            preset = 'this_month'
    else:
        preset = 'this_month'
        date_from, date_to = _date_range_this_month()

    selected_driver = None
    driver_id       = None
    if driver_id_raw.isdigit():
        driver_id       = int(driver_id_raw)
        selected_driver = Driver.objects.filter(pk=driver_id).first()

    return {
        'date_preset': preset,
        'date_from':   date_from,
        'date_to':     date_to,
        'driver_id':   driver_id,
        'driver':      selected_driver,
        'all_drivers': Driver.objects.filter(is_active=True).order_by('display_name'),
        'presets': [
            ('this_month', 'This Month'),
            ('last_month', 'Last Month'),
            ('this_year',  'This Year'),
            ('custom',     'Custom Range'),
        ],
    }


# ── Views ─────────────────────────────────────────────────────────────────────

@manager_required
@require_GET
def payroll_dashboard(request: HttpRequest) -> HttpResponse:
    """
    Full page shell for the Payroll Dashboard.
    Renders the pending tab content inline on first load so the page is
    immediately useful without a second HTMX request.
    """
    pending_jobs = (
        Job.objects
        .filter(status=JobStatus.READY_TO_PAY)
        .select_related('claimed_by')
        .order_by('claimed_by__display_name', '-claimed_at')
    )
    driver_groups  = _build_pending_groups(pending_jobs)
    pending_count  = sum(g['job_count'] for g in driver_groups)

    context = {
        'active_tab':    'pending',
        'driver_groups': driver_groups,
        'pending_count': pending_count,
    }
    return render(request, 'jobs/payroll_dashboard.html', context)


@manager_required
@require_GET
def payroll_pending(request: HttpRequest) -> HttpResponse:
    if not request.headers.get('HX-Request'):
        return redirect('jobs:payroll_dashboard')
    """
    HTMX tab partial — Pending Payouts.
    Returned when the user switches to the Pending tab.
    """
    pending_jobs = (
        Job.objects
        .filter(status=JobStatus.READY_TO_PAY)
        .select_related('claimed_by')
        .order_by('claimed_by__display_name', '-claimed_at')
    )
    driver_groups = _build_pending_groups(pending_jobs)
    pending_count = sum(g['job_count'] for g in driver_groups)

    return render(request, 'jobs/_payroll_pending.html', {
        'active_tab':    'pending',
        'driver_groups': driver_groups,
        'pending_count': pending_count,
    })


@manager_required
@require_GET
def payroll_history(request: HttpRequest) -> HttpResponse:
    if not request.headers.get('HX-Request'):
        return redirect('jobs:payroll_dashboard')
    """
    HTMX tab partial — Payout History.
    Supports the same filter bar pattern as the accounts dashboard.
    """
    filters = _parse_history_filters(request)

    batches_qs = (
        PayoutBatch.objects
        .select_related('driver', 'created_by')
        .filter(
            created_at__date__gte=filters['date_from'],
            created_at__date__lte=filters['date_to'],
        )
        .order_by('-created_at')
    )
    if filters['driver_id']:
        batches_qs = batches_qs.filter(driver_id=filters['driver_id'])

    # Summary KPIs for the filtered period.
    from django.db.models import Sum, Count
    summary = batches_qs.aggregate(
        batch_count     = Count('id'),
        total_payout    = Sum('total_net_payout'),
        total_profit    = Sum('total_company_profit'),
        total_vat_kept  = Sum('total_vat_retained'),
    )

    return render(request, 'jobs/_payroll_history.html', {
        'active_tab': 'history',
        'filters':    filters,
        'batches':    batches_qs,
        'summary':    summary,
        'batch_status': PayoutBatchStatus,
    })


@manager_required
@require_POST
def generate_payout_batch(request: HttpRequest) -> HttpResponse:
    """
    Creates a PayoutBatch for a driver from selected READY_TO_PAY jobs.

    POST body:
        driver_id  — int PK of the Driver
        job_ids    — list of int PKs (sent as repeated form fields: job_ids=1&job_ids=2)

    On success: HX-Refresh causes the browser to reload the full page,
    ensuring both the pending tab (jobs removed) and history tab (new batch)
    reflect the change.

    On failure: returns a 400 with an inline error partial rendered into
    #batch-error-{driver_id} so the specific driver card shows the error.
    """
    driver_id_raw = request.POST.get('driver_id', '')
    job_id_strs   = request.POST.getlist('job_ids')

    # ── Validate inputs ──────────────────────────────────────────────────
    if not driver_id_raw.isdigit():
        return render(request, 'jobs/_form_error.html',
                      {'errors': ['Invalid driver ID.']}, status=400)

    driver = Driver.objects.filter(pk=int(driver_id_raw), is_active=True).first()
    if not driver:
        return render(request, 'jobs/_form_error.html',
                      {'errors': ['Driver not found or inactive.']}, status=400)

    if not job_id_strs:
        return render(request, 'jobs/_form_error.html',
                      {'errors': ['No jobs selected. Please tick at least one job.']},
                      status=400)

    try:
        job_ids = [int(j) for j in job_id_strs if j.isdigit()]
    except ValueError:
        return render(request, 'jobs/_form_error.html',
                      {'errors': ['Invalid job selection.']}, status=400)

    if not job_ids:
        return render(request, 'jobs/_form_error.html',
                      {'errors': ['No valid jobs selected.']}, status=400)

    # ── Create the batch (atomic) ────────────────────────────────────────
    try:
        batch = PayoutBatch.create_for_driver(
            driver     = driver,
            job_ids    = job_ids,
            created_by = request.user,
        )
    except Exception as exc:
        logger.error(
            "generate_payout_batch: failed for driver %s: %s",
            driver.display_name, exc,
        )
        return render(request, 'jobs/_form_error.html',
                      {'errors': [str(exc)]}, status=400)

    logger.info(
        "Payout Batch #%s created for %s (%d jobs, £%s net) by %s.",
        batch.pk, driver.display_name, len(job_ids),
        batch.total_net_payout, request.user.username,
    )

    # Explicit redirect — forces the browser back to the full dashboard shell
    response = HttpResponse(status=200)
    response['HX-Redirect'] = reverse('jobs:payroll_dashboard')
    return response


@manager_required
@require_GET
def batch_detail_panel(request: HttpRequest, batch_id: int) -> HttpResponse:
    """
    Returns the inline detail panel for a single PayoutBatch.

    HTMX inline expand pattern:
        Clicking a batch row's expand button calls hx-get on this view,
        targeting the <tr id="batch-detail-{pk}"> slot below that row.
        A second click on the same button sends the same GET, but the view
        checks a toggle flag via GET param `?open=1` and returns empty
        content to collapse.

    GET params:
        open — '1' if expanding, absent or '0' if collapsing (toggle)
    """
    # Collapse: return empty content to clear the detail row.
    if request.GET.get('open') != '1':
        return HttpResponse('')

    batch = get_object_or_404(
        PayoutBatch.objects.select_related('driver', 'created_by'),
        pk=batch_id,
    )
    jobs = (
        batch.jobs
        .select_related('claimed_by')
        .order_by('-claimed_at')
    )

    return render(request, 'jobs/_batch_detail_panel.html', {
        'batch':        batch,
        'jobs':         jobs,
        'batch_status': PayoutBatchStatus,
    })


@manager_required
@require_POST
def mark_batch_paid(request: HttpRequest, batch_id: int) -> HttpResponse:
    """
    Marks a PENDING PayoutBatch as PAID_OUT (payment confirmed sent).

    Returns the updated batch row partial so HTMX can swap it in-place —
    the status pill updates from amber to green without a page reload.
    """
    batch = get_object_or_404(
        PayoutBatch.objects.select_related('driver'),
        pk=batch_id,
        status=PayoutBatchStatus.PENDING,
    )

    try:
        batch.mark_paid(actor=request.user)
    except Exception as exc:
        logger.error("mark_batch_paid: Batch #%s: %s", batch_id, exc)
        return HttpResponse(str(exc), status=409)

    logger.info(
        "Batch #%s marked PAID_OUT by %s.", batch_id, request.user.username
    )

    # Return the updated row partial — HTMX swaps it in-place.
    return render(request, 'jobs/_batch_history_row.html', {
        'batch':        batch,
        'batch_status': PayoutBatchStatus,
        'detail_open':  False,
    })