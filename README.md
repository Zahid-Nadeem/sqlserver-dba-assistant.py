# SQL Server DBA AI Agent

A read-only AI assistant for SQL Server. Ask DBA questions in plain English, or use the desktop app's one-click checks and daily health-check report. A Gemini-powered agent picks the right tool, runs it against your instance, and summarizes the result.

Built with Python, LangChain/LangGraph, pyodbc, Tkinter and the Google Gemini API.

> **Status:** personal learning project. Read-only by design. Use it on a dev or test instance first.

## Features

**Chat agent** (command line or desktop app)

| Tool | What it checks |
|---|---|
| `list_databases` | Databases with state, recovery model and size |
| `last_backups` | Last full, differential and log backup per database |
| `current_blocking` | Sessions that are blocked and who is blocking them |
| `failed_agent_jobs_last_24h` | SQL Server Agent jobs that failed in the last 24 hours |
| `top_expensive_queries` | Top 10 cached queries by CPU time |
| `index_fragmentation` | Index fragmentation per database (REORGANIZE / REBUILD candidates) |
| `missing_indexes` | Missing-index suggestions, to review rather than blindly apply |
| `run_select` | A guarded, single-statement, read-only SELECT |

**Desktop app** (`dba_agent_gui.py`)

- Chat window with the agent, with quick-check buttons for the common tasks
- **Run health check now:** runs every check, asks Gemini for a short OK / WARNING / CRITICAL summary, and saves a Markdown report in `reports/`
- **Schedule daily...:** creates a Windows Task Scheduler job that runs the health check every day at a time you choose (runs when the PC is next on if it was off)
- Headless mode for the scheduler: `python dba_agent_gui.py --healthcheck`

Example questions:

- "List all databases and their sizes"
- "When was each database last backed up, and does anything look overdue?"
- "Is anything blocking right now?"
- "Which indexes need a rebuild?"

## Screenshots

Example output from the agent and desktop app is in the [`Screenshots_DummyData`](Screenshots_DummyData) folder. All screenshots were taken against a test database with **dummy data**; no real company, customer or server information is shown.

## How it works

1. You ask a question (command line or desktop app), or the scheduler starts a health check.
2. Gemini decides which tool to call.
3. Python runs the query against SQL Server through pyodbc.
4. Gemini summarizes the result in plain language.

## Safety and privacy

- The agent connects with a **dedicated read-only SQL login**. This is the real protection.
- `run_select` also rejects anything that is not a single SELECT (no INSERT, UPDATE, DELETE, DDL, EXEC and similar).
- The system prompt tells the model to propose T-SQL for changes but never claim to have run it.
- Questions, query results and health-check output (which can include database names and query text) are sent to the Gemini API. Do not give the agent access to sensitive data.
- Credentials live in a local `.env` file that is **never committed**. Generated reports in `reports/` are also excluded from Git.

## Prerequisites

- Windows with Python 3.10 or newer (the scheduler feature uses Windows Task Scheduler; Tkinter ships with Python)
- [Microsoft ODBC Driver 18 for SQL Server](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server)
- A SQL Server instance with SQL authentication enabled (mixed mode)
- A Gemini API key from [Google AI Studio](https://aistudio.google.com)

## Setup

```bash
# 1. Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\activate

# 2. Install dependencies
python -m pip install -r requirements.txt
```

### 3. Create the read-only SQL login

Run in SSMS as an administrator (change the password and `YourDb`):

```sql
CREATE LOGIN dba_agent WITH PASSWORD = 'use-a-strong-password';
GRANT VIEW SERVER STATE TO dba_agent;
GRANT VIEW ANY DEFINITION TO dba_agent;

USE msdb;
CREATE USER dba_agent FOR LOGIN dba_agent;
ALTER ROLE db_datareader ADD MEMBER dba_agent;

-- Repeat for each user database the agent may query
USE YourDb;
CREATE USER dba_agent FOR LOGIN dba_agent;
ALTER ROLE db_datareader ADD MEMBER dba_agent;
GRANT VIEW DATABASE STATE TO dba_agent;
```

### 4. Configure your settings

Copy `.env.example` to `.env` and fill in your values:

```
GOOGLE_API_KEY=your-gemini-api-key
GEMINI_MODEL=gemini-3.6-flash
MSSQL_SERVER=YOUR-PC-NAME\SQLEXPRESS
MSSQL_USER=dba_agent
MSSQL_PASSWORD=your-password

# Optional: limit fragmentation / missing-index scans to these databases
# HEALTHCHECK_DBS=Db1,Db2
```

Find the exact server name by running `SELECT @@SERVERNAME;` in SSMS. Model names change often, so update `GEMINI_MODEL` if Google retires the one you use.

## Usage

Desktop app:

```bash
python dba_agent_gui.py
```

Command-line chat:

```bash
python sqlserver_dba_agent.py
```

One-off health check without a window (this is what the daily schedule runs):

```bash
python dba_agent_gui.py --healthcheck
```

Reports are saved as `reports/health_YYYY-MM-DD_HHMM.md`. Scheduler errors go to `reports/scheduler.log`.

## Project structure

```
.
├── sqlserver_dba_agent.py   # Agent, tools and SQL guard
├── dba_agent_gui.py         # Desktop app, health-check report, scheduler
├── requirements.txt         # Python dependencies
├── .env.example             # Template for your local settings
├── .gitignore               # Keeps .env, .venv and reports out of Git
├── Screenshots_DummyData/   # Example output (dummy data only)
└── README.md
```

## Troubleshooting

| Problem | Likely fix |
|---|---|
| `Could not open a connection to SQL Server [53]` | Wrong server name; check `SELECT @@SERVERNAME;`, and that the SQL Server service and TCP/IP are enabled |
| `Login failed for user 'dba_agent'` | Login not created, or SQL authentication is disabled |
| Gemini `API key not valid` | Upgrade packages: `pip install -U langchain-google-genai google-genai`; check the `.env` line has no quotes or spaces |
| Gemini `404 model not found` | Set `GEMINI_MODEL` to a current model name |
| Gemini `503 high demand` | Temporary; retry or switch model. The health check still saves its raw findings if the AI summary fails |
| `No module named ...` (including in the desktop app) | You are running a different Python than the one with the packages. Activate `.venv`, run `python -m pip install -r requirements.txt`, then start the app from that same terminal |
| Daily schedule does not run | Open Task Scheduler and check the "DBA Agent Daily Health Check" task; see `reports/scheduler.log` |

## Roadmap

- Disk space and log growth monitoring
- Approval-gated write actions using a separate, narrowly scoped login
- MCP server wrapper

## Disclaimer

Provided as-is for learning and personal use. Review any T-SQL the agent suggests before running it, and test on non-production systems first.
