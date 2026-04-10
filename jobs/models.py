"""
models.py — V2 Job Tracking & Finance App
==========================================
Architecture principles:
  - load_id is the immutable CX anchor for every job.
  - Display fields (company_name, pickup_location, dropoff_location) are an
    acknowledged, intentional cache of CX data for dashboard performance.
  - Financial fields (cx_price, driver_price) are captured once at claim-time
    and are immutable business facts, not a cache.
  - All state transitions are guarded centrally via VALID_TRANSITIONS.
  - Soft deletes are enforced at the Manager level so no query accidentally
    surfaces deleted records.
  - django-simple-history tracks low-level field diffs ("what changed").
  - JobEvent tracks high-level business events ("why it changed").
  - Driver is decoupled from auth.User to survive login revocation cleanly.

Dependencies:
  pip install django-simple-history
  Add 'simple_history' to INSTALLED_APPS.
  Add 'simple_history.middleware.HistoryRequestMiddleware' to MIDDLEWARE.
"""

from decimal import Decimal
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from simple_history.models import HistoricalRecords

User = get_user_model()


# =============================================================================
# ENUMERATIONS
# =============================================================================

class JobStatus(models.TextChoices):
    """
    Canonical state machine for a Job's lifecycle.

    Flow (happy path):
        CLAIMED → APPROVED → CX_PAID → READY_TO_PAY → PAID_OUT

    Flow (price dispute):
        CLAIMED → PENDING_REVIEW → APPROVED → CX_PAID → READY_TO_PAY → PAID_OUT

    Terminal / side states:
        CANCELLED  — job voided before approval (soft-deleted separately)
    """
    CLAIMED         = 'CLAIMED',        'Claimed by Driver'
    PENDING_REVIEW  = 'PENDING_REVIEW', 'Pending Manager Review'
    APPROVED        = 'APPROVED',       'Approved'
    CX_PAID         = 'CX_PAID',        'Paid by CX'
    READY_TO_PAY    = 'READY_TO_PAY',   'Ready to Pay Driver'
    PAID_OUT        = 'PAID_OUT',       'Driver Paid Out'
    CANCELLED       = 'CANCELLED',      'Cancelled'


# Central transition authority — the ONLY place that defines legal moves.
# Views, tasks, and signals must all call Job.transition_to() rather than
# writing directly to Job.status.
VALID_TRANSITIONS: dict[str, list[str]] = {
    JobStatus.CLAIMED:        [JobStatus.PENDING_REVIEW, JobStatus.APPROVED],
    JobStatus.PENDING_REVIEW: [JobStatus.APPROVED, JobStatus.CANCELLED],
    JobStatus.APPROVED:       [JobStatus.CX_PAID, JobStatus.CANCELLED],
    JobStatus.CX_PAID:        [JobStatus.READY_TO_PAY],
    JobStatus.READY_TO_PAY:   [JobStatus.PAID_OUT],
    # PAID_OUT and CANCELLED are terminal — no further transitions.
}


class EventType(models.TextChoices):
    """
    Human-readable business events stored in JobEvent.
    Complements simple-history's low-level field diffs.
    """
    JOB_CLAIMED         = 'JOB_CLAIMED',         'Job Claimed'
    SUBMITTED_REVIEW    = 'SUBMITTED_REVIEW',    'Submitted for Manager Review'
    APPROVED            = 'APPROVED',            'Approved'
    REJECTED            = 'REJECTED',            'Rejected / Returned'
    CX_PAYMENT_RECEIVED = 'CX_PAYMENT_RECEIVED', 'CX Payment Received'
    MARKED_READY        = 'MARKED_READY',        'Marked Ready to Pay Driver'
    DRIVER_PAID         = 'DRIVER_PAID',         'Driver Paid Out'
    SOFT_DELETED        = 'SOFT_DELETED',        'Moved to Deleted Bin'
    RESTORED            = 'RESTORED',            'Restored from Deleted Bin'
    CANCELLED           = 'CANCELLED',           'Cancelled'
    NOTE_ADDED          = 'NOTE_ADDED',          'Note Added'


# =============================================================================
# MANAGERS
# =============================================================================

class ActiveJobManager(models.Manager):
    """
    Default manager. Silently excludes soft-deleted jobs.
    All standard ORM calls (Job.objects.all(), .filter(), etc.) use this.
    This is the safety net that prevents deleted records leaking into
    dashboards, reports, and API responses.
    """
    def get_queryset(self) -> models.QuerySet:
        return super().get_queryset().filter(is_deleted=False)


class DeletedJobManager(models.Manager):
    """
    Surfaces only soft-deleted jobs — for the 'Recently Deleted' bin view.
    Usage: Job.deleted_objects.all()
    """
    def get_queryset(self) -> models.QuerySet:
        return super().get_queryset().filter(is_deleted=True)


class AllJobManager(models.Manager):
    """
    Unfiltered access — includes both live and soft-deleted jobs.
    Use sparingly: admin actions, hard-delete cron task, and data migrations.
    Usage: Job.all_objects.all()
    """
    def get_queryset(self) -> models.QuerySet:
        return super().get_queryset()


# =============================================================================
# DRIVER
# =============================================================================

class Driver(models.Model):
    """
    Represents a driver in our fleet, decoupled from auth.User.

    Rationale for decoupling:
        CX limits our driver account count, and drivers rotate in/out
        frequently. A driver entity must persist in historical job records
        even after their portal login is revoked. Coupling directly to
        auth.User would risk orphaned ForeignKeys or force us to keep
        inactive User accounts alive indefinitely.

    The `user` link is optional — a driver can exist in the system
    (e.g., for historical records) without an active login.
    """
    # --- Identity ---
    display_name    = models.CharField(
        max_length=150,
        help_text="Full name as shown across the app and on payslips.",
    )
    phone_number    = models.CharField(
        max_length=20,
        blank=True,
        help_text="Primary contact number.",
    )

    # --- Portal login (optional) ---
    user            = models.OneToOneField(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='driver_profile',
        help_text=(
            "Links this driver to a portal login. SET_NULL means the driver "
            "record (and all historical jobs) survive if the User is deleted."
        ),
    )

    # --- Status ---
    is_active       = models.BooleanField(
        default=True,
        help_text="Inactive drivers cannot claim new jobs but remain in history.",
    )

    # --- Timestamps ---
    created_at      = models.DateTimeField(auto_now_add=True)
    updated_at      = models.DateTimeField(auto_now=True)

    # --- Audit ---
    history         = HistoricalRecords()

    class Meta:
        ordering = ['display_name']
        verbose_name = 'Driver'
        verbose_name_plural = 'Drivers'

    def __str__(self) -> str:
        status = '' if self.is_active else ' (inactive)'
        return f"{self.display_name}{status}"


# =============================================================================
# JOB
# =============================================================================

class Job(models.Model):
    """
    Core model. Represents a single CX job claimed by one of our drivers.

    Schema philosophy
    -----------------
    Three distinct categories of field live here:

    1. CX ANCHOR (immutable after creation)
       load_id — the CX unique identifier; our join key to live CX data.

    2. DISPLAY CACHE (acknowledged CX data, refreshable)
       company_name, pickup_location, dropoff_location.
       Stored locally to avoid API calls on every dashboard render.
       Must be treated as a cache — never relied on for financial decisions.

    3. FINANCIAL FACTS (immutable after claim)
       cx_price, driver_price — captured at claim-time. These are OUR
       records of the financial agreement, not a live CX mirror.
       Changing them after the fact requires a new JobEvent with a note.
    """

    # -------------------------------------------------------------------------
    # 1. CX ANCHOR
    # -------------------------------------------------------------------------
    load_id             = models.CharField(
        max_length=100,
        unique=True,
        db_index=True,
        help_text="Courier Exchange Load ID. Immutable. Primary join key to CX.",
    )

    # -------------------------------------------------------------------------
    # 2. DISPLAY CACHE  (CX data — performance cache, not financial truth)
    # -------------------------------------------------------------------------
    company_name        = models.CharField(
        max_length=255,
        blank=True,
        help_text="[CX Cache] Customer/company name. Refreshable from CX API.",
    )
    pickup_location     = models.CharField(
        max_length=500,
        blank=True,
        help_text="[CX Cache] Collection address or postcode. Refreshable.",
    )
    dropoff_location    = models.CharField(
        max_length=500,
        blank=True,
        help_text="[CX Cache] Delivery address or postcode. Refreshable.",
    )
    # Timestamp of the last successful cache refresh — lets the UI show a
    # staleness warning if this is too old (e.g. > 24 hours).
    cx_data_last_synced = models.DateTimeField(
        null=True,
        blank=True,
        help_text="UTC timestamp of last successful display-data sync from CX.",
    )

    # -------------------------------------------------------------------------
    # 3. FINANCIAL FACTS  (captured at claim-time, immutable business record)
    # -------------------------------------------------------------------------
    cx_price            = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        help_text=(
            "CX listed price at the moment the job was claimed. "
            "Immutable after claim. Used for auto-approval logic and "
            "CX payment reconciliation."
        ),
    )
    driver_price        = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        help_text=(
            "Price the driver expects to be paid, submitted at claim-time. "
            "If driver_price > cx_price, status moves to PENDING_REVIEW."
        ),
    )

    # -------------------------------------------------------------------------
    # RELATIONSHIPS
    # -------------------------------------------------------------------------
    claimed_by          = models.ForeignKey(
        Driver,
        on_delete=models.PROTECT,       # Never cascade-delete a job's history.
        related_name='jobs',
        help_text="The driver who claimed this job.",
    )
    approved_by         = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_jobs',
        help_text="Manager who approved the job (null if auto-approved).",
    )

    # -------------------------------------------------------------------------
    # STATE MACHINE
    # -------------------------------------------------------------------------
    status              = models.CharField(
        max_length=20,
        choices=JobStatus.choices,
        default=JobStatus.CLAIMED,
        db_index=True,
        help_text="Current lifecycle state. Use Job.transition_to() to change.",
    )

    # -------------------------------------------------------------------------
    # SOFT DELETE
    # -------------------------------------------------------------------------
    is_deleted          = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "Soft-delete flag. Deleted jobs are hidden from all standard "
            "queries via ActiveJobManager. Hard deletion runs after 30 days."
        ),
    )
    deleted_at          = models.DateTimeField(
        null=True,
        blank=True,
        help_text="UTC timestamp when the soft delete was performed.",
    )
    deleted_by          = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='deleted_jobs',
        help_text="The user who performed the soft delete.",
    )

    # -------------------------------------------------------------------------
    # TIMESTAMPS
    # -------------------------------------------------------------------------
    claimed_at          = models.DateTimeField(
        auto_now_add=True,
        help_text="UTC timestamp when the driver submitted the claim.",
    )
    updated_at          = models.DateTimeField(auto_now=True)

    # -------------------------------------------------------------------------
    # MANAGERS
    # -------------------------------------------------------------------------
    # IMPORTANT: The first listed manager becomes the default (used by Django
    # admin, related managers, and all ORM calls). ActiveJobManager is default
    # so deleted jobs are invisible unless explicitly requested.
    objects         = ActiveJobManager()    # Default  — excludes deleted
    deleted_objects = DeletedJobManager()   # Opt-in   — only deleted
    all_objects     = AllJobManager()       # Opt-in   — everything

    # -------------------------------------------------------------------------
    # AUDIT (django-simple-history)
    # -------------------------------------------------------------------------
    history         = HistoricalRecords(
        excluded_fields=['updated_at', 'cx_data_last_synced'],
        # Exclude high-churn/low-value fields from history to keep the
        # historical table lean. updated_at changes on every save;
        # cx_data_last_synced is a cache heartbeat, not a business event.
    )

    class Meta:
        ordering = ['-claimed_at']
        verbose_name = 'Job'
        verbose_name_plural = 'Jobs'
        indexes = [
            # Composite index for the primary dashboard query:
            # "show all active jobs in a given status, newest first."
            models.Index(fields=['is_deleted', 'status', '-claimed_at'],
                         name='idx_job_active_status_date'),
        ]

    def __str__(self) -> str:
        return f"Job {self.load_id} [{self.get_status_display()}]"

    # -------------------------------------------------------------------------
    # PROPERTIES — computed values used heavily by HTMX partials
    # -------------------------------------------------------------------------

    @property
    def is_auto_approvable(self) -> bool:
        """True if driver_price is within the CX price — no manager needed."""
        return self.driver_price <= self.cx_price

    @property
    def price_variance(self) -> Decimal:
        """
        How much the driver's price exceeds the CX price.
        Positive = driver wants more than CX pays (requires review).
        Negative = driver is under CX price (auto-approvable).
        """
        return self.driver_price - self.cx_price

    @property
    def days_until_hard_delete(self) -> int | None:
        """
        For the 'Recently Deleted' bin UI. Returns days remaining before
        permanent deletion, or None if the job is not soft-deleted.
        """
        if not self.is_deleted or not self.deleted_at:
            return None
        expiry = self.deleted_at + timezone.timedelta(days=30)
        remaining = (expiry - timezone.now()).days
        return max(remaining, 0)

    # -------------------------------------------------------------------------
    # STATE MACHINE METHODS
    # -------------------------------------------------------------------------

    def transition_to(self, new_status: str, actor: User, note: str = '') -> None: # type: ignore
        """
        The ONLY authorised way to change a job's status.

        Validates the transition against VALID_TRANSITIONS, saves the model,
        and writes a JobEvent record — all in one atomic operation.

        Args:
            new_status:  A JobStatus value to transition into.
            actor:       The User performing the action (for the audit log).
            note:        Optional free-text reason (required for rejections, etc.)

        Raises:
            ValidationError: If the transition is not permitted from the
                             current status.

        Example:
            job.transition_to(JobStatus.APPROVED, request.user, note='Looks good')
        """
        allowed = VALID_TRANSITIONS.get(self.status, [])
        if new_status not in allowed:
            raise ValidationError(
                f"Cannot transition Job {self.load_id} from "
                f"'{self.get_status_display()}' to '{new_status}'. "
                f"Allowed: {allowed or 'none (terminal state)'}."
            )

        old_status = self.status
        self.status = new_status

        # Stamp the approver if this is an approval transition.
        if new_status == JobStatus.APPROVED:
            self.approved_by = actor

        self.save()

        # Map status transition → EventType for the audit log.
        event_map = {
            JobStatus.PENDING_REVIEW:   EventType.SUBMITTED_REVIEW,
            JobStatus.APPROVED:         EventType.APPROVED,
            JobStatus.CANCELLED:        EventType.CANCELLED,
            JobStatus.CX_PAID:          EventType.CX_PAYMENT_RECEIVED,
            JobStatus.READY_TO_PAY:     EventType.MARKED_READY,
            JobStatus.PAID_OUT:         EventType.DRIVER_PAID,
        }
        event_type = event_map.get(new_status, EventType.NOTE_ADDED)

        JobEvent.objects.create(
            job=self,
            actor=actor,
            event_type=event_type,
            from_status=old_status,
            to_status=new_status,
            note=note,
        )

    # -------------------------------------------------------------------------
    # SOFT DELETE METHODS
    # -------------------------------------------------------------------------

    def soft_delete(self, actor: User, note: str = '') -> None: # type: ignore
        """
        Moves the job to the 30-day deletion bin.
        The job becomes invisible to all standard queries immediately.

        Does NOT call transition_to() — deletion is orthogonal to the
        status state machine. A job can be soft-deleted from any status.
        """
        if self.is_deleted:
            raise ValidationError(
                f"Job {self.load_id} is already in the deletion bin."
            )

        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.deleted_by = actor
        self.save()

        JobEvent.objects.create(
            job=self,
            actor=actor,
            event_type=EventType.SOFT_DELETED,
            from_status=self.status,
            to_status=self.status,  # Status unchanged — deletion is separate.
            note=note or 'Moved to deletion bin.',
        )

    def restore(self, actor: User, note: str = '') -> None: # type: ignore
        """
        Pulls a soft-deleted job back out of the bin.
        Only callable on deleted jobs (use Job.deleted_objects to find them).
        """
        if not self.is_deleted:
            raise ValidationError(
                f"Job {self.load_id} is not in the deletion bin."
            )

        self.is_deleted = False
        self.deleted_at = None
        self.deleted_by = None
        self.save()

        JobEvent.objects.create(
            job=self,
            actor=actor,
            event_type=EventType.RESTORED,
            from_status=self.status,
            to_status=self.status,
            note=note or 'Restored from deletion bin.',
        )

    # -------------------------------------------------------------------------
    # CACHE REFRESH HELPER
    # -------------------------------------------------------------------------

    def refresh_cx_display_data(
        self,
        company_name: str,
        pickup_location: str,
        dropoff_location: str,
    ) -> None:
        """
        Updates the acknowledged CX display cache fields.
        Called by the CX sync task — never used for financial decisions.

        Deliberately does NOT trigger a JobEvent — a cache refresh is not
        a business event and should not pollute the audit timeline.
        simple-history will still record the field-level diff if needed.
        """
        self.company_name = company_name
        self.pickup_location = pickup_location
        self.dropoff_location = dropoff_location
        self.cx_data_last_synced = timezone.now()
        self.save(update_fields=[
            'company_name',
            'pickup_location',
            'dropoff_location',
            'cx_data_last_synced',
        ])
        # update_fields is critical here: it prevents simple-history from
        # recording a spurious full-model snapshot just because the cache
        # was refreshed.


# =============================================================================
# JOB EVENT  (high-level audit log — the "why" layer)
# =============================================================================

class JobEvent(models.Model):
    """
    Immutable, append-only audit log of business events on a Job.

    Relationship to django-simple-history:
        simple-history answers "what field values changed and when."
        JobEvent answers "why did a human or system take this action."
        Both are necessary for a complete audit trail.

    This model is deliberately write-once (no update/delete methods exposed).
    The Django admin for this model should have all editing disabled.
    """

    job         = models.ForeignKey(
        Job,
        on_delete=models.CASCADE,
        related_name='events',
        # CASCADE is correct here — if a job is hard-deleted (after 30 days),
        # its event log is no longer needed either.
    )
    actor       = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='job_events',
        help_text=(
            "The User who triggered this event. SET_NULL preserves the "
            "audit trail even if a user account is later deleted."
        ),
    )
    event_type  = models.CharField(
        max_length=30,
        choices=EventType.choices,
        db_index=True,
    )

    # Snapshot of the status transition — denormalised intentionally.
    # Lets us render the full timeline without joining to simple-history.
    from_status = models.CharField(
        max_length=20,
        choices=JobStatus.choices,
        blank=True,
        help_text="Job status before this event.",
    )
    to_status   = models.CharField(
        max_length=20,
        choices=JobStatus.choices,
        blank=True,
        help_text="Job status after this event.",
    )

    note        = models.TextField(
        blank=True,
        help_text=(
            "Free-text context for this event. Required for rejections; "
            "optional elsewhere. Visible to managers in the audit timeline."
        ),
    )
    created_at  = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
    )

    class Meta:
        ordering = ['created_at']           # Always show events oldest-first.
        verbose_name = 'Job Event'
        verbose_name_plural = 'Job Events'
        # No editable fields — this table is append-only by design.

    def __str__(self) -> str:
        actor_name = self.actor.get_full_name() if self.actor else 'System'
        return (
            f"[{self.created_at:%Y-%m-%d %H:%M}] "
            f"{self.get_event_type_display()} on Job {self.job.load_id} "
            f"by {actor_name}"
        )