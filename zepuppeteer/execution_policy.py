"""Validated profile execution limits and explicit manual-intervention signals."""

import asyncio
from dataclasses import dataclass, fields
import math
import re

from .models import NeedsAttention


@dataclass(frozen=True)
class ExecutionPolicy:
    require_vpn: bool = True
    max_attempts: int = 3
    retry_delay_seconds: float = 30
    max_retry_delay_seconds: float = 300
    min_profile_interval_seconds: float = 1
    min_platform_interval_seconds: float = 1
    min_action_interval_seconds: float = 0.5
    vpn_check_interval_seconds: float = 15

    def retry_delay(self, attempts):
        return min(self.max_retry_delay_seconds, self.retry_delay_seconds * 2 ** min(max(0, attempts - 1), 20))


def execution_policy(profile):
    data = profile.settings.get("execution", {})
    allowed = {field.name for field in fields(ExecutionPolicy)}
    if not isinstance(data, dict) or set(data) - allowed:
        raise ValueError("settings.execution contains invalid execution-policy options.")
    for name, value in data.items():
        if name == "require_vpn":
            if type(value) is not bool:
                raise ValueError("settings.execution.require_vpn must be a boolean.")
        elif name == "max_attempts":
            if type(value) is not int or not 1 <= value <= 100:
                raise ValueError("settings.execution.max_attempts must be an integer from 1 to 100.")
        elif type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"settings.execution.{name} must be a finite nonnegative number.")
    policy = ExecutionPolicy(**data)
    if policy.vpn_check_interval_seconds <= 0:
        raise ValueError("settings.execution.vpn_check_interval_seconds must be positive.")
    if policy.max_retry_delay_seconds < policy.retry_delay_seconds:
        raise ValueError("max_retry_delay_seconds must be at least retry_delay_seconds.")
    return policy


class ProfileBlocked(NeedsAttention):
    def __init__(self, message, kind="verification"):
        super().__init__(message)
        self.kind = kind


class ProfileInUse(NeedsAttention):
    """Resource contention should queue work, rather than pause an account."""


_RESTRICTIONS = (
    ("captcha", r"\b(?:re|h)?captcha\b|i[’']m not a robot|verify (?:that )?you(?: are|'re) (?:a )?human|prove you(?: are|'re) (?:a )?human"),
    ("verification", r"verify your identity|confirm it[’']s you|unusual traffic|security (?:check|verification)|two[- ]step verification|(?:complete|account) (?:the )?mfa|\b(?:mfa|2fa) required\b|enter (?:the )?(?:verification|security|one-time) code"),
    ("access", r"access denied|\bhttp\s*403\b|\b403\s+forbidden\b|account (?:is )?(?:suspended|disabled)|you (?:do not|don't) have permission|request access to|access (?:has been )?(?:blocked|restricted)"),
    ("rate_limit", r"(?:http\s*)?\b429\b|too many requests|rate limit(?:ed| exceeded)|temporarily blocked"),
)


def restriction(text):
    for kind, pattern in _RESTRICTIONS:
        if re.search(pattern, text, re.I):
            return ProfileBlocked(text, kind)
    return None


class ActionLimiter:
    """Serialize OS input, enforcing a minimum interval within this worker."""
    def __init__(self, seconds):
        self.seconds = seconds
        self.next_at = 0
        self.lock = asyncio.Lock()

    async def wait(self):
        async with self.lock:
            loop = asyncio.get_running_loop()
            delay = self.next_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            self.next_at = loop.time() + self.seconds

    def completed(self):
        # Anchor the next input to completion too: a slow screenshot/focus or
        # mouse movement must not let the following action immediately catch up.
        self.next_at = asyncio.get_running_loop().time() + self.seconds
