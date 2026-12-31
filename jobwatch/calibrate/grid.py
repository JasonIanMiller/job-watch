"""The 13-setup grid. Pinned full model IDs, never aliases.

To test other models or efforts, edit SETUPS. The order is cheapest model first,
which is the order a resumed run works in.
"""

from __future__ import annotations

from dataclasses import dataclass

HAIKU, SONNET, OPUS = "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"


@dataclass(frozen=True)
class Setup:
    model: str
    effort: str

    @property
    def id(self) -> str:
        return f"{self.model.split('-')[1]}-{self.effort}"


SETUPS: tuple[Setup, ...] = tuple(
    [Setup(HAIKU, e) for e in ("low", "medium", "high", "xhigh", "max")]
    + [Setup(SONNET, e) for e in ("low", "medium", "high", "xhigh")]
    + [Setup(OPUS, e) for e in ("low", "medium", "high", "xhigh")])


def by_id(setup_id: str) -> Setup:
    for setup in SETUPS:
        if setup.id == setup_id:
            return setup
    raise KeyError(setup_id)
