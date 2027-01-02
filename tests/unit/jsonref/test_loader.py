import json
import warnings

import pytest

from pytest_httpchain.jsonref.exceptions import ReferenceResolverError
from pytest_httpchain.jsonref.loader import load_json
from pytest_httpchain.warnings import AmbiguousReferenceWarning


@pytest.mark.parametrize(
    "case_file",
    [
        pytest.param("case_ref_self.json", id="internal"),
        pytest.param("case_ref_sibling.json", id="external"),
        pytest.param("case_ref_child.json", id="external-in-subdir"),
        pytest.param("case_ref_chain.json", id="external-chain-a-b-c"),
    ],
)
def test_ref_replaced_by_target(datadir, case_file):
    assert load_json(datadir / case_file)["target"] == {"value": 42}


@pytest.mark.parametrize("value", ["hello world", 42, 3.14159, True, False, None, [1, 2, 3]])
def test_ref_resolves_to_any_json_value(create_json_file, value):
    file = create_json_file("test.json", {"source": value, "ref": {"$ref": "#/source"}})
    resolved = load_json(file)["ref"]
    assert resolved == value
    assert type(resolved) is type(value)


class TestMerging:
    """Sibling properties merge additively into the referenced dict."""

    def test_siblings_added_to_referenced_dict(self, datadir):
        assert load_json(datadir / "case_merge_sibling.json")["result"] == {"value": 42, "extra_value": 42}

    def test_refs_resolved_inside_siblings(self, datadir):
        assert load_json(datadir / "case_merge_multi.json")["result"] == {
            "first": {"value": 42},
            "second": {"value": 42, "nested": {"extra_value": 42}},
        }

    def test_lists_concatenate_referenced_first(self, datadir):
        assert load_json(datadir / "case_merge_list.json")["result"]["items"] == ["from_sibling", "from_local"]

    def test_empty_referenced_dict_keeps_only_siblings(self, create_json_files):
        files = create_json_files({"empty.json": {}, "main.json": {"data": {"$ref": "empty.json", "extra": "value"}}})
        assert load_json(files["main.json"])["data"] == {"extra": "value"}


class TestSiblingMergePolicy:
    """No last-wins: a sibling may only repeat a value, never replace it. Null
    is a value like any other, and equality is judged in JSON terms, where
    Python's ``True == 1`` must not pass (different types AND values)."""

    @pytest.mark.parametrize(
        ("base", "sibling"),
        [(42, 99), (42, None), (None, 42), (True, 1), (False, 0), (1, True), (0, False)],
    )
    def test_differing_values_conflict(self, create_json_files, base, sibling):
        files = create_json_files({"base.json": {"value": base}, "main.json": {"data": {"$ref": "base.json", "value": sibling}}})
        with pytest.raises(ReferenceResolverError, match=r"^Merge conflict at data\.value between "):
            load_json(files["main.json"])

    @pytest.mark.parametrize("value", [42, None, True])
    def test_equal_values_merge(self, create_json_files, value):
        files = create_json_files({"base.json": {"value": value}, "main.json": {"data": {"$ref": "base.json", "value": value}}})
        assert load_json(files["main.json"])["data"] == {"value": value}

    def test_conflict_names_its_place_in_the_document_and_the_reference(self, create_json_files):
        """Four stages include one fragment and only the third writes a value
        the fragment sets: the message names that stage, by the position in
        the document and not in the merge, the reference the value came by,
        and the rule, which is the first thing an override runs into."""
        stage = {"$include": "frag.json#/login"}
        files = create_json_files(
            {
                "frag.json": {"login": {"request": {"url": "/login", "timeout": 5}}},
                "main.json": {"stages": [stage, stage, {**stage, "request": {"timeout": 10}}, stage]},
            }
        )
        with pytest.raises(ReferenceResolverError) as excinfo:
            load_json(files["main.json"])
        assert str(excinfo.value) == "Merge conflict at stages[2].request.timeout between $include 'frag.json#/login' and the keys beside it: a reference adds and never overrides"

    _CONFLICT = {"$include": "frag.json#/login", "request": {"timeout": 10}}
    _FRAGMENT = {"login": {"request": {"url": "/login", "timeout": 5}}}

    @pytest.mark.parametrize(
        ("files", "position"),
        [
            pytest.param({"base.json": {"stages": [{}, {}]}, "main.json": {"$merge": "base.json", "stages": [_CONFLICT]}}, "stages[2]", id="after-the-items-of-the-reference"),
            pytest.param(
                {"base.json": {"steps": [{}, {}]}, "main.json": {"stages": [{}, {"$merge": "base.json", "steps": [{}, _CONFLICT]}]}},
                "stages[1].steps[3]",
                id="below-a-reference-in-a-list",
            ),
            # The list is written in a fragment, which brings it to the document.
            pytest.param(
                {"base.json": {"stages": [{}, {}]}, "all.json": {"$merge": "base.json", "stages": [_CONFLICT]}, "main.json": {"$merge": "all.json"}},
                "stages[2]",
                id="written-in-a-fragment",
            ),
            # The items beside the reference are themselves brought by one.
            pytest.param(
                {"base.json": {"stages": [{}, {}]}, "more.json": [{}, _CONFLICT], "main.json": {"$merge": "base.json", "stages": {"$include": "more.json"}}},
                "stages[3]",
                id="a-list-a-reference-brings-beside-another",
            ),
            # Or by one into the document itself.
            pytest.param(
                {"base.json": {"stages": [{}, {}]}, "main.json": {"$merge": "base.json", "stages": {"$ref": "#/fragments/more"}, "fragments": {"more": [{}, _CONFLICT]}}},
                "stages[3]",
                id="a-list-a-reference-into-the-document-brings-beside-another",
            ),
            # Two references deep: each one's items go ahead.
            pytest.param(
                {
                    "base.json": {"wrap": {"stages": [{}]}},
                    "mid.json": {"stages": [{}, {}]},
                    "main.json": {"$merge": "base.json", "wrap": {"$merge": "mid.json", "stages": [_CONFLICT]}},
                },
                "wrap.stages[3]",
                id="behind-two-references",
            ),
        ],
    )
    def test_conflict_in_a_list_item_beside_a_reference_names_its_place_in_the_document(self, create_json_files, files, position):
        """A list written beside a reference that brings items of the same
        list goes after them, so its first item is not the document's first.
        Counted as written, the conflict named another stage than the one it
        is in: the place a typo in the same stage is reported at."""
        files = create_json_files({"frag.json": self._FRAGMENT, **files})
        with pytest.raises(ReferenceResolverError) as excinfo:
            load_json(files["main.json"])
        assert (
            str(excinfo.value) == f"Merge conflict at {position}.request.timeout between $include 'frag.json#/login' and the keys beside it: a reference adds and never overrides"
        )

    @pytest.mark.parametrize("atomic", [("wrap", "stages"), ("wrap",)], ids=["the-list", "the-object-holding-it"])
    def test_conflict_in_a_list_kept_whole_counts_its_items_as_written(self, create_json_files, atomic):
        """Two values at an atomic position are kept whole, so their lists
        never concatenate: an item of the one beside the reference stays
        where it is written."""
        files = create_json_files(
            {"frag.json": self._FRAGMENT, "base.json": {"wrap": {"stages": [{}, {}]}}, "main.json": {"$merge": "base.json", "wrap": {"stages": [self._CONFLICT]}}}
        )
        with pytest.raises(ReferenceResolverError, match=r"^Merge conflict at wrap\.stages\[0\]\.request\.timeout between \$include "):
            load_json(files["main.json"], atomic=lambda path: path == atomic)

    def test_conflict_prints_neither_value(self, create_json_files):
        """Either side may be a credential, and the resolver knows no
        redaction rules: the message names the place, never what is there."""
        files = create_json_files(
            {
                "base.json": {"headers": {"Authorization": "Bearer from-the-fragment"}},
                "main.json": {"request": {"$merge": "base.json", "headers": {"Authorization": "Bearer written-here"}}},
            }
        )
        with pytest.raises(ReferenceResolverError) as excinfo:
            load_json(files["main.json"])
        message = str(excinfo.value)
        assert message.startswith("Merge conflict at request.headers.Authorization between $merge 'base.json' and the keys beside it: ")
        assert "Bearer" not in message

    def test_conflict_quotes_a_key_that_is_not_one_path_segment(self, create_json_files):
        """As the validator's locations do: a dotted key read as two segments
        would name a position that does not exist."""
        files = create_json_files({"base.json": {"data.id": 1}, "main.json": {"checks": [{"$ref": "base.json", "data.id": 3}]}})
        with pytest.raises(ReferenceResolverError, match=r'^Merge conflict at checks\[0\]\["data\.id"\] between \$ref \'base\.json\' '):
            load_json(files["main.json"])


class TestSchemaKeyPassthrough:
    """ "$schema" keys are content to the loader — never stripped at any level.

    Stripping here once corrupted a JSON Schema document pulled into a host
    via $include (its dialect declaration vanished). Tolerating "$schema" is
    the consumer's job (pytest-httpchain models drop it during validation).
    """

    def test_schema_key_preserved_in_main_document(self, create_json_file):
        doc = {"$schema": "https://example.test/schema.json", "value": 42}
        assert load_json(create_json_file("main.json", doc)) == doc

    def test_schema_key_preserved_in_included_fragment(self, create_json_files):
        schema = {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object"}
        files = create_json_files({"draft07.schema.json": schema, "main.json": {"verify": {"schema": {"$include": "draft07.schema.json"}}}})
        assert load_json(files["main.json"])["verify"]["schema"] == schema


def test_same_file_referenced_repeatedly_is_not_a_cycle(create_json_files):
    files = create_json_files(
        {
            "shared.json": {"common": "value"},
            "main.json": {
                "first": {"$ref": "shared.json#/common"},
                "second": {"$ref": "shared.json#/common"},
                "third": {"$ref": "shared.json"},
            },
        }
    )
    assert load_json(files["main.json"]) == {"first": "value", "second": "value", "third": {"common": "value"}}


@pytest.mark.parametrize("bom_file", ["main.json", "part.json"], ids=["main-file", "referenced-file"])
def test_utf8_byte_order_mark_is_accepted(tmp_path, bom_file):
    """Editors on Windows write a BOM, which json.loads rejects as invalid JSON."""
    texts = {"main.json": '{"data": {"$include": "part.json"}}', "part.json": '{"name": "café"}'}
    for name, text in texts.items():
        (tmp_path / name).write_text("\ufeff" + text if name == bom_file else text, encoding="utf-8")
    assert load_json(tmp_path / "main.json") == {"data": {"name": "café"}}


class TestJsonc:
    """Every file is read as JSON with comments: the main file and each one
    a reference pulls in, whatever its extension, a BOM before it too."""

    MAIN = """﻿// The scenario
{
    "data": {
        "$include": "part.jsonc#/stage", /* a fragment's */
        "extra": [1, 2,], // merged with the fragment's
    },
    "same": {"$ref": "#/data/extra"},
}
"""
    PART = """{
    /* several
       lines */
    "stage": {"name": "café // not a comment", "extra": [0,],},
}"""

    def test_main_and_referenced_file(self, tmp_path):
        (tmp_path / "main.json").write_text(self.MAIN, encoding="utf-8")
        (tmp_path / "part.jsonc").write_text(self.PART, encoding="utf-8")
        assert load_json(tmp_path / "main.json") == {
            "data": {"name": "café // not a comment", "extra": [0, 1, 2]},
            "same": [1, 2],
        }

    def test_unterminated_comment_in_referenced_file(self, tmp_path):
        """A syntax error of the file it is in, at the comment's opening."""
        (tmp_path / "main.json").write_text('{"data": {"$include": "part.jsonc"}}', encoding="utf-8")
        (tmp_path / "part.jsonc").write_text('{"a": 1}\n/* never closed\n', encoding="utf-8")
        with pytest.raises(ReferenceResolverError, match=r"^Failed to load external reference part\.jsonc: Unterminated comment: line 2 column 1 \(char 9\)$") as excinfo:
            load_json(tmp_path / "main.json")
        assert isinstance(excinfo.value.__cause__, json.JSONDecodeError)


@pytest.mark.parametrize("directive", ["$ref", "$include", "$merge"])
class TestDirectiveAliases:
    """All three spellings ($ref/$include/$merge) must behave identically.

    $include/$merge are preferred (they avoid VS Code JSON Schema conflicts);
    $ref is the legacy spelling. Parametrizing here keeps their coverage even.
    """

    def test_internal_reference(self, create_json_file, directive):
        file = create_json_file("test.json", {"source": {"value": 42}, "target": {directive: "#/source"}})
        assert load_json(file)["target"] == {"value": 42}

    def test_whole_external_file(self, create_json_files, directive):
        files = create_json_files({"external.json": {"data": "from external"}, "test.json": {"imported": {directive: "external.json"}}})
        assert load_json(files["test.json"])["imported"] == {"data": "from external"}

    def test_pointer_into_external_file(self, create_json_files, directive):
        files = create_json_files({"external.json": {"nested": {"value": 99}}, "test.json": {"target": {directive: "external.json#/nested/value"}}})
        assert load_json(files["test.json"])["target"] == 99

    def test_sibling_merge(self, create_json_file, directive):
        file = create_json_file("test.json", {"base": {"a": 1, "b": 2}, "extended": {directive: "#/base", "c": 3}})
        assert load_json(file)["extended"] == {"a": 1, "b": 2, "c": 3}

    def test_inside_array(self, create_json_file, directive):
        file = create_json_file(
            "test.json",
            {"template": {"type": "item"}, "items": [{directive: "#/template"}, {directive: "#/template"}, {"name": "custom"}]},
        )
        assert load_json(file)["items"] == [{"type": "item"}, {"type": "item"}, {"name": "custom"}]

    def test_non_string_value_raises(self, create_json_file, directive):
        """M38: a clean ReferenceResolverError, not a raw TypeError."""
        file = create_json_file("test.json", {"target": {directive: ["#/source"]}})
        with pytest.raises(ReferenceResolverError, match="must be a string"):
            load_json(file)


@pytest.mark.parametrize(
    "directives",
    [("$ref", "$include"), ("$ref", "$merge"), ("$include", "$merge"), ("$ref", "$include", "$merge")],
)
def test_multiple_directives_in_one_object_raise(create_json_files, directives):
    """M37: at most one directive per object — never silently drop the rest."""
    files = create_json_files({"external.json": {"value": 42}, "test.json": {"target": dict.fromkeys(directives, "external.json")}})
    with pytest.raises(ReferenceResolverError, match="Multiple reference directives"):
        load_json(files["test.json"])


class TestTwoCandidateLookup:
    """A relative reference is looked up first against the referencing file's
    directory, then against the root path. When a file exists under both, the
    file-relative one wins and an AmbiguousReferenceWarning is emitted."""

    def test_file_relative_wins_and_warns_when_both_exist(self, tmp_path, create_json_file):
        create_json_file("fragment.json", {"value": "root"})
        create_json_file("sub/fragment.json", {"value": "local"})
        main = create_json_file("sub/main.json", {"data": {"$ref": "fragment.json"}})

        with pytest.warns(AmbiguousReferenceWarning, match="fragment.json"):
            result = load_json(main, root_path=tmp_path)

        assert result["data"] == {"value": "local"}

    @pytest.mark.parametrize(("where", "expected"), [("fragment.json", "root"), ("sub/fragment.json", "local")])
    def test_single_candidate_is_silent(self, tmp_path, create_json_file, where, expected):
        create_json_file(where, {"value": expected})
        main = create_json_file("sub/main.json", {"data": {"$ref": "fragment.json"}})

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            result = load_json(main, root_path=tmp_path)

        assert result["data"] == {"value": expected}


def test_bad_pointer_into_external_file_names_that_file(create_json_files):
    files = create_json_files({"main.json": {"x": {"$ref": "frag.json#/missing"}}, "frag.json": {"other": 1}})
    with pytest.raises(ReferenceResolverError, match=r"Invalid JSON pointer /missing in .*frag\.json"):
        load_json(files["main.json"])
