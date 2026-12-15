#!/usr/bin/env python3
"""Create the YouTube OAuth refresh token for the automated uploads. Run it ONCE, locally.

Before running:

1. In the Google Cloud Console create a project, enable "YouTube Data API v3"
   (APIs & Services > Library).
2. Configure the OAuth consent screen and set its publishing status to
   "In production" (APIs & Services > OAuth consent screen > Publish app).
   While it is in "Testing", Google expires refresh tokens after 7 days and the
   uploads stop working.
3. Create an OAuth client ID of type "Desktop app" (APIs & Services > Credentials)
   and download its JSON as ``client_secret.json``.

Then run, on a computer with a web browser::

    pip install google-auth-oauthlib
    python scripts/get_refresh_token.py client_secret.json

Sign in with the Google account that owns the YouTube channel (pick the channel if
asked) and allow every permission. The script prints YT_CLIENT_ID, YT_CLIENT_SECRET
and YT_REFRESH_TOKEN; store them as GitHub repository secrets.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

# Keep in sync with ytauto.uploader.SCOPES (the token must be granted exactly these).
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]

PRODUCTION_REMINDER = """\
IMPORTANT: set the OAuth consent screen of your Google Cloud project to "In production"
(Google Cloud Console > APIs & Services > OAuth consent screen > Publish app).
While it is in "Testing", Google expires the refresh token after 7 days and the
automated uploads fail with "invalid_grant". A token created while the app was in
"Testing" keeps that 7-day expiry: publish first, then run this script again.
If Google shows "Google hasn't verified this app", that is expected for your own app:
click "Advanced" > "Go to <app name> (unsafe)" to continue."""

AUTH_PROMPT = (
    "Opening Google's consent page. If no browser opens, visit this URL on this computer:\n\n{url}\n"
)
SUCCESS_PAGE = "Authorization complete. You can close this tab and return to the terminal."


def _granted(scopes: object) -> set[str] | None:
    """The granted scopes as a set, or None when Google did not report them."""
    if scopes is None:
        return None
    if isinstance(scopes, str):
        return set(scopes.split())
    if isinstance(scopes, Iterable):
        return {str(s) for s in scopes}
    return None


def _check_client_secrets(path: Path) -> str | None:
    """Return an error message if ``path`` is not a usable Desktop-app client secret."""
    if not path.is_file():
        return (
            f"Client secret file not found: {path}\n"
            "Download it from Google Cloud Console > APIs & Services > Credentials "
            "(OAuth client ID of type 'Desktop app') and pass its path."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return f"Cannot read {path} as JSON: {exc}"
    if not isinstance(data, dict):
        return f"{path} is not an OAuth client secret file."
    if "installed" not in data:
        if "web" in data:
            return (
                f"{path} belongs to a 'Web application' OAuth client. Create an OAuth client "
                "ID of type 'Desktop app' instead and download its JSON."
            )
        return f"{path} is not an OAuth client secret file (no 'installed' section)."
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Create the YouTube OAuth refresh token (YT_REFRESH_TOKEN) for the automated "
            "uploads. Run once, locally, on a computer with a web browser."
        )
    )
    parser.add_argument(
        "client_secret",
        nargs="?",
        default="client_secret.json",
        help="path to the OAuth client secret JSON of a 'Desktop app' client (default: %(default)s)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="local port for Google's redirect (default: 0 = any free port)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="do not open a browser automatically; open the printed URL yourself",
    )
    args = parser.parse_args(argv)

    path = Path(args.client_secret).expanduser()
    problem = _check_client_secrets(path)
    if problem:
        print(f"ERROR: {problem}", file=sys.stderr)
        return 2

    print(PRODUCTION_REMINDER)
    print()

    # Google may grant a different scope set than requested (e.g. when the user unticks
    # a permission). Let oauthlib accept it so we can explain what is missing below.
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    try:
        flow = InstalledAppFlow.from_client_secrets_file(str(path), scopes=SCOPES)
        credentials = flow.run_local_server(
            port=args.port,
            open_browser=not args.no_browser,
            authorization_prompt_message=AUTH_PROMPT,
            success_message=SUCCESS_PAGE,
            access_type="offline",  # ask for a refresh token
            prompt="consent",  # always show consent so Google issues a new refresh token
        )
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    except Exception as exc:  # report any OAuth/network/browser failure readably
        print(f"ERROR: authorization failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if not credentials.refresh_token:
        print(
            "ERROR: Google returned no refresh token. Remove this app's access at "
            "https://myaccount.google.com/permissions and run the script again.",
            file=sys.stderr,
        )
        return 1

    granted = _granted(credentials.granted_scopes)
    missing = sorted(set(SCOPES) - granted) if granted is not None else []
    if missing:
        print(
            "ERROR: these permissions were not granted: "
            + ", ".join(missing)
            + "\nRun the script again and tick every checkbox on Google's consent screen.",
            file=sys.stderr,
        )
        return 1

    print()
    print("Success! Add these three secrets to your GitHub repository")
    print("(Settings > Secrets and variables > Actions > New repository secret):")
    print()
    print(f"  YT_CLIENT_ID      {credentials.client_id}")
    print(f"  YT_CLIENT_SECRET  {credentials.client_secret}")
    print(f"  YT_REFRESH_TOKEN  {credentials.refresh_token}")
    print()
    print("Keep these values private: anyone with them can upload to your channel.")
    print("Never commit client_secret.json or these values to the repository.")
    print()
    print(PRODUCTION_REMINDER)
    return 0


if __name__ == "__main__":
    sys.exit(main())
