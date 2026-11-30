from datetime import timedelta
import base64
import hashlib
import hmac
import json
import secrets

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from cryptography.fernet import Fernet, InvalidToken

from .validators import validate_person_name, validate_philippine_phone_number


class User(AbstractUser):
    class Role(models.TextChoices):
        INTERN = "intern", "Intern"
        COMPANY = "company", "Company"
        COORDINATOR = "coordinator", "Admin"

    role = models.CharField(max_length=20, choices=Role.choices, default=Role.INTERN, db_index=True)
    first_name = models.CharField(
        _("first name"),
        max_length=150,
        blank=True,
        validators=[validate_person_name],
    )
    last_name = models.CharField(
        _("last name"),
        max_length=150,
        blank=True,
        validators=[validate_person_name],
    )
    phone = models.CharField(
        max_length=32,
        blank=True,
        validators=[validate_philippine_phone_number],
    )
    email_verified_at = models.DateTimeField(null=True, blank=True, editable=False)

    @property
    def is_admin(self):
        return self.is_staff or self.is_superuser or self.role == self.Role.COORDINATOR

    def __str__(self):
        return self.get_full_name() or self.username


class ContactVerificationCode(models.Model):
    """Single-use, hashed email code required to activate a self-registered account."""

    CODE_TTL_MINUTES = 10
    INITIAL_RESEND_COOLDOWN_SECONDS = 15
    LONG_RESEND_COOLDOWN_SECONDS = 5 * 60
    LONG_COOLDOWN_AFTER_RESENDS = 3
    RESEND_WINDOW_SECONDS = 60 * 60
    MAX_FAILED_ATTEMPTS = 5

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="contact_verification",
    )
    email = models.EmailField(db_index=True)
    salt = models.CharField(max_length=32)
    code_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    last_sent_at = models.DateTimeField(db_index=True)
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    failed_attempts = models.PositiveSmallIntegerField(default=0)
    resend_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ("-created_at",)

    @staticmethod
    def hash_code(salt, raw_code):
        payload = f"contact-verification:{salt}:{raw_code}".encode("utf-8")
        return hmac.new(
            settings.SECRET_KEY.encode("utf-8"),
            payload,
            hashlib.sha256,
        ).hexdigest()

    def verify_code(self, raw_code):
        return hmac.compare_digest(self.code_hash, self.hash_code(self.salt, raw_code))

    @property
    def is_active(self):
        return (
            self.consumed_at is None
            and self.failed_attempts < self.MAX_FAILED_ATTEMPTS
            and timezone.now() < self.expires_at
        )


class PendingRegistration(models.Model):
    """Encrypted registration details held until email ownership is verified."""

    PENDING_TTL_HOURS = 24
    CODE_TTL_MINUTES = ContactVerificationCode.CODE_TTL_MINUTES
    INITIAL_RESEND_COOLDOWN_SECONDS = ContactVerificationCode.INITIAL_RESEND_COOLDOWN_SECONDS
    LONG_RESEND_COOLDOWN_SECONDS = ContactVerificationCode.LONG_RESEND_COOLDOWN_SECONDS
    LONG_COOLDOWN_AFTER_RESENDS = ContactVerificationCode.LONG_COOLDOWN_AFTER_RESENDS
    RESEND_WINDOW_SECONDS = ContactVerificationCode.RESEND_WINDOW_SECONDS
    MAX_FAILED_ATTEMPTS = ContactVerificationCode.MAX_FAILED_ATTEMPTS

    username = models.CharField(max_length=150, unique=True)
    email = models.EmailField(unique=True)
    role = models.CharField(max_length=20, choices=User.Role.choices)
    password_hash = models.CharField(max_length=128)
    encrypted_registration_data = models.BinaryField()
    student_id = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    salt = models.CharField(max_length=32, blank=True)
    code_hash = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_sent_at = models.DateTimeField(null=True, blank=True, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    failed_attempts = models.PositiveSmallIntegerField(default=0)
    resend_count = models.PositiveSmallIntegerField(default=0)

    @staticmethod
    def hash_code(salt, raw_code):
        payload = f"pending-registration:{salt}:{raw_code}".encode("utf-8")
        return hmac.new(settings.SECRET_KEY.encode("utf-8"), payload, hashlib.sha256).hexdigest()

    @staticmethod
    def _cipher():
        key_material = hashlib.sha256(
            f"fieldwork-pending-registration:{settings.SECRET_KEY}".encode("utf-8"),
        ).digest()
        return Fernet(base64.urlsafe_b64encode(key_material))

    def set_registration_data(self, data):
        serialized = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.encrypted_registration_data = self._cipher().encrypt(serialized)

    def get_registration_data(self):
        try:
            serialized = self._cipher().decrypt(bytes(self.encrypted_registration_data))
            return json.loads(serialized.decode("utf-8"))
        except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Pending registration data could not be decrypted.") from exc

    def verify_code(self, raw_code):
        return hmac.compare_digest(self.code_hash, self.hash_code(self.salt, raw_code))

    @property
    def is_active(self):
        return (
            bool(self.code_hash)
            and self.consumed_at is None
            and self.failed_attempts < self.MAX_FAILED_ATTEMPTS
            and self.expires_at is not None
            and timezone.now() < self.expires_at
        )

    @property
    def registration_is_expired(self):
        return timezone.now() >= self.created_at + timedelta(hours=self.PENDING_TTL_HOURS)


class PasswordResetCode(models.Model):
    """One-time 6-digit email verification code for password resets."""

    CODE_TTL_MINUTES = 10
    RESEND_COOLDOWN_SECONDS = 60
    MAX_FAILED_ATTEMPTS = 5

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="password_reset_codes",
    )
    email = models.EmailField(db_index=True)
    salt = models.CharField(max_length=32)
    code_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField(db_index=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    used_at = models.DateTimeField(null=True, blank=True)
    failed_attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ("-created_at", "-pk")

    @staticmethod
    def hash_code(salt, raw_code):
        payload = f"{salt}:{raw_code}".encode("utf-8")
        return hmac.new(
            settings.SECRET_KEY.encode("utf-8"),
            payload,
            hashlib.sha256,
        ).hexdigest()

    def verify_code(self, raw_code):
        return hmac.compare_digest(self.code_hash, self.hash_code(self.salt, raw_code))

    @property
    def is_expired(self):
        return timezone.now() >= self.expires_at

    @property
    def is_active_for_verification(self):
        return (
            self.used_at is None
            and self.failed_attempts < self.MAX_FAILED_ATTEMPTS
            and not self.is_expired
        )

    @property
    def is_active_for_reset(self):
        return (
            self.used_at is None
            and self.verified_at is not None
            and self.failed_attempts < self.MAX_FAILED_ATTEMPTS
            and not self.is_expired
        )

    @classmethod
    def issue_for_user(cls, user):
        now = timezone.now()
        cls.objects.filter(user=user, used_at__isnull=True).update(used_at=now)
        raw_code = f"{secrets.randbelow(1_000_000):06d}"
        salt = secrets.token_hex(16)
        instance = cls.objects.create(
            user=user,
            email=(user.email or "").strip().lower(),
            salt=salt,
            code_hash=cls.hash_code(salt, raw_code),
            expires_at=now + timedelta(minutes=cls.CODE_TTL_MINUTES),
        )
        return instance, raw_code
