def portal_context(request):
    if not request.user.is_authenticated:
        return {
            "pending_dtr_count": 0,
            "pending_daily_report_count": 0,
            "is_admin": False,
        }
    from .models import (
        AttendanceLog,
        CompanyProfile,
        DailyReport,
        FaceEnrollmentSubmission,
        FaceReenrollmentRequest,
        WorksiteLocation,
        pending_attendance_approval_count,
    )
    from django.db.models import Q

    if request.user.is_admin and request.user.role != "company":
        pending_dtr = pending_attendance_approval_count(AttendanceLog.objects.all())
        pending_reports = DailyReport.objects.filter(status=DailyReport.Status.SUBMITTED).count()
        pending_worksites = WorksiteLocation.objects.filter(
            Q(intern__isnull=False) | Q(company__isnull=False),
            approval_status=WorksiteLocation.ApprovalStatus.PENDING,
        ).count()
        pending_face = (
            FaceEnrollmentSubmission.objects.filter(status=FaceEnrollmentSubmission.Status.PENDING).count()
            + FaceReenrollmentRequest.objects.filter(status=FaceReenrollmentRequest.Status.PENDING).count()
        )
        pending_companies = CompanyProfile.objects.filter(verified=False).count()
        return {
            "pending_dtr_count": pending_dtr,
            "pending_daily_report_count": pending_reports,
            "pending_worksite_count": pending_worksites,
            "pending_approval_count": pending_worksites + pending_face + pending_dtr + pending_reports + pending_companies,
            "is_admin": True,
            "company_approved": False,
        }
    if request.user.role == "company":
        company_approved = CompanyProfile.objects.filter(user=request.user, verified=True).exists()
        if not company_approved:
            return {
                "pending_dtr_count": 0,
                "pending_daily_report_count": 0,
                "is_admin": False,
                "company_approved": False,
            }
        from .models import Application

        company_logs = AttendanceLog.objects.filter(
            intern__placement_type="platform",
            intern__applications__company__user=request.user,
            intern__applications__in=Application.objects.active_placements().filter(company__user=request.user),
        ).distinct()
        return {
            "pending_dtr_count": pending_attendance_approval_count(company_logs),
            "pending_daily_report_count": 0,
            "is_admin": False,
            "company_approved": True,
        }
    return {
        "pending_dtr_count": 0,
        "pending_daily_report_count": 0,
        "is_admin": False,
        "company_approved": False,
    }
