# AskVKnow: security design

**Principle:** the AI layer (Copilot Studio / Microsoft 365 Copilot) is treated as untrusted. Every control below runs in
backend code *before* data is read, so a manipulated prompt or a mistaken model can't widen access.

## Identity
- Every request carries the user's **delegated Entra ID access token** for the AskVKnow API (`access_as_user` scope).
- `app/auth.py` validates RS256 signature against the tenant's JWKS, audience, issuer (v1/v2), tenant ID, expiry and scope.
  App-only tokens, `alg=none`/HS256, foreign tenants and forged signatures are rejected (tests in `tests/test_auth.py`).
- The employee is resolved from the token's `oid` (object ID). The first sign-in binds the HR record to that `oid`; a different account
  presenting the same email is refused. **No endpoint accepts an employee ID for "me" data.**

## Authorisation (RBAC + relationship scope)
- Roles: `employee` (has an HR record), `manager` (has direct reports, derived from HR data), and the Entra app roles
  `AskVKnow.HR`, `AskVKnow.IT`, `AskVKnow.Admin`.
- `app/rbac.py` evaluates admin-editable policies per resource (`employee.directory|profile|leave|attendance|onboarding`) with scopes
  `self | direct_reports | department | all`. **Default deny; explicit deny wins.**
- Salary, bank account, PAN, date of birth, personal phone and performance rating **aren't resources**: no policy can expose them,
  and `gateway.scrub_payload` strips those keys from every response as a second layer.
- Admin API refuses policies that would let ordinary employees read colleagues' HR data.
- Unknown employee codes return the same 403 as forbidden ones (no ID enumeration).

## Document-level permissions (secure RAG)
- Each knowledge source has a classification (`public/internal/confidential/restricted`), allowed roles and optional departments.
- Retrieval filters permitted sources **first**, then scores only those chunks; ranking statistics come from the permitted set only.
- Confidential/restricted documents always need a privileged role, never just `employee`.
- Ingestion strips lines that address the AI (indirect prompt injection) and masks PII; warnings show in the admin dashboard.

## Data Security Gateway (`app/gateway.py`)
- **Prompt injection:** weighted rules for instruction override, system-prompt probing, role hijack, jailbreak terms, control tokens,
  authority claims, bulk exfiltration, encoded payloads and SQL syntax, including Hindi phrasing and zero-width-character obfuscation.
- **Restricted topics:** admin-managed regex lists with block / escalate-to-HR / escalate-to-IT actions and role bypass (e.g. HR may discuss restructuring).
- **Sensitive information:** Aadhaar, PAN, card numbers (Luhn-checked), IFSC, bank accounts, passports, phones, emails, passwords, API keys and JWTs
  are masked in audit logs, tickets and conversation history, and in answers unless they are directory data the caller is entitled to.
- **Cross-employee requests:** names in a question are matched against the directory; sensitive fields about others are always refused,
  and leave/attendance/profile go through `authorize()`.

## Audit
- Every question, data read, denial, block, escalation and admin change is written to `audit_logs` with PII-masked details.
- Rows are **hash-chained** (SHA-256 over content + previous hash); `/admin/api/audit/verify` detects edits or deletions.

## Other controls
- Per-user rate limiting, security headers, no-store caching on API responses, `/docs` disabled in production,
  `DEV_AUTH` refused in production, secrets only in environment variables.
- The optional LLM only sees excerpts that already passed permission checks and masking; it can't change access decisions.

## Known limits (MVP)
- Name matching for "about another employee" questions is heuristic. Access is still enforced, because data functions always call `authorize()`.
- Rate limiting is in-memory (single instance).
- Regex-based injection detection reduces risk but isn't complete. The real protection is that the backend never returns
  data the user isn't entitled to, whatever the prompt says.
- SharePoint knowledge added directly in Copilot Studio is governed by SharePoint permissions, not by this gateway.
