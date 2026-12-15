"""Session-scoped directory request coordination (Qt-free).

Owns cache/flights and one waiting target; requests carry session, version
and sequence; expired/superseded responses are stale. Daemon reads invoke
callbacks outside the lock; same-directory normal requests share a read.
"""

from __future__ import annotations

import itertools
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial

from openwopan.wopan.models import WopanItem

LOGGER = logging.getLogger(__name__)

DIRECTORY_CACHE_MAX_ENTRIES = 128
MAX_CONCURRENT_READS = 2
_SESSION_TOKENS = itertools.count(1)

Callback = Callable[["DirectoryResponse"], None]
Pending = tuple[Callback, "DirectoryResponse"]


@dataclass(frozen=True, slots=True)
class DirectoryResponse:
    """Outcome of one directory request (delivered outside the lock)."""

    session: int
    parent_id: str
    seq: int
    items: tuple[WopanItem, ...] = ()
    ok: bool = True
    error: Exception | None = None
    stale: bool = False


@dataclass(slots=True)
class _Waiter:
    seq: int
    on_done: Callback


@dataclass(slots=True)
class _Batch:
    session: int
    parent_id: str
    version: int
    waiters: list[_Waiter] = field(default_factory=list)

    @property
    def key(self) -> tuple[int, str, int]:
        return (self.session, self.parent_id, self.version)


def _start_background_thread(target: Callable[[], None]) -> None:
    """Run one blocking listing on a daemon thread (tests may replace this)."""
    threading.Thread(target=target, daemon=True, name="directory-read").start()


def _stale(batch: _Batch, waiter: _Waiter) -> Pending:
    return (
        waiter.on_done,
        DirectoryResponse(
            batch.session, batch.parent_id, waiter.seq, ok=False, stale=True
        ),
    )


class DirectoryCoordinator:
    """Coordinate cached directory listings with versions and bounded reads."""

    def __init__(self, list_directory: Callable[[str], list[WopanItem]]) -> None:
        self._list_directory = list_directory
        self._lock = threading.Lock()
        self._session = next(_SESSION_TOKENS)
        self._versions: dict[str, int] = {}
        # parent_id -> (version, immutable listing); LRU order is access order.
        self._cache: OrderedDict[str, tuple[int, tuple[WopanItem, ...]]] = OrderedDict()
        self._flights: dict[tuple[int, str, int], _Batch] = {}
        self._waiting: _Batch | None = None
        self._latest_seq = 0

    @property
    def session(self) -> int:
        with self._lock:
            return self._session

    def is_current_session(self, token: int) -> bool:
        """Whether ``token`` is still the active session."""
        with self._lock:
            return token == self._session

    def begin_session(self) -> int:
        """Start a fresh session; old in-flight reads are dropped silently."""
        with self._lock:
            for batch in self._flights.values():
                batch.waiters.clear()
            if self._waiting is not None:
                self._waiting.waiters.clear()
            self._session = next(_SESSION_TOKENS)
            self._versions.clear()
            self._cache.clear()
            self._flights.clear()
            self._waiting = None
            self._latest_seq = 0
            return self._session

    def request(
        self, parent_id: str, *, seq: int, on_done: Callback, force: bool = False
    ) -> None:
        """Request one listing: cache hit, shared read, bounded queue, or flight."""
        with self._lock:
            session = self._session
            self._latest_seq = max(self._latest_seq, seq)
            version = self._versions.get(parent_id, 0)
            if force:
                version += 1
                self._versions[parent_id] = version
                self._cache.pop(parent_id, None)
            waiter = _Waiter(seq, on_done)
            key = (session, parent_id, version)
            response: DirectoryResponse | None = None
            start: _Batch | None = None
            flight = self._flights.get(key)
            if flight is not None:
                flight.waiters.append(waiter)
                cancelled = self._cancel_waiting_locked()
                LOGGER.debug("directory_requests.in_flight_shared parent_id=%s", parent_id)
            elif self._waiting is not None and self._waiting.key == key:
                self._waiting.waiters.append(waiter)
                cancelled = []
                LOGGER.debug("directory_requests.waiting_shared parent_id=%s", parent_id)
            else:
                cancelled = self._cancel_waiting_locked()
                entry = self._cache.get(parent_id)
                if not force and entry is not None and entry[0] == version:
                    self._cache.move_to_end(parent_id)
                    response = DirectoryResponse(session, parent_id, seq, entry[1])
                    LOGGER.debug("directory_requests.cache_hit parent_id=%s", parent_id)
                elif len(self._flights) >= MAX_CONCURRENT_READS:
                    self._waiting = _Batch(session, parent_id, version, [waiter])
                else:
                    start = _Batch(session, parent_id, version, [waiter])
                    self._flights[key] = start
        self._invoke(cancelled)
        if response is not None:
            self._invoke([(on_done, response)])
        elif start is not None:
            _start_background_thread(partial(self._run_flight, start))

    def invalidate(self, directory_ids: Sequence[str]) -> None:
        """Bump versions for the given directories and drop their cache entries."""
        affected = {parent_id for parent_id in directory_ids if parent_id}
        if not affected:
            return
        with self._lock:
            for parent_id in affected:
                self._versions[parent_id] = self._versions.get(parent_id, 0) + 1
                self._cache.pop(parent_id, None)
            callbacks = self._cancel_waiting_locked(affected)
        self._invoke(callbacks)
        LOGGER.debug("directory_requests.invalidated count=%s", len(affected))

    def invalidate_for_mutation(self, parent_ids: Sequence[str]) -> None:
        """Invalidate listings affected by a completed server-side mutation."""
        self.invalidate(parent_ids)

    def invalidate_all(self) -> None:
        """Invalidate every cached or in-flight directory in this session."""
        with self._lock:
            affected = set(self._versions) | set(self._cache)
            affected.update(flight.parent_id for flight in self._flights.values())
            if self._waiting is not None:
                affected.add(self._waiting.parent_id)
            for parent_id in affected:
                self._versions[parent_id] = self._versions.get(parent_id, 0) + 1
            self._cache.clear()
            callbacks = self._cancel_waiting_locked(affected)
        self._invoke(callbacks)
        LOGGER.debug("directory_requests.invalidated_all count=%s", len(affected))

    def peek(self, parent_id: str) -> tuple[WopanItem, ...] | None:
        """Return the confirmed listing for the current version, refreshing LRU."""
        with self._lock:
            entry = self._cache.get(parent_id)
            if entry is None or entry[0] != self._versions.get(parent_id, 0):
                return None
            self._cache.move_to_end(parent_id)
            return entry[1]

    def remember(
        self, parent_id: str, items: Sequence[WopanItem], *, version: int | None = None
    ) -> bool:
        """Store a confirmed listing when its captured version is still current."""
        with self._lock:
            current = self._versions.get(parent_id, 0)
            if version is not None and version != current:
                return False
            self._store_locked(parent_id, current, tuple(items))
            return True

    def version_of(self, parent_id: str) -> int:
        """Current invalidation version of one directory."""
        with self._lock:
            return self._versions.get(parent_id, 0)

    def cached_directories(self) -> tuple[str, ...]:
        """Directory ids with a confirmed listing at the current version."""
        with self._lock:
            return tuple(
                parent_id
                for parent_id, (version, _items) in self._cache.items()
                if version == self._versions.get(parent_id, 0)
            )

    def busy(self, parent_id: str | None = None) -> bool:
        """Whether any (or the given directory's) read is active or waiting."""
        with self._lock:
            if parent_id is None:
                return bool(self._flights) or self._waiting is not None
            if self._waiting is not None and self._waiting.parent_id == parent_id:
                return True
            return any(flight.parent_id == parent_id for flight in self._flights.values())

    def _run_flight(self, flight: _Batch) -> None:
        ok: bool
        error: Exception | None
        items: tuple[WopanItem, ...]
        try:
            loaded = tuple(self._list_directory(flight.parent_id))
        except Exception as exc:  # noqa: BLE001 - reported to waiters as failure
            ok, error, items = False, exc, ()
        else:
            ok, error, items = True, None, loaded
        callbacks: list[Pending] = []
        next_flight: _Batch | None = None
        with self._lock:
            key = flight.key
            if self._flights.get(key) is not flight:
                return
            del self._flights[key]
            valid = (
                flight.session == self._session
                and flight.version == self._versions.get(flight.parent_id, 0)
            )
            if ok and valid:
                self._store_locked(flight.parent_id, flight.version, loaded)
            callbacks = [
                (
                    waiter.on_done,
                    DirectoryResponse(
                        flight.session,
                        flight.parent_id,
                        waiter.seq,
                        items,
                        ok=ok,
                        error=error,
                        stale=(not valid) or waiter.seq < self._latest_seq,
                    ),
                )
                for waiter in flight.waiters
            ]
            waiting = self._waiting
            if waiting is not None and len(self._flights) < MAX_CONCURRENT_READS:
                self._waiting = None
                next_flight = _Batch(
                    waiting.session, waiting.parent_id, waiting.version, waiting.waiters
                )
                self._flights[waiting.key] = next_flight
        self._invoke(callbacks)
        if next_flight is not None and self.is_current_session(next_flight.session):
            _start_background_thread(partial(self._run_flight, next_flight))

    def _store_locked(self, parent_id: str, version: int, items: tuple[WopanItem, ...]) -> None:
        self._cache[parent_id] = (version, items)
        self._cache.move_to_end(parent_id)
        while len(self._cache) > DIRECTORY_CACHE_MAX_ENTRIES:
            self._cache.popitem(last=False)

    def _cancel_waiting_locked(self, affected: set[str] | None = None) -> list[Pending]:
        waiting = self._waiting
        if waiting is None or (affected is not None and waiting.parent_id not in affected):
            return []
        self._waiting = None
        return [_stale(waiting, waiter) for waiter in waiting.waiters]

    def _invoke(self, callbacks: list[Pending]) -> None:
        for callback, response in callbacks:
            if not self.is_current_session(response.session):
                continue
            try:
                callback(response)
            except Exception:  # noqa: BLE001 - a waiter must not break the flight
                LOGGER.exception("directory_requests.callback_failed")
