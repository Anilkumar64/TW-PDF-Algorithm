"""Describe a malformed member without including customer-supplied values."""

from bisect import bisect_right
import json
import re

from adapters.salesforce_application import APPLICATION
from core.kfs_product import PRODUCT
from services.errors import ErrorDetail

# The decoder has already checked the prefix. Tokenize only that prefix so
# punctuation or escaped quotes inside completed strings cannot look like keys.
# A raw newline cannot occur inside a JSON string. End a broken token there
# so the opening quote of the next field is never consumed as its closing quote.
TOKEN = re.compile(
    r'"(?:[^"\\\r\n]++|\\[^\r\n])*(?:"|(?P<unterminated>(?=[\r\n]|$)))'
    r'|[{}\[\],:]|[^\s"{}\[\],:]++'
)
BOOLEAN = {"panAvailable", "hasCoApplicant", "personWithDisability",
           "form60OrForm97Applicable", "accepted", "mandatory", "submitted",
           "sameAsCurrentAddress"}
TEXT = {"panNumber", "alternateIdNumber", "alternateIdType", "firstName",
        "middleName", "lastName", "fullName", "requestId", "language"}
NUMBER = {"interestRate", "loanAmount", "vehicleCost", "monthlyIncome",
          "totalInstallments", "installmentNumber", "principalAmount",
          "interestAmount", "installmentAmount", "openingPrincipal"}
KNOWN = BOOLEAN | TEXT | NUMBER | {
    "coApplicant", "identityDetails", "disabilityDetails", "requestMetadata",
    "repaymentSchedule", "installments", "references", "assets", "documents",
    *PRODUCT.repayment_fields.values(),
}
for path in (*APPLICATION.values(), *PRODUCT.fields.values()):
    KNOWN.update(path.split("."))


def value_path(error):
    """Reconstruct the field path leading to a JSON decoding failure."""
    stack = []
    for token in TOKEN.finditer(error.doc, 0, error.pos):
        part = token[0]
        if part in ("{", "["):
            stack.append([part, None if part == "{" else 0, False])
        elif part in ("}", "]"):
            stack.pop()
        elif stack:
            frame = stack[-1]
            if part == ",":
                frame[1] = frame[1] + 1 if frame[0] == "[" else None
                frame[2] = False
            elif part == ":":
                frame[2] = True
            elif frame[0] == "{" and frame[1] is None and part.startswith('"'):
                key = json.loads(part)
                frame[1] = key if key in KNOWN else "?"
    if not stack or (stack[-1][0] == "{" and not stack[-1][2]):
        return None, None
    path = ""
    for _, key, _ in stack:
        if isinstance(key, int):
            path += f"[{key}]"
        elif key is None or key == "?":
            return None, None
        else:
            path += ("." if path else "") + key
    return path, stack[-1][1]


def syntax_message(error):
    """Describe a syntax error using the parser position and available field context."""
    location = f"line {error.lineno}, column {error.colno}"
    if error.msg == "Expecting value":
        path, key = value_path(error)
        if path:
            token = error.doc[error.pos:error.pos + 1]
            received = "no value supplied" if token in ("", ",", "}", "]") else "an invalid JSON token"
            literal = re.compile(r"(True|False|None)(?=[,}\]\s]|$)").match(error.doc, error.pos)
            if literal:
                received = f"{literal[0]} (invalid JSON token)"
            return member_message(path, key, received, error.lineno, error.colno,
                                  "MISSING_VALUE" if received == "no value supplied" else "INVALID_TOKEN")
    return ErrorDetail(f"Invalid JSON at {location}. {error.msg}.", "INVALID_JSON",
                       line=error.lineno, column=error.colno)


def member_message(path, key, received, line, column, code):
    """Report the expected and received value categories for a malformed member."""
    expected = "a JSON value"
    if key in BOOLEAN:
        expected = "true or false"
    elif key in TEXT:
        expected = "a quoted string or null"
    elif key in NUMBER:
        expected = "a number"
    return ErrorDetail(f"{path} expected {expected}, got {received} (line {line}, column {column}).",
                       code, path, line, column)


def recover_members(doc):
    """Build a diagnostic-only copy for unambiguous missing or invalid member values."""
    lines = [0, *(match.end() for match in re.finditer("\n", doc))]
    stack = []
    pieces, messages = [], []
    previous, end, copied = None, 0, 0
    for match in TOKEN.finditer(doc):
        if doc[end:match.start()].strip():
            break  # A malformed string makes subsequent token boundaries unreliable.
        token = match[0]
        end = match.end()
        if (stack and stack[-1][0] == "{" and token.startswith('"')
                and previous not in (None, "{", "[", ":", ",")
                and re.compile(r"\s*:").match(doc, end)):
            pos = match.start()
            line = bisect_right(lines, pos)
            column = pos - lines[line-1] + 1
            messages.append(ErrorDetail(f"Expected a comma between object fields at line {line}, "
                                        f"column {column}.", "MISSING_COMMA", line=line, column=column))
            pieces.extend((doc[copied:pos], ","))
            copied = pos
            stack[-1][1] = None
        if previous == ":" and stack and stack[-1][0] == "{":
            missing = token in (",", "}")
            invalid = token in ("True", "False", "None")
            broken_string = match.lastgroup == "unterminated"
            bare_word = (token not in ("true", "false", "null", "NaN", "Infinity")
                         and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", token))
            if missing or invalid or broken_string or bare_word:
                pos = match.start()
                line = bisect_right(lines, pos)
                path = ""
                for _, key in stack:
                    if isinstance(key, int):
                        path += f"[{key}]"
                    else:
                        path += ("." if path else "") + (key or "field")
                replacement = "null"
                if missing:
                    code = "MISSING_VALUE"
                    received = "no value supplied"
                elif invalid:
                    code = "INVALID_TOKEN"
                    received = f"{token} (invalid JSON token)"
                    replacement = {"True": "true", "False": "false", "None": "null"}[token]
                elif broken_string:
                    code = "UNTERMINATED_STRING"
                    received = "a string missing its closing quote"
                    if token.rstrip().endswith(","):
                        replacement += ","
                        token = ","
                else:
                    code = "UNQUOTED_VALUE"
                    received = "an unquoted token"
                messages.append(member_message(path, stack[-1][1], received,
                                               line, pos - lines[line-1] + 1, code))
                pieces.extend((doc[copied:pos], replacement))
                copied = pos if missing else end
        if token in ("{", "["):
            if len(stack) >= 1000:
                break
            stack.append([token, None if token == "{" else 0])
        elif token in ("}", "]"):
            if not stack or stack[-1][0] != ("{" if token == "}" else "["):
                break
            stack.pop()
        elif stack and token == ",":
            frame = stack[-1]
            frame[1] = None if frame[0] == "{" else frame[1] + 1
        elif stack and stack[-1] == ["{", None] and token.startswith('"'):
            try:
                key = json.loads(token)
            except ValueError:
                break
            stack[-1][1] = key if key in KNOWN else "field"
        previous = token
    repaired = "".join([*pieces, doc[copied:]]) if pieces else None
    return repaired, messages
