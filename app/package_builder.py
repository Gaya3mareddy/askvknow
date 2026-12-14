"""Fills tenant values into the Copilot packages and zips the M365 agent.

Run from the project folder (values come from environment variables or a .env file):
    python -m app.package_builder

Outputs:
    dist/askvknow-m365-agent.zip          -> upload in Teams / Microsoft 365 admin center
    dist/copilot-studio-connector/*.json         -> import as a custom connector for Copilot Studio
    dist/askvknow-teams-bot.zip           -> Teams app for the direct bot (only when BOT_APP_ID is set)
"""
from __future__ import annotations

import json
import os
import re
import sys
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_AGENT = ROOT / "copilot" / "m365-agent" / "appPackage"
SRC_STUDIO = ROOT / "copilot" / "studio"
SRC_TEAMS_BOT = ROOT / "copilot" / "teams-bot"
DIST = ROOT / "dist"


def _load_dotenv() -> None:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"'))


def values() -> dict[str, str]:
    base = os.getenv("API_BASE_URL", "").rstrip("/")
    api_id = os.getenv("ENTRA_API_CLIENT_ID", "")
    scope_name = os.getenv("ENTRA_REQUIRED_SCOPE", "access_as_user")
    return {
        "API_BASE_URL": base,
        "API_HOST": re.sub(r"^https?://", "", base).split("/")[0],
        "TENANT_ID": os.getenv("ENTRA_TENANT_ID", ""),
        "API_CLIENT_ID": api_id,
        "API_SCOPE": f"api://{api_id}/{scope_name}" if api_id else "",
        "CONNECTOR_CLIENT_ID": os.getenv("CONNECTOR_CLIENT_ID", ""),
        "OAUTH_REFERENCE_ID": os.getenv("OAUTH_REFERENCE_ID", ""),
        "M365_APP_ID": os.getenv("M365_APP_ID", ""),
        "COMPANY_NAME": os.getenv("COMPANY_NAME", "VKnowTech"),
        "BOT_APP_ID": os.getenv("BOT_APP_ID", ""),
        # Stable per bot, so uploading a new version updates the same Teams app.
        "TEAMS_APP_ID": str(uuid.uuid5(uuid.NAMESPACE_URL, "askvknow-teams-bot:" + os.getenv("BOT_APP_ID", ""))),
    }


def fill(text: str, vals: dict[str, str]) -> str:
    for k, v in vals.items():
        text = text.replace("{{" + k + "}}", v)
    return text


def main() -> int:
    _load_dotenv()
    vals = values()
    if not vals["M365_APP_ID"]:
        vals["M365_APP_ID"] = str(uuid.uuid4())
        print(f"M365_APP_ID not set - generated {vals['M365_APP_ID']}. Save it in .env so updates keep the same app.")
    required = ["API_BASE_URL", "TENANT_ID", "API_CLIENT_ID"]
    missing = [k for k in required if not vals[k]]
    if missing:
        print("Missing values: " + ", ".join(missing) + " (set API_BASE_URL, ENTRA_TENANT_ID, ENTRA_API_CLIENT_ID)")
        return 1
    if not vals["OAUTH_REFERENCE_ID"]:
        print("Warning: OAUTH_REFERENCE_ID is empty - register the OAuth client in the Teams Developer Portal first (DEPLOY.md step 6).")
    if not vals["CONNECTOR_CLIENT_ID"]:
        print("Warning: CONNECTOR_CLIENT_ID is empty - the Copilot Studio connector needs it (DEPLOY.md step 5).")

    DIST.mkdir(exist_ok=True)
    zpath = DIST / "askvknow-m365-agent.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(SRC_AGENT.iterdir()):
            if f.suffix in (".json", ".yaml"):
                content = fill(f.read_text(encoding="utf-8"), vals)
                if f.suffix == ".json":
                    json.loads(content)  # validate
                leftovers = set(re.findall(r"\{\{([A-Z_]+)\}\}", content))
                if leftovers:
                    print(f"Warning: {f.name} still has placeholders: {', '.join(sorted(leftovers))}")
                z.writestr(f.name, content)
            elif f.suffix == ".png":
                z.write(f, f.name)
    out = DIST / "copilot-studio-connector"
    out.mkdir(exist_ok=True)
    for name in ("apiDefinition.swagger.json", "apiProperties.json"):
        content = fill((SRC_STUDIO / name).read_text(encoding="utf-8"), vals)
        json.loads(content)
        (out / name).write_text(content, encoding="utf-8")
    print(f"Built {zpath.relative_to(ROOT)} and {out.relative_to(ROOT)}/")
    if vals["BOT_APP_ID"]:
        bpath = DIST / "askvknow-teams-bot.zip"
        with zipfile.ZipFile(bpath, "w", zipfile.ZIP_DEFLATED) as z:
            content = fill((SRC_TEAMS_BOT / "manifest.json").read_text(encoding="utf-8"), vals)
            json.loads(content)
            z.writestr("manifest.json", content)
            for icon in ("color.png", "outline.png"):
                z.write(SRC_TEAMS_BOT / icon, icon)
        print(f"Built {bpath.relative_to(ROOT)} (Teams app for bot {vals['BOT_APP_ID']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
