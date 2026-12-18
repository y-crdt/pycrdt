import pytest
from pycrdt import Array, Doc, Map, Text, UndoManager, XmlFragment


@pytest.mark.parametrize("factory", [Array, Map, Text, XmlFragment])
def test_duplicate_shared_type(factory):
    child = factory()
    with pytest.raises(ValueError, match="same .* twice"):
        Array([child, child])
    with pytest.raises(ValueError, match="same .* twice"):
        Map({"a": child, "b": child})
    with pytest.raises(ValueError, match="same .* twice"):
        Doc({"a": child, "b": child})
    assert not child.is_integrated

    first = Array([child])
    second = Map({"child": child})
    doc = Doc({"array": Array(), "map": Map()})
    events = []
    doc.observe(events.append)
    undo = UndoManager(scopes=[doc["array"], doc["map"]])
    with pytest.raises(ValueError, match="same .* twice"):
        doc["array"].extend([first, second])
    with pytest.raises(ValueError, match="same .* twice"):
        doc["map"].update({"a": first, "b": second})
    assert not first.is_integrated
    assert not second.is_integrated
    assert not child.is_integrated
    assert doc["array"].to_py() == []
    assert doc["map"].to_py() == {}
    assert events == []
    assert not undo.can_undo()


@pytest.mark.parametrize("factory", [Array, Map, Text, XmlFragment])
def test_integrated_shared_type_cannot_be_rebound(factory):
    child = factory()
    pending = Map({"child": child})
    owner = Doc({"original": child})
    doc = Doc({"array": Array([0]), "map": Map({"a": 0})})
    events = []
    doc.observe(events.append)

    for insert in (
        lambda: Array([child]),
        lambda: Map({"child": child}),
        lambda: owner.__setitem__("other", child),
        lambda: doc.__setitem__("original", child),
        lambda: doc.__setitem__("pending", pending),
        lambda: doc["array"].extend([1, child]),
        lambda: doc["array"].__setitem__(0, pending),
        lambda: doc["map"].update({"a": 1, "b": pending}),
        lambda: doc["map"].__setitem__("a", child),
    ):
        with pytest.raises(ValueError, match=f"integrated {factory.__name__}"):
            insert()
    assert child.doc is owner
    assert not pending.is_integrated
    assert set(owner.keys()) == {"original"}
    assert set(doc.keys()) == {"array", "map"}
    assert doc["array"].to_py() == [0]
    assert doc["map"].to_py() == {"a": 0}
    assert events == []


def test_root_augmented_assignment():
    doc = Doc({"text": Text("a"), "array": Array([1])})
    doc["text"] += "b"
    doc["array"] += [2]
    assert str(doc["text"]) == "ab"
    assert doc["array"].to_py() == [1, 2]


def test_inserted_array_keeps_original_contents():
    child = Array([1, 2])
    outer = Array()
    doc = Doc({"array": outer})
    outer.append(child)
    with pytest.raises(ValueError, match="integrated Array"):
        outer.append(child)
    child.append(3)
    assert doc["array"].to_py() == [[1, 2, 3]]


def test_plain_values_use_the_same_types_before_and_after_integration():
    value = {"items": (1, b"bytes")}
    array = Array([value])
    mapping = Map({"key": value})
    items = [array.prelim[0], array.to_py()[0], mapping.prelim["key"], mapping.to_py()["key"]]

    doc = Doc({"array": array, "map": mapping})
    items.extend([doc["array"].to_py()[0], doc["map"].to_py()["key"]])
    for item in items:
        assert item == {"items": [1, b"bytes"]}
        assert isinstance(item["items"][0], float)
        assert isinstance(item["items"][1], bytearray)
