from django.contrib.auth import logout
from django.contrib.auth.views import LoginView
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from portal.models import CompanyProfile, INSTITUTION_NAME, INTERN_COURSE_PROGRAM, InternProfile

from .forms import CompanyRegistrationForm, InternRegistrationForm, LoginForm
from .locations import (
    get_barangays_for_city,
    get_cities_for_province,
    get_city,
    get_province_name,
    get_provinces,
)
from .models import User


class AccountLoginView(LoginView):
    template_name = "accounts/login.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True


def company_login_view(request):
    return redirect("accounts:login")


def _update_registration_profile(user, cleaned_data):
    if user.role == User.Role.INTERN:
        profile = InternProfile.objects.select_for_update().get(user=user)
        profile.student_id = cleaned_data["student_id"].strip()
        profile.university = INSTITUTION_NAME
        profile.course = INTERN_COURSE_PROGRAM
        profile.year_level = cleaned_data["year_level"]
        profile.section = cleaned_data["section"]
        profile.placement_type = cleaned_data["placement_type"]
        profile.save(update_fields=("student_id", "university", "course", "year_level", "section", "placement_type"))
        return

    if user.role == User.Role.COMPANY:
        profile = CompanyProfile.objects.select_for_update().get(user=user)
        profile.organization = cleaned_data["company_name"]
        profile.company_name = cleaned_data["company_name"]
        profile.company_address = cleaned_data["company_address"]
        profile.address = cleaned_data["company_address"]
        for field_name in (
            "barangay", "city_municipality", "province", "province_code",
            "city_municipality_code", "barangay_code", "postal_code", "industry_type",
            "contact_person_name", "contact_person_position", "contact_number", "moa_reference_number",
        ):
            setattr(profile, field_name, cleaned_data.get(field_name, ""))
        profile.official_email = cleaned_data["official_email"]
        profile.company_website = cleaned_data.get("company_website", "")
        profile.website = cleaned_data.get("company_website", "")
        # Email confirmation is no longer part of registration. Company review
        # remains a separate admin approval and is deliberately not bypassed.
        profile.verified = False
        profile.save()
        return

    raise ValueError("Unsupported role in registration form.")


def _create_registered_account(form):
    try:
        with transaction.atomic():
            user = form.save(commit=False)
            user.is_active = True
            # Leave email_verified_at unset: no email verification took place.
            user.email_verified_at = None
            user.save()
            _update_registration_profile(user, form.cleaned_data)
    except IntegrityError:
        form.add_error(
            None,
            "These details conflict with an existing account. Check the username, email, and Intern ID and try again.",
        )
        return None
    return user


def _registration_start(request, form, *, template_name, role_label):
    if request.method == "POST" and form.is_valid():
        user = _create_registered_account(form)
        if user is None:
            return render(request, template_name, {"form": form})

        if user.role == User.Role.COMPANY:
            messages.success(
                request,
                f"{role_label} account created. You can sign in now; Company access remains subject to Admin approval.",
            )
        else:
            messages.success(request, f"{role_label} account created. You can sign in now.")
        return redirect("accounts:login")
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


@require_POST
def logout_view(request):
    logout(request)
    return redirect("accounts:login")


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
