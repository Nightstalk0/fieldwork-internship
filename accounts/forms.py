from django import forms
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm, SetPasswordForm, UserCreationForm
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator

from portal.models import CompanyProfile, InternProfile

from .locations import (
    get_barangays_for_city,
    get_cities_for_province,
    get_city,
    get_province_name,
    get_provinces,
    validate_location_hierarchy,
)
from .models import User
from .validators import PHONE_INPUT_PATTERN, normalize_philippine_phone_number, validate_person_name

if settings.CAPTCHA_ENABLED:
    from captcha.fields import CaptchaField


class LoginForm(AuthenticationForm):
    username = forms.CharField(
        label="Email or username",
        widget=forms.TextInput(attrs={"autocomplete": "username"}),
    )
    password = forms.CharField(widget=forms.PasswordInput(attrs={
        "autocomplete": "current-password",
        "aria-describedby": "login-password-feedback",
    }))
    if settings.CAPTCHA_ENABLED:
        captcha = CaptchaField()

    def clean_username(self):
        identifier = self.cleaned_data["username"].strip()
        if "@" not in identifier:
            return identifier

        usernames = list(
            User.objects.filter(email__iexact=identifier)
            .order_by("pk")
            .values_list("username", flat=True)[:2]
        )
        return usernames[0] if len(usernames) == 1 else identifier


class RegistrationForm(UserCreationForm):
    email = forms.EmailField(widget=forms.EmailInput(attrs={"autocomplete": "email"}))
    first_name = forms.CharField(max_length=150, validators=[validate_person_name])
    last_name = forms.CharField(max_length=150, validators=[validate_person_name])
    phone = forms.CharField(
        max_length=32,
        required=False,
        widget=forms.TextInput(attrs={
            "type": "tel",
            "inputmode": "tel",
            "pattern": PHONE_INPUT_PATTERN,
            "title": "Use a Philippine number with digits and standard separators.",
            "autocomplete": "tel",
        }),
    )
    student_id = forms.CharField(max_length=64)
    university = forms.CharField(max_length=180)
    course = forms.CharField(max_length=180)
    year_level = forms.TypedChoiceField(
        choices=InternProfile.YearLevel.choices,
        coerce=int,
        empty_value=None,
    )
    placement_type = forms.ChoiceField(choices=InternProfile.PlacementType.choices)
    company_name = forms.CharField(max_length=180)
    company_address = forms.CharField(
        max_length=255,
        label="Street, building, or office address",
        widget=forms.Textarea(attrs={"rows": 2, "autocomplete": "street-address"}),
    )
    barangay = forms.CharField(max_length=100)
    city_municipality = forms.CharField(max_length=120, label="City or municipality")
    province = forms.CharField(max_length=120)
    postal_code = forms.CharField(
        max_length=4,
        required=False,
        widget=forms.TextInput(attrs={
            "inputmode": "numeric",
            "pattern": "[0-9]{4}",
            "maxlength": 4,
            "title": "Enter a 4-digit Philippine postal code.",
        }),
        validators=[RegexValidator(r"^[0-9]{4}$", "Enter a 4-digit Philippine postal code.")],
    )
    industry_type = forms.ChoiceField(choices=CompanyProfile.IndustryType.choices)
    contact_person_name = forms.CharField(max_length=180, validators=[validate_person_name])
    contact_person_position = forms.CharField(max_length=120)
    official_email = forms.EmailField(
        label="Official email (verification code sent here)",
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )
    contact_number = forms.CharField(
        max_length=32,
        widget=forms.TextInput(attrs={
            "type": "tel",
            "inputmode": "tel",
            "pattern": PHONE_INPUT_PATTERN,
            "title": "Use a Philippine number with digits and standard separators.",
            "autocomplete": "tel",
        }),
    )
    company_website = forms.URLField(required=False)
    moa_reference_number = forms.CharField(max_length=120, required=False)
    role = forms.ChoiceField(
        choices=((User.Role.INTERN, "Intern"), (User.Role.COMPANY, "Company")),
        widget=forms.HiddenInput(),
        initial=User.Role.INTERN,
        required=False,
    )
    if settings.CAPTCHA_ENABLED:
        captcha = CaptchaField()

    class Meta(UserCreationForm.Meta):
        model = User
        fields = (
            "username",
            "first_name",
            "last_name",
            "email",
            "phone",
            "role",
            "student_id",
            "university",
            "course",
            "year_level",
            "placement_type",
            "company_name",
            "company_address",
            "barangay",
            "city_municipality",
            "province",
            "postal_code",
            "industry_type",
            "contact_person_name",
            "contact_person_position",
            "official_email",
            "contact_number",
            "company_website",
            "moa_reference_number",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        role = (
            self.data.get("role")
            or self.initial.get("role")
            or User.Role.INTERN
        )
        self.fields["username"].widget.attrs.setdefault("autocomplete", "username")
        self.fields["password1"].widget.attrs.update({
            "autocomplete": "new-password",
            "minlength": 8,
            "data-registration-password": "",
            "aria-describedby": "password1-feedback",
        })
        self.fields["password2"].widget.attrs.update({
            "autocomplete": "new-password",
            "data-password-confirmation": "",
            "aria-describedby": "password2-feedback",
        })
        if role == User.Role.COMPANY:
            for field_name in (
                "student_id",
                "university",
                "course",
                "year_level",
                "placement_type",
                "first_name",
                "last_name",
                "email",
                "phone",
            ):
                self.fields[field_name].required = False
        else:
            for field_name in (
                "company_name",
                "company_address",
                "barangay",
                "city_municipality",
                "province",
                "postal_code",
                "industry_type",
                "contact_person_name",
                "contact_person_position",
                "official_email",
                "contact_number",
            ):
                self.fields[field_name].required = False

    def clean_phone(self):
        return normalize_philippine_phone_number(self.cleaned_data.get("phone", ""))

    def clean_contact_number(self):
        return normalize_philippine_phone_number(self.cleaned_data.get("contact_number", ""))

    def clean_email(self):
        email = self.cleaned_data.get("email", "").strip().lower()
        if not email:
            return email
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("An account with this email address already exists.")
        return email

    def clean_student_id(self):
        student_id = self.cleaned_data.get("student_id", "").strip()
        if not student_id:
            return student_id
        if InternProfile.objects.filter(student_id=student_id).exists():
            raise forms.ValidationError("An intern with this student ID is already registered.")
        return student_id

    def clean_official_email(self):
        email = self.cleaned_data.get("official_email", "").strip().lower()
        if email and (
            User.objects.filter(email__iexact=email).exists()
            or CompanyProfile.objects.filter(official_email__iexact=email).exists()
        ):
            raise forms.ValidationError("An account with this email address already exists.")
        return email

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("role") == User.Role.COMPANY:
            email = cleaned_data.get("official_email", "")
            cleaned_data["email"] = email
            contact_name = cleaned_data.get("contact_person_name", "").strip()
            name_parts = contact_name.split(maxsplit=1)
            cleaned_data["first_name"] = name_parts[0] if name_parts else ""
            cleaned_data["last_name"] = name_parts[1] if len(name_parts) > 1 else ""
            cleaned_data["phone"] = cleaned_data.get("contact_number", "").strip()
        return cleaned_data

    def clean_role(self):
        return self.cleaned_data.get("role") or User.Role.INTERN


class CompanyRegistrationForm(RegistrationForm):
    province = forms.ChoiceField(
        label="Province",
        choices=(),
        error_messages={
            "required": "Select a province.",
            "invalid_choice": "Select a valid Philippine province.",
        },
        widget=forms.Select(attrs={
            "data-psgc-province": "",
            "aria-describedby": "address-cascade-status",
        }),
    )
    city_municipality = forms.ChoiceField(
        label="City / Municipality",
        choices=(),
        error_messages={
            "required": "Select a city or municipality.",
            "invalid_choice": "Select a valid city or municipality belonging to the selected province.",
        },
        widget=forms.Select(attrs={
            "data-psgc-city": "",
            "aria-describedby": "address-cascade-status",
        }),
    )
    barangay = forms.ChoiceField(
        label="Barangay",
        choices=(),
        error_messages={
            "required": "Select a barangay.",
            "invalid_choice": "Select a valid barangay belonging to the selected city or municipality.",
        },
        widget=forms.Select(attrs={
            "data-psgc-barangay": "",
            "aria-describedby": "address-cascade-status",
        }),
    )

    def __init__(self, *args, **kwargs):
        bound_data = args[0] if args else kwargs.get("data")
        if bound_data is not None:
            bound_data = bound_data.copy()
            bound_data["role"] = User.Role.COMPANY
            if args:
                args = (bound_data, *args[1:])
            else:
                kwargs["data"] = bound_data
        initial = dict(kwargs.get("initial", {}))
        initial["role"] = User.Role.COMPANY
        kwargs["initial"] = initial
        super().__init__(*args, **kwargs)
        for field_name in (
            "first_name",
            "last_name",
            "email",
            "phone",
            "student_id",
            "university",
            "course",
            "year_level",
            "placement_type",
        ):
            self.fields.pop(field_name)

        self.fields["province"].choices = [("", "Select Province"), *get_provinces()]
        selected_province = (
            (self.data.get("province") if self.is_bound else self.initial.get("province")) or ""
        ).strip()
        selected_city = (
            (self.data.get("city_municipality") if self.is_bound else self.initial.get("city_municipality")) or ""
        ).strip()

        if selected_province and get_province_name(selected_province) is not None:
            self.fields["city_municipality"].choices = [
                ("", "Select City / Municipality"),
                *get_cities_for_province(selected_province),
            ]
            self.fields["city_municipality"].widget.attrs.pop("disabled", None)
        else:
            self.fields["city_municipality"].choices = [("", "Select City / Municipality")]
            self.fields["city_municipality"].widget.attrs["disabled"] = True

        city_entry = get_city(selected_city) if selected_city else None
        if (
            selected_province
            and city_entry is not None
            and city_entry[0] == selected_province
        ):
            self.fields["barangay"].choices = [
                ("", "Select Barangay"),
                *get_barangays_for_city(selected_city),
            ]
            self.fields["barangay"].widget.attrs.pop("disabled", None)
        else:
            self.fields["barangay"].choices = [("", "Select Barangay")]
            self.fields["barangay"].widget.attrs["disabled"] = True

        self.order_fields((
            "username",
            "company_name",
            "industry_type",
            "province",
            "city_municipality",
            "barangay",
            "company_address",
            "postal_code",
            "contact_person_name",
            "contact_person_position",
            "official_email",
            "contact_number",
            "company_website",
            "moa_reference_number",
            "password1",
            "password2",
            "role",
            *(("captcha",) if "captcha" in self.fields else ()),
        ))

    def clean(self):
        cleaned_data = super().clean()
        province_code = (cleaned_data.get("province") or "").strip()
        city_code = (cleaned_data.get("city_municipality") or "").strip()
        barangay_code = (cleaned_data.get("barangay") or "").strip()
        if province_code and city_code and barangay_code:
            try:
                resolved = validate_location_hierarchy(province_code, city_code, barangay_code)
            except ValidationError as exc:
                for field_name, error_messages in exc.message_dict.items():
                    for message in error_messages:
                        self.add_error(field_name, message)
            else:
                cleaned_data["province_code"] = resolved["province_code"]
                cleaned_data["city_municipality_code"] = resolved["city_municipality_code"]
                cleaned_data["barangay_code"] = resolved["barangay_code"]
                cleaned_data["province"] = resolved["province_name"]
                cleaned_data["city_municipality"] = resolved["city_municipality_name"]
                cleaned_data["barangay"] = resolved["barangay_name"]
        return cleaned_data

    def clean_role(self):
        return User.Role.COMPANY


class InternRegistrationForm(RegistrationForm):
    company_fields = (
        "company_name",
        "company_address",
        "barangay",
        "city_municipality",
        "province",
        "postal_code",
        "industry_type",
        "contact_person_name",
        "contact_person_position",
        "official_email",
        "contact_number",
        "company_website",
        "moa_reference_number",
    )

    def __init__(self, *args, **kwargs):
        bound_data = args[0] if args else kwargs.get("data")
        if bound_data is not None:
            bound_data = bound_data.copy()
            bound_data["role"] = User.Role.INTERN
            if args:
                args = (bound_data, *args[1:])
            else:
                kwargs["data"] = bound_data
        super().__init__(*args, **kwargs)
        self.fields["role"].choices = ((User.Role.INTERN, "Intern"),)
        self.fields.pop("university")
        for field_name in self.company_fields:
            self.fields.pop(field_name)

    def clean_role(self):
        return User.Role.INTERN


class PasswordResetRequestForm(forms.Form):
    email = forms.EmailField(
        label="Email address",
        widget=forms.EmailInput(attrs={
            "autocomplete": "email",
            "placeholder": "you@example.com",
        }),
    )
    if settings.CAPTCHA_ENABLED:
        captcha = CaptchaField()

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()


class PasswordResetVerifyForm(forms.Form):
    email = forms.EmailField(
        label="Email address",
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )
    code = forms.CharField(
        label="Verification code",
        min_length=6,
        max_length=12,
        widget=forms.TextInput(attrs={
            "inputmode": "numeric",
            "autocomplete": "one-time-code",
            "pattern": "[0-9]{6}",
            "maxlength": "6",
            "placeholder": "6-digit code",
        }),
    )

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()

    def clean_code(self):
        code = "".join((self.cleaned_data.get("code") or "").split())
        if not code.isdigit() or len(code) != 6:
            raise forms.ValidationError("Enter the 6-digit verification code sent to your email.")
        return code


class ContactVerificationForm(forms.Form):
    email = forms.EmailField(
        label="Email address receiving the code",
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )
    code = forms.CharField(
        label="Verification code",
        min_length=6,
        max_length=6,
        widget=forms.TextInput(attrs={
            "inputmode": "numeric",
            "autocomplete": "one-time-code",
            "pattern": "[0-9]{6}",
            "maxlength": "6",
            "placeholder": "6-digit code",
        }),
    )

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()

    def clean_code(self):
        code = "".join((self.cleaned_data.get("code") or "").split())
        if not code.isdigit() or len(code) != 6:
            raise forms.ValidationError("Enter the 6-digit code sent to your email address.")
        return code


class ContactCorrectionForm(forms.Form):
    email = forms.EmailField(
        label="Replacement email address",
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()


class PasswordResetSetPasswordForm(SetPasswordForm):
    def __init__(self, user, *args, **kwargs):
        super().__init__(user, *args, **kwargs)
        self.fields["new_password1"].widget.attrs.update({
            "autocomplete": "new-password",
            "minlength": 8,
            "data-registration-password": "",
            "aria-describedby": "password1-feedback",
        })
        self.fields["new_password2"].widget.attrs.update({
            "autocomplete": "new-password",
            "data-password-confirmation": "",
            "aria-describedby": "password2-feedback",
        })
