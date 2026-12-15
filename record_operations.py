"""Record-level bookkeeping for the inline editor and bulk CSV operations."""
import csv
import io
import math
from collections import Counter
from decimal import Decimal, InvalidOperation

import pandas as pd

DELETE_COL = "🗑️ Delete?"


def read_bulk_csv(content):
    """Keep exact cell text and the physical starting line, including quoted multiline rows."""
    reader = csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
    headers = [name.strip() for name in next(reader, [])]
    if not headers or not all(headers):
        raise ValueError("Every CSV column needs a field name.")
    duplicates = [name for name, count in Counter(headers).items() if count > 1]
    if duplicates:
        raise ValueError("Duplicate CSV columns: " + ", ".join(duplicates))
    rows, lines = [], []
    while True:
        line = reader.line_num + 1
        values = next(reader, None)
        if values is None:
            break
        if not values:  # A physical blank line is not a CSV record.
            continue
        if len(values) != len(headers):
            raise ValueError(f"CSV line {line}: expected {len(headers)} cells, found {len(values)}.")
        rows.append(values)
        lines.append(line)
    return pd.DataFrame(rows, columns=headers, index=pd.Index(lines, name="CSV line"))


def bulk_value(text, field_type):
    if field_type == "boolean":
        values = {"true": True, "false": False, "1": True, "0": False}
        key = text.strip().lower()
        if key not in values:
            raise ValueError("expected true, false, 1 or 0")
        return values[key]
    if field_type in {"int", "long"}:
        try:
            return int(text)
        except ValueError:
            raise ValueError("expected a whole number") from None
    if field_type in {"double", "currency", "percent"}:
        try:
            number = Decimal(text)
        except InvalidOperation:
            raise ValueError("expected a number") from None
        if not number.is_finite():
            raise ValueError("expected a finite number")
        # The JSON encoder used by the Bulk client accepts int/float, not Decimal.
        if number == number.to_integral_value() and number.adjusted() < 309:
            return int(number)
        value = float(number)
        if not math.isfinite(value) or Decimal(str(value)) != number:
            raise ValueError("value exceeds supported numeric precision")
        return value
    return text


def bulk_plan(frame, operation, fields, clear_blanks=False):
    """Return payloads keyed by original CSV line, plus validation errors for skipped rows."""
    payloads, invalid = {}, {}
    for line, values in zip(frame.index, frame.to_dict("records")):
        payload = {}
        if operation != "insert":
            rid = values.get("Id", "").strip()
            if not rid:
                invalid[line] = "Missing record Id."
                continue
            payload["Id"] = rid
        if operation != "delete":
            for name, text in values.items():
                if name == "Id":
                    continue
                if text == "":
                    if clear_blanks and operation == "update":
                        payload[name] = None
                    continue
                try:
                    payload[name] = bulk_value(text, fields[name]["type"])
                except (ValueError, OverflowError, InvalidOperation) as exc:
                    invalid[line] = f"{name}: {exc}"
                    break
            if not (payload.keys() - {"Id"}) and line not in invalid:
                invalid[line] = "No field values to submit."
        if line not in invalid:
            payloads[line] = payload
    return payloads, invalid


def submit_bulk(client, operation, payloads, outcomes, progress, batch_size=200):
    """Mutate the session's row outcomes as batches finish, before updating the UI."""
    pending = [line for line in payloads if outcomes.get(line, {}).get("status")
               in (None, "Failed")]
    method = getattr(client, operation)
    for start in range(0, len(pending), batch_size):
        lines = pending[start:start + batch_size]
        for line in lines:
            outcomes[line] = {"status": "Unknown", "error": "Verify this row in Salesforce before retrying."}
        try:
            results = list(method([payloads[line] for line in lines], batch_size=len(lines)))
            if len(results) != len(lines):
                raise ValueError("Salesforce returned an incomplete batch response.")
            for line, result in zip(lines, results):
                if result.get("success") is True:
                    outcomes[line] = {"status": "Succeeded", "Id": result.get("id")}
                elif result.get("success") is False:
                    outcomes[line] = {"status": "Failed", "error": str(result.get("errors"))}
        except Exception as exc:
            return str(exc) or type(exc).__name__
        progress((start + len(lines)) / len(pending))
    return None


def cell_value(value):
    if isinstance(value, (list, dict)):
        return value
    if pd.isna(value):
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def apply_inline(client, draft, originals, fields, action, format_error):
    """Reconcile each confirmed Salesforce write with the editable rows and saved values."""
    counts = Counter()
    problems = []
    unknown = False
    deleted = []
    for index, row in draft.iterrows():
        rid = cell_value(row["Id"])
        operation = "update" if rid else "insert"
        original = originals.get(rid, {})
        if action == "delete":
            if not rid or not cell_value(row[DELETE_COL]):
                continue
            operation = "delete"
        else:
            payload = {}
            blocked = []
            for name, raw_value in row.items():
                if name in ("Id", DELETE_COL, "attributes"):
                    continue
                value = cell_value(raw_value)
                if (rid and value == cell_value(original.get(name))) or (not rid and value in (None, "")):
                    continue
                permission = "updateable" if rid else "createable"
                if not fields.get(name, {}).get(permission):
                    blocked.append(name)
                    continue
                payload[name] = value
            if blocked:
                problems.append({"Row": index + 1, "Id": rid,
                                 "Message": f"Cannot {operation} these fields: " + ", ".join(blocked)})
                continue
            if not payload:
                continue
        try:
            if operation == "insert":
                response = client.create(payload)
                rid = response.get("id")
                if not rid:
                    raise ValueError("Salesforce did not return an inserted record ID.")
                draft.at[index, "Id"] = rid
                originals[rid] = payload.copy()
            elif operation == "update":
                client.update(rid, payload)
                originals.setdefault(rid, {}).update(payload)
            else:
                client.delete(rid)
                deleted.append(index)
                originals.pop(rid, None)
            counts[operation] += 1
        except Exception as exc:
            status = getattr(exc, "status", None)
            known_rejection = isinstance(status, int) and 400 <= status < 500 and status != 408
            problems.append({"Row": index + 1, "Id": rid, "Message": format_error(exc)})
            if not known_rejection:
                unknown = True
                break
    draft.drop(index=deleted, inplace=True)
    return dict(counts), problems, unknown
