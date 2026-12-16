"""Attribute native cumulative token counts to one Worker turn."""
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock

from openai_codex.models import ThreadTokenUsageUpdatedNotification


TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens")
TokenCounts = tuple[int, int, int]
ZERO_USAGE: TokenCounts = (0, 0, 0)


def _counts(payload: ThreadTokenUsageUpdatedNotification) -> TokenCounts | None:
    total = payload.token_usage.total
    input_tokens, output_tokens, total_tokens = (
        total.input_tokens, total.output_tokens, total.total_tokens,
    )
    if min(input_tokens, output_tokens, total_tokens) < 0:
        return None
    # Codex can publish a synthetic, total-only context window usage value.
    if total_tokens != input_tokens + output_tokens:
        return None
    return input_tokens, output_tokens, total_tokens


@dataclass
class ResumeUsage:
    thread_id: str | None = None
    turn_id: str | None = None
    counts: TokenCounts | None = None


@contextmanager
def observe_resume_usage(codex, thread_id: str | None):
    """Capture an optional pre-turn replay without delaying the resume or fork."""
    snapshot = ResumeUsage()
    # The pinned SDK discards events for prior Turn IDs without subscribers.
    # A resume replay carries such an ID, so a new Turn handle cannot see it.
    # Observe the connection's router briefly, forwarding all notifications.
    try:
        router = codex._client._sync._router
        forward = router.route_notification
        namespace = vars(router)
    except (AttributeError, TypeError):
        yield snapshot
        return
    original = namespace.get("route_notification")
    had_override = "route_notification" in namespace
    lock = Lock()
    observing = True

    def route(notification):
        payload = getattr(notification, "payload", None)
        if isinstance(payload, ThreadTokenUsageUpdatedNotification) and (
            thread_id is None or payload.thread_id == thread_id
        ):
            with lock:
                if observing:
                    snapshot.thread_id = payload.thread_id
                    snapshot.turn_id = payload.turn_id
                    snapshot.counts = _counts(payload)
        forward(notification)

    try:
        router.route_notification = route
    except (AttributeError, TypeError):
        yield snapshot
        return
    try:
        yield snapshot
    finally:
        with lock:
            observing = False
        if had_override:
            router.route_notification = original
        else:
            del router.route_notification


class TurnUsage:
    def __init__(self, baseline: TokenCounts | None):
        self.baseline = baseline
        self.latest = baseline
        self.reported = False

    def observe(self, payload: ThreadTokenUsageUpdatedNotification):
        if self.latest is None:
            return
        counts = _counts(payload)
        if counts is None or any(current < previous for current, previous in zip(counts, self.latest)):
            self.latest = None
            return
        self.latest = counts
        self.reported = True

    def result(self) -> dict[str, int] | None:
        if not self.reported or self.latest is None or self.baseline is None:
            return None
        # An unchanged nonzero snapshot can be a replay or a context refresh.
        if self.latest == self.baseline and self.baseline != ZERO_USAGE:
            return None
        return {
            field: current - previous
            for field, current, previous in zip(TOKEN_FIELDS, self.latest, self.baseline)
        }
