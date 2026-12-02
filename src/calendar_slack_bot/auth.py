from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Sequence

logger = logging.getLogger(__name__)


def write_private_file(path: Path, text: str) -> None:
    """Write a secret readable only by the owner (0600), including existing files."""

    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    try:
        os.chmod(path, 0o600)
    except PermissionError:
        # File owned by another user (e.g. created on the host with sudo): the
        # write above still succeeded, so never fail a token refresh over this.
        logger.warning("Could not restrict permissions on %s; run chmod 600 on it", path)


def load_google_credentials(
    scopes: Sequence[str],
    credentials_path: str | Path,
    token_path: str | Path,
    *,
    headless: bool = True,
):
    """Load, refresh, or bootstrap Google OAuth credentials.

    In headless mode this function never opens a browser. It either loads a
    valid token, refreshes an expired token, or raises a clear error.
    """

    # Imports are inside the function so the rest of the kit can be tested
    # without Google dependencies installed.
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    credentials_path = Path(credentials_path)
    token_path = Path(token_path)
    token_path.parent.mkdir(parents=True, exist_ok=True)

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), list(scopes))

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        write_private_file(token_path, creds.to_json())
        return creds

    if headless:
        raise RuntimeError(
            f"Missing or invalid Google OAuth token at {token_path}. "
            "Run scripts/bootstrap_google_token.py once on a machine with a browser, "
            "then mount the resulting token.json into the container."
        )

    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), list(scopes))
    creds = flow.run_local_server(port=0)
    write_private_file(token_path, creds.to_json())
    return creds
