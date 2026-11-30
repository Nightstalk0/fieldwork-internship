import csv
import hashlib
import logging
import mimetypes
import traceback
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path
from urllib.parse import urlencode

import numpy as np
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.signing import BadSignature, SignatureExpired, dumps, loads
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, DurationField, Exists, ExpressionWrapper, F, OuterRef, Q, Sum, Value
from django.db.models.functions import Concat
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.core.paginator import Paginator
from django.views.decorators.http import require_http_methods, require_POST
from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from docx.text.paragraph import Paragraph
from lxml.etree import XMLSyntaxError
from zipfile import BadZipFile, LargeZipFile, ZipFile

from accounts.models import User

from .forms import ApplicationSubmissionForm, CompanyApplicationDecisionForm, CompanyProfileForm, DailyReportForm, DailyReportReviewForm, InternProfileForm, InternWorksiteRequestForm, PlacementAdminReviewForm, PostingForm, ScorecardForm, ScorecardSelectionForm, WorksiteLocationForm
from .models import AcademicPeriod, Application, AttendanceFaceCapture, AttendanceLog, AuditLog, CompanyProfile, DailyReport, FACE_CONSENT_VERSION, FaceEnrollment, FaceEnrollmentSubmission, FaceReenrollmentRequest, INSTITUTION_NAME, InternProfile, OJT_RENDERED_HOURS_CAP, Posting, RiskAssessment, Scorecard, WorksiteLocation, pending_attendance_approval_count
from .utils import attendance_pdf, audit, certificate_pdf, haversine_distance_km, haversine_distance_meters
from ml_engine.face_capture import FaceCaptureError, decode_camera_image, encode_camera_image
from ml_engine.face_recognition import (
    COSINE_MATCH_THRESHOLD,
    COSINE_NEAR_MATCH_MARGIN,
    FaceImageError,
    FaceModelError,
    compare_face_embedding,
    cosine_similarity,
    create_face_embedding,
    decrypt_face_capture,
    decrypt_embedding,
    encrypt_face_capture,
    encrypt_embedding,
    inspect_face_candidates,
)

OJT_TARGET_HOURS = 120
LOGGER = logging.getLogger(__name__)


def _log_company_view_failure(view_name, exc):
    """Log code locations and exception class without request or record data."""
    frames = traceback.extract_tb(exc.__traceback__)[-8:]
    locations = ",".join(
        f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
        for frame in frames
    )
    LOGGER.error(
        "Company page request failed: view=%s exception_type=%s frames=%s",
        view_name,
        type(exc).__name__,
        locations,
    )


def log_company_view_failures(view_name):
    """Add privacy-safe diagnostics while allowing Django to return its 500."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            try:
                return view(*args, **kwargs)
            except Http404:
                raise
            except Exception as exc:
                _log_company_view_failure(view_name, exc)
                raise
        return wrapped
    return decorator


def _approved_hours_by_intern(intern_ids):
    duration = ExpressionWrapper(F("clock_out") - F("clock_in"), output_field=DurationField())
    daily_totals = AttendanceLog.objects.filter(
        intern_id__in=intern_ids,
    ).approved().values(
        "intern_id",
        "work_date",
    ).annotate(
        total_duration=Sum(duration),
    ).order_by("intern_id", "work_date")
    result = {}
    for row in daily_totals:
        total_duration = row["total_duration"]
        daily_hours = round(total_duration.total_seconds() / 3600, 2) if total_duration else 0
        intern_id = row["intern_id"]
        consumed_hours = min(
            daily_hours,
            max(OJT_RENDERED_HOURS_CAP - result.get(intern_id, 0), 0),
        )
        result[intern_id] = round(result.get(intern_id, 0) + consumed_hours, 2)
    return result


def _dtr_breakdown_context(intern, selected_period_id="all"):
    periods = list(AcademicPeriod.objects.all())
    selected_period = None
    if selected_period_id not in {"", "all", None}:
        selected_period = get_object_or_404(AcademicPeriod, pk=selected_period_id)

    all_logs = list(intern.attendance_logs.order_by("work_date", "pk"))
    approved_hours_by_day = {
        row["work_date"]: round(row["total_duration"].total_seconds() / 3600, 2)
        for row in AttendanceLog.objects.filter(intern=intern).approved_hours_by_day()
    }
    remaining_hours = float(OJT_RENDERED_HOURS_CAP)
    period_hours = {period.pk: 0.0 for period in periods}
    week_for_log = {}
    monday_dates = []

    for period in periods:
        period.display_label = f"{period.academic_year} · {period.get_period_display()}"

    for log in all_logs:
        approved_hours = approved_hours_by_day.get(log.work_date, 0)
        rendered_hours = min(approved_hours, remaining_hours)
        rendered_hours = round(max(rendered_hours, 0), 2)
        remaining_hours = round(max(remaining_hours - rendered_hours, 0), 2)
        log.rendered_hours = rendered_hours

        log.academic_period = next(
            (
                period
                for period in periods
                if period.starts_on <= log.work_date <= period.ends_on
            ),
            None,
        )
        if log.academic_period:
            period_hours[log.academic_period.pk] += rendered_hours

        week_start = log.work_date - timedelta(days=log.work_date.weekday())
        week_for_log[log.pk] = week_start
        monday_dates.append(week_start)
        log.week_day_number = log.work_date.weekday() + 1

    period_totals = [
        {
            "period": period,
            "hours": round(period_hours[period.pk], 2),
        }
        for period in periods
    ]
    overall_hours = round(OJT_RENDERED_HOURS_CAP - remaining_hours, 2)
    unassigned_period_hours = round(
        max(overall_hours - sum(period_hours.values()), 0),
        2,
    )
    if selected_period:
        display_logs = [
            log
            for log in all_logs
            if selected_period.starts_on <= log.work_date <= selected_period.ends_on
        ]
    else:
        display_logs = all_logs

    first_week = min(monday_dates) if monday_dates else None
    week_map = {}
    for log in display_logs:
        week_start = week_for_log[log.pk]
        week_map.setdefault(week_start, []).append(log)

    weekly_groups = []
    for week_start in sorted(week_map, reverse=True):
        week_logs = week_map[week_start]
        week_number = ((week_start - first_week).days // 7 + 1) if first_week else 1
        weekly_groups.append({
            "number": week_number,
            "start": week_start,
            "end": week_start + timedelta(days=6),
            "logs": list(reversed(week_logs)),
            "hours": round(sum(log.rendered_hours for log in week_logs), 2),
        })

    return {
        "weekly_groups": weekly_groups,
        "academic_periods": periods,
        "selected_academic_period": selected_period,
        "period_totals": period_totals,
        "unassigned_period_hours": unassigned_period_hours,
        "approved_rendered_hours": overall_hours,
        "completion_percent": round(overall_hours * 100 / OJT_RENDERED_HOURS_CAP, 1),
        "rendered_hours_cap": OJT_RENDERED_HOURS_CAP,
    }


def role_required(*roles):
    def decorate(view):
        @wraps(view)
        @login_required
        def wrapped(request, *args, **kwargs):
            is_company_admin_route = (
                User.Role.COORDINATOR in roles
                and User.Role.COMPANY not in roles
                and request.user.role == User.Role.COMPANY
            )
            if is_company_admin_route or not (
                request.user.is_staff
                or request.user.is_superuser
                or request.user.role in roles
            ):
                return render(request, "errors/403.html", status=403)
            if (
                User.Role.COMPANY in roles
                and request.user.role == User.Role.COMPANY
                and view.__name__ not in {"company_dashboard", "company_profile"}
                and not CompanyProfile.objects.filter(user=request.user, verified=True).exists()
            ):
                return render(request, "errors/company_pending_approval.html", status=403)
            return view(request, *args, **kwargs)

        return wrapped

    return decorate


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(request, *args, **kwargs):
        if request.user.role == User.Role.COMPANY or not request.user.is_admin:
            return render(request, "errors/403.html", status=403)
        return view(request, *args, **kwargs)

    return wrapped


def intern_api_required():
    def decorate(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.method != "POST":
                response = JsonResponse(
                    {"error": "This face-capture endpoint requires a POST request.", "code": "method_not_allowed"},
                    status=405,
                )
                response["Allow"] = "POST"
                return response
            if not request.user.is_authenticated:
                return JsonResponse({"error": "Your session expired. Sign in again and retry."}, status=401)
            if request.user.is_admin or request.user.role != User.Role.INTERN:
                return JsonResponse({"error": "Only interns can use face capture."}, status=403)

            if not InternProfile.objects.filter(user=request.user).exists():
                return JsonResponse({"error": "Complete your intern profile before face capture."}, status=404)
            return view(request, *args, **kwargs)

        return wrapped

    return decorate


def dashboard(request):
    if not request.user.is_authenticated:
        return redirect("accounts:login")
    if request.user.role == User.Role.COMPANY:
        return redirect("portal:company_dashboard")
    if request.user.is_admin:
        return redirect("portal:coordinator_dashboard")
    return redirect("portal:intern_dashboard")


@role_required(User.Role.INTERN)
def intern_dashboard(request):
    intern = get_object_or_404(InternProfile, user=request.user)
    completed_hours = _approved_hours_by_intern([intern.pk]).get(intern.pk, 0)
    remaining_hours = round(max(OJT_RENDERED_HOURS_CAP - completed_hours, 0), 2)
    accepted_app = intern.applications.filter(
        status=Application.Status.ACCEPTED,
    ).select_related("company", "posting").order_by("-submitted_at").first()
    active_worksite = _worksites_for_attendance(intern).first()
    pending_worksite = intern.attendance_worksites.filter(
        approval_status=WorksiteLocation.ApprovalStatus.PENDING,
    ).first()
    face_ctx = _intern_profile_context(intern)
    if intern.placement_type == InternProfile.PlacementType.EXTERNAL:
        placement_company = intern.external_host or "External placement (host not yet entered)"
        placement_label = "External Placement"
    elif accepted_app:
        company = accepted_app.company
        placement_company = company.company_name or company.organization
        if accepted_app.posting_id:
            placement_company += f" — {accepted_app.posting.title}"
        placement_label = "Pending Admin Approval" if accepted_app.is_waiting_for_admin_review else "Active Placement"
    else:
        placement_company = "No active company placement yet"
        placement_label = "Pending Placement"

    if active_worksite:
        worksite_status_label = f"Approved · {active_worksite.name}"
    elif pending_worksite:
        worksite_status_label = "Pending Admin Approval"
    else:
        worksite_status_label = "Not Submitted"

    context = {
        "intern": intern,
        "recent_attendance": intern.attendance_logs.all()[:7],
        "recent_daily_reports": intern.daily_reports.all()[:4],
        "today": timezone.localdate(),
        "completed_hours": completed_hours,
        "remaining_hours": remaining_hours,
        "completion_percent": round(completed_hours * 100 / OJT_RENDERED_HOURS_CAP, 1),
        "rendered_hours_cap": OJT_RENDERED_HOURS_CAP,
        "placement_company": placement_company,
        "placement_label": placement_label,
        "active_worksite": active_worksite,
        "worksite_status_label": worksite_status_label,
        "worksite_approved": bool(active_worksite),
        "face_status_label": face_ctx["face_status"],
        "face_ready": bool(face_ctx["face_enrollment_current"]),
        "application_count": intern.applications.count(),
    }
    return render(request, "portal/intern/dashboard.html", context)


@role_required(User.Role.INTERN)
def profile(request):
    if request.GET.get("section") == "worksite":
        return redirect("portal:intern_worksite_registration")

    intern = get_object_or_404(InternProfile, user=request.user)
    form = InternProfileForm(request.POST or None, request.FILES or None, instance=intern)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                profile_instance = form.save()
                audit(request.user, "profile.updated", profile_instance)
        except Exception:
            LOGGER.exception("Profile update failed for intern user %s.", request.user.pk)
            raise
        messages.success(request, "Profile saved.")
        return redirect("portal:profile")
    context = _intern_profile_context(intern, form=form)
    context["active_worksite"] = _worksites_for_attendance(intern).first()
    context["active_placement"] = Application.objects.active_placements().filter(
        intern=intern,
    ).select_related("company").order_by(
        "-placement_verified_at", "-submitted_at", "-pk",
    ).first()
    return render(request, "portal/intern/profile.html", context)


def _intern_profile_context(intern, *, form=None):
    enrollment = FaceEnrollment.objects.filter(intern=intern).first()
    latest_face_submission = intern.face_enrollment_submissions.first()
    face_reenrollment_request = intern.face_reenrollment_requests.filter(
        status__in=(
            FaceReenrollmentRequest.Status.PENDING,
            FaceReenrollmentRequest.Status.APPROVED,
            FaceReenrollmentRequest.Status.ADMIN_REQUESTED,
        ),
    ).first()
    latest_face_reenrollment_request = intern.face_reenrollment_requests.first()
    face_submission_pending = (
        latest_face_submission is not None
        and latest_face_submission.status == FaceEnrollmentSubmission.Status.PENDING
    )
    face_reenrollment_authorized = face_reenrollment_request is not None and (
        face_reenrollment_request.status
        in (
            FaceReenrollmentRequest.Status.APPROVED,
            FaceReenrollmentRequest.Status.ADMIN_REQUESTED,
        )
    )
    face_submission_rejected = latest_face_submission is not None and (
        latest_face_submission.status
        in (
            FaceEnrollmentSubmission.Status.REJECTED,
            FaceEnrollmentSubmission.Status.RETAKE_REQUESTED,
        )
    )
    if face_submission_pending:
        face_status = "Pending Admin Review"
    elif face_reenrollment_request and face_reenrollment_request.status == FaceReenrollmentRequest.Status.PENDING:
        face_status = "Retake request pending Admin review"
    elif face_reenrollment_authorized:
        face_status = "Retake Requested"
    elif face_submission_rejected:
        face_status = (
            "Retake Requested"
            if latest_face_submission.status == FaceEnrollmentSubmission.Status.RETAKE_REQUESTED
            else "Rejected"
        )
    elif enrollment and enrollment.consent_text_version == FACE_CONSENT_VERSION:
        face_status = "Enrolled / Approved"
    elif enrollment:
        face_status = "Consent Update Required"
    else:
        face_status = "Not Enrolled"
    can_submit_face = not face_submission_pending and not (
        face_reenrollment_request
        and face_reenrollment_request.status == FaceReenrollmentRequest.Status.PENDING
    ) and (
        enrollment is None
        or face_reenrollment_authorized
        or face_submission_rejected
    )
    can_request_face_reenrollment = enrollment is not None and not (
        face_submission_pending
        or face_submission_rejected
        or face_reenrollment_request is not None
    )
    return {
        "form": form or InternProfileForm(instance=intern),
        "intern": intern,
        "institution_name": INSTITUTION_NAME,
        "face_enrollment": enrollment,
        "face_enrollment_current": enrollment is not None and enrollment.consent_text_version == FACE_CONSENT_VERSION,
        "face_reenrollment_request": face_reenrollment_request,
        "latest_face_reenrollment_request": latest_face_reenrollment_request,
        "latest_face_submission": latest_face_submission,
        "face_status": face_status,
        "can_submit_face": can_submit_face,
        "can_request_face_reenrollment": can_request_face_reenrollment,
        "face_capture_diagnostics": settings.FACE_CAPTURE_DIAGNOSTICS,
    }


def _intern_worksite_context(intern, *, worksite_form=None):
    approved_intern_worksites = list(intern.attendance_worksites.filter(
        approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
    ).select_related("company", "application__company").order_by("-created_at", "-pk")
    )
    approved_worksites = list(_worksites_for_attendance(intern))
    effective_worksite_ids = {worksite.pk for worksite in approved_worksites}
    previous_intern_worksites = [
        worksite for worksite in approved_intern_worksites
        if worksite.pk not in effective_worksite_ids
    ]
    assigned_company_worksites = [site for site in approved_worksites if site.company_id]
    pending_intern_worksite = intern.attendance_worksites.filter(
        approval_status=WorksiteLocation.ApprovalStatus.PENDING,
    ).select_related("application__company", "application__posting").order_by("-created_at").first()
    latest_worksite_submission = intern.attendance_worksites.exclude(
        approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
        is_active=False,
    ).order_by("-created_at", "-pk").first()
    has_active_approved_worksite = (
        any(worksite.is_active for worksite in approved_intern_worksites)
        or any(worksite.is_active for worksite in approved_worksites)
    )
    latest_submission_needs_action = latest_worksite_submission is not None and (
        latest_worksite_submission.approval_status
        in (
            WorksiteLocation.ApprovalStatus.REJECTED,
            WorksiteLocation.ApprovalStatus.RESUBMISSION_REQUESTED,
        )
    )
    submission_locked = pending_intern_worksite is not None or (
        has_active_approved_worksite and not latest_submission_needs_action
    )
    can_submit_worksite = not submission_locked
    return {
        "worksite_form": worksite_form or InternWorksiteRequestForm(intern=intern),
        "intern": intern,
        "intern_worksites": approved_worksites,
        "assigned_company_worksites": assigned_company_worksites,
        "previous_intern_worksites": previous_intern_worksites,
        "pending_intern_worksite": pending_intern_worksite,
        "latest_worksite_submission": latest_worksite_submission,
        "worksite_readiness": _worksite_readiness(intern, approved_worksites),
        "submission_locked": submission_locked,
        "can_submit_worksite": can_submit_worksite,
        "gps_max_accuracy_meters": settings.GPS_MAX_ACCURACY_METERS,
    }


def _worksite_readiness(intern, effective_worksites):
    if effective_worksites:
        return {
            "status": "approved",
            "message": (
                "Your worksite has been approved. Complete the required attendance verification "
                "steps, including face verification and a fresh GPS fix within 100 meters, to Time In."
            ),
        }

    submissions = intern.attendance_worksites.order_by("-created_at", "-pk")
    if submissions.filter(approval_status=WorksiteLocation.ApprovalStatus.PENDING).exists():
        return {
            "status": "pending",
            "message": "Your worksite submission is awaiting Admin approval and cannot be used for attendance yet.",
        }

    latest_submission = submissions.first()
    if (
        latest_submission
        and latest_submission.approval_status
        in (
            WorksiteLocation.ApprovalStatus.REJECTED,
            WorksiteLocation.ApprovalStatus.RESUBMISSION_REQUESTED,
        )
    ):
        return {
            "status": "rejected",
            "message": "Admin requested a correction or rejected your latest worksite submission. Review the instructions before resubmitting.",
        }

    approved_worksites = submissions.filter(approval_status=WorksiteLocation.ApprovalStatus.APPROVED)
    if approved_worksites.filter(is_active=True).exists():
        if approved_worksites.filter(is_active=True).count() > 1:
            message = (
                "More than one approved active intern worksite is on file. Contact Admin to resolve "
                "the duplicate locations before attendance can use one."
            )
        else:
            message = (
                "An approved active worksite is on file, but it is not eligible for attendance. "
                "Contact Admin to review its ownership or placement association."
            )
        return {"status": "review", "message": message}

    if approved_worksites.exists():
        return {
            "status": "inactive",
            "message": "Your approved worksite is inactive and cannot be used for attendance. Contact Admin to review or reactivate it.",
        }

    return {
        "status": "missing",
        "message": "No worksite has been submitted. Submit your OJT worksite for Admin approval before using attendance.",
    }


@role_required(User.Role.INTERN)
@require_http_methods(["GET", "POST"])
def intern_worksite_registration(request):
    intern = get_object_or_404(InternProfile, user=request.user)
    form = InternWorksiteRequestForm(
        request.POST if request.method == "POST" else None,
        intern=intern,
    )
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            locked_intern = InternProfile.objects.select_for_update().get(pk=intern.pk)
            pending_submission_exists = WorksiteLocation.objects.filter(
                intern=locked_intern,
                approval_status=WorksiteLocation.ApprovalStatus.PENDING,
            ).exists()
            latest_submission = WorksiteLocation.objects.filter(
                intern=locked_intern,
            ).order_by("-created_at", "-pk").first()
            active_approved_exists = WorksiteLocation.objects.filter(
                intern=locked_intern,
                approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
                is_active=True,
            ).exists()
            assigned_company_worksite_exists = Application.objects.active_placements().filter(
                intern=locked_intern,
                assigned_worksite__is_active=True,
                assigned_worksite__approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
            ).exists()
            latest_needs_action = latest_submission is not None and latest_submission.approval_status in (
                WorksiteLocation.ApprovalStatus.REJECTED,
                WorksiteLocation.ApprovalStatus.RESUBMISSION_REQUESTED,
            )
            if (
                pending_submission_exists
                or assigned_company_worksite_exists
                or active_approved_exists and not latest_needs_action
            ):
                messages.error(
                    request,
                    "An approved worksite is already assigned or under review. Contact Admin for any worksite change.",
                )
                return redirect("portal:intern_worksite_registration")
            worksite = form.save(commit=False)
            worksite.company = None
            worksite.intern = locked_intern
            worksite.application = form.cleaned_data.get("application")
            worksite.created_by = request.user
            worksite.radius_meters = 100
            worksite.approval_status = WorksiteLocation.ApprovalStatus.PENDING
            worksite.rejection_reason = ""
            worksite.is_active = False
            try:
                with transaction.atomic():
                    worksite.save()
            except IntegrityError:
                messages.error(request, "A worksite submission is already pending Admin review.")
                return redirect("portal:intern_worksite_registration")
        audit(request.user, "worksite.registration_requested", worksite)
        messages.success(request, "Your OJT worksite location was submitted for Admin approval.")
        return redirect("portal:intern_worksite_registration")

    return render(request, "portal/intern/worksite_location.html", {
        **_intern_worksite_context(intern, worksite_form=form),
    })


@login_required
def company_worksites(request):
    is_company = request.user.role == User.Role.COMPANY
    is_admin = request.user.is_admin and not is_company
    if not (is_admin or is_company):
        return render(request, "errors/403.html", status=403)

    if is_company and request.method == "POST":
        return HttpResponseForbidden("Company users cannot create or change official worksite locations.")

    company = None if is_admin else get_object_or_404(CompanyProfile, user=request.user)
    form = WorksiteLocationForm(request.POST or None, allow_company_selection=True) if is_admin else None
    if is_admin and request.method == "GET" and request.GET.get("company"):
        form.fields["company"].initial = request.GET["company"]

    if request.method == "POST" and request.POST.get("action") == "deactivate":
        if not is_admin:
            return HttpResponseForbidden("Company worksite changes must be submitted for Admin approval.")
        eligible_worksites = WorksiteLocation.objects.filter(company__isnull=False, intern__isnull=True)
        worksite = get_object_or_404(eligible_worksites, pk=request.POST.get("worksite_id"))
        worksite.is_active = False
        worksite.save(update_fields=("is_active",))
        audit(request.user, "worksite.deactivated", worksite)
        messages.success(request, f"{worksite.name} was deactivated.")
        return redirect("portal:company_worksites")

    if request.method == "POST" and request.POST.get("action") == "create":
        if form.is_valid():
            worksite = form.save(commit=False)
            worksite.company = form.cleaned_data["company"] if is_admin else company
            worksite.created_by = request.user
            worksite.approval_status = (
                WorksiteLocation.ApprovalStatus.APPROVED
                if is_admin
                else WorksiteLocation.ApprovalStatus.PENDING
            )
            worksite.is_active = is_admin
            worksite.save()
            if is_admin:
                audit(request.user, "worksite.enrolled_by_admin", worksite)
                messages.success(request, f"{worksite.name} was registered as an approved attendance location.")
            else:
                audit(request.user, "worksite.registration_requested", worksite)
                messages.success(request, f"{worksite.name} was submitted for Admin approval.")
            return redirect("portal:company_worksites")
    elif request.method == "POST":
        messages.error(request, "Choose a valid worksite action.")

    worksites = WorksiteLocation.objects.filter(company__isnull=False, intern__isnull=True) if is_admin else (
        WorksiteLocation.objects.filter(
            approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
        )
        .filter(
            Q(company=company, intern__isnull=True)
            | Q(
                company__isnull=True,
                application__in=Application.objects.active_placements().filter(company=company),
            )
        )
        .distinct()
    )
    pending_worksites = WorksiteLocation.objects.filter(
            company__isnull=False,
            intern__isnull=True,
            approval_status=WorksiteLocation.ApprovalStatus.PENDING,
        )
    if not is_admin:
        pending_worksites = WorksiteLocation.objects.none()
    return render(request, "portal/worksite_locations.html", {
        "form": form,
        "gps_max_accuracy_meters": settings.GPS_MAX_ACCURACY_METERS,
        "worksites": worksites.select_related(
            "company",
            "intern__user",
            "created_by",
            "reviewed_by",
            "application__company",
        ),
        "pending_worksite_count": pending_worksites.count() if is_admin else 0,
        "pending_worksite_label": "company worksite requests" if is_admin else "intern worksite requests",
        "is_admin": is_admin,
        "is_admin_company_manager": is_admin,
        "is_read_only_company": is_company,
        "is_coordinator": False,
        "page_title": "Company worksite locations" if is_admin else "Approved worksite locations",
        "page_description": (
            "Register an approved location for a selected Company."
            if is_admin
            else "Approved locations are shown here for reference. Interns submit worksite locations for Admin approval."
        ),
    })


def _worksite_management_redirect(request, *, status_filter="all", detail_worksite_id=None):
    if detail_worksite_id:
        return redirect("portal:worksite_detail", worksite_id=detail_worksite_id)
    base_url = reverse("portal:worksite_management")
    if status_filter and status_filter != "all":
        return redirect(f"{base_url}?{urlencode({'status': status_filter})}")
    return redirect(base_url)


def _format_worksite_company_display(worksite):
    if worksite.company_id:
        return worksite.company.company_name or worksite.company.organization
    if worksite.application_id:
        company = worksite.application.company
        label = company.company_name or company.organization
        if worksite.application.posting_id:
            label += f" — {worksite.application.posting.title}"
        return label
    if worksite.intern_id:
        if worksite.intern.placement_type == InternProfile.PlacementType.EXTERNAL:
            return worksite.intern.external_host or "External placement"
        accepted = [
            app.company.company_name or app.company.organization
            for app in worksite.intern.applications.all()
            if app.placement_approved
        ]
        return ", ".join(sorted(set(accepted))) or "No assigned company"
    return "—"


def _handle_worksite_review_post(request, *, default_status_filter="all", detail_worksite_id=None):
    action = request.POST.get("action")
    review_reason = request.POST.get("review_reason", "").strip()
    redirect_status = request.POST.get("status", default_status_filter)

    if action == "deactivate":
        worksite = get_object_or_404(
            WorksiteLocation.objects.filter(Q(intern__isnull=False) | Q(company__isnull=False)),
            pk=request.POST.get("worksite_id") or request.POST.get("request_id"),
        )
        worksite.is_active = False
        worksite.save(update_fields=("is_active",))
        audit(request.user, "worksite.deactivated", worksite)
        messages.success(request, f"{worksite.name} was deactivated.")
        return _worksite_management_redirect(
            request,
            status_filter=redirect_status,
            detail_worksite_id=detail_worksite_id,
        )

    if action in {"reject_worksite", "request_worksite_corrections"} and not 1 <= len(review_reason) <= 1000:
        return HttpResponseBadRequest("Provide a reason or instructions of no more than 1000 characters.")

    if action not in {"approve_worksite", "reject_worksite", "request_worksite_corrections"}:
        return HttpResponseBadRequest("Unknown worksite action.")

    status = {
        "approve_worksite": WorksiteLocation.ApprovalStatus.APPROVED,
        "reject_worksite": WorksiteLocation.ApprovalStatus.REJECTED,
        "request_worksite_corrections": WorksiteLocation.ApprovalStatus.RESUBMISSION_REQUESTED,
    }[action]
    with transaction.atomic():
        worksite_query = WorksiteLocation.objects.select_for_update().filter(
            Q(intern__isnull=False) | Q(company__isnull=False),
        )
        if action == "request_worksite_corrections":
            worksite = get_object_or_404(
                worksite_query,
                pk=request.POST.get("request_id"),
                approval_status__in=(
                    WorksiteLocation.ApprovalStatus.PENDING,
                    WorksiteLocation.ApprovalStatus.APPROVED,
                ),
            )
        else:
            worksite = get_object_or_404(
                worksite_query,
                pk=request.POST.get("request_id"),
                approval_status=WorksiteLocation.ApprovalStatus.PENDING,
            )

        if status == WorksiteLocation.ApprovalStatus.APPROVED and worksite.intern_id:
            previous_intern_worksites = WorksiteLocation.objects.select_for_update().filter(
                intern_id=worksite.intern_id,
                approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
                is_active=True,
            ).exclude(pk=worksite.pk)
            for previous_worksite in previous_intern_worksites:
                previous_worksite.is_active = False
                previous_worksite.save(update_fields=("is_active",))
                audit(
                    request.user,
                    "worksite.replaced",
                    previous_worksite,
                    replacement_id=worksite.pk,
                )

        replacement_id = request.POST.get("replace_worksite_id", "").strip()
        if replacement_id:
            if status != WorksiteLocation.ApprovalStatus.APPROVED:
                return HttpResponseBadRequest("A worksite can only be replaced when approving the new Company site.")
            if not worksite.company_id:
                return HttpResponseBadRequest("Only Company worksite requests can replace an existing site.")
            replaced_worksite = get_object_or_404(
                WorksiteLocation.objects.select_for_update(),
                pk=replacement_id,
                company_id=worksite.company_id,
                approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
                is_active=True,
            )
            replaced_worksite.is_active = False
            replaced_worksite.save(update_fields=("is_active",))
            audit(
                request.user,
                "worksite.replaced",
                replaced_worksite,
                replacement_id=worksite.pk,
            )

        worksite.approval_status = status
        worksite.is_active = status == WorksiteLocation.ApprovalStatus.APPROVED
        worksite.reviewed_by = request.user
        worksite.reviewed_at = timezone.now()
        worksite.rejection_reason = review_reason if status != WorksiteLocation.ApprovalStatus.APPROVED else ""
        if status == WorksiteLocation.ApprovalStatus.APPROVED:
            worksite.radius_meters = 100
        worksite.save(update_fields=(
            "approval_status",
            "is_active",
            "reviewed_by",
            "reviewed_at",
            "rejection_reason",
            "radius_meters",
        ))
        if status == WorksiteLocation.ApprovalStatus.APPROVED and worksite.company_id:
            _assign_new_company_worksite_to_existing_placements(worksite)
        audit_action = (
            "worksite.corrections_requested"
            if action == "request_worksite_corrections"
            else f"worksite.registration_{status}"
        )
        audit(request.user, audit_action, worksite, reason=review_reason or None)
        if action == "request_worksite_corrections":
            messages.success(request, f"Corrections were requested for {worksite.name}.")
        else:
            messages.success(request, f"{worksite.name} was {status}.")

    return _worksite_management_redirect(
        request,
        status_filter=redirect_status,
        detail_worksite_id=detail_worksite_id,
    )


@admin_required
def worksite_management(request):
    status_filter = request.GET.get("status", "all").strip().lower() or "all"
    valid_statuses = {
        "all": None,
        "pending": WorksiteLocation.ApprovalStatus.PENDING,
        "approved": WorksiteLocation.ApprovalStatus.APPROVED,
        "correction": WorksiteLocation.ApprovalStatus.RESUBMISSION_REQUESTED,
        "rejected": WorksiteLocation.ApprovalStatus.REJECTED,
    }
    if status_filter not in valid_statuses:
        return HttpResponseBadRequest("Invalid worksite status filter.")

    owner_filter = request.GET.get("owner", "").strip().lower()
    if owner_filter not in {"", "intern", "company"}:
        return HttpResponseBadRequest("Invalid worksite owner filter.")

    company_form = None
    company_form_open = False
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "create_company_worksite":
            company_form = WorksiteLocationForm(request.POST, allow_company_selection=True)
            if company_form.is_valid():
                worksite = company_form.save(commit=False)
                worksite.company = company_form.cleaned_data["company"]
                worksite.created_by = request.user
                worksite.approval_status = WorksiteLocation.ApprovalStatus.APPROVED
                worksite.is_active = True
                worksite.reviewed_by = request.user
                worksite.reviewed_at = timezone.now()
                worksite.save()
                _assign_new_company_worksite_to_existing_placements(worksite)
                audit(request.user, "worksite.enrolled_by_admin", worksite)
                messages.success(request, f"{worksite.name} was registered as an approved Company worksite.")
                return _worksite_management_redirect(request, status_filter="approved")
            company_form_open = True
        elif action == "create":
            return HttpResponseForbidden("Interns must submit their own OJT worksite for Admin review.")
        else:
            return _handle_worksite_review_post(request, default_status_filter=status_filter)

    if company_form is None:
        company_form = WorksiteLocationForm(allow_company_selection=True)

    all_worksites = WorksiteLocation.objects.filter(
        Q(intern__isnull=False) | Q(company__isnull=False),
    )
    status_counts = {
        "all": all_worksites.count(),
        "pending": all_worksites.filter(approval_status=WorksiteLocation.ApprovalStatus.PENDING).count(),
        "approved": all_worksites.filter(approval_status=WorksiteLocation.ApprovalStatus.APPROVED).count(),
        "correction": all_worksites.filter(approval_status=WorksiteLocation.ApprovalStatus.RESUBMISSION_REQUESTED).count(),
        "rejected": all_worksites.filter(approval_status=WorksiteLocation.ApprovalStatus.REJECTED).count(),
    }

    worksites_qs = all_worksites
    if valid_statuses[status_filter] is not None:
        worksites_qs = worksites_qs.filter(approval_status=valid_statuses[status_filter])
    if owner_filter == "intern":
        worksites_qs = worksites_qs.filter(intern__isnull=False)
    elif owner_filter == "company":
        worksites_qs = worksites_qs.filter(company__isnull=False, intern__isnull=True)

    search = request.GET.get("q", "").strip()
    if search:
        worksites_qs = worksites_qs.annotate(
            intern_full_name=Concat("intern__user__first_name", Value(" "), "intern__user__last_name"),
        ).filter(
            Q(name__icontains=search)
            | Q(address__icontains=search)
            | Q(intern__user__first_name__icontains=search)
            | Q(intern__user__last_name__icontains=search)
            | Q(intern__user__username__icontains=search)
            | Q(intern_full_name__icontains=search)
            | Q(intern__student_id__icontains=search)
            | Q(intern__external_host__icontains=search)
            | Q(company__company_name__icontains=search)
            | Q(company__organization__icontains=search)
            | Q(application__company__company_name__icontains=search)
            | Q(application__company__organization__icontains=search)
        )

    worksites_qs = worksites_qs.select_related(
        "company",
        "intern__user",
        "created_by",
        "reviewed_by",
        "application__company",
    ).prefetch_related(
        "intern__applications__company",
    ).distinct().order_by("-created_at", "-pk")

    page = Paginator(worksites_qs, 15).get_page(request.GET.get("page"))
    page_worksites = list(page.object_list)
    company_ids = {site.company_id for site in page_worksites if site.company_id}
    active_sites_by_company = {}
    if company_ids:
        for active_site in WorksiteLocation.objects.filter(
            company_id__in=company_ids,
            approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
            is_active=True,
        ):
            active_sites_by_company.setdefault(active_site.company_id, []).append(active_site)

    for site in page_worksites:
        site.display_company = _format_worksite_company_display(site)
        site.replacement_options = (
            [opt for opt in active_sites_by_company.get(site.company_id, []) if opt.pk != site.pk]
            if site.company_id
            else []
        )

    query_params = request.GET.copy()
    query_params.pop("page", None)

    return render(request, "portal/coordinator/worksite_management.html", {
        "worksites_page": page,
        "worksites": page_worksites,
        "selected_status": status_filter,
        "selected_owner": owner_filter,
        "search": search,
        "status_counts": status_counts,
        "status_tabs": (
            ("all", "All Worksites", status_counts["all"]),
            ("pending", "Pending Review", status_counts["pending"]),
            ("approved", "Approved Worksites", status_counts["approved"]),
            ("correction", "Correction Requested", status_counts["correction"]),
            ("rejected", "Rejected Worksites", status_counts["rejected"]),
        ),
        "company_worksite_form": company_form,
        "company_form_open": company_form_open,
        "gps_max_accuracy_meters": settings.GPS_MAX_ACCURACY_METERS,
        "query_string": query_params.urlencode(),
    })


@admin_required
def worksite_detail(request, worksite_id):
    worksite = get_object_or_404(
        WorksiteLocation.objects.filter(
            Q(intern__isnull=False) | Q(company__isnull=False),
        ).select_related(
            "company",
            "intern__user",
            "created_by",
            "reviewed_by",
            "application__company",
        ).prefetch_related(
            "intern__applications__company",
        ),
        pk=worksite_id,
    )
    if request.method == "POST":
        return _handle_worksite_review_post(request, detail_worksite_id=worksite.pk)

    worksite.display_company = _format_worksite_company_display(worksite)
    replacement_options = (
        WorksiteLocation.objects.filter(
            company_id=worksite.company_id,
            approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
            is_active=True,
        ).exclude(pk=worksite.pk)
        if worksite.company_id
        else WorksiteLocation.objects.none()
    )

    if worksite.intern_id:
        related_history = WorksiteLocation.objects.filter(
            intern_id=worksite.intern_id,
        ).exclude(pk=worksite.pk).select_related("reviewed_by", "application__company").order_by("-created_at", "-pk")
    elif worksite.company_id:
        related_history = WorksiteLocation.objects.filter(
            company_id=worksite.company_id,
        ).exclude(pk=worksite.pk).select_related("reviewed_by").order_by("-created_at", "-pk")
    else:
        related_history = WorksiteLocation.objects.none()

    audit_history = AuditLog.objects.filter(
        object_type=WorksiteLocation._meta.label,
        object_id=str(worksite.pk),
    ).select_related("actor").order_by("-created_at")[:25]

    return render(request, "portal/coordinator/worksite_detail.html", {
        "worksite": worksite,
        "replacement_options": replacement_options,
        "related_history": related_history,
        "audit_history": audit_history,
    })


@admin_required
def coordinator_external_worksites(request):
    if request.method == "POST" and request.POST.get("action") == "deactivate":
        return _handle_worksite_review_post(request, default_status_filter="all")
    if request.method == "POST":
        return HttpResponseForbidden("Interns must submit their own OJT worksite for Admin review.")

    status_param = request.GET.get("status", "").strip().lower()
    if status_param in {"all", "pending", "approved", "correction", "rejected"}:
        return redirect(f"{reverse('portal:worksite_management')}?{urlencode({'status': status_param})}")
    return redirect("portal:worksite_management")


@role_required(User.Role.INTERN)
def intern_face_enrollment(request):
    # role_required intentionally permits staff accounts for many admin
    # workflows. Face enrollment is strictly an Intern self-service action.
    if request.user.role != User.Role.INTERN:
        return render(request, "errors/403.html", status=403)
    if request.method == "GET":
        # This URL is linked from the Intern navigation as the face-enrollment
        # page. Keep its existing POST submission behavior, but render the
        # profile page (which contains the enrollment workflow) for browsers.
        return profile(request)
    if request.method != "POST":
        response = HttpResponse(status=405)
        response["Allow"] = "GET, POST"
        return response

    intern = get_object_or_404(InternProfile, user=request.user)
    if request.POST.get("consent_confirmed") != "on":
        messages.error(request, "Confirm your informed consent before enrolling your face.")
        return redirect("portal:profile")

    def submission_is_locked(locked_intern):
        if FaceEnrollmentSubmission.objects.filter(
            intern=locked_intern,
            status=FaceEnrollmentSubmission.Status.PENDING,
        ).exists():
            return True
        if FaceReenrollmentRequest.objects.filter(
            intern=locked_intern,
            status=FaceReenrollmentRequest.Status.PENDING,
        ).exists():
            return True
        has_enrollment = FaceEnrollment.objects.filter(intern=locked_intern).exists()
        has_permission = FaceReenrollmentRequest.objects.filter(
            intern=locked_intern,
            status__in=(
                FaceReenrollmentRequest.Status.APPROVED,
                FaceReenrollmentRequest.Status.ADMIN_REQUESTED,
            ),
        ).exists()
        latest_submission = FaceEnrollmentSubmission.objects.filter(
            intern=locked_intern,
        ).first()
        was_rejected = latest_submission is not None and latest_submission.status in (
            FaceEnrollmentSubmission.Status.REJECTED,
            FaceEnrollmentSubmission.Status.RETAKE_REQUESTED,
        )
        return has_enrollment and not (has_permission or was_rejected)

    with transaction.atomic():
        locked_intern = InternProfile.objects.select_for_update().get(pk=intern.pk)
        if submission_is_locked(locked_intern):
            messages.error(request, "Your face enrollment is locked pending Admin review or authorization.")
            return redirect("portal:profile")

    try:
        image = decode_camera_image(request.POST.get("face_image", ""))
        face_embedding = create_face_embedding(image)
        encrypted_embedding = encrypt_embedding(face_embedding)
    except (FaceCaptureError, FaceImageError) as exc:
        messages.error(request, str(exc))
        return redirect("portal:profile")
    except FaceModelError:
        LOGGER.exception("Face enrollment failed for intern %s.", intern.pk)
        messages.error(request, "Face enrollment could not be completed because the models are unavailable.")
        return redirect("portal:profile")

    try:
        if _face_embedding_is_duplicate(intern, face_embedding):
            messages.error(request, "This face is already registered under another account.")
            return redirect("portal:profile")
    except FaceModelError:
        LOGGER.exception("Could not verify face uniqueness for intern %s.", intern.pk)
        messages.error(request, "Face uniqueness could not be verified. Please try again later.")
        return redirect("portal:profile")

    with transaction.atomic():
        locked_intern = InternProfile.objects.select_for_update().get(pk=intern.pk)
        if submission_is_locked(locked_intern):
            messages.error(request, "Your face enrollment is locked pending Admin review or authorization.")
            return redirect("portal:profile")
        existing_enrollment = FaceEnrollment.objects.select_for_update().filter(
            intern=locked_intern,
        ).first()
        if existing_enrollment:
            try:
                similarity = cosine_similarity(
                    face_embedding,
                    decrypt_embedding(existing_enrollment.encrypted_embedding),
                )
            except FaceModelError:
                LOGGER.exception("Could not compare face re-enrollment for intern %s.", intern.pk)
                messages.error(request, "Your face could not be compared with the current enrollment. Please try again.")
                return redirect("portal:profile")
            if similarity < COSINE_MATCH_THRESHOLD:
                messages.error(
                    request,
                    "This face does not match your current enrollment. Retake the image and try again.",
                )
                return redirect("portal:profile")
        try:
            with transaction.atomic():
                submission = FaceEnrollmentSubmission.objects.create(
                    intern=locked_intern,
                    encrypted_embedding=encrypted_embedding,
                )
        except IntegrityError:
            messages.error(request, "A face enrollment is already pending Admin review.")
            return redirect("portal:profile")
    audit(request.user, "face_enrollment.submitted", submission)
    messages.success(request, "Your encrypted face enrollment was submitted for Admin review.")
    return redirect("portal:profile")


@role_required(User.Role.INTERN)
@require_POST
def intern_face_reenrollment_request(request):
    if request.user.role != User.Role.INTERN:
        return render(request, "errors/403.html", status=403)
    intern = get_object_or_404(InternProfile, user=request.user)
    reason = request.POST.get("reason", "").strip()
    if not FaceEnrollment.objects.filter(intern=intern).exists():
        messages.error(request, "Enroll your face before requesting re-registration.")
        return redirect("portal:profile")
    if len(reason) < 10 or len(reason) > 500:
        messages.error(request, "Enter a reason between 10 and 500 characters.")
        return redirect("portal:profile")

    with transaction.atomic():
        locked_intern = InternProfile.objects.select_for_update().get(pk=intern.pk)
        active_request = FaceReenrollmentRequest.objects.filter(
            intern=locked_intern,
            status__in=(
                FaceReenrollmentRequest.Status.PENDING,
                FaceReenrollmentRequest.Status.APPROVED,
                FaceReenrollmentRequest.Status.ADMIN_REQUESTED,
            ),
        ).exists()
        pending_submission = FaceEnrollmentSubmission.objects.filter(
            intern=locked_intern,
            status=FaceEnrollmentSubmission.Status.PENDING,
        ).exists()
        if active_request or pending_submission:
            messages.info(request, "A face re-registration request is already awaiting completion.")
            return redirect("portal:profile")
        reenrollment_request = FaceReenrollmentRequest.objects.create(
            intern=locked_intern,
            reason=reason,
        )
        audit(request.user, "face_reenrollment.requested", reenrollment_request)

    messages.success(request, "Your face re-registration request was sent to an administrator.")
    return redirect("portal:profile")


def _handle_face_approval_post(request):
    action = request.POST.get("action")
    review_reason = request.POST.get("review_reason", "").strip()
    if action in {
        "reject_face_reset",
        "reject_face_submission",
        "request_face_retake",
        "request_face_submission_retake",
    } and not 1 <= len(review_reason) <= 1000:
        return HttpResponseBadRequest("Provide a reason or instructions of no more than 1000 characters.")

    if action == "request_face_retake":
        with transaction.atomic():
            intern = get_object_or_404(
                InternProfile.objects.select_for_update().select_related("user"),
                pk=request.POST.get("intern_id"),
            )
            if not FaceEnrollment.objects.filter(intern=intern).exists():
                return HttpResponseBadRequest("This intern has no approved enrollment to retake.")
            if FaceEnrollmentSubmission.objects.filter(
                intern=intern,
                status=FaceEnrollmentSubmission.Status.PENDING,
            ).exists():
                return HttpResponseBadRequest("Review the pending face submission before requesting a retake.")
            if FaceReenrollmentRequest.objects.filter(
                intern=intern,
                status__in=(
                    FaceReenrollmentRequest.Status.PENDING,
                    FaceReenrollmentRequest.Status.APPROVED,
                    FaceReenrollmentRequest.Status.ADMIN_REQUESTED,
                ),
            ).exists():
                return HttpResponseBadRequest("A face re-registration request is already active.")
            reenrollment_request = FaceReenrollmentRequest.objects.create(
                intern=intern,
                reason="Admin requested a face retake.",
                status=FaceReenrollmentRequest.Status.ADMIN_REQUESTED,
                reviewed_by=request.user,
                reviewed_at=timezone.now(),
                review_reason=review_reason,
            )
            audit(request.user, "face_reenrollment.requested_by_admin", reenrollment_request)
        messages.success(request, f"A face retake was requested for {intern.user.get_full_name() or intern.user.username}.")
        return redirect("portal:admin_face_approvals")

    if action in {"approve_face_submission", "reject_face_submission", "request_face_submission_retake"}:
        with transaction.atomic():
            submission = get_object_or_404(
                FaceEnrollmentSubmission.objects.select_for_update().select_related("intern__user"),
                pk=request.POST.get("request_id"),
                status=FaceEnrollmentSubmission.Status.PENDING,
            )
            InternProfile.objects.select_for_update().get(pk=submission.intern_id)
            now = timezone.now()
            if action == "approve_face_submission":
                FaceEnrollment.objects.update_or_create(
                    intern=submission.intern,
                    defaults={
                        "encrypted_embedding": submission.encrypted_embedding,
                        "enrolled_by": submission.intern.user,
                        "consent_confirmed_at": submission.submitted_at,
                        "consent_text_version": FACE_CONSENT_VERSION,
                    },
                )
                submission.status = FaceEnrollmentSubmission.Status.APPROVED
                FaceReenrollmentRequest.objects.filter(
                    intern=submission.intern,
                    status__in=(
                        FaceReenrollmentRequest.Status.APPROVED,
                        FaceReenrollmentRequest.Status.ADMIN_REQUESTED,
                    ),
                ).update(
                    status=FaceReenrollmentRequest.Status.COMPLETED,
                    reviewed_by=request.user,
                    reviewed_at=now,
                )
            elif action == "reject_face_submission":
                submission.status = FaceEnrollmentSubmission.Status.REJECTED
            else:
                submission.status = FaceEnrollmentSubmission.Status.RETAKE_REQUESTED
            submission.reviewed_by = request.user
            submission.reviewed_at = now
            submission.review_reason = review_reason
            submission.save(update_fields=(
                "status",
                "reviewed_by",
                "reviewed_at",
                "review_reason",
            ))
            audit(request.user, f"face_enrollment_submission.{submission.status}", submission)
        messages.success(request, f"Face enrollment submission {submission.get_status_display().lower()}.")
        return redirect("portal:admin_face_approvals")

    if action in {"approve_face_reset", "reject_face_reset"}:
        status = (
            FaceReenrollmentRequest.Status.APPROVED
            if action == "approve_face_reset"
            else FaceReenrollmentRequest.Status.REJECTED
        )
        with transaction.atomic():
            approval_request = get_object_or_404(
                FaceReenrollmentRequest.objects.select_for_update(),
                pk=request.POST.get("request_id"),
                status=FaceReenrollmentRequest.Status.PENDING,
            )
            approval_request.status = status
            approval_request.reviewed_by = request.user
            approval_request.reviewed_at = timezone.now()
            approval_request.review_reason = review_reason
            approval_request.save(update_fields=(
                "status",
                "reviewed_by",
                "reviewed_at",
                "review_reason",
            ))
            audit(request.user, f"face_reenrollment.{status}", approval_request)
        messages.success(request, f"Face re-registration request {status}.")
        return redirect("portal:admin_face_approvals")

    return HttpResponseBadRequest("Unknown face approval action.")


@admin_required
def admin_face_approvals(request):
    if request.method == "POST":
        return _handle_face_approval_post(request)

    face_enrollment_records = list(FaceEnrollment.objects.select_related("intern__user").order_by(
        "intern__user__last_name",
        "intern__user__first_name",
    ))
    for enrollment in face_enrollment_records:
        enrollment.has_pending_submission = FaceEnrollmentSubmission.objects.filter(
            intern_id=enrollment.intern_id,
            status=FaceEnrollmentSubmission.Status.PENDING,
        ).exists()

    return render(request, "portal/admin/face_approvals.html", {
        "face_requests": FaceReenrollmentRequest.objects.filter(
            status=FaceReenrollmentRequest.Status.PENDING,
        ).select_related("intern__user", "reviewed_by"),
        "face_submissions": FaceEnrollmentSubmission.objects.filter(
            status=FaceEnrollmentSubmission.Status.PENDING,
        ).select_related("intern__user"),
        "face_enrollment_records": face_enrollment_records,
        "face_request_history": FaceReenrollmentRequest.objects.select_related(
            "intern__user",
            "reviewed_by",
        ).order_by("-created_at")[:100],
        "face_submission_history": FaceEnrollmentSubmission.objects.select_related(
            "intern__user",
            "reviewed_by",
        ).order_by("-submitted_at")[:100],
    })


@admin_required
def admin_approvals(request):
    if request.method == "POST":
        return HttpResponseBadRequest("Select an approval category to review and submit decisions.")

    pending_worksite_count = WorksiteLocation.objects.filter(
        Q(intern__isnull=False) | Q(company__isnull=False),
        approval_status=WorksiteLocation.ApprovalStatus.PENDING,
    ).count()
    pending_face_submission_count = FaceEnrollmentSubmission.objects.filter(
        status=FaceEnrollmentSubmission.Status.PENDING,
    ).count()
    pending_face_request_count = FaceReenrollmentRequest.objects.filter(
        status=FaceReenrollmentRequest.Status.PENDING,
    ).count()
    pending_face_count = pending_face_submission_count + pending_face_request_count
    pending_dtr_count = pending_attendance_approval_count(AttendanceLog.objects.all())
    pending_daily_report_count = DailyReport.objects.filter(
        status=DailyReport.Status.SUBMITTED,
    ).count()
    pending_company_verification_count = CompanyProfile.objects.filter(verified=False).count()
    pending_placement_verification_count = Application.objects.waiting_for_admin_review().count()

    approval_categories = (
        {
            "slug": "worksites",
            "title": "Worksite Approvals",
            "description": "Pending worksite submissions requiring Admin review.",
            "pending_count": pending_worksite_count,
            "url": f"{reverse('portal:worksite_management')}?status=pending",
            "action_label": "Review",
            "detail_note": "Opens Worksite Management filtered to Pending Review.",
        },
        {
            "slug": "face-enrollment",
            "title": "Face Enrollment Approvals",
            "description": "Intern face enrollment submissions and reset requests awaiting review.",
            "pending_count": pending_face_count,
            "url": reverse("portal:admin_face_approvals"),
            "action_label": "Review",
            "detail_note": (
                f"{pending_face_submission_count} enrollment submission(s), "
                f"{pending_face_request_count} retake request(s)."
            ),
        },
        {
            "slug": "dtr",
            "title": "Attendance / DTR Approvals",
            "description": "Pending time-in and time-out records and location exceptions.",
            "pending_count": pending_dtr_count,
            "url": reverse("portal:dtr_queue"),
            "action_label": "Review",
            "detail_note": "Opens the Attendance / DTR review queue.",
        },
        {
            "slug": "daily-reports",
            "title": "Daily Journal Reviews",
            "description": "Intern daily accomplishment reports awaiting review.",
            "pending_count": pending_daily_report_count,
            "url": reverse("portal:coordinator_daily_reports"),
            "action_label": "Review",
            "detail_note": "Opens the Daily report review queue.",
        },
        {
            "slug": "company-verification",
            "title": "Company Verifications",
            "description": "Registered partner organizations awaiting verification review.",
            "pending_count": pending_company_verification_count,
            "url": reverse("portal:admin_verify"),
            "action_label": "Review",
            "detail_note": "Opens Company partner verification.",
        },
        {
            "slug": "placement-verification",
            "title": "Intern Placement Approvals",
            "description": "Company-accepted applications awaiting institutional placement review.",
            "pending_count": pending_placement_verification_count,
            "url": reverse("portal:admin_placement_approvals"),
            "action_label": "Review",
            "detail_note": "Company acceptance does not activate a placement until Admin approves it.",
        },
    )

    return render(request, "portal/admin/approvals.html", {
        "approval_categories": approval_categories,
        "total_pending_approvals": (
            pending_worksite_count
            + pending_face_count
            + pending_dtr_count
            + pending_daily_report_count
            + pending_company_verification_count
            + pending_placement_verification_count
        ),
    })


@admin_required
@require_http_methods(["GET", "POST"])
def admin_placement_approvals(request):
    if request.method == "POST":
        form = PlacementAdminReviewForm(request.POST)
        application_id = request.POST.get("application_id")
        if not form.is_valid():
            messages.error(request, "Provide the requested review decision and reason.")
            return redirect("portal:admin_placement_approvals")
        candidate = get_object_or_404(
            Application.objects.waiting_for_admin_review().select_related("intern"),
            pk=application_id,
        )
        with transaction.atomic():
            InternProfile.objects.select_for_update().get(pk=candidate.intern_id)
            application = get_object_or_404(
                Application.objects.select_for_update().select_related("company", "intern"),
                pk=candidate.pk,
                status=Application.Status.ACCEPTED,
                admin_review_required=True,
                placement_verified_at__isnull=True,
            )
            if form.cleaned_data["decision"] == "reject":
                application.status = Application.Status.REJECTED
                application.admin_review_reason = form.cleaned_data["review_reason"]
                application.save(update_fields=("status", "admin_review_reason", "updated_at"))
                audit(request.user, "placement.rejected_by_admin", application, reason=application.admin_review_reason)
                messages.success(request, "The placement was rejected and the Intern was notified in their application status.")
            else:
                if Application.objects.filter(
                    intern=application.intern,
                    status=Application.Status.ACCEPTED,
                ).exclude(pk=application.pk).exists():
                    messages.error(request, "This Intern already has another active placement. Review that placement before approving this one.")
                    return redirect("portal:admin_placement_approvals")
                application.placement_verified_at = timezone.now()
                application.placement_verified_by = request.user
                application.admin_review_reason = form.cleaned_data["review_reason"]
                application.save(update_fields=(
                    "placement_verified_at", "placement_verified_by", "admin_review_reason", "updated_at",
                ))
                assigned_worksite = _assign_company_worksite_to_application(application)
                effective_worksite = assigned_worksite or _associate_approved_intern_worksite(application)
                audit(
                    request.user,
                    "placement.approved_by_admin",
                    application,
                    assigned_worksite_id=assigned_worksite.pk if assigned_worksite else None,
                    effective_worksite_id=effective_worksite.pk if effective_worksite else None,
                )
                messages.success(request, "The Company placement was approved.")
        return redirect("portal:admin_placement_approvals")

    applications = Application.objects.waiting_for_admin_review().select_related(
        "intern__user", "company__user", "posting",
    ).order_by("submitted_at", "pk")
    return render(request, "portal/admin/placement_approvals.html", {
        "applications": applications,
        "pending_count": applications.count(),
    })


def _face_embedding_is_duplicate(intern, new_embedding):
    for enrollment in FaceEnrollment.objects.exclude(intern=intern).iterator():
        existing_embedding = decrypt_embedding(enrollment.encrypted_embedding)
        if cosine_similarity(new_embedding, existing_embedding) >= COSINE_MATCH_THRESHOLD:
            return True
    for submission in FaceEnrollmentSubmission.objects.exclude(intern=intern).filter(
        status__in=(
            FaceEnrollmentSubmission.Status.PENDING,
            FaceEnrollmentSubmission.Status.APPROVED,
        ),
    ).exclude(intern__face_enrollment__isnull=False).iterator():
        existing_embedding = decrypt_embedding(submission.encrypted_embedding)
        if cosine_similarity(new_embedding, existing_embedding) >= COSINE_MATCH_THRESHOLD:
            return True
    return False


@role_required(User.Role.INTERN)
@log_company_view_failures("company_directory")
def company_directory(request):
    approved_company_worksites = WorksiteLocation.objects.filter(
        company_id=OuterRef("pk"),
        intern__isnull=True,
        is_active=True,
        approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
    )
    companies = CompanyProfile.objects.filter(
        verified=True,
        user__is_active=True,
        user__role=User.Role.COMPANY,
        user__is_staff=False,
        user__is_superuser=False,
    ).annotate(
        has_approved_worksite=Exists(approved_company_worksites),
    )
    search = request.GET.get("q", "").strip()
    industry = request.GET.get("industry", "").strip()
    if search:
        companies = companies.filter(
            Q(company_name__icontains=search)
            | Q(organization__icontains=search)
            | Q(industry_type__icontains=search)
            | Q(city_municipality__icontains=search)
            | Q(province__icontains=search)
        )
    if industry in CompanyProfile.IndustryType.values:
        companies = companies.filter(industry_type=industry)
    company_page = Paginator(
        companies.select_related("user").order_by("company_name", "organization", "pk"),
        12,
    ).get_page(request.GET.get("page"))
    query_params = request.GET.copy()
    query_params.pop("page", None)
    return render(request, "portal/intern/company_directory.html", {
        "companies": company_page.object_list,
        "company_page": company_page,
        "query_string": query_params.urlencode(),
        "search": search,
        "selected_industry": industry,
        "industry_choices": CompanyProfile.IndustryType.choices,
    })


@role_required(User.Role.INTERN)
@log_company_view_failures("company_detail")
def company_detail(request, company_id):
    company = get_object_or_404(
        CompanyProfile.objects.select_related("user").annotate(
            has_approved_worksite=Exists(WorksiteLocation.objects.filter(
                company_id=OuterRef("pk"),
                intern__isnull=True,
                is_active=True,
                approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
            )),
        ),
        pk=company_id,
        verified=True,
        user__is_active=True,
        user__role=User.Role.COMPANY,
        user__is_staff=False,
        user__is_superuser=False,
    )
    intern = get_object_or_404(InternProfile, user=request.user)
    if intern.placement_type == InternProfile.PlacementType.EXTERNAL:
        messages.info(request, "External placements are managed with the OJT coordinator.")
        return redirect("portal:intern_dashboard")
    applications = intern.applications.filter(company=company).select_related("assigned_worksite").order_by("-submitted_at")
    application = applications.first()
    has_accepted_application = intern.applications.filter(status=Application.Status.ACCEPTED).exists()
    has_pending_application = intern.applications.filter(
        company=company,
        status__in=(Application.Status.SUBMITTED, Application.Status.REVIEWING, Application.Status.ACCEPTED),
    ).exists()
    worksites = WorksiteLocation.objects.filter(
        company=company,
        intern__isnull=True,
        is_active=True,
        approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
    ).order_by("name", "pk")
    return render(request, "portal/intern/company_detail.html", {
        "company": company,
        "intern": intern,
        "worksites": worksites,
        "application": application,
        "has_accepted_application": has_accepted_application,
        "has_pending_application": has_pending_application,
        "application_form": ApplicationSubmissionForm(),
    })


@role_required(User.Role.INTERN)
def intern_applications(request):
    intern = get_object_or_404(InternProfile, user=request.user)
    applications = intern.applications.select_related(
        "company",
        "posting",
        "assigned_worksite",
    ).order_by("-submitted_at", "-pk")
    return render(request, "portal/intern/applications.html", {"applications": applications})


@role_required(User.Role.INTERN)
@require_POST
def apply_to_company(request, company_id):
    company = get_object_or_404(
        CompanyProfile.objects.select_related("user"),
        pk=company_id,
        verified=True,
        user__is_active=True,
        user__role=User.Role.COMPANY,
        user__is_staff=False,
        user__is_superuser=False,
    )
    intern = get_object_or_404(InternProfile, user=request.user)
    if intern.placement_type == InternProfile.PlacementType.EXTERNAL:
        messages.error(request, "External placements are managed with the OJT coordinator.")
        return redirect("portal:company_directory")
    form = ApplicationSubmissionForm(request.POST, request.FILES)
    if not form.is_valid():
        worksites = WorksiteLocation.objects.filter(
            company=company,
            intern__isnull=True,
            is_active=True,
            approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
        )
        return render(request, "portal/intern/company_detail.html", {
            "company": company,
            "worksites": worksites,
            "application": intern.applications.filter(company=company).order_by("-submitted_at").first(),
            "has_accepted_application": intern.applications.filter(status=Application.Status.ACCEPTED).exists(),
            "has_pending_application": False,
            "application_form": form,
        })

    try:
        with transaction.atomic():
            locked_intern = InternProfile.objects.select_for_update().get(pk=intern.pk)
            if Application.objects.filter(
                intern=locked_intern,
                status=Application.Status.ACCEPTED,
            ).exists():
                messages.info(request, "You already have an accepted placement awaiting activation or Admin review.")
                return redirect("portal:intern_applications")
            if Application.objects.filter(
                intern=locked_intern,
                company=company,
                status__in=(Application.Status.SUBMITTED, Application.Status.REVIEWING, Application.Status.ACCEPTED),
            ).exists():
                messages.info(request, "You already have an active application to this Company.")
                return redirect("portal:intern_applications")
            application = form.save(commit=False)
            application.intern = locked_intern
            application.company = company
            application.admin_review_required = False
            application.full_clean(validate_unique=False, validate_constraints=False)
            application.save()
    except ValidationError as error:
        if hasattr(error, "message_dict"):
            for field_name, errors in error.message_dict.items():
                form.add_error(field_name if field_name in form.fields else None, errors)
        else:
            form.add_error(None, error.messages)
        return render(request, "portal/intern/company_detail.html", {
            "company": company,
            "worksites": WorksiteLocation.objects.filter(
                company=company,
                intern__isnull=True,
                is_active=True,
                approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
            ),
            "application": None,
            "has_accepted_application": False,
            "has_pending_application": False,
            "application_form": form,
        })
    except IntegrityError:
        messages.info(request, "An active application to this Company already exists.")
        return redirect("portal:intern_applications")
    audit(request.user, "application.submitted", application)
    messages.success(request, f"Your application to {company.company_name or company.organization} was submitted.")
    return redirect("portal:intern_applications")


@role_required(User.Role.INTERN)
def postings(request):
    from ml_engine.predictors import Model3MatchPredictor

    intern = get_object_or_404(InternProfile, user=request.user)
    my_applications = list(
        intern.applications.select_related("posting__company").order_by("-submitted_at")
    )
    if intern.placement_type == InternProfile.PlacementType.EXTERNAL:
        return render(request, "portal/intern/postings.html", {
            "postings": Posting.objects.none(),
            "my_applications": my_applications,
            "application_count": len(my_applications),
            "external_placement": True,
            "search": "",
            "remote_only": False,
        })
    applied_ids = [app.posting_id for app in my_applications]
    qs = Posting.objects.filter(status=Posting.Status.PUBLISHED).exclude(
        pk__in=applied_ids,
    ).select_related("company")
    search = request.GET.get("q", "").strip()
    if search:
        qs = qs.filter(
            Q(title__icontains=search)
            | Q(description__icontains=search)
            | Q(location__icontains=search)
            | Q(company__company_name__icontains=search)
            | Q(company__organization__icontains=search)
        )
    remote_only = request.GET.get("remote") == "1"
    if remote_only:
        qs = qs.filter(remote=True)

    available = list(qs)
    course_tokens = {
        token.strip(".,()/").lower()
        for token in (intern.course or "").split()
        if len(token.strip(".,()/")) > 2 and token.strip(".,()/").lower() not in {"and", "for", "the", "with"}
    }
    predictor = Model3MatchPredictor() if course_tokens else None
    has_accepted = any(app.status == Application.Status.ACCEPTED for app in my_applications)
    for posting in available:
        posting.apply_form = ApplicationSubmissionForm()
        if predictor:
            posting_text = f"{posting.title} {posting.description}".lower()
            overlap = sum(1 for tok in course_tokens if tok in posting_text) / len(course_tokens)
            posting.course_match_percent = round(predictor.predict(overlap, overlap, 1.0 if posting.remote else 0.7) * 100)
        else:
            posting.course_match_percent = None
    return render(request, "portal/intern/postings.html", {
        "postings": available,
        "my_applications": my_applications,
        "application_count": len(my_applications),
        "external_placement": False,
        "has_accepted_placement": has_accepted,
        "search": search,
        "remote_only": remote_only,
    })


def _render_postings_with_application_form(request, intern, posting, form):
    applied_ids = intern.applications.values_list("posting_id", flat=True)
    postings = list(
        Posting.objects.filter(status=Posting.Status.PUBLISHED)
        .exclude(pk__in=applied_ids)
        .select_related("company")
    )
    if all(available_posting.pk != posting.pk for available_posting in postings):
        postings.insert(0, posting)
    for available_posting in postings:
        available_posting.apply_form = (
            form if available_posting.pk == posting.pk else ApplicationSubmissionForm()
        )
    return render(request, "portal/intern/postings.html", {
        "postings": postings,
        "application_count": len(applied_ids),
        "external_placement": False,
    })


@role_required(User.Role.INTERN)
@require_POST
def apply_to_posting(request, posting_id):
    intern = get_object_or_404(InternProfile, user=request.user)
    if intern.placement_type == InternProfile.PlacementType.EXTERNAL:
        messages.error(request, "External placements work directly with the OJT coordinator and cannot apply to Fieldwork company opportunities.")
        return redirect("portal:postings")
    if intern.applications.filter(status=Application.Status.ACCEPTED).exists():
        messages.info(request, "You already have an accepted internship placement.")
        return redirect("portal:postings")
    posting = get_object_or_404(Posting, pk=posting_id, status=Posting.Status.PUBLISHED)
    form = ApplicationSubmissionForm(request.POST, request.FILES)
    if not form.is_valid():
        return _render_postings_with_application_form(request, intern, posting, form)
    application = form.save(commit=False)
    application.intern = intern
    application.posting = posting
    try:
        application.full_clean(validate_unique=False, validate_constraints=False)
    except ValidationError as error:
        if hasattr(error, "message_dict"):
            for field_name, errors in error.message_dict.items():
                form.add_error(field_name if field_name in form.fields else None, errors)
        else:
            form.add_error(None, error.messages)
        return _render_postings_with_application_form(request, intern, posting, form)
    try:
        with transaction.atomic():
            application.save()
    except IntegrityError:
        form.add_error(None, "You have already applied for this opportunity.")
        return _render_postings_with_application_form(request, intern, posting, form)
    else:
        audit(request.user, "application.submitted", application)
        messages.success(request, "Application submitted.")
    return redirect("portal:postings")


def _coordinates(request, prefix):
    latitude = request.POST.get(f"{prefix}_latitude", "").strip()
    longitude = request.POST.get(f"{prefix}_longitude", "").strip()
    if not latitude or not longitude:
        return None, None
    try:
        latitude_value, longitude_value = Decimal(latitude), Decimal(longitude)
    except InvalidOperation:
        return None, None
    if not latitude_value.is_finite() or not longitude_value.is_finite():
        return None, None
    if not Decimal("-90") <= latitude_value <= Decimal("90") or not Decimal("-180") <= longitude_value <= Decimal("180"):
        return None, None
    return latitude_value, longitude_value


def _reported_accuracy_meters(request, prefix):
    accuracy = request.POST.get(f"{prefix}_accuracy_meters", "").strip()
    if not accuracy:
        return None
    try:
        accuracy_value = Decimal(accuracy)
    except InvalidOperation:
        return None
    if not accuracy_value.is_finite() or accuracy_value <= 0:
        return None
    return accuracy_value


def _log_face_image_diagnostics(image, *, intern_id, endpoint, face_count=None):
    if not getattr(settings, "FACE_CAPTURE_DIAGNOSTICS", False):
        return

    image_array = np.asarray(image)
    LOGGER.warning(
        "Face image diagnostics: endpoint=%s intern_id=%s image_type=%s mode=%s "
        "size=%s array_shape=%s array_dtype=%s array_empty=%s face_count=%s",
        endpoint,
        intern_id,
        type(image).__name__,
        image.mode,
        image.size,
        image_array.shape,
        image_array.dtype,
        image_array.size == 0,
        face_count if face_count is not None else "not_run",
    )


def _worksites_for_attendance(intern):
    locations = WorksiteLocation.objects.filter(
        is_active=True,
        approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
        latitude__gte=-90,
        latitude__lte=90,
        longitude__gte=-180,
        longitude__lte=180,
    ).select_related("company", "application__company", "application__posting")
    active_application = Application.objects.active_placements().filter(
        intern=intern,
    ).select_related("company", "assigned_worksite").order_by(
        "-placement_verified_at", "-submitted_at", "-pk",
    ).first()
    if active_application:
        if active_application.assigned_worksite_id:
            assigned = locations.filter(
                pk=active_application.assigned_worksite_id,
                company_id=active_application.company_id,
                intern__isnull=True,
            )
            if assigned.exists():
                return assigned[:1]
        company_site = locations.filter(
            company_id=active_application.company_id,
            intern__isnull=True,
        ).order_by("created_at", "pk").first()
        if company_site:
            return locations.filter(pk=company_site.pk)[:1]
        eligible_intern_worksites = locations.filter(
            intern=intern,
            company__isnull=True,
        ).filter(
            Q(application__isnull=True) | Q(application__intern=intern),
        ).order_by("-reviewed_at", "-created_at", "-pk")
        candidates = list(eligible_intern_worksites[:2])
        return locations.filter(pk=candidates[0].pk) if len(candidates) == 1 else locations.none()
    if Application.objects.filter(intern=intern, status=Application.Status.ACCEPTED).exists():
        if intern.placement_type == InternProfile.PlacementType.EXTERNAL:
            return locations.none()
    if intern.placement_type == InternProfile.PlacementType.EXTERNAL:
        return locations.filter(
            company__isnull=True,
            intern=intern,
            application__isnull=True,
        ).order_by("-reviewed_at", "-created_at", "-pk")[:1]
    if intern.placement_type == InternProfile.PlacementType.PLATFORM:
        eligible_intern_worksites = locations.filter(
            company__isnull=True,
            intern=intern,
        ).filter(
            Q(application__isnull=True) | Q(application__intern=intern),
        ).order_by("-reviewed_at", "-created_at", "-pk")
        candidates = list(eligible_intern_worksites[:2])
        return locations.filter(pk=candidates[0].pk) if len(candidates) == 1 else locations.none()
    return locations.none()


def _assign_company_worksite_to_application(application, worksite=None):
    """Reference the current approved Company worksite without copying data."""
    if not application.placement_approved:
        return None
    if application.assigned_worksite_id:
        current = application.assigned_worksite
        if (
            current.company_id == application.company_id
            and current.intern_id is None
            and current.is_active
            and current.approval_status == WorksiteLocation.ApprovalStatus.APPROVED
        ):
            return current
    if worksite is None:
        worksite = WorksiteLocation.objects.filter(
            company=application.company,
            intern__isnull=True,
            is_active=True,
            approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
        ).order_by("created_at", "pk").first()
    if (
        worksite is None
        or worksite.company_id != application.company_id
        or worksite.intern_id is not None
        or not worksite.is_active
        or worksite.approval_status != WorksiteLocation.ApprovalStatus.APPROVED
    ):
        return None
    application.assigned_worksite = worksite
    application.save(update_fields=("assigned_worksite", "updated_at"))
    return worksite


def _associate_approved_intern_worksite(application):
    if (
        not application.placement_approved
        or application.intern.placement_type != InternProfile.PlacementType.PLATFORM
    ):
        return None
    candidates = list(
        WorksiteLocation.objects.select_for_update().filter(
            intern_id=application.intern_id,
            company__isnull=True,
            application__isnull=True,
            is_active=True,
            approval_status=WorksiteLocation.ApprovalStatus.APPROVED,
        ).order_by("-reviewed_at", "-created_at", "-pk")[:2]
    )
    if len(candidates) != 1:
        return None
    worksite = candidates[0]
    worksite.application = application
    worksite.save(update_fields=("application",))
    return worksite


def _assign_new_company_worksite_to_existing_placements(worksite):
    if (
        worksite.company_id is None
        or worksite.intern_id is not None
        or not worksite.is_active
        or worksite.approval_status != WorksiteLocation.ApprovalStatus.APPROVED
    ):
        return 0
    assigned_count = 0
    application_ids = Application.objects.active_placements().filter(
        company_id=worksite.company_id,
    ).filter(
        Q(assigned_worksite__isnull=True)
        | Q(assigned_worksite__is_active=False)
        | ~Q(assigned_worksite__approval_status=WorksiteLocation.ApprovalStatus.APPROVED)
        | ~Q(assigned_worksite__company_id=worksite.company_id)
    ).values_list("pk", "intern_id")
    for application_id, intern_id in application_ids.iterator():
        with transaction.atomic():
            InternProfile.objects.select_for_update().get(pk=intern_id)
            application = Application.objects.select_for_update().select_related(
                "company", "intern"
            ).filter(pk=application_id).first()
            if application and _assign_company_worksite_to_application(application, worksite):
                assigned_count += 1
    return assigned_count


def _attendance_location_status(worksites, latitude, longitude, accuracy_meters=None):
    if latitude is None or longitude is None:
        return AttendanceFaceCapture.LocationStatus.UNAVAILABLE, None, None
    try:
        lat_val = float(latitude)
        lon_val = float(longitude)
    except (TypeError, ValueError, OverflowError):
        return AttendanceFaceCapture.LocationStatus.UNAVAILABLE, None, None
    if (
        not np.isfinite(lat_val)
        or not np.isfinite(lon_val)
        or not (-90.0 <= lat_val <= 90.0)
        or not (-180.0 <= lon_val <= 180.0)
    ):
        return AttendanceFaceCapture.LocationStatus.UNAVAILABLE, None, None

    distances = []
    for worksite in worksites:
        distance_meters = haversine_distance_meters(
            lat_val,
            lon_val,
            worksite.latitude,
            worksite.longitude,
        )
        # The attendance geofence is fixed at 100 m. Worksite submission accuracy
        # and client supplied values are diagnostic only.
        allowed_radius_meters = 100
        within_location = distance_meters <= allowed_radius_meters
        distances.append((distance_meters, allowed_radius_meters, within_location))

    if not distances:
        return AttendanceFaceCapture.LocationStatus.UNAVAILABLE, None, None

    eligible_sites = [entry for entry in distances if entry[2]]
    distance_meters, radius_meters, within_location = min(
        eligible_sites or distances,
        key=lambda entry: entry[0],
    )
    if within_location:
        location_status = AttendanceFaceCapture.LocationStatus.INSIDE
    else:
        location_status = AttendanceFaceCapture.LocationStatus.OUTSIDE
    return location_status, round(distance_meters, 2), radius_meters


def _attendance_location_message(location_status, allowed_radius_meters, latitude, longitude, accuracy_meters):
    radius = allowed_radius_meters or 100
    if location_status == AttendanceFaceCapture.LocationStatus.INSIDE:
        return "You're within the approved worksite area. Location verified."
    if location_status == AttendanceFaceCapture.LocationStatus.OUTSIDE:
        return "You're outside the approved 100-meter worksite area. Move closer to your assigned worksite to continue."
    return "Unable to access your location. Please enable location permission and try again."


def _location_fields(action):
    prefix = "clock_in" if action == "clock_in" else "clock_out"
    return {
        "timestamp": prefix,
        "latitude": f"{prefix}_latitude",
        "longitude": f"{prefix}_longitude",
        "within_location": f"{prefix}_within_location",
        "distance": f"{prefix}_distance_meters",
        "allowed_radius": f"{prefix}_allowed_radius_meters",
        "reason": f"{prefix}_location_reason",
        "face_status": f"{prefix}_face_status",
        "face_score": f"{prefix}_face_score",
        "approval": "time_in_approved" if action == "clock_in" else "time_out_approved",
    }


def _distance_decimal(distance_meters):
    return Decimal(str(distance_meters)).quantize(Decimal("0.01")) if distance_meters is not None else None


def _accuracy_decimal(accuracy_meters):
    if accuracy_meters is None or accuracy_meters >= Decimal("1000000000"):
        return None
    try:
        return accuracy_meters.quantize(Decimal("0.1"))
    except InvalidOperation:
        return None


def _attendance_face_check(request, intern, *, retain_image=True):
    enrollment = FaceEnrollment.objects.filter(intern=intern).first()
    if enrollment is None:
        return AttendanceLog.FaceCheckStatus.NOT_ENROLLED, None, None
    if enrollment.consent_text_version != FACE_CONSENT_VERSION:
        return AttendanceLog.FaceCheckStatus.CONSENT_REQUIRED, None, None

    image_data = request.POST.get("face_image", "").strip()
    if not image_data:
        return AttendanceLog.FaceCheckStatus.NOT_CAPTURED, None, None

    try:
        image = decode_camera_image(image_data)
    except FaceCaptureError as exc:
        LOGGER.warning("Could not read face image for intern %s: %s", intern.pk, exc)
        return AttendanceLog.FaceCheckStatus.ERROR, None, None

    _log_face_image_diagnostics(image, intern_id=intern.pk, endpoint="attendance")

    encrypted_image = None
    if retain_image:
        try:
            encrypted_image = encrypt_face_capture(encode_camera_image(image))
        except (FaceCaptureError, FaceModelError):
            LOGGER.exception("Could not retain face capture for intern %s.", intern.pk)
            return AttendanceLog.FaceCheckStatus.ERROR, None, None

    try:
        result = compare_face_embedding(image, enrollment.encrypted_embedding)
    except FaceImageError as exc:
        LOGGER.info("Face check unavailable for intern %s: %s", intern.pk, exc)
        return AttendanceLog.FaceCheckStatus.UNAVAILABLE, None, encrypted_image
    except FaceModelError:
        LOGGER.exception("Face check failed for intern %s.", intern.pk)
        return AttendanceLog.FaceCheckStatus.ERROR, None, encrypted_image

    return result["status"], result["similarity"], encrypted_image


def _attendance_face_verification_token(
    intern,
    action,
    image_data,
    similarity,
    *,
    face_status=AttendanceLog.FaceCheckStatus.MATCHED,
):
    return dumps(
        {
            "intern_id": intern.pk,
            "action": action,
            "image_sha256": hashlib.sha256(image_data.encode("utf-8")).hexdigest(),
            "similarity": float(similarity),
            "face_status": face_status,
        },
        salt="portal.attendance-face-verification.v1",
    )


def _validated_attendance_face_token(token, intern, action, image_data):
    try:
        payload = loads(
            token,
            salt="portal.attendance-face-verification.v1",
            max_age=120,
        )
    except (BadSignature, SignatureExpired):
        return None

    image_hash = hashlib.sha256(image_data.encode("utf-8")).hexdigest()
    if (
        payload.get("intern_id") != intern.pk
        or payload.get("action") != action
        or payload.get("image_sha256") != image_hash
    ):
        return None
    try:
        similarity = float(payload["similarity"])
    except (KeyError, TypeError, ValueError):
        return None
    face_status = payload.get("face_status", AttendanceLog.FaceCheckStatus.MATCHED)
    is_automatic_match = (
        face_status == AttendanceLog.FaceCheckStatus.MATCHED
        and similarity >= COSINE_MATCH_THRESHOLD
    )
    is_review_match = (
        face_status == AttendanceLog.FaceCheckStatus.NEAR_MATCH
        and max(0.0, COSINE_MATCH_THRESHOLD - COSINE_NEAR_MATCH_MARGIN) <= similarity < COSINE_MATCH_THRESHOLD
    )
    if not np.isfinite(similarity) or not (is_automatic_match or is_review_match):
        return None
    return face_status, similarity


def _face_check_feedback(face_status):
    if face_status == AttendanceLog.FaceCheckStatus.MATCHED:
        return {
            "quality": "good",
            "label": "Good — face match candidate",
            "message": "One face was detected and it matches the enrolled reference.",
        }
    if face_status == AttendanceLog.FaceCheckStatus.NOT_MATCHED:
        return {
            "quality": "poor",
            "label": "Face verification failed",
            "message": "Face verification failed. The captured face does not match your registered profile.",
        }
    if face_status == AttendanceLog.FaceCheckStatus.NEAR_MATCH:
        return {
            "quality": "needs_review",
            "label": "Near Match — Admin review required",
            "message": "Your face was close to the enrolled reference but did not meet the automatic verification threshold. This attempt will remain pending until reviewed; it is not approved attendance.",
        }
    messages_by_status = {
        AttendanceLog.FaceCheckStatus.NOT_CAPTURED: "No camera frame was captured.",
        AttendanceLog.FaceCheckStatus.NOT_ENROLLED: "There is no enrolled face reference for your account.",
        AttendanceLog.FaceCheckStatus.CONSENT_REQUIRED: "Your face enrollment needs to be updated before face matching can run.",
        AttendanceLog.FaceCheckStatus.UNAVAILABLE: "The frame did not contain exactly one alignable face.",
        AttendanceLog.FaceCheckStatus.ERROR: "The camera frame or face-recognition service could not be processed.",
    }
    return {
        "quality": "poor",
        "label": "Poor capture — retake recommended",
        "message": messages_by_status.get(
            face_status,
            "The face could not be checked. Retake the frame before recording attendance.",
        ),
    }


def _attendance_face_rejection_message(face_status):
    messages_by_status = {
        AttendanceLog.FaceCheckStatus.NOT_CAPTURED: "Capture a face frame before recording attendance.",
        AttendanceLog.FaceCheckStatus.NOT_ENROLLED: "Enroll your face before recording attendance.",
        AttendanceLog.FaceCheckStatus.CONSENT_REQUIRED: "Update your face enrollment and consent before recording attendance.",
        AttendanceLog.FaceCheckStatus.NOT_MATCHED: "Face verification failed. Face does not match your registered profile.",
        AttendanceLog.FaceCheckStatus.UNAVAILABLE: "The frame must contain exactly one clearly visible face. Retake it and try again.",
        AttendanceLog.FaceCheckStatus.ERROR: "The face frame could not be verified. Retake it or try again later.",
    }
    return messages_by_status.get(face_status, "Face verification is required before recording attendance.")


@intern_api_required()
def attendance_face_preview(request):
    action = request.POST.get("action")
    if action not in {"clock_in", "clock_out"}:
        return JsonResponse({"error": "Unknown attendance action."}, status=400)

    intern = InternProfile.objects.get(user=request.user)
    today = timezone.localdate()
    active_log = _active_attendance_log(intern)
    log = active_log or AttendanceLog.objects.filter(intern=intern, work_date=today).first()
    worksites = list(_worksites_for_attendance(intern))
    if not worksites:
        return JsonResponse(
            {"error": "No approved OJT worksite has been assigned yet. Please wait for Admin approval or contact the Admin."},
            status=409,
        )
    latitude, longitude = _coordinates(request, action)
    accuracy_meters = _reported_accuracy_meters(request, action)
    location_status, distance_meters, allowed_radius_meters = _attendance_location_status(
        worksites,
        latitude,
        longitude,
        accuracy_meters,
    )
    if action == "clock_out" and (not active_log or not active_log.time_in_approved):
        return JsonResponse({"error": "Time-in must be approved before time-out."}, status=400)
    if action == "clock_in" and active_log:
        return JsonResponse({"error": "You already have an active attendance session. Record time out before starting another."}, status=409)

    event = AttendanceFaceCapture.Event.TIME_IN if action == "clock_in" else AttendanceFaceCapture.Event.TIME_OUT
    if log and (
        getattr(log, "clock_in" if action == "clock_in" else "clock_out")
        or log.face_captures.filter(
            event=event,
            review_status=AttendanceFaceCapture.ReviewStatus.PENDING,
        ).exists()
    ):
        return JsonResponse({"error": "This attendance event is already recorded or awaiting review."}, status=409)

    face_status, face_score, _ = _attendance_face_check(request, intern, retain_image=False)
    is_near_match = face_status == AttendanceLog.FaceCheckStatus.NEAR_MATCH
    if face_status != AttendanceLog.FaceCheckStatus.MATCHED and not is_near_match:
        status_code = (
            503
            if face_status == AttendanceLog.FaceCheckStatus.ERROR
            else 403
            if face_status in {
                AttendanceLog.FaceCheckStatus.NOT_ENROLLED,
                AttendanceLog.FaceCheckStatus.CONSENT_REQUIRED,
                AttendanceLog.FaceCheckStatus.NOT_MATCHED,
            }
            else 400
        )
        return JsonResponse(
            {"error": _attendance_face_rejection_message(face_status), "face_status": face_status},
            status=status_code,
        )
    verification_token = _attendance_face_verification_token(
        intern,
        action,
        request.POST.get("face_image", "").strip(),
        face_score,
        face_status=face_status,
    )
    primary_worksite = worksites[0]
    return JsonResponse({
        **_face_check_feedback(face_status),
        "face_status": face_status,
        **(
            {"similarity": face_score}
            if settings.FACE_CAPTURE_DIAGNOSTICS
            else {}
        ),
        "verification_token": verification_token,
        "worksite_name": primary_worksite.name,
        "worksite_address": primary_worksite.address,
        "location_status": location_status,
        "location_uncertain": location_status == AttendanceFaceCapture.LocationStatus.UNCERTAIN,
        "location_message": _attendance_location_message(
            location_status,
            allowed_radius_meters,
            latitude,
            longitude,
            accuracy_meters,
        ),
        "distance_meters": distance_meters,
        "allowed_radius_meters": allowed_radius_meters,
        "accuracy_meters": float(accuracy_meters) if accuracy_meters is not None else None,
        "location_requires_reason": location_status != AttendanceFaceCapture.LocationStatus.INSIDE,
    })


@intern_api_required()
def face_detection_preview(request):
    try:
        image = decode_camera_image(request.POST.get("face_image", ""))
    except FaceCaptureError as exc:
        return JsonResponse({"face_count": 0, "error": str(exc)}, status=400)
    try:
        candidates = inspect_face_candidates(image)
    except (FileNotFoundError, FaceModelError, ImportError, OSError, RuntimeError, TypeError, ValueError):
        _log_face_image_diagnostics(image, intern_id=request.user.pk, endpoint="face_detection")
        LOGGER.exception("Live face detection failed for intern %s.", request.user.pk)
        return JsonResponse(
            {"face_count": 0, "error": "The face-detection models are unavailable. Try again shortly."},
            status=503,
        )
    _log_face_image_diagnostics(
        image,
        intern_id=request.user.pk,
        endpoint="face_detection",
        face_count=len(candidates),
    )
    return JsonResponse({
        "face_count": len(candidates),
        "face_detected": bool(candidates),
        "detections": candidates,
        "image_width": image.width,
        "image_height": image.height,
    })


@intern_api_required()
def face_enrollment_preview(request):
    try:
        image = decode_camera_image(request.POST.get("face_image", ""))
        face_embedding = create_face_embedding(image)
    except (FaceCaptureError, FaceImageError) as exc:
        return JsonResponse({
            "quality": "poor",
            "identity_status": "not_checked",
            "label": "Position Your Face",
            "message": str(exc),
        })
    except FaceModelError:
        LOGGER.exception("Face enrollment preview failed for intern %s.", request.user.pk)
        return JsonResponse({
            "quality": "poor",
            "identity_status": "not_checked",
            "label": "Face recognition unavailable",
            "message": "The face-recognition models could not process this image. Retake it or try again later.",
        }, status=503)
    enrollment = FaceEnrollment.objects.filter(intern__user=request.user).first()
    if enrollment:
        try:
            similarity = cosine_similarity(
                face_embedding,
                decrypt_embedding(enrollment.encrypted_embedding),
            )
        except FaceModelError:
            LOGGER.exception("Face re-enrollment preview comparison failed for intern %s.", request.user.pk)
            return JsonResponse({
                "quality": "poor",
                "identity_status": "unavailable",
                "label": "Face check unavailable",
                "message": "Your face could not be compared with the current enrollment. Retake the image or try again later.",
            }, status=503)
        if similarity < COSINE_MATCH_THRESHOLD:
            return JsonResponse({
                "quality": "poor",
                "identity_status": "not_matched",
                "label": "Face Not Matched",
                "message": "This face does not match your current enrollment. Try again with your own face.",
                **(
                    {"similarity": round(similarity, 4)}
                    if settings.FACE_CAPTURE_DIAGNOSTICS
                    else {}
                ),
            })
        return JsonResponse({
            "quality": "good",
            "identity_status": "matched",
            "label": "Face Matched",
            "message": "Your face matches the current enrollment. Review the preview and submit it for Admin review.",
            **(
                {"similarity": round(similarity, 4)}
                if settings.FACE_CAPTURE_DIAGNOSTICS
                else {}
            ),
        })
    return JsonResponse({
        "quality": "good",
        "identity_status": "not_required",
        "label": "Captured Successfully",
        "message": "Image quality passed. No previous face reference exists, so identity matching was not performed. Submit this enrollment for Admin review.",
    })


def _active_attendance_log(intern, *, for_update=False):
    logs = AttendanceLog.objects.filter(
        intern=intern,
        clock_in__isnull=False,
        clock_out__isnull=True,
    ).order_by("-clock_in", "-pk")
    if for_update:
        logs = logs.select_for_update()
    return logs.first()


@role_required(User.Role.INTERN)
def attendance(request):
    intern = get_object_or_404(InternProfile, user=request.user)
    worksite_locations = _worksites_for_attendance(intern)
    today = timezone.localdate()
    if request.method == "POST":
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

        def attendance_response(
            message,
            *,
            status_code=400,
            code=None,
            success=False,
            attendance_status=None,
            face_status=None,
            level="error",
        ):
            if is_ajax:
                payload = {"success": success}
                payload["message" if success else "error"] = message
                if code:
                    payload["code"] = code
                if attendance_status:
                    payload["attendance_status"] = attendance_status
                if face_status:
                    payload["face_status"] = face_status
                return JsonResponse(payload, status=status_code)
            getattr(messages, level)(request, message)
            return redirect("portal:attendance")

        action = request.POST.get("action")
        if action not in {"clock_in", "clock_out"}:
            if is_ajax:
                return attendance_response("Unknown attendance action.", code="invalid_action")
            return HttpResponseBadRequest("Unknown attendance action.")
        active_log = _active_attendance_log(intern)
        if action == "clock_in" and active_log:
            return attendance_response(
                "You already have an active attendance session. Record time out before starting another.",
                code="active_session_exists",
                status_code=409,
                level="info",
            )
        if action == "clock_out":
            if not active_log:
                completed_today = AttendanceLog.objects.filter(intern=intern, work_date=today).first()
                if completed_today and completed_today.clock_out:
                    return attendance_response(
                        "You have already recorded time out today.",
                        code="already_recorded",
                        status_code=409,
                        level="info",
                    )
                if completed_today and completed_today.face_captures.filter(
                    event=AttendanceFaceCapture.Event.TIME_OUT,
                    review_status=AttendanceFaceCapture.ReviewStatus.PENDING,
                ).exists():
                    return attendance_response(
                        "This attendance event is already waiting for company/admin review.",
                        code="already_pending",
                        status_code=409,
                        level="info",
                    )
                return attendance_response(
                    "Record time in before recording time out.",
                    code="time_in_required",
                )
            if not active_log.time_in_approved:
                return attendance_response(
                    "Your time-in must be approved by the company/admin before you can time out.",
                    code="time_in_pending",
                    status_code=409,
                )
        if not worksite_locations.exists():
            return attendance_response(
                "No approved OJT worksite has been assigned yet. Please wait for Admin approval or contact the Admin.",
                code="worksite_required",
                status_code=409,
            )
        latitude, longitude = _coordinates(request, action)
        accuracy_meters = _reported_accuracy_meters(request, action)
        location_status, distance_meters, allowed_radius_meters = _attendance_location_status(
            worksite_locations,
            latitude,
            longitude,
            accuracy_meters,
        )
        if location_status != AttendanceFaceCapture.LocationStatus.INSIDE:
            return attendance_response(
                _attendance_location_message(location_status, allowed_radius_meters, latitude, longitude, accuracy_meters),
                code="location_not_verified",
            )
        location_reason = ""
        event = AttendanceFaceCapture.Event.TIME_IN if action == "clock_in" else AttendanceFaceCapture.Event.TIME_OUT
        existing_log = active_log or AttendanceLog.objects.filter(intern=intern, work_date=today).first()
        if existing_log and existing_log.face_captures.filter(
            event=event,
            review_status=AttendanceFaceCapture.ReviewStatus.PENDING,
        ).exists():
            return attendance_response(
                "This attendance event is already waiting for company/admin review.",
                code="already_pending",
                status_code=409,
                level="info",
            )
        verification_token = request.POST.get("face_verification_token", "").strip()
        if verification_token:
            face_image_data = request.POST.get("face_image", "").strip()
            validated_face = _validated_attendance_face_token(
                verification_token,
                intern,
                action,
                face_image_data,
            )
            if validated_face is None:
                return attendance_response(
                    "Face verification expired or changed. Please verify your face again.",
                    code="face_verification_expired",
                    status_code=403,
                )
            try:
                verified_image = decode_camera_image(face_image_data)
                encrypted_image = encrypt_face_capture(encode_camera_image(verified_image))
            except (FaceCaptureError, FaceModelError):
                LOGGER.exception("Could not retain verified attendance capture for intern %s.", intern.pk)
                return attendance_response(
                    "The verified camera frame could not be saved. Please try again.",
                    code="face_capture_unavailable",
                    status_code=422,
                )
            face_status, face_score = validated_face
        else:
            face_status, face_score, encrypted_image = _attendance_face_check(request, intern)
        if face_status not in {
            AttendanceLog.FaceCheckStatus.MATCHED,
            AttendanceLog.FaceCheckStatus.NEAR_MATCH,
        }:
            face_response_code = (
                503
                if face_status == AttendanceLog.FaceCheckStatus.ERROR
                else 403
                if face_status in {
                    AttendanceLog.FaceCheckStatus.NOT_MATCHED,
                    AttendanceLog.FaceCheckStatus.NOT_ENROLLED,
                    AttendanceLog.FaceCheckStatus.CONSENT_REQUIRED,
                }
                else 422
            )
            return attendance_response(
                _attendance_face_rejection_message(face_status),
                code="face_verification_failed",
                status_code=face_response_code,
                face_status=face_status,
            )

        captured_at = timezone.now()
        attendance_status = "pending_review"
        try:
            with transaction.atomic():
                if action == "clock_out":
                    log = _active_attendance_log(intern, for_update=True)
                    if not log:
                        messages.error(request, "Record time in before recording time out.")
                        return redirect("portal:attendance")
                    if not log.time_in_approved:
                        messages.error(request, "Your time-in must be approved by the company/admin before you can time out.")
                        return redirect("portal:attendance")
                else:
                    if _active_attendance_log(intern, for_update=True):
                        return attendance_response(
                            "You already have an active attendance session. Record time out before starting another.",
                            code="active_session_exists",
                            status_code=409,
                            level="info",
                        )
                    log, _ = AttendanceLog.objects.select_for_update().get_or_create(intern=intern, work_date=today)
                fields = _location_fields(action)
                if log.face_captures.filter(
                    event=event,
                    review_status=AttendanceFaceCapture.ReviewStatus.PENDING,
                ).exists():
                    return attendance_response(
                        "This attendance event is already waiting for company/admin review.",
                        code="already_pending",
                        status_code=409,
                        level="info",
                    )
                if getattr(log, fields["timestamp"]):
                    return attendance_response(
                        f"You have already recorded {event.replace('_', ' ')} today.",
                        code="already_recorded",
                        status_code=409,
                        level="info",
                    )

                automatically_approved = (
                    face_status == AttendanceLog.FaceCheckStatus.MATCHED
                    and location_status == AttendanceFaceCapture.LocationStatus.INSIDE
                )
                attendance_status = "approved" if automatically_approved else "pending_review"
                review_status = (
                    AttendanceFaceCapture.ReviewStatus.NOT_REQUIRED
                    if automatically_approved
                    else AttendanceFaceCapture.ReviewStatus.PENDING
                )
                capture = AttendanceFaceCapture.objects.create(
                    attendance_log=log,
                    event=event,
                    face_status=face_status,
                    face_score=face_score,
                    encrypted_image=encrypted_image,
                    captured_at=captured_at,
                    latitude=latitude,
                    longitude=longitude,
                    accuracy_meters=_accuracy_decimal(accuracy_meters),
                    location_status=location_status,
                    distance_meters=_distance_decimal(distance_meters),
                    allowed_radius_meters=allowed_radius_meters,
                    location_reason=location_reason,
                    review_status=review_status,
                )
                setattr(log, fields["face_status"], face_status)
                setattr(log, fields["face_score"], face_score)
                setattr(log, fields["latitude"], latitude)
                setattr(log, fields["longitude"], longitude)
                setattr(
                    log,
                    fields["within_location"],
                    location_status == AttendanceFaceCapture.LocationStatus.INSIDE,
                )
                setattr(log, fields["distance"], _distance_decimal(distance_meters))
                setattr(log, fields["allowed_radius"], allowed_radius_meters)
                setattr(log, fields["reason"], location_reason)
                setattr(log, fields["approval"], automatically_approved)
                log.notes = request.POST.get("notes", "").strip()[:255] or log.notes
                if face_status in {
                    AttendanceLog.FaceCheckStatus.MATCHED,
                    AttendanceLog.FaceCheckStatus.NEAR_MATCH,
                }:
                    setattr(log, fields["timestamp"], captured_at)
                update_fields = [
                    fields["face_status"],
                    fields["face_score"],
                    "notes",
                    fields["latitude"],
                    fields["longitude"],
                    fields["within_location"],
                    fields["distance"],
                    fields["allowed_radius"],
                    fields["reason"],
                    fields["approval"],
                ]
                if face_status in {
                    AttendanceLog.FaceCheckStatus.MATCHED,
                    AttendanceLog.FaceCheckStatus.NEAR_MATCH,
                }:
                    update_fields.append(fields["timestamp"])
                log.save(update_fields=update_fields)
                if automatically_approved:
                    audit(
                        request.user,
                        "attendance.clocked_in" if action == "clock_in" else "attendance.clocked_out",
                        log,
                        capture_id=capture.pk,
                    )
                    if not is_ajax:
                        messages.success(
                            request,
                            f"Face verified and {event.replace('_', ' ')} approved within the assigned worksite.",
                        )
                elif location_status != AttendanceFaceCapture.LocationStatus.INSIDE:
                    audit(
                        request.user,
                        "attendance.location_review_requested",
                        log,
                        event=event,
                        capture_id=capture.pk,
                        location_status=location_status,
                    )
                    if not is_ajax:
                        messages.warning(
                            request,
                            f"{event.replace('_', ' ').title()} was submitted with a location exception and is awaiting supervisor review.",
                        )
                elif face_status == AttendanceLog.FaceCheckStatus.NEAR_MATCH:
                    audit(
                        request.user,
                        "attendance.face_near_match_review_requested",
                        log,
                        event=event,
                        capture_id=capture.pk,
                    )
                    if not is_ajax:
                        messages.warning(
                            request,
                            f"{event.replace('_', ' ').title()} was recorded as a face near-match and is awaiting Admin review.",
                        )
        except IntegrityError:
            if is_ajax:
                return attendance_response(
                    "Today's attendance record was already created. Refresh and try again.",
                    code="already_recorded",
                    status_code=409,
                    level="info",
                )
            messages.info(request, "Today's attendance record was already created. Refresh and try again.")
        if is_ajax:
            if attendance_status == "approved":
                message = f"Face verified and {event.replace('_', ' ')} approved within the assigned worksite."
            else:
                message = (
                    f"{event.replace('_', ' ').title()} was submitted as a face near-match and is awaiting Admin review."
                    if face_status == AttendanceLog.FaceCheckStatus.NEAR_MATCH
                    else
                    f"{event.replace('_', ' ').title()} was submitted with a location exception "
                    "and is awaiting supervisor review."
                )
            return attendance_response(
                message,
                status_code=200,
                success=True,
                attendance_status=attendance_status,
                face_status=face_status,
            )
        return redirect("portal:attendance")

    today_log = _active_attendance_log(intern) or AttendanceLog.objects.filter(intern=intern, work_date=today).first()
    worksite_rows = list(worksite_locations)
    primary_worksite = worksite_rows[0] if worksite_rows else None
    assigned_company_name = ""
    if primary_worksite:
        if primary_worksite.company_id:
            company = primary_worksite.company
            assigned_company_name = company.company_name or company.organization
        elif primary_worksite.application_id:
            company = primary_worksite.application.company
            assigned_company_name = company.company_name or company.organization
        elif intern.placement_type == InternProfile.PlacementType.EXTERNAL:
            assigned_company_name = intern.external_host or ""
    face_enrollment = FaceEnrollment.objects.filter(intern=intern).first()
    face_enrollment_current = (
        face_enrollment is not None
        and face_enrollment.consent_text_version == FACE_CONSENT_VERSION
    )
    latest_face_submission = intern.face_enrollment_submissions.first()
    if face_enrollment_current:
        face_readiness_status = "Face Ready"
        face_readiness_message = "Your approved face enrollment and consent are current."
    elif face_enrollment is not None:
        face_readiness_status = "Update face consent"
        face_readiness_message = (
            "Your existing face enrollment uses outdated consent. Request an authorized re-enrollment "
            "and wait for Admin approval before using attendance."
        )
    elif latest_face_submission and latest_face_submission.status == FaceEnrollmentSubmission.Status.PENDING:
        face_readiness_status = "Face enrollment pending Admin review"
        face_readiness_message = "Your face enrollment is awaiting Admin approval."
    else:
        face_readiness_status = "Face enrollment needed"
        face_readiness_message = "Complete face enrollment and wait for Admin approval before using attendance."
    dtr_context = _dtr_breakdown_context(intern, request.GET.get("period", "all"))
    pending_face_events = set()
    if today_log:
        pending_face_events = set(
            today_log.face_captures.filter(
                review_status=AttendanceFaceCapture.ReviewStatus.PENDING,
            ).values_list("event", flat=True)
        )
    return render(request, "portal/intern/attendance.html", {
        "today_log": today_log,
        "today": today,
        "location_enrolled": bool(worksite_rows),
        "worksite_readiness": _worksite_readiness(intern, worksite_rows),
        "worksite_locations": worksite_rows,
        "primary_worksite": primary_worksite,
        "assigned_company_name": assigned_company_name,
        "gps_max_accuracy_meters": settings.GPS_MAX_ACCURACY_METERS,
        "attendance_worksites_json": [
            {
                "name": worksite.name,
                "latitude": float(worksite.latitude),
                "longitude": float(worksite.longitude),
                "radius_meters": 100,
            }
            for worksite in worksite_rows
        ],
        "face_ready": face_enrollment_current,
        "face_readiness_status": face_readiness_status,
        "face_readiness_message": face_readiness_message,
        "face_capture_diagnostics": settings.FACE_CAPTURE_DIAGNOSTICS,
        "pending_worksite_request": intern.attendance_worksites.filter(
            approval_status=WorksiteLocation.ApprovalStatus.PENDING,
        ).first(),
        "pending_face_events": pending_face_events,
        **dtr_context,
    })


@admin_required
@require_POST
def coordinator_face_enrollment_preview(request):
    """Validate a captured face before enabling the enrollment submission."""
    try:
        image = decode_camera_image(request.POST.get("face_image", ""))
        create_face_embedding(image)
    except (FaceCaptureError, FaceImageError) as exc:
        return JsonResponse({"valid": False, "message": str(exc)}, status=400)
    except FaceModelError:
        LOGGER.exception("Face enrollment preview failed for coordinator %s.", request.user.pk)
        return JsonResponse({
            "valid": False,
            "message": "The face-recognition models could not process this image. Retake it or try again later.",
        }, status=503)
    return JsonResponse({"valid": True, "message": "A face was detected and the image passed enrollment checks."})


@admin_required
def coordinator_face_enrollment(request):
    interns_base = _intern_profiles_base().select_related("user")
    if request.method == "POST":
        action = request.POST.get("action")
        intern = interns_base.filter(pk=request.POST.get("intern_id")).first()
        if not intern:
            messages.error(request, "Choose a valid intern before submitting face enrollment.")
            return redirect("portal:coordinator_face_enrollment")
        if action == "delete":
            _delete_intern_face_enrollment(request, intern)
            return redirect("portal:coordinator_face_enrollment")
        if action != "enroll":
            return HttpResponseBadRequest("Unknown face-enrollment action.")
        if FaceEnrollmentSubmission.objects.filter(
            intern=intern,
            status=FaceEnrollmentSubmission.Status.PENDING,
        ).exists():
            return HttpResponseBadRequest("Review the Intern's pending submission before enrolling a replacement.")
        if request.POST.get("consent_confirmed") != "on":
            messages.error(request, "Confirm that the intern gave informed consent before enrolling.")
            return redirect("portal:coordinator_face_enrollment")

        face_image_data = request.POST.get("face_image", "").strip()
        if not face_image_data:
            messages.error(request, "Capture a face photo before saving enrollment.")
            return redirect("portal:coordinator_face_enrollment")

        try:
            image = decode_camera_image(face_image_data)
            embedding = encrypt_embedding(create_face_embedding(image))
        except (FaceCaptureError, FaceImageError) as exc:
            messages.error(request, str(exc))
            return redirect("portal:coordinator_face_enrollment")
        except FaceModelError:
            LOGGER.exception("Face enrollment failed for intern %s.", intern.pk)
            messages.error(request, "Face enrollment could not be completed because the models are unavailable.")
            return redirect("portal:coordinator_face_enrollment")

        try:
            if _face_embedding_is_duplicate(intern, decrypt_embedding(embedding)):
                messages.error(request, "This face is already registered under another account.")
                return redirect("portal:coordinator_face_enrollment")
        except FaceModelError:
            LOGGER.exception("Could not verify face uniqueness for intern %s.", intern.pk)
            messages.error(request, "Face uniqueness could not be verified. Please try again later.")
            return redirect("portal:coordinator_face_enrollment")

        with transaction.atomic():
            locked_intern = InternProfile.objects.select_for_update().get(pk=intern.pk)
            if FaceEnrollmentSubmission.objects.filter(
                intern=locked_intern,
                status=FaceEnrollmentSubmission.Status.PENDING,
            ).exists():
                return HttpResponseBadRequest("Review the Intern's pending submission before enrolling a replacement.")
            _, created = FaceEnrollment.objects.update_or_create(
                intern=locked_intern,
                defaults={
                    "encrypted_embedding": embedding,
                    "enrolled_by": request.user,
                    "consent_confirmed_at": timezone.now(),
                    "consent_text_version": FACE_CONSENT_VERSION,
                },
            )
            reviewed_at = timezone.now()
            FaceEnrollmentSubmission.objects.create(
                intern=locked_intern,
                encrypted_embedding=embedding,
                status=FaceEnrollmentSubmission.Status.APPROVED,
                reviewed_by=request.user,
                reviewed_at=reviewed_at,
            )
        audit(request.user, "face_enrollment.created" if created else "face_enrollment.updated", intern)
        messages.success(request, "Encrypted face embedding saved with your updated attendance-capture consent.")
        return redirect("portal:coordinator_face_enrollment")

    interns = interns_base.prefetch_related("face_enrollment").order_by(
        "user__last_name",
        "user__first_name",
        "user__username",
    )
    return render(request, "portal/coordinator/face_enrollment.html", {"interns": interns})


def _delete_intern_face_enrollment(request, intern):
    with transaction.atomic():
        InternProfile.objects.select_for_update().get(pk=intern.pk)
        enrollment = FaceEnrollment.objects.select_for_update().filter(intern=intern).first()
        if enrollment:
            FaceEnrollmentSubmission.objects.create(
                intern=intern,
                encrypted_embedding=enrollment.encrypted_embedding,
                status=FaceEnrollmentSubmission.Status.REJECTED,
                reviewed_by=request.user,
                reviewed_at=timezone.now(),
                review_reason="Enrollment was reset by Admin.",
                submitted_at=enrollment.updated_at,
            )
            enrollment.delete()
    if enrollment:
        audit(request.user, "face_enrollment.reset", intern)
        messages.success(request, "Face enrollment was reset. Its encrypted history and attendance captures were retained.")
        return True
    messages.info(request, "This intern has no face enrollment.")
    return False
















@role_required(User.Role.INTERN)
def attendance_export(request):
    intern = get_object_or_404(InternProfile, user=request.user)
    document = attendance_pdf(intern, intern.attendance_logs.all()[:90])
    return FileResponse(document, as_attachment=True, filename="attendance-record.pdf", content_type="application/pdf")




@role_required(User.Role.INTERN)
def daily_report(request):
    intern = get_object_or_404(InternProfile, user=request.user)
    today = timezone.localdate()
    form = DailyReportForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        report = form.save(commit=False)
        report.intern = intern
        report.work_date = today
        report.status = DailyReport.Status.SUBMITTED
        try:
            with transaction.atomic():
                report.save()
        except IntegrityError:
            messages.error(request, "The report could not be saved. Refresh the page and try again.")
        else:
            audit(request.user, "daily_report.submitted", report)
            messages.success(request, "Daily report saved. Previous submissions remain in your history.")
            return redirect("portal:daily_report")
    page_obj = Paginator(
        intern.daily_reports.select_related("reviewer").order_by("-work_date", "-submitted_at"),
        30,
    ).get_page(request.GET.get("page"))
    page_reports = list(page_obj.object_list)
    _attach_approved_report_hours(page_reports)
    return render(request, "portal/intern/daily_report.html", {
        "form": form,
        "today": today,
        "reports": page_reports,
        "page_obj": page_obj,
    })


@role_required(User.Role.COORDINATOR)
def coordinator_daily_reports(request):
    reports = DailyReport.objects.select_related(
        "intern__user",
        "intern",
        "reviewer",
    ).filter(
        intern__in=_intern_profiles_base(),
        status__in=(DailyReport.Status.SUBMITTED, DailyReport.Status.CHANGES_REQUESTED),
    ).order_by("work_date", "intern__user__last_name")
    return render(request, "portal/coordinator/daily_reports.html", {
        "reports": reports[:100],
        "pending_count": DailyReport.objects.filter(
            intern__in=_intern_profiles_base(),
            status=DailyReport.Status.SUBMITTED,
        ).count(),
    })




@role_required(User.Role.COORDINATOR)
@require_POST
def review_daily_report(request, report_id):
    report = get_object_or_404(
        DailyReport,
        pk=report_id,
        status__in=(DailyReport.Status.SUBMITTED, DailyReport.Status.CHANGES_REQUESTED),
    )
    form = DailyReportReviewForm(request.POST)
    if not form.is_valid():
        return render(request, "portal/coordinator/daily_reports.html", {
            "reports": DailyReport.objects.select_related(
                "intern__user",
                "intern",
                "reviewer",
            ).filter(
                status__in=(DailyReport.Status.SUBMITTED, DailyReport.Status.CHANGES_REQUESTED)
            ).order_by("work_date", "intern__user__last_name")[:100],
            "pending_count": DailyReport.objects.filter(status=DailyReport.Status.SUBMITTED).count(),
            "review_form": form,
            "review_report_id": report.pk,
        })
    decision = form.cleaned_data["decision"]
    feedback = form.cleaned_data["supervisor_feedback"]

    report.status = (
        DailyReport.Status.REVIEWED if decision == "review" else DailyReport.Status.CHANGES_REQUESTED
    )
    report.reviewer = request.user
    report.supervisor_feedback = feedback
    report.reviewed_at = timezone.now()
    report.save(update_fields=("status", "reviewer", "supervisor_feedback", "reviewed_at"))
    audit(
        request.user,
        "daily_report.reviewed" if decision == "review" else "daily_report.changes_requested",
        report,
    )
    messages.success(request, "Daily report review saved.")
    return redirect("portal:coordinator_daily_reports")


def _attach_approved_report_hours(reports):
    if not reports:
        return
    intern_ids = {report.intern_id for report in reports}
    work_dates = {report.work_date for report in reports}
    approved_logs = AttendanceLog.objects.approved().filter(
        intern_id__in=intern_ids,
        work_date__in=work_dates,
    ).only("intern_id", "work_date", "clock_in", "clock_out")
    hours_by_day = {
        (log.intern_id, log.work_date): log.hours_worked
        for log in approved_logs
    }
    for report in reports:
        report.hours_worked = hours_by_day.get((report.intern_id, report.work_date), 0)


def _daily_report_history_context(request, reports, *, is_admin, company=None):
    view_mode = request.GET.get("view", "daily")
    if view_mode not in {"daily", "weekly"}:
        return HttpResponseBadRequest("Choose a daily or weekly report view.")

    search = request.GET.get("q", "").strip()
    if search:
        reports = reports.filter(
            Q(intern__user__first_name__icontains=search)
            | Q(intern__user__last_name__icontains=search)
            | Q(intern__user__username__icontains=search)
            | Q(intern__student_id__icontains=search)
        )

    date_filter = request.GET.get("date", "").strip()
    week_filter = request.GET.get("week", "").strip()
    if date_filter:
        selected_date = parse_date(date_filter)
        if selected_date is None:
            return HttpResponseBadRequest("Enter a valid report date.")
        reports = reports.filter(work_date=selected_date)
    if week_filter:
        selected_week = parse_date(week_filter)
        if selected_week is None:
            return HttpResponseBadRequest("Enter a valid date for the selected week.")
        week_start = selected_week - timedelta(days=selected_week.weekday())
        reports = reports.filter(
            work_date__range=(week_start, week_start + timedelta(days=6)),
        )
    reports = reports.select_related("intern__user", "intern", "reviewer").order_by(
        "-work_date",
        "-submitted_at",
        "intern__user__last_name",
    )
    report_rows = list(reports)
    _attach_approved_report_hours(report_rows)
    paginator = Paginator(report_rows, 30)

    if view_mode == "daily":
        page_obj = paginator.get_page(request.GET.get("page"))
        rows = page_obj.object_list
        weekly_groups = []
        weekly_summary_count = 0
    else:
        grouped = {}
        for report in report_rows:
            week_start = report.work_date - timedelta(days=report.work_date.weekday())
            group = grouped.setdefault(week_start, {
                "start": week_start,
                "end": week_start + timedelta(days=6),
                "reports": [],
                "hours": 0,
                "hour_keys": set(),
            })
            group["reports"].append(report)
            hour_key = (report.intern_id, report.work_date)
            if hour_key not in group["hour_keys"]:
                group["hours"] += report.hours_worked
                group["hour_keys"].add(hour_key)
        weeks = sorted(grouped.values(), key=lambda week: week["start"], reverse=True)
        for week in weeks:
            week.pop("hour_keys")
        weekly_summary_count = len(weeks)
        page_obj = Paginator(weeks, 10).get_page(request.GET.get("page"))
        rows = []
        weekly_groups = page_obj.object_list

    params = request.GET.copy()
    params.pop("page", None)
    return {
        "view_mode": view_mode,
        "search": search,
        "date_filter": date_filter,
        "week_filter": week_filter,
        "page_obj": page_obj,
        "reports": rows,
        "weekly_groups": weekly_groups,
        "report_count": len(report_rows),
        "weekly_summary_count": weekly_summary_count,
        "is_admin": is_admin,
        "company": company,
        "query_string": params.urlencode(),
    }


@role_required(User.Role.COMPANY)
def company_daily_reports(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    context = _daily_report_history_context(
        request,
        DailyReport.objects.filter(intern__in=accepted_company_interns(company)),
        is_admin=False,
        company=company,
    )
    if isinstance(context, HttpResponse):
        return context
    return render(request, "portal/report_history.html", context)


@admin_required
def admin_daily_reports(request):
    context = _daily_report_history_context(
        request,
        DailyReport.objects.filter(intern__in=_intern_profiles_base()),
        is_admin=True,
    )
    if isinstance(context, HttpResponse):
        return context
    return render(request, "portal/report_history.html", context)


@role_required(User.Role.INTERN)
def accreditation(request):
    intern = get_object_or_404(InternProfile, user=request.user)
    completed_hours = sum(
        log.hours_worked
        for log in intern.attendance_logs.filter(time_in_approved=True, time_out_approved=True)
    )
    if completed_hours < OJT_TARGET_HOURS:
        messages.info(request, f"Accreditation becomes available after {OJT_TARGET_HOURS} approved hours.")
        return redirect("portal:intern_dashboard")
    document = certificate_pdf(intern)
    return FileResponse(document, as_attachment=True, filename="internship-certificate.pdf", content_type="application/pdf")


def accepted_company_interns(company):
    return _intern_profiles_base().filter(
        placement_type=InternProfile.PlacementType.PLATFORM,
        applications__in=Application.objects.active_placements().filter(company=company),
    ).select_related("user").distinct()


def _dtr_roster_context(request, interns, *, coordinator=False):
    placement = request.GET.get("placement", "")
    valid_placements = {choice[0] for choice in InternProfile.PlacementType.choices}
    if placement and placement not in valid_placements:
        return None, HttpResponseBadRequest("Invalid placement filter.")
    if placement:
        interns = interns.filter(placement_type=placement)

    search = request.GET.get("q", "").strip()
    if search:
        interns = interns.filter(
            Q(user__first_name__icontains=search)
            | Q(user__last_name__icontains=search)
            | Q(user__username__icontains=search)
            | Q(student_id__icontains=search)
        )

    companies = CompanyProfile.objects.none()
    external_hosts = []
    selected_company = None
    selected_host = ""
    if coordinator:
        companies = CompanyProfile.objects.filter(
            application_records__in=Application.objects.active_placements(),
        ).distinct().order_by("organization")
        external_hosts = list(
            interns.filter(
                placement_type=InternProfile.PlacementType.EXTERNAL,
            ).exclude(external_host="").order_by().values_list(
                "external_host",
                flat=True,
            ).distinct()
        )
        company_id = request.GET.get("company", "")
        if company_id:
            if not company_id.isdigit():
                return None, HttpResponseBadRequest("Invalid company filter.")
            selected_company = get_object_or_404(companies, pk=company_id)
            interns = interns.filter(
                applications__company=selected_company,
                applications__in=Application.objects.active_placements(),
            ).distinct()
        selected_host = request.GET.get("host", "")
        if selected_host:
            if selected_host not in external_hosts:
                return None, HttpResponseBadRequest("Invalid external host filter.")
            interns = interns.filter(
                placement_type=InternProfile.PlacementType.EXTERNAL,
                external_host=selected_host,
            )

    interns = interns.select_related("user").order_by(
        "user__last_name",
        "user__first_name",
        "user__username",
    )
    page = Paginator(interns, 25).get_page(request.GET.get("page"))
    hours_by_intern = _approved_hours_by_intern(
        [intern.pk for intern in page.object_list],
    )
    accepted_company_names = {}
    if coordinator:
        page_intern_ids = [intern.pk for intern in page.object_list]
        applications = Application.objects.active_placements().filter(
            intern_id__in=page_intern_ids,
        ).select_related("company")
        for application in applications:
            accepted_company_names.setdefault(application.intern_id, set()).add(
                application.company.company_name or application.company.organization,
            )
    for intern in page.object_list:
        intern.approved_rendered_hours = hours_by_intern.get(intern.pk, 0)
        intern.completion_percent = round(
            intern.approved_rendered_hours * 100 / OJT_RENDERED_HOURS_CAP,
            1,
        )
        intern.accepted_company_names = sorted(accepted_company_names.get(intern.pk, set()))
    query_params = request.GET.copy()
    query_params.pop("page", None)
    return {
        "intern_page": page,
        "search": search,
        "selected_placement": placement,
        "companies": companies,
        "selected_company": selected_company,
        "external_hosts": external_hosts,
        "selected_host": selected_host,
        "placement_choices": (
            (InternProfile.PlacementType.PLATFORM, "Internal"),
            (InternProfile.PlacementType.EXTERNAL, "External"),
        ),
        "rendered_hours_cap": OJT_RENDERED_HOURS_CAP,
        "is_coordinator": coordinator,
        "query_string": query_params.urlencode(),
    }, None


@role_required(User.Role.COMPANY)
def company_dtr_summary(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    context, error = _dtr_roster_context(
        request,
        accepted_company_interns(company),
    )
    if error:
        return error
    context.update({
        "company": company,
        "detail_url_name": "portal:company_dtr_detail",
    })
    return render(request, "portal/dtr_summary.html", context)


@role_required(User.Role.COORDINATOR)
def coordinator_dtr_summary(request):
    context, error = _dtr_roster_context(
        request,
        _intern_profiles_base(),
        coordinator=True,
    )
    if error:
        return error
    context["detail_url_name"] = "portal:coordinator_dtr_detail"
    return render(request, "portal/dtr_summary.html", context)


def _render_dtr_detail(request, intern, *, coordinator):
    context = _dtr_breakdown_context(intern, request.GET.get("period", "all"))
    context.update({
        "intern": intern,
        "today": timezone.localdate(),
        "is_coordinator": coordinator,
        "summary_url_name": (
            "portal:coordinator_dtr_summary"
            if coordinator
            else "portal:company_dtr_summary"
        ),
    })
    return render(request, "portal/dtr_detail.html", context)


@role_required(User.Role.COMPANY)
def company_dtr_detail(request, intern_id):
    company = get_object_or_404(CompanyProfile, user=request.user)
    intern = get_object_or_404(accepted_company_interns(company), pk=intern_id)
    return _render_dtr_detail(request, intern, coordinator=False)


@role_required(User.Role.COORDINATOR)
def coordinator_dtr_detail(request, intern_id):
    intern = get_object_or_404(_intern_profiles_base().select_related("user"), pk=intern_id)
    return _render_dtr_detail(request, intern, coordinator=True)


def _directory_users_base(role):
    """Return non-admin directory users strictly scoped to Intern or Company."""
    return User.objects.filter(
        role=role,
        is_staff=False,
        is_superuser=False,
    )


def _intern_profiles_base():
    """Return InternProfile rows belonging strictly to non-admin intern accounts."""
    return InternProfile.objects.filter(
        user__role=User.Role.INTERN,
        user__is_staff=False,
        user__is_superuser=False,
    )


def _format_company_business_address(company):
    if not company:
        return "—"
    street = (company.company_address or company.address or "").strip()
    parts = [street] if street else []
    if company.barangay:
        parts.append(f"Barangay {company.barangay}")
    if company.city_municipality:
        parts.append(company.city_municipality)
    if company.province:
        parts.append(company.province)
    formatted = ", ".join(parts)
    if formatted and company.postal_code:
        formatted = f"{formatted} {company.postal_code}"
    return formatted or "—"


@role_required(User.Role.COORDINATOR)
def coordinator_users(request):
    requested_role = request.GET.get("role", "").strip().lower()
    if requested_role and requested_role not in {User.Role.INTERN, User.Role.COMPANY}:
        return HttpResponseBadRequest("Invalid user directory category.")
    requested_category = (
        request.GET.get("category")
        or requested_role
        or User.Role.INTERN
    ).strip().lower()
    if requested_category not in {User.Role.INTERN, User.Role.COMPANY}:
        return HttpResponseBadRequest("Invalid user directory category.")

    intern_base = _directory_users_base(User.Role.INTERN)
    company_base = _directory_users_base(User.Role.COMPANY)
    intern_count = intern_base.count()
    company_count = company_base.count()

    status_filter = request.GET.get("status", "").strip().lower()
    if status_filter not in {"", "active", "inactive"}:
        return HttpResponseBadRequest("Invalid account status filter.")

    search = request.GET.get("q", "").strip()
    placement_filter = ""
    face_filter = ""
    verified_filter = ""
    course_filter = ""
    course_choices = []

    if requested_category == User.Role.INTERN:
        users = intern_base
        placement_filter = request.GET.get("placement", "").strip()
        if placement_filter not in {"", *InternProfile.PlacementType.values}:
            return HttpResponseBadRequest("Invalid placement type filter.")
        if placement_filter:
            users = users.filter(intern_profile__placement_type=placement_filter)

        face_filter = request.GET.get("face", "").strip()
        if face_filter not in {"", "enrolled", "not_enrolled"}:
            return HttpResponseBadRequest("Invalid face-enrollment filter.")
        if face_filter:
            users = users.filter(
                intern_profile__face_enrollment__isnull=(face_filter == "not_enrolled"),
            )

        course_choices = sorted({
            course.strip()
            for course in InternProfile.objects.filter(
                user__in=intern_base,
            ).exclude(course="").values_list("course", flat=True)
            if course.strip()
        })
        course_filter = request.GET.get("course", "").strip()
        if course_filter:
            users = users.filter(intern_profile__course__iexact=course_filter)

        if status_filter:
            users = users.filter(is_active=(status_filter == "active"))

        if search:
            users = users.annotate(
                full_name=Concat("first_name", Value(" "), "last_name"),
            ).filter(
                Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(username__icontains=search)
                | Q(full_name__icontains=search)
                | Q(email__icontains=search)
                | Q(intern_profile__student_id__icontains=search)
                | Q(intern_profile__course__icontains=search)
                | Q(intern_profile__external_host__icontains=search)
                | (
                    Q(intern_profile__applications__in=Application.objects.active_placements())
                    & (
                        Q(intern_profile__applications__company__company_name__icontains=search)
                        | Q(intern_profile__applications__company__organization__icontains=search)
                    )
                )
            )

        users = users.order_by("last_name", "first_name", "username").distinct().select_related(
            "intern_profile__face_enrollment",
        ).prefetch_related(
            "intern_profile__applications__company",
            "intern_profile__attendance_worksites",
        )
    else:
        users = company_base
        verified_filter = request.GET.get("verified", "").strip().lower()
        if verified_filter not in {"", "verified", "unverified"}:
            return HttpResponseBadRequest("Invalid company verification filter.")
        if verified_filter:
            users = users.filter(company_profile__verified=(verified_filter == "verified"))

        if status_filter:
            users = users.filter(is_active=(status_filter == "active"))

        if search:
            users = users.annotate(
                full_name=Concat("first_name", Value(" "), "last_name"),
            ).filter(
                Q(company_profile__company_name__icontains=search)
                | Q(company_profile__organization__icontains=search)
                | Q(company_profile__contact_person_name__icontains=search)
                | Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(username__icontains=search)
                | Q(full_name__icontains=search)
                | Q(email__icontains=search)
                | Q(company_profile__official_email__icontains=search)
                | Q(company_profile__company_address__icontains=search)
                | Q(company_profile__address__icontains=search)
                | Q(company_profile__barangay__icontains=search)
                | Q(company_profile__city_municipality__icontains=search)
                | Q(company_profile__province__icontains=search)
            )

        users = users.order_by(
            "company_profile__company_name",
            "company_profile__organization",
            "username",
        ).distinct().select_related("company_profile")

    page = Paginator(users, 15).get_page(request.GET.get("page"))
    page_users = list(page.object_list)

    if requested_category == User.Role.INTERN:
        interns_by_user = {}
        for user in page_users:
            try:
                interns_by_user[user.pk] = user.intern_profile
            except InternProfile.DoesNotExist:
                pass
        hours_by_intern = _approved_hours_by_intern(
            [intern.pk for intern in interns_by_user.values()],
        )
        for user in page_users:
            intern = interns_by_user.get(user.pk)
            user.directory_intern = intern
            user.directory_placement = (
                (
                    "Internal"
                    if intern.placement_type == InternProfile.PlacementType.PLATFORM
                    else "External"
                )
                if intern
                else "—"
            )
            if intern and intern.placement_type == InternProfile.PlacementType.EXTERNAL:
                user.directory_company_name = intern.external_host or "External placement"
            elif intern:
                user.directory_company_name = ", ".join(sorted({
                    application.company.company_name or application.company.organization
                    for application in intern.applications.all()
                    if application.status == Application.Status.ACCEPTED
                })) or "—"
            else:
                user.directory_company_name = "—"
            user.directory_course = (intern.course if intern and intern.course else "—")
            user.directory_year_level = (
                intern.get_year_level_display()
                if intern and intern.year_level
                else "—"
            )
            user.directory_face_enrolled = bool(
                intern and hasattr(intern, "face_enrollment")
            )
            completed = hours_by_intern.get(intern.pk, 0) if intern else None
            user.directory_completed_hours = completed
            user.directory_hours = completed
            user.directory_required_hours = OJT_RENDERED_HOURS_CAP if intern else None
            user.directory_remaining_hours = (
                round(max(OJT_RENDERED_HOURS_CAP - completed, 0), 2)
                if completed is not None
                else None
            )
            user.directory_resettable_worksite = (
                any(
                    worksite.is_active
                    or worksite.approval_status == WorksiteLocation.ApprovalStatus.PENDING
                    for worksite in intern.attendance_worksites.all()
                )
                if intern
                else False
            )
    else:
        for user in page_users:
            try:
                company = user.company_profile
            except CompanyProfile.DoesNotExist:
                company = None
            user.directory_company = company
            user.directory_company_name = (
                (company.company_name or company.organization)
                if company
                else (user.get_full_name() or user.username)
            )
            user.directory_representative = (
                (company.contact_person_name if company and company.contact_person_name else "")
                or user.get_full_name()
                or "—"
            )
            user.directory_representative_position = (
                company.contact_person_position if company and company.contact_person_position else ""
            )
            user.directory_email = (
                (company.official_email if company and company.official_email else "")
                or user.email
                or "—"
            )
            user.directory_contact_number = (
                (company.contact_number if company and company.contact_number else "")
                or user.phone
                or "—"
            )
            user.directory_business_address = _format_company_business_address(company)
            user.directory_verified = bool(company and company.verified)
            user.directory_industry = (
                company.get_industry_type_display()
                if company and company.industry_type
                else ""
            )

    query_params = request.GET.copy()
    query_params.pop("page", None)
    query_params.pop("role", None)
    query_params["category"] = requested_category
    return render(request, "portal/coordinator/users.html", {
        "users_page": page,
        "selected_category": requested_category,
        "intern_count": intern_count,
        "company_count": company_count,
        "search": search,
        "selected_placement": placement_filter,
        "selected_face": face_filter,
        "selected_status": status_filter,
        "selected_verified": verified_filter,
        "selected_course": course_filter,
        "course_choices": course_choices,
        "placement_choices": (
            (InternProfile.PlacementType.PLATFORM, "Internal"),
            (InternProfile.PlacementType.EXTERNAL, "External"),
        ),
        "face_choices": (
            ("enrolled", "Enrolled"),
            ("not_enrolled", "Not Enrolled"),
        ),
        "status_choices": (
            ("active", "Active"),
            ("inactive", "Inactive"),
        ),
        "verified_choices": (
            ("verified", "Verified"),
            ("unverified", "Unverified"),
        ),
        "query_string": query_params.urlencode(),
        "rendered_hours_cap": OJT_RENDERED_HOURS_CAP,
    })


@admin_required
@require_POST
def coordinator_reset_user_face(request, intern_id):
    intern = get_object_or_404(
        InternProfile.objects.select_related("user").filter(
            user__role=User.Role.INTERN,
            user__is_staff=False,
            user__is_superuser=False,
        ),
        pk=intern_id,
    )
    _delete_intern_face_enrollment(request, intern)
    return redirect("portal:coordinator_users")


@admin_required
@require_POST
def coordinator_reset_user_worksite(request, intern_id):
    intern = get_object_or_404(
        InternProfile.objects.select_related("user").filter(
            user__role=User.Role.INTERN,
            user__is_staff=False,
            user__is_superuser=False,
        ),
        pk=intern_id,
    )
    review_reason = request.POST.get("review_reason", "").strip()
    if not 1 <= len(review_reason) <= 1000:
        return HttpResponseBadRequest("Provide instructions of no more than 1000 characters for the new worksite submission.")
    with transaction.atomic():
        InternProfile.objects.select_for_update().get(pk=intern.pk)
        worksites = list(
            WorksiteLocation.objects.select_for_update().filter(intern=intern).filter(
                Q(is_active=True)
                | Q(approval_status=WorksiteLocation.ApprovalStatus.PENDING)
            )
        )
        if not worksites:
            messages.info(request, "This intern has no active or pending worksite to reset.")
            return redirect("portal:coordinator_users")
        reviewed_at = timezone.now()
        for worksite in worksites:
            worksite.is_active = False
            worksite.approval_status = WorksiteLocation.ApprovalStatus.RESUBMISSION_REQUESTED
            worksite.rejection_reason = review_reason
            worksite.reviewed_by = request.user
            worksite.reviewed_at = reviewed_at
            worksite.save(update_fields=(
                "is_active",
                "approval_status",
                "rejection_reason",
                "reviewed_by",
                "reviewed_at",
            ))
            audit(request.user, "worksite.reset_by_coordinator", worksite)
    messages.success(request, f"Worksite access for {intern.user.get_full_name() or intern.user.username} was reset.")
    return redirect("portal:coordinator_users")


def company_attendance_logs(company):
    return AttendanceLog.objects.filter(
        intern__in=accepted_company_interns(company),
    ).select_related("intern__user").order_by("-work_date").distinct()


def _attendance_csv_response(logs, filename):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(("Intern", "Student ID", "Date", "Time in", "Time out", "Hours", "Time in approval", "Time out approval"))
    for log in logs:
        writer.writerow((
            log.intern.user.get_full_name() or log.intern.user.username,
            log.intern.student_id or "",
            log.work_date.isoformat(),
            log.clock_in.isoformat() if log.clock_in else "",
            log.clock_out.isoformat() if log.clock_out else "",
            log.hours_worked,
            "Approved" if log.time_in_approved else "Pending",
            "Approved" if log.time_out_approved else "Pending",
        ))
    return response


@role_required(User.Role.COMPANY)
def company_attendance_export(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    return _attendance_csv_response(
        company_attendance_logs(company),
        "supervisor-attendance-summary.csv",
    )


@role_required(User.Role.COMPANY)
def company_attendance_history(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    logs = company_attendance_logs(company)
    search = request.GET.get("q", "").strip()
    if search:
        logs = logs.filter(
            Q(intern__user__first_name__icontains=search)
            | Q(intern__user__last_name__icontains=search)
            | Q(intern__user__username__icontains=search)
            | Q(intern__student_id__icontains=search)
        )
    date_filter = request.GET.get("date", "").strip()
    if date_filter:
        selected_date = parse_date(date_filter)
        if selected_date is None:
            return HttpResponseBadRequest("Enter a valid attendance date.")
        logs = logs.filter(work_date=selected_date)
    page_obj = Paginator(logs, 50).get_page(request.GET.get("page"))
    return render(request, "portal/company/attendance_history.html", {
        "logs": page_obj.object_list,
        "page_obj": page_obj,
        "search": search,
        "date_filter": date_filter,
    })


@role_required(User.Role.COMPANY)
def company_dashboard(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    if company.verified:
        accepted_interns = accepted_company_interns(company)
        pending_application_count = Application.objects.filter(
            company=company,
            status__in=(Application.Status.SUBMITTED, Application.Status.REVIEWING),
        ).count()
        dashboard_counts = {
            "pending_dtr_count": pending_attendance_approval_count(company_attendance_logs(company)),
            "active_worksite_count": company.worksites.filter(is_active=True).count(),
            "accepted_intern_count": accepted_interns.count(),
            "daily_report_count": DailyReport.objects.filter(intern__in=accepted_interns).count(),
            "pending_application_count": pending_application_count,
            "published_posting_count": company.postings.filter(status=Posting.Status.PUBLISHED).count(),
        }
    else:
        dashboard_counts = {
            "pending_dtr_count": 0,
            "active_worksite_count": 0,
            "accepted_intern_count": 0,
            "daily_report_count": 0,
            "pending_application_count": 0,
            "published_posting_count": 0,
        }
    return render(request, "portal/company/dashboard.html", {
        "company": company,
        **dashboard_counts,
    })


@role_required(User.Role.COMPANY)
def company_profile(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    form = CompanyProfileForm(request.POST or None, instance=company)
    if request.method == "POST" and form.is_valid():
        company = form.save()
        audit(request.user, "company_profile.updated", company)
        messages.success(request, "Company profile saved.")
        return redirect("portal:company_profile")
    return render(request, "portal/company/profile.html", {"form": form, "company": company})




@role_required(User.Role.COMPANY)
def posting_create(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    form = PostingForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        posting = form.save(commit=False)
        posting.company = company
        posting.save()
        audit(request.user, "posting.created", posting)
        messages.success(request, "Opportunity saved.")
        return redirect("portal:company_dashboard")
    return render(request, "portal/company/posting_form.html", {"form": form})


@role_required(User.Role.COMPANY)
def company_applications(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    applications = _mark_resume_preview_support(
        Application.objects.filter(company=company).select_related("intern__user", "company", "posting")
    )
    return render(request, "portal/company/applications.html", {"applications": applications})


@role_required(User.Role.COMPANY)
def company_interns(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    applications = Application.objects.active_placements().filter(company=company).select_related(
        "intern__user", "assigned_worksite", "posting",
    ).order_by("intern__user__last_name", "intern__user__first_name", "-submitted_at")
    intern_ids = applications.values_list("intern_id", flat=True).distinct()
    completed_hours = _approved_hours_by_intern(intern_ids)
    for application in applications:
        application.approved_ojt_hours = completed_hours.get(application.intern_id, 0)
    return render(request, "portal/company/interns.html", {
        "applications": applications,
        "rendered_hours_cap": OJT_RENDERED_HOURS_CAP,
    })


def _mark_resume_preview_support(applications):
    preview_content_types = {
        "application/pdf",
        "image/jpeg",
        "image/png",
        "image/webp",
        "text/plain",
        "application/zip",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    for application in applications:
        content_type = mimetypes.guess_type(application.resume.name)[0] if application.resume else None
        application.resume_previewable = content_type in preview_content_types
    return applications






@role_required(User.Role.COMPANY)
def company_application_resume(request, application_id, mode):
    if mode not in {"preview", "download"}:
        return HttpResponseBadRequest("Invalid resume action.")
    company = get_object_or_404(CompanyProfile, user=request.user)
    application = get_object_or_404(
        Application.objects.select_related("posting"),
        pk=application_id,
        company=company,
    )
    if not application.resume:
        return HttpResponseBadRequest("This application has no resume.")

    content_type = mimetypes.guess_type(application.resume.name)[0] or "application/octet-stream"
    docx_content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if mode == "preview" and (content_type == docx_content_type or Path(application.resume.name).suffix.lower() == ".docx"):
        try:
            with application.resume.open("rb") as resume_file:
                document = Document(resume_file)
        except (BadZipFile, PackageNotFoundError, XMLSyntaxError, KeyError, ValueError, OSError):
            return HttpResponseBadRequest("This DOCX resume could not be previewed. Download the original file instead.")

        preview_blocks = []
        for item in document.iter_inner_content():
            if isinstance(item, Paragraph):
                if item.text.strip():
                    preview_blocks.append({
                        "kind": "paragraph",
                        "text": item.text,
                        "heading": item.style.name == "Title" or item.style.name.startswith("Heading"),
                    })
            elif isinstance(item, Table):
                rows = [[cell.text for cell in row.cells] for row in item.rows]
                if any(text.strip() for row in rows for text in row):
                    preview_blocks.append({"kind": "table", "rows": rows})

        response = render(request, "portal/company/resume_preview.html", {
            "application": application,
            "preview_blocks": preview_blocks,
        })
        response["Cache-Control"] = "private, no-store"
        response["Content-Security-Policy"] = "default-src 'none'; style-src 'self'; sandbox"
        return response

    preview_content_types = {"application/pdf", "image/jpeg", "image/png", "image/webp", "text/plain"}
    if mode == "preview" and content_type not in preview_content_types:
        return HttpResponseBadRequest("This resume file type cannot be previewed in a browser.")

    response = FileResponse(
        application.resume.open("rb"),
        as_attachment=mode == "download",
        filename=Path(application.resume.name).name,
        content_type=content_type,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


@role_required(User.Role.COMPANY)
def company_dtr_queue(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    logs = company_attendance_logs(company).prefetch_related("face_captures", "face_captures__reviewed_by")
    return render(request, "portal/company/dtr_queue.html", {
        "logs": logs[:100],
        "pending_dtr_count": pending_attendance_approval_count(logs),
        "now": timezone.now(),
    })


@role_required(User.Role.COMPANY)
@require_POST
def company_approve_dtr(request, log_id):
    company = get_object_or_404(CompanyProfile, user=request.user)
    log = get_object_or_404(company_attendance_logs(company), pk=log_id)
    return _approve_attendance_time(request, log, "portal:company_dtr_queue", "attendance.approved_by_company")


def _reviewable_face_captures(request):
    captures = AttendanceFaceCapture.objects.select_related(
        "attendance_log__intern__user",
        "reviewed_by",
    )
    if request.user.role == User.Role.COMPANY and not request.user.is_admin:
        company = get_object_or_404(CompanyProfile, user=request.user)
        captures = captures.filter(
            attendance_log__in=company_attendance_logs(company),
        ).exclude(face_status=AttendanceLog.FaceCheckStatus.NEAR_MATCH)
    return captures


def _review_face_capture(request, capture_id, queue_name, audit_action):
    action = request.POST.get("action")
    if action not in {"approve", "reject"}:
        messages.error(request, "Choose whether to approve or reject this attendance exception.")
        return redirect(queue_name)

    with transaction.atomic():
        capture = get_object_or_404(
            _reviewable_face_captures(request).select_related(None).select_for_update(),
            pk=capture_id,
        )
        log = AttendanceLog.objects.select_for_update().get(pk=capture.attendance_log_id)
        if capture.review_status != AttendanceFaceCapture.ReviewStatus.PENDING:
            messages.info(request, "This attendance exception has already been reviewed.")
            return redirect(queue_name)

        reviewed_at = timezone.now()
        capture.reviewed_by = request.user
        capture.reviewed_at = reviewed_at
        fields = _location_fields(
            "clock_in" if capture.event == AttendanceFaceCapture.Event.TIME_IN else "clock_out"
        )
        if action == "reject":
            if getattr(log, fields["timestamp"]) == capture.captured_at and not getattr(log, fields["approval"]):
                setattr(log, fields["timestamp"], None)
                log.save(update_fields=(fields["timestamp"],))
            capture.review_status = AttendanceFaceCapture.ReviewStatus.REJECTED
            capture.save(update_fields=("review_status", "reviewed_by", "reviewed_at"))
            audit(request.user, f"{audit_action}.face_exception_rejected", log, capture_id=capture.pk)
            messages.success(request, "Attendance exception rejected; no time was recorded.")
            return redirect(queue_name)

        recorded_at = getattr(log, fields["timestamp"])
        if recorded_at and recorded_at != capture.captured_at:
            capture.review_status = AttendanceFaceCapture.ReviewStatus.REJECTED
            capture.save(update_fields=("review_status", "reviewed_by", "reviewed_at"))
            messages.error(request, "This time event has already been recorded; the exception was closed without changing attendance.")
            return redirect(queue_name)

        capture.review_status = AttendanceFaceCapture.ReviewStatus.APPROVED
        capture.save(update_fields=("review_status", "reviewed_by", "reviewed_at"))
        if not recorded_at:
            setattr(log, fields["timestamp"], capture.captured_at)
        if capture.location_status != AttendanceFaceCapture.LocationStatus.UNKNOWN:
            setattr(log, fields["latitude"], capture.latitude)
            setattr(log, fields["longitude"], capture.longitude)
            setattr(
                log,
                fields["within_location"],
                capture.location_status == AttendanceFaceCapture.LocationStatus.INSIDE,
            )
            setattr(log, fields["distance"], capture.distance_meters)
            setattr(log, fields["allowed_radius"], capture.allowed_radius_meters)
            setattr(log, fields["reason"], capture.location_reason)
        setattr(log, fields["approval"], True)
        setattr(log, fields["face_status"], capture.face_status)
        setattr(log, fields["face_score"], capture.face_score)
        update_fields = [
            fields["timestamp"],
            fields["approval"],
            fields["face_status"],
            fields["face_score"],
        ]
        if capture.location_status != AttendanceFaceCapture.LocationStatus.UNKNOWN:
            update_fields.extend((
                fields["latitude"],
                fields["longitude"],
                fields["within_location"],
                fields["distance"],
                fields["allowed_radius"],
                fields["reason"],
            ))
        log.save(update_fields=update_fields)
        audit(request.user, f"{audit_action}.face_exception_approved", log, capture_id=capture.pk)
        messages.success(request, f"{capture.get_event_display()} recorded at the captured time and approved.")
    return redirect(queue_name)


@role_required(User.Role.COORDINATOR, User.Role.COMPANY)
@require_POST
def review_attendance_face_capture(request, capture_id):
    queue_name = (
        "portal:dtr_queue"
        if request.user.is_admin
        else "portal:company_dtr_queue"
    )
    return _review_face_capture(
        request,
        capture_id,
        queue_name,
        "attendance.approved_by_company" if queue_name == "portal:company_dtr_queue" else "attendance.approved",
    )


@role_required(User.Role.COORDINATOR, User.Role.COMPANY)
def attendance_face_capture_image(request, capture_id):
    capture = get_object_or_404(
        _reviewable_face_captures(request),
        pk=capture_id,
    )
    if not capture.encrypted_image or capture.image_expires_at <= timezone.now():
        raise Http404("This attendance image has expired or is unavailable.")
    try:
        image_bytes = decrypt_face_capture(capture.encrypted_image)
    except FaceModelError:
        LOGGER.exception("Could not decrypt attendance face capture %s.", capture.pk)
        return HttpResponse("Attendance capture could not be decrypted.", status=500)
    response = HttpResponse(image_bytes, content_type="image/jpeg")
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


def _approve_attendance_time(request, log, queue_name, audit_action):
    approval = {
        "time_in": ("clock_in", "time_in_approved", "Time in"),
        "time_out": ("clock_out", "time_out_approved", "Time out"),
    }.get(request.POST.get("event"))
    if approval is None:
        messages.error(request, "Choose whether to approve time in or time out.")
        return redirect(queue_name)

    timestamp_field, approval_field, label = approval
    capture_event = (
        AttendanceFaceCapture.Event.TIME_IN
        if request.POST["event"] == "time_in"
        else AttendanceFaceCapture.Event.TIME_OUT
    )
    if log.face_captures.filter(
        event=capture_event,
        review_status=AttendanceFaceCapture.ReviewStatus.PENDING,
    ).exists():
        messages.error(request, f"Review the {label.lower()} face capture before approving this event.")
    elif not getattr(log, timestamp_field):
        messages.error(request, f"{label} has not been recorded yet.")
    elif getattr(log, approval_field):
        messages.info(request, f"{label} is already approved.")
    else:
        setattr(log, approval_field, True)
        log.save(update_fields=(approval_field,))
        audit(request.user, audit_action, log, event=request.POST["event"])
        messages.success(request, f"{label} approved.")
    return redirect(queue_name)


@role_required(User.Role.COMPANY)
def company_scorecards(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    interns = accepted_company_interns(company).order_by("user__last_name", "user__first_name")
    _raise_for_unavailable_scorecard_intern(interns, request)
    selection_form = ScorecardSelectionForm(
        request.POST if request.method == "POST" else None,
        interns=interns,
        initial={"week_start": request.GET.get("week", "")},
    )
    form = ScorecardForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        if selection_form.is_valid():
            selected_intern = selection_form.cleaned_data["intern_id"]
            week_start = selection_form.cleaned_data["week_start"]
            scorecard = Scorecard.objects.filter(
                company=company,
                intern=selected_intern,
                week_start=week_start,
            ).first()
            form = ScorecardForm(request.POST, instance=scorecard)
            if form.is_valid():
                scorecard = form.save(commit=False)
                scorecard.company = company
                scorecard.reviewer = request.user
                scorecard.intern = selected_intern
                scorecard.week_start = week_start
                try:
                    with transaction.atomic():
                        scorecard.save()
                except IntegrityError:
                    messages.error(request, "A scorecard for this intern and week was just saved. Refresh before editing.")
                else:
                    audit(request.user, "scorecard.saved", scorecard, company_id=company.pk)
                    messages.success(request, "Scorecard saved.")
                    return redirect("portal:company_scorecards")
    return render(request, "portal/company/scorecards.html", {
        "company": company,
        "interns": interns,
        "scorecards": Scorecard.objects.filter(company=company).select_related("intern__user", "reviewer")[:50],
        "selection_form": selection_form,
        "form": form,
    })


@role_required(User.Role.COMPANY)
def applicant_screening(request):
    company = get_object_or_404(CompanyProfile, user=request.user)
    pending_statuses = (Application.Status.SUBMITTED, Application.Status.REVIEWING)
    pending = _mark_resume_preview_support(
        Application.objects.filter(company=company, status__in=pending_statuses)
        .select_related("intern__user", "company", "posting")
        .order_by("submitted_at")
        [:100]
    )
    return render(request, "portal/company/screening.html", {
        "pending": pending,
        "pending_count": pending.count(),
    })


@role_required(User.Role.COMPANY)
@log_company_view_failures("application_decide")
@require_POST
def application_decide(request, application_id, decision):
    company = get_object_or_404(CompanyProfile, user=request.user)
    if decision not in {"accept", "reject"}:
        return HttpResponseBadRequest("Invalid application decision.")
    form = CompanyApplicationDecisionForm(request.POST if decision == "reject" else None)
    if decision == "reject" and not form.is_valid():
        messages.error(request, "Provide a brief rejection reason for the Intern.")
        return redirect("portal:applicant_screening")
    application = get_object_or_404(Application, pk=application_id, company=company)
    with transaction.atomic():
        InternProfile.objects.select_for_update().get(pk=application.intern_id)
        locked_app = get_object_or_404(
            # `posting` is nullable for direct Company applications. PostgreSQL
            # cannot lock the nullable side of the outer join produced by
            # select_related("posting") with an unrestricted FOR UPDATE.
            Application.objects.select_for_update().select_related("intern__user", "company"),
            pk=application.pk,
            company=company,
        )
        if locked_app.status not in (Application.Status.SUBMITTED, Application.Status.REVIEWING):
            messages.warning(request, "This application has already been reviewed.")
            return redirect("portal:applicant_screening")
        if not company.verified or not company.user.is_active:
            messages.error(request, "Your Company must be verified and active before it can decide on applications.")
            return redirect("portal:applicant_screening")
        if decision == "accept":
            if Application.objects.filter(
                intern=locked_app.intern,
                status=Application.Status.ACCEPTED,
            ).exclude(pk=locked_app.pk).exists():
                messages.error(request, "This Intern already has an accepted placement awaiting Admin review or activation.")
                return redirect("portal:applicant_screening")
            locked_app.status = Application.Status.ACCEPTED
            locked_app.admin_review_required = True
            locked_app.placement_verified_at = None
            locked_app.placement_verified_by = None
            locked_app.admin_review_reason = ""
            locked_app.rejection_reason = ""
            locked_app.save(update_fields=(
                "status", "admin_review_required", "placement_verified_at", "placement_verified_by",
                "admin_review_reason", "rejection_reason", "updated_at",
            ))
        else:
            locked_app.status = Application.Status.REJECTED
            locked_app.rejection_reason = form.cleaned_data["rejection_reason"]
            locked_app.save(update_fields=("status", "rejection_reason", "updated_at"))
        audit(request.user, f"application.{locked_app.status}", locked_app)
    if decision == "accept":
        messages.success(request, "Application accepted and sent to Admin for placement approval.")
    else:
        messages.success(request, "Application rejected. The Intern can see your reason in their application status.")
    return redirect("portal:applicant_screening")


@role_required(User.Role.COORDINATOR)
def coordinator_dashboard(request):
    external_interns = InternProfile.objects.filter(
        placement_type=InternProfile.PlacementType.EXTERNAL,
        user__role=User.Role.INTERN,
        user__is_staff=False,
        user__is_superuser=False,
    )
    pending_dtr_count = pending_attendance_approval_count(AttendanceLog.objects.all())
    pending_daily_report_count = DailyReport.objects.filter(status=DailyReport.Status.SUBMITTED).count()
    pending_worksite_request_count = WorksiteLocation.objects.filter(
        Q(intern__isnull=False) | Q(company__isnull=False),
        approval_status=WorksiteLocation.ApprovalStatus.PENDING,
    ).count()
    pending_face_reenrollment_count = FaceReenrollmentRequest.objects.filter(
        status=FaceReenrollmentRequest.Status.PENDING,
    ).count()
    pending_face_submission_count = FaceEnrollmentSubmission.objects.filter(
        status=FaceEnrollmentSubmission.Status.PENDING,
    ).count()
    pending_company_verification_count = CompanyProfile.objects.filter(verified=False).count()
    intern_ids = list(
        InternProfile.objects.filter(
            user__role=User.Role.INTERN,
            user__is_staff=False,
            user__is_superuser=False,
        ).values_list("pk", flat=True)
    )
    approved_hours_by_intern = _approved_hours_by_intern(intern_ids)
    context = {
        "intern_count": len(intern_ids),
        "rendered_hours_cap": OJT_RENDERED_HOURS_CAP,
        "company_count": CompanyProfile.objects.count(),
        "active_placement_count": Application.objects.filter(
            intern_id__in=intern_ids,
            status=Application.Status.ACCEPTED,
        ).count(),
        "pending_application_count": Application.objects.filter(
            status__in=(Application.Status.SUBMITTED, Application.Status.REVIEWING),
        ).count(),
        "interns_at_hour_target_count": sum(
            hours >= OJT_RENDERED_HOURS_CAP
            for hours in approved_hours_by_intern.values()
        ),
        "total_approved_hours": round(sum(approved_hours_by_intern.values()), 2),
        "pending_dtr_count": pending_dtr_count,
        "pending_daily_report_count": pending_daily_report_count,
        "external_interns_without_worksite_count": external_interns.exclude(
            attendance_worksites__is_active=True,
        ).distinct().count(),
        "active_worksite_count": WorksiteLocation.objects.filter(is_active=True).count(),
        "pending_worksite_request_count": pending_worksite_request_count,
        "pending_face_reenrollment_count": pending_face_reenrollment_count,
        "pending_face_submission_count": pending_face_submission_count,
        "pending_face_review_count": pending_face_reenrollment_count + pending_face_submission_count,
        "pending_company_verification_count": pending_company_verification_count,
        "recent_activity": AuditLog.objects.select_related("actor").order_by("-created_at")[:8],
        "pending_approval_center_count": (
            pending_worksite_request_count
            + pending_face_reenrollment_count
            + pending_face_submission_count
            + pending_dtr_count
            + pending_daily_report_count
            + pending_company_verification_count
        ),
    }
    return render(request, "portal/coordinator/dashboard.html", context)


@role_required(User.Role.COORDINATOR)
def coordinator_attendance_export(request):
    logs = AttendanceLog.objects.select_related("intern__user").order_by("-work_date", "intern__user__last_name")
    return _attendance_csv_response(logs, "program-attendance-summary.csv")


@role_required(User.Role.COORDINATOR)
def audit_logs(request):
    logs = AuditLog.objects.select_related("actor").all()[:100]
    return render(request, "portal/admin/audit.html", {"logs": logs})


@role_required(User.Role.COORDINATOR)
def company_verification(request):
    companies = CompanyProfile.objects.select_related("user").order_by("verified", "organization")
    return render(request, "portal/admin/verify.html", {
        "companies": companies[:100],
        "unverified_count": companies.filter(verified=False).count(),
    })


@role_required(User.Role.COORDINATOR)
@require_POST
def verify_company(request, company_id, decision):
    if decision not in ("verify", "unverify"):
        return HttpResponseBadRequest("Invalid verification decision.")
    company = get_object_or_404(CompanyProfile, pk=company_id)
    company.verified = decision == "verify"
    company.save(update_fields=("verified",))
    audit(request.user, "company.verified" if company.verified else "company.unverified", company)
    messages.success(request, f"{company.organization} {decision} status updated.")
    return redirect("portal:admin_verify")


@role_required(User.Role.COORDINATOR)
def dtr_queue(request):
    logs = AttendanceLog.objects.select_related("intern__user").prefetch_related(
        "face_captures",
        "face_captures__reviewed_by",
        "intern__applications__company",
        "intern__attendance_worksites",
    ).order_by("-work_date", "-pk")
    search = request.GET.get("q", "").strip()
    selected_status = request.GET.get("status", "all")
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()

    if search:
        logs = logs.filter(
            Q(intern__user__first_name__icontains=search)
            | Q(intern__user__last_name__icontains=search)
            | Q(intern__user__username__icontains=search)
            | Q(intern__student_id__icontains=search)
        )
    parsed_date_from = parse_date(date_from)
    parsed_date_to = parse_date(date_to)
    if parsed_date_from:
        logs = logs.filter(work_date__gte=parsed_date_from)
    if parsed_date_to:
        logs = logs.filter(work_date__lte=parsed_date_to)

    pending_event = (
        Q(clock_in__isnull=False, time_in_approved=False)
        | Q(clock_out__isnull=False, time_out_approved=False)
        | Q(face_captures__review_status=AttendanceFaceCapture.ReviewStatus.PENDING)
    )
    if selected_status == "pending":
        logs = logs.filter(pending_event).distinct()
    elif selected_status == "approved":
        logs = logs.filter(time_in_approved=True, time_out_approved=True)
    elif selected_status == "incomplete":
        logs = logs.filter(Q(clock_in__isnull=True) | Q(clock_out__isnull=True))
    else:
        selected_status = "all"

    pending_dtr_count = pending_attendance_approval_count(AttendanceLog.objects.all())
    page_obj = Paginator(logs, 25).get_page(request.GET.get("page"))
    for log in page_obj:
        if log.intern.placement_type == InternProfile.PlacementType.EXTERNAL:
            log.company_label = f"External: {log.intern.external_host or 'host not entered'}"
        else:
            accepted_application = next(
                (
                    application
                    for application in log.intern.applications.all()
                    if application.status == Application.Status.ACCEPTED
                ),
                None,
            )
            if accepted_application and accepted_application.posting_id:
                company = accepted_application.company
                log.company_label = company.company_name or company.organization
            else:
                log.company_label = "No accepted company"
        log.worksite_label = next(
            (
                worksite.name
                for worksite in log.intern.attendance_worksites.all()
                if worksite.is_active
                and worksite.approval_status == WorksiteLocation.ApprovalStatus.APPROVED
            ),
            "",
        )
        has_pending_capture = bool(log.pending_time_in_face_capture or log.pending_time_out_face_capture)
        has_unapproved_time = bool(
            (log.clock_in and not log.time_in_approved)
            or (log.clock_out and not log.time_out_approved)
        )
        if has_pending_capture or has_unapproved_time:
            log.review_state = "Needs review"
            log.review_state_class = "status-warning"
        elif log.approved:
            log.review_state = "Approved"
            log.review_state_class = "status-good"
        elif log.clock_in or log.clock_out:
            log.review_state = "In progress"
            log.review_state_class = "status-neutral"
        else:
            log.review_state = "No time recorded"
            log.review_state_class = "status-neutral"

    query_params = request.GET.copy()
    query_params.pop("page", None)
    return render(request, "portal/coordinator/dtr_queue.html", {
        "page_obj": page_obj,
        "logs": page_obj.object_list,
        "pending_dtr_count": pending_dtr_count,
        "search": search,
        "selected_status": selected_status,
        "date_from": date_from,
        "date_to": date_to,
        "query_string": query_params.urlencode(),
        "now": timezone.now(),
    })


@role_required(User.Role.COORDINATOR)
@require_POST
def approve_dtr(request, log_id):
    log = get_object_or_404(AttendanceLog, pk=log_id)
    return _approve_attendance_time(request, log, "portal:dtr_queue", "attendance.approved")


@role_required(User.Role.COORDINATOR)
def scorecards(request):
    interns = _intern_profiles_base().select_related("user").order_by("user__last_name", "user__first_name")
    _raise_for_unavailable_scorecard_intern(interns, request)
    selection_form = ScorecardSelectionForm(
        request.POST if request.method == "POST" else None,
        interns=interns,
        initial={"week_start": request.GET.get("week", "")},
    )
    form = ScorecardForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        if selection_form.is_valid():
            selected_intern = selection_form.cleaned_data["intern_id"]
            week_start = selection_form.cleaned_data["week_start"]
            scorecard = Scorecard.objects.filter(
                company__isnull=True,
                intern=selected_intern,
                week_start=week_start,
            ).first()
            form = ScorecardForm(request.POST, instance=scorecard)
            if form.is_valid():
                scorecard = form.save(commit=False)
                scorecard.reviewer = request.user
                scorecard.intern = selected_intern
                scorecard.week_start = week_start
                try:
                    with transaction.atomic():
                        scorecard.save()
                except IntegrityError:
                    messages.error(request, "A scorecard for this intern and week was just saved. Refresh before editing.")
                else:
                    audit(request.user, "scorecard.saved", scorecard)
                    messages.success(request, "Scorecard saved.")
                    return redirect("portal:scorecards")
    return render(request, "portal/coordinator/scorecards.html", {
        "interns": interns,
        "scorecards": Scorecard.objects.filter(company__isnull=True).select_related("intern__user", "reviewer")[:50],
        "selection_form": selection_form,
        "form": form,
    })


def _raise_for_unavailable_scorecard_intern(interns, request):
    intern_id = request.POST.get("intern_id", "")
    if intern_id.isdecimal() and len(intern_id) <= 19:
        numeric_id = int(intern_id)
        if numeric_id <= 9223372036854775807 and not interns.filter(pk=numeric_id).exists():
            raise Http404


@role_required(User.Role.COORDINATOR)
def analytics(request):
    context = {
        "applications_by_status": Application.objects.values("status").annotate(total=Count("id")).order_by("status"),
        "attendance_by_status": AttendanceLog.objects.values("status").annotate(total=Count("id")).order_by("status"),
        "average_score": Scorecard.objects.aggregate(value=Avg("technical")) ["value"],
        "risk_by_level": RiskAssessment.objects.values("level").annotate(total=Count("id")).order_by("level"),
        "risk_assessments": RiskAssessment.objects.select_related("intern__user").order_by("-assessment_date", "-risk_score")[:50],
    }
    return render(request, "portal/coordinator/analytics.html", context)
