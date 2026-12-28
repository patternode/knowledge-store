"""The loop guard: when an agent working on one question is going round in circles.

The valves cap how much a question may spend. They do not notice that the spending is pointless: a tool
that fails every time, or a lookup asked for again word for word. Each of those costs a model call that
resends the whole conversation. The guard refuses the call and says why, and the valves stay the limit.

    the same lookup again     refused on its own; its result is already in the conversation
    lookups failing in a row  every lookup is refused once valves.MAX_TOOL_ERRORS have failed together

A lookup that failed may be tried again as it was, since the fault can pass.
"""

from __future__ import annotations

import json

from knowledge_store.answering.domain import valves

REPEATED = ("You have already made this exact call, and its result is above. Use that result, look for something else, "
            "or answer now.")
FAILING = ("The lookups are failing, so do not make another. Answer now from the passages, cells and figures you have, or set "
           "answerable to false and say in gaps that the sources could not be searched.")


def _signature(name: str, args) -> str:
    return name + json.dumps(args, sort_keys=True, default=str)


class LoopGuard:
    def __init__(self) -> None:
        self._seen: set[str] = set()
        self._failed_in_row = 0

    def before(self, name: str, args) -> str:
        """The refusal this call gets, or "" when it may run."""
        if self._failed_in_row >= valves.MAX_TOOL_ERRORS:
            return FAILING
        return REPEATED if args and _signature(name, args) in self._seen else ""

    def after(self, name: str, args, failed: bool) -> None:
        """What a call that ran came back as. A refused call is not reported here."""
        if failed:
            self._failed_in_row += 1
            return
        self._failed_in_row = 0
        self._seen.add(_signature(name, args))
