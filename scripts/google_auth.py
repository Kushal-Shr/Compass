"""Sign in to Google once on the laptop and print what GitHub Actions needs to read the calendar.

Run from the repo root, in your own terminal:
    .venv/bin/python scripts/google_auth.py [--no-browser]

First set the OAuth consent screen to "In production" in Google Cloud. A refresh token made while
the app is in "Testing" stops working after 7 days.

It always signs in again (read-only calendar scope), saves the new sign-in to token.json for the
laptop, and prints the client ID, client secret and refresh token. That output is secret, so it
refuses to print into a file or a pipe.
"""

from __future__ import annotations

import argparse
import sys

from compass.config import load_env
from compass.connectors.gcal import GCalError, google_credentials

WARNING = """\
SECRET: the three values below give access to your calendar.
Paste them only into GitHub's secret fields. Never into a chat, a file in this repo, an issue or
anywhere else. Clear the terminal when you're done.
"""

INSTRUCTIONS = """\
Save each one as a repository secret, with exactly these names (step 3.5):
  GitHub > the Compass repository > Settings > Secrets and variables > Actions
  > New repository secret

These keep working only if the consent screen was "In production" when you signed in.
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the Google secrets for GitHub Actions.")
    parser.add_argument("--no-browser", action="store_true",
                        help="print the sign-in link instead of opening the browser")
    args = parser.parse_args(argv)
    if not sys.stdout.isatty():
        print("Not signing in: the output is secret, so run this directly in a terminal, without "
              "redirecting or piping it.", file=sys.stderr)
        return 1
    secrets = load_env()
    try:
        creds = google_credentials(secrets.google_client_file, interactive=True,
                                   open_browser=not args.no_browser, fresh=True)
    except GCalError as exc:
        print(f"Google sign-in failed: {exc}", file=sys.stderr)
        return 1
    if not creds.refresh_token:
        print("Google didn't return a refresh token. Run the script again.", file=sys.stderr)
        return 1
    print("Signed in to Google (calendar read-only). Saved token.json.\n")
    print(WARNING)
    print(f"GOOGLE_CLIENT_ID\n{creds.client_id}\n")
    print(f"GOOGLE_CLIENT_SECRET\n{creds.client_secret}\n")
    print(f"GOOGLE_REFRESH_TOKEN\n{creds.refresh_token}\n")
    print(INSTRUCTIONS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
