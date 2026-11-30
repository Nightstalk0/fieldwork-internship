import contextvars
from email.utils import parseaddr
import json
import logging
import re
import secrets
import socket
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import urlparse

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend


LOGGER = logging.getLogger(__name__)
_EMAIL_DELIVERY_CONTEXT = contextvars.ContextVar("email_delivery_context", default=None)


class EmailDeliveryError(OSError):
    """Email failure carrying only a safe diagnostic summary."""

    def __init__(self, safe_detail, *, status_code=None):
        super().__init__(safe_detail)
        self.safe_detail = safe_detail
        self.status_code = status_code


@contextmanager
def email_delivery_context(*, workflow_stage, attempt_id, request_time):
    """Attach non-sensitive workflow metadata to provider diagnostics."""
    token = _EMAIL_DELIVERY_CONTEXT.set({
        "workflow_stage": workflow_stage,
        "attempt_id": attempt_id,
        "request_time": request_time,
    })
    try:
        yield
    finally:
        _EMAIL_DELIVERY_CONTEXT.reset(token)


def _provider_error_detail(http_error):
    try:
        raw_body = http_error.read(8192).decode("utf-8", errors="replace")
        payload = json.loads(raw_body)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return "provider returned an unreadable error response"

    if not isinstance(payload, dict):
        return "provider returned an invalid error response"

    error_name = payload.get("name") or payload.get("type") or payload.get("code") or ""
    message = payload.get("message") or payload.get("error") or ""
    if not isinstance(error_name, str):
        error_name = ""
    if not isinstance(message, str):
        message = ""

    safe_name = error_name if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", error_name) else ""
    if re.search(r"\bre_[A-Za-z0-9_-]+\b", safe_name):
        safe_name = "provider_error"

    # Provider messages are useful when diagnosing rejected senders and domains,
    # but never emit raw response bodies: providers may echo request data.
    safe_message = message
    safe_message = re.sub(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "[email]", safe_message, flags=re.IGNORECASE)
    safe_message = re.sub(r"\bre_[A-Za-z0-9_-]+\b", "[redacted]", safe_message)
    safe_message = re.sub(r"\b\d{6}\b", "[redacted]", safe_message)
    safe_message = re.sub(
        r"(?i)\b(api[_ -]?key|password|secret|token|authorization)\b\s*[:=]\s*[^\s,;]+",
        r"\1=[redacted]",
        safe_message,
    )
    safe_message = re.sub(r"https?://\S+", "[url]", safe_message)
    safe_message = re.sub(r"\s+", " ", safe_message).strip()[:240]
    normalized_message = safe_message.casefold()
    if any(term in normalized_message for term in ("api key", "credential", "unauthorized", "authentication")):
        safe_category = "provider credentials rejected"
    elif any(term in normalized_message for term in ("domain", "sender", "from address")):
        safe_category = "sender configuration rejected"
    elif "recipient" in normalized_message:
        safe_category = "recipient rejected"
    elif any(term in normalized_message for term in ("rate limit", "too many requests")):
        safe_category = "provider rate limited the request"
    elif any(term in normalized_message for term in ("quota", "limit exceeded")):
        safe_category = "provider quota exceeded"
    elif any(term in normalized_message for term in ("invalid", "validation")):
        safe_category = "provider validation failed"
    else:
        safe_category = "provider rejected the request"

    details = ": ".join(part for part in (safe_name, safe_category, safe_message) if part)
    return details or "provider rejected the request"


def _network_error_detail(error):
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "provider request timed out"
    return "provider network connection failed"


class BaseHttpEmailBackend(BaseEmailBackend):
    """Send Django EmailMessage objects over HTTPS using stdlib urllib."""

    endpoint = ""
    provider_name = "http_email"

    def _build_request(self, message):
        raise NotImplementedError

    def _validate_response(self, response):
        if not 200 <= response.status < 300:
            raise EmailDeliveryError(
                "provider returned a non-success response",
                status_code=response.status,
            )

    def _http_error_detail(self, error):
        return _provider_error_detail(error)

    @property
    def is_configured(self):
        return True

    def _log_result(self, *, result, context, status_code=None, detail=None, duration_ms=None):
        fields = (
            "provider=%s workflow_stage=%s configured=%s configured_sender=%s request_time=%s "
            "attempt_id=%s provider_status=%s duration_ms=%s"
        )
        sender = context.get("configured_sender", "")
        values = (
            self.provider_name,
            context["workflow_stage"],
            self.is_configured,
            sender or "unavailable",
            context["request_time"],
            context["attempt_id"],
            status_code if status_code is not None else "unavailable",
            duration_ms if duration_ms is not None else "unavailable",
        )
        if detail:
            fields += " safe_detail=%s"
            values += (detail,)
        log_method = LOGGER.error if result == "failed" else LOGGER.info
        log_method("email_delivery_result result=%s " + fields, result, *values)

    def send_messages(self, email_messages):
        if not email_messages:
            return 0

        sent_count = 0
        timeout = getattr(settings, "EMAIL_TIMEOUT", 10)
        for message in email_messages:
            if not message.to:
                continue

            active_context = _EMAIL_DELIVERY_CONTEXT.get() or {}
            context = {
                "workflow_stage": active_context.get("workflow_stage", "unspecified"),
                "attempt_id": active_context.get("attempt_id") or secrets.token_hex(8),
                "request_time": active_context.get("request_time") or datetime.now(timezone.utc).isoformat(),
                "configured_sender": parseaddr(message.from_email or settings.DEFAULT_FROM_EMAIL)[1],
            }
            started_at = time.monotonic()
            status_code = None
            try:
                if not self.is_configured:
                    raise EmailDeliveryError("provider credentials are not configured")

                request = self._build_request(message)
                # urllib follows the 302 response Apps Script ContentService uses
                # and returns the final JSON body from script.googleusercontent.com.
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    status_code = response.status
                    self._validate_response(response)
            except urllib.error.HTTPError as exc:
                status_code = exc.code
                error = EmailDeliveryError(
                    self._http_error_detail(exc),
                    status_code=status_code,
                )
            except urllib.error.URLError as exc:
                error = EmailDeliveryError(_network_error_detail(exc))
            except (TimeoutError, socket.timeout) as exc:
                error = EmailDeliveryError(_network_error_detail(exc))
            except EmailDeliveryError as exc:
                error = EmailDeliveryError(
                    exc.safe_detail,
                    status_code=exc.status_code if exc.status_code is not None else status_code,
                )
            except OSError:
                # Avoid logging exception text from lower-level libraries, which can
                # include request data or other environment-specific details.
                error = EmailDeliveryError("local request or network error")
            else:
                sent_count += 1
                self._log_result(
                    result="accepted",
                    context=context,
                    status_code=status_code,
                    duration_ms=round((time.monotonic() - started_at) * 1000),
                )
                continue

            self._log_result(
                result="failed",
                context=context,
                status_code=error.status_code,
                detail=error.safe_detail,
                duration_ms=round((time.monotonic() - started_at) * 1000),
            )
            if not self.fail_silently:
                raise error from None

        return sent_count


class ResendEmailBackend(BaseHttpEmailBackend):
    """Send email via the Resend HTTPS API (works when SMTP ports are blocked)."""

    endpoint = "https://api.resend.com/emails"
    provider_name = "resend"

    @property
    def is_configured(self):
        return bool(getattr(settings, "RESEND_API_KEY", "").strip())

    def _build_request(self, message):
        api_key = getattr(settings, "RESEND_API_KEY", "").strip()
        if not api_key:
            raise EmailDeliveryError("RESEND_API_KEY is not configured")
        payload = {
            "from": message.from_email or settings.DEFAULT_FROM_EMAIL,
            "to": list(message.to),
            "subject": message.subject,
            "text": message.body,
        }
        for alternative in getattr(message, "alternatives", []):
            content = alternative[0]
            mimetype = alternative[1]
            if mimetype == "text/html":
                payload["html"] = content
                break
        if message.cc:
            payload["cc"] = list(message.cc)
        if message.bcc:
            payload["bcc"] = list(message.bcc)
        if message.reply_to:
            payload["reply_to"] = list(message.reply_to)
        data = json.dumps(payload).encode("utf-8")
        return urllib.request.Request(
            self.endpoint,
            data=data,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "FieldworkPortal/1.0",
            },
            method="POST",
        )


class GoogleAppsScriptEmailBackend(BaseHttpEmailBackend):
    """Submit Django emails to the private Google Apps Script mail endpoint."""

    provider_name = "google_apps_script"

    @property
    def is_configured(self):
        return bool(
            getattr(settings, "GOOGLE_APPS_SCRIPT_URL", "").strip()
            and getattr(settings, "GOOGLE_APPS_SCRIPT_SECRET", "").strip()
        )

    def _build_request(self, message):
        endpoint = getattr(settings, "GOOGLE_APPS_SCRIPT_URL", "").strip()
        shared_secret = getattr(settings, "GOOGLE_APPS_SCRIPT_SECRET", "").strip()
        parsed_endpoint = urlparse(endpoint)
        if not shared_secret:
            raise EmailDeliveryError("Google Apps Script secret is not configured")
        if (
            parsed_endpoint.scheme != "https"
            or parsed_endpoint.hostname != "script.google.com"
            or not parsed_endpoint.path.startswith("/macros/s/")
            or not parsed_endpoint.path.endswith("/exec")
        ):
            raise EmailDeliveryError("Google Apps Script URL is not a valid HTTPS web app endpoint")

        html_body = ""
        for alternative in getattr(message, "alternatives", []):
            content, mimetype = alternative[0], alternative[1]
            if mimetype == "text/html":
                html_body = content
                break
        payload = {
            "secret": shared_secret,
            "to": ", ".join(message.to),
            "subject": message.subject,
            "body": message.body,
            "htmlBody": html_body,
            "name": "Fieldwork Internship Portal",
        }
        return urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "FieldworkPortal/1.0",
            },
            method="POST",
        )

    def _http_error_detail(self, error):
        # Avoid logging arbitrary Apps Script response text, which could include
        # echoed request data. Status-only details still identify common failures.
        if error.code in (401, 403):
            return "Google Apps Script authorization was rejected"
        if error.code == 429:
            return "Google Apps Script email quota or rate limit was reached"
        return "Google Apps Script returned an HTTP error"

    def _validate_response(self, response):
        if not 200 <= response.status < 300:
            raise EmailDeliveryError(
                "Google Apps Script returned a non-success response",
                status_code=response.status,
            )
        try:
            payload = json.loads(response.read(16384).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise EmailDeliveryError("Google Apps Script returned an invalid JSON response") from None
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            error_detail = (
                payload.get("error") or payload.get("message", "")
                if isinstance(payload, dict)
                else ""
            )
            normalized_error = str(error_detail).casefold()
            if any(term in normalized_error for term in ("quota", "daily limit", "limit exceeded")):
                detail = "Google Apps Script email quota is exhausted"
            elif any(term in normalized_error for term in ("unauthorized", "invalid secret", "authentication")):
                detail = "Google Apps Script rejected the configured secret"
            else:
                detail = "Google Apps Script did not accept the email request"
            raise EmailDeliveryError(detail)


class BrevoEmailBackend(BaseHttpEmailBackend):
    """Send email via the Brevo HTTPS API (works when SMTP ports are blocked)."""

    endpoint = "https://api.brevo.com/v3/smtp/email"
    provider_name = "brevo"

    @property
    def is_configured(self):
        return bool(getattr(settings, "BREVO_API_KEY", "").strip())

    def _build_request(self, message):
        api_key = getattr(settings, "BREVO_API_KEY", "").strip()
        if not api_key:
            raise EmailDeliveryError("BREVO_API_KEY is not configured")
        sender_email = (message.from_email or settings.DEFAULT_FROM_EMAIL).strip()
        payload = {
            "sender": {"email": sender_email},
            "to": [{"email": address} for address in message.to],
            "subject": message.subject,
            "textContent": message.body,
        }
        if message.cc:
            payload["cc"] = [{"email": address} for address in message.cc]
        if message.bcc:
            payload["bcc"] = [{"email": address} for address in message.bcc]
        if message.reply_to:
            payload["replyTo"] = {"email": message.reply_to[0]}
        data = json.dumps(payload).encode("utf-8")
        return urllib.request.Request(
            self.endpoint,
            data=data,
            headers={
                "api-key": api_key,
                "accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "FieldworkPortal/1.0",
            },
            method="POST",
        )
