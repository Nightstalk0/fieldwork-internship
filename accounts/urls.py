from django.urls import path

from .views import (
    AccountLoginView,
    company_login_view,
    company_register_view,
    location_barangays,
    location_cities,
    location_provinces,
    logout_view,
    password_reset_confirm,
    password_reset_request,
    password_reset_success,
    password_reset_verify,
    register,
    verify_contact,
)

app_name = "accounts"
urlpatterns = [
    path("login/", AccountLoginView.as_view(), name="login"),
    path("forgot-password/", password_reset_request, name="password_reset"),
    path("forgot-password/verify/", password_reset_verify, name="password_reset_verify"),
    path("forgot-password/reset/", password_reset_confirm, name="password_reset_confirm"),
    path("forgot-password/success/", password_reset_success, name="password_reset_success"),
    path("company/login/", company_login_view, name="company_login"),
    path("company/register/", company_register_view, name="company_register"),
    path("locations/provinces/", location_provinces, name="location_provinces"),
    path("locations/cities/", location_cities, name="location_cities"),
    path("locations/barangays/", location_barangays, name="location_barangays"),
    path("register/", register, name="register"),
    path("verify/", verify_contact, name="verify_contact"),
    path("logout/", logout_view, name="logout"),
]
