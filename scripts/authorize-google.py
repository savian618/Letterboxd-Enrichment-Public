"""Authorize an installed Google OAuth client and save the token outside git."""
import argparse
import os
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

from film_engine.google import SCOPES


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("client_json")
    parser.add_argument("output", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    flow = InstalledAppFlow.from_client_secrets_file(args.client_json, SCOPES)
    credentials = flow.run_local_server(port=0, open_browser=not args.no_browser, timeout_seconds=600,
                                        access_type="offline", prompt="consent")
    if not credentials.refresh_token:
        raise ValueError("Google did not issue a refresh token")
    descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as output:
        output.write(credentials.to_json())


if __name__ == "__main__":
    main()
