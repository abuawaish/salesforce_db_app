"""Prepare the chatbot's read-only SOQL without changing literal field values."""
import re


_LITERAL = re.compile(r"'(?:\\.|[^'\\])*'", re.DOTALL)
_READ_SIDE_EFFECTS = re.compile(r"\bFOR\s+(?:UPDATE|VIEW|REFERENCE)\b", re.I)
_AGGREGATE = re.compile(r"\b(?:COUNT|COUNT_DISTINCT|AVG|SUM|MIN|MAX)\s*\(", re.I)


def prepare_chat_query(query, default_limit):
    """Return the submitted query, whether we added a limit, and whether it is COUNT()."""
    text = query.strip().removesuffix(";").rstrip()
    if not re.match(r"^SELECT\b", text, re.I):
        raise ValueError("A read-only SELECT query is required.")
    # Mask entire quoted literals at their original offsets. A placeholder other
    # than whitespace also prevents keywords on either side from being joined.
    masked = _LITERAL.sub(lambda m: "~" * len(m[0]), text)
    if "'" in masked:
        raise ValueError("Unterminated quoted value in the SOQL query.")
    if ";" in masked:
        raise ValueError("Only one SOQL statement can be run at a time.")
    if _READ_SIDE_EFFECTS.search(masked):
        raise ValueError("FOR UPDATE / FOR VIEW / FOR REFERENCE clauses are not allowed here.")

    depth = 0
    outer = []
    for char in masked:
        if char == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("Unmatched closing parenthesis in the SOQL query.")
        outer.append(char if depth == 0 else " ")
        if char == "(":
            depth += 1
    if depth:
        raise ValueError("Unclosed parenthesis in the SOQL query.")
    outer = "".join(outer)
    count_only = bool(re.match(r"SELECT\s+COUNT\s*\(\s*\)\s+FROM\b", masked, re.I))
    projection = re.split(r"\bFROM\b", outer, maxsplit=1, flags=re.I)[0]
    if (_AGGREGATE.search(projection) or re.search(r"\bGROUP\s+BY\b", outer, re.I)
            or re.search(r"\bLIMIT\s+\d+", outer, re.I)):
        return text, False, count_only

    offset = re.search(r"\bOFFSET\s+\d+", outer, re.I)
    if offset:
        pos = offset.start()
        return f"{text[:pos].rstrip()} LIMIT {default_limit} {text[pos:]}", True, False
    return f"{text} LIMIT {default_limit}", True, False
