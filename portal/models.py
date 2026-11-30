from datetime import timedelta

from django.conf import settings
from django.core.validators import MaxLengthValidator, MaxValueValidator, MinValueValidator, RegexValidator
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import DurationField, ExpressionWrapper, F, Q, Sum
from django.db.models.functions import TruncWeek
from django.utils import timezone

from accounts.validators import validate_person_name, validate_philippine_phone_number

from .validators import FileSizeAndTypeValidator, ResumeFileValidator


def face_capture_image_expiry():
    return timezone.now() + timedelta(days=30)


FACE_CONSENT_VERSION = "v2"
OJT_RENDERED_HOURS_CAP = 486
INSTITUTION_NAME = "Richwell Colleges, Incorporated"
INTERN_COURSE_PROGRAM = "Bachelor of Science Major in Information System"
REGISTRATION_YEAR_LEVEL_CHOICES = (
    (3, "3rd Year"),
    (4, "4th Year"),
)
YEAR_SECTION_MAP = {
    3: ("3-1", "3-2"),
    4: ("4-1", "4-2"),
}


class AttendanceLogQuerySet(models.QuerySet):
    def approved(self):
        return self.filter(
            time_in_approved=True,
            time_out_approved=True,
            clock_in__isnull=False,
            clock_out__gt=F("clock_in"),
        )

    def _approved_duration_expression(self):
        return ExpressionWrapper(
            F("clock_out") - F("clock_in"),
            output_field=DurationField(),
        )

    def approved_hours_by_day(self):
        return self.approved().values("work_date").annotate(
            total_duration=Sum(self._approved_duration_expression()),
        ).order_by("work_date")

    def approved_hours_by_week(self):
        return self.approved().annotate(
            week_start=TruncWeek("work_date"),
        ).values("week_start").annotate(
            total_duration=Sum(self._approved_duration_expression()),
        ).order_by("week_start")

    def approved_hours_for_period(self, starts_on, ends_on):
        return self.approved().filter(
            work_date__range=(starts_on, ends_on),
        ).aggregate(
            total_duration=Sum(self._approved_duration_expression()),
        )["total_duration"]


class InternProfile(models.Model):
    class PlacementType(models.TextChoices):
        PLATFORM = "platform", "Company using Fieldwork"
        EXTERNAL = "external", "External company (not using Fieldwork)"

    class YearLevel(models.IntegerChoices):
        FIRST_YEAR = 1, "1st Year"
        SECOND_YEAR = 2, "2nd Year"
        THIRD_YEAR = 3, "3rd Year"
        FOURTH_YEAR = 4, "4th Year"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="intern_profile")
    student_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    university = models.CharField(max_length=180, blank=True)
    course = models.CharField(max_length=180, blank=True)
    year_level = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        choices=YearLevel.choices,
        validators=[MinValueValidator(1), MaxValueValidator(4)],
    )
    section = models.CharField(max_length=16, blank=True, default="")
    placement_type = models.CharField(
        max_length=12,
        choices=PlacementType.choices,
        default=PlacementType.PLATFORM,
    )
    external_host = models.CharField(max_length=180, blank=True)
    resume = models.FileField(upload_to="resumes/%Y/%m/", blank=True, validators=[ResumeFileValidator()])
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if self.student_id == "":
            self.student_id = None
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Intern profile: {self.user}"


class FaceEnrollment(models.Model):
    intern = models.OneToOneField(
        InternProfile,
        on_delete=models.CASCADE,
        related_name="face_enrollment",
    )
    encrypted_embedding = models.BinaryField()
    enrolled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="face_enrollments_created",
    )
    consent_confirmed_at = models.DateTimeField()
    consent_text_version = models.CharField(max_length=16, default=FACE_CONSENT_VERSION)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Face enrollment: {self.intern}"


class FaceEnrollmentSubmission(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        RETAKE_REQUESTED = "retake_requested", "Retake requested"

    intern = models.ForeignKey(
        InternProfile,
        on_delete=models.CASCADE,
        related_name="face_enrollment_submissions",
    )
    encrypted_embedding = models.BinaryField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    submitted_at = models.DateTimeField(default=timezone.now)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="face_enrollment_submissions_reviewed",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_reason = models.TextField(blank=True, default="")

    class Meta:
        ordering = ("-submitted_at", "-pk")
        constraints = [
            models.UniqueConstraint(
                fields=("intern",),
                condition=Q(status="pending"),
                name="one_pending_face_submission_per_intern",
            ),
        ]

    def __str__(self):
        return f"Face enrollment submission: {self.intern} ({self.status})"


class FaceReenrollmentRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending admin approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        COMPLETED = "completed", "Completed"
        ADMIN_REQUESTED = "admin_requested", "Retake requested by Admin"

    intern = models.ForeignKey(
        InternProfile,
        on_delete=models.CASCADE,
        related_name="face_reenrollment_requests",
    )
    reason = models.CharField(max_length=500)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    review_reason = models.TextField(blank=True, default="")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_face_reenrollment_requests",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"Face re-registration request: {self.intern}"


class OJTRequirement(models.Model):
    class Category(models.TextChoices):
        SCHOOL = "school", "School and academic"
        LEGAL = "legal", "Legal and health"
        APPLICATION = "application", "Application"
        ROLE_SPECIFIC = "role_specific", "Company or role-specific"

    class Status(models.TextChoices):
        NOT_SUBMITTED = "not_submitted", "Not submitted"
        SUBMITTED = "submitted", "Awaiting review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Changes requested"

    intern = models.ForeignKey(InternProfile, on_delete=models.CASCADE, related_name="ojt_requirements")
    category = models.CharField(max_length=20, choices=Category.choices)
    title = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    is_required = models.BooleanField(default=False)
    document = models.FileField(
        upload_to="ojt_requirements/%Y/%m/",
        blank=True,
        validators=[FileSizeAndTypeValidator()],
    )
    company = models.ForeignKey(
        "CompanyProfile",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="ojt_documents",
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.NOT_SUBMITTED)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ojt_requirement_reviews",
    )
    review_note = models.TextField(blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("category", "title")
        constraints = [
            models.UniqueConstraint(
                fields=("intern", "title"),
                condition=Q(company__isnull=True),
                name="uniq_ojt_baseline_requirement_intern_title",
            ),
            models.UniqueConstraint(
                fields=("intern", "company", "title"),
                condition=Q(company__isnull=False),
                name="uniq_ojt_company_requirement_intern_title",
            ),
        ]

    def __str__(self):
        return f"{self.title} — {self.intern}"


class CompanyProfile(models.Model):
    class IndustryType(models.TextChoices):
        IT = "it", "IT"
        GOVERNMENT = "government", "Government"
        MANUFACTURING = "manufacturing", "Manufacturing"
        CORPORATE = "corporate", "Corporate"
        OTHER = "other", "Other"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="company_profile")
    organization = models.CharField(max_length=180)
    website = models.URLField(blank=True)
    address = models.CharField(max_length=255, blank=True)
    company_name = models.CharField(max_length=180, blank=True)
    company_address = models.TextField(default="")
    barangay = models.CharField(max_length=100, default="")
    city_municipality = models.CharField(max_length=120, default="")
    province = models.CharField(max_length=120, default="")
    province_code = models.CharField(max_length=16, blank=True, default="")
    city_municipality_code = models.CharField(max_length=16, blank=True, default="")
    barangay_code = models.CharField(max_length=16, blank=True, default="")
    postal_code = models.CharField(
        max_length=4,
        blank=True,
        validators=[RegexValidator(r"^[0-9]{4}$", "Enter a 4-digit Philippine postal code.")],
    )
    industry_type = models.CharField(max_length=32, choices=IndustryType.choices, blank=True)
    contact_person_name = models.CharField(
        max_length=180,
        blank=True,
        validators=[validate_person_name],
    )
    contact_person_position = models.CharField(max_length=120, blank=True)
    official_email = models.EmailField(blank=True)
    contact_number = models.CharField(
        max_length=32,
        blank=True,
        validators=[validate_philippine_phone_number],
    )
    company_website = models.URLField(blank=True)
    moa_reference_number = models.CharField(max_length=120, blank=True)
    verified = models.BooleanField(default=False)

    def save(self, *args, **kwargs):
        self.company_name = self.company_name or self.organization
        self.organization = self.company_name
        self.company_address = self.company_address or self.address
        self.address = self.company_address
        self.company_website = self.company_website or self.website
        self.website = self.company_website
        super().save(*args, **kwargs)

    def __str__(self):
        return self.company_name or self.organization


class WorksiteLocation(models.Model):
    class ApprovalStatus(models.TextChoices):
        PENDING = "pending", "Pending admin review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        RESUBMISSION_REQUESTED = "resubmission_requested", "Resubmission requested"

    company = models.ForeignKey(
        CompanyProfile,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="worksites",
    )
    intern = models.ForeignKey(
        InternProfile,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="attendance_worksites",
    )
    application = models.ForeignKey(
        "Application",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="worksite_locations",
    )
    name = models.CharField(max_length=120)
    address = models.CharField(max_length=255)
    latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        validators=[MinValueValidator(-90), MaxValueValidator(90)],
    )
    longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        validators=[MinValueValidator(-180), MaxValueValidator(180)],
    )
    radius_meters = models.PositiveSmallIntegerField(
        default=100,
        validators=[MinValueValidator(10), MaxValueValidator(5000)],
    )
    reported_accuracy_meters = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
    )
    approval_status = models.CharField(
        max_length=24,
        choices=ApprovalStatus.choices,
        default=ApprovalStatus.APPROVED,
        db_index=True,
    )
    rejection_reason = models.TextField(blank=True, default="")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="worksite_locations_reviewed",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="worksite_locations_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("name",)
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(company__isnull=False, intern__isnull=True)
                    | Q(company__isnull=True, intern__isnull=False)
                ),
                name="worksite_has_one_owner",
            ),
            models.UniqueConstraint(
                fields=("intern",),
                condition=Q(intern__isnull=False, approval_status="pending"),
                name="one_pending_intern_worksite",
            ),
        ]

    def __str__(self):
        return self.name


class AcademicPeriod(models.Model):
    class Period(models.TextChoices):
        PRELIM = "prelim", "Prelim"
        MIDTERM = "midterm", "Midterm"
        PRE_FINAL = "pre_final", "Pre-Final"
        FINAL = "final", "Final"

    academic_year = models.CharField(max_length=32)
    period = models.CharField(max_length=12, choices=Period.choices)
    starts_on = models.DateField()
    ends_on = models.DateField()

    def clean(self):
        super().clean()
        if self.starts_on and self.ends_on and self.ends_on < self.starts_on:
            raise ValidationError({"ends_on": "The end date must be on or after the start date."})

    class Meta:
        ordering = ("starts_on", "period")
        constraints = [
            models.UniqueConstraint(
                fields=("academic_year", "period"),
                name="uniq_academic_year_period",
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.starts_on and self.ends_on and self.ends_on < self.starts_on:
            errors["ends_on"] = "The end date must be on or after the start date."
        if self.starts_on and self.ends_on:
            overlaps = AcademicPeriod.objects.exclude(pk=self.pk).filter(
                starts_on__lte=self.ends_on,
                ends_on__gte=self.starts_on,
            )
            if overlaps.exists():
                errors["starts_on"] = "Academic period date ranges cannot overlap."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.academic_year} {self.get_period_display()}"


class CompanyRequirement(models.Model):
    company = models.ForeignKey(CompanyProfile, on_delete=models.CASCADE, related_name="requirements")
    title = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("title",)
        constraints = [
            models.UniqueConstraint(fields=("company", "title"), name="uniq_company_requirement_title")
        ]

    def __str__(self):
        return f"{self.title} — {self.company}"


class Posting(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        CLOSED = "closed", "Closed"

    company = models.ForeignKey(CompanyProfile, on_delete=models.CASCADE, related_name="postings")
    title = models.CharField(max_length=180)
    description = models.TextField()
    location = models.CharField(max_length=180)
    remote = models.BooleanField(default=False)
    openings = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
    )
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def clean(self):
        super().clean()
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValidationError({"end_date": "The end date must be on or after the start date."})

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return self.title


class ApplicationQuerySet(models.QuerySet):
    def active_placements(self):
        return self.filter(status="accepted").filter(
            Q(admin_review_required=False) | Q(placement_verified_at__isnull=False)
        )

    def waiting_for_admin_review(self):
        return self.filter(
            status="accepted",
            admin_review_required=True,
            placement_verified_at__isnull=True,
        )


class Application(models.Model):
    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Submitted"
        REVIEWING = "reviewing", "Reviewing"
        ACCEPTED = "accepted", "Accepted"
        REJECTED = "rejected", "Rejected"
        WITHDRAWN = "withdrawn", "Withdrawn"

    intern = models.ForeignKey(InternProfile, on_delete=models.CASCADE, related_name="applications")
    company = models.ForeignKey(
        CompanyProfile,
        on_delete=models.CASCADE,
        related_name="application_records",
    )
    # Nullable for direct applications. Historical opportunity applications keep
    # their Posting reference and are backfilled with the same Company.
    posting = models.ForeignKey(
        Posting,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="applications",
    )
    assigned_worksite = models.ForeignKey(
        WorksiteLocation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_applications",
    )
    cover_letter = models.TextField(blank=True, validators=[MaxLengthValidator(3000)])
    resume = models.FileField(upload_to="applications/%Y/%m/", validators=[ResumeFileValidator()], blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.SUBMITTED, db_index=True)
    rejection_reason = models.TextField(blank=True, default="")
    admin_review_required = models.BooleanField(default=False)
    placement_verified_at = models.DateTimeField(null=True, blank=True)
    placement_verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="placements_verified",
    )
    admin_review_reason = models.TextField(blank=True, default="")
    submitted_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    objects = ApplicationQuerySet.as_manager()

    def clean_fields(self, exclude=None):
        # Historical Posting applications can still be submitted through the
        # compatibility route. Resolve their Company before required-field
        # validation runs for the new direct-application relation.
        if self.posting_id and self.company_id is None:
            self.company_id = self.posting.company_id
        super().clean_fields(exclude=exclude)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("intern", "posting"), name="uniq_application_intern_posting"),
            models.UniqueConstraint(
                fields=("intern", "company"),
                condition=Q(
                    posting__isnull=True,
                    status__in=("submitted", "reviewing", "accepted"),
                ),
                name="uniq_active_direct_company_application",
            ),
        ]
        ordering = ("-submitted_at",)

    def clean(self):
        super().clean()
        if self.posting_id:
            if self.company_id is None:
                self.company_id = self.posting.company_id
            elif self.posting.company_id != self.company_id:
                raise ValidationError({"posting": "This opportunity belongs to another Company."})
        if self.assigned_worksite_id:
            worksite = self.assigned_worksite
            if (
                worksite.company_id != self.company_id
                or worksite.intern_id is not None
                or worksite.approval_status != WorksiteLocation.ApprovalStatus.APPROVED
                or not worksite.is_active
            ):
                raise ValidationError({"assigned_worksite": "Choose an active, approved worksite owned by this Company."})

    def save(self, *args, **kwargs):
        if self.posting_id and self.company_id is None:
            self.company_id = self.posting.company_id
        super().save(*args, **kwargs)

    @property
    def placement_approved(self):
        return (
            self.status == self.Status.ACCEPTED
            and (not self.admin_review_required or self.placement_verified_at is not None)
        )

    @property
    def is_waiting_for_admin_review(self):
        return (
            self.status == self.Status.ACCEPTED
            and self.admin_review_required
            and self.placement_verified_at is None
        )


class AttendanceLog(models.Model):
    class Status(models.TextChoices):
        PRESENT = "present", "Present"
        LATE = "late", "Late"
        EXCUSED = "excused", "Excused"

    class FaceCheckStatus(models.TextChoices):
        NOT_ATTEMPTED = "not_attempted", "Not attempted"
        NOT_CAPTURED = "not_captured", "No camera image"
        NOT_ENROLLED = "not_enrolled", "No face enrollment"
        CONSENT_REQUIRED = "consent_required", "Updated consent required"
        MATCHED = "matched", "Match candidate"
        NEAR_MATCH = "near_match", "Near match; Admin review required"
        NOT_MATCHED = "not_matched", "No match candidate"
        UNAVAILABLE = "unavailable", "Could not check"
        ERROR = "error", "Check error"

    intern = models.ForeignKey(InternProfile, on_delete=models.CASCADE, related_name="attendance_logs")
    work_date = models.DateField(default=timezone.localdate)
    clock_in = models.DateTimeField(null=True, blank=True)
    clock_out = models.DateTimeField(null=True, blank=True)
    clock_in_face_status = models.CharField(
        max_length=16,
        choices=FaceCheckStatus.choices,
        default=FaceCheckStatus.NOT_ATTEMPTED,
    )
    clock_in_face_score = models.FloatField(null=True, blank=True)
    clock_out_face_status = models.CharField(
        max_length=16,
        choices=FaceCheckStatus.choices,
        default=FaceCheckStatus.NOT_ATTEMPTED,
    )
    clock_out_face_score = models.FloatField(null=True, blank=True)
    clock_in_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    clock_in_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    clock_in_within_location = models.BooleanField(null=True, blank=True, default=None)
    clock_in_distance_meters = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    clock_in_allowed_radius_meters = models.PositiveSmallIntegerField(null=True, blank=True)
    clock_in_location_reason = models.TextField(blank=True)
    clock_out_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    clock_out_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    clock_out_within_location = models.BooleanField(null=True, blank=True, default=None)
    clock_out_distance_meters = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    clock_out_allowed_radius_meters = models.PositiveSmallIntegerField(null=True, blank=True)
    clock_out_location_reason = models.TextField(blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PRESENT)
    time_in_approved = models.BooleanField(default=False)
    time_out_approved = models.BooleanField(default=False)
    notes = models.CharField(max_length=255, blank=True)
    objects = AttendanceLogQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("intern", "work_date"), name="uniq_attendance_intern_day"),
            models.UniqueConstraint(
                fields=("intern",),
                condition=Q(clock_in__isnull=False, clock_out__isnull=True),
                name="uniq_active_attendance_per_intern",
            ),
        ]
        ordering = ("-work_date",)

    @property
    def hours_worked(self):
        if not self.clock_in or not self.clock_out:
            return 0
        return round(max((self.clock_out - self.clock_in).total_seconds(), 0) / 3600, 2)

    @property
    def approved_hours_worked(self):
        if not self.approved:
            return 0
        return self.hours_worked

    @property
    def approved(self):
        return self.time_in_approved and self.time_out_approved

    @property
    def pending_time_in_face_capture(self):
        return next(
            (
                capture
                for capture in self.face_captures.all()
                if capture.event == AttendanceFaceCapture.Event.TIME_IN
                and capture.review_status == AttendanceFaceCapture.ReviewStatus.PENDING
            ),
            None,
        )

    @property
    def pending_time_out_face_capture(self):
        return next(
            (
                capture
                for capture in self.face_captures.all()
                if capture.event == AttendanceFaceCapture.Event.TIME_OUT
                and capture.review_status == AttendanceFaceCapture.ReviewStatus.PENDING
            ),
            None,
        )


class AttendanceFaceCapture(models.Model):
    class Event(models.TextChoices):
        TIME_IN = "time_in", "Time in"
        TIME_OUT = "time_out", "Time out"

    class ReviewStatus(models.TextChoices):
        NOT_REQUIRED = "not_required", "No approval required"
        PENDING = "pending", "Awaiting company/admin approval"
        APPROVED = "approved", "Approved by company/admin"
        REJECTED = "rejected", "Rejected by company/admin"

    class LocationStatus(models.TextChoices):
        UNKNOWN = "unknown", "Location status not recorded"
        INSIDE = "inside", "Within worksite radius"
        OUTSIDE = "outside", "Outside worksite radius"
        UNCERTAIN = "uncertain", "Uncertain GPS reading"
        UNAVAILABLE = "unavailable", "GPS unavailable"

    attendance_log = models.ForeignKey(
        AttendanceLog,
        on_delete=models.CASCADE,
        related_name="face_captures",
    )
    event = models.CharField(max_length=8, choices=Event.choices)
    face_status = models.CharField(max_length=16, choices=AttendanceLog.FaceCheckStatus.choices)
    face_score = models.FloatField(null=True, blank=True)
    encrypted_image = models.BinaryField(null=True, blank=True)
    image_expires_at = models.DateTimeField(default=face_capture_image_expiry)
    captured_at = models.DateTimeField(default=timezone.now)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    accuracy_meters = models.DecimalField(max_digits=10, decimal_places=1, null=True, blank=True)
    location_status = models.CharField(
        max_length=12,
        choices=LocationStatus.choices,
        default=LocationStatus.UNKNOWN,
    )
    distance_meters = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    allowed_radius_meters = models.PositiveSmallIntegerField(null=True, blank=True)
    location_reason = models.TextField(blank=True)
    review_status = models.CharField(
        max_length=12,
        choices=ReviewStatus.choices,
        default=ReviewStatus.PENDING,
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_attendance_face_captures",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-captured_at",)

    def __str__(self):
        return f"{self.get_event_display()} face capture: {self.attendance_log}"


def pending_attendance_approval_count(logs):
    pending_captures = AttendanceFaceCapture.objects.filter(
        attendance_log__in=logs,
        review_status=AttendanceFaceCapture.ReviewStatus.PENDING,
    ).count()
    legacy_time_in = logs.filter(
        clock_in__isnull=False,
        time_in_approved=False,
        face_captures__isnull=True,
    ).distinct().count()
    legacy_time_out = logs.filter(
        clock_out__isnull=False,
        time_out_approved=False,
        face_captures__isnull=True,
    ).distinct().count()
    return pending_captures + legacy_time_in + legacy_time_out


class DailyReport(models.Model):
    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Awaiting admin review"
        REVIEWED = "reviewed", "Reviewed"
        CHANGES_REQUESTED = "changes_requested", "Changes requested"

    intern = models.ForeignKey(InternProfile, on_delete=models.CASCADE, related_name="daily_reports")
    work_date = models.DateField(default=timezone.localdate)
    accomplishments = models.TextField()
    challenges = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SUBMITTED)
    supervisor_feedback = models.TextField(blank=True)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_daily_reports",
    )
    submitted_at = models.DateTimeField(default=timezone.now)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-work_date",)


class WeeklyReport(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SUBMITTED = "submitted", "Submitted"
        REVIEWED = "reviewed", "Reviewed"

    intern = models.ForeignKey(InternProfile, on_delete=models.CASCADE, related_name="weekly_reports")
    week_start = models.DateField()
    accomplishments = models.TextField()
    challenges = models.TextField(blank=True)
    next_week_plan = models.TextField(blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.SUBMITTED)
    submitted_at = models.DateTimeField(default=timezone.now)
    supervisor_feedback = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("intern", "week_start"), name="uniq_report_intern_week")]
        ordering = ("-week_start",)


class Scorecard(models.Model):
    intern = models.ForeignKey(InternProfile, on_delete=models.CASCADE, related_name="scorecards")
    company = models.ForeignKey(CompanyProfile, on_delete=models.CASCADE, null=True, blank=True, related_name="scorecards")
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="issued_scorecards")
    week_start = models.DateField()
    technical = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    communication = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    initiative = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    reliability = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    feedback = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("intern", "week_start"),
                condition=Q(company__isnull=True),
                name="uniq_scorecard_intern_week",
            ),
            models.UniqueConstraint(
                fields=("company", "intern", "week_start"),
                condition=Q(company__isnull=False),
                name="uniq_company_scorecard_intern_week",
            ),
        ]
        ordering = ("-week_start",)

    @property
    def average(self):
        return round((self.technical + self.communication + self.initiative + self.reliability) / 4, 2)


class RiskAssessment(models.Model):
    class Level(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"

    intern = models.ForeignKey(InternProfile, on_delete=models.CASCADE, related_name="risk_assessments")
    assessment_date = models.DateField(default=timezone.localdate)
    risk_score = models.PositiveSmallIntegerField(validators=[MaxValueValidator(100)])
    level = models.CharField(max_length=8, choices=Level.choices)
    indicators = models.JSONField(default=list, blank=True)
    model_version = models.CharField(max_length=32, default="rules-v1")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("intern", "assessment_date"), name="uniq_risk_intern_day")]
        ordering = ("-assessment_date",)


class AuditLog(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=80, db_index=True)
    object_type = models.CharField(max_length=120)
    object_id = models.CharField(max_length=80, blank=True)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.action}: {self.object_type} {self.object_id}" 
