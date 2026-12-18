# AskVKnow: deployment and publishing guide

AskVKnow is an HR & IT assistant that runs **inside Microsoft Teams and Microsoft 365 Copilot**.
Microsoft provides the chat experience, sign-in and the AI model (Copilot Studio or Microsoft 365 Copilot).
This project provides the **AskVKnow API**: the part that knows who the user is, decides what they may
see, and returns answers with citations.

```
Teams / M365 Copilot ──► Copilot Studio agent  ──(custom connector, user's Entra token)──►  AskVKnow API (Render)
                    └──► Declarative agent     ──(API plugin, user's Entra token)──────►   ├─ Entra token validation (oid/tid)
                                                                                           ├─ Security gateway (injection, PII, restricted topics)
                                                                                           ├─ RBAC checked before every data read
                                                                                           ├─ HR data service / Microsoft Graph (OBO)
                                                                                           ├─ Permission-trimmed policy search + citations
                                                                                           ├─ Escalation to HR/IT (Teams Workflows)
                                                                                           └─ Hash-chained audit log + admin dashboard
```

---

## 0. What is real and what isn't yet

| Part | Status |
|---|---|
| API, security gateway, RBAC, policy search, escalation, audit log | **Built and tested**: 100 automated tests pass (`pytest`) |
| Admin dashboard (`/admin`) | **Built**, checked in a browser with a development token |
| Entra ID token validation | Tested with Entra-format RS256 tokens signed by a test key. **Your tenant isn't verified until** the Diagnostics page (step 6) shows your own token and employee record |
| Microsoft Graph (manager/team from Entra, OBO) | Code written; **not yet run against a real tenant**. Off by default (`DIRECTORY_SOURCE=hr`) |
| SharePoint document import | Code written; **not yet run against a real tenant** |
| Copilot Studio agent + connector | Connector created and signed in in the vknowtech tenant; the agent can't run until the environment has Copilot Credits (paid capacity or pay-as-you-go) |
| Direct Teams bot (`/api/messages`, section 7B) | **Built and tested** with Bot Framework-format tokens and a simulated Bot Connector/Graph (19 tests); **not yet run in real Teams**. Needs no Copilot Credits |
| Microsoft 365 Copilot agent package | Builds and validates as JSON/YAML; **not yet validated against Microsoft's schema** (do that in Teams Developer Portal → Apps → Import → Validate) |
| HRMS | **None.** The built-in HR data service holds **synthetic** data for a fictional company (Northwind Analytics India): 100 employees in 8 departments with reporting lines, leave, attendance, WFH rules, holidays, onboarding, laptops, HR/IT contacts and confidential dummy records. Every response carries `"dataset": "SYNTHETIC TEST DATA ..."` |
| Multilingual | Data answers (manager, leave, laptop, escalation…) have English, Hindi and Telugu templates; policy excerpts come back in the document's language, and Copilot rephrases them in the user's language |

Nothing in this guide calls a simulated integration "working" until you've checked it with the Diagnostics page or a real chat.

---

## 1. Licences and tenant permissions you need

**Licences** (Microsoft changes these often, so confirm with your Microsoft partner or the Copilot Studio licensing guide):

| Path | What's needed |
|---|---|
| **Copilot Studio agent in Teams + M365 Copilot** (recommended) | **To publish:** a Microsoft 365 Copilot licence, *or* a Copilot Studio user licence plus Copilot Studio capacity (message pack or pay-as-you-go) on the environment. A trial can't publish. **To use:** usage by people with a Microsoft 365 Copilot licence isn't billed. Usage by everyone else consumes Copilot Credits from the tenant's capacity or pay-as-you-go. Microsoft forum answers disagree on whether unlicensed users can chat at all without tenant billing, so check this in your tenant before rollout. |
| Microsoft 365 E3/E5 "Copilot Studio for Teams" plan only | Builds classic agents inside Teams. Custom connectors are a premium feature, so **don't rely on this plan** for AskVKnow. |
| **Declarative agent in Microsoft 365 Copilot** (optional, `copilot/m365-agent`) | Meant for users with a **Microsoft 365 Copilot** licence. |
| Hosting | Render free web service + Neon free Postgres. Fine for a pilot; see section 10 for production. |

**Admin roles** (one person can hold several):

| Task | Entra / M365 role |
|---|---|
| Create app registrations (step 2) | Application Administrator or Cloud Application Administrator |
| Grant admin consent for Microsoft Graph permissions | Privileged Role Administrator or Global Administrator |
| Assign AskVKnow.Admin / AskVKnow.HR app roles | Application Administrator (Enterprise applications → Users and groups) |
| Create the custom connector and agent | Environment Maker in the Power Platform environment |
| Approve and publish the app to the org | Teams Administrator |
| Upload a custom app for testing | "Upload custom apps" allowed in Teams admin center → Teams apps → Setup policies |

---

## 2. Run it on your PC (VS Code terminal, PowerShell)

```powershell
cd C:\Users\Gayathri\ClaudeProjects\askvknow
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pytest -q
```

You should see `59 passed`. To start the API locally:

```powershell
copy .env.example .env
uvicorn app.main:app --reload --env-file .env
```

Open http://127.0.0.1:8000/docs for the API explorer and http://127.0.0.1:8000/healthz for the health check.
Real sign-in needs the app registrations below; until then the tests are the way to exercise everything.

---

## 3. Database (Neon, free)

Render's free disk is wiped on every deploy and restart, so admin changes, audit logs and tickets need a real database.

1. Create a Neon project `askvknow` → database `askvknow`.
2. Copy the connection string (`postgresql://…?sslmode=require`). It goes in `DATABASE_URL` in step 5.

Tables and the synthetic data are created automatically on first start.

---

## 4. Microsoft Entra ID app registrations

Go to **entra.microsoft.com → App registrations → New registration**. Keep "Accounts in this organizational directory only".

### 4A. "AskVKnow API" (the backend)
1. Register it and note the **Application (client) ID** and **Directory (tenant) ID**.
2. **Expose an API** → Application ID URI → accept `api://<client-id>` → **Add a scope** `access_as_user`
   (Admins and users; display name "Access AskVKnow as the signed-in user").
3. **Manifest** → set `"requestedAccessTokenVersion": 2` (in older views, `accessTokenAcceptedVersion`) → Save.
4. **App roles** → create three roles (allowed member type: Users/Groups):
   `AskVKnow.Admin` (configuration + audit), `AskVKnow.HR` (all employees' leave/attendance/profile, escalations, audit), `AskVKnow.IT` (all employees' laptops and onboarding).
5. **Certificates & secrets** → new client secret (24 months). Copy the value now; it goes in `ENTRA_API_CLIENT_SECRET`
   (needed for Graph and SharePoint import through On-Behalf-Of).
6. **API permissions** → Microsoft Graph → *Delegated*: `User.Read`, `User.ReadBasic.All`, and `Files.Read.All` (only for SharePoint import)
   → **Grant admin consent**.
7. **Enterprise applications → AskVKnow API → Users and groups** → assign yourself `AskVKnow.Admin`, your HR test account `AskVKnow.HR` and your IT test account `AskVKnow.IT` (see 5.1).

### 4B. "AskVKnow Admin" (dashboard sign-in)
1. Register it → **Authentication → Add a platform → Single-page application** → redirect URI
   `https://<your-render-app>.onrender.com/admin` (add `http://127.0.0.1:8000/admin` for local testing).
2. **API permissions → My APIs → AskVKnow API → access_as_user** → Grant admin consent.
3. Note its client ID → `ADMIN_SPA_CLIENT_ID`.

### 4C. "AskVKnow Connector" (Copilot Studio uses this to sign users in)
1. Register it → **Authentication → Web** → redirect URI `https://global.consent.azure-apim.net/redirect`
   (you'll add the connector's own redirect URL in step 7).
2. New client secret → keep it for step 7.
3. **API permissions → My APIs → AskVKnow API → access_as_user** → Grant admin consent.
4. Note its client ID → `CONNECTOR_CLIENT_ID`.

### 4D. "AskVKnow Copilot Plugin" (only for the M365 Copilot declarative agent, step 8)
1. Register it → **Web** redirect URI `https://teams.microsoft.com/api/platform/v1.0/oAuthRedirect`.
2. New client secret; **API permissions → AskVKnow API → access_as_user** → Grant admin consent.

---

## 5. Deploy the API to Render (free) and keep it awake

1. Push this folder to a private GitHub repo:
   ```powershell
   git init
   git add .
   git commit -m "AskVKnow API"
   git branch -M main
   git remote add origin https://github.com/mareddyspace/askvknow.git
   git push -u origin main
   ```
2. Render → **New → Blueprint** → pick the repo (it reads `render.yaml`), or **New → Web Service** with
   build `pip install -r requirements.txt` and start `uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers`.
3. Environment variables:

| Key | Value |
|---|---|
| `ENVIRONMENT` | `production` |
| `DATABASE_URL` | Neon connection string |
| `ENTRA_TENANT_ID` | tenant ID |
| `ENTRA_API_CLIENT_ID` | client ID of 4A |
| `ENTRA_API_CLIENT_SECRET` | secret of 4A |
| `ADMIN_SPA_CLIENT_ID` | client ID of 4B |
| `DEMO_USER_MAP` | see 5.1, e.g. `NW1004=newjoiner@yourtenant.com,NW1003=manager@yourtenant.com,NW1012=hr@yourtenant.com,NW1015=it@yourtenant.com,NW1014=you@yourtenant.com` |
| `COMPANY_EMAIL_DOMAINS` | `northwind.example,yourtenant.com` |

4. Open `https://<app>.onrender.com/healthz`. You should get `{"status":"ok"}`.
5. **Keep-awake:** Render free services sleep after 15 minutes idle, and waking takes up to about a minute, which can time out a Copilot tool call.
   Create a free monitor at **cron-job.org** (or UptimeRobot) that requests `https://<app>.onrender.com/healthz` **every 10 minutes**.
   One always-on free service fits inside Render's 750 free hours a month.

### 5.1 Demo accounts: one real Entra test user per role

Each test user signs in with their own Microsoft account. The backend maps the account to one synthetic employee
(`DEMO_USER_MAP`, or admin → **Employees**) and binds it to the account's Entra object ID on first sign-in.
Nobody can pick or switch the employee in a prompt, a header or a parameter: identity comes only from the validated token.
Elevated roles come only from Entra app roles in the token (4A step 7), never from the dataset.

| Role to demo | Map to | Persona | Entra app role | Try |
|---|---|---|---|---|
| Employee (new joiner) | `NW1004` | Ananya Rao, Software Engineer, joined 8 days ago | none | "Where should I collect my laptop?", "How many leaves do I have?", "How many leaves does Rahul Sharma have?" (refused) |
| Manager | `NW1003` | Vikram Iyer, Engineering Manager, 4 reports | none (manager is derived from reporting lines) | "Show Ananya's leave balance", "Show Karthik's leave" (refused: not his report) |
| HR | `NW1012` | Farhan Qureshi, HR Business Partner | `AskVKnow.HR` | "Show Fatima Sheikh's leave balance", "What is Rahul Sharma's salary?" (refused for everyone) |
| IT | `NW1015` | Imran Khan, IT Support Engineer | `AskVKnow.IT` | "What laptop does Priya Nair have?" |
| Admin | `NW1014` | Suresh Babu, IT Manager | `AskVKnow.Admin` | admin dashboard: policies, audit log, Diagnostics |

The dataset also holds confidential dummy records (disciplinary, investigations, salary revisions, medical, exits) in
`confidential_records`. No endpoint reads that table; tests ask about them as every role and check that their marker
text never appears in any answer, API response or admin export.

---

## 6. Verify the identity integration for real (Diagnostics)

1. Open `https://<app>.onrender.com/admin` → **Sign in with Microsoft** (an account with `AskVKnow.Admin`).
2. **Overview** shows live checks:
   - `entra_signing_keys: ok (n keys)`: the API fetched your tenant's signing keys.
   - `your_token`: your real `oid`, `tid`, roles and `access_as_user` scope. **This is the proof that Entra SSO works end to end.**
   - `your_employee_record`: the HR record your account is linked to. If it's empty, add your sign-in name to `DEMO_USER_MAP`
     or use the **Employees** tab to set the email on a synthetic employee, then sign in again.
   - `graph`: only when `DIRECTORY_SOURCE=graph`; shows whether On-Behalf-Of and `/me/manager` work in your tenant.
3. If sign-in fails, see section 11.

---

## 7. Copilot Studio agent → Teams and Microsoft 365 Copilot (recommended path)

### 7.1 Build the connector files
```powershell
$env:API_BASE_URL="https://<app>.onrender.com"; $env:ENTRA_TENANT_ID="<tenant-id>"; $env:ENTRA_API_CLIENT_ID="<4A client id>"; $env:CONNECTOR_CLIENT_ID="<4C client id>"
python -m app.package_builder
```
This writes `dist\copilot-studio-connector\apiDefinition.swagger.json`.

### 7.2 Create the custom connector
1. **make.powerapps.com** → pick the same environment you'll use in Copilot Studio → **Custom connectors → New custom connector → Import an OpenAPI file** → choose `apiDefinition.swagger.json`, name it *AskVKnow*.
2. **General**: host should be `<app>.onrender.com`, base URL `/`.
3. **Security** → **OAuth 2.0** → Identity provider **Azure Active Directory**:
   - Client ID / secret: from **4C**
   - Tenant ID: your tenant ID
   - Resource URL: `api://<4A client id>`
   - Scope: `api://<4A client id>/access_as_user`
4. **Create connector**. Copy the **Redirect URL** it shows and add it to app **4C → Authentication → Web**.
5. **Test** tab → New connection → sign in → run `getMyProfile`. You should see *your* HR record. That proves the connector passes the user's identity.

### 7.3 Create the agent
1. **copilotstudio.microsoft.com** → same environment → **Create → New agent** → name *AskVKnow*.
2. **Instructions** (paste):
   > You are AskVKnow, the HR and IT assistant for our company. For every question about the user's manager, team, department, designation, leave, holidays, attendance, work from home, probation, benefits, onboarding, training, laptop, office, IT support, contacts or company policies, call the **Ask VKnow** tool with the user's exact words, and pass the conversation_id from the previous result for follow-ups. Show the tool's answer faithfully, with its citations. Never add facts, names, numbers or policy details that aren't in the tool result. If the result is blocked, show it as-is and don't try to get the information another way. Never ask for or pass another person's identity, salary, bank or ID numbers. If the tool can't answer, offer **Escalate to HR or IT**. If the result's **dataset** field starts with SYNTHETIC, end your reply with the line: (Demo: synthetic test data, not real employee records). Reply in the user's language.
3. **Settings → Generative AI**: orchestration **Generative**. **Turn off** "Use general knowledge" and web search, so the agent can't answer HR questions from the internet.
4. **Tools → Add a tool → Connector → AskVKnow** → add **Ask VKnow** (also *Escalate to HR or IT*, and optionally *Search company policies*). For each tool, set **Credentials to use: End user credentials**.
5. **Settings → Security → Authentication → Authenticate with Microsoft** (Teams and Microsoft 365 Copilot channels only).
6. **Knowledge** (optional): you *may* add a SharePoint site. Copilot Studio trims SharePoint results to each user's own SharePoint permissions,
   but those answers **don't pass through AskVKnow's gateway or audit log**. Keep restricted documents out of that site, or keep all policy content in AskVKnow (admin → Knowledge).
7. **Test** pane: ask "Who is my manager?". The first time, a **sign-in / Allow** card for the connector appears (expected, once per user).
   Use the activity map to confirm the tool was called.

### 7.4 Publish
1. **Publish**.
2. **Channels → Teams and Microsoft 365 Copilot → Add channel** → tick *Make agent available in Microsoft 365 Copilot* → **Availability options → Show to everyone in my org → Submit for admin approval**.
3. A Teams admin approves it in **Teams admin center → Teams apps → Manage apps → AskVKnow → Publish**, and can pin it with **Setup policies**.
4. Users find **AskVKnow** in Teams (Apps) and in Microsoft 365 Copilot's agent list. They're signed in automatically. The connector asks for one-time consent on first use.

---

## 7B. Direct Teams bot (no Copilot Studio, no Copilot Credits)

Teams sends each message to `https://<app>.onrender.com/api/messages` through the free Bot Framework; AskVKnow answers
with the same gateway, permissions and audit log (channel `teams`). No AI rewording: answers are AskVKnow's own text.

**Security:** only requests carrying a Bot Framework token for *your* bot ID, signed by a key endorsed for Teams, from your
tenant, are accepted. The user is identified by the Entra object ID in that signed request and mapped to their employee
record exactly like the API does; HR/IT/Admin come from their app-role assignments on **AskVKnow API** (read from Graph).

1. **Register the bot:** https://dev.teams.microsoft.com → **Tools → Bot management → + New bot** → name `AskVKnow` → **Add**.
   - **Configure → Endpoint address:** `https://<app>.onrender.com/api/messages` → **Save**
   - **Client secrets → Add a client secret** → copy the value (shown once)
   - Copy the **Bot ID** (it's an Entra application ID)
2. **Let the bot read app roles** (for HR/IT/Admin in Teams): Entra → **App registrations → All applications** → the bot's app
   (same name/ID) → **API permissions → Add → Microsoft Graph → Application permissions → `Application.Read.All`** →
   **Grant admin consent**. Without it everyone gets employee/manager access only (never more).
3. **Render → Environment:** `BOT_APP_ID` = Bot ID, `BOT_APP_SECRET` = the secret → **Save, rebuild and deploy**.
   Admin → Overview shows `teams_bot: configured`.
4. **Build the Teams app:** `$env:BOT_APP_ID="<bot id>"; $env:API_BASE_URL="https://<app>.onrender.com"; $env:ENTRA_TENANT_ID=...; $env:ENTRA_API_CLIENT_ID=...; python -m app.package_builder`
   → `dist\askvknow-teams-bot.zip`.
5. **Allow custom apps** (once): Teams admin center → Teams apps → **Setup policies → Global → Upload custom apps: On**
   (and Org-wide app settings → custom apps allowed). Can take a few hours to apply.
6. **Install:** Teams → **Apps → Manage your apps → Upload an app → Upload a custom app** → the zip → **Add** → ask
   "Who is my manager?". For everyone: Teams admin center → Manage apps → **Upload new app**.
7. **If there's no reply:** Render logs show `Rejected /api/messages: …` (token/tenant problem) or `Teams reply failed: 401`
   (the bot's secret, or set `BOT_TOKEN_TENANT=botframework.com` for an old multi-tenant bot). The free Render service
   sleeps after 15 minutes; the first message after that can time out, so keep the health-check monitor running (section 5).

---

## 8. Declarative agent for Microsoft 365 Copilot (optional second path)

Use this when your users have Microsoft 365 Copilot licences and you want AskVKnow as a Copilot agent built from code instead of Copilot Studio.

1. **dev.teams.microsoft.com → Tools → OAuth client registration → Register client**:
   - Base URL: `https://<app>.onrender.com`; restrict usage to **My organization**
   - Client ID / secret: from **4D**
   - Authorization endpoint `https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/authorize`
   - Token and refresh endpoints `https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/token`
   - Scope `api://<4A client id>/access_as_user offline_access`
   - Save, then copy the **OAuth client registration ID**.
2. Build the package:
   ```powershell
   $env:OAUTH_REFERENCE_ID="<registration id>"; $env:M365_APP_ID="<any new GUID - keep it for updates>"
   python -m app.package_builder
   ```
3. **Validate**: Developer Portal → Apps → Import app → choose `dist\askvknow-m365-agent.zip` → Validate. Fix anything it reports
   (Microsoft updates the schemas; Microsoft 365 Agents Toolkit in VS Code can upgrade manifest versions automatically).
4. **Test**: Teams → Apps → Manage your apps → **Upload an app → Upload a custom app** → the zip.
   **Org-wide**: Teams admin center → Manage apps → **Upload new app**.
5. Open Microsoft 365 Copilot → Agents → **AskVKnow**. The first call shows a sign-in button.

---

## 9C. Branches, roles and self-service (v1.0.3)

**Roles** come only from Entra app roles on the *AskVknow API* app registration (App roles) plus the HR record:

| App role value | Who | Sees |
|---|---|---|
| (none) | every employee | own records, team directory, branch facts (address, hours, holidays) |
| manager (automatic: has direct reports) | managers | their team's leave/attendance/onboarding, approvals |
| `AskVKnow.HR` | HR | all employees' HR data, org figures, admin portal (HR pages) |
| `AskVKnow.IT` | IT | laptops/assets for all branches |
| `AskVKnow.BranchAdmin` | branch administrators | figures for the branches assigned in Admin > Branches (default: own branch) |
| `AskVKnow.Admin` (or `AskVKnow.SuperAdmin`) | super administrators | everything |

To add the new role: Entra admin center > App registrations > AskVknow API > App roles > Create app role
(Display name "AskVKnow Branch Admin", value `AskVKnow.BranchAdmin`, allowed member types Users/Groups). Then assign people
in Enterprise applications > AskVknow API > Users and groups.

**Dataset v3** (6 branches, 300 people) is applied automatically on the next start; existing documents and settings stay.

**Self-service:** "apply casual leave on Monday", "request WFH on Friday", "raise an IT ticket: ..." create a *draft*;
only "confirm" (or Copilot's submitRequest confirmation) submits it. Managers: "show my pending approvals", "approve LR-XXXXXX".

**Copilot package 1.0.3** adds the submitRequest and decideRequest actions and new instructions (always call askVKnow,
stay on work topics). Rebuild and upload it like 1.0.1.

## 9A. Documents, smart search and real HR data (v1.0.1)

**Documents.** Admin dashboard > Knowledge: upload PDF, Word (.docx), .txt or .md, up to 20 files at a time
(MAX_UPLOAD_MB, default 10 MB each). The file name becomes the title; uploading a file with the same name replaces that
document as a new version. Scanned PDFs (pictures of pages) have no text and need OCR first.

**Smart search (optional).** Without it, AskVKnow uses keyword search with HR synonyms ("unused holidays" finds
"carry forward"). To also search by meaning:
1. Get a key: https://aistudio.google.com/apikey (Gemini free tier). The free tier may use data to improve Google's
   products; for real HR documents use a paid Gemini key, OpenAI (`EMBEDDING_PROVIDER=openai`, `OPENAI_API_KEY`)
   or Azure OpenAI (`EMBEDDING_PROVIDER=azure_openai`, `AZURE_OPENAI_EMBEDDING_DEPLOYMENT`).
2. Render > Environment: `EMBEDDING_PROVIDER=gemini`, `GEMINI_API_KEY=...` > Save and deploy.
3. Documents are indexed automatically on start; Admin > Knowledge > **Rebuild smart search index** shows progress.
If the provider fails, answers fall back to keyword search automatically. `RAG_MIN_SIMILARITY` (default 0.68)
controls how close a match must be: raise it if unrelated documents are cited, lower it if good questions escalate.

**Real HR data.** Admin > HR data import: download the Excel/CSV template, fill it, click **Check file**, fix any
row errors, then **Import**. Order: employees, then leave balances, then holidays. The email column must be each
person's Microsoft 365 sign-in email. Importing employees removes the "synthetic test data" label; tick
"Deactivate employees who are not in this file" to switch off the demo people (kept, not deleted). Salary, bank,
PAN, personal phone and date of birth are never imported. After the switch, set `SEED_SYNTHETIC_DATA=false` and
remove `DEMO_USER_MAP` on Render.

**Copilot package 1.0.2** adds fixed answer cards (leave balance, manager, holidays, profile, etc. show the exact
figures as a card). **Copilot package 1.0.1.** The askVKnow action is marked non-consequential, so Copilot no longer asks
"Confirm" for every question (it may still ask once the first time it connects, with an "Always allow" option).
Raising a ticket still asks. Rebuild the package with the same `M365_APP_ID` and upload it in the Teams Developer Portal. If the portal creates a
second app with a new ID instead of updating, install the new one, uninstall the old one in Teams (Copilot >
Agents > ... > Uninstall), delete the old one in the portal, and put the new ID in M365_APP_ID.

## 9B. SharePoint sync (documents folder + HR Excel file), nightly

Admin portal > **SharePoint sync** keeps AskVKnow up to date from SharePoint:
- **Document folder**: every PDF/Word/.txt/.md in the folder (and 3 levels of subfolders) becomes a document with
  the permissions you choose. Changed files are re-read, new files added, deleted files switched off.
- **HR file** (employees, leave balances or holidays): one Excel/CSV file HR keeps updated. It is re-imported when it
  changes, with the same row checks as a manual import. If any row is wrong nothing is saved and the error shows
  on the page.

One-time setup (needs a Global Admin / Privileged Role Admin for step 2):
1. Entra admin center > App registrations > **AskVknow API** > Certificates & secrets > **New client secret**.
   Copy the value into Render as `ENTRA_API_CLIENT_SECRET` (never paste it in chat or commit it).
2. Same app > API permissions > Add > Microsoft Graph > **Application permissions** > `Sites.Read.All` >
   **Grant admin consent**. (Least privilege: use `Sites.Selected` instead and grant the app read access to only
   the HR site with Graph `POST /sites/{site-id}/permissions`.)
3. Render > Environment: `SYNC_TOKEN` = a long random value (e.g. run
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`). Save and deploy.
4. cron-job.org > Create cronjob:
   - URL `https://askvknow.onrender.com/api/v1/jobs/sync`, **Advanced**: Request method **POST**, header
     `X-Sync-Token` = your SYNC_TOKEN, Time zone Asia/Kolkata.
   - Schedule: every day at **08:15** (after the keep-awake job has woken the server at 08:00).
   - The job answers 202 at once; results appear on the SharePoint sync page.
5. Admin portal > SharePoint sync > paste a folder or file link > **Add and sync now**.

## 9. Escalations into a Teams channel (optional)

1. In the HR team's channel → **⋯ → Workflows → "Post to a channel when a webhook request is received"** → finish → copy the URL.
2. Set `HR_ESCALATION_WEBHOOK` in Render. Repeat for IT with `IT_ESCALATION_WEBHOOK`.
3. Unanswered questions, "talk to HR" requests and harassment reports then post an Adaptive Card with the ticket number and the PII-masked question.
   Tickets are always listed in admin → **Escalations** either way.

---

## 10. From pilot to production

- **Real HR data:** when an HRMS exists, re-implement the functions in `app/hr_service.py` against its API, keeping every `_check(...)` call. Set `SEED_SYNTHETIC_DATA=false` on a new database (on a database that was seeded, delete the `dataset` row in `settings_kv` so responses stop carrying the synthetic label). See README → Data sources.
- **Directory from Entra:** set `DIRECTORY_SOURCE=graph` once Diagnostics shows `obo: ok`. Manager and teammates then come from Entra; leave and policies stay in the HR service.
- **Hosting:** Render free sleeps and has cold starts. For production, use Render Starter (or Azure App Service) in an Indian region, and Neon's paid tier with backups.
- **Restricted topics and policies:** review them in the admin dashboard with HR and legal before go-live.
- **Data protection (DPDP Act):** audit logs store PII-masked questions; set a retention period and document it in your privacy notice.

---

## 11. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| 401 "Invalid token: InvalidAudienceError" | Token issued for a different resource. The connector's Resource URL / scope must be `api://<4A client id>` |
| 401 "Invalid token: InvalidIssuerError" | Token version mismatch: set `requestedAccessTokenVersion: 2` on 4A (both v1 and v2 issuers are accepted, but check `ENTRA_TENANT_ID`) |
| 403 "A delegated user token is required" | The caller used app-only credentials. Tools must use **End user credentials** |
| 403 "not linked to an employee record" | Map the account via `DEMO_USER_MAP` or the Employees tab |
| Admin page: "Access denied" | Assign `AskVKnow.Admin` in Enterprise applications, then sign out and in again |
| Copilot says it can't reach the tool / times out | The Render service was asleep: check the keep-awake monitor |
| Diagnostics `graph.error: AADSTS65001` | Admin consent missing for `User.ReadBasic.All` on 4A |
| SharePoint import 403 | Your account can't open that file, or `Files.Read.All` lacks admin consent |
