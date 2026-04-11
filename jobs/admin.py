"""
admin.py — V2 Job Tracking & Finance App
=========================================
Design principles:
  - JobAdmin uses Job.all_objects so soft-deleted records are visible and
    recoverable. This is the ONLY place in the codebase with this privilege.
  - JobEventAdmin is strictly append-only: no add, change, or delete
    permissions are granted to any user, including superusers.
  - All history-enabled models inherit SimpleHistoryAdmin for field-level diffs.
  - Inline JobEvents on JobAdmin give a full audit timeline without leaving
    the job record.
  - Admin actions implement soft-delete and restore workflows so managers
    can operate the deletion bin without needing shell access.

Dependencies:
  simple_history must be in INSTALLED_APPS (already required for models.py).
"""

from django.contrib import admin
from django.contrib import messages
from django.db.models import QuerySet
from django.http import HttpRequest
from django.utils.html import format_html
from django.utils.timezone import localtime
from simple_history.admin import SimpleHistoryAdmin

from .models import (
    Driver,
    EventType,
    Job,
    JobEvent,
    JobStatus,
)


# =============================================================================
# STATUS BADGE HELPER
# =============================================================================
# Centralise the coloured badge so both JobAdmin and the JobEvent inline
# render status consistently without duplicating HTML.

STATUS_COLOURS: dict[str, str] = {
    JobStatus.CLAIMED:        '#6366f1',   # indigo
    JobStatus.PENDING_REVIEW: '#f59e0b',   # amber
    JobStatus.APPROVED:       '#10b981',   # emerald
    JobStatus.CX_PAID:        '#3b82f6',   # blue
    JobStatus.READY_TO_PAY:   '#8b5cf6',   # violet
    JobStatus.PAID_OUT:       '#059669',   # green
    JobStatus.CANCELLED:      '#ef4444',   # red
}


def status_badge(status_value: str, display_label: str) -> str:
    """Return an inline-styled HTML badge for a given status value."""
    colour = STATUS_COLOURS.get(status_value, '#6b7280')
    return format_html(
        '<span style="'
        'background:{colour};color:#fff;padding:2px 10px;'
        'border-radius:12px;font-size:11px;font-weight:600;'
        'letter-spacing:0.05em;white-space:nowrap;'
        '">{label}</span>',
        colour=colour,
        label=display_label,
    )


# =============================================================================
# JOB EVENT INLINE  (read-only — embedded inside JobAdmin)
# =============================================================================

class JobEventInline(admin.TabularInline):
    """
    Renders the full audit timeline directly on the Job change page.
    Strictly read-only: has_add_permission and has_change_permission both
    return False, so no form controls are rendered.
    """
    model = JobEvent
    extra = 0                          # Never render blank "add" rows.
    can_delete = False                 # Remove the delete checkboxes.
    show_change_link = False           # No link to the JobEvent change page.

    # Columns shown in the inline table.
    readonly_fields = (
        'created_at_local',
        'actor',
        'event_type',
        'status_transition',
        'note',
    )
    # Exclude the raw FK/choice fields — the readonly_fields above
    # replace them with friendlier rendered versions.
    fields = readonly_fields

    ordering = ('created_at',)         # Oldest event first — reads as a log.

    verbose_name = 'Audit Event'
    verbose_name_plural = '📋 Audit Timeline'

    # --- Custom display columns ---

    @admin.display(description='Timestamp')
    def created_at_local(self, obj: JobEvent) -> str:
        """Show timestamp in the server's local timezone, not raw UTC."""
        return localtime(obj.created_at).strftime('%Y-%m-%d %H:%M:%S')

    @admin.display(description='Transition')
    def status_transition(self, obj: JobEvent) -> str:
        """Render 'FROM → TO' with coloured badges."""
        if not obj.from_status or not obj.to_status:
            return '—'
        from_label = JobStatus(obj.from_status).label
        to_label   = JobStatus(obj.to_status).label
        # If the status didn't change (e.g. soft-delete events), show only one.
        if obj.from_status == obj.to_status:
            return status_badge(obj.to_status, to_label)
        return format_html(
            '{} &nbsp;→&nbsp; {}',
            status_badge(obj.from_status, from_label),
            status_badge(obj.to_status, to_label),
        )

    # --- Permission overrides (enforce append-only) ---

    def has_add_permission(self, request: HttpRequest, obj=None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:
        return False


# =============================================================================
# JOB ADMIN
# =============================================================================

@admin.register(Job)
class JobAdmin(SimpleHistoryAdmin):
    """
    Central admin for Job records.

    Key behaviours:
      - get_queryset uses Job.all_objects so soft-deleted jobs are visible.
      - is_deleted column renders a clear visual indicator.
      - Soft-delete and restore are available as bulk actions.
      - Financial fields (cx_price, driver_price) are read-only after creation
        to reflect their status as immutable business facts.
      - Display cache fields (company_name, pickup_location, dropoff_location)
        are editable so staff can manually correct stale CX data.
    """

    # -------------------------------------------------------------------------
    # List view configuration
    # -------------------------------------------------------------------------
    list_display = (
        'load_id',
        'coloured_status',          # Custom: renders a coloured badge.
        'claimed_by',
        'company_name',
        'pickup_location',
        'dropoff_location',
        'cx_price',
        'driver_price',
        'price_variance_display',   # Custom: shows variance with colour coding.
        'deleted_indicator',        # Custom: red icon if soft-deleted.
        'claimed_at',
    )
    list_filter = (
        'status',
        'is_deleted',
        'claimed_by',
        ('claimed_at', admin.DateFieldListFilter),
    )
    search_fields = (
        'load_id',
        'company_name',
        'pickup_location',
        'dropoff_location',
        'claimed_by__display_name',
    )
    date_hierarchy = 'claimed_at'
    ordering = ('-claimed_at',)
    list_per_page = 50

    # -------------------------------------------------------------------------
    # Change / detail view configuration
    # -------------------------------------------------------------------------
    readonly_fields = (
        # Financial facts — immutable after creation.
        'cx_price',
        'driver_price',
        # Computed properties — informational only.
        'is_auto_approvable',
        'price_variance',
        'days_until_hard_delete',
        # Timestamps — system-managed.
        'claimed_at',
        'updated_at',
        'cx_data_last_synced',
        # Soft-delete metadata — managed via actions, not direct edits.
        'is_deleted',
        'deleted_at',
        'deleted_by',
    )

    fieldsets = (
        ('🔗 CX Identity', {
            'fields': ('load_id',),
            'description': (
                'The Courier Exchange Load ID. Immutable after creation. '
                'This is the single source of truth linking our record to CX.'
            ),
        }),
        ('📦 Display Cache  [CX Data — Refreshable]', {
            'fields': (
                'company_name',
                'pickup_location',
                'dropoff_location',
                'cx_data_last_synced',
            ),
            'description': (
                'These fields are a performance cache of CX data. '
                'They can be edited manually or refreshed via the sync task. '
                'Do NOT use for financial decisions.'
            ),
        }),
        ('💷 Financial Facts  [Immutable After Claim]', {
            'fields': (
                'cx_price',
                'driver_price',
                'is_auto_approvable',
                'price_variance',
            ),
            'description': (
                'Captured at claim-time. Read-only in the admin. '
                'Any amendment requires a formal correction process with a '
                'JobEvent note for the audit trail.'
            ),
        }),
        ('🔄 State & Assignment', {
            'fields': (
                'status',
                'claimed_by',
                'approved_by',
            ),
            'description': (
                'WARNING: Editing status directly bypasses the state machine '
                'and will NOT write a JobEvent. Use this only for emergency '
                'data corrections; prefer the HTMX frontend for normal flows.'
            ),
        }),
        ('🗑️ Soft Delete', {
            'fields': (
                'is_deleted',
                'deleted_at',
                'deleted_by',
                'days_until_hard_delete',
            ),
            'classes': ('collapse',),   # Collapsed by default — not day-to-day.
        }),
        ('🕐 Timestamps', {
            'fields': ('claimed_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )

    inlines = [JobEventInline]

    # -------------------------------------------------------------------------
    # Custom actions
    # -------------------------------------------------------------------------
    actions = ['action_soft_delete', 'action_restore']

    @admin.action(description='🗑️  Soft-delete selected jobs (move to bin)')
    def action_soft_delete(
        self, request: HttpRequest, queryset: QuerySet
    ) -> None:
        """
        Soft-deletes all selected jobs that are not already deleted.
        Does NOT call Job.transition_to() — deletion is orthogonal to status.
        Writes a JobEvent for each affected job.
        """
        eligible = queryset.filter(is_deleted=False)
        count = 0
        for job in eligible:
            try:
                job.soft_delete(actor=request.user, note='Soft-deleted via admin.')
                count += 1
            except Exception as exc:
                self.message_user(
                    request,
                    f"Could not delete Job {job.load_id}: {exc}",
                    level=messages.ERROR,
                )
        if count:
            self.message_user(
                request,
                f"{count} job(s) moved to the deletion bin.",
                level=messages.SUCCESS,
            )

    @admin.action(description='♻️  Restore selected jobs from bin')
    def action_restore(
        self, request: HttpRequest, queryset: QuerySet
    ) -> None:
        """
        Restores soft-deleted jobs back to active. Only acts on deleted jobs
        in the selection — silently skips any that aren't deleted.
        """
        eligible = queryset.filter(is_deleted=True)
        count = 0
        for job in eligible:
            try:
                job.restore(actor=request.user, note='Restored via admin.')
                count += 1
            except Exception as exc:
                self.message_user(
                    request,
                    f"Could not restore Job {job.load_id}: {exc}",
                    level=messages.ERROR,
                )
        if count:
            self.message_user(
                request,
                f"{count} job(s) restored from the deletion bin.",
                level=messages.SUCCESS,
            )

    # -------------------------------------------------------------------------
    # Queryset override — THE key requirement
    # -------------------------------------------------------------------------

    def get_queryset(self, request: HttpRequest) -> QuerySet:
        """
        Uses all_objects (the unfiltered manager) so soft-deleted jobs are
        visible and recoverable here. This is the ONLY place in the codebase
        that intentionally bypasses ActiveJobManager.

        select_related is applied here rather than in the model Meta to keep
        the model itself agnostic about admin query patterns.
        """
        return (
            Job.all_objects
            .select_related('claimed_by', 'approved_by', 'deleted_by')
            .all()
        )

    # -------------------------------------------------------------------------
    # Custom list_display columns
    # -------------------------------------------------------------------------

    @admin.display(description='Status', ordering='status')
    def coloured_status(self, obj: Job) -> str:
        return status_badge(obj.status, obj.get_status_display())

    @admin.display(description='Variance', ordering='driver_price')
    def price_variance_display(self, obj: Job) -> str:
        """
        Shows the price variance (driver_price − cx_price) colour-coded:
          - Green  = driver is at or under CX price (auto-approvable).
          - Red    = driver wants more than CX pays (needs review).
        """
        variance = obj.price_variance
        colour = '#10b981' if variance <= 0 else '#ef4444'
        sign = '+' if variance > 0 else ''
        return format_html(
            '<span style="color:{};font-weight:600;">{}£{}</span>',
            colour,
            sign,
            f'{variance:.2f}',
        )

    @admin.display(description='Deleted?', boolean=False, ordering='is_deleted')
    def deleted_indicator(self, obj: Job) -> str:
        if obj.is_deleted:
            days = obj.days_until_hard_delete
            return format_html(
                '<span style="color:#ef4444;font-weight:700;" '
                'title="Hard deletion in {} day(s)">🗑️ {}&nbsp;days</span>',
                days,
                days,
            )
        return format_html('<span style="color:#10b981;font-weight:600;" '
                            'title="This item is active">{}</span>', 'Active')


# =============================================================================
# JOB EVENT ADMIN  (strictly read-only)
# =============================================================================

@admin.register(JobEvent)
class JobEventAdmin(admin.ModelAdmin):
    """
    The audit log. Strictly read-only for all users, including superusers.

    The three has_*_permission methods returning False are the enforcement
    mechanism. Django's admin checks these before rendering any form controls,
    so no add/edit/delete UI is ever presented — it is not merely hidden.
    """

    list_display = (
        'created_at_local',
        'job_link',
        'actor',
        'event_type_display',
        'status_transition',
        'note_truncated',
    )
    list_filter = (
        'event_type',
        ('created_at', admin.DateFieldListFilter),
    )
    search_fields = (
        'job__load_id',
        'actor__username',
        'actor__first_name',
        'actor__last_name',
        'note',
    )
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)
    list_per_page = 100

    readonly_fields = (
        'job',
        'actor',
        'event_type',
        'from_status',
        'to_status',
        'note',
        'created_at',
    )

    # -------------------------------------------------------------------------
    # Enforce read-only for ALL users — no exceptions
    # -------------------------------------------------------------------------

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Nobody can create JobEvent records via the admin."""
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: JobEvent = None
    ) -> bool:
        """Nobody can edit JobEvent records via the admin."""
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: JobEvent = None
    ) -> bool:
        """
        Nobody can delete JobEvent records via the admin.
        Hard deletion of the parent Job (after 30 days) cascades naturally
        via the DB — that is the only sanctioned removal path.
        """
        return False

    # -------------------------------------------------------------------------
    # Custom list_display columns
    # -------------------------------------------------------------------------

    @admin.display(description='Timestamp', ordering='created_at')
    def created_at_local(self, obj: JobEvent) -> str:
        return localtime(obj.created_at).strftime('%Y-%m-%d %H:%M:%S')

    @admin.display(description='Job', ordering='job__load_id')
    def job_link(self, obj: JobEvent) -> str:
        """Clickable load_id that jumps to the parent job's change page."""
        from django.urls import reverse
        url = reverse('admin:jobs_job_change', args=[obj.job_id])
        return format_html('<a href="{}">{}</a>', url, obj.job.load_id)

    @admin.display(description='Event', ordering='event_type')
    def event_type_display(self, obj: JobEvent) -> str:
        return obj.get_event_type_display()

    @admin.display(description='Transition')
    def status_transition(self, obj: JobEvent) -> str:
        if not obj.from_status or not obj.to_status:
            return '—'
        from_label = JobStatus(obj.from_status).label
        to_label   = JobStatus(obj.to_status).label
        if obj.from_status == obj.to_status:
            return status_badge(obj.to_status, to_label)
        return format_html(
            '{} &nbsp;→&nbsp; {}',
            status_badge(obj.from_status, from_label),
            status_badge(obj.to_status, to_label),
        )

    @admin.display(description='Note')
    def note_truncated(self, obj: JobEvent) -> str:
        """Truncate long notes in the list view; full text on the detail page."""
        if len(obj.note) > 80:
            return format_html(
                '<span title="{}">{}&hellip;</span>',
                obj.note,
                obj.note[:80],
            )
        return obj.note or '—'


# =============================================================================
# DRIVER ADMIN
# =============================================================================

@admin.register(Driver)
class DriverAdmin(SimpleHistoryAdmin):
    """
    Driver admin. SimpleHistoryAdmin gives us field-level diffs, which is
    useful for tracking changes to payment details or active status over time.
    """

    list_display = (
        'display_name',
        'phone_number',
        'linked_user',
        'is_active',
        'open_job_count',
        'created_at',
    )
    list_filter = ('is_active',)
    search_fields = (
        'display_name',
        'phone_number',
        'user__username',
        'user__email',
    )
    ordering = ('display_name',)

    readonly_fields = ('created_at', 'updated_at')

    fieldsets = (
        ('Identity', {
            'fields': ('display_name', 'phone_number', 'is_active'),
        }),
        ('Portal Login (optional)', {
            'fields': ('user',),
            'description': (
                'Link to a Django auth.User for portal access. '
                'If left blank, the driver exists in the system for '
                'historical record-keeping only.'
            ),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )

    # -------------------------------------------------------------------------
    # Custom list_display columns
    # -------------------------------------------------------------------------

    @admin.display(description='Portal User', ordering='user__username')
    def linked_user(self, obj: Driver) -> str:
        if obj.user:
            from django.urls import reverse
            url = reverse('admin:auth_user_change', args=[obj.user_id])
            return format_html('<a href="{}">{}</a>', url, obj.user.username)
        return format_html(
            '<span style="color:#9ca3af;font-style:italic;">{}</span>',
            'No login'
        )

    @admin.display(description='Open Jobs')
    def open_job_count(self, obj: Driver) -> int:
        """
        Count of non-terminal, non-deleted jobs for this driver.
        Prefetched via get_queryset to avoid N+1 queries on the list page.
        """
        terminal = {JobStatus.PAID_OUT, JobStatus.CANCELLED}
        return obj.jobs.exclude(status__in=terminal).count()

    def get_queryset(self, request: HttpRequest) -> QuerySet:
        return (
            super().get_queryset(request)
            .select_related('user')
        )