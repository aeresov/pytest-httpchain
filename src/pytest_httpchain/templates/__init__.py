"""The ``{{ expression }}`` engine: simpleeval-backed evaluation of scenario
values, with variables, functions and comprehensions.

    >>> walk({"url": "https://api.example.com/users/{{ user_id }}"}, {"user_id": 123})
    {'url': 'https://api.example.com/users/123'}
"""

from pytest_httpchain.templates.exceptions import NullNameError, TemplatesError, UndefinedNameError
from pytest_httpchain.templates.expressions import (
    TEMPLATE_PATTERN,
    TEMPLATE_PATTERN_ECMA,
    contains_escape,
    escape,
    extract_template_expression,
    find_templates,
    is_complete_template,
    unescape,
)
from pytest_httpchain.templates.substitution import (
    CALL_ONLY_BUILTINS,
    CONTEXT_HELPERS,
    TEMPLATE_BUILTINS,
    call_form,
    contains_template,
    flattened,
    get_max_comprehension_length,
    needs_rendering,
    parse_expression,
    set_max_comprehension_length,
    template_form,
    walk,
    walker,
)

__all__ = [
    "NullNameError",
    "UndefinedNameError",
    "walk",
    "walker",
    "call_form",
    "contains_template",
    "contains_escape",
    "escape",
    "find_templates",
    "flattened",
    "needs_rendering",
    "unescape",
    "parse_expression",
    "template_form",
    "get_max_comprehension_length",
    "set_max_comprehension_length",
    "is_complete_template",
    "extract_template_expression",
    "TEMPLATE_PATTERN",
    "TEMPLATE_PATTERN_ECMA",
    "TEMPLATE_BUILTINS",
    "CONTEXT_HELPERS",
    "CALL_ONLY_BUILTINS",
    "TemplatesError",
]
