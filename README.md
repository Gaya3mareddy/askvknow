# AskVKnow

An identity-aware HR & IT assistant for **Microsoft Teams and Microsoft 365 Copilot**.
Employees ask "Who is my manager?", "How many leaves do I have?", "Where should I collect my laptop?" and get answers
from authorised company data, with citations, in English, Hindi or Telugu. Access is enforced by this backend, not by AI prompts.

| Folder | What's in it |
|---|---|
| `app/` | FastAPI backend: Entra auth, RBAC, security gateway, HR data service, Graph (OBO), policy search, answers, escalation, audit, admin API |
| `admin_ui/` | Admin dashboard (Entra sign-in with MSAL): knowledge sources, access policies, restricted topics, onboarding info, employees, escalations, audit log, diagnostics |
| `knowledge/` | Synthetic approved policy documents (one intentionally poisoned, to test sanitisation) |
| `copilot/studio/` | Custom connector definition for the Copilot Studio agent |
| `copilot/m365-agent/` | Declarative agent + API plugin package for Microsoft 365 Copilot |
| `tests/` | End-to-end tests: authentication, personalised answers, cross-employee leakage, prompt injection, restricted info, admin |

## Data sources

All employee data is **synthetic** for now (fictional Northwind Analytics India: 100 employees, 8 departments) and every
response says so in its `dataset` field. The agent never touches tables directly; it calls one seam per source, so a real
system replaces the synthetic one without changing the Teams/Copilot agent, the API, authorisation or audit:

| Data | Today | Later | Seam |
|---|---|---|---|
| Profile, leave, attendance, WFH, onboarding, laptops | Synthetic HR data service (`app/seed.py`) | HRMS / ITSM APIs | `app/hr_service.py` (keep each `_check(...)`) |
| Manager, teammates | HR data service | Microsoft Graph (`DIRECTORY_SOURCE=graph`) | `app/graph.py` |
| Policies | `knowledge/*.md` | SharePoint (admin → Knowledge → import) | `app/knowledge.py` |

Teams can reach AskVKnow through Copilot Studio (needs Copilot Credits) or directly as a Teams bot (`/api/messages`, DEPLOY.md 7B, no credits).

Start with **DEPLOY.md**. Security design: **SECURITY.md**.

```powershell
pip install -r requirements-dev.txt
pytest -q
uvicorn app.main:app --reload --env-file .env
```
