import os
import re
import json
import socket
import urllib
from datetime import datetime, timedelta
import pandas as pd
import numpy as np
import pyodbc
from sqlalchemy import create_engine

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, make_response
)
from flask_session import Session
from cryptography.fernet import Fernet
import google.generativeai as genai
import plotly.graph_objects as go
import plotly.express as px
import plotly.io as pio
import markdown
from flask import Response
import glob
import jwt

app = Flask(__name__, template_folder="templates", static_folder="static")
app.secret_key = os.environ.get("FLASK_SECRET", "super-secret-key-change-me")
app.config["SESSION_TYPE"] = "filesystem"
app.config["SESSION_FILE_DIR"] = "./.flask_session"
Session(app)


genai.configure(api_key=os.environ.get("GEMINI_API_KEY",
                "AIzaSyC0T1vRMxg8r2Ma75sit71SWFHGyKpwRso"))
model = genai.GenerativeModel("gemini-1.5-pro")


hostname = socket.gethostname()
local_ip = socket.gethostbyname(hostname)

# JWT secret
JWT_SECRET = "SUPER_SECRET_KEY"
JWT_ALGO = "HS256"
SESSION_TIMEOUT = 20 * 60  # 20 minutes in seconds
# SESSION_TIMEOUT = 1 * 60  # 1 minutes in seconds

# Hardcoded credentials (can be replaced with DB later)
VALID_USERNAME = "admin"
VALID_PASSWORD = "techfer@2025"

ssms_servers = [
    {
        "name": "localhost\\SQLEXPRESS",   # or just "SQLEXPRESS"
        "server": "localhost\\SQLEXPRESS,53112",       # dynamically set IP
        "username": "sa",
        "password": "abcd123456"
    }
]


_ssms_schema_cache = {"df": None, "ts": None}
_SCHEMA_TTL_MIN = 30  # refetch after 30 minutes


@app.route("/")
def login_page():
    # Always serve login.html fresh (no stacking)
    return render_template("login.html")


@app.route("/login", methods=["POST", "GET"])
def login():
    username = request.form.get("username")
    password = request.form.get("password")

    if username == VALID_USERNAME and password == VALID_PASSWORD:
        # Create JWT token with expiry
        payload = {
            "username": username,
            "exp": datetime.utcnow() + timedelta(seconds=SESSION_TIMEOUT)
        }
        token = jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)

        # Save in Flask session
        session["token"] = token
        session["last_active"] = datetime.utcnow().timestamp()

        return redirect(url_for("index"))
    else:
        return redirect(url_for("login_page"))


@app.route("/index")
def index_1():
    # Check session
    token = session.get("token")
    last_active = session.get("last_active")

    if not token or not last_active:
        flash("Session expired. Please log in again.")
        return redirect(url_for("login_page"))

    # Check inactivity
    now = datetime.utcnow().timestamp()
    if now - last_active > SESSION_TIMEOUT:
        session.clear()
        flash("Session timed out after 20 minutes.")
        return redirect(url_for("login_page"))

    # Update last active
    session["last_active"] = now

    try:
        decoded = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
        username = decoded["username"]
    except jwt.ExpiredSignatureError:
        session.clear()
        flash("Session expired. Please log in again.")
        return redirect(url_for("login_page"))
    except jwt.InvalidTokenError:
        session.clear()
        flash("Invalid session. Please log in again.")
        return redirect(url_for("login_page"))

    session.clear()
    # return render_template("index.html", username=username)
    return redirect(url_for("index"))
    # session.clear()


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    # flash("You have been logged out.")
    # ✅ Proper redirect, no extra login.html instances
    return redirect(url_for("login_page"))


@app.route("/reset_session")
def reset_session():
    session.clear()
    flash("Session reset. Please log in again.")
    return redirect(url_for("login_page"))

# -------------------------
# Cache-Control for back/refresh
# -------------------------


@app.after_request
def add_header(response):
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


def _fetch_ssms_schema() -> pd.DataFrame:
    """Fetch INFORMATION_SCHEMA for AdventureWorks2022 (as in your code), cache it."""
    global _ssms_schema_cache
    now = datetime.utcnow()
    if _ssms_schema_cache["df"] is not None and _ssms_schema_cache["ts"] and now - _ssms_schema_cache["ts"] < timedelta(minutes=_SCHEMA_TTL_MIN):
        return _ssms_schema_cache["df"]

    data = []
    for s in ssms_servers:
        try:
            dbs = ["AdventureWorks2022"]  # mirror your Streamlit choice
            for db in dbs:
                conn = (
                    f"Driver={{ODBC Driver 17 for SQL Server}};"
                    f"Server={s['server']};Database={db};"
                    f"UID={s['username']};PWD={s['password']};Encrypt=no;"
                )
                engine = create_engine(
                    f"mssql+pyodbc:///?odbc_connect={urllib.parse.quote_plus(conn)}")
                df = pd.read_sql(
                    "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS",
                    engine,
                )
                df["SERVER"] = s["name"]
                df["DATABASE"] = db
                data.append(df)
        except Exception as e:
            print("SSMS Error:", e)

    schema_df = pd.concat(data, ignore_index=True) if data else pd.DataFrame()
    _ssms_schema_cache = {"df": schema_df, "ts": now}
    return schema_df


def _build_chat_context() -> str:
    conversation = []
    for msg in session.get("chat_history", []):
        if msg["role"] == "user":
            conversation.append(f"User: {msg['message']}")
        elif msg["role"] == "assistant":
            conversation.append(f"Assistant: {msg['message']}")
    return "\n".join(conversation)


@app.route("/download_csv")
def download_csv():
    if not session.get("query_result"):
        return "No data to download", 400

    df = pd.DataFrame(session["query_result"])
    csv_data = df.to_csv(index=False)

    return Response(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=query_results.csv"}
    )


def _sanitize_gemini_response(text: str) -> str:
    # remove stray divs
    text = re.sub(r"</?div[^>]*>", "", text or "")

    # Convert markdown (**bold**, *italics*, bullet points) to HTML
    html = markdown.markdown(text, extensions=["fenced_code", "tables"])
    return html.strip()


def _detect_mode(user_text: str) -> str:
    prompt = f"""
    You are an intent classifier.
    The user said: "{user_text}"

    Classify into exactly one:
    - Query(new request for data from DB)
    - Refinement (user explicitly asks to modify the last SQL, e.g. "add column", "also include", "filter by", "join with")
    - Descriptive (explain data, compare values, summarize without changing query)
    - Diagnostic
    - Predictive
    - Prescriptive

    IMPORTANT:
    - If the user asks to "explain", "summarize", "compare", "analyze", "why", or "insights", always pick **Descriptive** (NOT Refinement).
    - Only pick Refinement if user explicitly requests to **change the SQL query**.
    - Do not confuse analysis requests with query modification.

    Output only that one word.
    """
    try:
        return model.generate_content(prompt).text.strip()
    except Exception:
        return "Descriptive"


def _gen_join_queries(user_input: str, ssms_schema: str, history: str = "") -> str:
    user_input_add = user_input.strip().rstrip(".") + " from SSMS server"
    history_text = f"Conversation so far:\n{history}\n\n"
    prompt = f"""
    Their previous chat was:{history_text}

    Current user question:  "{user_input_add}"
    SSMS Schema: {ssms_schema}

    Understand the History and user_input_add. Follow STRICTLY:
      - You are given schema of one SQL Server (SSMS).
      - Write ONE SQL query using SSMS schema only to fetch data requested.
      - Do not rename or substitute any column.
      - Use fully qualified names: DATABASE.SCHEMA.TABLE.COLUMN
      - Use the database name in SELECT and all references.
      - If same column used more than once, give alias for duplicates.
      - Use valid SSMS syntax.
      - Label the query using:
            -- SSMS Query Start
            <SQL>
    """
    return model.generate_content(prompt).text


def _exec_query_return_df(sql_query: str) -> pd.DataFrame:
    cfg = ssms_servers[0]
    conn = (
        f"Driver={{ODBC Driver 17 for SQL Server}};"
        f"Server={cfg['server']};UID={cfg['username']};PWD={cfg['password']};"
        f"Encrypt=no;TrustServerCertificate=yes;"
    )
    eng = create_engine(
        f"mssql+pyodbc:///?odbc_connect={urllib.parse.quote_plus(conn)}")
    return pd.read_sql(sql_query, eng)


def _extract_tables_from_sql(sql: str) -> list:
    """
    Extract schema.table names from a SQL query.
    Returns a list of unique table references.
    """
    if not sql:
        return []

    # Capture Database.Schema.Table patterns
    matches = re.findall(
        r"\b([A-Za-z0-9_]+\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+)", sql, re.IGNORECASE)

    # Deduplicate while keeping order
    seen = set()
    tables = []
    for m in matches:
        if m.lower() not in seen:
            seen.add(m.lower())
            tables.append(m)
    return tables
# for windows authentication
# def _exec_query_return_df(sql_query: str) -> pd.DataFrame:

#     engine = create_engine(connection_url)
#     return pd.read_sql(sql_query, engine)


@app.before_request
def _ensure_session_defaults():
    # session.clear()
    session.setdefault("chat_history", [])
    session.setdefault("query_result", None)      # list[dict] or None
    session.setdefault("columns", [])             # list[str]
    session.setdefault("charts", [])              # list of {"code": str}
    session.setdefault("active_tab", "data")      # "data" | "viz"
    session.setdefault("filters", {})             # {col: [values]}
    session.setdefault("filter_cols", [])         # optional widgets
    session.modified = True


# ---------------------------
# Routes
# ---------------------------
@app.route("/", methods=["GET"])
def home():
    return redirect(url_for("index"))


@app.route("/app", methods=["GET", "POST"])
def index():
    # Check session
    token = session.get("token")
    last_active = session.get("last_active")

    if not token or not last_active:
        flash("Session expired. Please log in again.")
        return redirect(url_for("login_page"))

    # Check inactivity
    now = datetime.utcnow().timestamp()
    if now - last_active > SESSION_TIMEOUT:
        session.clear()
        flash("Session timed out after 20 minutes.")
        return redirect(url_for("login_page"))

    # Update last active
    session["last_active"] = now

    try:
        decoded = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
        username = decoded["username"]
    except jwt.ExpiredSignatureError:
        session.clear()
        flash("Session expired. Please log in again.")
        return redirect(url_for("login_page"))
    except jwt.InvalidTokenError:
        session.clear()
        flash("Invalid session. Please log in again.")
        return redirect(url_for("login_page"))

    _ensure_session_defaults()

    # Handle tab switch via query param ?tab=data|viz
    tab = request.args.get("tab")
    if tab in ("data", "viz"):
        session["active_tab"] = tab

    # POST from chat box
    if request.method == "POST":
        user_input = request.form.get("user_input", "").strip()
        if user_input:
            mode = _detect_mode(user_input)
            history_text = _build_chat_context()

            # Fetch schema (cached)
            schema_df = _fetch_ssms_schema()

            if mode == "Query":
                schema_text = re.sub(
                    r"\s{2,}", " ", schema_df.to_string(index=False).strip())
                sql_text = _gen_join_queries(
                    user_input, schema_text, history_text)
                cleaned_output = (sql_text or "").replace("sql", "").strip()
                match = re.search(r"--\s*SSMS Query Start\s*(.*)",
                                  cleaned_output, re.DOTALL | re.IGNORECASE)
                if match:
                    query = match.group(1).strip("`").rstrip(";").strip()
                    try:
                        df = _exec_query_return_df(query)
                        session["query_result"] = df.to_dict(orient="records")
                        session["last_sql"] = query   # ✅ update SQL
                        session["source_tables"] = _extract_tables_from_sql(
                            query)
                        # added to show data without clicking on tab
                        session["table_html"] = df.to_html(
                            classes="table table-striped table-sm") if not df.empty else None

                        session["columns"] = df.columns.tolist()
                        # Add chat messages
                        session["chat_history"].append(
                            {"role": "user", "message": user_input})
                        session["chat_history"].append(
                            {"role": "assistant", "message": "✅ Data fetched and ready to analyze"})
                        # Default to DATA tab after fetch
                        session["active_tab"] = "data"
                    except Exception as e:
                        session["chat_history"].append(
                            {"role": "assistant", "message": f"❌ Query failed: {e}"})
                else:
                    session["chat_history"].append(
                        {"role": "assistant", "message": "❌ Could not parse valid SQL query."})
            elif mode == "Refinement" and session.get("last_sql"):
                last_sql = session["last_sql"]
                prompt = f"""
                    Refine the following SQL query to include the requested changes.

                    Previous SQL:
                    {last_sql}

                    User refinement request: "{user_input}"

                    Rules:
                    - Keep all existing joins/conditions.
                    - Use fully qualified names with database and schema, e.g. AdventureWorks2022.Sales.SalesOrderHeader.OrderDate
                    - If you need to add columns from a related table, add the proper JOIN using AdventureWorks2022 schema.
                    - Do not invent mappings or assumptions.
                    - Output only the final SQL inside a comment block:
                    -- SSMS Query Start
                    <SQL>
                    """

                refined_sql = model.generate_content(prompt).text or ""
                match = re.search(r"--\sSSMS Query Start\s(.*)",
                                  refined_sql, re.DOTALL | re.IGNORECASE)
                if match:
                    query = match.group(1).strip("`").rstrip(";").strip()
                    try:
                        df = _exec_query_return_df(query)
                        session["query_result"] = df.to_dict(orient="records")
                        session["last_sql"] = query   # ✅ update SQL
                        session["columns"] = df.columns.tolist()
                        session["chat_history"].append(
                            {"role": "user", "message": user_input})
                        session["chat_history"].append(
                            {"role": "assistant", "message": "✅ Query refined and data updated"})
                    except Exception as e:
                        session["chat_history"].append(
                            {"role": "assistant", "message": f"❌ Refinement failed: {e}"})
                else:
                    session["chat_history"].append(
                        {"role": "assistant", "message": "❌ Could not refine SQL query."})

            else:
                # CHAT MODE: with or without data
                if session.get("query_result"):
                    df = pd.DataFrame(session["query_result"])
                    prompt = f"""
                    Conversation so far:
                    {history_text}

                    You are a data consultant. Analyze ALL the data and answer the user's question with clear, actionable insights.
                    - Do NOT output Python code.
                    - If asked for any calculation, consider the whole data.
                    - If user greets hi , hello then ask what can i help you with and only 3-4 lines
                    User question: "{user_input}"
                    Data:
                    {df.to_markdown(index=True)}

                    Respond in bullet points with clear insights.
                    """
                else:
                    prompt = f"""
                    Conversation so far:
                    {history_text}

                    You are a domain expert in all fields and Data Consultant expert.
                    User asked: "{user_input}"
                    Respond in 4-5 bullet points with useful analysis/suggestions.
                    """
                try:
                    reply = _sanitize_gemini_response(
                        model.generate_content(prompt).text)
                except Exception as e:
                    reply = f"❌ LLM error: {e}"
                session["chat_history"].append(
                    {"role": "user", "message": user_input})
                session["chat_history"].append(
                    {"role": "assistant", "message": reply})

        # ---------------- Dataframe from session ----------------
    df = pd.DataFrame(session.get("query_result") or [])

    # ---------------- Unique filter values ----------------
    unique_values = {}
    if not df.empty:
        for col in session.get("filter_cols", []):
            if col in df.columns:
                unique_values[col] = sorted(df[col].dropna().unique().tolist())

    # ---------------- Apply Filters ----------------
    selected_filter_cols = session.get("filter_cols", [])
    current_filters = session.get("filters", {})

    # Pre-select all values for newly selected columns if not already in filters
    for col in selected_filter_cols:
        if col not in current_filters:
            current_filters[col] = unique_values.get(col, [])

    # Save back to session
    session["filters"] = current_filters

    # Build filtered_df
    filtered_df = df.copy()
    for col, vals in session.get("filters", {}).items():
        if col not in filtered_df.columns:
            # Skip filter if column not in dataframe to avoid KeyError
            continue
        if vals:
            filtered_df = filtered_df[filtered_df[col].isin(vals)]

    # ---------------- Table (use filtered df) ----------------
    table_html = (
        filtered_df.to_html(classes="table table-striped table-sm")
        if not filtered_df.empty
        else None
    )

    # ---------------- Unique filter values ----------------
    unique_values = {}
    if not df.empty:
        for col in selected_filter_cols:
            if col in df.columns:
                unique_values[col] = sorted(df[col].dropna().unique().tolist())

    # ---------------- Charts (re-render with filtered df) ----------------
    charts_html = []
    if not df.empty and session.get("charts"):
        # Only last 6 charts
        charts_to_render = session["charts"][-6:]
        for idx, item in enumerate(charts_to_render):
            code = item.get("code", "")
            try:
                exec_globals = {"pd": pd, "np": np,
                                "px": px, "go": go, "df": filtered_df}
                exec(code, exec_globals)

                # 🔥 REPLACE old fig-handling with this snippet
                figs = [
                    v for k, v in exec_globals.items()
                    if re.match(r"fig\d*$", k) and isinstance(v, go.Figure)
                ]

                if figs:
                    for f in figs:
                        charts_html.append({
                            "html": pio.to_html(f, include_plotlyjs=False, full_html=False),
                            "index": len(session["charts"]) - len(charts_to_render) + idx
                        })

                else:
                    charts_html.append({
                        "html": "<div class='alert alert-warning'>No valid figure found.</div>",
                        "index": len(session["charts"]) - len(charts_to_render) + idx
                    })

            except Exception as e:
                charts_html.append({
                    "html": f"<div class='alert alert-warning'>Chart render failed: {e}</div>",
                    "index": len(session["charts"]) - len(charts_to_render) + idx
                })

    # ---------------- Render ----------------
    return render_template(
        "index.html",
        chat_history=session.get("chat_history", []),
        table_html=table_html,
        active_tab=session.get("active_tab", "data"),
        columns=session.get("columns", []),
        charts_html=charts_html,
        filter_cols=selected_filter_cols,
        current_filters=current_filters,
        unique_values=unique_values,
        source_tables=session.get("source_tables", []),   # ✅ NEW
    )


@app.route("/set_tab", methods=["POST"])
def set_tab():
    _ensure_session_defaults()
    tab = request.form.get("tab")
    if tab in ("data", "viz"):
        session["active_tab"] = tab
    return redirect(url_for("index", tab=tab))


@app.route("/create_chart", methods=["POST"])
def create_chart():
    # Check session validation like index route
    token = session.get("token")
    last_active = session.get("last_active")

    if not token or not last_active:
        flash("Session expired. Please log in again.")
        return redirect(url_for("login_page"))

    # Check inactivity
    now = datetime.utcnow().timestamp()
    if now - last_active > SESSION_TIMEOUT:
        session.clear()
        flash("Session timed out after 20 minutes.")
        return redirect(url_for("login_page"))

    # Update last active
    session["last_active"] = now

    try:
        decoded = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
        username = decoded["username"]
    except jwt.ExpiredSignatureError:
        session.clear()
        flash("Session expired. Please log in again.")
        return redirect(url_for("login_page"))
    except jwt.InvalidTokenError:
        session.clear()
        flash("Invalid session. Please log in again.")
        return redirect(url_for("login_page"))

    _ensure_session_defaults()

    # === Gather chart inputs ===
    x_cols = request.form.getlist("x_cols")
    y_cols = request.form.getlist("y_cols")
    chart_prompt = (request.form.get("chart_prompt") or "").strip()

    # Require data
    if not session.get("query_result"):
        flash("Please run a query first to have data to visualize.", "warning")
        session["active_tab"] = "viz"
        return redirect(url_for("index", tab="viz"))

    if not x_cols or not y_cols or not chart_prompt:
        flash("Select X & Y columns and enter a chart description.", "warning")
        session["active_tab"] = "viz"
        return redirect(url_for("index", tab="viz"))

    # === Base dataframe ===
    df = pd.DataFrame(session["query_result"])

    # ✅ Apply stored filters so new charts respect active filters
    filters = session.get("filters", {})
    for col, vals in filters.items():
        if vals:  # Only apply non-empty filters
            df = df[df[col].isin(vals)]

    # === Build chart prompt ===
    x_list = ", ".join(x_cols)
    y_list = ", ".join(y_cols)

    chart_gen_prompt = f"""
    You are a Python data visualization assistant.

    The user wants a chart based on this request: {chart_prompt}

    Selected columns from the DataFrame named df:
    - X-axis: {x_list}
    - Y-axis: {y_list}

    Instructions:
    - Use the existing DataFrame df as-is. Do not create or redefine df or mock data.
    - Use Plotly Express or Plotly Graph Objects.
    - If widgets are selected, integrate them where applicable (range slider, range selector, dropdown).
    - BEFORE plotting, drop any rows where required columns are null, NaN, or blank strings ('').
    - Output only the Python code inside a markdown code block.
    - Name figure(s) as fig, fig1, fig2... (Graph Objects Figure)
    """

    try:
        response = model.generate_content(chart_gen_prompt).text or ""
        # Regex to capture code inside blocks
        m = re.search(r"```(?:python)?(.*?)```", response,
                      re.DOTALL | re.IGNORECASE)
        if not m:
            flash("Couldn't parse chart code from LLM.", "danger")
        else:
            chart_code = m.group(1).strip()
            print('chart code', chart_code)

            # Ensure fig exists
            chart_code += "\nfig = fig if isinstance(fig, go.Figure) else fig()"
            print("modified chart code: ", chart_code)

            # Save chart code in session without resetting filters
            session["charts"].append({"code": chart_code})

            print("chart code was created in session", session["charts"])
            flash("Chart created!", "success")

    except Exception as e:
        flash(f"Chart generation failed: {e}", "danger")

    session["active_tab"] = "viz"

    return redirect(url_for("index", tab="viz"))


@app.route("/delete_chart/<int:chart_index>", methods=["POST"])
def delete_chart(chart_index: int):
    _ensure_session_defaults()
    charts = session.get("charts", [])
    if 0 <= chart_index < len(charts):
        charts.pop(chart_index)
        session["charts"] = charts
        # flash("Chart deleted.", "info")

    session["active_tab"] = "viz"
    fullscreen = request.args.get("fullscreen", "0")
    return redirect(url_for("index", tab="viz", fullscreen=fullscreen) + "#charts")
    # return redirect(url_for("index", tab="viz"))


@app.route("/apply_filters", methods=["POST"])
def apply_filters():
    # Check session validation like index route
    token = session.get("token")
    last_active = session.get("last_active")

    if not token or not last_active:
        flash("Session expired. Please log in again.")
        return redirect(url_for("login_page"))

    # Check inactivity
    now = datetime.utcnow().timestamp()
    if now - last_active > SESSION_TIMEOUT:
        session.clear()
        flash("Session timed out after 20 minutes.")
        return redirect(url_for("login_page"))

    # Update last active
    session["last_active"] = now

    try:
        decoded = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
        username = decoded["username"]
    except jwt.ExpiredSignatureError:
        session.clear()
        flash("Session expired. Please log in again.")
        return redirect(url_for("login_page"))
    except jwt.InvalidTokenError:
        session.clear()
        flash("Invalid session. Please log in again.")
        return redirect(url_for("login_page"))

    _ensure_session_defaults()

    # Which columns user checked
    selected_columns = request.form.getlist("filter_columns")
    session["filter_cols"] = selected_columns

    filters = {}
    for col in selected_columns:
        vals = request.form.getlist(f"filter_{col}")
        filters[col] = vals  # Include even if empty to allow unchecking all

    session["filters"] = filters
    session["active_tab"] = "viz"
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":

        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return index()  # just call index(), return full rendered HTML

    return redirect(url_for("index", tab="viz"))


if __name__ == "__main__":
    # Use host="0.0.0.0" if deploying on EC2
    app.run(debug=True, host="127.0.0.1", port=5000)
