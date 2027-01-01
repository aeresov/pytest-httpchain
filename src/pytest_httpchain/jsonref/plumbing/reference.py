"""Reference resolution for JSON files."""

import codecs
import json
import re
from collections.abc import Callable
from functools import reduce
from pathlib import Path
from typing import Any, Self

from deepmerge import STRATEGY_END, Merger

from pytest_httpchain.jsonref.equality import json_equal
from pytest_httpchain.jsonref.exceptions import DuplicateKeyError, FileLoadError, InvalidJSONError, ReferenceResolverError
from pytest_httpchain.jsonref.jsonc import loads_jsonc
from pytest_httpchain.jsonref.plumbing.circular import CircularDependencyTracker
from pytest_httpchain.jsonref.plumbing.path import parse_json_pointer, validate_ref_path

# Predicate over a document position: the tuple of keys and indices from the
# root to a value, composed across file boundaries.
type PositionPredicate = Callable[[tuple[str | int, ...]], bool]

REF_PATTERN = re.compile(r"^(?P<file>[^#]+)?(?:#(?P<pointer>/.*))?$")

REF_KEYS = ("$include", "$merge", "$ref")

# What loading a file can raise besides the resolver's own errors, wrapped into
# a `FileLoadError` holding the file's path, the original as ``__cause__``,
# which consumers classify on. Content the reader itself rejects (bytes that
# are not UTF-8, an integer too long to parse) is already an `InvalidJSONError`
# naming the file, see `_parse_json_rejecting_duplicates`. Deep nesting raises
# RecursionError, which is not a ValueError: from CPython's decoder at
# thousands of levels, and from the resolver's own walk, one frame per level,
# at under a thousand.
_LOAD_ERRORS = (OSError, json.JSONDecodeError, RecursionError)


def _load_error_text(e: BaseException) -> str:
    """Why a load failed. A bare RecursionError does not say it was the nesting."""
    return f"nested too deeply ({e})" if isinstance(e, RecursionError) else str(e)


# A key that reads as one segment of a document position; any other is
# bracketed and quoted. The form the plugin's diagnostics print a location in
# (its ``utils.path_segment``, above this package in the layering).
_PLAIN_KEY = re.compile(r"[\w-]+")


def _position(path: tuple[str | int, ...]) -> str:
    """A document position as a message names it: ``stages[2].request.timeout``,
    ``verify.jmespath["data.id"]``."""
    segments = (f"[{key}]" if isinstance(key, int) else f".{key}" if _PLAIN_KEY.fullmatch(key) else f"[{json.dumps(key)}]" for key in path)
    return "".join(segments).removeprefix(".") or "root"


def _raise_on_conflict(path: tuple[str | int, ...], reference: str, base: Any, nxt: Any) -> Any:
    """Keep equal values, raise on any real conflict: at ``path``, the
    position in the document, between ``reference`` and its siblings.

    Used as both the fallback and the type-conflict strategy, so no-last-wins
    holds for every combination, nulls included. Equality is judged in JSON
    terms (`json_equal`), where Python's ``True == 1`` must not pass as equal,
    at any depth: two lists or objects an atomic position keeps whole are equal
    only if every member is, so ``[true]`` and ``[1]`` conflict.

    The message names the place and the two sides, never the two values:
    either may be a credential, and the plugin's redaction rules are above
    this package in the layering.
    """
    if json_equal(base, nxt):
        return base
    raise ReferenceResolverError(f"Merge conflict at {_position(path)} between {reference} and the keys beside it: a reference adds and never overrides")


def _build_atomic_aware_merger(atomic: PositionPredicate, base_path: tuple[str | int, ...], reference: str) -> Merger:
    """The sibling-merge policy: dicts merge recursively, lists concatenate,
    and any other overlap must be equal. The ``atomic`` positions are treated
    like scalars: two lists or dicts there must be equal or conflict, never
    concatenate or blend.

    ``base_path`` is the reference site's position, since deepmerge's ``path`` is
    relative to the merge root, and ``reference`` the directive as written
    (``$include 'common.json#/login'``), for a conflict to name.

    The merge root itself is exempt. A position is atomic because two whole
    values written for it, a fragment's and a sibling's of some enclosing
    reference, must not blend into a third. A reference written *at* the
    position with siblings beside it (``{"$merge": "common.json#/price",
    "lt": 100}``) is one value composed on purpose, so it merges as anywhere
    else, key by key.
    """

    def raise_on_conflict(config: Any, path: list[Any], base: Any, nxt: Any) -> Any:
        return _raise_on_conflict(base_path + tuple(path), reference, base, nxt)

    def keep_whole_at_atomic(config: Any, path: list[Any], base: Any, nxt: Any) -> Any:
        if path and atomic(base_path + tuple(path)):
            return raise_on_conflict(config, path, base, nxt)
        return STRATEGY_END

    return Merger(
        [(list, [keep_whole_at_atomic, "append"]), (dict, [keep_whole_at_atomic, "merge"])],
        [raise_on_conflict],
        [raise_on_conflict],
    )


def _parse_json_rejecting_duplicates(path: Path) -> Any:
    """Parse a JSON file, comments and trailing commas allowed (`loads_jsonc`),
    rejecting duplicate object keys.

    ``json.loads`` keeps the last one, which in a scenario silently drops a step
    and weakens the test. A ``/*`` never closed is a syntax error, a
    ``JSONDecodeError`` at its position, as any other is.

    ``utf-8-sig`` accepts the byte-order mark Windows editors write. Any other
    content failure short of a syntax error is an `InvalidJSONError` naming
    this file: undecodable bytes and the int-string conversion limit raise plain
    ``ValueError``, which the callers' ``except (OSError, JSONDecodeError)``
    let escape raw. Raised here as a type of its own, it propagates unwrapped
    through those blocks, and the validator can tell it from a reference problem.
    """

    def pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise DuplicateKeyError(f"Duplicate key '{key}' in JSON object in {path}")
            result[key] = value
        return result

    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as e:
        why = str(e)
        if e.start == 0 and e.object[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
            # The decoder's words, "byte 0xff in position 0", name neither
            # the encoding nor the way out.
            why = "it starts with a UTF-16 byte-order mark, so it is UTF-16 text, which Windows PowerShell's '>' writes; save it as UTF-8"
        raise InvalidJSONError(f"{path} is not valid UTF-8: {why}") from e
    try:
        return loads_jsonc(text, object_pairs_hook=pairs_hook)
    except json.JSONDecodeError:
        raise
    except ValueError as e:
        raise InvalidJSONError(f"{path} cannot be parsed: {e}") from e


class ReferenceResolver:
    """Resolves reference directives in a document.

    ``opaque`` marks positions that are not the resolver's to process: those
    subtrees pass through verbatim, directives and all. ``atomic`` marks
    positions whose value is resolved as usual but merges with a sibling as a
    whole, like a scalar. An opaque position merges atomically too.

    ``tracker`` is the cycle tracker a resolver for another document starts
    from (`_create_child_resolver`); a resolver for a file of its own starts
    an empty one.
    """

    def __init__(
        self,
        max_parent_traversal_depth: int,
        root_path: Path | None,
        opaque: PositionPredicate | None,
        atomic: PositionPredicate | None,
        tracker: CircularDependencyTracker | None = None,
    ):
        self.max_parent_traversal_depth = max_parent_traversal_depth
        self.tracker = tracker if tracker is not None else CircularDependencyTracker()
        self.root_path = root_path
        self.opaque = opaque
        self.atomic = atomic

    def resolve_file(self, path: Path) -> dict[str, Any]:
        """Load a JSON file and resolve its references."""
        try:
            data = _parse_json_rejecting_duplicates(path)

            # Derived locally, not stored: mutating self.root_path would validate
            # a second call against the first file's root.
            root_path = self.root_path
            if not root_path:
                root_path = path.parent
                for _ in range(self.max_parent_traversal_depth):
                    parent = root_path.parent
                    if parent == root_path:
                        break
                    root_path = parent

            # Every reference in the document, relative to its directory and
            # sandboxed under root_path.
            return self._resolve_refs(data, path.parent, root_data=data, root_path=root_path, doc_path=())

        except _LOAD_ERRORS as e:
            raise FileLoadError(f"Failed to load JSON from {path}: {_load_error_text(e)}", path) from e

    def _resolve_refs(
        self,
        data: Any,
        current_path: Path,
        root_data: Any,
        root_path: Path,
        doc_path: tuple[str | int, ...],
        ahead: tuple[Any, ...] = (),
    ) -> Any:
        """``data`` with its references resolved, at ``doc_path``, its
        position in the document.

        ``ahead`` holds what the references ``data`` is written beside bring
        to the same position, resolved. A list among them goes ahead of one
        here when the two merge (`_merge_with_siblings`), so an item here is
        counted after its items: the index it has in the document, not the
        one it is written at. Nothing is ahead of a value at a position that
        merges atomically, or below one: kept whole, its lists never
        concatenate."""
        if self.opaque is not None and self.opaque(doc_path):
            return data
        match data:
            case dict() if (ref_key := self._get_ref_key(data)) is not None:
                return self._resolve_single_ref(data, ref_key, current_path, root_data, root_path, doc_path, ahead)
            case dict() if ahead:
                return {
                    key: self._resolve_refs(value, current_path, root_data, root_path, doc_path + (key,), self._ahead_at(ahead, doc_path + (key,))) for key, value in data.items()
                }
            case dict():
                return {key: self._resolve_refs(value, current_path, root_data, root_path, doc_path + (key,)) for key, value in data.items()}
            case list():
                first = sum(len(held) for held in ahead if isinstance(held, list))
                return [self._resolve_refs(item, current_path, root_data, root_path, doc_path + (index,)) for index, item in enumerate(data, first)]
            case _:
                return data

    def _ahead_at(self, ahead: tuple[Any, ...], path: tuple[str | int, ...]) -> tuple[Any, ...]:
        """What the objects in ``ahead`` hold at ``path``, a key of theirs:
        what is ahead of the value written there (see `_resolve_refs`)."""
        if self._merges_atomically(path):
            return ()
        return tuple(held[path[-1]] for held in ahead if isinstance(held, dict) and path[-1] in held)

    def _get_ref_key(self, data: dict[str, Any]) -> str | None:
        """The reference key present in ``data``, or None; several is an error."""
        present = [key for key in REF_KEYS if key in data]
        if len(present) > 1:
            raise ReferenceResolverError(f"Multiple reference directives in one object: {', '.join(present)}")
        return present[0] if present else None

    def _resolve_single_ref(
        self,
        data: dict[str, Any],
        ref_key: str,
        current_path: Path,
        root_data: Any,
        root_path: Path,
        doc_path: tuple[str | int, ...],
        ahead: tuple[Any, ...],
    ) -> Any:
        ref_value = data[ref_key]
        if not isinstance(ref_value, str):
            raise ReferenceResolverError(f"{ref_key} value must be a string, got {type(ref_value).__name__}: {ref_value!r}")
        match = REF_PATTERN.match(ref_value)

        if not match:
            raise ReferenceResolverError(f"Invalid {ref_key} format: {ref_value}")

        file_path = match.group("file")
        pointer = match.group("pointer") or ""

        # The content lands at the reference site, so it resolves at the site's
        # position, not its source's.
        if file_path:
            referenced_data = self._resolve_external_ref(file_path, pointer, current_path, root_path, doc_path, ahead)
        else:
            referenced_data = self._resolve_internal_ref(pointer, current_path, root_data, root_path, doc_path, ahead)

        return self._merge_with_siblings(data, referenced_data, f"{ref_key} {ref_value!r}", current_path, root_data, root_path, doc_path, ahead)

    def _resolve_external_ref(
        self,
        file_path: str,
        pointer: str,
        current_path: Path,
        root_path: Path,
        doc_path: tuple[str | int, ...],
        ahead: tuple[Any, ...],
    ) -> Any:
        resolved_path = validate_ref_path(file_path, current_path, root_path, self.max_parent_traversal_depth)

        self.tracker.check_external_ref(resolved_path, pointer)

        try:
            full_external_data = _parse_json_rejecting_duplicates(resolved_path)
            external_data = self._navigate_pointer(full_external_data, pointer, source=resolved_path) if pointer else full_external_data

            child_resolver = self._create_child_resolver(root_path)
            return child_resolver._resolve_refs(external_data, resolved_path.parent, root_data=full_external_data, root_path=root_path, doc_path=doc_path, ahead=ahead)

        except _LOAD_ERRORS as e:
            raise FileLoadError(f"Failed to load external reference {file_path}: {_load_error_text(e)}", resolved_path) from e
        finally:
            self.tracker.clear_external_ref(resolved_path, pointer)

    def _resolve_internal_ref(
        self,
        pointer: str,
        current_path: Path,
        root_data: Any,
        root_path: Path,
        doc_path: tuple[str | int, ...],
        ahead: tuple[Any, ...],
    ) -> Any:
        self.tracker.check_internal_ref(pointer)

        try:
            referenced_data = self._navigate_pointer(root_data, pointer)
            return self._resolve_refs(referenced_data, current_path, root_data, root_path, doc_path, ahead)
        finally:
            self.tracker.clear_internal_ref(pointer)

    def _navigate_pointer(self, data: Any, pointer: str, source: Path | None = None) -> Any:
        if not pointer:
            return data

        parts = parse_json_pointer(pointer)

        def navigate_step(obj: Any, key: str) -> Any:
            if isinstance(obj, list):
                # RFC 6901 indices are digit-only without leading zeros; int()
                # would accept "-1" and silently index from the wrong end.
                if not (key.isascii() and key.isdigit()):
                    raise ValueError(f"Array index '{key}' is not a valid RFC 6901 index")
                if len(key) > 1 and key.startswith("0"):
                    raise ValueError(f"Array index '{key}' has leading zeros")
                return obj[int(key)]
            return obj[key]

        try:
            return reduce(navigate_step, parts, data)
        except (KeyError, IndexError, ValueError, TypeError) as e:
            where = f" in {source}" if source is not None else ""
            raise ReferenceResolverError(f"Invalid JSON pointer {pointer}{where}: {e}") from e

    def _merge_with_siblings(
        self,
        ref_dict: dict[str, Any],
        referenced_data: Any,
        reference: str,
        current_path: Path,
        root_data: Any,
        root_path: Path,
        doc_path: tuple[str | int, ...],
        ahead: tuple[Any, ...],
    ) -> Any:
        siblings = {k: v for k, v in ref_dict.items() if k not in REF_KEYS}

        if not siblings:
            return referenced_data

        if not isinstance(referenced_data, dict):
            raise ReferenceResolverError("Cannot merge non-dict reference with sibling properties")

        # The referenced lists go ahead of the siblings', behind what was ahead of both.
        resolved_siblings = self._resolve_refs(siblings, current_path, root_data, root_path, doc_path, (*ahead, referenced_data))

        return _build_atomic_aware_merger(self._merges_atomically, doc_path, reference).merge(referenced_data, resolved_siblings)

    def _merges_atomically(self, path: tuple[str | int, ...]) -> bool:
        return (self.opaque is not None and self.opaque(path)) or (self.atomic is not None and self.atomic(path))

    def _create_child_resolver(self, root_path: Path) -> Self:
        """A resolver for another document, inheriting the cycle tracker
        (`CircularDependencyTracker.create_child_tracker`)."""
        return type(self)(self.max_parent_traversal_depth, root_path, opaque=self.opaque, atomic=self.atomic, tracker=self.tracker.create_child_tracker())
