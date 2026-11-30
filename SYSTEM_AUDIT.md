# Fieldwork system audit

Audit date: 2026-11-30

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
- The mobile sidebar already rendered the role-specific links, but opening it did not lock background scrolling, manage Escape/focus, or close cleanly when returning to desktop width. It now locks page scrolling, has a keyboard focus loop and Escape close, initializes mobile accessibility state, and closes on breakpoint changes. Role-specific rendered link coverage was added for Intern, Company, and Admin. Browser click/viewport testing was unavailable here.
- Attendance lookup previously searched only the current local date. A shift left open across midnight could not be clocked out and could allow another Time In. Attendance now loads the authenticated Intern's open database record for preview, display, and Time Out on any date; a second Time In is blocked. Migration `0028` adds a conditional unique constraint and checks for duplicate active rows before applying it, without modifying attendance history.
- The Intern face flow already used OpenCV YuNet/SFace embeddings and cosine similarity with a configured threshold (default 0.65, minimum setting 0.65), plus image-quality gates and secure capture handling. The camera code requests the front camera, waits for ready video, exposes retry/error states, and releases streams. No enrollment corpus was available to calibrate a defensible near-match band, so no borderline threshold or automatic review routing was introduced.
- Intern placement is currently modeled through `Application` records that require a `Posting`; accepted applications drive worksite association, attendance access, and dashboards. Adding a separate direct-company request table now would create a competing placement workflow. A safe directory-first change needs an additive placement-model transition and a coordinated refactor of those consumers; this phase leaves that workflow intact rather than creating unconnected requests.
- Public Intern and Company registration now creates inactive users and requires confirmation of a one-time code sent to the account email before Django authentication can succeed. Codes are HMAC-hashed, expire after ten minutes, are single use, and lock after five incorrect attempts. Server-side resend limits enforce 15 seconds for the first three resends, then five minutes, and reset the rolling count after an hour. Pending users can replace their email with duplicate checks; Company profile email is updated with the account email. Company approval remains separate. Migration `accounts.0005_mandatory_email_verification` adds the verification fields and grandfathers existing accounts so their access is not silently revoked.
- Resend and invalid-code responses avoid account-existence disclosure. Delivery failures leave accounts inactive and retryable. The development mail fallback stores messages in memory instead of printing verification codes. Existing Django email backends can send codes; no Supabase Auth or SMS integration/provider exists in this project. Company phone remains profile contact information and is not phone-OTP verified.

## Security and operational observations

- Role decorators, object-scoped company querysets, Intern-owned worksite lookup, transaction locks, unique attendance-per-day constraints, and server-side attendance checks are present. Existing account roles and records were not migrated or deleted.
- Attendance coordinates are not proof of physical presence and the face flow has no liveness detection. Browser geolocation can be spoofed; face thresholds and capture quality need local validation before high-consequence use.
- `AXES_ENABLED` is false, so failed-login lockout is disabled. CAPTCHA protects account forms in the Render configuration but does not replace monitoring and rate limiting.
- Local filesystem media storage is not durable on ephemeral web-service disks. Configure a persistent storage service before relying on uploaded resumes/documents in production; no bucket credentials were available or changed in this audit.
- Production starts with `DEBUG=false`, secure session/CSRF cookies, SSL redirect, and HSTS. Render supplies a generated `SECRET_KEY`; production still requires `DATABASE_URL`, the face-encryption key, and an email provider credential for configured email delivery.
- Worksite address lookup uses public OpenStreetMap/Nominatim services and requires network access. Browser camera and location features require suitable device permissions and secure context.

## Verification limits

`python manage.py check`, `python manage.py makemigrations --check --dry-run`, and `git diff --check` pass. The final full Django suite passed 183 tests before the final account-enumeration test was added; account-specific tests cover email success/failure, inactive login and API protection, expiration, single use, resend cooldown/reset, duplicate rejection, contact correction, and Company approval separation. The external production mail provider itself was not contacted. No browser automation package or installed browser was available for the requested viewport and real drawer-click matrix. This environment has no connected Supabase or Render account, so production database policies, deployed environment values, service logs, upload persistence, and deployment health cannot be inspected here. Physical-device GPS and Android/iOS camera compatibility have not been tested.
