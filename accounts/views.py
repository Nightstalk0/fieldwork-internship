from datetime import timedelta
import logging
import secrets
from smtplib import SMTPException

from django.conf import settings
from django.contrib.auth import login as auth_login, logout
from django.contrib.auth.hashers import make_password
from django.contrib.auth.views import LoginView
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from portal.models import CompanyProfile, INSTITUTION_NAME, InternProfile

from .email_backends import email_delivery_context
from .locations import (
    get_barangays_for_city,
    get_cities_for_province,
    get_city,
    get_province_name,
    get_provinces,
)

from .forms import (
    CompanyRegistrationForm,
    ContactCorrectionForm,
    ContactVerificationForm,
    InternRegistrationForm,
    LoginForm,
    PasswordResetRequestForm,
    PasswordResetSetPasswordForm,
    PasswordResetVerifyForm,
)
from .models import ContactVerificationCode, PasswordResetCode, PendingRegistration, User

LOGGER = logging.getLogger(__name__)
PASSWORD_RESET_SESSION_KEYS = (
    "password_reset_email",
    "password_reset_code_id",
    "password_reset_user_id",
)
CONTACT_VERIFICATION_USER_SESSION_KEY = "contact_verification_user_id"
CONTACT_VERIFICATION_DELIVERY_SESSION_KEY = "contact_verification_delivery_status"
PENDING_REGISTRATION_SESSION_KEY = "pending_registration_id_v2"
PASSWORD_RESET_GENERIC_MESSAGE = (
    "If an active account matches that email, a valid recovery code will be available if email delivery succeeds. "
    "Enter the latest code you receive. For privacy, this page does not confirm whether an account exists."
)


def _registration_email_is_available(email, *, user=None, pending=None):
    users = User.objects.filter(email__iexact=email)
    companies = CompanyProfile.objects.filter(official_email__iexact=email)
    pending_registrations = PendingRegistration.objects.filter(email__iexact=email)
    if user:
        users = users.exclude(pk=user.pk)
        companies = companies.exclude(user=user)
    if pending:
        pending_registrations = pending_registrations.exclude(pk=pending.pk)
    return not (users.exists() or companies.exists() or pending_registrations.exists())


def _contact_resend_wait(code, now=None):
    if not code or not code.last_sent_at:
        return 0
    now = now or timezone.now()
    elapsed = now - code.last_sent_at
    if elapsed >= timedelta(seconds=ContactVerificationCode.RESEND_WINDOW_SECONDS):
        return 0
    cooldown = (
        ContactVerificationCode.INITIAL_RESEND_COOLDOWN_SECONDS
        if code.resend_count < ContactVerificationCode.LONG_COOLDOWN_AFTER_RESENDS
        else ContactVerificationCode.LONG_RESEND_COOLDOWN_SECONDS
    )
    return max(0, cooldown - int(elapsed.total_seconds()))


def _issue_contact_verification_code(user, *, request=None, target_email=None, is_resend=False):
    if not settings.EMAIL_DELIVERY_CONFIGURED:
        return "unconfigured", 0
    now = timezone.now()
    raw_code = None
    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        if locked_user.is_active or locked_user.email_verified_at:
            return "already_verified", 0

        email = (target_email or locked_user.email or "").strip().lower()
        if not email:
            return "unavailable", 0
        code = ContactVerificationCode.objects.select_for_update().filter(user=locked_user).first()
        resend_count = code.resend_count if code else 0
        if is_resend and code:
            wait_seconds = _contact_resend_wait(code, now)
            if wait_seconds:
                return "cooldown", wait_seconds
            if now - code.last_sent_at >= timedelta(seconds=ContactVerificationCode.RESEND_WINDOW_SECONDS):
                resend_count = 0
        if email != locked_user.email and not _registration_email_is_available(email, user=locked_user):
            return "duplicate", 0

        if email != locked_user.email:
            locked_user.email = email
            locked_user.save(update_fields=("email",))
            profile = CompanyProfile.objects.select_for_update().filter(user=locked_user).first()
            if profile:
                profile.official_email = email
                profile.save(update_fields=("official_email",))

        raw_code = f"{secrets.randbelow(1_000_000):06d}"
        salt = secrets.token_hex(16)
        defaults = {
            "email": email,
            "salt": salt,
            "code_hash": ContactVerificationCode.hash_code(salt, raw_code),
            "created_at": now,
            "last_sent_at": now,
            "expires_at": now + timedelta(minutes=ContactVerificationCode.CODE_TTL_MINUTES),
            "consumed_at": None,
            "failed_attempts": 0,
            "resend_count": resend_count + 1 if is_resend else resend_count,
        }
        if code:
            for field_name, value in defaults.items():
                setattr(code, field_name, value)
            code.save(update_fields=tuple(defaults))
        else:
            code = ContactVerificationCode.objects.create(user=locked_user, **defaults)

    subject = "Verify your Richwell Fieldwork account"
    verify_url = request.build_absolute_uri(reverse("accounts:verify_contact")) if request else ""
    display_name = user.get_full_name() or user.username
    message = (
        f"Hello {display_name},\n\n"
        "Enter this one-time code to verify your email address and activate your Fieldwork account:\n\n"
        f"{raw_code}\n\n"
        f"The code expires in {ContactVerificationCode.CODE_TTL_MINUTES} minutes and can only be used once.\n"
        f"If you did not create this account, you can ignore this message.\n\nVerify your account: {verify_url}"
    )
    try:
        delivery_context = {
            "workflow_stage": "contact_verification_resend" if is_resend else "contact_verification",
            "attempt_id": secrets.token_hex(8),
            "request_time": timezone.now().isoformat(),
        }
        with email_delivery_context(**delivery_context):
            sent_count = send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [email], fail_silently=False)
        if sent_count != 1:
            raise OSError("Email provider did not confirm delivery.")
    except Exception:
        LOGGER.exception("Failed to send account verification email for user %s.", user.pk)
        return "delivery_error", 0
    return "sent", 0


def _issue_pending_registration_code(pending, *, request=None, target_email=None, is_resend=False):
    if not settings.EMAIL_DELIVERY_CONFIGURED:
        return "unconfigured", 0
    now = timezone.now()
    with transaction.atomic():
        locked = PendingRegistration.objects.select_for_update().get(pk=pending.pk)
        email = (target_email or locked.email or "").strip().lower()
        if not email:
            return "unavailable", 0
        if is_resend and locked.last_sent_at:
            wait = _contact_resend_wait(locked, now)
            if wait:
                return "cooldown", wait
        if email != locked.email:
            if not _registration_email_is_available(email, pending=locked):
                return "duplicate", 0
            data = locked.get_registration_data()
            data["email"] = email
            if locked.role == User.Role.COMPANY:
                data["official_email"] = email
            locked.email = email
            locked.set_registration_data(data)

        if locked.last_sent_at and now - locked.last_sent_at >= timedelta(seconds=locked.RESEND_WINDOW_SECONDS):
            resend_count = 0
        else:
            resend_count = locked.resend_count
        raw_code = f"{secrets.randbelow(1_000_000):06d}"
        salt = secrets.token_hex(16)
        locked.salt = salt
        locked.code_hash = PendingRegistration.hash_code(salt, raw_code)
        locked.last_sent_at = now
        locked.expires_at = now + timedelta(minutes=PendingRegistration.CODE_TTL_MINUTES)
        locked.consumed_at = None
        locked.failed_attempts = 0
        locked.resend_count = resend_count + 1 if is_resend else resend_count
        locked.save(update_fields=(
            "email", "encrypted_registration_data", "salt", "code_hash", "last_sent_at",
            "expires_at", "consumed_at", "failed_attempts", "resend_count",
        ))

    data = locked.get_registration_data()
    display_name = " ".join((data.get("first_name", ""), data.get("last_name", ""))).strip() or locked.username
    verify_url = request.build_absolute_uri(reverse("accounts:verify_contact")) if request else ""
    message = (
        f"Hello {display_name},\n\n"
        "Enter this one-time code to verify your email address and complete your Fieldwork registration:\n\n"
        f"{raw_code}\n\n"
        f"The code expires in {PendingRegistration.CODE_TTL_MINUTES} minutes and can only be used once.\n"
        "If you did not start this registration, you can ignore this message.\n\n"
        f"Continue registration: {verify_url}"
    )
    try:
        delivery_context = {
            "workflow_stage": "registration_verification_resend" if is_resend else "registration_verification",
            "attempt_id": secrets.token_hex(8),
            "request_time": timezone.now().isoformat(),
        }
        with email_delivery_context(**delivery_context):
            sent_count = send_mail(
                "Complete your Richwell Fieldwork registration",
                message,
                settings.DEFAULT_FROM_EMAIL,
                [locked.email],
                fail_silently=False,
            )
        if sent_count != 1:
            raise OSError("Email provider did not confirm delivery.")
    except Exception:
        LOGGER.exception("Failed to send registration verification email for pending registration %s.", locked.pk)
        return "delivery_error", 0
    return "sent", 0


def _store_pending_registration(form):
    PendingRegistration.objects.filter(
        created_at__lt=timezone.now() - timedelta(hours=PendingRegistration.PENDING_TTL_HOURS),
    ).delete()
    data = {
        key: value
        for key, value in form.cleaned_data.items()
        if key not in {"password1", "password2", "captcha"}
    }
    username = data["username"].strip()
    email = data["email"].strip().lower()
    role = data["role"]
    existing_by_email = PendingRegistration.objects.filter(email__iexact=email).first()
    existing_by_username = PendingRegistration.objects.filter(username__iexact=username).first()
    existing = existing_by_email or existing_by_username
    if existing_by_email and existing_by_username and existing_by_email.pk != existing_by_username.pk:
        form.add_error(None, "That username and email are attached to different unfinished registrations. Verify or restart them first.")
        return None
    if existing and (existing.email.casefold() != email.casefold() or existing.username.casefold() != username.casefold()):
        form.add_error(None, "That username or email belongs to an unfinished registration. Continue or restart that registration before trying again.")
        return None
    if existing and existing.role != role:
        form.add_error(None, "That email already has an unfinished registration for another account type.")
        return None
    if not _registration_email_is_available(email, pending=existing):
        email_field = "official_email" if role == User.Role.COMPANY else "email"
        form.add_error(email_field, "An account with this email address already exists.")
        return None

    student_id = (data.get("student_id") or "").strip() or None
    student_registrations = PendingRegistration.objects.filter(role=User.Role.INTERN, student_id=student_id)
    if existing:
        student_registrations = student_registrations.exclude(pk=existing.pk)
    conflicting_student = student_registrations.exists() if student_id else False
    if conflicting_student:
        form.add_error("student_id", "An unfinished registration already uses this student ID.")
        return None

    pending = existing or PendingRegistration(username=username, email=email, role=role)
    pending.username = username
    pending.email = email
    pending.role = role
    pending.password_hash = make_password(form.cleaned_data["password1"])
    pending.student_id = student_id if role == User.Role.INTERN else None
    pending.set_registration_data(data)
    pending.salt = ""
    pending.code_hash = ""
    pending.last_sent_at = None
    pending.expires_at = None
    pending.consumed_at = None
    pending.failed_attempts = 0
    pending.resend_count = 0
    try:
        with transaction.atomic():
            pending.save()
    except IntegrityError:
        form.add_error(None, "That username, email, or student ID was just used by another registration. Check the details and try again.")
        return None
    return pending


def _create_verified_registration(pending, *, verified_at):
    data = pending.get_registration_data()
    user = User(
        username=pending.username,
        email=pending.email,
        first_name=data.get("first_name", ""),
        last_name=data.get("last_name", ""),
        phone=data.get("phone", ""),
        role=pending.role,
        is_active=True,
        email_verified_at=verified_at,
        password=pending.password_hash,
    )
    user.save(force_insert=True)
    if pending.role == User.Role.INTERN:
        profile = InternProfile.objects.get(user=user)
        profile.student_id = pending.student_id
        profile.university = INSTITUTION_NAME
        profile.course = data.get("course", "")
        profile.year_level = data.get("year_level")
        profile.placement_type = data.get("placement_type", InternProfile.PlacementType.PLATFORM)
        profile.save()
    elif pending.role == User.Role.COMPANY:
        company_name = data.get("company_name", "")
        profile = CompanyProfile.objects.get(user=user)
        profile.organization = company_name
        profile.company_name = company_name
        profile.company_address = data.get("company_address", "")
        profile.address = data.get("company_address", "")
        for field in (
            "barangay", "city_municipality", "province", "province_code",
            "city_municipality_code", "barangay_code", "postal_code", "industry_type",
            "contact_person_name", "contact_person_position", "contact_number", "moa_reference_number",
        ):
            setattr(profile, field, data.get(field, ""))
        profile.official_email = pending.email
        profile.company_website = data.get("company_website", "")
        profile.website = data.get("company_website", "")
        profile.verified = False
        profile.save()
    else:
        raise ValueError("Unsupported role in pending registration.")
    return user


class AccountLoginView(LoginView):
    template_name = "accounts/login.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True

def company_login_view(request):
    return redirect("accounts:login")


def _registration_start(request, form, *, template_name, role_label):
    if request.method == "POST" and form.is_valid():
        pending = _store_pending_registration(form)
        if not pending:
            return render(request, template_name, {"form": form})
        request.session[PENDING_REGISTRATION_SESSION_KEY] = pending.pk
        request.session["contact_verification_email"] = pending.email
        request.session.pop(CONTACT_VERIFICATION_USER_SESSION_KEY, None)
        status, _ = _issue_pending_registration_code(pending, request=request)
        request.session[CONTACT_VERIFICATION_DELIVERY_SESSION_KEY] = status
        if status == "sent":
            messages.success(request, f"{role_label} details are saved temporarily. Enter the verification code sent to {pending.email} to finish account creation.")
        elif status == "unconfigured":
            LOGGER.info("Pending registration %s is waiting for email delivery configuration.", pending.pk)
        else:
            messages.error(request, "Your registration is saved temporarily, but no account has been created. We could not confirm email delivery. Retry from this verification screen.")
        return redirect("accounts:verify_contact")
    return render(request, template_name, {"form": form})


def register(request):
    if request.user.is_authenticated:
        return redirect("portal:dashboard")
    return _registration_start(
        request,
        InternRegistrationForm(request.POST or None),
        template_name="accounts/register.html",
        role_label="Intern",
    )


def company_register_view(request):
    if request.user.is_authenticated:
        return redirect("portal:dashboard")
    return _registration_start(
        request,
        CompanyRegistrationForm(request.POST or None),
        template_name="accounts/company_register.html",
        role_label="Company",
    )


def _pending_registration(request):
    pending_id = request.session.get(PENDING_REGISTRATION_SESSION_KEY)
    if not pending_id:
        return None
    pending = PendingRegistration.objects.filter(pk=pending_id).first()
    if pending and pending.registration_is_expired:
        pending.delete()
        request.session.pop(PENDING_REGISTRATION_SESSION_KEY, None)
        request.session.pop("contact_verification_email", None)
        return None
    return pending


def _legacy_pending_user(request):
    user_id = request.session.get(CONTACT_VERIFICATION_USER_SESSION_KEY)
    if not user_id:
        return None
    return User.objects.filter(
        pk=user_id,
        is_active=False,
        email_verified_at__isnull=True,
        role__in=(User.Role.INTERN, User.Role.COMPANY),
    ).first()


def _verification_page_context(request, *, verification_form=None, correction_form=None):
    pending = _pending_registration(request)
    legacy_user = _legacy_pending_user(request) if not pending else None
    user = pending or legacy_user
    code = pending or (ContactVerificationCode.objects.filter(user=legacy_user).first() if legacy_user else None)
    resend_wait = _contact_resend_wait(code)
    email = user.email if user else request.session.get("contact_verification_email", "")
    request.session["contact_verification_email"] = email
    return {
        "verification_form": verification_form or ContactVerificationForm(initial={"email": email}),
        "correction_form": correction_form or ContactCorrectionForm(initial={"email": email}),
        "pending_user": user,
        "pending_registration": pending,
        "can_correct_email": user is not None,
        "resend_wait_seconds": resend_wait,
        "email": email,
        "email_delivery_status": request.session.get(CONTACT_VERIFICATION_DELIVERY_SESSION_KEY, "unknown"),
        "email_delivery_configured": settings.EMAIL_DELIVERY_CONFIGURED,
    }


def verify_contact(request):
    if request.user.is_authenticated:
        return redirect("portal:dashboard")

    if request.method == "POST":
        action = request.POST.get("action", "verify")
        if action == "resend":
            pending = _pending_registration(request)
            legacy_user = _legacy_pending_user(request) if not pending else None
            email = request.POST.get("email", "").strip().lower()
            if not pending and not legacy_user and email:
                pending_matches = PendingRegistration.objects.filter(email__iexact=email)
                pending = pending_matches.first() if pending_matches.count() == 1 else None
                if pending and pending.registration_is_expired:
                    pending.delete()
                    pending = None
            if not pending and not legacy_user and email:
                candidates = User.objects.filter(
                    email__iexact=email,
                    is_active=False,
                    email_verified_at__isnull=True,
                    role__in=(User.Role.INTERN, User.Role.COMPANY),
                )
                legacy_user = candidates.first() if candidates.count() == 1 else None
            if pending:
                status, wait = _issue_pending_registration_code(pending, request=request, is_resend=True)
            elif legacy_user:
                status, wait = _issue_contact_verification_code(legacy_user, request=request, is_resend=True)
            else:
                status, wait = "unavailable", 0
            session_pending = _pending_registration(request)
            session_legacy = _legacy_pending_user(request) if not session_pending else None
            if session_pending or session_legacy:
                request.session[CONTACT_VERIFICATION_DELIVERY_SESSION_KEY] = status
            if status == "cooldown" and (session_pending or session_legacy):
                messages.info(request, f"Please wait {wait} seconds before requesting another code.")
            elif status == "delivery_error" and (session_pending or session_legacy):
                messages.error(request, "We could not send the verification email. Please try again later.")
            elif status == "unconfigured" and (session_pending or session_legacy):
                messages.error(request, "Email delivery is not configured, so no verification code was sent.")
            elif status == "sent" and (session_pending or session_legacy):
                messages.success(request, f"A new verification code was sent to {email or (pending.email if pending else legacy_user.email)}.")
            else:
                messages.info(request, "If that address has an inactive registration, a new verification code may be sent when allowed.")
            return redirect("accounts:verify_contact")

        if action == "change_email":
            correction_form = ContactCorrectionForm(request.POST)
            pending = _pending_registration(request)
            legacy_user = _legacy_pending_user(request) if not pending else None
            user = pending or legacy_user
            if not user:
                messages.error(request, "Email correction is available only from the browser used to create the pending account.")
                return redirect("accounts:verify_contact")
            if correction_form.is_valid():
                new_email = correction_form.cleaned_data["email"]
                if new_email == user.email:
                    correction_form.add_error("email", "Enter a different email address.")
                else:
                    if pending:
                        status, wait = _issue_pending_registration_code(
                            pending,
                            request=request,
                            target_email=new_email,
                            is_resend=True,
                        )
                    else:
                        status, wait = _issue_contact_verification_code(
                            legacy_user,
                            request=request,
                            target_email=new_email,
                            is_resend=True,
                        )
                    if status in {"sent", "delivery_error", "unconfigured"}:
                        request.session[CONTACT_VERIFICATION_DELIVERY_SESSION_KEY] = status
                    if status == "sent":
                        request.session["contact_verification_email"] = new_email
                        request.session[CONTACT_VERIFICATION_DELIVERY_SESSION_KEY] = status
                        messages.success(request, f"A verification code was sent to {new_email}. Registration remains incomplete until you confirm it.")
                        return redirect("accounts:verify_contact")
                    if status == "duplicate":
                        correction_form.add_error("email", "That email address is already associated with an account.")
                    elif status == "cooldown":
                        correction_form.add_error(None, f"Please wait {wait} seconds before changing the email or requesting another code.")
                    elif status == "unconfigured":
                        correction_form.add_error(None, "Email delivery is not configured. Your email address was not changed and no code was sent.")
                    elif status == "delivery_error":
                        correction_form.add_error(None, "The new email address was saved, but delivery could not be confirmed. Request another code after the cooldown.")
                    else:
                        correction_form.add_error(None, "We could not update or verify that email address. Please try again.")
            return render(request, "accounts/verify_contact.html", _verification_page_context(
                request,
                correction_form=correction_form,
            ))

        if action == "restart":
            pending = _pending_registration(request)
            if pending:
                role = pending.role
                pending.delete()
                request.session.pop(PENDING_REGISTRATION_SESSION_KEY, None)
                request.session.pop("contact_verification_email", None)
                request.session.pop(CONTACT_VERIFICATION_DELIVERY_SESSION_KEY, None)
                messages.info(request, "The unfinished registration was cleared. You can start again with updated details.")
                return redirect("accounts:company_register" if role == User.Role.COMPANY else "accounts:register")
            messages.error(request, "Restart is available only for a pending registration in this browser session.")
            return redirect("accounts:verify_contact")

        verification_form = ContactVerificationForm(request.POST)
        if verification_form.is_valid():
            email = verification_form.cleaned_data["email"]
            raw_code = verification_form.cleaned_data["code"]
            pending = PendingRegistration.objects.filter(email__iexact=email).first()
            if pending and pending.registration_is_expired:
                pending.delete()
                pending = None
            if pending:
                created_user = None
                try:
                    with transaction.atomic():
                        pending = PendingRegistration.objects.select_for_update().get(pk=pending.pk)
                        if not pending.is_active:
                            verification_form.add_error(None, "That code is invalid or expired. Resend a code and try again.")
                        elif not pending.verify_code(raw_code):
                            pending.failed_attempts += 1
                            if pending.failed_attempts >= PendingRegistration.MAX_FAILED_ATTEMPTS:
                                pending.consumed_at = timezone.now()
                            pending.save(update_fields=("failed_attempts", "consumed_at"))
                            verification_form.add_error("code", "That code is incorrect or expired. Check the email and try again.")
                        else:
                            now = timezone.now()
                            created_user = _create_verified_registration(pending, verified_at=now)
                            pending.delete()
                    if created_user:
                        request.session.pop(PENDING_REGISTRATION_SESSION_KEY, None)
                        request.session.pop("contact_verification_email", None)
                        request.session.pop(CONTACT_VERIFICATION_DELIVERY_SESSION_KEY, None)
                        auth_login(request, created_user, backend=settings.AUTHENTICATION_BACKENDS[0])
                        messages.success(request, "Email verified. Your account is now complete.")
                        return redirect("portal:dashboard")
                except (IntegrityError, ValueError):
                    LOGGER.exception("Could not finalize pending registration %s.", pending.pk)
                    verification_form.add_error(None, "The registration details could not be finalized. Restart registration and check that the username, email, and student ID are available.")
            else:
                with transaction.atomic():
                    verification = ContactVerificationCode.objects.select_for_update().select_related("user").filter(
                    email__iexact=email,
                    user__email__iexact=email,
                    user__is_active=False,
                    user__email_verified_at__isnull=True,
                    user__role__in=(User.Role.INTERN, User.Role.COMPANY),
                ).first()
                    if not verification or not verification.is_active:
                        verification_form.add_error(None, "That code is invalid or expired. Resend a code and try again.")
                    elif not verification.verify_code(raw_code):
                        verification.failed_attempts += 1
                        update_fields = ["failed_attempts"]
                        if verification.failed_attempts >= ContactVerificationCode.MAX_FAILED_ATTEMPTS:
                            verification.consumed_at = timezone.now()
                            update_fields.append("consumed_at")
                        verification.save(update_fields=update_fields)
                        verification_form.add_error("code", "That code is incorrect or expired. Check the email and try again.")
                    else:
                        now = timezone.now()
                        user = User.objects.select_for_update().get(pk=verification.user_id)
                        if user.email.casefold() != email.casefold() or user.is_active:
                            verification_form.add_error(None, "That code is invalid or expired. Resend a code and try again.")
                        else:
                            verification.consumed_at = now
                            verification.save(update_fields=("consumed_at",))
                            user.email_verified_at = now
                            user.is_active = True
                            user.save(update_fields=("email_verified_at", "is_active"))
                            request.session.pop(CONTACT_VERIFICATION_USER_SESSION_KEY, None)
                            request.session.pop("contact_verification_email", None)
                            request.session.pop(CONTACT_VERIFICATION_DELIVERY_SESSION_KEY, None)
                            auth_login(request, user, backend=settings.AUTHENTICATION_BACKENDS[0])
                            messages.success(request, "Email verified. Your account is active.")
                            return redirect("portal:dashboard")
        return render(request, "accounts/verify_contact.html", _verification_page_context(
            request,
            verification_form=verification_form,
        ))

    return render(request, "accounts/verify_contact.html", _verification_page_context(request))


@require_POST
def logout_view(request):
    logout(request)
    return redirect("accounts:login")


def _clear_password_reset_session(request):
    for key in PASSWORD_RESET_SESSION_KEYS:
        request.session.pop(key, None)


def _find_reset_user(email):
    if not email:
        return None
    users = list(
        User.objects.filter(email__iexact=email, is_active=True)
        .order_by("pk")[:2]
    )
    if len(users) != 1 or not users[0].has_usable_password():
        return None
    return users[0]


def _send_password_reset_code(user):
    attempt_id = secrets.token_hex(8)
    request_time = timezone.now().isoformat()
    provider = settings.EMAIL_PROVIDER or {
        "accounts.email_backends.GoogleAppsScriptEmailBackend": "google_apps_script",
        "accounts.email_backends.ResendEmailBackend": "resend",
        "accounts.email_backends.BrevoEmailBackend": "brevo",
        "django.core.mail.backends.smtp.EmailBackend": "smtp",
        "django.core.mail.backends.locmem.EmailBackend": "locmem",
    }.get(settings.EMAIL_BACKEND, "django")
    delivery_context = {
        "workflow_stage": "password_recovery",
        "attempt_id": attempt_id,
        "request_time": request_time,
    }
    LOGGER.info(
        "password_recovery_delivery_attempt provider=%s configured=%s workflow_stage=%s request_time=%s attempt_id=%s",
        provider,
        settings.EMAIL_DELIVERY_CONFIGURED,
        delivery_context["workflow_stage"],
        request_time,
        attempt_id,
    )
    if not settings.EMAIL_DELIVERY_CONFIGURED:
        LOGGER.warning(
            "password_recovery_delivery_result result=not_configured provider=%s configured=false "
            "workflow_stage=%s request_time=%s attempt_id=%s",
            provider,
            delivery_context["workflow_stage"],
            request_time,
            attempt_id,
        )
        return "unconfigured", None

    now = timezone.now()
    with transaction.atomic():
        locked_user = User.objects.select_for_update().get(pk=user.pk)
        latest = PasswordResetCode.objects.filter(
            user=locked_user,
            used_at__isnull=True,
            expires_at__gt=now,
        ).first()
        if latest and now - latest.created_at < timedelta(seconds=PasswordResetCode.RESEND_COOLDOWN_SECONDS):
            LOGGER.info(
                "password_recovery_delivery_result result=cooldown provider=%s configured=true "
                "workflow_stage=%s request_time=%s attempt_id=%s",
                provider,
                delivery_context["workflow_stage"],
                request_time,
                attempt_id,
            )
            return "cooldown", latest
        reset_code, raw_code = PasswordResetCode.issue_for_user(locked_user)

    display_name = locked_user.get_full_name() or locked_user.username
    subject = "Fieldwork Portal — Password Reset Verification Code"
    message = (
        f"Hello {display_name},\n\n"
        f"Use the verification code below to reset your Fieldwork Portal password:\n\n"
        f"{raw_code}\n\n"
        f"This code expires in {PasswordResetCode.CODE_TTL_MINUTES} minutes.\n"
        "If you did not request a password reset, you can safely ignore this email."
    )
    try:
        with email_delivery_context(**delivery_context):
            sent_count = send_mail(
                subject,
                message,
                settings.DEFAULT_FROM_EMAIL,
                [locked_user.email],
                fail_silently=False,
            )
        if sent_count != 1:
            raise OSError("Email provider did not confirm delivery.")
    except (SMTPException, OSError) as exc:
        provider_status = getattr(exc, "status_code", None)
        safe_detail = getattr(exc, "safe_detail", "email provider did not accept the request")
        LOGGER.error(
            "password_recovery_delivery_result result=failed provider=%s configured=true "
            "workflow_stage=%s request_time=%s attempt_id=%s provider_status=%s safe_detail=%s",
            provider,
            delivery_context["workflow_stage"],
            request_time,
            attempt_id,
            provider_status if provider_status is not None else "unavailable",
            safe_detail,
        )
        reset_code.used_at = timezone.now()
        reset_code.save(update_fields=("used_at",))
        return "error", None
    LOGGER.info(
        "password_recovery_delivery_result result=accepted provider=%s configured=true "
        "workflow_stage=%s request_time=%s attempt_id=%s",
        provider,
        delivery_context["workflow_stage"],
        request_time,
        attempt_id,
    )
    return "sent", reset_code


def password_reset_request(request):
    if request.user.is_authenticated:
        return redirect("portal:dashboard")
    form = PasswordResetRequestForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"]
        _clear_password_reset_session(request)
        request.session["password_reset_email"] = email
        user = _find_reset_user(email)
        if user:
            _send_password_reset_code(user)
        messages.info(request, PASSWORD_RESET_GENERIC_MESSAGE)
        return redirect("accounts:password_reset_verify")
    return render(request, "accounts/password_reset_request.html", {"form": form})


def password_reset_verify(request):
    if request.user.is_authenticated:
        return redirect("portal:dashboard")
    session_email = request.session.get("password_reset_email", "")
    if request.method == "POST" and request.POST.get("action") == "resend":
        resend_email = (request.POST.get("email") or session_email).strip().lower()
        try:
            validate_email(resend_email)
        except ValidationError:
            form = PasswordResetVerifyForm(initial={"email": session_email})
            form.add_error("email", "Enter a valid email address before resending a code.")
            return render(request, "accounts/password_reset_verify.html", {"form": form})
        request.session["password_reset_email"] = resend_email
        user = _find_reset_user(resend_email)
        if user:
            _send_password_reset_code(user)
        messages.info(request, PASSWORD_RESET_GENERIC_MESSAGE)
        return redirect("accounts:password_reset_verify")

    form = PasswordResetVerifyForm(
        request.POST or None,
        initial={"email": session_email},
    )
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"]
        code = form.cleaned_data["code"]
        request.session["password_reset_email"] = email
        user = _find_reset_user(email)
        if not user:
            form.add_error(None, "That verification code is invalid or has expired. Request a new code.")
            return render(request, "accounts/password_reset_verify.html", {"form": form})

        with transaction.atomic():
            reset_code = PasswordResetCode.objects.select_for_update().filter(
                user=user,
                email=email,
                used_at__isnull=True,
                expires_at__gt=timezone.now(),
            ).first()
            if not reset_code or not reset_code.is_active_for_verification:
                form.add_error(None, "That verification code is invalid or has expired. Request a new code.")
                return render(request, "accounts/password_reset_verify.html", {"form": form})

            if not reset_code.verify_code(code):
                reset_code.failed_attempts += 1
                update_fields = ["failed_attempts"]
                if reset_code.failed_attempts >= PasswordResetCode.MAX_FAILED_ATTEMPTS:
                    reset_code.used_at = timezone.now()
                    update_fields.append("used_at")
                    error_message = "Too many incorrect attempts. Request a new verification code."
                else:
                    error_message = "Incorrect verification code. Check your email and try again."
                reset_code.save(update_fields=update_fields)
                form.add_error("code", error_message)
                return render(request, "accounts/password_reset_verify.html", {"form": form})

            reset_code.verified_at = timezone.now()
            reset_code.save(update_fields=("verified_at",))

        request.session["password_reset_code_id"] = reset_code.pk
        request.session["password_reset_user_id"] = user.pk
        messages.success(request, "Verification code confirmed. Set your new password below.")
        return redirect("accounts:password_reset_confirm")
    return render(request, "accounts/password_reset_verify.html", {"form": form})


def password_reset_confirm(request):
    if request.user.is_authenticated:
        return redirect("portal:dashboard")
    code_id = request.session.get("password_reset_code_id")
    user_id = request.session.get("password_reset_user_id")
    reset_code = (
        PasswordResetCode.objects.select_related("user")
        .filter(pk=code_id, user_id=user_id)
        .first()
        if code_id and user_id
        else None
    )
    if not reset_code or not reset_code.is_active_for_reset or not reset_code.user.is_active:
        _clear_password_reset_session(request)
        messages.error(request, "Your verification session has expired. Request a new verification code.")
        return redirect("accounts:password_reset")

    form = PasswordResetSetPasswordForm(reset_code.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            locked_code = (
                PasswordResetCode.objects.select_for_update()
                .select_related("user")
                .filter(pk=reset_code.pk, user_id=user_id)
                .first()
            )
            if not locked_code or not locked_code.is_active_for_reset or not locked_code.user.is_active:
                _clear_password_reset_session(request)
                messages.error(request, "Your verification session has expired. Request a new verification code.")
                return redirect("accounts:password_reset")
            form.save()
            now = timezone.now()
            locked_code.used_at = now
            locked_code.save(update_fields=("used_at",))
            PasswordResetCode.objects.filter(
                user=locked_code.user,
                used_at__isnull=True,
            ).exclude(pk=locked_code.pk).update(used_at=now)
        _clear_password_reset_session(request)
        return redirect("accounts:password_reset_success")
    return render(request, "accounts/password_reset_confirm.html", {"form": form})


def password_reset_success(request):
    if request.user.is_authenticated:
        return redirect("portal:dashboard")
    return render(request, "accounts/password_reset_success.html")


@require_GET
def location_provinces(request):
    return JsonResponse({
        "provinces": [
            {"code": code, "name": name}
            for code, name in get_provinces()
        ],
    })


@require_GET
def location_cities(request):
    province_code = request.GET.get("province", "").strip()
    if not province_code or get_province_name(province_code) is None:
        return JsonResponse(
            {"error": "Select a valid Philippine province.", "cities": []},
            status=400,
        )
    return JsonResponse({
        "province": province_code,
        "cities": [
            {"code": code, "name": name}
            for code, name in get_cities_for_province(province_code)
        ],
    })


@require_GET
def location_barangays(request):
    city_code = request.GET.get("city", "").strip()
    if not city_code or get_city(city_code) is None:
        return JsonResponse(
            {"error": "Select a valid city or municipality.", "barangays": []},
            status=400,
        )
    return JsonResponse({
        "city": city_code,
        "barangays": [
            {"code": code, "name": name}
            for code, name in get_barangays_for_city(city_code)
        ],
    })
