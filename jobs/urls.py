"""
urls.py — jobs app
==================
Auth routes sit inside the app namespace (jobs:login, jobs:logout) rather
than Django's default auth URLs. This keeps routing self-contained and lets
us override the template and redirect logic without touching settings.py
beyond LOGIN_URL = '/login/' and LOGOUT_REDIRECT_URL = '/login/'.
"""
from django.urls import path
from . import views

app_name = 'jobs'

urlpatterns = [
    # ── Authentication ────────────────────────────────────────────────────────
    path('login/',     views.login_view,   name='login'),
    path('logout/',    views.logout_view,  name='logout'),

    # ── Driver ──────────────────────────────────────────────────────────────
    path('dashboard/',                    views.driver_dashboard,          name='driver_dashboard'),
    path('claim/',                        views.claim_job,                 name='claim_job'),

    # ── Manager — Ops Queue ─────────────────────────────────────────────────
    path('ops/queue/',                    views.manager_queue,             name='manager_queue'),
    path('ops/approve/<int:job_id>/',     views.approve_job,               name='approve_job'),
    path('ops/delete/<int:job_id>/',      views.delete_job,                name='delete_job'),

    # ── Manager — Price Correction ───────────────────────────────────────────
    # GET  — swaps the card's lower section to show the inline edit form
    path('ops/correct/<int:job_id>/form/',    views.correction_form,         name='correction_form'),
    # GET  — cancels the edit, restores the default financial strip + action footer
    path('ops/correct/<int:job_id>/cancel/',  views.correction_cancel,       name='correction_cancel'),
    # POST — validates new_driver_price, updates the job, approves; returns empty 200
    path('ops/correct/<int:job_id>/',         views.correct_and_approve_job, name='correct_and_approve_job'),

    # ── Payroll Dashboard ─────────────────────────────────────────────────────
    # Full page — renders pending tab by default.
    path('payroll/',                          views.payroll_dashboard,       name='payroll_dashboard'),
    # Tab partials — fetched by HTMX when switching tabs.
    path('payroll/pending/',                  views.payroll_pending,         name='payroll_pending'),
    path('payroll/history/',                  views.payroll_history,         name='payroll_history'),
    # Actions
    path('payroll/generate/',                 views.generate_payout_batch,   name='generate_payout_batch'),
    path('payroll/batch/<int:batch_id>/',     views.batch_detail_panel,      name='batch_detail_panel'),
    # Mark a batch as paid out
    path('payroll/batch/<int:batch_id>/pay/', views.mark_batch_paid,         name='mark_batch_paid'),

    # ── Finance Dashboard ────────────────────────────────────────────────────
    # GET  — full dashboard; accepts optional ?driver=<pk> query param
    path('finance/',                      views.finance_dashboard,          name='finance_dashboard'),

    # GET  — re-renders a single section partial, driven by HX-Trigger events.
    #        section_id must be one of: 'approved' | 'cx-paid' | 'ready'
    path('finance/section/<str:section_id>/',
                                          views.finance_section_refresh,    name='finance_section_refresh'),

    # POST — bulk status transitions; each returns the re-rendered source section
    #        partial + optionally HX-Trigger to refresh the downstream section.
    path('finance/cx-paid/',              views.bulk_mark_cx_paid,          name='bulk_mark_cx_paid'),
    path('finance/ready-to-pay/',         views.bulk_mark_ready_to_pay,     name='bulk_mark_ready_to_pay'),
    path('finance/paid-out/',             views.bulk_mark_paid_out,         name='bulk_mark_paid_out'),

    # ── Finance — Job Management Modal ───────────────────────────────────────
    # GET  — returns the modal partial, swapped into #modal-container
    path('finance/job/<int:job_id>/modal/',  views.job_management_modal,    name='job_management_modal'),
    # POST — manager override: steps the job one status backwards
    #        returns HX-Refresh: true (full page reload, safest response)
    path('finance/job/<int:job_id>/revert/', views.revert_job_status,       name='revert_job_status'),
    # POST — soft-deletes the job; returns HX-Refresh: true
    path('finance/job/<int:job_id>/delete/', views.finance_soft_delete,     name='finance_soft_delete'),
]