## Quickstart

Pycrdt offers the following shared data types:

- `Text`: a type similar to a `str`.
- `Array`: a type similar to a `list`.
- `Map`: a type similar to a `dict`.
- `XmlFragment`: a collection of XML nodes.
- `XmlElement`: an XML node.
- `XmlText`: an XML text node.

For the XML shared types, see the [API reference](api_reference.md).
The rest of this section will only refer to `Text`, `Array` and `Map` shared types.

You can initialize them with their Python built-in counterparts:

```py
from pycrdt import Text, Array, Map

text0 = Text("Hello")
array0 = Array([0, "foo"])
map0 = Map({"key0": "value0"})
```

But they are pretty useless on their own. They are just placeholders waiting to be inserted in a shared document. Only then do they really become useful:

```py
from pycrdt import Doc

doc = Doc()
doc["text0"] = text0
doc["array0"] = array0
doc["map0"] = map0
```

Now you can operate on them as you would expect, for instance:

```py
text0 += ", World!"
array0.append("bar")
map0["key1"] = "value1"
```

Note that an `Array` and a `Map` can hold other shared data types:

```py
map1 = Map({"baz": 1})
array1 = Array([5, 6, 7])

array0.append(map1)
map0["key2"] = array1
```

Every change to `doc` (a modified/added/deleted value) will generate an update in the form of a binary encoded data.
You can listen to these updates and send them on the wire, so that they can be applied to a remote document.

You can also listen to changes on the individual shared data types (`text0`, `array1`, etc.) by registering callbacks,
that will be called with the change event(s), so that your application can react to data changes.

We say that `text0`, `array0` and `map0` are root types of `doc`.
When they got inserted into `doc`, we gave them a name. For instance, `text0` was inserted under `"text0"`.
This is how a remote document will retrieve the root types of the document, after applying the received updates:

```py
update = doc.get_update()

# the (binary) update could travel on the wire to a remote machine:

remote_doc = Doc()
remote_doc.apply_update(update)

remote_doc["text0"] = text0 = Text()
remote_doc["array0"] = array0 = Array()
remote_doc["map0"] = map0 = Map()
```

You could say that there is nothing fancy here, it's just about encoding data changes so that they can be applied on another object.
But this is where the magic of CRDTs comes into play.
Their algorithm ensures that if some changes are done concurrently on different objects representing the same data (for instance on different machines), applying the changes will lead to the same data on all objects. Without such algorithms, this property doesn't hold due to the fact that changes depend on the order in which they are applied, and that they take time to travel on the wire.

The most common example is inserting a different character on a text editor on two machines.
Say we start with a blank page on both editors, and the user on machine A inserts "a" at the same time the user on machine B inserts "b".
After receiving the other user's update, if no special care is taken, machine A will show "ba" and machine B will show "ab".
In other words, their document states will diverge, and thus users won't collaborate on the same document anymore.
CRDTs ensure that documents don't diverge, their shared documents will eventually have the same state. It will arbitrary be "ab" or "ba", but it will be the same on both machines.

## Transactions

Every change to a shared data happens in a document transaction, and there can only be one transaction at a time. Pycrdt offers two methods for creating transactions:

- `doc.transaction()`: used with a context manager or an async context manager, this will create a new transaction if there is no current one, or use the current transaction. This method will never block, and should be used most of the time.
- `doc.new_transaction()`: used with a context manager or an async context manager, this will always try to create a new transaction. This method can block, waiting for a transaction to be released.

### Non-blocking transactions

#### Synchronous context manager

When no current transaction exists, an implicit transaction is created:

```py
doc = Doc()
text = doc.get("text", type=Text)
text += "This change creates an implicit transaction"
```

Grouping multiple changes in a single transaction makes them atomic: they will appear as done simultaneously rather than sequentially.
For performances, it is always better to try and group multiple changes in a single transaction.

```py
with doc.transaction():
    text0 += ", World!"
    array0.append("bar")
    map0["key1"] = "value1"
```

Transactions can be nested: when a transaction is created inside another one, changes will be made in the outer transaction.
In the following example, all changes are made in transaction `t0`.
The transaction's `doc` property gives you access to the original document.

```py
with doc.transaction() as t0:
    assert t0.doc is doc
    text0 += ", World!"
    with doc.transaction() as t1:
        array0.append("bar")
        with doc.transaction() as t2:
            map0["key1"] = "value1"
```

#### Asynchronous context manager

Transactions created with an async context manager allow to register async callbacks when [observing document changes](#document-events). This makes
it possible to apply back-pressure on document changes. With just synchronous callbacks, lots of document changes could be done
without giving a chance to the event loop to send them over the wire, for instance. In the following example, the async context manager
will not exit until the async callback is done:

```py
async def async_callback(event):
    await send(event.update)


doc.observe(async_callback)

async with doc.transaction():
    ...
```

Note that registering an async callback and creating a transaction with a synchronous context manager will result in an error.
Also, it is not possible to have a nested async transaction while the root transaction is synchronous.

### Blocking transactions

#### Multithreading

When used with a (non-async) context manager, the `new_transaction()` method will block the current thread waiting to acquire a transaction, with an optional timeout:

```py
from threading import Thread
from pycrdt import Doc

doc = Doc(allow_multithreading=True)


def create_new_transaction():
    with doc.new_transaction(timeout=3):
        ...


t0 = Thread(target=create_new_transaction)
t1 = Thread(target=create_new_transaction)
t0.start()
t1.start()
t0.join()
t1.join()
```

#### Asynchronous programming

When used with an async context manager, the `new_transaction()` method will yield to the event loop until a transaction is acquired:

```py
from anyio import create_task_group, run
from pycrdt import Doc

doc = Doc()


async def create_new_transaction():
    async with doc.new_transaction(timeout=3):
        ...


async def main():
    async with create_task_group() as tg:
        tg.start_soon(create_new_transaction)
        tg.start_soon(create_new_transaction)


run(main)
```

## Events

### Shared data events

Changes to shared data can be observed in order to react on them. For instance, if a character is inserted in a `Text` data,
a text editor should insert the character in the text shown to the user. This is done by registering callbacks.

```py
from pycrdt import TextEvent


def handle_changes(event: TextEvent):
    # process the event
    ...


text0_subscription_id = text0.observe(handle_changes)
```

The subscription ID can be used to unregister the callback later.

```py
text0.unobserve(text0_subscription_id)
```

For container data types like `Array` and `Map`, it can be useful to observe changes that are deeply nested in the hierarchy.
For instance, you may want to observe all changes that happen in `array0`, including changes in `map1`:

```yaml
array0:
  - 0
  - "foo"
  - "bar"
  - map1:
    "baz": 1
```

Using the `observe` method will only notify for changes happening at the top-level of the container, for instance when the value
at index 2 is deleted, but not for changes happening in `map1`. Use the `observe_deep` method instead, with a callback that accepts
a list of events.

```py
from pycrdt import ArrayEvent


def handle_deep_changes(events: list[ArrayEvent]):
    # process the events
    ...


array0_subscription_id = array0.observe_deep(handle_deep_changes)
```

Unregistering the callback is done with the same `unobserve` method.

Observers remain registered until you call `unobserve(subscription)` or the document is
garbage-collected.

When working in an asynchronous environment, one can iterate over the shared data events, instead of registering a callback:

```py
async def main():
    async with text0.events() as events:
        async for event in events:
            # process the event
```

### Document events

Observing changes made to a document is mostly meant to send the changes to another document, usually over the wire to a remote machine.
Changes can be serialized to binary by getting the event's `update`:

```py
from pycrdt import TransactionEvent


def handle_doc_changes(event: TransactionEvent):
    update: bytes = event.update
    # send binary update on the wire


doc.observe(handle_doc_changes)
```

Changes can be applied to a remote document at the other end of the wire:

```py
# receive binary update from e.g. a WebSocket
update: bytes

remote_doc.apply_update(update)
```

When working in an asynchronous environment, one can iterate over the document events, instead of registering a callback:

```py
async def main():
    async with doc.events() as events:
        async for event in events:
            update: bytes = event.update
            # send binary update on the wire
```

## Undo manager

An undo manager allows to undo/redo changes to a set of shared types belonging to a document:

```py
from pycrdt import Doc, Text, UndoManager

doc = Doc()

text = doc.get("text", type=Text)
text += "Hello"

undo_manager = UndoManager(scopes=[text])

text += ", World!"
print(str(text))
# prints: "Hello, World!"

undo_manager.undo()
print(str(text))
# prints: "Hello"

undo_manager.redo()
print(str(text))
# prints: "Hello, World!"
```

Undoing a change doesn't remove the change from the document's history, but applies a change that is the opposite of the previous change.

## Type annotations

`Array`, `Map` and `Doc` can be type-annotated for static type analysis. For instance, here is how to declare a `Doc` where all root types are `Array`s of `int`s:

```py
from pycrdt import Array, Doc

doc = Doc[Array[int]]()
array0 = doc.get("array0", type=Array[int])
array0.append(0)
array0.append(
    "foo"
)  # error: Argument 1 to "append" of "Array" has incompatible type "str"; expected "int"
array1 = doc.get(
    "array1", type=Array[str]
)  # error: Argument "type" to "get" of "Doc" has incompatible type "type[pycrdt._array.Array[Any]]"; expected "type[pycrdt._array.Array[int]]"
```

Trying to append a `str` to an `Array[int]` will result in a type check error. Likewise if trying to get a root type of `Array[str]` from the `Doc[Array[int]]`.

Like an `Array`, a `Map` can be declared as uniform, i.e. with values of the same type. For instance, if declared as `Map[int]`, then all values will be of type `int`. Likewise for a `Doc`: a `Doc[Map[int]]` will have root values of type `Map[int]`.

But if one wants to associate types with specific keys, a `TypedMap` can be used instead of a `Map`, and a `TypedDoc` can be used instead of a `Doc`:

```py
from pycrdt import Array, Text, TypedDoc, TypedMap


class MyMap(TypedMap):
    name: str
    toggle: bool
    nested: Array[bool]


class MyDoc(TypedDoc):
    map0: MyMap
    array0: Array[int]
    text0: Text


doc = MyDoc()

doc.map0.name = "foo"
doc.map0.toggle = False
doc.map0.toggle = 3  # error: Incompatible types in assignment (expression has type "int", variable has type "bool")  [assignment]
doc.array0 = Array([1, 2, 3])
doc.map0.nested = Array(
    [4]
)  # error: List item 0 has incompatible type "int"; expected "bool"  [list-item]
doc.map0.nested = Array([False, True])
v0: str = doc.map0.name
v1: str = doc.map0.toggle  # error: Incompatible types in assignment (expression has type "bool", variable has type "str")  [assignment]
v2: bool = doc.map0.toggle
doc.map0.wrong_key0  # error: "MyMap" has no attribute "wrong_key0"  [attr-defined]
```

`TypedMap` and `TypedDoc` are special container types, i.e. they are not subclasses of `Map` and `Doc`, respectively. Instead, they *have* a `Map` and a `Doc`, respectively. Those can be accessed with the `_` property:

```py
from pycrdt import Doc, Map

untyped_doc: Doc = doc._
untyped_map: Map = doc.map0._
```

## Asynchronous documents

`AsyncDoc` is primarily designed to offload document operations to a worker
thread so the event loop can keep processing other tasks during expensive
operations such as applying or encoding large updates.

Use `await AsyncDoc.create(...)` to create a new `Doc` and initialize it on a
worker thread by default. If you already have a `Doc`, wrap it synchronously
with `AsyncDoc(existing_doc)`. The wrapper takes exclusive ownership, so
access the original document and its shared types only through `AsyncDoc`.

`AsyncDoc.transact()` passes the active `Transaction` to a synchronous callback,
followed by any positional arguments you supply. Use `txn.doc` to access the
document and `txn.origin` to read the origin passed to `transact()`.
By default, the callback, commit and update encoding all run on the worker
thread. Each call waits for the previous transaction on the same document
and its update delivery to finish. Pass `in_thread=False` to either constructor
to run transactions on the event loop. With `AsyncDoc.create()`, this also
runs initialization on the event loop.

```py
from pycrdt import AsyncDoc, Text

doc = await AsyncDoc.create({"text": Text("Hello")})


def edit(txn, suffix):
    txn.doc["text"] += suffix
    return str(txn.doc["text"])


text = await doc.transact(edit, ", World", origin="edit")

# Send the replica only the changes it is missing.
replica = await AsyncDoc.create({"text": Text()})
state = await replica.get_state()
update = await doc.get_update(state)
await replica.apply_update(update)
assert await replica.transact(lambda txn: str(txn.doc["text"])) == "Hello, World"
```

Subscribe before making changes to receive the binary update for each transaction.
The edit below produces the update returned by `receive()`.

```py
async with doc.updates() as updates:
    await doc.transact(edit, "!")
    update = await updates.receive()
    await replica.apply_update(update)
    assert await replica.transact(lambda txn: str(txn.doc["text"])) == "Hello, World!"
```

All subscriptions on an `AsyncDoc` share one buffer. Each subscription starts
with the next update and reads at its own pace. The buffer stores each update
once and releases it when every subscription that was open at the time has
read it or closed.

`updates.clone()` creates another receiver for the same subscription. Each
update goes to only one receiver in that subscription. If each consumer needs
every update, open a separate `doc.updates()` subscription for each one.

Pass `max_buffer_bytes` to `AsyncDoc.create()` or `AsyncDoc(existing_doc, ...)`
to limit the total size of buffered update payloads for that document.
The default is 1 GiB. Pass `max_buffer_bytes=None` for an unbounded buffer.

If the next update would exceed the limit, the producer waits until enough
space is available. The following example sets a limit of 1 MiB and runs
the producer in a separate task.

```py
from anyio import create_task_group

doc = await AsyncDoc.create({"text": Text("Hello")}, max_buffer_bytes=1024 * 1024)
async with doc.updates() as updates:
    async with create_task_group() as tg:
        tg.start_soon(doc.transact, edit, "!")
        update = await updates.receive()
```

A slow subscriber can delay all transactions on the same document. Consume
updates in a separate task that can receive without accessing the document.
Close subscriptions when you no longer need them to release unread updates.

If a single update exceeds the entire limit, the edit still commits and all
active subscriptions miss the update. The producer raises an `ExceptionGroup`
with one `anyio.WouldBlock` per subscription. Each error reports the update
size, the buffer limit and the name of the task that opened the subscription.
The streams stay open, so resynchronize any replicas that depend on them.

Access the underlying `Doc` and its shared types only inside `transact` callbacks.
Edits commit even when the callback raises. Pass `origin=` to `transact()` or
`apply_update()` to identify the source of a change.
`apply_update()` releases the GIL for large updates based on the size in bytes.
`get_update()` uses CRDT clock units to estimate encoding work. A large string
stored in a single map entry counts as one clock unit, so a large encoded update
can still be produced with the GIL held.
