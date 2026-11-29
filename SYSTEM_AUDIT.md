# Fieldwork system audit

Audit date: 2026-11-29

## Architecture found

- The application is Django 5.2, rendered with Django templates and JavaScript, and deployed as a Render Python web service (`Procfile`, `render.yaml`, `build.sh`, `start.sh`).
- Production database access is configured through Django and `DATABASE_URL` (PostgreSQL driver is installed). Local development falls back to SQLite. No Supabase client, SQL policy set, bucket configuration, RPC, or Edge Function exists in this repository; Supabase RLS changes therefore do not apply.
- Authentication uses Django sessions and a custom `accounts.User` with the persisted roles `intern`, `company`, and legacy `coordinator`. The `coordinator` role is presented as Admin; staff and superusers are also treated as Admin by server-side guards.
- Core records and relationships are Django models with additive migrations. Face embeddings and attendance images are encrypted in the database. General uploads use local filesystem storage unless `USE_S3=true` is configured.
- Static files use WhiteNoise in production. Render starts one Gunicorn worker and applies migrations at startup. The deployment manifest enables CAPTCHA; secrets and the production database URL must still be configured in Render.

## Feature inventory

| Role | Existing capabilities |
| --- | --- |
| Intern | Profile, company opportunities and applications (platform placements), external placement details, worksite submission, face enrollment, Time In/Out, DTR, daily reports, and OJT-hour progress. |
| Company | Company profile and verification, opportunity posting, applicant screening and application history, accepted-intern attendance/DTR, journal history, scorecards, and read-only approved worksite information. |
| Admin | User directory and account-level resets, company verification, opportunities/applications, worksite review and management, face enrollment review, DTR approval and exports, daily journal review/history, scorecards, risk analytics, audit log, and approval-center summaries. |

Legacy OJT-document URLs redirect to current workflows; their historical database records remain. A separate notification model/service and a structured school placement-verification workflow are not present. Django messages and email flows cover some notifications, but not a persistent notification center.

## Findings and changes in this audit

- The Admin DTR queue displayed 12 columns and nested all capture, face, GPS, location, and approval details into a single wide table. It had no search or date/status filters and truncated results at 100 rows. The queue now presents a compact seven-column summary, places secondary diagnostics and review actions in expandable details, supports intern/name/student-ID search, status and date filters, and paginates results by 25.
- The Admin dashboard omitted company, active-placement, pending-application, face-review, worksite-review, and OJT completion totals. It now shows database-derived counts and recent audit activity.
- The README described an attendance accuracy blocker and a manual GPS-exception path that no longer match the backend. Attendance documentation now states the fixed 100-meter, accuracy-independent rule and retry behavior.
- Render previously did not set `CAPTCHA_ENABLED`; CAPTCHA defaulted off despite the production-hardening documentation. The Render manifest now enables the installed CAPTCHA component.
- Existing navigation has separate review and history destinations for some features (for example, pending application screening vs all applications, DTR approvals vs attendance history, journal review vs journal history). These serve distinct actions and were retained. The Approval Center links to existing review pages; it does not create parallel approval handlers.

## Security and operational observations

- Role decorators, object-scoped company querysets, Intern-owned worksite lookup, transaction locks, unique attendance-per-day constraints, and server-side attendance checks are present. Existing account roles and records were not migrated or deleted.
- Attendance coordinates are not proof of physical presence and the face flow has no liveness detection. Browser geolocation can be spoofed; face thresholds and capture quality need local validation before high-consequence use.
- `AXES_ENABLED` is false, so failed-login lockout is disabled. CAPTCHA protects account forms in the Render configuration but does not replace monitoring and rate limiting.
- Local filesystem media storage is not durable on ephemeral web-service disks. Configure a persistent storage service before relying on uploaded resumes/documents in production; no bucket credentials were available or changed in this audit.
- Production starts with `DEBUG=false`, secure session/CSRF cookies, SSL redirect, and HSTS. Render supplies a generated `SECRET_KEY`; production still requires `DATABASE_URL`, the face-encryption key, and an email provider credential for configured email delivery.
- Worksite address lookup uses public OpenStreetMap/Nominatim services and requires network access. Browser camera and location features require suitable device permissions and secure context.

## Verification limits

`python manage.py check`, `python manage.py makemigrations --check --dry-run`, and `git diff --check` pass. The full documented Django suite ran 174 tests and initially reported two stale UI-text assertions; the corresponding external-placement label and intern geofence label were corrected, and all three directly affected DTR/worksite tests pass. The full suite was not rerun after those copy-only fixes. This environment has no connected Supabase or Render account, so production database policies, deployed environment values, service logs, upload persistence, and deployment health cannot be inspected here. Responsive CSS and template structure are reviewed and tested locally; physical-device GPS and a full set of browser viewport screenshots are not asserted as verified unless actually captured.
