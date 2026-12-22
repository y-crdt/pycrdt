from __future__ import annotations

from collections import Counter, deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import partial
from typing import TypeVar, TypeVarTuple, Unpack, cast

from anyio import (
    CancelScope,
    ClosedResourceError,
    EndOfStream,
    Event,
    Lock,
    WouldBlock,
    create_task_group,
    get_current_task,
    to_thread,
)
from anyio.abc import ObjectReceiveStream
from anyio.lowlevel import checkpoint
from anyio.streams.memory import MemoryObjectStreamStatistics

from ._base import BaseType
from ._doc import Doc
from ._pycrdt import Subscription, TransactionEvent
from ._transaction import Transaction

R = TypeVar("R")
Args = TypeVarTuple("Args")


class _UpdateBuffer:
    """One log of pending updates, indexed by sequence number on the event loop."""

    def __init__(self, limit: int | None) -> None:
        if limit is not None and limit <= 0:
            raise ValueError("max_buffer_bytes must be positive")
        self.limit = limit
        self.used = 0
        self.updates: deque[bytes] = deque()
        self.head = self.tail = 0
        self.readers: set[_Cursor] = set()
        self.positions: Counter[int] = Counter()
        self.space: Event | None = None

    def release(self, position: int) -> None:
        # Count cursors at each position to avoid scanning all readers on every read.
        self.positions[position] -= 1
        if self.positions[position]:
            return
        del self.positions[position]
        if position != self.head:
            return
        while self.head < self.tail and self.head not in self.positions:
            self.used -= len(self.updates.popleft())
            self.head += 1
        if self.space is not None:
            self.space.set()

    async def publish(self, update: bytes) -> None:
        size = len(update)
        if self.limit is not None and size > self.limit and self.readers:
            errors = [
                WouldBlock(
                    f"Update of {size} bytes exceeds the {self.limit}-byte buffer "
                    f"for the subscription opened by {reader.subscriber!r}"
                )
                for reader in self.readers
            ]
            raise ExceptionGroup("Observer callback error", errors)

        # The document lock serializes producers. Readers never need that lock.
        while self.readers and self.limit is not None and self.used + size > self.limit:
            self.space = Event()
            try:
                await self.space.wait()
            finally:
                self.space = None

        if self.readers:
            self.updates.append(update)
            self.tail += 1
            self.used += size
            for reader in self.readers:
                reader.wake()


class _Cursor:
    """One subscription, shared by its receiver clones."""

    def __init__(self, buffer: _UpdateBuffer) -> None:
        self.buffer = buffer
        self.position = buffer.tail
        task = get_current_task()
        self.subscriber = task.name or f"task {task.id}"
        self.receivers = 0
        self.waiting = 0
        self.ready: Event | None = None
        buffer.readers.add(self)
        buffer.positions[self.position] += 1

    def wake(self) -> None:
        if self.ready is not None:
            self.ready.set()
            self.ready = None

    def unsubscribe(self) -> None:
        if self in self.buffer.readers:
            self.buffer.readers.remove(self)
            self.buffer.release(self.position)
            self.wake()


class _UpdateReceiver(ObjectReceiveStream[bytes]):
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor
        self._closed = False
        cursor.receivers += 1

    async def receive(self) -> bytes:
        await checkpoint()
        cursor = self._cursor
        while True:
            try:
                return self.receive_nowait()
            except WouldBlock:
                pass
            if cursor.ready is None:
                cursor.ready = Event()
            cursor.waiting += 1
            try:
                await cursor.ready.wait()
            finally:
                cursor.waiting -= 1

    def receive_nowait(self) -> bytes:
        if self._closed:
            raise ClosedResourceError
        cursor = self._cursor
        buffer = cursor.buffer
        if cursor not in buffer.readers:
            raise EndOfStream
        if cursor.position == buffer.tail:
            raise WouldBlock
        position = cursor.position
        update = buffer.updates[position - buffer.head]
        cursor.position += 1
        buffer.positions[cursor.position] += 1
        buffer.release(position)
        return update

    def clone(self) -> _UpdateReceiver:
        if self._closed:
            raise ClosedResourceError
        return _UpdateReceiver(self._cursor)

    def statistics(self) -> MemoryObjectStreamStatistics:
        cursor = self._cursor
        buffer = cursor.buffer
        active = cursor in buffer.readers
        return MemoryObjectStreamStatistics(
            current_buffer_used=buffer.tail - cursor.position if active else 0,
            max_buffer_size=float("inf"),
            open_send_streams=int(active),
            open_receive_streams=cursor.receivers,
            tasks_waiting_send=int(active and buffer.space is not None),
            tasks_waiting_receive=cursor.waiting,
        )

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._cursor.receivers -= 1
            if not self._cursor.receivers:
                self._cursor.unsubscribe()
            else:
                self._cursor.wake()

    async def aclose(self) -> None:
        self.close()


class AsyncDoc:
    """A document with serialized transactions and asynchronous update delivery.

    Use the instance within one event loop. Access the underlying document and
    its shared types only inside synchronous callbacks passed to :meth:`transact`.
    """

    def __init__(
        self, doc: Doc, *, in_thread: bool = True, max_buffer_bytes: int | None = 1024**3
    ) -> None:
        """Take exclusive ownership of an existing document.

        By default transactions run in a worker thread. Set ``in_thread=False`` to run
        them on the event loop. The document must no longer be used directly.
        ``max_buffer_bytes`` limits pending update payloads across all subscriptions
        to 1 GiB by default. Pass None for an unbounded buffer.
        """
        self._lock = Lock()
        self._subscription: Subscription | None = None
        self._buffer = _UpdateBuffer(max_buffer_bytes)
        self._pending_update: bytes | None = None
        self._in_thread = in_thread
        self._doc = doc
        doc._detach_updates = True

    @classmethod
    async def create(
        cls,
        init: dict[str, BaseType] | None = None,
        *,
        client_id: int | None = None,
        skip_gc: bool | None = None,
        guid: str | None = None,
        in_thread: bool = True,
        max_buffer_bytes: int | None = 1024**3,
    ) -> AsyncDoc:
        """Create a document and initialize its root types.

        Set ``in_thread=False`` to run initialization and transactions on the event loop.
        ``max_buffer_bytes`` sets the shared update buffer limit for this document
        (default 1 GiB, None for unbounded). Other arguments match :class:`Doc`.
        """
        create_doc = partial(Doc, init or {}, client_id=client_id, skip_gc=skip_gc, guid=guid)
        doc = await to_thread.run_sync(create_doc) if in_thread else create_doc()
        return cls(doc, in_thread=in_thread, max_buffer_bytes=max_buffer_bytes)

    async def transact(
        self,
        callback: Callable[[Transaction, Unpack[Args]], R],
        *args: Unpack[Args],
        origin: object = None,
    ) -> R:
        """Run ``callback(txn, *args)`` in one transaction and return its result.

        Use ``txn.doc`` to access the document and ``txn.origin`` to read the origin.
        The callback must be synchronous. Avoid returning the underlying document,
        shared types, or objects tied to the transaction.

        Pass a hashable origin to identify the transaction. Nested transactions reuse this one.
        Edits commit even if the callback raises. Update delivery finishes before
        the next transaction can start.
        """

        def transaction() -> R:
            with self._doc.transaction(origin=origin) as txn:
                return callback(txn, *args)

        async def execute() -> R:
            try:
                if self._in_thread:
                    return await to_thread.run_sync(transaction)
                return transaction()
            finally:
                if self._pending_update is not None:
                    update, self._pending_update = self._pending_update, None
                    with CancelScope(shield=True):
                        await self._buffer.publish(update)

        async with self._lock:
            if not self._in_thread:
                return await execute()

            # A direct asyncio Task.cancel() can bypass AnyIO's worker shield.
            # Keep the lock until the worker and delivery have both finished.
            # See https://github.com/agronholm/anyio/pull/1507
            result: R | None = None
            error: BaseException | None = None

            async def run() -> None:
                nonlocal result, error
                try:
                    result = await execute()
                except BaseException as exc:
                    error = exc

            async with create_task_group() as group:
                group.start_soon(run)
            if error is not None:
                raise error
            return cast(R, result)

    async def get_state(self) -> bytes:
        """Return the document's state vector."""
        return await self.transact(lambda txn: txn.doc.get_state())

    async def get_update(self, state: bytes | None = None) -> bytes:
        """Return the update since ``state``, or the complete document update."""
        return await self.transact(lambda txn: txn.doc.get_update(state))

    async def apply_update(self, update: bytes, *, origin: object = None) -> None:
        """Apply a binary update with an optional transaction origin."""
        await self.transact(lambda txn: txn.doc.apply_update(update), origin=origin)

    @asynccontextmanager
    async def updates(self) -> AsyncIterator[_UpdateReceiver]:
        """Subscribe to future binary updates using an async context manager.

        All subscribers share one observer and one byte limit. Each update stays
        buffered until every subscription that received it has read it or closed.
        Clones share a subscription's position. Exiting the context ends the
        subscription for all clones.

        Producers wait for enough buffer space. Consume from a separate task
        because the wait blocks all operations on this document. If an update
        alone exceeds the limit, the producer raises an exception group containing
        one ``anyio.WouldBlock`` per affected subscription. Each error identifies
        the task that opened the subscription, the update size and the byte limit.
        """
        async with self._lock:
            if self._subscription is None:
                self._subscription = self._doc.observe(self._observe_update)
            cursor = _Cursor(self._buffer)
            receiver = _UpdateReceiver(cursor)
        try:
            yield receiver
        finally:
            # Release buffered bytes before waiting for a blocked producer.
            receiver.close()
            cursor.unsubscribe()
            if not self._buffer.readers:
                with CancelScope(shield=True):
                    async with self._lock:
                        if not self._buffer.readers and self._subscription is not None:
                            self._doc.unobserve(self._subscription)
                            self._subscription = None

    def _observe_update(self, event: TransactionEvent) -> None:
        self._pending_update = event.update
