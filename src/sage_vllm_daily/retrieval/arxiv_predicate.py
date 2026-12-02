"""Bounded positive Boolean grammar used by the configured arXiv topics."""

import re

TOKEN = re.compile(r'\s*(\(|\)|AND\b|OR\b|(?:all|ti|abs):(?:"[^"\r\n]+"|[A-Za-z0-9.-]+))')
FIELD = {"all": "all", "ti": "title", "abs": "abstract"}


def predicate_dnf(expression):
    """Translate this preset's positive fielded grammar, rejecting other syntax."""
    tokens, at = [], 0
    while at < len(expression):
        match = TOKEN.match(expression, at)
        if match is None:
            raise ValueError("Unsupported advanced-search predicate")
        tokens.append(match[1])
        at = match.end()
    index = 0

    def atom():
        nonlocal index
        if index >= len(tokens):
            raise ValueError("Incomplete advanced-search predicate")
        token = tokens[index]
        index += 1
        if token == "(":
            value = disjunction()
            if index >= len(tokens) or tokens[index] != ")":
                raise ValueError("Unbalanced advanced-search predicate")
            index += 1
            return value
        if ":" not in token:
            raise ValueError("Expected a fielded search term")
        field, term = token.split(":", 1)
        return [[(FIELD[field], term)]]

    def conjunction():
        nonlocal index
        value = atom()
        while index < len(tokens) and tokens[index] == "AND":
            index += 1
            right = atom()
            if len(value) * len(right) > 128:
                raise ValueError("Advanced-search predicate expansion exceeds its bound")
            value = [left + other for left in value for other in right]
        return value

    def disjunction():
        nonlocal index
        value = conjunction()
        while index < len(tokens) and tokens[index] == "OR":
            index += 1
            value += conjunction()
            if len(value) > 128:
                raise ValueError("Advanced-search predicate expansion exceeds its bound")
        return value

    result = disjunction()
    if index != len(tokens):
        raise ValueError("Unexpected advanced-search predicate suffix")
    return result
