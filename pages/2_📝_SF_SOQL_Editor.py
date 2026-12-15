import streamlit as st
import pandas as pd
import os
import re
from collections import Counter
from hashlib import sha256
from openai import OpenAI
from record_operations import DELETE_COL, apply_inline, bulk_plan, read_bulk_csv, submit_bulk
from soql_results import result_frame
from soql_autocomplete import prepare_catalog, render_editor, replace_draft
from permissions import render_access_mode_toggle, require_admin_mode

# ------------------------------------------------------------
# Page Configuration
# ------------------------------------------------------------
st.set_page_config(
    page_title="SOQL Editor & Record Management",
    page_icon="📝",
    layout="wide",
    initial_sidebar_state="auto"
)

# ------------------------------------------------------------
# Check connection
# ------------------------------------------------------------
if "sf" not in st.session_state or not st.session_state.get("config_ok"):
    st.warning(":material/warning: Please configure your Salesforce connection first (:material/settings: Configuration page).")
    st.info(
        ":material/emoji_objects: **What this page does:** once connected, write and run SOQL "
        "`SELECT` queries against any Salesforce object, view the results "
        "in a sortable table, edit records inline, and export what you find "
        "to CSV — all without leaving your browser."
    )
    st.stop()

sf = st.session_state["sf"]

# Access-mode control lives in the sidebar on every connected page.
with st.sidebar:
    render_access_mode_toggle()

# ------------------------------------------------------------
# Session-state caches (shared with Field Analysis page)
# ------------------------------------------------------------
prepare_catalog(sf)

# ------------------------------------------------------------
# Helper functions
# ------------------------------------------------------------
def _get_describe(object_name: str) -> dict:
    """Return full describe from session cache; only hits API on first call."""
    cache = st.session_state["fa_describe_cache"]
    if object_name not in cache:
        cache[object_name] = sf.__getattr__(object_name).describe()
    return cache[object_name]


def get_object_fields(object_name: str):
    try:
        return [f["name"] for f in _get_describe(object_name)["fields"]]
    except Exception:
        return []


def get_object_field_metadata(object_name: str):
    """
    Returns Salesforce field metadata for the selected object.

    Used for:
    - checking whether CSV columns are real Salesforce API field names
    - checking createable/updateable permissions
    """
    try:
        return {f["name"]: f for f in _get_describe(object_name)["fields"]}
    except Exception:
        return {}

def _get_openai_api_key() -> str | None:
    """Defensive API-key lookup: Streamlit secrets first, environment fallback.

    Accessing st.secrets raises when no secrets.toml exists at all, so this
    never lets a missing key surface as a raw traceback.
    """
    key = ""
    try:
        key = st.secrets.get("OPENAI_API_KEY") or ""
    except Exception:
        key = ""
    return (key or os.environ.get("OPENAI_API_KEY") or "").strip() or None


# ------------------------------------------------------------
# LLM provider selection (OpenAI or Gemini) — mirrors the SF Chatbot page
# ------------------------------------------------------------
GEMINI_MODEL = "gemini-3.5-flash-lite"  # free tier via Google AI Studio (no credit card)


def _llm_provider() -> str:
    """'openai' (default) or 'gemini'. Set LLM_PROVIDER in secrets or env to switch."""
    provider = ""
    try:
        provider = st.secrets.get("LLM_PROVIDER") or ""
    except Exception:
        provider = ""
    provider = (provider or os.environ.get("LLM_PROVIDER") or "").strip().lower()
    return provider if provider in {"openai", "gemini"} else "openai"


def _get_gemini_api_key() -> str | None:
    key = ""
    try:
        key = st.secrets.get("GEMINI_API_KEY") or ""
    except Exception:
        key = ""
    return (key or os.environ.get("GEMINI_API_KEY") or "").strip() or None


def _get_llm_api_key(provider: str) -> str | None:
    return _get_gemini_api_key() if provider == "gemini" else _get_openai_api_key()


def _llm_key_name(provider: str) -> str:
    return "GEMINI_API_KEY" if provider == "gemini" else "OPENAI_API_KEY"


def _llm_model(provider: str) -> str:
    """Optional LLM_MODEL override, else the per-provider default."""
    override = ""
    try:
        override = st.secrets.get("LLM_MODEL") or ""
    except Exception:
        override = ""
    override = (override or os.environ.get("LLM_MODEL") or "").strip()
    if override:
        return override
    return GEMINI_MODEL if provider == "gemini" else "gpt-4o-mini"


def _gemini_generate_soql(system_prompt: str, user_request: str, api_key: str) -> str:
    """Single plain-text completion via `from google import genai`."""
    try:
        from google import genai
        from google.genai import types
    except ImportError as error:
        raise RuntimeError(
            "The 'google-genai' package is not installed. Run "
            "`pip install -r requirements.txt` and reload the app."
        ) from error
    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=_llm_model("gemini"),
        contents=user_request,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0,
            max_output_tokens=300,
        ),
    )
    parts = []
    for candidate in getattr(response, "candidates", None) or []:
        for part in getattr(getattr(candidate, "content", None), "parts", None) or []:
            if getattr(part, "text", None):
                parts.append(part.text)
    return "".join(parts).strip()


def generate_soql_from_prompt(object_name: str, user_request: str) -> str:
    """
    Turns a plain-English request into a SOQL SELECT query, grounded in the
    object's REAL field metadata so the model can't invent field names.
    Returns the raw query string. Never executes anything — caller decides
    what happens with the result.
    """

    if object_name != "Select an object...":
        selected_object_nl = object_name
        # Uses session-state cache — instant if already described on Field Analysis page
        # Field metadata (not just names) so the model sees each field's TYPE too —
        # helps it pick sensible fields/operators instead of guessing blind.
        field_metadata = get_object_field_metadata(selected_object_nl)
        field_list = "\n".join(
            f"- {name} ({meta.get('type')})"
            for name, meta in field_metadata.items()
        )
    else:
        selected_object_nl = None
        field_list = ""

    if not selected_object_nl:
        st.toast(":material/error: Please select a valid object.")
    else:

        system_prompt = f"""You write Salesforce SOQL queries. You will be given a plain-English
                            request and a list of REAL fields that exist on the {selected_object_nl} object.

                            Rules:
                            - Output ONLY the SOQL query. No explanation, no markdown, no code fences.
                            - The query MUST start with SELECT. Never generate INSERT, UPDATE, DELETE, or UPSERT.
                            - Only use field names from the list below — never invent a field name.
                            - Always query FROM {selected_object_nl}.
                            - If the request is ambiguous, make a reasonable assumption and keep the query simple.

                            Available fields on {selected_object_nl}:
                            {field_list}
                        """

        provider = _llm_provider()
        api_key = _get_llm_api_key(provider)
        if not api_key:
            raise RuntimeError(
                f"{_llm_key_name(provider)} is not configured. Add it to `.streamlit/secrets.toml` "
                "or set it as an environment variable."
            )
        if provider == "gemini":
            query = _gemini_generate_soql(system_prompt, user_request, api_key)
        else:
            client = OpenAI(api_key=api_key)
            response = client.chat.completions.create(
                model=_llm_model(provider),
                max_completion_tokens=300,
                temperature=0,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_request},
                ],
            )
            query = response.choices[0].message.content.strip()

        # Defense-in-depth: never trust the model's promise alone.
        # Reject anything that isn't unambiguously a read-only SELECT.
        first_word = query.strip().split(None, 1)[0].upper() if query.strip() else ""
        if first_word != "SELECT":
            raise ValueError(f"Generated output wasn't a SELECT query: {query[:80]!r}")

        return query

def clean_where_clause(clause: str) -> str:
    if not clause:
        return ""
    cleaned = " ".join(clause.split())
    if cleaned.upper().startswith("WHERE "):
        cleaned = cleaned[6:].strip()
    return cleaned


def format_salesforce_error(e: Exception) -> str:
    """
    Convert a simple_salesforce exception into a clean, human-readable
    message instead of dumping the raw "Malformed request <url>. Response
    content: [...]" repr.

    simple_salesforce errors (SalesforceMalformedRequest, etc.) carry a
    `.content` attribute with the parsed JSON error body — typically a
    list of {"message": ..., "errorCode": ..., "fields": [...]} dicts.
    We prefer that structured data when available, and fall back to
    scraping the same fields out of str(e) for any other exception shape.
    """
    def _format_entries(entries) -> list:
        out = []
        for item in entries:
            if not isinstance(item, dict) or "message" not in item:
                continue
            code = item.get("errorCode", "")
            msg = item["message"]
            fields = item.get("fields") or []
            if fields:
                msg += f" (field(s): {', '.join(fields)})"
            out.append(f"{code} — {msg}" if code else msg)
        return out

    content = getattr(e, "content", None)
    messages = []

    if isinstance(content, list):
        messages = _format_entries(content)
    elif isinstance(content, dict):
        messages = _format_entries([content])

    if messages:
        return "  \n".join(messages)

    # Fallback: scrape message/errorCode straight out of the string repr
    text = str(e)
    msg_match = re.search(r"'message':\s*'([^']*)'", text)
    code_match = re.search(r"'errorCode':\s*'([^']*)'", text)

    if msg_match:
        msg = msg_match.group(1)
        code = code_match.group(1) if code_match else ""
        return f"{code} — {msg}" if code else msg

    return text


def show_error(title: str, e: Exception):
    """
    Display a clean error message with the raw exception tucked away
    in an expander, instead of dumping the full request/response repr
    straight into the UI.
    """
    def _clean_exception_text(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip().replace("\\n", "")

    st.error(f":material/error: **{title}:** {format_salesforce_error(e)}")
    with st.expander("Show technical details"):
        st.code(_clean_exception_text(str(e)), language="text")


def init_soql_history():
    st.session_state.setdefault("soql_history", [])
    st.session_state.setdefault("soql_query_input", "")
    st.session_state.setdefault(
        "soql_history_selector",
        "-- Select a previously executed query --"
    )


def add_query_history(query: str):
    query = query.strip()
    if not query:
        return

    history = st.session_state.soql_history

    if query in history:
        history.remove(query)

    history.insert(0, query)
    st.session_state.soql_history = history[:50]


def select_history_query():
    selected_query = st.session_state.soql_history_selector
    if selected_query and selected_query != "-- Select a previously executed query --":
        replace_draft(selected_query)


def clear_query_history():
    st.session_state.soql_history = []
    st.session_state.soql_history_selector = "-- Select a previously executed query --"
    replace_draft("")


def get_query_fields(selected_fields):
    """
    Always ensure 'Id' is included first in the query field list.
    """
    return ["Id"] + [f for f in selected_fields if f != "Id"]


def ensure_default_limit(query: str, default_limit: int = 1000) -> tuple[str, bool]:
    """
    Append `LIMIT <default_limit>` to a SOQL SELECT query that has none.

    Same default as Section 2 (Record Editor): a query without a LIMIT
    returns up to 1000 records instead of everything. Returns
    (effective_query, limit_added).

    Only a top-level LIMIT counts: one inside a subquery
    (`SELECT Id, (SELECT Id FROM Contacts LIMIT 5) FROM Account`) or inside
    a string literal (`WHERE Name = 'LIMIT 10'`) does not stop the default
    from being added. When the query has a top-level OFFSET but no LIMIT,
    the LIMIT is inserted before the OFFSET (SOQL requires LIMIT first);
    a trailing FOR VIEW / FOR UPDATE / FOR REFERENCE clause stays last.
    """
    text = (query or "").strip()
    if not text:
        return query, False

    # Blank out single-quoted string literals (SOQL escapes a quote as \')
    # and track the parenthesis depth at every position, so a LIMIT, OFFSET
    # or FOR inside a literal or a subquery is never mistaken for top-level.
    masked: list[str] = []
    depth_at: list[int] = []
    depth = 0
    in_string = False
    i = 0
    while i < len(text):
        ch = text[i]
        depth_at.append(depth)
        if in_string:
            masked.append(" ")
            if ch == "\\" and i + 1 < len(text):
                # Escaped character inside the literal — blank it too.
                masked.append(" ")
                depth_at.append(depth)
                i += 2
                continue
            if ch == "'":
                in_string = False
        else:
            if ch == "'":
                in_string = True
                masked.append(" ")
            elif ch == "(":
                depth += 1
                masked.append(ch)
            elif ch == ")":
                depth = max(0, depth - 1)
                masked.append(ch)
            else:
                masked.append(ch)
        i += 1
    masked_text = "".join(masked)

    def _top_level(pattern: str) -> re.Match | None:
        for m in re.finditer(pattern, masked_text, re.IGNORECASE):
            if depth_at[m.start()] == 0:
                return m
        return None

    if _top_level(r"\bLIMIT\s+\d+"):
        return query, False

    # A trailing semicolon is not valid SOQL — drop it so the LIMIT lands
    # on the query instead of after a stray ";".
    stripped = text.rstrip()
    if stripped.endswith(";"):
        stripped = stripped[:-1].rstrip()
    insert_at = len(stripped)

    offset_m = _top_level(r"\bOFFSET\s+\d+")
    for_m = _top_level(r"\bFOR\s+(?:VIEW|UPDATE|REFERENCE)\b")
    anchors = [m.start() for m in (offset_m, for_m) if m is not None]
    if anchors:
        insert_at = min(anchors)

    prefix = stripped[:insert_at].rstrip()
    suffix = stripped[insert_at:].lstrip()
    effective = f"{prefix} LIMIT {default_limit}"
    if suffix:
        effective += f" {suffix}"
    return effective, True


def run_records_query(sf, object_name, selected_fields, where_clause, show_warning=True):
    query_fields = get_query_fields(selected_fields)
    field_str = ", ".join(query_fields)

    q = f"SELECT {field_str} FROM {object_name}"


    if not where_clause:
        if show_warning:
            show_temporary_message("No WHERE clause provided. By default, the query will return up to 1000 records.", level="warning")
        q += " LIMIT 1000"

    if where_clause:
        if not re.search(
            r"\bLIMIT\s+\d+(?:\s+OFFSET\s+\d+)?\s*$",
            where_clause,
            re.IGNORECASE,
        ):
            if show_warning:
                show_temporary_message("You forgot to include a LIMIT statement in your WHERE clause. By default, the query will return up to 1000 records.", level="warning")
            q += f" WHERE {where_clause} LIMIT 1000"
        else:
            q += f" WHERE {where_clause}"

    records = sf.query_all(q)["records"]

    if records:
        clean_records = []

        for rec in records:
            rec.pop("attributes", None)
            clean_records.append(rec)

        df = pd.DataFrame(clean_records)
    else:
        df = pd.DataFrame(columns=query_fields)

    df[DELETE_COL] = False
    return df


def show_temporary_message(message, level="warning"):
    """
    Show a temporary toast message that auto-dismisses.
    Uses st.toast() for non-blocking, ephemeral notifications.
    """
    if level == "error":
        st.toast(message, icon=":material/error:")
    elif level == "success":
        st.toast(message, icon=":material/task_alt:")
    elif level == "info":
        st.toast(message, icon=":material/info:")
    else:
        st.toast(message, icon=":material/warning:")


def validate_bulk_csv_fields(object_name: str, df: pd.DataFrame, operation: str, field_metadata):
    """
    Validate uploaded CSV columns based on operation type.

    Insert:
      - Id is not required
      - Id will be ignored if present
      - At least one non-Id field is required

    Update:
      - Id is required
      - At least one other field is required

    Delete:
      - Only Id is required
      - Extra fields are ignored
    """
    errors = []
    warnings = []

    if df.empty:
        errors.append("Uploaded CSV file is empty.")
        return errors, warnings

    if not field_metadata:
        errors.append(
            f"You don't have permission to describe object '{object_name}', "
            "or the object does not exist."
        )
        return errors, warnings

    available_fields = set(field_metadata.keys())
    csv_fields = list(df.columns)
    operation = operation.lower()

    if operation in ("insert", "update"):
        invalid_fields_list = []
        for field in csv_fields:
            if field not in available_fields:
                invalid_fields_list.append(field)

        if invalid_fields_list:
            errors.append(
                f"The following field(s) '{', '.join(invalid_fields_list)}' are not available in the selected object "
                f"'{object_name}', please select the valid field(s) for this object."
            )

        if errors:
            return errors, warnings

    elif operation == "delete":
        if "Id" not in csv_fields:
            errors.append("The 'Id' field is required for bulk deletion; however, it is missing from the uploaded CSV.")

        extra_fields = [f for f in csv_fields if f != "Id"]

        if extra_fields:
            warnings.append(
                "For bulk deletion, only Id field is required. "
                "Extra field(s) will be ignored: " + ", ".join(extra_fields)
            )

        return errors, warnings

    else:
        errors.append("Invalid bulk operation selected.")
        return errors, warnings

    if operation == "insert":
        non_id_fields = [f for f in csv_fields if f != "Id"]

        if not non_id_fields:
            errors.append(
                "For bulk insertion, CSV must contain at least one field other than Id."
            )

        if "Id" in csv_fields:
            warnings.append(
                "Id field is present in CSV but will be ignored for bulk insertion."
            )

        non_createable_fields = [
            f for f in non_id_fields
            if not field_metadata.get(f, {}).get("createable", False)
        ]

        if non_createable_fields:
            errors.append(
                "These field(s) are not createable in Salesforce and cannot be used for insert: "
                + ", ".join(non_createable_fields)
            )

    elif operation == "update":
        if "Id" not in csv_fields:
            errors.append("For bulk updation, Id field is required.")

        update_fields = [f for f in csv_fields if f != "Id"]

        if not update_fields:
            errors.append(
                "For bulk updation, CSV must contain Id and at least one field to update."
            )

        non_updateable_fields = [
            f for f in update_fields
            if not field_metadata.get(f, {}).get("updateable", False)
        ]

        if non_updateable_fields:
            errors.append(
                "These field(s) are not updateable in Salesforce and cannot be used for update: "
                + ", ".join(non_updateable_fields)
            )

    return errors, warnings


init_soql_history()

all_objects = st.session_state["fa_all_objects"]

# Tracks fresh editor versions to avoid stale Streamlit data_editor drafts.
st.session_state.setdefault("editor_version", 0)

# ------------------------------------------------------------
# Page Title
# ------------------------------------------------------------
st.title("🧾 Data Query & Editor")
st.caption("Run SOQL queries, edit records inline, and perform bulk CSV operations.")

btn_spacer, btn_col1, btn_col2 = st.columns([4, 1, 1])
with btn_col1:
    if st.button(":material/sync: Refresh Data", width="content", type="secondary"):
        st.cache_data.clear()
        st.session_state.pop("fa_describe_cache", None)
        st.session_state.pop("fa_all_objects", None)
        st.rerun()
with btn_col2:
    if st.button(":material/delete: Clear Cache", width="content", type="secondary"):
        st.cache_data.clear()
        st.session_state.pop("fa_describe_cache", None)
        st.session_state.pop("fa_all_objects", None)
        st.toast("Cache cleared! Data will refresh on next load.", icon=":material/task_alt:")

st.divider()

# ============================================================
# SECTION 0: Ask in Plain English (optional, generates — never runs)
# ============================================================
st.subheader("✨ Ask in Plain English (optional)")

nl_col, obj_col = st.columns([3, 1])
with nl_col:
    nl_request = st.text_input(
        "Describe what you want",
        placeholder="e.g. accounts with no activity in the last 90 days",
        key="nl_query_input",
    )
with obj_col:
    object_options = ["Select an object..."] + all_objects
    selected_object = st.selectbox("Object", options=object_options, index=0, key="nl_object_select")

if st.button(":material/wand_stars: Generate SOQL", type="secondary"):
    if not nl_request.strip():
        show_temporary_message("Describe what you're looking for first.", level="warning")
    else:
        try:
            with st.spinner("Generating query…"):
                generated = generate_soql_from_prompt(selected_object, nl_request)

            if generated is not None:
                replace_draft(generated)
                show_temporary_message("Query generated — review it below, then click Run Query.", level="success")

        except ValueError as e:
            show_temporary_message(f"Generated query failed safety check: {e}", level="error")
        except Exception as e:
            show_temporary_message("Couldn't generate a query.", level="error")
            show_error("Generation failed", e)

st.divider()

# ============================================================
# SECTION 1: Execute SOQL SELECT
# ============================================================
st.subheader("🔍 1. Run SOQL Query")

render_editor()
submitted_soql = st.session_state.pop("_soql_execute", None)

if submitted_soql is not None:
    soql = submitted_soql.strip()
    if not soql:
        show_temporary_message("Please enter a SOQL query.", level="error")
    else:
        add_query_history(soql)

        # Same default as Section 2 (Record Editor): no LIMIT means
        # LIMIT 1000. History keeps the query exactly as typed; the
        # default is applied only to the query actually executed.
        effective_soql, limit_added = ensure_default_limit(soql)
        if limit_added:
            show_temporary_message(
                "No LIMIT in your query — added LIMIT 1000 by default. "
                "The query will return up to 1000 records.",
                level="warning",
            )

        try:
            result = sf.query_all(effective_soql)
            records = result["records"]

            df = result_frame(records, soql)

            st.session_state["query_df"] = df

            show_temporary_message("Query executed successfully!", level="success")
            if records and len(df) != len(records):
                st.success(
                    f":material/done_all: {len(records)} record(s) returned → "
                    f"{len(df)} row(s) after expanding child relationships"
                )
            else:
                st.success(f":material/done_all: {len(df)} records returned")

        except Exception as e:
            show_temporary_message("Exception occurred while executing query.", level="error")
            show_error("Query failed", e)
            st.session_state["query_df"] = None


history_options = ["-- Select a previously executed query --"] + st.session_state.soql_history
history_index = 0

if st.session_state.soql_history_selector in history_options:
    history_index = history_options.index(st.session_state.soql_history_selector)

history_col1, history_col2 = st.columns([5, 1], vertical_alignment="bottom")

with history_col1:
    selected_history_query = st.selectbox(
        "SOQL History Tracker",
        options=history_options,
        index=history_index,
        key="soql_history_selector",
        on_change=select_history_query,
        help="Select a previously executed SOQL query to reload it into the query box.",
    )

with history_col2:
    is_pressed = st.button(
        ":material/clear_all: Clear History",
        on_click=clear_query_history,
        help="Remove all saved SOQL query history.",
        disabled=not st.session_state.soql_history,
        width="content",
    )

    if is_pressed:
        show_temporary_message("SOQL query history cleared.", level="info")

if not st.session_state.soql_history:
    st.caption("No saved SOQL queries yet. Run a query to add it to history.")


if "query_df" in st.session_state and st.session_state["query_df"] is not None:
    df = st.session_state["query_df"]

    if not df.empty:
        st.subheader("📋 Retrieved Fields")

        st.caption(f"Columns fetched: {', '.join(df.columns)}")
        st.subheader("📊 Query Results")

        ROW_PX = 35
        HEADER_PX = 38
        dynamic_height = max(HEADER_PX + ROW_PX * len(df), 120)
        dynamic_height = min(dynamic_height, 650)

        st.dataframe(df, width="stretch", height=dynamic_height)
        st.caption(f"Showing {len(df)} record(s) · {len(df.columns)} column(s)")

        csv = df.to_csv(index=False)

        st.download_button(
            label=":material/download_2: Download as CSV",
            data=csv,
            file_name="query_results.csv",
            mime="text/csv"
        )

    else:
        st.info(":material/delivery_truck_bolt: Query returned 0 records (empty dataset).")


st.divider()

# ============================================================
# SECTION 2: Record Editor Inline CRUD
# ============================================================
require_admin_mode("Record editing and bulk operations")

st.subheader("✏️ 2. Record Editor (Inline CRUD)")
st.caption("Select an object, pick the fields you want to edit, and load records.")

obj_options = ["Select an object..."] + all_objects

selected_obj_label = st.selectbox(
    "Object for editing",
    options=obj_options,
    index=0,
    key="edit_obj_selector"
)

if selected_obj_label != "Select an object...":
    obj_for_edit = selected_obj_label
    # Uses session-state cache — instant if already described on Field Analysis page
    all_fields = get_object_fields(obj_for_edit)
else:
    obj_for_edit = None
    all_fields = []

selectable_fields = [f for f in all_fields if f != "Id"]

selected_fields = st.multiselect(
    "Select fields to display and edit",
    options=selectable_fields,
    default=[],
    help=(
        "Choose the fields you want to see and modify. 'Id' is always "
        "included and shown as a read-only column, used for saving/deleting."
    ),
)

filter_clause = st.text_input(
    "WHERE clause (optional)",
    value="",
    placeholder="e.g., Name != null",
)

load_btn = st.button(":material/folder_open: Load Records for Edit")

if load_btn:
    if not obj_for_edit:
        show_temporary_message("Please select a valid object.", level="error")
    elif not selected_fields:
        show_temporary_message("Please select at least one field to display.", level="error")
    else:
        with st.spinner("Loading records..."):
            try:
                clean_filter = clean_where_clause(filter_clause)
                edit_df = run_records_query(
                    sf,
                    obj_for_edit,
                    selected_fields,
                    clean_filter
                )

                st.session_state["edit_target"] = obj_for_edit
                st.session_state["edit_df"] = edit_df
                st.session_state["selected_fields"] = selected_fields
                st.session_state["edit_filter"] = clean_filter
                st.session_state["editor_version"] += 1
                st.session_state.pop("inline_report", None)
                if "Id" in edit_df.columns:
                    st.session_state["original_rows_by_id"] = (
                        edit_df.set_index("Id").to_dict("index")
                    )
                else:
                    st.session_state["original_rows_by_id"] = {}

                show_temporary_message(
                    f"Loaded {len(edit_df)} records with {len(selected_fields)} visible fields.", level="success"
                )

            except Exception as e:
                show_error("Failed to load records", e)


# --- Display the Record Editor ---
if "edit_df" in st.session_state:
    state = st.session_state
    target = state["edit_target"]
    version = state["editor_version"]
    metadata = get_object_field_metadata(target)
    display_columns = ["Id", *state["selected_fields"], DELETE_COL]

    read_only = [
        name for name in display_columns
        if name != DELETE_COL
        and not any(
            metadata.get(name, {}).get(p)
            for p in ("createable", "updateable")
        )
    ]

    st.write(f"**Editable data for {target}** – edit cells, add rows, or mark saved records for deletion.")

    if report := state.get("inline_report"):
        counts, problems, unknown = report
        labels = {
            "insert": "inserted",
            "update": "updated",
            "delete": "deleted",
        }

        if counts:
            st.success(
                ":material/done_all: "
                + ", ".join(
                    f"{n} {labels[op]}" for op, n in counts.items()
                )
                + " successfully!"
            )
        elif not problems:
            st.info(":material/info: No eligible rows or changes to submit.")

        if problems:
            st.subheader(":material/error: Problems")
            st.dataframe(
                pd.DataFrame(problems),
                width="stretch",
                hide_index=True
            )

        if unknown:
            st.warning(":material/warning: A write has an unknown outcome. Verify it in Salesforce before reloading records.")

    locked = bool(state.get("inline_report") and state["inline_report"][2])

    edited_df = st.data_editor(
        state["edit_df"],
        num_rows="dynamic",
        key=f"record_editor_{version}",
        width="stretch",
        column_order=display_columns,
        disabled=read_only,
        column_config={
            "Id": st.column_config.TextColumn(
                "Id",
                disabled=True,
                width="medium"
            ),
            DELETE_COL: st.column_config.CheckboxColumn(
                "Mark to Delete",
                default=False
            ),
        },
    )

    col1, col2 = st.columns(2)

    with col1:
        save = st.button(
            ":material/save: Save Changes (Insert/Update)",
            disabled=locked or not metadata
        )

    with col2:
        confirm = st.checkbox(
            "I confirm deletion of checked inline rows",
            key=f"inline_delete_confirm_{version}"
        )
        delete = st.button(
            ":material/delete: Delete Checked Rows",
            disabled=locked or not confirm
        )

    if save or delete:
        draft = edited_df.reset_index(drop=True).copy()
        draft["Id"] = draft["Id"].astype(object)
        originals = state["original_rows_by_id"]

        # If a rerun interrupts a write, retain the draft and require reconciliation.
        state["edit_df"] = draft
        state["editor_version"] += 1
        state["inline_report"] = {}, [], True

        with st.spinner("Saving inline changes..." if save else "Deleting checked records..."):
            counts, problems, unknown = apply_inline(
                sf.__getattr__(target),
                draft,
                originals,
                metadata,
                "save" if save else "delete",
                format_salesforce_error,
            )

        # Commit confirmed writes before any optional reload. A failed reload must
        # never turn a successful insert back into a new draft.
        state["edit_df"] = draft.reset_index(drop=True)

        if (
            save
            and counts
            and not problems
            and not draft[DELETE_COL].fillna(False).any()
        ):
            try:
                fresh = run_records_query(
                    sf,
                    target,
                    state["selected_fields"],
                    state["edit_filter"],
                    show_warning=False
                )
                state["original_rows_by_id"] = fresh.set_index("Id").to_dict("index")
                state["edit_df"] = fresh
            except Exception as exc:
                problems.append({
                    "Message": "Saved, but reload failed: " + format_salesforce_error(exc)
                })

        state["inline_report"] = counts, problems, unknown
        st.rerun()

st.divider()

# ============================================================
# SECTION 3: BULK CSV OPERATIONS - Insert / Update / Delete
# ============================================================
st.subheader("📦 3. Bulk CSV Operations")
st.caption("Upload a CSV file to perform bulk Insert, Update, or Delete operations on Salesforce records.")

bulk_obj_options = ["Select an object..."] + all_objects

bulk_object = st.selectbox(
    "Select Object for Bulk Operation",
    options=bulk_obj_options,
    index=0,
    key="bulk_object_selector"
)

bulk_operation = st.radio(
    "Select Bulk Operation",
    options=["Insert", "Update", "Delete"],
    horizontal=True,
    key="bulk_operation_selector"
)

uploaded_csv = st.file_uploader(
    "Upload file as CSV",
    type=["csv"],
    key=f"bulk_csv_uploader_{bulk_object}_{bulk_operation}"
)

# --- Bulk upload handling ---
def render_bulk_upload(upload, object_name, operation):
    content = upload.getvalue()
    frame = read_bulk_csv(content)

    st.subheader("👀 CSV Preview")
    st.dataframe(
        frame,
        width="stretch",
        height=min(max(38 + 35 * len(frame), 120), 650)
    )

    fields = get_object_field_metadata(object_name)
    errors, warnings = validate_bulk_csv_fields(
        object_name,
        frame,
        operation,
        fields
    )

    for warning in warnings:
        st.warning(":material/warning: " + warning)

    if errors:
        for message in errors:
            st.error(":material/error: " + message)
        return

    clear_blanks = operation == "update" and st.checkbox(
        "Clear Salesforce values for empty CSV cells",
        value=False,
        help="By default, an empty update cell leaves the existing field value unchanged.",
    )

    payloads, invalid = bulk_plan(frame, operation, fields, clear_blanks)
    digest = sha256(content).hexdigest()
    run_key = (object_name, operation, digest, clear_blanks)

    runs = st.session_state.setdefault("bulk_runs", {})
    run = runs.setdefault(
        run_key,
        {"rows": {}, "attempt": 0, "error": None}
    )
    outcomes = run["rows"]

    eligible = [
        line for line in payloads
        if outcomes.get(line, {}).get("status") in (None, "Failed")
    ]

    if invalid:
        st.warning(f":material/warning: {len(invalid)} CSV row(s) excluded during validation.")

    st.info(f":material/info: {len(eligible)} of {len(frame)} CSV row(s) eligible for {operation} on {object_name}.")

    if eligible:
        token = f"{object_name}_{operation}_{digest}_{clear_blanks}_{run['attempt']}"

        confirmed = st.checkbox(
            f"I confirm bulk {operation} on {object_name} for this file",
            key=f"bulk_confirm_{token}"
        )

        label = (
            ":material/rocket_launch: Retry failed / submit pending rows"
            if outcomes
            else f":material/rocket_launch: Proceed Bulk {operation.title()}"
        )

        if st.button(
            label,
            disabled=not confirmed,
            key=f"bulk_submit_{token}"
        ):
            run["attempt"] += 1
            bar = st.progress(0)

            with st.spinner(f"Running bulk {operation}..."):
                run["error"] = submit_bulk(
                    sf.bulk.__getattr__(object_name),
                    operation,
                    payloads,
                    outcomes,
                    bar.progress
                )

            st.rerun()

    if run["error"]:
        st.error(f":material/error: Batch interrupted: {run['error']}")

    if not outcomes and not invalid:
        return

    statuses = {
        line: outcomes.get(line, {}).get("status", "Pending")
        for line in frame.index
    }
    statuses.update({line: "Skipped" for line in invalid})
    counts = Counter(statuses.values())

    st.subheader("📊 Bulk Operation Summary")
    st.write(
        " · ".join(
            f"{name}: {counts[name]}"
            for name in ("Succeeded", "Failed", "Skipped", "Unknown", "Pending")
        )
    )

    if counts["Unknown"]:
        st.warning(":material/warning: Verify rows with an unknown outcome in Salesforce before resubmitting them.")

    # Keep input columns unmodified in the correction file, even when a valid field
    # name collides with a report heading.
    report = pd.DataFrame([
        {
            "CSV line": line,
            "Status": status,
            "Salesforce ID": (
                outcomes.get(line, {}).get("Id")
                or (frame.at[line, "Id"] if "Id" in frame else None)
            ),
            "Details": invalid.get(line) or outcomes.get(line, {}).get("error", ""),
        }
        for line, status in statuses.items()
    ])

    st.dataframe(report, hide_index=True, width="stretch")

    st.download_button(
        ":material/download_2: Download row outcomes",
        report.to_csv(index=False),
        f"bulk_{operation}_{object_name}_outcomes.csv",
        "text/csv"
    )

    retry_lines = [
        line for line, status in statuses.items()
        if status in ("Failed", "Skipped")
    ]

    if retry_lines:
        st.download_button(
            ":material/download_2: Download failed and skipped source rows",
            frame.loc[retry_lines].to_csv(index=False),
            f"bulk_{operation}_{object_name}_corrections.csv",
            "text/csv"
        )

    # A settled run (nothing left to submit) can be started again for the
    # same file, e.g. after deleting the records it created. Rows with an
    # unknown outcome must be verified first, so they block a new run.
    if outcomes and not eligible and not counts["Unknown"]:
        if st.button(
            ":material/restart_alt: Start a new run for this same file",
            help="Requires a fresh confirmation. Repeating an insert creates new records."
        ):
            run["rows"] = {}
            run["attempt"] += 1
            run["error"] = None
            st.rerun()

    if counts["Succeeded"] == len(frame):
        st.success(":material/celebration: All records processed successfully.")

if uploaded_csv is not None:
    if bulk_object == "Select an object...":
        st.info(":material/info: Select an object for the bulk operation.")
    else:
        try:
            render_bulk_upload(uploaded_csv, bulk_object, bulk_operation.lower())
        except Exception as exc:
            show_error("CSV processing failed", exc)
