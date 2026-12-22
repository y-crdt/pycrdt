import asyncio
import threading

import pytest
from anyio import (
    CancelScope,
    ClosedResourceError,
    EndOfStream,
    Event,
    WouldBlock,
    create_task_group,
    fail_after,
    from_thread,
    sleep,
    to_thread,
    wait_all_tasks_blocked,
)
from pycrdt import AsyncDoc, Doc, Text

pytestmark = pytest.mark.anyio


async def test_create_and_synchronize():
    loop_thread = threading.get_ident()
    doc = await AsyncDoc.create({"text": Text("hello")}, client_id=123, guid="async-doc")
    assert await doc.transact(lambda txn: (txn.doc.client_id, txn.doc.guid)) == (
        123,
        "async-doc",
    )
    assert await doc.transact(lambda txn: threading.get_ident()) != loop_thread
    other = await AsyncDoc.create()
    await other.apply_update(await doc.get_update())
    assert await other.get_state() == await doc.get_state()
    assert await other.transact(lambda txn: str(txn.doc.get("text", type=Text))) == "hello"
    state = await other.get_state()

    def append(txn, text):
        txn.doc["text"] += text

    await doc.transact(append, " world")
    await other.apply_update(await doc.get_update(state))
    assert await other.transact(lambda txn: str(txn.doc.get("text", type=Text))) == "hello world"


@pytest.mark.parametrize("in_thread", [True, False])
async def test_transact_commits_once_on_callback_thread(in_thread):
    loop_thread = threading.get_ident()
    commits = []
    inner = Doc({"text": Text()})

    def observe(event):
        commits.append((threading.get_ident(), event.transaction.origin))

    inner["text"].observe(observe)
    doc = AsyncDoc(inner, in_thread=in_thread)

    def edit(txn, suffix):
        assert txn.doc is inner
        assert txn.origin == "local"
        assert txn.doc.transaction() is txn
        txn.doc["text"] += "hello"
        txn.doc["text"] += suffix
        return threading.get_ident()

    async with doc.updates() as updates:
        thread = await doc.transact(edit, " world", origin="local")
        assert (thread != loop_thread) == in_thread
        assert commits == [(thread, "local")]
        assert updates.statistics().current_buffer_used == 1
        replica = await AsyncDoc.create(in_thread=in_thread)
        await replica.apply_update(updates.receive_nowait())
        assert (
            await replica.transact(lambda txn: str(txn.doc.get("text", type=Text))) == "hello world"
        )

        await replica.transact(lambda txn: txn.doc["text"].insert(0, "!"))
        await doc.apply_update(await replica.get_update(), origin="remote")
        assert commits[1][1] == "remote"
        assert updates.receive_nowait()


@pytest.mark.parametrize("in_thread", [True, False])
async def test_wrap_existing_doc_and_errors(in_thread):
    doc = AsyncDoc(Doc({"text": Text()}), in_thread=in_thread)

    def edit(txn):
        with txn.doc.transaction(origin="edit"):
            txn.doc["text"] += "saved"
            raise ValueError("callback failed")

    async with doc.updates() as updates:
        with pytest.raises(ValueError, match="callback failed"):
            await doc.transact(edit, origin="edit")
        assert updates.receive_nowait()
    assert await doc.transact(lambda txn: str(txn.doc["text"])) == "saved"
    with pytest.raises(ValueError, match="Cannot decode update"):
        await doc.apply_update(b"invalid")
    assert await doc.get_state()


async def test_concurrent_calls_are_serialized():
    doc = await AsyncDoc.create({"text": Text()})
    started = Event()
    release = threading.Event()
    order = []

    def first(txn):
        with txn.doc.transaction():
            txn.doc["text"] += "a"
            order.append("first started")
            from_thread.run_sync(started.set)
            assert release.wait(5)
            txn.doc["text"] += "b"
            order.append("first finished")

    def second(txn):
        order.append("second")
        txn.doc["text"] += "c"

    async with create_task_group() as group:
        group.start_soon(doc.transact, first)
        await started.wait()
        group.start_soon(doc.transact, second)
        await wait_all_tasks_blocked()
        assert order == ["first started"]
        release.set()
    assert order == ["first started", "first finished", "second"]
    assert await doc.transact(lambda txn: str(txn.doc["text"])) == "abc"


async def test_cancellation_does_not_abandon_worker():
    doc = await AsyncDoc.create({"text": Text()})
    started = Event()
    release = threading.Event()
    scope = CancelScope()
    finished = Event()

    def edit(txn):
        from_thread.run_sync(started.set)
        assert release.wait(5)
        txn.doc["text"] += "done"

    async def run():
        with scope:
            await doc.transact(edit)
        finished.set()

    async with create_task_group() as group:
        group.start_soon(run)
        await started.wait()
        scope.cancel()
        await wait_all_tasks_blocked()
        assert not finished.is_set()
        release.set()
    assert finished.is_set()
    assert await doc.transact(lambda txn: str(txn.doc["text"])) == "done"


async def test_cancel_waiting_operation():
    doc = await AsyncDoc.create()
    scope = CancelScope()
    finished = Event()

    async def run():
        with scope:
            await doc.transact(lambda txn: pytest.fail("Cancelled callback ran"))
        finished.set()

    await doc._lock.acquire()
    try:
        async with create_task_group() as group:
            group.start_soon(run)
            await wait_all_tasks_blocked()
            scope.cancel()
            await finished.wait()
    finally:
        doc._lock.release()
    assert await doc.get_state() == b"\x00"


@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_asyncio_task_cancel_does_not_abandon_worker():
    doc = await AsyncDoc.create({"text": Text()})
    started = Event()
    release = threading.Event()
    following_started = threading.Event()

    def edit(txn):
        with txn.doc.transaction():
            from_thread.run_sync(started.set)
            assert release.wait(5)
            txn.doc["text"] += "done"

    def read(txn):
        following_started.set()
        return str(txn.doc["text"])

    first = asyncio.create_task(doc.transact(edit))
    await started.wait()
    second = asyncio.create_task(doc.transact(read))
    try:
        first.cancel()
        await wait_all_tasks_blocked()
        first.cancel()
        await wait_all_tasks_blocked()
        assert not first.done()
        assert not following_started.is_set()
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)

    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == "done"


async def test_updates_are_safe_to_consume_and_unsubscribe():
    doc = await AsyncDoc.create({"text": Text()})
    replica = await AsyncDoc.create()
    await replica.apply_update(await doc.get_update())

    def edit(txn):
        with txn.doc.transaction():
            txn.doc["text"] += "hello"
            txn.doc["text"] += " world"

    async with doc.updates() as first, doc.updates() as second:
        assert await doc.transact(lambda txn: len(txn.doc._subscriptions)) == 1
        await doc.transact(edit)
        update = await first.receive()
        assert isinstance(update, bytes)
        assert await second.receive() is update
        # Consume on another worker too: the result is owned bytes, not a borrowed event.
        assert await to_thread.run_sync(bytes, update) == update
        await replica.apply_update(update)
        assert (
            await replica.transact(lambda txn: str(txn.doc.get("text", type=Text))) == "hello world"
        )
    assert await doc.transact(lambda txn: len(txn.doc._subscriptions)) == 0


async def test_updates_cleanup_on_cancellation_and_closed_receiver():
    doc = await AsyncDoc.create({"text": Text()})
    with CancelScope() as scope:
        async with doc.updates() as updates:
            updates.close()
            await doc.transact(lambda txn: txn.doc["text"].insert(0, "hello"))
            scope.cancel()
    assert await doc.transact(lambda txn: len(txn.doc._subscriptions)) == 0
    assert await doc.transact(lambda txn: str(txn.doc["text"])) == "hello"


@pytest.mark.parametrize("max_buffer_bytes", [0, -1])
async def test_updates_rejects_nonpositive_buffer_limit(max_buffer_bytes):
    with pytest.raises(ValueError, match="max_buffer_bytes must be positive"):
        AsyncDoc(Doc(), max_buffer_bytes=max_buffer_bytes)
    with pytest.raises(ValueError, match="max_buffer_bytes must be positive"):
        await AsyncDoc.create(max_buffer_bytes=max_buffer_bytes)


async def test_updates_default_and_unbounded_limits():
    default = await AsyncDoc.create()
    unbounded = AsyncDoc(Doc(), max_buffer_bytes=None)
    assert default._buffer.limit == 1024**3
    assert unbounded._buffer.limit is None


async def test_updates_count_once_and_start_at_subscription():
    doc = await AsyncDoc.create({"text": Text()}, max_buffer_bytes=128)

    async with doc.updates() as slow, doc.updates() as fast:
        await doc.transact(lambda txn: txn.doc["text"].insert(0, "x" * 70))
        first = fast.receive_nowait()
        assert 64 < len(first) <= 128
        assert doc._buffer.used == len(first)
        async with doc.updates() as late:
            with pytest.raises(WouldBlock):
                late.receive_nowait()
            assert slow.receive_nowait() is first
            assert doc._buffer.used == 0
            await doc.transact(lambda txn: txn.doc["text"].insert(0, "y"))
            second = late.receive_nowait()
            assert fast.receive_nowait() is second
            assert doc._buffer.used == len(second)
            assert slow.receive_nowait() is second
            assert doc._buffer.used == 0


async def test_updates_oversized_update_commits_and_stream_recovers():
    doc = await AsyncDoc.create({"text": Text()}, max_buffer_bytes=64)
    async with doc.updates() as updates:
        with pytest.RaisesGroup(WouldBlock, match="Observer callback error"):
            await doc.transact(lambda txn: txn.doc["text"].insert(0, "x" * 64))
        assert updates.statistics().current_buffer_used == 0
        assert await doc.transact(lambda txn: str(txn.doc["text"])) == "x" * 64
        await doc.transact(lambda txn: txn.doc["text"].insert(0, "a"))
        assert updates.receive_nowait()


async def test_oversized_update_reports_each_subscriber():
    doc = await AsyncDoc.create({"text": Text()}, max_buffer_bytes=64)
    done = Event()

    async def subscribe(*, task_status):
        async with doc.updates():
            task_status.started()
            await done.wait()

    async with create_task_group() as tasks:
        await tasks.start(subscribe, name="replica")
        await tasks.start(subscribe, name="logger")
        with pytest.RaisesGroup(WouldBlock, WouldBlock) as exc:
            await doc.transact(lambda txn: txn.doc["text"].insert(0, "x" * 64))
        done.set()
        size = len(await doc.get_update())
        assert {str(error) for error in exc.value.exceptions} == {
            f"Update of {size} bytes exceeds the 64-byte buffer "
            f"for the subscription opened by {name!r}"
            for name in ("replica", "logger")
        }


async def test_updates_waiting_receivers_and_clones():
    doc = await AsyncDoc.create({"text": Text()})
    received = []

    async def read(stream):
        received.append(await stream.receive())

    async with doc.updates() as stream:
        clone = stream.clone()
        async with create_task_group() as tasks:
            tasks.start_soon(read, stream)
            tasks.start_soon(read, clone)
            await wait_all_tasks_blocked()
            assert stream.statistics().tasks_waiting_receive == 2
            for value in ("a", "b"):
                await doc.transact(lambda txn: txn.doc["text"].insert(0, value))
        assert len(set(received)) == 2
        await doc.transact(lambda txn: txn.doc["text"].insert(0, "c"))
    assert doc._buffer.used == 0
    with pytest.raises(EndOfStream):
        await clone.receive()
    await clone.aclose()
    with pytest.raises(ClosedResourceError):
        stream.receive_nowait()
    with pytest.raises(ClosedResourceError):
        stream.clone()


@pytest.mark.parametrize("in_thread", [True, False])
@pytest.mark.parametrize("consume", [True, False])
async def test_updates_backpressure_released_by_receive_or_exit(consume, in_thread):
    doc = await AsyncDoc.create({"text": Text()}, in_thread=in_thread, max_buffer_bytes=128)
    done = Event()

    async def edit():
        await doc.transact(lambda txn: txn.doc["text"].insert(0, "b" * 70))
        done.set()

    with fail_after(5):
        async with doc.updates() as fast, create_task_group() as tasks:
            async with doc.updates() as updates:
                await doc.transact(lambda txn: txn.doc["text"].insert(0, "x"))
                await doc.transact(lambda txn: txn.doc["text"].insert(0, "a" * 70))
                assert fast.receive_nowait()
                assert fast.receive_nowait()
                tasks.start_soon(edit)
                while not updates.statistics().tasks_waiting_send:
                    await sleep(0)
                assert not done.is_set()
                if consume:
                    # The two large updates cannot fit together even after draining "x".
                    assert updates.receive_nowait()
                    await wait_all_tasks_blocked()
                    assert updates.statistics().tasks_waiting_send == 1
                    async with updates.clone() as clone:
                        assert await clone.receive()
                    await done.wait()
                    assert updates.receive_nowait()
            await done.wait()
            assert fast.receive_nowait()
            assert doc._buffer.used == 0
    assert await doc.transact(lambda txn: len(txn.doc._subscriptions)) == 0


async def test_last_subscription_exit_releases_blocked_producer():
    doc = await AsyncDoc.create({"text": Text()}, max_buffer_bytes=128)

    def edit(txn):
        txn.doc["text"] += "a" * 70

    with fail_after(5):
        async with create_task_group() as tasks:
            async with doc.updates() as updates:
                await doc.transact(edit)
                tasks.start_soon(doc.transact, edit)
                while not updates.statistics().tasks_waiting_send:
                    await sleep(0)
    assert doc._buffer.used == 0
    assert not doc._buffer.updates
    assert await doc.transact(lambda txn: len(txn.doc._subscriptions)) == 0
    assert await doc.transact(lambda txn: str(txn.doc["text"])) == "a" * 140
