import os
import json
import time
import sqlite3
from datetime import datetime
import streamlit as st
import pandas as pd

# =========================
# CONFIG
# =========================
APP_TITLE = "Analytics Adventure — Live Simulation"
DB_PATH = "simulation.db"

# One-way stage machine (no back steps)
STAGES = [
    {"key": "briefing", "label": "0) Briefing"},
    {"key": "questions", "label": "1) Question Gate"},
    {"key": "stats", "label": "2) Statistics"},
    {"key": "modeling", "label": "3) Modeling"},
    {"key": "decision", "label": "4) Decision"},
    {"key": "debrief", "label": "5) Debrief"},
]

# Instructor PIN (set env var in deployment; fallback is "1234" for local testing)
INSTRUCTOR_PIN = os.getenv("INSTRUCTOR_PIN", "1234")


# =========================
# DB UTIL
# =========================
def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn

def init_db():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            stage_idx INTEGER NOT NULL,
            last_updated TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS groups (
            group_id TEXT PRIMARY KEY,
            group_name TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS submissions (
            group_id TEXT NOT NULL,
            stage_key TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            locked INTEGER NOT NULL DEFAULT 0,
            submitted_at TEXT NOT NULL,
            PRIMARY KEY (group_id, stage_key),
            FOREIGN KEY (group_id) REFERENCES groups(group_id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS instructor_notes (
            stage_key TEXT PRIMARY KEY,
            summary_markdown TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    # Seed app_state
    cur.execute("SELECT COUNT(*) FROM app_state WHERE id=1")
    if cur.fetchone()[0] == 0:
        cur.execute(
            "INSERT INTO app_state (id, stage_idx, last_updated) VALUES (1, ?, ?)",
            (0, datetime.utcnow().isoformat())
        )

    conn.commit()
    conn.close()

def read_stage_idx():
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT stage_idx FROM app_state WHERE id=1")
    idx = cur.fetchone()[0]
    conn.close()
    return idx

def set_stage_idx(new_idx: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE app_state SET stage_idx=?, last_updated=? WHERE id=1",
        (new_idx, datetime.utcnow().isoformat())
    )
    conn.commit()
    conn.close()

def list_groups():
    conn = get_conn()
    df = pd.read_sql_query("SELECT group_id, group_name, created_at FROM groups ORDER BY created_at", conn)
    conn.close()
    return df

def upsert_group(group_id: str, group_name: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT group_id FROM groups WHERE group_id=?", (group_id,))
    exists = cur.fetchone() is not None
    if not exists:
        cur.execute(
            "INSERT INTO groups (group_id, group_name, created_at) VALUES (?, ?, ?)",
            (group_id, group_name, datetime.utcnow().isoformat())
        )
    conn.commit()
    conn.close()

def get_submission(group_id: str, stage_key: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT payload_json, locked, submitted_at
        FROM submissions
        WHERE group_id=? AND stage_key=?
    """, (group_id, stage_key))
    row = cur.fetchone()
    conn.close()
    if not row:
        return None
    return {
        "payload": json.loads(row[0]),
        "locked": bool(row[1]),
        "submitted_at": row[2],
    }

def save_submission(group_id: str, stage_key: str, payload: dict, lock: bool):
    conn = get_conn()
    cur = conn.cursor()

    # If already locked, do not allow overwrite
    cur.execute("""
        SELECT locked FROM submissions WHERE group_id=? AND stage_key=?
    """, (group_id, stage_key))
    row = cur.fetchone()
    if row and int(row[0]) == 1:
        conn.close()
        return False, "Already locked."

    cur.execute("""
        INSERT INTO submissions (group_id, stage_key, payload_json, locked, submitted_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(group_id, stage_key)
        DO UPDATE SET
            payload_json=excluded.payload_json,
            locked=excluded.locked,
            submitted_at=excluded.submitted_at
    """, (group_id, stage_key, json.dumps(payload), int(lock), datetime.utcnow().isoformat()))

    conn.commit()
    conn.close()
    return True, "Saved."

def submissions_for_stage(stage_key: str):
    conn = get_conn()
    df = pd.read_sql_query("""
        SELECT s.group_id, g.group_name, s.payload_json, s.locked, s.submitted_at
        FROM submissions s
        JOIN groups g ON g.group_id = s.group_id
        WHERE s.stage_key=?
        ORDER BY g.created_at
    """, conn, params=(stage_key,))
    conn.close()
    if df.empty:
        return df
    df["payload"] = df["payload_json"].apply(json.loads)
    return df.drop(columns=["payload_json"])

def get_instructor_note(stage_key: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT summary_markdown FROM instructor_notes WHERE stage_key=?", (stage_key,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else ""

def set_instructor_note(stage_key: str, summary_markdown: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO instructor_notes (stage_key, summary_markdown, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(stage_key)
        DO UPDATE SET summary_markdown=excluded.summary_markdown, updated_at=excluded.updated_at
    """, (stage_key, summary_markdown, datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()


# =========================
# UI HELPERS
# =========================
def stage_banner(stage_idx: int):
    st.markdown(f"### Current Stage: **{STAGES[stage_idx]['label']}**")
    st.progress((stage_idx) / (len(STAGES)-1) if len(STAGES) > 1 else 1.0)

def require_group_identity():
    st.sidebar.markdown("## Group Login")
    group_id = st.sidebar.text_input("Group ID (e.g., G1, TeamA)", value=st.session_state.get("group_id",""))
    group_name = st.sidebar.text_input("Group Name", value=st.session_state.get("group_name",""))
    if st.sidebar.button("Save / Join"):
        if not group_id.strip() or not group_name.strip():
            st.sidebar.error("Please enter both Group ID and Group Name.")
        else:
            st.session_state["group_id"] = group_id.strip()
            st.session_state["group_name"] = group_name.strip()
            upsert_group(st.session_state["group_id"], st.session_state["group_name"])
            st.sidebar.success("Joined.")
    return st.session_state.get("group_id"), st.session_state.get("group_name")

def instructor_login_panel():
    st.sidebar.markdown("---")
    st.sidebar.markdown("## Instructor")
    pin = st.sidebar.text_input("Instructor PIN", type="password", value=st.session_state.get("pin",""))
    if st.sidebar.button("Unlock Instructor Controls"):
        st.session_state["pin"] = pin
        if pin == INSTRUCTOR_PIN:
            st.session_state["is_instructor"] = True
            st.sidebar.success("Instructor mode enabled.")
        else:
            st.session_state["is_instructor"] = False
            st.sidebar.error("Wrong PIN.")
    return st.session_state.get("is_instructor", False)


# =========================
# STAGE FORMS (GROUP SIDE)
# =========================
def form_questions(group_id: str):
    st.markdown("## Question Gate")
    st.write("Ask up to **5** questions. Prioritize what you need to make a decision later.")
    sub = get_submission(group_id, "questions")
    locked = sub["locked"] if sub else False
    existing = sub["payload"] if sub else {}

    q = []
    for i in range(5):
        q.append(st.text_input(f"Question {i+1}", value=existing.get("questions", [""]*5)[i] if existing.get("questions") else "" , disabled=locked))

    assumptions = st.text_area("Key assumptions (optional)", value=existing.get("assumptions",""), disabled=locked)

    col1, col2 = st.columns(2)
    with col1:
        if st.button("Save (not locked)", disabled=locked):
            ok, msg = save_submission(group_id, "questions", {"questions": q, "assumptions": assumptions}, lock=False)
            st.success(msg) if ok else st.error(msg)
    with col2:
        if st.button("Lock answers (no changes)", disabled=locked):
            ok, msg = save_submission(group_id, "questions", {"questions": q, "assumptions": assumptions}, lock=True)
            st.success("Locked.") if ok else st.error(msg)

    if locked:
        st.info(f"Locked at {sub['submitted_at']}")

def form_stats(group_id: str):
    st.markdown("## Statistics Choices")
    st.write("Pick what you will compute/use, and what it means for your reasoning.")
    sub = get_submission(group_id, "stats")
    locked = sub["locked"] if sub else False
    existing = sub["payload"] if sub else {}

    variables = st.multiselect(
        "Variables you think matter",
        ["profit_usd", "revenue_usd", "transactions", "avg_basket_usd", "discount_rate", "ad_spend_usd", "staff_hours", "satisfaction_score", "segment"],
        default=existing.get("variables", []),
        disabled=locked
    )

    stats_used = st.multiselect(
        "Statistics you plan to use",
        ["mean", "median", "variance/std", "trend (time)", "segment breakdown", "correlations"],
        default=existing.get("stats_used", []),
        disabled=locked
    )

    interpretation = st.text_area(
        "Interpretation plan: what will these stats tell you (and not tell you)?",
        value=existing.get("interpretation",""),
        disabled=locked
    )

    col1, col2 = st.columns(2)
    with col1:
        if st.button("Save (not locked)", disabled=locked):
            ok, msg = save_submission(group_id, "stats", {"variables": variables, "stats_used": stats_used, "interpretation": interpretation}, lock=False)
            st.success(msg) if ok else st.error(msg)
    with col2:
        if st.button("Lock choices (no changes)", disabled=locked):
            ok, msg = save_submission(group_id, "stats", {"variables": variables, "stats_used": stats_used, "interpretation": interpretation}, lock=True)
            st.success("Locked.") if ok else st.error(msg)

    if locked:
        st.info(f"Locked at {sub['submitted_at']}")

def form_modeling(group_id: str):
    st.markdown("## Modeling Choices")
    st.write("Choose a model approach and justify it. You may also choose **no model** (and defend why).")
    sub = get_submission(group_id, "modeling")
    locked = sub["locked"] if sub else False
    existing = sub["payload"] if sub else {}

    outcome = st.selectbox(
        "Outcome variable (Y)",
        ["profit_usd", "revenue_usd", "profit_margin", "transactions"],
        index=["profit_usd", "revenue_usd", "profit_margin", "transactions"].index(existing.get("outcome","profit_usd")),
        disabled=locked
    )

    model_type = st.selectbox(
        "Model type",
        ["No model (reasoned decision)", "Simple regression", "Multiple regression", "Stepwise regression"],
        index=["No model (reasoned decision)", "Simple regression", "Multiple regression", "Stepwise regression"].index(existing.get("model_type","Multiple regression")),
        disabled=locked
    )

    predictors = st.multiselect(
        "Predictors (X variables)",
        ["discount_rate", "ad_spend_usd", "staff_hours", "satisfaction_score", "transactions", "avg_basket_usd", "segment"],
        default=existing.get("predictors", []),
        disabled=locked
    )

    assumptions = st.text_area(
        "Assumptions & risks (multicollinearity, bias, causality, etc.)",
        value=existing.get("assumptions",""),
        disabled=locked
    )

    col1, col2 = st.columns(2)
    with col1:
        if st.button("Save (not locked)", disabled=locked):
            ok, msg = save_submission(group_id, "modeling", {"outcome": outcome, "model_type": model_type, "predictors": predictors, "assumptions": assumptions}, lock=False)
            st.success(msg) if ok else st.error(msg)
    with col2:
        if st.button("Lock model choice (no changes)", disabled=locked):
            ok, msg = save_submission(group_id, "modeling", {"outcome": outcome, "model_type": model_type, "predictors": predictors, "assumptions": assumptions}, lock=True)
            st.success("Locked.") if ok else st.error(msg)

    if locked:
        st.info(f"Locked at {sub['submitted_at']}")

def form_decision(group_id: str):
    st.markdown("## Final Decision — Budget Allocation")
    st.write("Allocate up to **$100,000**. Once locked, it’s final.")

    sub = get_submission(group_id, "decision")
    locked = sub["locked"] if sub else False
    existing = sub["payload"] if sub else {}

    # Levers
    st.markdown("### Levers")
    ad = st.number_input("Advertising ($)", min_value=0, step=5000, value=int(existing.get("advertising", 0)), disabled=locked)
    disc = st.number_input("Discount program ($)", min_value=0, step=5000, value=int(existing.get("discounts", 0)), disabled=locked)
    staff = st.number_input("Staffing ($)", min_value=0, step=5000, value=int(existing.get("staffing", 0)), disabled=locked)
    service = st.number_input("Service improvement ($)", min_value=0, step=5000, value=int(existing.get("service", 0)), disabled=locked)

    total = ad + disc + staff + service
    st.metric("Total Spend", f"${total:,.0f}")
    if total > 100000:
        st.error("Over budget. You must be ≤ $100,000 to save/lock.")

    rationale = st.text_area("Rationale (tie to your analysis)", value=existing.get("rationale",""), disabled=locked)

    col1, col2 = st.columns(2)
    with col1:
        if st.button("Save (not locked)", disabled=locked or (total > 100000)):
            ok, msg = save_submission(group_id, "decision", {
                "advertising": ad, "discounts": disc, "staffing": staff, "service": service,
                "total": total, "rationale": rationale
            }, lock=False)
            st.success(msg) if ok else st.error(msg)
    with col2:
        if st.button("Lock decision (final)", disabled=locked or (total > 100000)):
            ok, msg = save_submission(group_id, "decision", {
                "advertising": ad, "discounts": disc, "staffing": staff, "service": service,
                "total": total, "rationale": rationale
            }, lock=True)
            st.success("Decision locked.") if ok else st.error(msg)

    if locked:
        st.info(f"Locked at {sub['submitted_at']}")


# =========================
# INSTRUCTOR PANELS
# =========================
def instructor_stage_controls(stage_idx: int):
    st.markdown("## Instructor Controls")
    st.write("Stages are **one-way only**. No going back.")

    col1, col2 = st.columns([1, 2])
    with col1:
        if stage_idx < len(STAGES)-1:
            if st.button("Advance to next stage ▶"):
                set_stage_idx(stage_idx + 1)
                st.success(f"Moved to {STAGES[stage_idx+1]['label']}")
                st.rerun()
        else:
            st.info("Already at final stage.")

    with col2:
        st.caption("Tip: Use this when you're ready to freeze the class and move forward together.")

def instructor_summary_editor(stage_key: str):
    st.markdown("## Instructor Summary Broadcast")
    st.write("This summary will be visible to all groups (read-only).")

    current = get_instructor_note(stage_key)
    txt = st.text_area("Summary (markdown supported)", value=current, height=200)
    if st.button("Save summary for this stage"):
        set_instructor_note(stage_key, txt)
        st.success("Saved.")

def instructor_live_summary(stage_key: str):
    st.markdown("## Live Snapshot of Group Choices")
    df = submissions_for_stage(stage_key)
    if df.empty:
        st.info("No submissions yet for this stage.")
        return

    # Compact view
    rows = []
    for _, r in df.iterrows():
        payload = r["payload"]
        rows.append({
            "Group": r["group_name"],
            "Locked": "✅" if r["locked"] else "⏳",
            "Submitted": r["submitted_at"],
            "Key choices": json.dumps(payload)[:180] + ("…" if len(json.dumps(payload)) > 180 else "")
        })
    st.dataframe(pd.DataFrame(rows), use_container_width=True)

def show_instructor_broadcast(stage_key: str):
    note = get_instructor_note(stage_key)
    if note.strip():
        st.markdown("## Instructor Broadcast")
        st.markdown(note)


# =========================
# MAIN APP
# =========================
def main():
    st.set_page_config(page_title=APP_TITLE, layout="wide")
    init_db()

    st.title(APP_TITLE)

    # Sidebar: group identity + instructor unlock
    group_id, group_name = require_group_identity()
    is_instructor = instructor_login_panel()

    # Shared stage (global)
    stage_idx = read_stage_idx()
    stage_key = STAGES[stage_idx]["key"]

    stage_banner(stage_idx)

    # Broadcast summary (visible to all)
    show_instructor_broadcast(stage_key)

    # Main body layout
    left, right = st.columns([2, 1])

    with right:
        st.markdown("## Simulation Status")
        st.write(f"**Stage:** {STAGES[stage_idx]['label']}")
        st.write(f"**Your group:** {group_name or '—'}")
        st.write("**No-backstep rule:** once you lock, you cannot edit.")
        st.markdown("---")
        st.markdown("## Group Roster")
        roster = list_groups()
        st.dataframe(roster[["group_id","group_name"]], use_container_width=True)

        # Instructor controls in sidebar-style panel
        if is_instructor:
            st.markdown("---")
            instructor_stage_controls(stage_idx)

    with left:
        # If group not joined yet, block forms
        if not group_id or not group_name:
            st.warning("Enter Group ID and Group Name in the sidebar to begin.")
            st.stop()

        # Show stage-specific group form
        if stage_key == "briefing":
            st.markdown("## Briefing")
            st.write(
                "You are consultants for a retail chain. Profits fell last quarter. "
                "Management wants action now. You’ll proceed through stages controlled by the instructor."
            )
            st.info("Wait for instructor to advance to Question Gate.")

        elif stage_key == "questions":
            form_questions(group_id)

        elif stage_key == "stats":
            form_stats(group_id)

        elif stage_key == "modeling":
            form_modeling(group_id)

        elif stage_key == "decision":
            form_decision(group_id)

        elif stage_key == "debrief":
            st.markdown("## Debrief")
            st.write("Instructor will discuss outcomes and reasoning quality. No further submissions.")
            st.markdown("### Your Locked Submissions")
            for s in ["questions","stats","modeling","decision"]:
                sub = get_submission(group_id, s)
                if not sub:
                    st.write(f"- **{s}**: (none)")
                else:
                    st.write(f"- **{s}**: {'✅ locked' if sub['locked'] else '⏳ not locked'} @ {sub['submitted_at']}")
                    st.code(json.dumps(sub["payload"], indent=2), language="json")

    # Instructor-only: live snapshot + broadcast editor
    if is_instructor:
        st.markdown("---")
        st.markdown("# Instructor Console")
        colA, colB = st.columns([1,1])
        with colA:
            instructor_live_summary(stage_key)
        with colB:
            instructor_summary_editor(stage_key)


if __name__ == "__main__":
    main()
