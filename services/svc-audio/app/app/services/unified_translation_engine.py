"""DEV101 translation batch state machine.

The orchestration is provider-neutral, does not approve dialogue, and has no
pricing/TTS side effects. The storage protocol must persist successful turns
independently so failed turns do not discard completed work.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Awaitable, Callable, Protocol, Sequence


@dataclass(frozen=True)
class SourceTurn:
    turn_id: str
    speaker: str
    text: str
    gender: str

    @property
    def source_hash(self) -> str:
        return sha256(
            "\x00".join((self.turn_id, self.speaker, self.gender, self.text)).encode()
        ).hexdigest()


@dataclass(frozen=True)
class TurnResult:
    turn_id: str
    source_hash: str
    state: str
    translation: str = ""
    code: str = ""
    attempts: int = 0


class TurnStore(Protocol):
    async def load(self, batch_key: str, turn_id: str) -> TurnResult | None: ...
    async def save(self, batch_key: str, result: TurnResult) -> None: ...


Translator = Callable[[SourceTurn], Awaitable[str]]
Auditor = Callable[[SourceTurn, str], Awaitable[None]]
Repairer = Callable[[SourceTurn, str, str], Awaitable[str]]


class TranslationRejected(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def batch_fingerprint(
    *, owner_id: str, thread_id: str, source_fingerprint: str,
    source_locale: str, target_locale: str, policy_version: str,
) -> str:
    """Bind cache to a specific owner, Director snapshot, locale and policy."""
    if not all((owner_id, thread_id, source_fingerprint, source_locale,
                target_locale, policy_version)):
        raise ValueError("missing_batch_identity")
    return sha256("\x00".join(
        (owner_id, thread_id, source_fingerprint, source_locale,
         target_locale, policy_version)
    ).encode()).hexdigest()


async def translate_batch(
    *, batch_key: str, turns: Sequence[SourceTurn],
    store: TurnStore, translator: Translator, auditor: Auditor,
    repairer: Repairer, max_corrections: int = 2,
) -> list[TurnResult]:
    """Resume successes, recover rejected turns with bounded corrections.

    This function is a single-worker logical operation. Before exposing any
    mutating API, the PostgreSQL adapter MUST enforce an exclusive per-batch
    transaction/lease to prevent concurrent translation or duplicate calls.
    """
    if not 0 <= max_corrections <= 2:
        raise ValueError("invalid_repair_budget")
    if not batch_key or not turns or len(turns) > 12:
        raise ValueError("invalid_batch")
    ids = [item.turn_id for item in turns]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate_turn_id")
    results: list[TurnResult] = []
    for turn in turns:
        if not turn.text.strip() or len(turn.text) > 1000:
            raise ValueError("invalid_source_turn")
        previous = await store.load(batch_key, turn.turn_id)
        if previous and previous.source_hash != turn.source_hash:
            raise TranslationRejected("stale_source_turn")
        if previous and previous.state == "validated":
            results.append(previous)
            continue
        if previous and previous.state in ("needs_review", "edited_pending_approval"):
            # A rejected turn must never be retried on every page reload or
            # background polling cycle. Only a distinct, authorized user
            # retry/edit operation may explicitly move the turn to 'queued'.
            results.append(previous)
            continue

        candidate = ""
        issue = ""
        attempts = 0
        try:
            candidate = await translator(turn)
            for step in range(max_corrections + 1):
                attempts = step + 1
                try:
                    await auditor(turn, candidate)
                except TranslationRejected as error:
                    issue = error.code
                    if step == max_corrections:
                        break
                    candidate = await repairer(turn, candidate, issue)
                else:
                    saved = TurnResult(turn.turn_id, turn.source_hash, "validated",
                                       candidate, attempts=attempts)
                    await store.save(batch_key, saved)
                    results.append(saved)
                    break
            else:
                raise AssertionError("unreachable")
            if results and results[-1].turn_id == turn.turn_id:
                continue
        except (TranslationRejected, TimeoutError) as error:
            issue = error.code if isinstance(error, TranslationRejected) else "provider_timeout"
        rejected = TurnResult(turn.turn_id, turn.source_hash, "needs_review",
                              code=issue or "translation_failed", attempts=attempts or 1)
        await store.save(batch_key, rejected)
        results.append(rejected)
    return results
