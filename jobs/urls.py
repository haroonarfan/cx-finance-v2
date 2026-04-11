"""
urls.py — jobs app
"""
from django.urls import path
from . import views

app_name = 'jobs'

urlpatterns = [
    # ── Driver ──────────────────────────────────────────────────────────────
    path('dashboard/',                    views.driver_dashboard,       name='driver_dashboard'),
    path('claim/',                        views.claim_job,              name='claim_job'),

    # ── Manager — Ops Queue ─────────────────────────────────────────────────
    path('ops/queue/',                    views.manager_queue,          name='manager_queue'),
    path('ops/approve/<int:job_id>/',     views.approve_job,            name='approve_job'),
    path('ops/reject/<int:job_id>/',      views.reject_job,             name='reject_job'),

    # ── Manager — Price Correction ───────────────────────────────────────────
    # GET  — swaps the card's lower section to show the inline edit form
    path('ops/correct/<int:job_id>/form/',   views.correction_form,    name='correction_form'),
    # GET  — cancels the edit, restores the default financial strip + action footer
    path('ops/correct/<int:job_id>/cancel/', views.correction_cancel,  name='correction_cancel'),
    # POST — validates new_driver_price, updates the job, approves; returns empty 200
    path('ops/correct/<int:job_id>/',        views.correct_and_approve_job, name='correct_and_approve_job'),
]