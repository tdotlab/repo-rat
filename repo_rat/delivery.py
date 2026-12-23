"""Deliver release judgments to Discord or a local JSON Lines log."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from .models import Judgment
from .state import StoredRelease


_DISCORD_CONTENT_LIMIT = 2_000
_HTTP_TIMEOUT_SECONDS = 30
# Discord allows a webhook only a few posts per second. Wait out short limits
# here; leave long ones to the next poll.
_MAX_RATE_LIMIT_WAITS = 5
_MAX_RATE_LIMIT_WAIT_SECONDS = 30.0


@dataclass(frozen=True)
class DeliveryResult:
    channel: str
    detail: str


class DeliveryRouter:
    """Route one release judgment to Discord, or to the local log without a webhook."""

    def __init__(
        self,
        webhook_url: str | None,
        log_path: Path,
        opener: Callable[..., Any] = urllib.request.urlopen,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._webhook_url = webhook_url
        self._log_path = Path(log_path)
        self._opener = opener
        self._sleep = sleep

    def deliver(self, release: StoredRelease, judgment: Judgment) -> DeliveryResult:
        if not self._webhook_url:
            self._write_local(release, judgment, "local")
            return DeliveryResult(channel="local", detail="written to local log")

        # A failed post raises so the release stays undelivered and is retried
        # on the next poll. Writing it to the local log instead would mark it
        # delivered, and on a throwaway runner that log is gone after the job.
        try:
            self._post_discord(release, judgment)
        except _DiscordStatusError as exc:
            raise DeliveryError(f"Discord returned HTTP {exc.status}") from None
        except urllib.error.HTTPError as exc:
            raise DeliveryError(f"Discord returned HTTP {exc.code}") from None
        except Exception as exc:
            # Never chain the original: it can carry the webhook URL (a secret).
            raise DeliveryError(f"Discord delivery failed ({type(exc).__name__})") from None
        return DeliveryResult(channel="discord", detail="posted to Discord")

    def _post_discord(self, release: StoredRelease, judgment: Judgment) -> None:
        payload = {
            "content": self._discord_content(release, judgment),
            # Release names and notes are written by strangers. Without this,
            # an "@everyone" in one would ping the whole server.
            "allowed_mentions": {"parse": []},
        }
        request = urllib.request.Request(
            self._webhook_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "repo-rat",
            },
            method="POST",
        )
        waits = 0
        while True:
            try:
                self._send(request)
                return
            except urllib.error.HTTPError as exc:
                delay = self._retry_after(exc)
                if delay is None or waits == _MAX_RATE_LIMIT_WAITS:
                    raise
            waits += 1
            self._sleep(delay)

    def _send(self, request: urllib.request.Request) -> None:
        with self._opener(request, timeout=_HTTP_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if not 200 <= status < 300:
                raise _DiscordStatusError(status)

    @staticmethod
    def _retry_after(error: urllib.error.HTTPError) -> float | None:
        """Return how long a 429 asks us to wait, if it is worth waiting."""
        if error.code != 429:
            return None
        try:
            delay = float((error.headers or {}).get("Retry-After", ""))
        except ValueError:
            return None
        return delay if 0 <= delay <= _MAX_RATE_LIMIT_WAIT_SECONDS else None

    @staticmethod
    def _discord_content(release: StoredRelease, judgment: Judgment) -> str:
        heading = f"{release.repository} {release.tag_name} — {release.name}"
        # Cut the heading and summary, never the link.
        suffix = f"\n{release.html_url}"
        available = max(0, _DISCORD_CONTENT_LIMIT - 1 - len(suffix))
        text = f"{heading[:500]}\n{judgment.summary}"
        return text[:available] + suffix

    def _write_local(
        self,
        release: StoredRelease,
        judgment: Judgment,
        delivery: str,
    ) -> None:
        record = {
            "reported_at": datetime.now(timezone.utc).isoformat(),
            "repository": release.repository,
            "tag_name": release.tag_name,
            "release_name": release.name,
            "summary": judgment.summary,
            "reason": judgment.reason,
            "release_url": release.html_url,
            "delivery": delivery,
        }
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._log_path.open("a", encoding="utf-8") as log:
            json.dump(record, log, ensure_ascii=False)
            log.write("\n")


class DeliveryError(RuntimeError):
    """Raised when a configured webhook could not accept a report."""


class _DiscordStatusError(RuntimeError):
    """Internal marker for a Discord response outside the 2xx range."""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status
