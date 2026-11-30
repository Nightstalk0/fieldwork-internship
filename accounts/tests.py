from datetime import timedelta
from io import BytesIO
import json
import re
import socket
from smtplib import SMTPException
from unittest.mock import MagicMock, patch
import urllib.error

from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.core.mail.backends.locmem import EmailBackend as LocmemEmailBackend
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from portal.models import CompanyProfile, INSTITUTION_NAME, InternProfile

from .email_backends import (
    EmailDeliveryError,
    GoogleAppsScriptEmailBackend,
    ResendEmailBackend,
    email_delivery_context,
)
from .middleware import RoleBasedRouteGuardMiddleware
from .models import PasswordResetCode, PendingRegistration, User


@override_settings(EMAIL_DELIVERY_CONFIGURED=True)
class AccountFlowTests(TestCase):
    GOOGLE_SCRIPT_URL = "https://script.google.com/macros/s/test-deployment-id/exec"
    GOOGLE_SCRIPT_SECRET = "test-script-secret"

    def _google_script_response(self, body=b'{"ok":true}', status=200):
        response = MagicMock()
        response.status = status
        response.read.return_value = body
        response_context = MagicMock()
        response_context.__enter__.return_value = response
        response_context.__exit__.return_value = False
        return response_context

    def _register_intern(self, *, username="verify-intern", email="verify@example.test"):
        return self.client.post(reverse("accounts:register"), {
            "username": username,
            "first_name": "Verify",
            "last_name": "Intern",
            "email": email,
            "student_id": f"STU-{username}",
            "course": "Computer Science",
            "year_level": "3",
            "placement_type": "platform",
            "password1": "Safe-example-Password-927!",
            "password2": "Safe-example-Password-927!",
        })

    def _last_verification_code(self):
        match = re.search(r"(?<!\d)(\d{6})(?!\d)", mail.outbox[-1].body)
        self.assertIsNotNone(match)
        return match.group(1)

    def test_intern_account_stays_inactive_until_email_code_is_confirmed(self):
        response = self._register_intern()
        self.assertRedirects(response, reverse("accounts:verify_contact"))
        pending = PendingRegistration.objects.get(username="verify-intern")
        self.assertFalse(User.objects.filter(username="verify-intern").exists())
        self.assertFalse(InternProfile.objects.filter(student_id=f"STU-verify-intern").exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("verify@example.test", mail.outbox[0].to)
        code = self._last_verification_code()

        self.assertFalse(self.client.login(username="verify-intern", password="Safe-example-Password-927!"))
        dashboard = self.client.get(reverse("portal:intern_dashboard"))
        self.assertEqual(dashboard.status_code, 302)
        self.assertIn(reverse("accounts:login"), dashboard.url)
        attendance = self.client.post(reverse("portal:attendance"), {"action": "clock_in"})
        self.assertEqual(attendance.status_code, 302)
        self.assertFalse(User.objects.filter(username="verify-intern").exists())

        incorrect = self.client.post(reverse("accounts:verify_contact"), {
            "action": "verify", "email": "verify@example.test", "code": "000000" if code != "000000" else "000001",
        })
        self.assertEqual(incorrect.status_code, 200)
        pending.refresh_from_db()
        self.assertEqual(pending.failed_attempts, 1)
        self.assertFalse(User.objects.filter(username="verify-intern").exists())
        self.assertNotIn(code, pending.code_hash)

        verified = self.client.post(reverse("accounts:verify_contact"), {
            "action": "verify", "email": "verify@example.test", "code": code,
        })
        self.assertRedirects(verified, reverse("portal:dashboard"), fetch_redirect_response=False)
        user = User.objects.get(username="verify-intern")
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertIsNotNone(user.email_verified_at)
        self.assertTrue(InternProfile.objects.filter(user=user, student_id="STU-verify-intern").exists())
        self.assertFalse(PendingRegistration.objects.filter(pk=pending.pk).exists())
        self.assertEqual(self.client.get(reverse("portal:intern_dashboard")).status_code, 200)
        self.client.logout()
        reused_code = self.client.post(reverse("accounts:verify_contact"), {
            "action": "verify", "email": user.email, "code": code,
        })
        self.assertEqual(reused_code.status_code, 200)

    def test_registration_restart_and_retry_do_not_create_duplicate_accounts(self):
        self._register_intern(username="restart-intern", email="restart@example.test")
        first_pending = PendingRegistration.objects.get(username="restart-intern")
        self.assertFalse(User.objects.filter(username="restart-intern").exists())

        restarted = self.client.post(reverse("accounts:verify_contact"), {"action": "restart"})
        self.assertRedirects(restarted, reverse("accounts:register"), fetch_redirect_response=False)
        self.assertFalse(PendingRegistration.objects.filter(pk=first_pending.pk).exists())
        self.assertFalse(User.objects.filter(username="restart-intern").exists())

        self._register_intern(username="restart-intern", email="restart@example.test")
        pending = PendingRegistration.objects.get(username="restart-intern")
        self.assertEqual(PendingRegistration.objects.filter(email="restart@example.test").count(), 1)
        self.assertFalse(User.objects.filter(username="restart-intern").exists())
        self.client.post(reverse("accounts:verify_contact"), {
            "action": "verify",
            "email": pending.email,
            "code": self._last_verification_code(),
        })
        self.assertEqual(User.objects.filter(username="restart-intern").count(), 1)
        self.assertEqual(InternProfile.objects.filter(user__username="restart-intern").count(), 1)

        self.client.logout()
        duplicate = self._register_intern(username="restart-intern", email="restart@example.test")
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(User.objects.filter(username="restart-intern").count(), 1)

    def test_company_email_verification_is_separate_from_admin_company_approval(self):
        response = self.client.post(reverse("accounts:company_register"), {
            "username": "verified-company",
            "company_name": "Verified Company",
            "company_address": "12 Green Road",
            "barangay": "137602024",
            "city_municipality": "137602000",
            "province": "130000000",
            "industry_type": "it",
            "contact_person_name": "Jamie Smith",
            "contact_person_position": "HR Manager",
            "official_email": "verify-company@example.test",
            "contact_number": "09171234567",
            "password1": "Safe-example-Password-927!",
            "password2": "Safe-example-Password-927!",
        })
        self.assertRedirects(response, reverse("accounts:verify_contact"))
        pending = PendingRegistration.objects.get(username="verified-company")
        self.assertFalse(User.objects.filter(username="verified-company").exists())
        self.assertFalse(CompanyProfile.objects.filter(official_email="verify-company@example.test").exists())
        code = self._last_verification_code()
        verified = self.client.post(reverse("accounts:verify_contact"), {
            "action": "verify", "email": pending.email, "code": code,
        })
        self.assertRedirects(verified, reverse("portal:dashboard"), fetch_redirect_response=False)
        user = User.objects.get(username="verified-company")
        user.refresh_from_db()
        user.company_profile.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertIsNotNone(user.email_verified_at)
        self.assertFalse(user.company_profile.verified)
        self.assertFalse(PendingRegistration.objects.filter(pk=pending.pk).exists())
        company_dashboard = self.client.get(reverse("portal:company_dashboard"))
        self.assertEqual(company_dashboard.status_code, 200)
        self.assertContains(company_dashboard, "Profile awaiting verification")
        self.assertNotContains(company_dashboard, "Post opportunity")
        self.assertEqual(self.client.get(reverse("portal:company_profile")).status_code, 200)
        self.assertEqual(self.client.get(reverse("portal:posting_create")).status_code, 403)
        self.assertEqual(self.client.get(reverse("portal:company_worksites")).status_code, 403)

    def test_registration_code_expiry_resend_cooldowns_and_hourly_counter_reset(self):
        self._register_intern()
        pending = PendingRegistration.objects.get(username="verify-intern")
        code_record = pending
        initial_code = code_record.code_hash

        too_soon = self.client.post(reverse("accounts:verify_contact"), {
            "action": "resend", "email": pending.email,
        }, follow=True)
        self.assertContains(too_soon, "wait 15 seconds")
        code_record.refresh_from_db()
        self.assertEqual(code_record.resend_count, 0)
        self.assertEqual(code_record.code_hash, initial_code)

        for resend_number in range(1, 4):
            code_record.last_sent_at = timezone.now() - timedelta(seconds=20)
            code_record.save(update_fields=("last_sent_at",))
            sent = self.client.post(reverse("accounts:verify_contact"), {
                "action": "resend", "email": pending.email,
            })
            self.assertRedirects(sent, reverse("accounts:verify_contact"))
            code_record.refresh_from_db()
            self.assertEqual(code_record.resend_count, resend_number)

        code_record.last_sent_at = timezone.now() - timedelta(seconds=20)
        code_record.save(update_fields=("last_sent_at",))
        fourth_resend = self.client.post(reverse("accounts:verify_contact"), {
            "action": "resend", "email": pending.email,
        }, follow=True)
        self.assertContains(fourth_resend, "wait 280 seconds")
        code_record.refresh_from_db()
        self.assertEqual(code_record.resend_count, 3)

        code_record.last_sent_at = timezone.now() - timedelta(hours=1, seconds=1)
        code_record.expires_at = timezone.now() - timedelta(seconds=1)
        code_record.save(update_fields=("last_sent_at", "expires_at"))
        expired_raw_code = self._last_verification_code()
        expired_attempt = self.client.post(reverse("accounts:verify_contact"), {
            "action": "verify", "email": pending.email, "code": expired_raw_code,
        })
        self.assertEqual(expired_attempt.status_code, 200)
        self.assertFalse(User.objects.filter(username="verify-intern").exists())
        resent = self.client.post(reverse("accounts:verify_contact"), {
            "action": "resend", "email": pending.email,
        })
        self.assertRedirects(resent, reverse("accounts:verify_contact"))
        code_record.refresh_from_db()
        self.assertEqual(code_record.resend_count, 1)
        self.assertGreater(code_record.expires_at, timezone.now())
        self.assertNotEqual(code_record.code_hash, initial_code)

    def test_email_correction_rejects_duplicates_and_syncs_company_profile(self):
        response = self.client.post(reverse("accounts:company_register"), {
            "username": "correctable-company",
            "company_name": "Correctable Company",
            "company_address": "12 Green Road",
            "barangay": "137602024",
            "city_municipality": "137602000",
            "province": "130000000",
            "industry_type": "it",
            "contact_person_name": "Jamie Smith",
            "contact_person_position": "HR Manager",
            "official_email": "before@example.test",
            "contact_number": "09171234567",
            "password1": "Safe-example-Password-927!",
            "password2": "Safe-example-Password-927!",
        })
        self.assertEqual(response.status_code, 302)
        pending = PendingRegistration.objects.get(username="correctable-company")
        self.assertFalse(User.objects.filter(username="correctable-company").exists())
        existing = User.objects.create_user(username="existing-email", email="taken@example.test")

        duplicate = self.client.post(reverse("accounts:verify_contact"), {
            "action": "change_email", "email": existing.email,
        })
        self.assertEqual(duplicate.status_code, 200)
        pending.refresh_from_db()
        self.assertEqual(pending.email, "before@example.test")

        code_record = pending
        code_record.last_sent_at = timezone.now() - timedelta(seconds=20)
        code_record.save(update_fields=("last_sent_at",))
        changed = self.client.post(reverse("accounts:verify_contact"), {
            "action": "change_email", "email": "after@example.test",
        })
        self.assertRedirects(changed, reverse("accounts:verify_contact"))
        pending.refresh_from_db()
        code_record.refresh_from_db()
        self.assertEqual(pending.email, "after@example.test")
        self.assertEqual(code_record.email, "after@example.test")
        self.assertFalse(User.objects.filter(username="correctable-company").exists())
        verified = self.client.post(reverse("accounts:verify_contact"), {
            "action": "verify",
            "email": "after@example.test",
            "code": self._last_verification_code(),
        })
        self.assertRedirects(verified, reverse("portal:dashboard"), fetch_redirect_response=False)
        user = User.objects.get(username="correctable-company")
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertEqual(user.company_profile.official_email, "after@example.test")

    def test_registration_email_delivery_failure_keeps_account_inactive_and_retryable(self):
        with patch("accounts.views.send_mail", side_effect=OSError("provider unavailable")):
            response = self._register_intern(username="mail-failure", email="failure@example.test")
        self.assertRedirects(response, reverse("accounts:verify_contact"))
        pending = PendingRegistration.objects.get(username="mail-failure")
        self.assertFalse(User.objects.filter(username="mail-failure").exists())
        self.assertTrue(pending.code_hash)
        self.assertFalse(self.client.login(username="mail-failure", password="Safe-example-Password-927!"))

    @override_settings(EMAIL_DELIVERY_CONFIGURED=False)
    def test_unconfigured_email_delivery_is_never_reported_as_sent(self):
        with patch("accounts.views.send_mail") as send_mail_mock:
            response = self._register_intern(
                username="unconfigured-mail",
                email="unconfigured@example.test",
            )
        self.assertRedirects(response, reverse("accounts:verify_contact"))
        pending = PendingRegistration.objects.get(username="unconfigured-mail")
        self.assertFalse(User.objects.filter(username="unconfigured-mail").exists())
        self.assertFalse(pending.code_hash)
        send_mail_mock.assert_not_called()
        page = self.client.get(reverse("accounts:verify_contact"))
        self.assertNotContains(page, "No code was sent because email delivery is not configured")
        self.assertContains(page, "Email verification is required to activate your account")

    def test_resend_response_does_not_disclose_whether_email_has_an_account(self):
        existing_user = User.objects.create_user(
            username="existing-resend-user",
            email="existing-resend@example.test",
            password="Safe-example-Password-927!",
        )
        existing_user.email_verified_at = timezone.now()
        existing_user.save(update_fields=("email_verified_at",))
        existing_response = self.client.post(reverse("accounts:verify_contact"), {
            "action": "resend", "email": existing_user.email,
        }, follow=True)
        unknown_response = self.client.post(reverse("accounts:verify_contact"), {
            "action": "resend", "email": "unknown@example.test",
        }, follow=True)

        self.assertContains(existing_response, "If that address has an inactive registration")
        self.assertContains(unknown_response, "If that address has an inactive registration")
        self.assertFalse(mail.outbox)

    @override_settings(
        RESEND_API_KEY="test-resend-key",
        DEFAULT_FROM_EMAIL="Fieldwork <no-reply@example.test>",
        EMAIL_TIMEOUT=10,
        EMAIL_BACKEND="accounts.email_backends.ResendEmailBackend",
        EMAIL_DELIVERY_CONFIGURED=True,
    )
    def test_resend_http_backend_forms_api_request_and_handles_success(self):
        response = MagicMock()
        response.status = 200
        response_context = MagicMock()
        response_context.__enter__.return_value = response
        response_context.__exit__.return_value = False

        message = EmailMessage(
            "Password reset",
            "Your code is 123456",
            "Fieldwork <no-reply@example.test>",
            ["recipient@example.test"],
        )

        self.assertIsInstance(mail.get_connection(), ResendEmailBackend)
        with self.assertLogs("accounts.email_backends", level="INFO") as captured_logs:
            with patch("urllib.request.urlopen", return_value=response_context) as urlopen:
                with email_delivery_context(
                    workflow_stage="password_recovery",
                    attempt_id="safe-test-attempt",
                    request_time="2026-11-30T00:00:00+00:00",
                ):
                    sent = mail.get_connection().send_messages([message])

        self.assertEqual(sent, 1)
        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(request.full_url, "https://api.resend.com/emails")
        self.assertEqual(request.method, "POST")
        self.assertEqual(payload["to"], ["recipient@example.test"])
        self.assertEqual(payload["subject"], "Password reset")
        self.assertEqual(payload["text"], "Your code is 123456")
        self.assertEqual(request.headers["Authorization"], "Bearer test-resend-key")
        logs = " ".join(captured_logs.output)
        self.assertIn("provider_status=200", logs)
        self.assertIn("workflow_stage=password_recovery", logs)
        self.assertIn("attempt_id=safe-test-attempt", logs)
        self.assertIn("configured_sender=no-reply@example.test", logs)
        self.assertNotIn("test-resend-key", logs)
        self.assertNotIn("recipient@example.test", logs)
        self.assertNotIn("123456", logs)

    def test_resend_http_backend_rejects_missing_api_key_without_network_request(self):
        message = EmailMessage("Password reset", "Do not log this body", "from@example.test", ["to@example.test"])
        with override_settings(RESEND_API_KEY=""):
            backend = ResendEmailBackend()
            with self.assertLogs("accounts.email_backends", level="ERROR") as captured_logs:
                with patch("urllib.request.urlopen") as urlopen:
                    with self.assertRaises(EmailDeliveryError) as raised:
                        backend.send_messages([message])

        self.assertEqual(raised.exception.safe_detail, "provider credentials are not configured")
        urlopen.assert_not_called()
        self.assertIn("configured=False", " ".join(captured_logs.output))
        self.assertNotIn("Do not log this body", " ".join(captured_logs.output))

    @override_settings(RESEND_API_KEY="test-resend-key")
    def test_resend_http_backend_safely_logs_invalid_api_key_response(self):
        message = EmailMessage("Password reset", "Recovery code 123456", "from@example.test", ["to@example.test"])
        error_body = (
            b'{"name":"invalid_api_key","message":"API key bad for recipient@example.test, '
            b'code 123456, re_test-resend-secret"}'
        )
        http_error = urllib.error.HTTPError(
            "https://api.resend.com/emails",
            401,
            "Unauthorized",
            {},
            BytesIO(error_body),
        )

        with self.assertLogs("accounts.email_backends", level="ERROR") as captured_logs:
            with patch("urllib.request.urlopen", side_effect=http_error):
                with self.assertRaises(EmailDeliveryError) as raised:
                    ResendEmailBackend().send_messages([message])

        logs = " ".join(captured_logs.output)
        self.assertEqual(raised.exception.status_code, 401)
        self.assertIn("provider_status=401", logs)
        self.assertIn("invalid_api_key", logs)
        self.assertIn("provider credentials rejected", logs)
        self.assertNotIn("recipient@example.test", logs)
        self.assertNotIn("123456", logs)
        self.assertNotIn("test-resend-key", logs)
        self.assertNotIn("re_test-resend-secret", logs)
        self.assertNotIn("Recovery code 123456", logs)

    @override_settings(RESEND_API_KEY="test-resend-key")
    def test_resend_http_backend_logs_provider_rejection_safely(self):
        message = EmailMessage("Password reset", "Recovery code 123456", "from@example.test", ["to@example.test"])
        http_error = urllib.error.HTTPError(
            "https://api.resend.com/emails",
            422,
            "Unprocessable Entity",
            {},
            BytesIO(b'{"name":"validation_error","message":"Sender rejected for sender@example.test"}'),
        )

        with self.assertLogs("accounts.email_backends", level="ERROR") as captured_logs:
            with patch("urllib.request.urlopen", side_effect=http_error):
                with self.assertRaises(EmailDeliveryError) as raised:
                    ResendEmailBackend().send_messages([message])

        logs = " ".join(captured_logs.output)
        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("provider_status=422", logs)
        self.assertIn("validation_error", logs)
        self.assertIn("sender configuration rejected", logs)
        self.assertIn("Sender rejected for [email]", logs)
        self.assertNotIn("sender@example.test", logs)
        self.assertNotIn("Recovery code 123456", logs)

    @override_settings(
        EMAIL_BACKEND="accounts.email_backends.ResendEmailBackend",
        EMAIL_DELIVERY_CONFIGURED=True,
        EMAIL_PROVIDER="resend",
        RESEND_API_KEY="test-resend-key",
        DEFAULT_FROM_EMAIL="onboarding@resend.dev",
    )
    def test_intern_registration_uses_configured_resend_backend_without_bypassing_verification(self):
        response = MagicMock()
        response.status = 200
        response_context = MagicMock()
        response_context.__enter__.return_value = response
        response_context.__exit__.return_value = False

        with patch("urllib.request.urlopen", return_value=response_context) as urlopen:
            registration = self._register_intern(username="resend-register", email="resend-register@example.test")

        self.assertRedirects(registration, reverse("accounts:verify_contact"))
        self.assertTrue(PendingRegistration.objects.filter(username="resend-register").exists())
        self.assertFalse(User.objects.filter(username="resend-register").exists())
        payload = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(payload["from"], "onboarding@resend.dev")
        self.assertEqual(payload["to"], ["resend-register@example.test"])

    @override_settings(RESEND_API_KEY="test-resend-key")
    def test_resend_http_backend_logs_rate_limit_and_malformed_error_responses_safely(self):
        message = EmailMessage("Password reset", "Recovery code 123456", "from@example.test", ["to@example.test"])
        for status, body, expected in (
            (429, b'{"name":"rate_limit_exceeded","message":"Too many requests"}', "provider rate limited the request"),
            (403, b"not-json", "provider returned an unreadable error response"),
        ):
            http_error = urllib.error.HTTPError(
                "https://api.resend.com/emails", status, "Rejected", {}, BytesIO(body),
            )
            with self.subTest(status=status):
                with self.assertLogs("accounts.email_backends", level="ERROR") as captured_logs:
                    with patch("urllib.request.urlopen", side_effect=http_error):
                        with self.assertRaises(EmailDeliveryError):
                            ResendEmailBackend().send_messages([message])
                logs = " ".join(captured_logs.output)
                self.assertIn(f"provider_status={status}", logs)
                self.assertIn(expected, logs)
                self.assertNotIn("Recovery code 123456", logs)

    @override_settings(RESEND_API_KEY="test-resend-key")
    def test_resend_http_backend_logs_network_timeout_without_sensitive_details(self):
        message = EmailMessage("Password reset", "Recovery code 123456", "from@example.test", ["to@example.test"])

        with self.assertLogs("accounts.email_backends", level="ERROR") as captured_logs:
            with patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")):
                with self.assertRaises(EmailDeliveryError) as raised:
                    ResendEmailBackend().send_messages([message])

        logs = " ".join(captured_logs.output)
        self.assertEqual(raised.exception.safe_detail, "provider request timed out")
        self.assertIn("provider_status=unavailable", logs)
        self.assertIn("safe_detail=provider request timed out", logs)
        self.assertNotIn("Recovery code 123456", logs)
        self.assertNotIn("timed out", str(raised.exception.__cause__))

    @override_settings(
        EMAIL_BACKEND="accounts.email_backends.GoogleAppsScriptEmailBackend",
        GOOGLE_APPS_SCRIPT_URL="https://script.google.com/macros/s/test-deployment-id/exec",
        GOOGLE_APPS_SCRIPT_SECRET="test-script-secret",
        DEFAULT_FROM_EMAIL="Fieldwork Internship Portal <fieldwork.internship.0@gmail.com>",
        EMAIL_TIMEOUT=10,
    )
    def test_google_apps_script_backend_posts_expected_payload_and_requires_ok_true(self):
        message = EmailMultiAlternatives(
            "Complete registration",
            "Your verification code is 123456",
            "Fieldwork Internship Portal <fieldwork.internship.0@gmail.com>",
            ["recipient@example.test"],
        )
        message.attach_alternative("<p>Your code is 123456</p>", "text/html")
        backend = GoogleAppsScriptEmailBackend()
        with self.assertLogs("accounts.email_backends", level="INFO") as captured_logs:
            with patch("urllib.request.urlopen", return_value=self._google_script_response()) as urlopen:
                self.assertEqual(backend.send_messages([message]), 1)

        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(request.full_url, self.GOOGLE_SCRIPT_URL)
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(payload, {
            "secret": self.GOOGLE_SCRIPT_SECRET,
            "to": "recipient@example.test",
            "subject": "Complete registration",
            "body": "Your verification code is 123456",
            "htmlBody": "<p>Your code is 123456</p>",
            "name": "Fieldwork Internship Portal",
        })
        logs = " ".join(captured_logs.output)
        self.assertNotIn(self.GOOGLE_SCRIPT_SECRET, logs)
        self.assertNotIn("recipient@example.test", logs)
        self.assertNotIn("123456", logs)

    @override_settings(
        EMAIL_BACKEND="accounts.email_backends.GoogleAppsScriptEmailBackend",
        GOOGLE_APPS_SCRIPT_URL="https://script.google.com/macros/s/test-deployment-id/exec",
        GOOGLE_APPS_SCRIPT_SECRET="test-script-secret",
        DEFAULT_FROM_EMAIL="Fieldwork Internship Portal <fieldwork.internship.0@gmail.com>",
    )
    def test_google_apps_script_registration_and_resend_use_same_verified_pending_flow(self):
        accepted_response = self._google_script_response()
        with patch("urllib.request.urlopen", return_value=accepted_response) as urlopen:
            registration = self._register_intern(username="gas-register", email="gas-register@example.test")
        self.assertRedirects(registration, reverse("accounts:verify_contact"))
        pending = PendingRegistration.objects.get(username="gas-register")
        self.assertFalse(User.objects.filter(username="gas-register").exists())
        self.assertEqual(json.loads(urlopen.call_args.args[0].data.decode("utf-8"))["to"], "gas-register@example.test")

        pending.last_sent_at = timezone.now() - timedelta(seconds=20)
        pending.save(update_fields=("last_sent_at",))
        with patch("urllib.request.urlopen", return_value=self._google_script_response()) as resend_urlopen:
            resent = self.client.post(reverse("accounts:verify_contact"), {
                "action": "resend", "email": pending.email,
            })
        self.assertRedirects(resent, reverse("accounts:verify_contact"))
        self.assertEqual(resend_urlopen.call_count, 1)
        pending.refresh_from_db()
        self.assertEqual(pending.resend_count, 1)
        self.assertFalse(User.objects.filter(username="gas-register").exists())
        resent_payload = json.loads(resend_urlopen.call_args.args[0].data.decode("utf-8"))
        resent_code = re.search(r"\b(\d{6})\b", resent_payload["body"]).group(1)
        verified = self.client.post(reverse("accounts:verify_contact"), {
            "action": "verify", "email": pending.email, "code": resent_code,
        })
        self.assertRedirects(verified, reverse("portal:dashboard"), fetch_redirect_response=False)
        user = User.objects.get(username="gas-register")
        self.assertTrue(user.is_active)
        self.assertIsNotNone(user.email_verified_at)

    @override_settings(
        EMAIL_BACKEND="accounts.email_backends.GoogleAppsScriptEmailBackend",
        EMAIL_DELIVERY_CONFIGURED=True,
        EMAIL_PROVIDER="google_apps_script",
        GOOGLE_APPS_SCRIPT_URL="https://script.google.com/macros/s/test-deployment-id/exec",
        GOOGLE_APPS_SCRIPT_SECRET="test-script-secret",
        DEFAULT_FROM_EMAIL="Fieldwork Internship Portal <fieldwork.internship.0@gmail.com>",
    )
    def test_google_apps_script_forgot_password_uses_existing_recovery_workflow(self):
        user = User.objects.create_user(
            username="gas-recovery", email="gas-recovery@example.test", password="Initial-Password-927!",
        )
        with patch("urllib.request.urlopen", return_value=self._google_script_response()) as urlopen:
            response = self.client.post(reverse("accounts:password_reset"), {"email": user.email}, follow=True)
        self.assertContains(response, "If an active account matches that email")
        self.assertEqual(urlopen.call_count, 1)
        payload = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(payload["to"], user.email)
        self.assertEqual(payload["name"], "Fieldwork Internship Portal")
        self.assertTrue(PasswordResetCode.objects.filter(user=user, used_at__isnull=True).exists())
        code = re.search(r"\b(\d{6})\b", payload["body"]).group(1)
        verified = self.client.post(reverse("accounts:password_reset_verify"), {
            "email": user.email, "code": code,
        })
        self.assertRedirects(verified, reverse("accounts:password_reset_confirm"))
        reset = self.client.post(reverse("accounts:password_reset_confirm"), {
            "new_password1": "Updated-Strong-Password-2026!",
            "new_password2": "Updated-Strong-Password-2026!",
        })
        self.assertRedirects(reset, reverse("accounts:password_reset_success"))
        user.refresh_from_db()
        self.assertTrue(user.check_password("Updated-Strong-Password-2026!"))
        self.assertTrue(self.client.login(username=user.username, password="Updated-Strong-Password-2026!"))

    @override_settings(
        GOOGLE_APPS_SCRIPT_URL="https://script.google.com/macros/s/test-deployment-id/exec",
        GOOGLE_APPS_SCRIPT_SECRET="test-script-secret",
        DEFAULT_FROM_EMAIL="fieldwork.internship.0@gmail.com",
    )
    def test_google_apps_script_backend_reports_missing_configuration_without_request(self):
        message = EmailMessage("Subject", "Body", "sender@example.test", ["recipient@example.test"])
        for overrides in (
            {"GOOGLE_APPS_SCRIPT_URL": ""},
            {"GOOGLE_APPS_SCRIPT_SECRET": ""},
        ):
            with self.subTest(overrides=overrides):
                with override_settings(**overrides):
                    with self.assertLogs("accounts.email_backends", level="ERROR") as captured_logs:
                        with patch("urllib.request.urlopen") as urlopen:
                            with self.assertRaises(EmailDeliveryError):
                                GoogleAppsScriptEmailBackend().send_messages([message])
                urlopen.assert_not_called()
                self.assertIn("configured=False", " ".join(captured_logs.output))

    @override_settings(
        GOOGLE_APPS_SCRIPT_URL="https://script.google.com/macros/s/test-deployment-id/exec",
        GOOGLE_APPS_SCRIPT_SECRET="test-script-secret",
        DEFAULT_FROM_EMAIL="fieldwork.internship.0@gmail.com",
    )
    def test_google_apps_script_backend_treats_rejections_malformed_json_and_quota_as_failures(self):
        message = EmailMessage("Subject", "Sensitive code 123456", "sender@example.test", ["recipient@example.test"])
        scenarios = (
            ("unauthorized", 401, b'{"name":"unauthorized","message":"invalid secret"}', "Google Apps Script authorization was rejected"),
            ("http error", 500, b'{"message":"internal error"}', "Google Apps Script returned an HTTP error"),
            ("malformed", 200, b"not-json", "invalid JSON response"),
            ("quota", 200, b'{"ok":false,"message":"Daily quota exceeded"}', "quota is exhausted"),
            ("not accepted", 200, b'{"ok":false}', "did not accept"),
        )
        for label, status, body, expected in scenarios:
            with self.subTest(label=label):
                if status >= 400:
                    response = urllib.error.HTTPError(
                        self.GOOGLE_SCRIPT_URL, status, "Rejected", {}, BytesIO(body),
                    )
                    patched = patch("urllib.request.urlopen", side_effect=response)
                else:
                    patched = patch("urllib.request.urlopen", return_value=self._google_script_response(body, status))
                with self.assertLogs("accounts.email_backends", level="ERROR") as captured_logs:
                    with patched:
                        with self.assertRaises(EmailDeliveryError):
                            GoogleAppsScriptEmailBackend().send_messages([message])
                logs = " ".join(captured_logs.output)
                self.assertIn(expected, logs)
                self.assertNotIn("test-script-secret", logs)
                self.assertNotIn("123456", logs)
                self.assertNotIn("recipient@example.test", logs)

    @override_settings(
        GOOGLE_APPS_SCRIPT_URL="https://script.google.com/macros/s/test-deployment-id/exec",
        GOOGLE_APPS_SCRIPT_SECRET="test-script-secret",
        DEFAULT_FROM_EMAIL="fieldwork.internship.0@gmail.com",
    )
    def test_google_apps_script_backend_handles_timeout_without_retry(self):
        message = EmailMessage("Subject", "Body", "sender@example.test", ["recipient@example.test"])
        with self.assertLogs("accounts.email_backends", level="ERROR") as captured_logs:
            with patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")) as urlopen:
                with self.assertRaises(EmailDeliveryError) as raised:
                    GoogleAppsScriptEmailBackend().send_messages([message])
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(raised.exception.safe_detail, "provider request timed out")
        self.assertIn("provider_status=unavailable", " ".join(captured_logs.output))

    @override_settings(
        EMAIL_BACKEND="accounts.email_backends.GoogleAppsScriptEmailBackend",
        EMAIL_PROVIDER="google_apps_script",
        GOOGLE_APPS_SCRIPT_URL="https://script.google.com/macros/s/test-deployment-id/exec",
        GOOGLE_APPS_SCRIPT_SECRET="test-script-secret",
        DEFAULT_FROM_EMAIL="Fieldwork Internship Portal <fieldwork.internship.0@gmail.com>",
    )
    def test_registration_delivery_failure_logs_stage_and_keeps_pending_registration(self):
        with self.assertLogs("accounts.email_backends", level="ERROR") as captured_logs:
            with patch(
                "urllib.request.urlopen",
                return_value=self._google_script_response(b'{"ok":false,"error":"daily quota exceeded"}'),
            ):
                response = self._register_intern(username="gas-failure", email="gas-failure@example.test")

        self.assertEqual(response.status_code, 302)
        pending = PendingRegistration.objects.get(username="gas-failure")
        self.assertIsNotNone(pending.code_hash)
        self.assertFalse(User.objects.filter(username="gas-failure").exists())
        logs = " ".join(captured_logs.output)
        self.assertIn("workflow_stage=registration_verification", logs)
        self.assertIn("provider_status=200", logs)
        self.assertIn("email quota is exhausted", logs)
        self.assertNotIn("test-script-secret", logs)
        self.assertNotIn("gas-failure@example.test", logs)

    @override_settings(
        EMAIL_BACKEND="accounts.email_backends.GoogleAppsScriptEmailBackend",
        EMAIL_DELIVERY_CONFIGURED=True,
        EMAIL_PROVIDER="google_apps_script",
        GOOGLE_APPS_SCRIPT_URL="https://script.google.com/macros/s/test-deployment-id/exec",
        GOOGLE_APPS_SCRIPT_SECRET="test-script-secret",
        DEFAULT_FROM_EMAIL="Fieldwork Internship Portal <fieldwork.internship.0@gmail.com>",
    )
    def test_forgot_password_delivery_failure_logs_stage_without_claiming_delivery(self):
        user = User.objects.create_user(
            username="gas-failure-reset", email="gas-failure-reset@example.test", password="Initial-Password-927!",
        )
        with self.assertLogs("accounts.email_backends", level="ERROR") as captured_logs:
            with patch(
                "urllib.request.urlopen",
                return_value=self._google_script_response(b'{"ok":false,"error":"invalid secret"}'),
            ):
                response = self.client.post(
                    reverse("accounts:password_reset"), {"email": user.email}, follow=True,
                )

        self.assertContains(response, "If an active account matches that email")
        code = PasswordResetCode.objects.get(user=user)
        self.assertIsNotNone(code.used_at)
        logs = " ".join(captured_logs.output)
        self.assertIn("workflow_stage=password_recovery", logs)
        self.assertIn("provider_status=200", logs)
        self.assertIn("rejected the configured secret", logs)
        self.assertNotIn("test-script-secret", logs)
        self.assertNotIn("gas-failure-reset@example.test", logs)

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

        self.assertRedirects(response, reverse("accounts:verify_contact"))
        pending = PendingRegistration.objects.get(username="dedicated-company")
        self.assertEqual(pending.role, User.Role.COMPANY)
        self.assertFalse(User.objects.filter(username="dedicated-company").exists())
        data = pending.get_registration_data()
        self.assertEqual(data["company_name"], "Dedicated Company")
        self.assertEqual(data["province"], "Metro Manila")
        self.assertEqual(data["city_municipality"], "City of Makati")
        self.assertEqual(data["barangay"], "San Isidro")
        self.assertEqual(data["province_code"], "130000000")
        self.assertEqual(data["city_municipality_code"], "137602000")
        self.assertEqual(data["barangay_code"], "137602024")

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
        self.assertContains(response, '<option value="1">1st Year</option>')
        self.assertContains(response, '<option value="2">2nd Year</option>')
        self.assertContains(response, '<option value="3">3rd Year</option>')
        self.assertContains(response, '<option value="4">4th Year</option>')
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
                "placement_type": "platform",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
            follow=True,
        )

        self.assertEqual(response.redirect_chain, [(reverse("accounts:verify_contact"), 302)])
        self.assertContains(response, "Intern details are saved temporarily")
        pending = PendingRegistration.objects.get(username="new-intern")
        self.assertEqual(pending.role, User.Role.INTERN)
        self.assertFalse(User.objects.filter(username="new-intern").exists())
        self.assertFalse(InternProfile.objects.filter(student_id="STU-REG-001").exists())
        data = pending.get_registration_data()
        self.assertNotIn("university", data)
        self.assertEqual(data["course"], "Computer Science")
        self.assertEqual(data["year_level"], 3)
        self.assertEqual(data["placement_type"], "platform")
        self.assertNotIn("password1", data)
        self.assertNotIn("Safe-example-Password-927!", pending.password_hash)
        self.assertContains(response, "Verify your account")
        self.client.post(reverse("accounts:verify_contact"), {
            "action": "verify",
            "email": pending.email,
            "code": self._last_verification_code(),
        })
        user = User.objects.get(username="new-intern")
        self.assertEqual(user.intern_profile.university, INSTITUTION_NAME)
        self.assertEqual(user.intern_profile.student_id, "STU-REG-001")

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
                "placement_type": "platform",
                "password1": "Safe-example-Password-927!",
                "password2": "Safe-example-Password-927!",
            },
        )

        self.assertRedirects(response, reverse("accounts:verify_contact"))
        pending = PendingRegistration.objects.get(username="valid-phone-intern")
        self.assertFalse(User.objects.filter(username="valid-phone-intern").exists())
        self.assertEqual(pending.get_registration_data()["phone"], "+639171234567")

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
        self.assertRedirects(response, reverse("accounts:verify_contact"))
        pending = PendingRegistration.objects.get(username="new-company")
        self.assertFalse(User.objects.filter(username="new-company").exists())
        self.assertFalse(CompanyProfile.objects.filter(official_email="north@example.test").exists())
        self.client.post(reverse("accounts:verify_contact"), {
            "action": "verify",
            "email": "north@example.test",
            "code": self._last_verification_code(),
        })
        user = User.objects.get(username="new-company")
        self.assertFalse(PendingRegistration.objects.filter(pk=pending.pk).exists())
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

    def test_intern_cannot_open_coordinator_routes(self):
        user = User.objects.create_user(username="intern", password="Safe-example-Password-927!")
        self.client.force_login(user)
        response = self.client.get(reverse("portal:coordinator_dashboard"))
        self.assertEqual(response.status_code, 403)

    def test_login_page_links_to_forgot_password(self):
        response = self.client.get(reverse("accounts:login"))
        self.assertContains(response, reverse("accounts:password_reset"))
        self.assertNotContains(response, reverse("accounts:verify_contact"))
        self.assertNotContains(response, "unfinished registration")
        self.assertContains(response, "Forgot your password?")

    def test_forgot_password_email_code_verification_and_reset_flow(self):
        user = User.objects.create_user(
            username="reset-intern",
            email="reset.intern@example.test",
            password="Initial-Password-927!",
        )
        request_url = reverse("accounts:password_reset")
        verify_url = reverse("accounts:password_reset_verify")
        confirm_url = reverse("accounts:password_reset_confirm")

        requested = self.client.post(request_url, {"email": "  RESET.INTERN@example.test  "})
        self.assertRedirects(requested, verify_url)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["reset.intern@example.test"])
        match = re.search(r"\b(\d{6})\b", mail.outbox[0].body)
        self.assertIsNotNone(match)
        code = match.group(1)

        record = PasswordResetCode.objects.get(user=user)
        self.assertNotIn(code, record.code_hash)
        self.assertTrue(record.verify_code(code))

        verified = self.client.post(verify_url, {
            "email": "reset.intern@example.test",
            "code": code,
        })
        self.assertRedirects(verified, confirm_url)

        weak = self.client.post(confirm_url, {
            "new_password1": "12345678",
            "new_password2": "12345678",
        })
        self.assertEqual(weak.status_code, 200)
        self.assertTrue(weak.context["form"].errors)

        reset = self.client.post(confirm_url, {
            "new_password1": "Updated-Strong-Password-2026!",
            "new_password2": "Updated-Strong-Password-2026!",
        })
        self.assertRedirects(reset, reverse("accounts:password_reset_success"))
        success = self.client.get(reverse("accounts:password_reset_success"))
        self.assertContains(success, "Your password has been reset successfully.")
        self.assertContains(success, "Back to sign in")

        user.refresh_from_db()
        self.assertFalse(user.check_password("Initial-Password-927!"))
        self.assertTrue(user.check_password("Updated-Strong-Password-2026!"))
        self.assertTrue(self.client.login(username=user.username, password="Updated-Strong-Password-2026!"))
        self.client.logout()
        self.assertFalse(self.client.login(username=user.username, password="Initial-Password-927!"))
        record.refresh_from_db()
        self.assertIsNotNone(record.used_at)

        reused_confirm = self.client.get(confirm_url)
        self.assertRedirects(reused_confirm, request_url)
        reused_verify = self.client.post(verify_url, {
            "email": "reset.intern@example.test",
            "code": code,
        })
        self.assertEqual(reused_verify.status_code, 200)
        self.assertContains(reused_verify, "invalid or has expired")

    def test_forgot_password_unknown_email_does_not_leak_account_status(self):
        response = self.client.post(
            reverse("accounts:password_reset"),
            {"email": "nonexistent@example.test"},
            follow=True,
        )
        self.assertRedirects(response, reverse("accounts:password_reset_verify"))
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(response, "If an active account matches that email")

    def test_forgot_password_code_expires_and_locks_after_five_failed_attempts(self):
        user = User.objects.create_user(
            username="lockout-intern",
            email="lockout@example.test",
            password="Initial-Password-927!",
        )
        self.client.post(reverse("accounts:password_reset"), {"email": "lockout@example.test"})
        code = re.search(r"\b(\d{6})\b", mail.outbox[0].body).group(1)
        wrong_code = "000000" if code != "000000" else "111111"

        verify_url = reverse("accounts:password_reset_verify")
        for _ in range(PasswordResetCode.MAX_FAILED_ATTEMPTS):
            attempt = self.client.post(verify_url, {
                "email": "lockout@example.test",
                "code": wrong_code,
            })
            self.assertEqual(attempt.status_code, 200)

        record = PasswordResetCode.objects.get(user=user)
        self.assertIsNotNone(record.used_at)
        self.assertEqual(record.failed_attempts, PasswordResetCode.MAX_FAILED_ATTEMPTS)

        blocked = self.client.post(verify_url, {
            "email": "lockout@example.test",
            "code": code,
        })
        self.assertEqual(blocked.status_code, 200)
        self.assertContains(blocked, "invalid or has expired")

        PasswordResetCode.objects.filter(user=user).update(
            used_at=None,
            failed_attempts=0,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        expired = self.client.post(verify_url, {
            "email": "lockout@example.test",
            "code": code,
        })
        self.assertEqual(expired.status_code, 200)
        self.assertContains(expired, "invalid or has expired")

    def test_forgot_password_resend_respects_cooldown_and_invalidates_previous_code(self):
        user = User.objects.create_user(
            username="resend-intern",
            email="resend@example.test",
            password="Initial-Password-927!",
        )
        self.client.post(reverse("accounts:password_reset"), {"email": "resend@example.test"})
        first_code = re.search(r"\b(\d{6})\b", mail.outbox[0].body).group(1)

        verify_url = reverse("accounts:password_reset_verify")
        too_soon = self.client.post(
            verify_url,
            {"action": "resend", "email": "resend@example.test"},
            follow=True,
        )
        self.assertContains(too_soon, "If an active account matches that email")
        self.assertEqual(len(mail.outbox), 1)

        PasswordResetCode.objects.filter(user=user).update(
            created_at=timezone.now() - timedelta(seconds=PasswordResetCode.RESEND_COOLDOWN_SECONDS + 5),
        )
        resent = self.client.post(
            verify_url,
            {"action": "resend", "email": "resend@example.test"},
            follow=True,
        )
        self.assertContains(resent, "If an active account matches that email")
        self.assertNotContains(resent, "a new 6-digit verification code has been sent")
        self.assertEqual(len(mail.outbox), 2)
        second_code = re.search(r"\b(\d{6})\b", mail.outbox[1].body).group(1)

        old_rejected = self.client.post(verify_url, {
            "email": "resend@example.test",
            "code": first_code,
        })
        if first_code != second_code:
            self.assertEqual(old_rejected.status_code, 200)
            self.assertContains(old_rejected, "Incorrect verification code")
        new_accepted = self.client.post(verify_url, {
            "email": "resend@example.test",
            "code": second_code,
        })
        self.assertRedirects(new_accepted, reverse("accounts:password_reset_confirm"))

    def test_forgot_password_confirm_requires_verified_session_and_handles_smtp_error(self):
        User.objects.create_user(
            username="smtp-intern",
            email="smtp@example.test",
            password="Initial-Password-927!",
        )
        direct_confirm = self.client.get(reverse("accounts:password_reset_confirm"))
        self.assertRedirects(direct_confirm, reverse("accounts:password_reset"))

        with patch("accounts.views.send_mail", side_effect=SMTPException("SMTP unavailable")):
            failed_send = self.client.post(
                reverse("accounts:password_reset"),
                {"email": "smtp@example.test"},
                follow=True,
            )
        self.assertEqual(failed_send.status_code, 200)
        self.assertContains(failed_send, "If an active account matches that email")
        self.assertNotContains(failed_send, "We could not send the verification email")
        self.assertFalse(
            PasswordResetCode.objects.filter(email="smtp@example.test", used_at__isnull=True).exists()
        )

    def test_password_recovery_resend_failure_logs_stage_and_safe_provider_status(self):
        user = User.objects.create_user(
            username="resend-diagnostic-user",
            email="diagnostic@example.test",
            password="Initial-Password-927!",
        )
        http_error = urllib.error.HTTPError(
            "https://api.resend.com/emails",
            403,
            "Forbidden",
            {},
            BytesIO(b'{"name":"restricted_api_key","message":"Rejected recipient diagnostic@example.test, code 654321"}'),
        )

        with override_settings(
            EMAIL_BACKEND="accounts.email_backends.ResendEmailBackend",
            EMAIL_DELIVERY_CONFIGURED=True,
            EMAIL_PROVIDER="resend",
            RESEND_API_KEY="test-resend-key",
            DEFAULT_FROM_EMAIL="onboarding@resend.dev",
        ):
            with self.assertLogs("accounts.email_backends", level="ERROR") as backend_logs:
                with self.assertLogs("accounts.views", level="ERROR") as view_logs:
                    with patch("urllib.request.urlopen", side_effect=http_error):
                        response = self.client.post(
                            reverse("accounts:password_reset"),
                            {"email": user.email},
                            follow=True,
                        )

        self.assertContains(response, "If an active account matches that email")
        self.assertFalse(
            PasswordResetCode.objects.filter(user=user, used_at__isnull=True).exists()
        )
        combined_logs = " ".join(backend_logs.output + view_logs.output)
        self.assertIn("workflow_stage=password_recovery", combined_logs)
        self.assertIn("provider_status=403", combined_logs)
        self.assertIn("restricted_api_key", combined_logs)
        self.assertIn("recipient rejected", combined_logs)
        self.assertNotIn("diagnostic@example.test", combined_logs)
        self.assertNotIn("654321", combined_logs)
        self.assertNotIn("test-resend-key", combined_logs)

    def test_forgot_password_unconfigured_delivery_does_not_issue_code_or_claim_delivery(self):
        user = User.objects.create_user(
            username="unconfigured-reset",
            email="unconfigured-reset@example.test",
            password="Initial-Password-927!",
        )
        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            EMAIL_DELIVERY_CONFIGURED=False,
        ):
            self.assertIsInstance(mail.get_connection(), LocmemEmailBackend)
            with patch("accounts.views.send_mail") as send_mail_mock:
                response = self.client.post(
                    reverse("accounts:password_reset"),
                    {"email": user.email},
                    follow=True,
                )

        self.assertRedirects(response, reverse("accounts:password_reset_verify"))
        self.assertContains(response, "If an active account matches that email")
        self.assertNotContains(response, "verification code has been sent")
        self.assertFalse(PasswordResetCode.objects.filter(user=user).exists())
        self.assertEqual(len(mail.outbox), 0)
        send_mail_mock.assert_not_called()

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
        self.assertRedirects(valid, reverse("accounts:verify_contact"))
        pending = PendingRegistration.objects.get(username="bulacan-company")
        self.assertFalse(User.objects.filter(username="bulacan-company").exists())
        self.assertFalse(CompanyProfile.objects.filter(company_name="Bulacan Tech Corp").exists())
        data = pending.get_registration_data()
        self.assertEqual(data["province"], "Bulacan")
        self.assertEqual(data["city_municipality"], "Angat")
        self.assertEqual(data["barangay"], "Banaban")
        self.assertEqual(data["province_code"], "031400000")
        self.assertEqual(data["city_municipality_code"], "031401000")
        self.assertEqual(data["barangay_code"], "031401001")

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
