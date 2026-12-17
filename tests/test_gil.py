import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import pytest
from pycrdt import AsyncDoc, Doc, Map, Text, _pycrdt, get_state, get_update, merge_updates

pytestmark = pytest.mark.skipif(
    hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled(),
    reason="These tests verify GIL release and require the GIL to be enabled",
)

# The same values as DETACH_MIN_SIZE and MERGE_DETACH_MIN_COUNT in src/update.rs.
# test_encode_releases_gil_from_threshold uses ENCODE_DETACH_MIN_WORK (16,384).
DETACH_MIN_SIZE = 64 * 1024
MERGE_DETACH_MIN_COUNT = 512


@pytest.fixture(scope="module")
def update() -> bytes:
    doc = Doc()
    map0 = doc.get("map", type=Map)
    with doc.transaction():
        for i in range(100_000):
            map0[str(i)] = i
    return doc.get_update()


def update_of_size(size: int, client_id: int = 1) -> bytes:
    # Small map entries take the longest time per byte to process, so a call on
    # this update does the most work that its size allows.
    # Split the padding across two strings so each length prefix stays two bytes
    # (128 to 16383 bytes per string). Each padding byte then adds one update byte.
    def build(padding: int) -> bytes:
        doc = Doc(client_id=client_id)
        map0 = doc.get("map", type=Map)
        with doc.transaction():
            for i in range(size // 20):
                map0[str(i)] = i
            half, remainder = divmod(padding, 2)
            map0["padding0"] = "x" * half
            map0["padding1"] = "x" * (half + remainder)
        return doc.get_update()

    padding = 2 * 128
    padding += size - len(build(padding))
    assert 2 * 128 <= padding <= 2 * 16383, f"Cannot pad an update to {size} bytes"
    update = build(padding)
    assert len(update) == size
    return update


def probe_during_call(call, timeout: float = 0.5) -> bool:
    # Return True if the worker ran while the native call was running.
    # The worker waits behind a locked gate. Unlike thread.start(), releasing the
    # gate does not release the GIL. With periodic switching disabled, the worker
    # can run only while the native call releases the GIL.
    # Switching is disabled before the worker starts, so that no GIL wait in the
    # worker can end after the default interval and force a switch.
    gate = threading.Lock()
    gate.acquire()
    ready = threading.Event()
    active = False

    def worker():
        ready.set()
        with gate:
            return active

    interval = sys.getswitchinterval()
    sys.setswitchinterval(60)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(worker)
            started = ready.wait(timeout=10)
            active = True
            # Release the gate even if the worker did not start, so that the pool
            # can shut down.
            gate.release()
            try:
                # On a busy machine the worker can get no CPU time during one call,
                # so repeat the call until the worker has run or the timeout ends.
                deadline = time.monotonic() + timeout
                call()
                while not future.done() and time.monotonic() < deadline:
                    call()
            finally:
                active = False
            assert started, "Probe worker failed to start"
            # Propagate worker exceptions into the test, rather than losing them in
            # an unhandled-thread warning. Waiting happens after active is cleared.
            return future.result(timeout=10)
    finally:
        sys.setswitchinterval(interval)


@pytest.mark.parametrize("operation", ["apply", "encode", "merge", "state", "diff"])
def test_releases_gil(update, operation):
    doc = Doc()
    doc.apply_update(update)
    with doc.transaction() as txn:
        # Call the bindings directly so Python transaction setup, commit,
        # callbacks and document destruction cannot satisfy the GIL assertion.
        calls = {
            "apply": partial(doc._doc.apply_update, txn._txn, update, detach=True),
            "encode": partial(doc._doc.get_update, txn._txn, b"\x00", detach=True),
            "merge": partial(_pycrdt.merge_updates, (update, update)),
            "state": partial(_pycrdt.get_state, update),
            "diff": partial(_pycrdt.get_update, update, b"\x00"),
        }
        assert probe_during_call(calls[operation]), "Worker did not run during the native call"


@pytest.mark.parametrize("operation", ["apply", "merge", "state", "diff"])
@pytest.mark.parametrize("size,releases", [(DETACH_MIN_SIZE - 1, False), (DETACH_MIN_SIZE, True)])
def test_releases_gil_from_threshold(operation, size, releases):
    update = update_of_size(size)
    # merge_updates compares the total size of the updates with the threshold.
    half = size // 2
    halves = (update_of_size(half, client_id=1), update_of_size(size - half, client_id=2))
    doc = Doc()
    with doc.transaction() as txn:
        calls = {
            "apply": partial(doc._doc.apply_update, txn._txn, update, detach=True),
            "merge": partial(_pycrdt.merge_updates, halves),
            "state": partial(_pycrdt.get_state, update),
            "diff": partial(_pycrdt.get_update, update, b"\x00"),
        }
        assert probe_during_call(calls[operation]) is releases


@pytest.mark.parametrize(
    "count,releases", [(MERGE_DETACH_MIN_COUNT - 1, False), (MERGE_DETACH_MIN_COUNT, True)]
)
def test_merge_releases_gil_from_count(count, releases):
    doc = Doc()
    text = doc.get("text", type=Text)
    updates = []
    doc.observe(lambda event: updates.append(event.update))
    for _ in range(count):
        text += "x"
    # The updates are far smaller than DETACH_MIN_SIZE, so their number decides.
    assert sum(map(len, updates)) < DETACH_MIN_SIZE // 2
    assert probe_during_call(partial(_pycrdt.merge_updates, tuple(updates))) is releases


# Each map entry is one clock unit. The work is the number of entries missing from
# the remote state, plus one eighth of the entries in the document: 14,563 + 1,820
# and 131,071 // 8 are 16,383, while 14,564 + 1,820 and 131,072 // 8 are 16,384.
@pytest.mark.parametrize(
    "entries,up_to_date,releases",
    [
        (14_563, False, False),
        (14_564, False, True),
        (131_071, True, False),
        (131_072, True, True),
    ],
)
def test_encode_releases_gil_from_threshold(entries, up_to_date, releases):
    doc = Doc()
    map0 = doc.get("map", type=Map)
    with doc.transaction():
        for i in range(entries):
            map0[str(i)] = i
    state = doc.get_state() if up_to_date else b"\x00"
    with doc.transaction() as txn:
        call = partial(doc._doc.get_update, txn._txn, state, detach=True)
        assert probe_during_call(call) is releases


@pytest.mark.anyio
async def test_error_without_gil(update):
    # The truncated update is larger than the threshold, so these calls raise from
    # the code that runs without the GIL. The errors are the same as with the GIL.
    truncated = update[:-1]
    doc = await AsyncDoc.create()
    with pytest.raises(ValueError, match="Cannot decode update"):
        await doc.apply_update(truncated)
    with pytest.raises(ValueError, match="Cannot merge updates"):
        merge_updates(truncated, truncated)
    with pytest.raises(ValueError, match="Cannot encode state vector from update"):
        get_state(truncated)
    with pytest.raises(ValueError, match="Cannot diff updates"):
        get_update(truncated, b"\x00")


def test_plain_doc_keeps_gil(update):
    doc = Doc()
    doc.apply_update(update)
    assert not probe_during_call(partial(doc.apply_update, update))
    assert not probe_during_call(doc.get_update)


@pytest.mark.anyio
async def test_async_doc_releases_gil(update):
    doc = await AsyncDoc.create()

    def apply_and_encode(txn):
        assert probe_during_call(partial(txn.doc.apply_update, update))
        assert probe_during_call(txn.doc.get_update)

    await doc.transact(apply_and_encode)
