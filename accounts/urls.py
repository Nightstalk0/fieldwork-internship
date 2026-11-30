from django.urls import path

from .views import (
    AccountLoginView,
    company_login_view,
    company_register_view,
    location_barangays,
    location_cities,
    location_provinces,
    logout_view,
    register,
)

app_name = "accounts"
urlpatterns = [
    path("login/", AccountLoginView.as_view(), name="login"),
    path("company/login/", company_login_view, name="company_login"),
    path("company/register/", company_register_view, name="company_register"),
    path("locations/provinces/", location_provinces, name="location_provinces"),
    path("locations/cities/", location_cities, name="location_cities"),
    path("locations/barangays/", location_barangays, name="location_barangays"),
    path("register/", register, name="register"),
    path("logout/", logout_view, name="logout"),
]
