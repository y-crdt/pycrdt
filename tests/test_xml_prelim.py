import pytest
from pycrdt import Array, Doc, Map, Text, UndoManager, XmlElement, XmlFragment, XmlText


@pytest.mark.parametrize(
    "construct, error",
    [
        (lambda: XmlText(1), TypeError),
        (lambda: XmlText("\ud800"), UnicodeEncodeError),
        (lambda: XmlElement(1), TypeError),
        (lambda: XmlElement("\ud800"), UnicodeEncodeError),
        (lambda: XmlElement("p", {1: "value"}), TypeError),
        (lambda: XmlElement("p", {"good": 1, "bad": [object()]}), TypeError),
        (lambda: XmlElement("p", {"bad": 2**63}), OverflowError),
        (lambda: XmlElement("p", contents=["ok", XmlFragment()]), TypeError),
        (lambda: XmlFragment(["ok", object()]), TypeError),
        (lambda: XmlFragment(["ok", "\ud800"]), UnicodeEncodeError),
    ],
)
def test_invalid_xml_rejected_at_construction(construct, error):
    with pytest.raises(error):
        construct()


def test_xml_copies_plain_values_and_preserves_children():
    data = {"items": [1]}
    text = XmlText("hello")
    element = XmlElement("p", {"data": data}, [text])
    fragment = XmlFragment([element])
    data["items"].append(object())
    _, attrs, children = element.prelim
    attrs[0][1]["items"].append(object())
    attrs.append(("bad", object()))
    assert children[0] is text
    children.append(object())
    assert fragment.prelim[0] is element
    fragment.prelim.append(object())

    doc = Doc()
    doc["root"] = fragment
    assert list(element.attributes) == [("data", {"items": [1]})]
    assert str(text) == "hello"
    assert element.prelim is None
    assert fragment.prelim is None


@pytest.mark.parametrize("node", [XmlText("hello"), XmlElement("b")])
def test_duplicate_nested_child(node):
    parent = XmlElement("p", contents=[node])
    with pytest.raises(ValueError, match="same Xml"):
        XmlFragment([parent, node])
    assert not parent.is_integrated
    assert not node.is_integrated


def test_xml_child_integrated_after_construction():
    child = XmlText("shared")
    parent = XmlElement("p", contents=["first", child])
    fragment = XmlFragment([parent])
    pending = Map({"nested": Array([fragment])})
    text = XmlText("before")
    doc = Doc({"xml": XmlFragment([text, child]), "array": Array(), "map": Map(), "text": Text()})
    events = []
    doc.observe(events.append)
    undo = UndoManager(scopes=[doc["array"], doc["map"], doc["xml"]])
    before = doc.get_state()
    for insert in (
        lambda: doc.__setitem__("new", pending),
        lambda: doc["array"].extend([1, pending]),
        lambda: doc["map"].update({"first": 1, "second": pending}),
        lambda: doc["map"].__setitem__("key", pending),
        lambda: doc["xml"].children.__setitem__(0, parent),
        lambda: text.insert_embed(0, parent),
        lambda: doc["text"].insert_embed(0, pending),
    ):
        with pytest.raises(ValueError, match="integrated XmlText"):
            insert()
        assert "new" not in doc.keys()
        assert doc.get_state() == before
        assert not pending.is_integrated
        assert not fragment.is_integrated
        assert not parent.is_integrated
        assert events == []
        assert not undo.can_undo()


def test_duplicate_child_across_fragments():
    child = XmlElement("p")
    first = XmlFragment([child])
    second = XmlFragment([child])
    with pytest.raises(ValueError, match="same Xml"):
        Doc({"first": first, "second": second})
    doc = Doc({"array": Array(), "map": Map()})
    with pytest.raises(ValueError, match="same Xml"):
        doc["array"].extend([first, second])
    with pytest.raises(ValueError, match="same Xml"):
        doc["map"].update({"a": first, "b": second})
    assert not first.is_integrated
    assert not second.is_integrated
    assert not child.is_integrated
    assert len(doc["array"]) == len(doc["map"]) == 0
