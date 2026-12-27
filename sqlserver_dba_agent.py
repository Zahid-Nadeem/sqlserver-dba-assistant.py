from dotenv import load_dotenv
load_dotenv(override=True)
"""
SQL Server DBA agent - v1 (READ-ONLY)

Install:
    pip install pyodbc langchain-google-genai langgraph
    (plus Microsoft ODBC Driver 17/18 for SQL Server on your machine)

Environment variables:
    GOOGLE_API_KEY   - Gemini key from Google AI Studio
    MSSQL_SERVER     - e.g. localhost\\SQLEXPRESS or 192.168.1.10,1433
    MSSQL_USER       - a READ-ONLY login (see setup notes below)
    MSSQL_PASSWORD

One-time setup on SQL Server (run as sysadmin):
    CREATE LOGIN dba_agent WITH PASSWORD = 'use-a-strong-password';
    GRANT VIEW SERVER STATE TO dba_agent;
    GRANT VIEW ANY DEFINITION TO dba_agent;
    -- msdb access for backup/job history:
    USE msdb; CREATE USER dba_agent FOR LOGIN dba_agent;
    ALTER ROLE db_datareader ADD MEMBER dba_agent;
    -- for each user database you want it to query:
    -- USE YourDb; CREATE USER dba_agent FOR LOGIN dba_agent;
    -- ALTER ROLE db_datareader ADD MEMBER dba_agent;
"""
import os
import re
import pyodbc
from langchain_core.tools import tool
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.prebuilt import create_react_agent

MAX_ROWS = 50

CONN_STR = (
    "DRIVER={ODBC Driver 18 for SQL Server};"
    f"SERVER={os.environ['MSSQL_SERVER']};"
    "DATABASE=master;"
    f"UID={os.environ['MSSQL_USER']};"
    f"PWD={os.environ['MSSQL_PASSWORD']};"
    "TrustServerCertificate=yes;"
)


def get_databases(user_only: bool = True) -> list:
    """Names of ONLINE databases (user databases only by default)."""
    sql = "SELECT name FROM sys.databases WHERE state_desc = 'ONLINE'"
    if user_only:
        sql += " AND database_id > 4"
    with pyodbc.connect(CONN_STR, timeout=10) as conn:
        return [r[0] for r in conn.cursor().execute(sql + " ORDER BY name")]


def run_query(sql: str, params: tuple = (), database: str = "master") -> str:
    """Run a query and return up to MAX_ROWS rows as plain text."""
    conn_str = CONN_STR
    if database != "master":
        conn_str = CONN_STR.replace(
            "DATABASE=master;", "DATABASE={" + database.replace("}", "}}") + "};")
    try:
        with pyodbc.connect(conn_str, timeout=10) as conn:
            cur = conn.cursor()
            cur.execute(sql, params)
            if cur.description is None:
                return "Statement executed (no result set)."
            cols = [c[0] for c in cur.description]
            rows = cur.fetchmany(MAX_ROWS)
            if not rows:
                return "No rows returned."
            lines = [" | ".join(cols)]
            lines += [" | ".join("" if v is None else str(v) for v in r) for r in rows]
            return "\n".join(lines)
    except Exception as e:
        return f"SQL error: {e}"


# ---------- Guard for free-form SQL (defence in depth; the real guard is the read-only login) ----------
FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|merge|grant|revoke|deny|"
    r"exec|execute|into|backup|restore|shutdown|reconfigure|kill|dbcc|openrowset|opendatasource)\b",
    re.IGNORECASE,
)


def is_safe_select(sql: str) -> bool:
    s = re.sub(r"--.*?$|/\*.*?\*/", "", sql, flags=re.S | re.M).strip().rstrip(";")
    if ";" in s:  # no stacked statements
        return False
    if not re.match(r"^(select|with)\b", s, re.IGNORECASE):
        return False
    return not FORBIDDEN.search(s)


# ---------- Tools ----------
@tool
def list_databases() -> str:
    """List all databases with state, recovery model and size in MB."""
    return run_query("""
        SELECT d.name, d.state_desc, d.recovery_model_desc,
               CAST(SUM(mf.size) * 8.0 / 1024 AS DECIMAL(18,1)) AS size_mb
        FROM sys.databases d
        JOIN sys.master_files mf ON mf.database_id = d.database_id
        GROUP BY d.name, d.state_desc, d.recovery_model_desc
        ORDER BY size_mb DESC""")


@tool
def last_backups() -> str:
    """Show the most recent FULL, DIFF and LOG backup time for every database."""
    return run_query("""
        SELECT d.name,
          MAX(CASE WHEN b.type='D' THEN b.backup_finish_date END) AS last_full,
          MAX(CASE WHEN b.type='I' THEN b.backup_finish_date END) AS last_diff,
          MAX(CASE WHEN b.type='L' THEN b.backup_finish_date END) AS last_log
        FROM sys.databases d
        LEFT JOIN msdb.dbo.backupset b ON b.database_name = d.name
        WHERE d.name <> 'tempdb'
        GROUP BY d.name ORDER BY d.name""")


@tool
def current_blocking() -> str:
    """Show sessions that are currently blocked and who is blocking them."""
    return run_query("""
        SELECT r.session_id, r.blocking_session_id, r.wait_type, r.wait_time,
               DB_NAME(r.database_id) AS db, SUBSTRING(t.text, 1, 300) AS sql_text
        FROM sys.dm_exec_requests r
        CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) t
        WHERE r.blocking_session_id <> 0""")


@tool
def failed_agent_jobs_last_24h() -> str:
    """List SQL Server Agent jobs that failed in the last 24 hours."""
    return run_query("""
        SELECT j.name AS job_name, h.run_date, h.run_time, LEFT(h.message, 300) AS message
        FROM msdb.dbo.sysjobhistory h
        JOIN msdb.dbo.sysjobs j ON j.job_id = h.job_id
        WHERE h.step_id = 0 AND h.run_status = 0
          AND h.run_date >= CONVERT(INT, CONVERT(CHAR(8), DATEADD(DAY, -1, GETDATE()), 112))
        ORDER BY h.run_date DESC, h.run_time DESC""")


@tool
def top_expensive_queries() -> str:
    """Top 10 cached queries by total CPU time (since plan cache was last cleared)."""
    return run_query("""
        SELECT TOP 10 qs.execution_count,
               qs.total_worker_time / 1000 AS total_cpu_ms,
               qs.total_elapsed_time / qs.execution_count / 1000 AS avg_elapsed_ms,
               SUBSTRING(st.text, 1, 300) AS sql_text
        FROM sys.dm_exec_query_stats qs
        CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st
        ORDER BY qs.total_worker_time DESC""")


@tool
def index_fragmentation(database: str, min_pages: int = 1000,
                        min_fragmentation_pct: float = 10.0) -> str:
    """Check index fragmentation in ONE database (pass its exact name). Lists indexes with
    at least min_pages pages and min_fragmentation_pct % fragmentation, worst first, with a
    suggested action (REORGANIZE for 10-30%, REBUILD above 30%). Small indexes are ignored
    because their fragmentation is not meaningful."""
    names = {n.lower(): n for n in get_databases(user_only=False)}
    real = names.get(database.strip().lower())
    if real is None:
        return f"Database '{database}' not found or not online. Available: " + ", ".join(names.values())
    return run_query("""
        SELECT TOP 25
               OBJECT_SCHEMA_NAME(ips.object_id) AS schema_name,
               OBJECT_NAME(ips.object_id) AS table_name,
               i.name AS index_name, ips.index_type_desc, ips.page_count,
               CAST(ips.avg_fragmentation_in_percent AS DECIMAL(5,1)) AS frag_pct,
               CASE WHEN ips.avg_fragmentation_in_percent > 30
                    THEN 'REBUILD' ELSE 'REORGANIZE' END AS suggestion
        FROM sys.dm_db_index_physical_stats(DB_ID(), NULL, NULL, NULL, 'LIMITED') ips
        JOIN sys.indexes i ON i.object_id = ips.object_id AND i.index_id = ips.index_id
        WHERE ips.index_id > 0 AND ips.page_count >= ?
          AND ips.avg_fragmentation_in_percent >= ?
        ORDER BY ips.avg_fragmentation_in_percent DESC""",
        (int(min_pages), float(min_fragmentation_pct)), database=real)


@tool
def missing_indexes(database: str = "") -> str:
    """Top 15 missing-index suggestions from SQL Server's own statistics, ranked by estimated
    benefit. Optionally filter to one database name. These are hints only: they reset when
    SQL Server restarts and should be reviewed (overlap with existing indexes, write cost)
    before anything is created."""
    return run_query("""
        SELECT TOP 15 DB_NAME(mid.database_id) AS db, mid.statement AS table_name,
               mid.equality_columns, mid.inequality_columns, mid.included_columns,
               migs.user_seeks, migs.user_scans,
               CAST(migs.avg_user_impact AS DECIMAL(5,1)) AS avg_impact_pct,
               CAST(migs.avg_total_user_cost * migs.avg_user_impact
                    * (migs.user_seeks + migs.user_scans) AS BIGINT) AS benefit_score
        FROM sys.dm_db_missing_index_details mid
        JOIN sys.dm_db_missing_index_groups mig ON mig.index_handle = mid.index_handle
        JOIN sys.dm_db_missing_index_group_stats migs ON migs.group_handle = mig.index_group_handle
        WHERE mid.database_id > 4 AND (? = '' OR DB_NAME(mid.database_id) = ?)
        ORDER BY benefit_score DESC""", (database.strip(), database.strip()))


@tool
def run_select(sql: str) -> str:
    """Run a read-only SELECT query (single statement). Writes/DDL are rejected."""
    if not is_safe_select(sql):
        return "Rejected: only a single read-only SELECT is allowed."
    return run_query(sql)


TOOLS = [list_databases, last_backups, current_blocking,
         failed_agent_jobs_last_24h, top_expensive_queries,
         index_fragmentation, missing_indexes, run_select]

SYSTEM_PROMPT = (
    "You are a careful SQL Server DBA assistant. Use the tools to inspect the server. "
    "You only have read-only access. Never invent results; if a tool errors, say so. "
    "For any change (index, kill session, backup, config), propose the exact T-SQL "
    "and explain the risk, but do NOT claim to have executed it."
)

llm = ChatGoogleGenerativeAI(model=os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                             temperature=0, max_retries=6, timeout=60)
agent = create_react_agent(llm, TOOLS, prompt=SYSTEM_PROMPT)


def ask(question: str) -> str:
    result = agent.invoke({"messages": [("user", question)]})
    content = result["messages"][-1].content
    if isinstance(content, list):  # Gemini sometimes returns content blocks
        content = "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return content


if __name__ == "__main__":
    while True:
        q = input("\nDBA question (or 'quit'): ").strip()
        if q.lower() in {"quit", "exit"}:
            break
        print(ask(q))
