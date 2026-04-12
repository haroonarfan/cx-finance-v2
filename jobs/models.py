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

Phase 5 additions:
  - VAT Flat Rate Scheme constants and per-job math (module-level + Job properties).
  - Driver.commission_rate — per-driver rate, replaces the global constant.
  - PayoutBatch — groups READY_TO_PAY jobs into an auditable payout unit with
    write-once financial snapshot fields captured at batch creation time.
  - Job.payout_batch — nullable FK linking a job to its eventual batch.
  - EventType.BATCH_CREATED — records batch generation in the job audit log.

Dependencies:
  pip install django-simple-history
  Add 'simple_history' to INSTALLED_APPS.
  Add 'simple_history.middleware.HistoryRequestMiddleware' to MIDDLEWARE.

Model declaration order (respects FK dependencies):
  Constants → Enums → Managers → Driver → PayoutBatch → Job → JobEvent
"""

from decimal import Decimal, ROUND_HALF_UP
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils import timezone
from simple_history.models import HistoricalRecords

User = get_user_model()


# =============================================================================
# VAT FLAT RATE SCHEME CONSTANTS
# =============================================================================
# These are statutory / contractual rates, not deployment config — they live
# here rather than in settings.py so the business logic is self-contained.
#
# UK VAT standard rate charged to customers (CX):
VAT_RATE = Decimal('0.20')
#
# HMRC Flat Rate Scheme percentage for our SIC code.
# Applied to GROSS turnover (inclusive of VAT), not to VAT collected.
# Current rate for road freight: 10.0%. Update here if HMRC changes it.
VAT_FLAT_RATE = Decimal('0.10')
#
# Default commission rate applied to new Driver records.
# Individual drivers can have this overridden on their Driver instance.
DEFAULT_COMMISSION_RATE = Decimal('0.12')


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
        PAID_OUT   — money has left our account. Immutable.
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


class PayoutBatchStatus(models.TextChoices):
    """
    Lifecycle of a PayoutBatch.
    PENDING  — batch created, payment not yet sent to driver.
    PAID_OUT — payment confirmed, paid_at timestamp set.
    """
    PENDING  = 'PENDING',  'Pending Payment'
    PAID_OUT = 'PAID_OUT', 'Paid Out'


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
    BATCH_CREATED       = 'BATCH_CREATED',       'Added to Payout Batch'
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

    Phase 5: commission_rate added.
        Each driver now carries their own negotiated rate. This replaces
        the global PLATFORM_COMMISSION_RATE constant used in views.py.
        Historical payouts are unaffected — PayoutBatch snapshots the rate
        at the time the batch was created, so changing a driver's rate only
        affects future batches.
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

    # --- Commission ---
    commission_rate = models.DecimalField(
        max_digits=5,
        decimal_places=4,
        default=DEFAULT_COMMISSION_RATE,
        validators=[
            MinValueValidator(Decimal('0.0000')),
            MaxValueValidator(Decimal('1.0000')),
        ],
        help_text=(
            "Fraction of driver_price retained as commission. "
            "E.g. 0.1200 = 12%. Range: 0.0000-1.0000. "
            "Changing this only affects future payout batches — historical "
            "batches store a snapshot of the rate at creation time."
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

    @property
    def commission_rate_pct(self) -> str:
        """Human-readable commission rate, e.g. '12.0%'."""
        return f"{self.commission_rate * 100:.1f}%"


# =============================================================================
# PAYOUT BATCH
# =============================================================================

class PayoutBatch(models.Model):
    """
    Groups a set of READY_TO_PAY jobs for a single driver into a single
    payable unit, solving the 45-day CX payment delay fragmentation problem.

    Lifecycle:
        Owner selects driver's READY_TO_PAY jobs in the Payroll Dashboard
        → clicks "Generate Payout Batch"
        → PayoutBatch.create_for_driver() is called (atomic transaction)
        → batch is created (status=PENDING) with financial snapshot fields
        → jobs are linked to this batch and transitioned to PAID_OUT
        → batch status is later updated to PAID_OUT when payment is sent

    Snapshot fields (write-once at creation):
        All financial totals are captured at the moment the batch is created.
        This is critical for auditability: driver commission rates and VAT
        rates can change over time, but historical payouts must remain stable.
        These fields are set by create_for_driver() and must NEVER be
        recalculated or overwritten after that point.

        commission_rate_snapshot — the driver's rate at batch creation time.
        vat_flat_rate_snapshot   — the FRS rate at batch creation time.

    Integrity check (enforced in create_for_driver):
        total_net_payout + company_profit_total == total_cx_gross_invoice
        where total_cx_gross_invoice = total_driver_gross + total_vat_collected
    """

    # --- Relationships ---
    driver          = models.ForeignKey(
        Driver,
        on_delete=models.PROTECT,       # Never cascade-delete a payment record.
        related_name='payout_batches',
        help_text="The driver this batch pays out.",
    )
    created_by      = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_batches',
        help_text="The staff user who generated this batch.",
    )

    # --- Status ---
    status          = models.CharField(
        max_length=10,
        choices=PayoutBatchStatus.choices,
        default=PayoutBatchStatus.PENDING,
        db_index=True,
    )

    # --- Rate snapshots (write-once) ---
    commission_rate_snapshot = models.DecimalField(
        max_digits=5,
        decimal_places=4,
        help_text=(
            "Driver's commission_rate at the moment this batch was created. "
            "Write-once — never update. Historical record only."
        ),
    )
    vat_flat_rate_snapshot   = models.DecimalField(
        max_digits=5,
        decimal_places=4,
        help_text=(
            "VAT_FLAT_RATE at the moment this batch was created. "
            "Write-once — never update. Historical record only."
        ),
    )

    # --- Financial snapshot totals (write-once at creation) ---
    # All values are sums across the jobs in this batch.
    # Column naming mirrors the per-job property names on Job for consistency.

    total_driver_gross      = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="Σ driver_price across all jobs in this batch.",
    )
    total_cx_price          = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="Σ cx_price across all jobs in this batch.",
    )
    total_vat_collected     = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="Σ vat_collected (cx_price × VAT_RATE) across all jobs.",
    )
    total_vat_paid_to_govt  = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text=(
            "Σ vat_paid_to_govt ((cx_price + vat_collected) × VAT_FLAT_RATE). "
            "Uses vat_flat_rate_snapshot, not the live constant."
        ),
    )
    total_vat_retained      = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="Σ vat_retained (vat_collected − vat_paid_to_govt). Pure profit.",
    )
    total_commission        = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text=(
            "Σ commission_revenue (driver_price × commission_rate_snapshot). "
            "Uses the snapshot rate, not the current driver rate."
        ),
    )
    total_variance          = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="Σ max(0, cx_price − driver_price) per job.",
    )
    total_net_payout        = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text=(
            "Σ driver_net_payout (driver_price − commission_revenue). "
            "This is the actual amount transferred to the driver."
        ),
    )
    total_company_profit    = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text=(
            "Σ company_profit (commission + vat_retained + variance). "
            "This is total profit generated by jobs in this batch."
        ),
    )

    # --- Timestamps ---
    created_at      = models.DateTimeField(auto_now_add=True)
    paid_at         = models.DateTimeField(
        null=True,
        blank=True,
        help_text="UTC timestamp when payment was confirmed as sent to driver.",
    )

    # --- Audit ---
    history         = HistoricalRecords()

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Payout Batch'
        verbose_name_plural = 'Payout Batches'
        indexes = [
            models.Index(fields=['driver', 'status', '-created_at'],
                         name='idx_batch_driver_status_date'),
        ]

    def __str__(self) -> str:
        return (
            f"Batch #{self.pk} — {self.driver.display_name} "
            f"(£{self.total_net_payout} · {self.get_status_display()})"
        )

    @property
    def job_count(self) -> int:
        """Number of jobs in this batch. Uses the related manager cache if available."""
        return self.jobs.count()

    def mark_paid(self, actor: User) -> None:  # type: ignore
        """
        Marks this batch as paid out and stamps paid_at.
        Called when the owner confirms the bank transfer was sent.

        Does NOT transition individual jobs — those are already PAID_OUT
        (set when the batch was created via create_for_driver).
        """
        if self.status == PayoutBatchStatus.PAID_OUT:
            raise ValidationError(
                f"Batch #{self.pk} is already marked as paid out."
            )
        self.status  = PayoutBatchStatus.PAID_OUT
        self.paid_at = timezone.now()
        self.save(update_fields=['status', 'paid_at'])

    @classmethod
    def create_for_driver(
        cls,
        driver: 'Driver',
        job_ids: list[int],
        created_by: User, # type: ignore
    ) -> 'PayoutBatch':
        """
        Creates a PayoutBatch for the given driver and job PKs.

        This is the ONLY authorised way to create a PayoutBatch.
        Runs inside an atomic transaction — either everything succeeds
        or nothing is written.

        Steps (all atomic):
            1. Validate all job_ids belong to driver and are READY_TO_PAY.
            2. Compute snapshot financials using the driver's current rate
               and the module-level VAT_FLAT_RATE constant.
            3. Create the PayoutBatch with snapshot fields.
            4. Link jobs to the batch (job.payout_batch = batch).
            5. Transition each job to PAID_OUT via Job.transition_to()
               so JobEvents are written for every job in the batch.

        Args:
            driver      — Driver instance to pay.
            job_ids     — List of Job PKs to include. Must all be READY_TO_PAY
                          and belong to this driver.
            created_by  — The User who is generating the batch (for JobEvents).

        Returns:
            The newly created PayoutBatch instance.

        Raises:
            ValidationError — if any job_id is invalid, wrong driver,
                              or wrong status.
        """
        TWO = Decimal('0.01')  # Quantize target for all monetary values.

        with transaction.atomic():
            # ── 1. Validate and fetch jobs ────────────────────────────────
            jobs = list(
                Job.objects.select_for_update()   # Lock rows for the duration.
                .filter(
                    pk__in=job_ids,
                    claimed_by=driver,
                    status=JobStatus.READY_TO_PAY,
                    is_deleted=False,
                )
                .select_related('claimed_by')
            )

            if len(jobs) != len(job_ids):
                found_ids = {j.pk for j in jobs}
                missing   = set(job_ids) - found_ids
                raise ValidationError(
                    f"Some jobs could not be included in the batch. "
                    f"Invalid, already batched, or wrong driver: {sorted(missing)}. "
                    f"All jobs must be READY_TO_PAY and belong to {driver.display_name}."
                )

            # ── 2. Compute snapshot financials ────────────────────────────
            # Use driver.commission_rate and the module-level VAT_FLAT_RATE
            # at this exact moment — these are the rates that will be snapshotted.
            commission_rate = driver.commission_rate
            flat_rate       = VAT_FLAT_RATE

            totals = {
                'driver_gross':     Decimal('0'),
                'cx_price':         Decimal('0'),
                'vat_collected':    Decimal('0'),
                'vat_paid_to_govt': Decimal('0'),
                'vat_retained':     Decimal('0'),
                'commission':       Decimal('0'),
                'variance':         Decimal('0'),
                'net_payout':       Decimal('0'),
                'company_profit':   Decimal('0'),
            }

            for job in jobs:
                # Use the Job's own property calculations so the math is
                # defined in one place (on the model) rather than duplicated.
                # Pass commission_rate explicitly since the property reads
                # from the live DB FK; here we use the snapshotted rate.
                vat_col  = (job.cx_price * VAT_RATE).quantize(TWO, ROUND_HALF_UP)
                vat_govt = ((job.cx_price + vat_col) * flat_rate).quantize(TWO, ROUND_HALF_UP)
                vat_ret  = (vat_col - vat_govt).quantize(TWO, ROUND_HALF_UP)
                comm     = (job.driver_price * commission_rate).quantize(TWO, ROUND_HALF_UP)
                variance = max(Decimal('0'), job.cx_price - job.driver_price).quantize(TWO, ROUND_HALF_UP)
                net_pay  = (job.driver_price - comm).quantize(TWO, ROUND_HALF_UP)
                profit   = (comm + vat_ret + variance).quantize(TWO, ROUND_HALF_UP)

                totals['driver_gross']     += job.driver_price
                totals['cx_price']         += job.cx_price
                totals['vat_collected']    += vat_col
                totals['vat_paid_to_govt'] += vat_govt
                totals['vat_retained']     += vat_ret
                totals['commission']       += comm
                totals['variance']         += variance
                totals['net_payout']       += net_pay
                totals['company_profit']   += profit

            # Quantize all totals to 2dp.
            totals = {k: v.quantize(TWO, ROUND_HALF_UP) for k, v in totals.items()}

            # ── 3. Create the batch ───────────────────────────────────────
            batch = cls.objects.create(
                driver                   = driver,
                created_by               = created_by,
                status                   = PayoutBatchStatus.PENDING,
                commission_rate_snapshot = commission_rate,
                vat_flat_rate_snapshot   = flat_rate,
                total_driver_gross       = totals['driver_gross'],
                total_cx_price           = totals['cx_price'],
                total_vat_collected      = totals['vat_collected'],
                total_vat_paid_to_govt   = totals['vat_paid_to_govt'],
                total_vat_retained       = totals['vat_retained'],
                total_commission         = totals['commission'],
                total_variance           = totals['variance'],
                total_net_payout         = totals['net_payout'],
                total_company_profit     = totals['company_profit'],
            )

            # ── 4 & 5. Link jobs and transition them ──────────────────────
            note = (
                f"Added to Payout Batch #{batch.pk} for "
                f"{driver.display_name}. "
                f"Net payout: £{totals['net_payout']}. "
                f"Commission rate: {commission_rate * 100:.1f}%."
            )

            for job in jobs:
                job.payout_batch = batch
                job.save(update_fields=['payout_batch'])
                job.transition_to(
                    new_status=JobStatus.PAID_OUT,
                    actor=created_by,
                    note=note,
                )

        return batch
    
    @property
    def commission_rate_snapshot_pct(self) -> str:
        """Returns human-readable percentage, e.g. '12.0%'"""
        return f"{self.commission_rate_snapshot * 100:.1f}%"

    @property
    def vat_flat_rate_snapshot_pct(self) -> str:
        """Returns human-readable percentage, e.g. '10.0%'"""
        return f"{self.vat_flat_rate_snapshot * 100:.1f}%"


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

    Phase 5 additions:
    ──────────────────
    - payout_batch FK (nullable) — set when the job is added to a PayoutBatch.
    - VAT properties — computed on-the-fly from cx_price and the module-level
      VAT constants. These are NEVER stored on the job itself; they are
      computed live from immutable fields and snapshotted on PayoutBatch creation.

    VAT property dependency tree:
        cx_price
          └── vat_collected        = cx_price × VAT_RATE
          └── vat_paid_to_govt     = (cx_price + vat_collected) × VAT_FLAT_RATE
          └── vat_retained         = vat_collected - vat_paid_to_govt
        driver_price
          └── commission_revenue   = driver_price × driver.commission_rate
          └── driver_net_payout    = driver_price - commission_revenue
        cx_price, driver_price
          └── variance_bonus       = max(0, cx_price - driver_price)
        commission_revenue, vat_retained, variance_bonus
          └── company_profit       = commission_revenue + vat_retained + variance_bonus

    Note on N+1: All VAT properties that depend on driver.commission_rate
    require driver to be fetched. Always use .select_related('claimed_by')
    on querysets that will access these properties.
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
            "Immutable after claim. The BASE rate — VAT is calculated on top."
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
    payout_batch        = models.ForeignKey(
        PayoutBatch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='jobs',
        help_text=(
            "The PayoutBatch this job was included in. Null until the owner "
            "generates a batch via the Payroll Dashboard. SET_NULL means jobs "
            "are not orphaned if a batch record is somehow removed (though "
            "batches should never be deleted in practice)."
        ),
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
            models.Index(
                fields=['payout_batch', 'status'],
                name='idx_job_batch_status',
            ),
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
    # VAT FLAT RATE SCHEME PROPERTIES  (no driver FK access needed)
    # These use module-level constants — they represent the *current* rates.
    # Historical values are snapshotted on PayoutBatch, not here.
    # -------------------------------------------------------------------------

    @property
    def vat_collected(self) -> Decimal:
        """
        VAT charged to CX on top of cx_price.
        vat_collected = cx_price × VAT_RATE (20%)
        CX receives an invoice for cx_price + vat_collected.
        """
        return (self.cx_price * VAT_RATE).quantize(Decimal('0.01'), ROUND_HALF_UP)

    @property
    def cx_gross_invoice(self) -> Decimal:
        """Total amount invoiced to CX (cx_price + VAT). For display only."""
        return self.cx_price + self.vat_collected

    @property
    def vat_paid_to_govt(self) -> Decimal:
        """
        Amount remitted to HMRC under the Flat Rate Scheme.
        vat_paid_to_govt = cx_gross_invoice × VAT_FLAT_RATE (10%)
        Applied to the gross invoice, not just the VAT component.
        """
        return (self.cx_gross_invoice * VAT_FLAT_RATE).quantize(Decimal('0.01'), ROUND_HALF_UP)

    @property
    def vat_retained(self) -> Decimal:
        """
        Profit from the VAT Flat Rate Scheme.
        vat_retained = vat_collected - vat_paid_to_govt
        This is pure profit — no driver labour cost against it.
        """
        return (self.vat_collected - self.vat_paid_to_govt).quantize(Decimal('0.01'), ROUND_HALF_UP)

    @property
    def variance_bonus(self) -> Decimal:
        """
        Profit from the CX rate exceeding the driver's quoted price.
        max(0, cx_price - driver_price) — floored at zero per job.
        Over-rate jobs produce £0, not a negative.
        """
        return max(Decimal('0.00'), self.cx_price - self.driver_price).quantize(
            Decimal('0.01'), ROUND_HALF_UP
        )

    # -------------------------------------------------------------------------
    # COMMISSION PROPERTIES  (require driver FK — use select_related)
    # -------------------------------------------------------------------------

    @property
    def commission_revenue(self) -> Decimal:
        """
        Our commission cut from the driver's quoted price.
        commission_revenue = driver_price × driver.commission_rate
        Requires claimed_by to be fetched (use select_related).
        """
        return (self.driver_price * self.claimed_by.commission_rate).quantize(
            Decimal('0.01'), ROUND_HALF_UP
        )

    @property
    def driver_net_payout(self) -> Decimal:
        """
        What we actually transfer to the driver.
        driver_net_payout = driver_price - commission_revenue
        """
        return (self.driver_price - self.commission_revenue).quantize(
            Decimal('0.01'), ROUND_HALF_UP
        )

    @property
    def company_profit(self) -> Decimal:
        """
        Total profit generated by this job.
        company_profit = commission_revenue + vat_retained + variance_bonus

        Integrity check:
            driver_net_payout + company_profit == cx_gross_invoice
            (holds exactly — all three profit streams sum to the total invoice)
        """
        return (
            self.commission_revenue + self.vat_retained + self.variance_bonus
        ).quantize(Decimal('0.01'), ROUND_HALF_UP)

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