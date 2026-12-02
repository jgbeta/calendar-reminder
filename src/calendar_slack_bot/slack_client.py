from __future__ import annotations


class SlackMessenger:
    """Thin Slack Web API wrapper with explicit ok/error checks.

    Errors are raised, not logged: the caller (main._post) logs each failure once.
    """

    def __init__(self, token: str):
        if not token:
            raise ValueError("Slack bot token is required")
        from slack_sdk import WebClient

        self._client = WebClient(token=token)

    def post_message(self, channel: str, text: str) -> dict:
        if not channel:
            raise ValueError("Slack channel/DM id is required")
        data = self._client.chat_postMessage(channel=channel, text=text).data
        if not data.get("ok", False):
            raise RuntimeError(f"Slack chat.postMessage returned ok=false: {data.get('error')}")
        return data
