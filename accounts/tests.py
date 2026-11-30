import re

from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from django.urls import reverse

from portal.models import CompanyProfile, INSTITUTION_NAME, INTERN_COURSE_PROGRAM, InternProfile

from .middleware import RoleBasedRouteGuardMiddleware
from .models import User


class AccountFlowTests(TestCase):
    def _register_intern(self, *, username="verify-intern", email="verify@example.test"):
        return self.client.post(reverse("accounts:register"), {
            "username": username,
            "first_name": "Verify",
            "last_name": "Intern",
            "email": email,
            "student_id": f"STU-{username}",
            "course": "Computer Science",
            "year_level": "3",
            "section": "3-1",
            "placement_type": "platform",
            "password1": "Safe-example-Password-927!",
            "password2": "Safe-example-Password-927!",
        })

    def test_intern_registration_creates_active_account_and_allows_login_without_email_verification(self):
        response = self._register_intern(username="immediate-intern", email="immediate@example.test")

        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)
        user = User.objects.get(username="immediate-intern")
        self.assertTrue(user.is_active)
        self.assertIsNone(user.email_verified_at)
        self.assertEqual(user.email, "immediate@example.test")
        self.assertEqual(user.role, User.Role.INTERN)
        self.assertEqual(user.intern_profile.student_id, "STU-immediate-intern")
        self.assertEqual(user.intern_profile.university, INSTITUTION_NAME)
        self.assertEqual(user.intern_profile.course, INTERN_COURSE_PROGRAM)
        self.assertEqual(user.intern_profile.year_level, 3)
        self.assertEqual(user.intern_profile.section, "3-1")
        self.assertTrue(self.client.login(username=user.username, password="Safe-example-Password-927!"))

    def test_company_registration_creates_active_account_without_bypassing_admin_approval(self):
        response = self.client.post(reverse("accounts:company_register"), {
            "username": "immediate-company",
            "company_name": "Immediate Company",
            "company_address": "12 Green Road",
            "barangay": "137602024",
            "city_municipality": "137602000",
            "province": "130000000",
            "industry_type": "it",
            "contact_person_name": "Jamie Smith",
            "contact_person_position": "HR Manager",
            "official_email": "immediate-company@example.test",
            "contact_number": "09171234567",
            "password1": "Safe-example-Password-927!",
            "password2": "Safe-example-Password-927!",
        })

        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)
        user = User.objects.get(username="immediate-company")
        profile = user.company_profile
        self.assertTrue(user.is_active)
        self.assertIsNone(user.email_verified_at)
        self.assertEqual(user.role, User.Role.COMPANY)
        self.assertEqual(user.email, "immediate-company@example.test")
        self.assertEqual(profile.official_email, "immediate-company@example.test")
        self.assertFalse(profile.verified)
        self.assertTrue(self.client.login(username=user.username, password="Safe-example-Password-927!"))

    def test_registration_rejects_duplicate_email_and_student_id(self):
        existing = User.objects.create_user(
            username="duplicate-email-user",
            email="duplicate@example.test",
            password="Safe-example-Password-927!",
        )
        response = self._register_intern(username="duplicate-email-new", email=existing.email)
        self.assertEqual(response.status_code, 200)
        self.assertIn("email", response.context["form"].errors)
        self.assertFalse(User.objects.filter(username="duplicate-email-new").exists())

        existing_intern = User.objects.create_user(
            username="duplicate-student-user",
            email="student-existing@example.test",
            password="Safe-example-Password-927!",
        )
        existing_intern.intern_profile.student_id = "STU-duplicate-intern"
        existing_intern.intern_profile.save(update_fields=("student_id",))
        response = self.client.post(reverse("accounts:register"), {
            "username": "duplicate-student-new",
            "first_name": "Verify",
            "last_name": "Intern",
            "email": "student-new@example.test",
            "student_id": "STU-duplicate-intern",
            "course": "Computer Science",
            "year_level": "3",
            "placement_type": "platform",
            "password1": "Safe-example-Password-927!",
            "password2": "Safe-example-Password-927!",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("student_id", response.context["form"].errors)
        self.assertFalse(User.objects.filter(username="duplicate-student-new").exists())

    def test_verification_and_recovery_urls_are_removed_and_login_shows_assistance_message(self):
        for url in (
            "/accounts/verify/",
            "/accounts/forgot-password/",
            "/accounts/forgot-password/verify/",
            "/accounts/forgot-password/reset/",
            "/accounts/forgot-password/success/",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

        response = self.client.get(reverse("accounts:login"))
        self.assertContains(response, "For password assistance, please contact your institution's administrator.")
        self.assertNotContains(response, "Forgot your password?")
    def test_coordinator_role_displays_as_admin_without_changing_its_stored_value(self):
        coordinator = User.objects.create_user(
            username="existing-admin-role",
            password="Safe-example-Password-927!",
            role=User.Role.COORDINATOR,
        )

        coordinator.refresh_from_db()
        self.assertEqual(coordinator.role, "coordinator")
        self.assertEqual(coordinator.get_role_display(), "Admin")
        self.assertTrue(coordinator.is_admin)

    def test_staff_and_superuser_are_admin_without_changing_their_role(self):
        staff_user = User.objects.create_user(
            username="staff-admin-role",
            password="Safe-example-Password-927!",
            is_staff=True,
        )
        superuser = User.objects.create_user(
            username="superuser-admin-role",
            password="Safe-example-Password-927!",
            is_superuser=True,
            is_staff=False,
        )
        company = User.objects.create_user(
            username="non-admin-company",
            password="Safe-example-Password-927!",
            role=User.Role.COMPANY,
        )

        self.assertTrue(staff_user.is_admin)
        self.assertTrue(superuser.is_admin)
        self.assertEqual(superuser.role, User.Role.INTERN)
        self.assertFalse(company.is_admin)

    def test_route_guard_allows_superuser_to_admin_routes_without_staff_flag(self):
        superuser = User.objects.create_user(
            username="superuser-route-access",
            password="Safe-example-Password-927!",
            is_superuser=True,
            is_staff=False,
        )
        request = RequestFactory().get("/coordinator/dashboard/")
        request.user = superuser
        middleware = RoleBasedRouteGuardMiddleware(lambda _request: HttpResponse("ok"))

        response = middleware(request)

        self.assertEqual(response.status_code, 200)

    def test_route_guard_keeps_coordinator_out_of_intern_routes(self):
        coordinator = User.objects.create_user(
            username="admin-not-intern",
            password="Safe-example-Password-927!",
            role=User.Role.COORDINATOR,
        )
        request = RequestFactory().get("/intern/face/enroll/")
        request.user = coordinator
        middleware = RoleBasedRouteGuardMiddleware(lambda _request: HttpResponse("ok"))

        response = middleware(request)

        self.assertEqual(response.status_code, 403)

    def test_route_guard_allows_admin_worksite_management_but_not_other_company_routes(self):
        coordinator = User.objects.create_user(
            username="admin-company-worksite-access",
            password="Safe-example-Password-927!",
            role=User.Role.COORDINATOR,
        )
        middleware = RoleBasedRouteGuardMiddleware(lambda _request: HttpResponse("ok"))

        worksite_request = RequestFactory().get("/company/worksites/")
        worksite_request.user = coordinator
        worksite_response = middleware(worksite_request)
        self.assertEqual(worksite_response.status_code, 200)

        dashboard_request = RequestFactory().get("/company/dashboard/")
        dashboard_request.user = coordinator
        dashboard_response = middleware(dashboard_request)
        self.assertEqual(dashboard_response.status_code, 403)

    def test_login_page_has_accessible_password_visibility_toggle(self):
        response = self.client.get(reverse("accounts:login"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="id_password"')
        self.assertContains(response, 'aria-label="Show password"')
        self.assertContains(response, 'class="password-visibility-toggle"')
        self.assertEqual(response.content.count(b'data-password-icon'), 1)
        self.assertEqual(response.content.count(b'class="password-visibility-toggle"'), 1)
        self.assertContains(response, "data-login-password-feedback")
        self.assertContains(response, "Email or username")
        self.assertContains(response, "Register your company")
        self.assertNotContains(response, "Company Partner Portal")
        self.assertContains(response, 'passwordInput.type = revealPassword ? "text" : "password"')

    def test_legacy_company_login_url_redirects_to_the_main_sign_in_page(self):
        response = self.client.get(reverse("accounts:company_login"))

        self.assertRedirects(
            response,
            reverse("accounts:login"),
            fetch_redirect_response=False,
        )

    def test_main_login_accepts_username_or_email_and_routes_each_role(self):
        test_accounts = (
            ("intern-main-login", "intern@example.test", User.Role.INTERN, "portal:intern_dashboard", "intern-main-login"),
            ("company-main-login", "company@example.test", User.Role.COMPANY, "portal:company_dashboard", "company@example.test"),
            ("admin-main-login", "admin@example.test", User.Role.COORDINATOR, "portal:coordinator_dashboard", "admin-main-login"),
        )
        for username, email, role, dashboard_name, identifier in test_accounts:
            with self.subTest(role=role):
                User.objects.create_user(
                    username=username,
                    email=email,
                    password="Safe-example-Password-927!",
                    role=role,
                )
                response = self.client.post(
                    reverse("accounts:login"),
                    {
                        "username": identifier,
                        "password": "Safe-example-Password-927!",
                    },
                )

                self.assertRedirects(
                    response,
                    reverse("portal:dashboard"),
                    fetch_redirect_response=False,
                )
                dashboard_response = self.client.get(reverse("portal:dashboard"))
                self.assertRedirects(
                    dashboard_response,
                    reverse(dashboard_name),
                    fetch_redirect_response=False,
                )
                self.client.logout()

    def test_company_registration_page_forces_company_role(self):
        response = self.client.post(
            reverse("accounts:company_register"),
            {
                "username": "dedicated-company",
                "role": User.Role.INTERN,
                "company_name": "Dedicated Company",
                "company_address": "12 Green Road",
                "barangay": "137602024",
                "city_municipality": "137602000",
                "province": "130000000",
                "industry_type": "it",
                "contact_person_name": "Jamie Smith",
                "contact_person_position": "HR Manager",
                "official_email": "dedicated@example.test",
                "contact_number": "09171234567",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
        )

        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)
        user = User.objects.get(username="dedicated-company")
        self.assertEqual(user.role, User.Role.COMPANY)
        self.assertEqual(user.company_profile.company_name, "Dedicated Company")
        self.assertEqual(user.company_profile.province, "Metro Manila")
        self.assertEqual(user.company_profile.city_municipality, "City of Makati")
        self.assertEqual(user.company_profile.barangay, "San Isidro")
        self.assertEqual(user.company_profile.province_code, "130000000")
        self.assertEqual(user.company_profile.city_municipality_code, "137602000")
        self.assertEqual(user.company_profile.barangay_code, "137602024")
        self.assertFalse(user.company_profile.verified)

    def test_intern_registration_is_separate_from_company_registration(self):
        response = self.client.get(reverse("accounts:register"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="student_id"')
        self.assertNotContains(response, 'name="university"')
        self.assertNotIn("university", response.context["form"].fields)
        self.assertContains(response, INSTITUTION_NAME)
        self.assertContains(response, 'name="course"')
        self.assertContains(response, 'name="year_level"')
        self.assertContains(response, 'name="placement_type"')
        self.assertContains(response, '<input type="hidden" name="role"')
        self.assertContains(response, 'value="intern"')
        self.assertNotContains(response, 'name="company_name"')
        self.assertNotContains(response, 'data-role="company"')
        self.assertContains(response, "Company Partner registration page")
        self.assertContains(response, 'aria-controls="id_password1"')
        self.assertContains(response, 'aria-controls="id_password2"')
        self.assertContains(response, '<select name="year_level"')
        self.assertNotContains(response, '<option value="1">1st Year</option>')
        self.assertNotContains(response, '<option value="2">2nd Year</option>')
        self.assertContains(response, '<option value="3">3rd Year</option>')
        self.assertContains(response, '<option value="4">4th Year</option>')
        self.assertContains(response, '<select name="section"')
        self.assertContains(response, 'Select your year level first.')
        self.assertContains(response, INTERN_COURSE_PROGRAM)
        self.assertEqual(response.content.count(b'data-password-icon'), 2)
        self.assertNotContains(response, "data-password-visible-icon")
        self.assertContains(response, "Passwords do not match.")

    def test_registration_rejects_year_level_outside_the_four_choices(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "username": "invalid-year-intern",
                "first_name": "New",
                "last_name": "Intern",
                "email": "invalid-year@example.test",
                "student_id": "STU-REG-004",
                "course": "Computer Science",
                "year_level": "5",
                "placement_type": "platform",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("year_level", response.context["form"].errors)
        self.assertFalse(User.objects.filter(username="invalid-year-intern").exists())

    def test_registration_password_toggles_preserve_new_password_inputs(self):
        response = self.client.get(reverse("accounts:register"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-password-toggle')
        self.assertContains(response, 'aria-controls="id_password1"')
        self.assertContains(response, 'aria-controls="id_password2"')

    def test_registration_without_hidden_role_defaults_to_intern(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "username": "new-intern",
                "first_name": "New",
                "last_name": "Intern",
                "email": "new@example.test",
                "student_id": "STU-REG-001",
                "university": "Different University",
                "course": "Computer Science",
                "year_level": "3",
                "section": "3-2",
                "placement_type": "platform",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
            follow=True,
        )

        self.assertEqual(response.redirect_chain, [(reverse("accounts:login"), 302)])
        self.assertContains(response, "Intern account created. You can sign in now.")
        user = User.objects.get(username="new-intern")
        self.assertEqual(user.intern_profile.university, INSTITUTION_NAME)
        self.assertEqual(user.intern_profile.student_id, "STU-REG-001")
        self.assertEqual(user.intern_profile.course, INTERN_COURSE_PROGRAM)
        self.assertEqual(user.intern_profile.year_level, 3)
        self.assertEqual(user.intern_profile.section, "3-2")
        self.assertEqual(user.intern_profile.placement_type, "platform")
        self.assertIsNone(user.email_verified_at)
        self.assertTrue(user.is_active)

    def test_intern_registration_requires_academic_profile(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "username": "incomplete-intern",
                "first_name": "New",
                "last_name": "Intern",
                "email": "incomplete@example.test",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="incomplete-intern").exists())

    def test_existing_university_data_is_preserved_and_admin_displays_canonical_name(self):
        user = User.objects.create_user(username="legacy-university-intern")
        profile = user.intern_profile
        profile.university = "Legacy University"
        profile.save(update_fields=("university",))
        admin = User.objects.create_superuser(
            username="institution-admin",
            password="Safe-example-Password-927!",
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("admin:portal_internprofile_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, INSTITUTION_NAME)
        self.assertNotContains(response, "Legacy University")
        profile.refresh_from_db()
        self.assertEqual(profile.university, "Legacy University")

    def test_main_registration_cannot_create_a_company_account(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "username": "company-on-intern-form",
                "role": User.Role.COMPANY,
                "company_name": "Company on Intern Form",
                "company_address": "12 Green Road",
                "barangay": "San Isidro",
                "city_municipality": "Makati",
                "province": "Metro Manila",
                "industry_type": "it",
                "contact_person_name": "Jamie Smith",
                "contact_person_position": "HR Manager",
                "official_email": "main-register-company@example.test",
                "contact_number": "09171234567",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="company-on-intern-form").exists())

    def test_registration_validates_phone_and_allows_common_name_punctuation(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "username": "valid-phone-intern",
                "first_name": "Anne-Marie",
                "last_name": "O’Neil",
                "email": "valid-phone@example.test",
                "phone": "0917 123 4567",
                "student_id": "STU-REG-002",
                "university": "Example University",
                "course": "Computer Science",
                "year_level": "3",
                "section": "3-1",
                "placement_type": "platform",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
        )

        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)
        user = User.objects.get(username="valid-phone-intern")
        self.assertEqual(user.phone, "+639171234567")

    def test_registration_rejects_invalid_phone_and_email(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "username": "invalid-contact-intern",
                "first_name": "Valid",
                "last_name": "Name",
                "email": "not-an-email",
                "phone": "0917ABC4567",
                "student_id": "STU-REG-003",
                "university": "Example University",
                "course": "Computer Science",
                "year_level": "3",
                "section": "3-1",
                "placement_type": "platform",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter a valid email address.")
        self.assertContains(response, "Enter a Philippine phone number")
        self.assertFalse(User.objects.filter(username="invalid-contact-intern").exists())

    def test_company_registration_requires_location_fields(self):
        response = self.client.post(
            reverse("accounts:company_register"),
            {
                "username": "incomplete-company",
                "role": User.Role.COMPANY,
                "company_name": "Example Company",
                "company_address": "12 Green Road",
                "province": "130000000",
                "industry_type": "it",
                "contact_person_name": "Jamie Smith",
                "contact_person_position": "HR Manager",
                "official_email": "company@example.test",
                "contact_number": "09171234567",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("city_municipality", response.context["form"].errors)
        self.assertIn("barangay", response.context["form"].errors)
        self.assertFalse(User.objects.filter(username="incomplete-company").exists())

    def test_admin_can_view_registered_accounts_without_password_data(self):
        User.objects.create_user(username="registered-intern", password="Safe-example-Password-927!")
        User.objects.create_user(
            username="registered-company",
            password="Safe-example-Password-927!",
            role=User.Role.COMPANY,
        )
        coordinator = User.objects.create_user(
            username="portal-admin-only",
            password="Safe-example-Password-927!",
            role=User.Role.COORDINATOR,
        )
        self.client.force_login(coordinator)
        self.assertEqual(self.client.get(reverse("admin:accounts_user_changelist")).status_code, 302)

        admin_user = User.objects.create_superuser(
            username="site-admin",
            email="admin@example.test",
            password="Safe-example-Password-927!",
        )
        self.client.force_login(admin_user)

        response = self.client.get(reverse("admin:accounts_user_changelist"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "registered-intern")
        self.assertContains(response, "registered-company")
        self.assertNotContains(response, "pbkdf2_sha256")

    def test_company_registration_creates_company_profile(self):
        response = self.client.post(
            reverse("accounts:company_register"),
            {
                "username": "new-company",
                "first_name": "North",
                "last_name": "Studio",
                "role": User.Role.COMPANY,
                "company_name": "North Studio",
                "company_address": "12 Green Road, Springfield",
                "barangay": "137602024",
                "city_municipality": "137602000",
                "province": "130000000",
                "postal_code": "1200",
                "industry_type": "it",
                "contact_person_name": "Jamie Smith",
                "contact_person_position": "HR Manager",
                "official_email": "north@example.test",
                "contact_number": "0917-123-4567",
                "company_website": "https://north.example.test",
                "moa_reference_number": "MOA-2026-001",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
        )
        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)
        user = User.objects.get(username="new-company")
        self.assertEqual(user.role, User.Role.COMPANY)
        self.assertEqual(user.email, "north@example.test")
        self.assertEqual(user.phone, "+639171234567")
        self.assertEqual(user.first_name, "Jamie")
        self.assertEqual(user.last_name, "Smith")
        self.assertEqual(user.company_profile.organization, "North Studio")
        self.assertEqual(user.company_profile.company_name, "North Studio")
        self.assertEqual(user.company_profile.company_address, "12 Green Road, Springfield")
        self.assertEqual(user.company_profile.barangay, "San Isidro")
        self.assertEqual(user.company_profile.city_municipality, "City of Makati")
        self.assertEqual(user.company_profile.province, "Metro Manila")
        self.assertEqual(user.company_profile.province_code, "130000000")
        self.assertEqual(user.company_profile.city_municipality_code, "137602000")
        self.assertEqual(user.company_profile.barangay_code, "137602024")
        self.assertEqual(user.company_profile.postal_code, "1200")
        self.assertEqual(user.company_profile.industry_type, "it")
        self.assertEqual(user.company_profile.contact_person_name, "Jamie Smith")
        self.assertEqual(user.company_profile.contact_person_position, "HR Manager")
        self.assertEqual(user.company_profile.official_email, "north@example.test")
        self.assertEqual(user.company_profile.contact_number, "+639171234567")
        self.assertEqual(user.company_profile.company_website, "https://north.example.test")
        self.assertEqual(user.company_profile.moa_reference_number, "MOA-2026-001")
        self.assertFalse(user.company_profile.verified)
        self.assertIsNone(user.email_verified_at)

    def test_intern_cannot_open_coordinator_routes(self):
        user = User.objects.create_user(username="intern", password="Safe-example-Password-927!")
        self.client.force_login(user)
        response = self.client.get(reverse("portal:coordinator_dashboard"))
        self.assertEqual(response.status_code, 403)









    def test_company_registration_renders_cascading_psgc_dropdowns_in_order(self):
        response = self.client.get(reverse("accounts:company_register"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("data-psgc-cascade", html)
        self.assertNotIn("maps.googleapis.com", html)
        self.assertNotIn("libraries=places", html)
        province_pos = html.index('name="province"')
        city_pos = html.index('name="city_municipality"')
        barangay_pos = html.index('name="barangay"')
        self.assertLess(province_pos, city_pos)
        self.assertLess(city_pos, barangay_pos)
        self.assertIn('name="city_municipality" data-psgc-city="" aria-describedby="address-cascade-status" disabled', html)
        self.assertIn('name="barangay" data-psgc-barangay="" aria-describedby="address-cascade-status" disabled', html)
        self.assertContains(response, "Bulacan")
        self.assertContains(response, "Metro Manila")

    def test_psgc_location_endpoints_serve_local_bulacan_and_national_data(self):
        provinces = self.client.get(reverse("accounts:location_provinces"))
        self.assertEqual(provinces.status_code, 200)
        province_list = provinces.json()["provinces"]
        self.assertGreaterEqual(len(province_list), 80)
        self.assertIn({"code": "031400000", "name": "Bulacan"}, province_list)

        bulacan_cities = self.client.get(reverse("accounts:location_cities"), {"province": "031400000"})
        self.assertEqual(bulacan_cities.status_code, 200)
        city_names = [item["name"] for item in bulacan_cities.json()["cities"]]
        self.assertIn("City of Malolos", city_names)
        self.assertIn("Angat", city_names)
        self.assertNotIn("City of Makati", city_names)

        angat_barangays = self.client.get(reverse("accounts:location_barangays"), {"city": "031401000"})
        self.assertEqual(angat_barangays.status_code, 200)
        brgy_names = [item["name"] for item in angat_barangays.json()["barangays"]]
        self.assertIn("Banaban", brgy_names)
        self.assertNotIn("Cabadiangan", brgy_names)

        self.assertEqual(self.client.get(reverse("accounts:location_cities")).status_code, 400)
        self.assertEqual(self.client.get(reverse("accounts:location_cities"), {"province": "999999999"}).status_code, 400)
        self.assertEqual(self.client.get(reverse("accounts:location_barangays"), {"city": "999999999"}).status_code, 400)

    def test_company_registration_rejects_mismatched_location_hierarchy_and_preserves_choices(self):
        base_payload = {
            "username": "bulacan-company",
            "company_name": "Bulacan Tech Corp",
            "company_address": "88 MacArthur Highway",
            "industry_type": "it",
            "contact_person_name": "Maria Santos",
            "contact_person_position": "HR Lead",
            "official_email": "bulacan@example.test",
            "contact_number": "09171234567",
            "password1": "Safe-example-Password-927!",
            "password2": "Safe-example-Password-927!",
        }
        wrong_city = self.client.post(reverse("accounts:company_register"), {
            **base_payload,
            "province": "031400000",
            "city_municipality": "137602000",
            "barangay": "137602024",
        })
        self.assertEqual(wrong_city.status_code, 200)
        self.assertIn("city_municipality", wrong_city.context["form"].errors)
        self.assertFalse(User.objects.filter(username="bulacan-company").exists())

        wrong_barangay = self.client.post(reverse("accounts:company_register"), {
            **base_payload,
            "province": "031400000",
            "city_municipality": "031401000",
            "barangay": "137602024",
        })
        self.assertEqual(wrong_barangay.status_code, 200)
        self.assertIn("barangay", wrong_barangay.context["form"].errors)
        self.assertNotIn("disabled", wrong_barangay.context["form"].fields["city_municipality"].widget.attrs)
        self.assertNotIn("disabled", wrong_barangay.context["form"].fields["barangay"].widget.attrs)
        self.assertFalse(User.objects.filter(username="bulacan-company").exists())

        valid = self.client.post(reverse("accounts:company_register"), {
            **base_payload,
            "province": "031400000",
            "city_municipality": "031401000",
            "barangay": "031401001",
        })
        self.assertRedirects(valid, reverse("accounts:login"), fetch_redirect_response=False)
        user = User.objects.get(username="bulacan-company")
        profile = user.company_profile
        self.assertEqual(profile.province, "Bulacan")
        self.assertEqual(profile.city_municipality, "Angat")
        self.assertEqual(profile.barangay, "Banaban")
        self.assertEqual(profile.province_code, "031400000")
        self.assertEqual(profile.city_municipality_code, "031401000")
        self.assertEqual(profile.barangay_code, "031401001")

    def test_existing_legacy_company_profile_address_is_preserved_without_psgc_codes(self):
        legacy_user = User.objects.create_user(
            username="legacy-company",
            email="legacy@example.test",
            password="Safe-example-Password-927!",
            role=User.Role.COMPANY,
        )
        profile = legacy_user.company_profile
        profile.company_name = "Legacy Builders"
        profile.company_address = "45 Heritage St"
        profile.province = "Bulacan"
        profile.city_municipality = "Malolos"
        profile.barangay = "Mojon"
        profile.industry_type = CompanyProfile.IndustryType.CORPORATE
        profile.contact_person_name = "Juan Dela Cruz"
        profile.contact_person_position = "Manager"
        profile.official_email = "legacy@example.test"
        profile.contact_number = "09171234567"
        profile.save()

        self.client.force_login(legacy_user)
        page = self.client.get(reverse("portal:company_profile"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Barangay Mojon, Malolos, Bulacan")
        profile.refresh_from_db()
        self.assertEqual(profile.province_code, "")
        self.assertEqual(profile.province, "Bulacan")

    def test_intern_registration_validates_year_level_and_dependent_section_combinations(self):
        base_payload = {
            "first_name": "Juan",
            "last_name": "Dela Cruz",
            "student_id": "STU-SEC-001",
            "course": "Manipulated Course",
            "placement_type": "platform",
            "password1": "Safe-example-Password-927!",
            "password2": "Safe-example-Password-927!",
        }

        # Reject 1st Year and 2nd Year on new registration
        for invalid_year in ("1", "2"):
            resp = self.client.post(reverse("accounts:register"), {
                **base_payload,
                "username": f"invalid-yr-{invalid_year}",
                "email": f"invalid-yr-{invalid_year}@example.test",
                "year_level": invalid_year,
                "section": "3-1",
            })
            self.assertEqual(resp.status_code, 200)
            self.assertIn("year_level", resp.context["form"].errors)
            self.assertFalse(User.objects.filter(username=f"invalid-yr-{invalid_year}").exists())

        # Reject mismatched year_level and section, missing section, and manipulated section
        invalid_combos = [
            ("3", "4-1"),
            ("3", "4-2"),
            ("4", "3-1"),
            ("4", "3-2"),
            ("3", ""),
            ("4", "5-1"),
        ]
        for idx, (year_val, sec_val) in enumerate(invalid_combos):
            uname = f"mismatch-{idx}"
            resp = self.client.post(reverse("accounts:register"), {
                **base_payload,
                "username": uname,
                "email": f"{uname}@example.test",
                "student_id": f"STU-MIS-{idx}",
                "year_level": year_val,
                "section": sec_val,
            })
            self.assertEqual(resp.status_code, 200)
            self.assertIn("section", resp.context["form"].errors)
            self.assertFalse(User.objects.filter(username=uname).exists())

        # Accept all four valid combinations and force backend course assignment
        valid_combos = [("3", "3-1"), ("3", "3-2"), ("4", "4-1"), ("4", "4-2")]
        for idx, (year_val, sec_val) in enumerate(valid_combos):
            uname = f"valid-sec-{idx}"
            resp = self.client.post(reverse("accounts:register"), {
                **base_payload,
                "username": uname,
                "email": f"{uname}@example.test",
                "student_id": f"STU-VAL-{idx}",
                "year_level": year_val,
                "section": sec_val,
            })
            self.assertRedirects(resp, reverse("accounts:login"), fetch_redirect_response=False)
            user = User.objects.get(username=uname)
            self.assertEqual(user.intern_profile.year_level, int(year_val))
            self.assertEqual(user.intern_profile.section, sec_val)
            self.assertEqual(user.intern_profile.course, INTERN_COURSE_PROGRAM)

    def test_historical_intern_records_with_1st_or_2nd_year_remain_accessible(self):
        legacy_intern = User.objects.create_user(
            username="legacy-1st-year",
            email="legacy1@example.test",
            password="Safe-example-Password-927!",
        )
        profile = legacy_intern.intern_profile
        profile.year_level = InternProfile.YearLevel.FIRST_YEAR
        profile.course = "Legacy BSIT"
        profile.save(update_fields=("year_level", "course"))

        self.client.force_login(legacy_intern)
        resp = self.client.get(reverse("portal:profile"))
        self.assertEqual(resp.status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.year_level, 1)
        self.assertEqual(profile.course, "Legacy BSIT")

    def test_mobile_navigation_is_role_scoped_and_accessible(self):
        intern = User.objects.create_user(
            username="nav-intern",
            email="nav-intern@example.test",
            password="Safe-example-Password-927!",
            role=User.Role.INTERN,
        )
        self.client.force_login(intern)
        intern_resp = self.client.get(reverse("portal:intern_dashboard"))
        self.assertEqual(intern_resp.status_code, 200)
        self.assertContains(intern_resp, 'class="menu-toggle"')
        self.assertContains(intern_resp, 'class="drawer-close"')
        self.assertNotContains(intern_resp, 'class="mobile-bottom-nav"')
        self.assertContains(intern_resp, "Sign out")
        self.assertNotContains(intern_resp, "Approval Center")
        self.assertNotContains(intern_resp, "User Directory")

        company = User.objects.create_user(
            username="nav-company",
            email="nav-company@example.test",
            password="Safe-example-Password-927!",
            role=User.Role.COMPANY,
        )
        self.client.force_login(company)
        company_resp = self.client.get(reverse("portal:company_dashboard"))
        self.assertEqual(company_resp.status_code, 200)
        self.assertContains(company_resp, 'class="menu-toggle"')
        self.assertContains(company_resp, 'class="drawer-close"')
        self.assertContains(company_resp, "Company profile")
        self.assertNotContains(company_resp, 'class="mobile-bottom-nav"')
        self.assertNotContains(company_resp, "Approval Center")

        coordinator = User.objects.create_user(
            username="nav-admin",
            email="nav-admin@example.test",
            password="Safe-example-Password-927!",
            role=User.Role.COORDINATOR,
        )
        self.client.force_login(coordinator)
        admin_resp = self.client.get(reverse("portal:coordinator_dashboard"))
        self.assertEqual(admin_resp.status_code, 200)
        self.assertContains(admin_resp, 'class="menu-toggle"')
        self.assertContains(admin_resp, 'class="drawer-close"')
        self.assertContains(admin_resp, "Approval Center")
        self.assertContains(admin_resp, "User Directory")
        self.assertNotContains(admin_resp, 'class="mobile-bottom-nav"')
