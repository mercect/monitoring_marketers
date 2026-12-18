# review.py — Supervisor review: the decisions log in the Google Sheet.
# -----------------------------------------------------------------------------
# The supervisor labels cases from the dashboard instead of the SurveyCTO Data
# Team Correction form. Every label is ONE ROW appended to a `decisions` tab in
# the project's Google Sheet. Rows are never overwritten: the newest row for a
# pid is the one that counts, and the full history stays in the tab, which the
# cleaning code reads through its CSV link (it picks the observation to keep).
#
# Two kinds of entry (sup_type):
#   validation - every case an ENUMERATOR closed (0_IN/0_UN/0_WN/0_R/0_OC) or
#                completed (1). Actions: confirmed, corrected, sent_back.
#   decision   - an open case in the Resume or Review queue. Actions: closed,
#                keep_trying.
#
# What each action does to the dashboard (apply_decisions):
#   confirmed  closure -> a supervisor closure row with the same code (FINAL)
#              complete -> nothing to add, a completion is already final
#   corrected  -> a supervisor closure row with the new 0_ code (FINAL); on a
#                 complete it carries sup_override=1 so it beats the completion
#   sent_back  -> a supervisor RE-OPEN row: the pid goes back to the state of
#                 its last open submission, so it returns to the queue it came
#                 from; the comment shows to the enumerators as a note
#   closed     -> a supervisor closure row with the chosen 0_ code (FINAL)
#   keep_trying-> nothing added; the comment shows to the enumerators as a note
#
# Writing needs a Google service account with Editor access to the Sheet (see
# secrets.toml.example). Reading the log uses the same account. Without it the
# tab still lists what is waiting, but nothing can be saved.
# -----------------------------------------------------------------------------
import hmac
import json
import re
from datetime import datetime, timezone

import pandas as pd
import streamlit as st

from rollup import status_for, _to_dt

TAB = "decisions"
# assigned_to was added for first assignments (assign.py), then assigned_list
# and call_order (the pid's call list and its place in it, filled in on every
# save from the roster). Older logs lack them: the header is extended on the
# next save, and reading pads it.
COLUMNS = ["sup_time", "sup_by", "pid", "sup_type", "sup_action",
           "sup_callcode", "sup_comment", "sup_ref_key", "assigned_to",
           "assigned_list", "call_order", "old_pid"]

# pid -> (assigned_list, call_order), set by the app from the roster so every
# saved row carries them without each form having to pass them.
_PID_INFO = {}


def set_pid_info(roster):
    """Remember each pid's call list and call order (see append_decisions)."""
    global _PID_INFO
    if roster is None or "pid" not in roster.columns:
        return
    def txt(v):
        t = "" if pd.isna(v) else str(v).strip()
        return t[:-2] if t.endswith(".0") else ("" if t.lower() == "nan" else t)
    lst = roster["assigned_list"] if "assigned_list" in roster.columns else pd.Series("", index=roster.index)
    order = roster["call_order"] if "call_order" in roster.columns else pd.Series("", index=roster.index)
    _PID_INFO = {str(p).strip(): (txt(a), txt(o)) for p, a, o in zip(roster["pid"], lst, order)}

TYPES = {"validation": {"confirmed", "corrected", "sent_back"},
         # reopened = any closed case put back to work by the supervisor
         # send_form = the supervisor tells the enumerator to send a saved
         # partial form now (from ▶️ To be resumed): the supervisor decides
         # which partials are sent, not the enumerator
         "decision": {"closed", "keep_trying", "reopened", "send_form"},
         # a pid handed out for its first call (assign.py); changes no status.
         # unassigned = a supervisor undid it before anyone called the pid
         "assignment": {"assigned", "unassigned"},
         # the supervisor confirms they acted on a case in To be revised;
         # changes no status, note or queue
         "followup": {"actioned"},
         # a To fix item (Calls summary) the supervisor has seen and can do
         # nothing more about; changes no status, note or queue
         "ack": {"seen"},
         # a submission saved under the wrong pid: pid = the right one,
         # old_pid = the one it was saved under, sup_ref_key = its KEY.
         # Applied to the submissions before anything else (apply_pid_fixes)
         "pid_fix": {"moved"}}
# Entry types that are paperwork: never the "newest entry" that decides a
# pid's note, validation or reactivation.
PAPERWORK = {"assignment", "followup", "ack", "pid_fix"}
FINAL_VALIDATION = {"confirmed", "corrected"}
NOTE_ACTIONS = {"sent_back", "keep_trying", "reopened", "send_form"}
# Entries that send a case back to the call piles (status ACTIVE in the review
# tab): listed in "To be revised — Data Team checked" until someone calls the
# pid again. keep_trying leaves an open case open, but it is a Data Team
# instruction all the same.
REACTIVATE = {"sent_back", "reopened", "keep_trying", "send_form"}
# The note a send_form carries when the supervisor writes none.
SEND_FORM_NOTE = "Send the saved form now (supervisor's decision)"

# The 0_ codes a supervisor can close or correct with.
CLOSE_CODES = {
    "0_NA": "No answer",
    "0_OF": "Phone off",
    "0_D": "Keeps dropping the call",
    "0_SC": "Keeps rescheduling",
    "0_R": "Refusal",
    "0_UN": "Ineligible",
    "0_IN": "Incorrect respondent",
    "0_WN": "Wrong number",
    "0_OC": "Other contact",
}
# Codes an enumerator closes with. Anything else behind a 0_ on an enumerator's
# own submission is a supervisor code they should not be using -> flagged.
ENUMERATOR_CODES = {"0_IN", "0_UN", "0_WN", "0_R", "0_OC"}

SYNTHETIC_SURVEY_TYPE = "Dashboard review"
# Fields a sent_back re-open copies from the pid's last open submission, so the
# case returns with its callback time, tablet and progress, not a blank slate.
REOPEN_STATE = ["callcode", "status", "callback_due", "callback_by", "tab_id",
                "rs_tab_id", "rs_section", "last_section", "last_section_n",
                "retake_mode", "numbers_wrong", "numbers_tried",
                "number_phonenumbers"]


# =============================================================================
# Secrets and the connection to Google
# =============================================================================
def _secret(key, default=""):
    try:
        return st.secrets.get(key, default)
    except Exception:
        return default


def sheet_id():
    """The Sheet to write to: `sheet_id` if set, else the id inside the
    sheet_csv_url link the dashboard already reads from."""
    sid = str(_secret("sheet_id", "")).strip()
    if sid:
        return sid
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", str(_secret("sheet_csv_url", "")))
    return m.group(1) if m else ""


def writer_problem():
    """"" when the dashboard can read and write the log, else what is missing."""
    try:
        import gspread  # noqa: F401
    except ImportError:
        return "the `gspread` package is not installed (it is in requirements.txt)."
    raw = str(_secret("gcp_service_account_json", "")).strip()
    if not raw:
        return "no `gcp_service_account_json` in Secrets."
    try:
        json.loads(raw)
    except Exception:
        return ("`gcp_service_account_json` is not valid JSON — paste the whole "
                ".json key file again, unchanged, between ''' and '''.")
    if not sheet_id():
        return "no Sheet id: `sheet_csv_url` is not a Google Sheets link."
    return ""


@st.cache_resource
def _client():
    import gspread
    return gspread.service_account_from_dict(
        json.loads(str(_secret("gcp_service_account_json"))))


def read_tab_values(name):
    """All cell values of another tab of the same Sheet (a list of rows), or
    None when there is no such tab. Raises on any other problem."""
    import gspread
    try:
        return _client().open_by_key(sheet_id()).worksheet(name).get_all_values()
    except gspread.WorksheetNotFound:
        return None


def _worksheet(create=False):
    import gspread
    sh = _client().open_by_key(sheet_id())
    try:
        return sh.worksheet(TAB)
    except gspread.WorksheetNotFound:
        if not create:
            return None
        ws = sh.add_worksheet(TAB, rows=1000, cols=len(COLUMNS))
        ws.append_row(COLUMNS, value_input_option="RAW")
        return ws


def empty_log():
    return pd.DataFrame(columns=COLUMNS)


@st.cache_data(ttl=300)
def load_decisions():
    """(decisions, meta). Never raises: a problem is reported in meta["msg"]
    and the dashboard carries on without applying any decisions."""
    problem = writer_problem()
    if problem:
        return empty_log(), {"ok": False, "msg": problem, "rows": 0}
    try:
        ws = _worksheet(create=False)
        if ws is None:
            return empty_log(), {"ok": True, "rows": 0,
                                 "msg": f"no `{TAB}` tab yet — it is created on the first save."}
        values = ws.get_all_values()
    except Exception as e:
        return empty_log(), {"ok": False, "rows": 0,
                             "msg": f"could not read the `{TAB}` tab: {e}"}
    if not values:
        return empty_log(), {"ok": True, "rows": 0, "msg": ""}
    # Rows can be wider than the header (a log written before assigned_to
    # existed, then extended): pad everything to the widest row.
    width = max(len(r) for r in values)
    head = [str(h).strip() or f"_col{i}" for i, h in
            enumerate(values[0] + [""] * (width - len(values[0])))]
    body = [r + [""] * (width - len(r)) for r in values[1:]]
    df = pd.DataFrame(body, columns=head) if body else pd.DataFrame(columns=head)
    for c in COLUMNS:
        if c not in df.columns:
            df[c] = ""
    df = clean_log(df[COLUMNS])
    return df, {"ok": True, "rows": len(df), "msg": ""}


def clean_log(df):
    """Strip whitespace and drop rows that cannot be applied (no pid, or an
    unknown type/action), so a hand edit in the Sheet cannot break the page."""
    df = df.astype(str).apply(lambda s: s.str.strip())
    known = pd.Series([a in TYPES.get(t, set())
                       for t, a in zip(df["sup_type"], df["sup_action"])],
                      index=df.index, dtype=bool)
    return df.loc[df["pid"].ne("") & known].reset_index(drop=True)


def now_text():
    """UTC, which is Sierra Leone local time (UTC+0 all year)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def with_list_info(row):
    """The row with assigned_list and call_order filled from the roster, when
    the caller did not give them."""
    a, o = _PID_INFO.get(str(row.get("pid", "")).strip(), ("", ""))
    out = dict(row)
    if not str(out.get("assigned_list", "")).strip():
        out["assigned_list"] = a
    if not str(out.get("call_order", "")).strip():
        out["call_order"] = o
    return out


def append_decisions(rows):
    """Append rows (list of dicts) to the log. Raises on failure, so the caller
    can show the error; one append call, so a save is all-or-nothing."""
    problem = writer_problem()
    if problem:
        raise RuntimeError(problem)
    for r in rows:
        if r.get("sup_action") not in TYPES.get(r.get("sup_type"), set()):
            raise ValueError(f"unknown action {r.get('sup_type')}/{r.get('sup_action')}")
        if not str(r.get("pid", "")).strip():
            raise ValueError("a decision without a pid")
    rows = [with_list_info(r) for r in rows]
    ws = _worksheet(create=True)
    # An older log lacks the newer columns: widen the grid (it was created
    # exactly as wide as the old header) and extend the header first.
    if ws.col_count < len(COLUMNS):
        ws.add_cols(len(COLUMNS) - ws.col_count)
    head = ws.row_values(1)
    if head[:len(COLUMNS)] != COLUMNS:
        ws.update(values=[COLUMNS], range_name="A1")
    ws.append_rows([[str(r.get(c, "")) for c in COLUMNS] for r in rows],
                   value_input_option="RAW")


# =============================================================================
# Applying the log to the submissions (pure pandas, no Streamlit)
# =============================================================================
def _ordered(subs):
    d = subs.copy()
    d["_t"] = _to_dt(d["endtime"] if "endtime" in d.columns else pd.Series("", index=d.index))
    d["_ts"] = _to_dt(d["SubmissionDate"] if "SubmissionDate" in d.columns
                      else pd.Series("", index=d.index))
    d["_k"] = d["KEY"].astype(str) if "KEY" in d.columns else ""
    return d.sort_values(["_t", "_ts", "_k"], na_position="first")


def _is_sup(df):
    def flag(c):
        return (df[c].astype(str).str.strip().str.lower().isin(["1", "1.0", "true", "yes"])
                if c in df.columns else pd.Series(False, index=df.index))
    return flag("is_supervisor_closure") | flag("sup_correction")


def _reopen_state(hist, ref_key):
    """State of the pid's last OPEN enumerator submission before the closure
    being sent back. Falls back to 2_<same suffix> (e.g. 0_WN -> 2_WN, still
    has numbers to try), or 2_NA, when there is no earlier open submission."""
    h = hist[~_is_sup(hist)]
    if ref_key and "KEY" in h.columns and (h["KEY"] == ref_key).any():
        h = h.iloc[:int(((h["KEY"] == ref_key).values).argmax())]
    cc = h["callcode"].astype(str).str.strip() if "callcode" in h.columns else pd.Series(dtype=str)
    opn = h[cc.str.startswith(("2_", "3_", "4_"))]
    if len(opn):
        last = opn.iloc[-1]
        return {c: last.get(c, "") for c in REOPEN_STATE}
    closing = (hist.loc[hist["KEY"] == ref_key, "callcode"].astype(str).str.strip()
               if ref_key and "KEY" in hist.columns else pd.Series(dtype=str))
    suffix = closing.iloc[0].split("_", 1)[1] if len(closing) and "_" in closing.iloc[0] else ""
    cc = f"2_{suffix}" if suffix in {"NA", "OF", "WN", "IN", "OC", "SC", "D"} else "2_NA"
    return {"callcode": cc, "status": status_for(cc)}


def _iso(sup_time):
    t = pd.to_datetime(str(sup_time).strip(), errors="coerce")
    if pd.isna(t):
        return ""
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def pid_fixes(decisions):
    """The wrong-pid corrections in force: one row per submission KEY (the
    newest entry wins, so a second fix can move it again or back): key,
    old_pid, new_pid, sup_by, sup_time, sup_comment."""
    cols = ["key", "old_pid", "new_pid", "sup_by", "sup_time", "sup_comment"]
    if decisions is None or decisions.empty or "sup_type" not in decisions.columns:
        return pd.DataFrame(columns=cols)
    d = decisions[(decisions["sup_type"] == "pid_fix")
                  & decisions["sup_ref_key"].astype(str).str.strip().ne("")].copy()
    if d.empty:
        return pd.DataFrame(columns=cols)
    d["_t"] = pd.to_datetime(d["sup_time"], errors="coerce")
    d = d.sort_values("_t", kind="stable").groupby("sup_ref_key").tail(1)
    return pd.DataFrame({
        "key": d["sup_ref_key"].astype(str).str.strip().values,
        "old_pid": d.get("old_pid", pd.Series("", index=d.index)).astype(str).values,
        "new_pid": d["pid"].astype(str).str.strip().values,
        "sup_by": d["sup_by"].values, "sup_time": d["sup_time"].values,
        "sup_comment": d["sup_comment"].values})[cols]


def apply_pid_fixes(subs, decisions):
    """Submissions saved under the wrong pid, moved to the right one (matched
    on KEY). The pid it was saved under is kept in `pid_saved_as`. SurveyCTO
    itself is not changed: the decisions log is the list of corrections for
    the data cleaning."""
    fx = pid_fixes(decisions)
    if fx.empty or subs.empty or "KEY" not in subs.columns or "pid" not in subs.columns:
        return subs
    new = dict(zip(fx["key"], fx["new_pid"]))
    k = subs["KEY"].astype(str).str.strip()
    hit = k.isin(new)
    if not hit.any():
        return subs
    out = subs.copy()
    if "pid_saved_as" not in out.columns:
        out["pid_saved_as"] = ""
    out.loc[hit, "pid_saved_as"] = out.loc[hit, "pid"]
    out.loc[hit, "pid"] = k[hit].map(new)
    return out


def apply_decisions(subs, decisions):
    """subs + one synthetic supervisor row per decision that changes a status.

    The rollup then treats them exactly like SurveyCTO supervisor rows (see
    rollup.is_supervisor_row / is_supervisor_closure_row). Notes (keep_trying)
    and confirmed completes add nothing. Pure function: safe to test offline."""
    if decisions is None or decisions.empty or subs.empty or "pid" not in subs.columns:
        return subs
    d = _ordered(subs)
    pids = set(d["pid"].astype(str).str.strip())
    new = []
    for i, r in enumerate(decisions.sort_values("sup_time", kind="stable").itertuples(index=False)):
        pid = str(r.pid).strip()
        if pid not in pids:
            continue
        hist = d[d["pid"].astype(str).str.strip() == pid]
        cc_hist = hist["callcode"].astype(str).str.strip() if "callcode" in hist.columns \
            else pd.Series(dtype=str)
        complete = bool(cc_hist.eq("1").any())
        row = None
        if r.sup_action in ("confirmed", "corrected", "closed"):
            code = str(r.sup_callcode).strip()
            if not code.startswith("0_"):
                if r.sup_action == "confirmed" and code == "1":
                    continue                    # a confirmed complete: already final
                continue                        # nothing valid to close with
            row = {"callcode": code, "status": status_for(code)}
            if r.sup_action == "corrected" and complete:
                row["sup_override"] = "1"       # beats the completion
        # a closed case going back to work (keep_trying needs no row: the
        # case is open already)
        elif r.sup_action in ("sent_back", "reopened"):
            row = _reopen_state(hist, str(r.sup_ref_key).strip())
        if row is None:
            continue
        # Exactly SurveyCTO's format ("2026-11-12T10:05:00.000Z"). A mixed
        # format in one column makes pandas parse the odd ones as NaT, which
        # would sort the supervisor row FIRST instead of last.
        t = _iso(r.sup_time)
        if not t:
            continue
        row.update({
            "pid": pid, "endtime": t, "starttime": t, "SubmissionDate": t,
            "KEY": f"dashboard:{r.sup_time}:{pid}:{i}",
            "enum_name": r.sup_by, "survey_type": SYNTHETIC_SURVEY_TYPE,
            "is_supervisor_closure": "1", "sup_correction": "1",
            "comment_sp": r.sup_comment, "final_comment": r.sup_comment,
            "is_answered": "", "pickup": "",
        })
        new.append(row)
    if not new:
        return subs
    out = pd.concat([subs, pd.DataFrame(new)], ignore_index=True)
    return out.fillna("")


# =============================================================================
# The lists the tab shows
# =============================================================================
def latest_per_pid(decisions, sup_type=None):
    d = decisions if sup_type is None else decisions[decisions["sup_type"] == sup_type]
    if d.empty:
        return d
    return d.sort_values("sup_time", kind="stable").groupby("pid").tail(1)


def status_keys(subs):
    """pid -> KEY of the submission that sets its status: the first completing
    one for a completed pid, otherwise the latest. Same ordering as summarize."""
    if subs.empty or "pid" not in subs.columns or "KEY" not in subs.columns:
        return {}
    d = _ordered(subs)
    d["_pid"] = d["pid"].astype(str).str.strip()
    cc = d["callcode"].astype(str).str.strip() if "callcode" in d.columns \
        else pd.Series("", index=d.index)
    keys = d.groupby("_pid")["KEY"].last()                       # latest
    first_done = d[cc.eq("1")].groupby("_pid")["KEY"].first()    # first completion
    keys.update(first_done)
    return keys.to_dict()


def validation_queue(summary, decisions, keys):
    """Closed (0_) or complete (1) pids whose status came from an ENUMERATOR
    and that are not validated yet. A supervisor's own closures (Data Team
    Correction form, dashboard decisions) count as validated already."""
    cc = summary["current_callcode"].astype(str).str.strip()
    sup = pd.to_numeric(summary.get("is_supervisor", 0), errors="coerce").fillna(0) == 1
    q = summary[(cc.str.startswith("0_") | cc.eq("1")) & ~sup].copy()
    q = q[~q["pid"].isin(validated_pids(decisions))]
    q["ref_key"] = q["pid"].map(keys).fillna("")
    qcc = q["current_callcode"].astype(str).str.strip()
    q["flag"] = ""
    q.loc[qcc.str.startswith("0_") & ~qcc.isin(ENUMERATOR_CODES), "flag"] = \
        "⚠️ supervisor-only code"
    q["kind"] = qcc.map(lambda c: "complete" if c == "1" else "closure")
    return q


def notes_by_pid(decisions):
    """pid -> the supervisor's note for the enumerators: the comment on the
    pid's newest entry when that entry is a keep_trying or a sent_back."""
    lp = latest_per_pid(decisions[~decisions["sup_type"].isin(PAPERWORK)])
    if lp.empty:
        return {}
    lp = lp[lp["sup_action"].isin(NOTE_ACTIONS) & lp["sup_comment"].ne("")]
    return {p: f"{c} ({str(t)[:10]})" for p, c, t in
            zip(lp["pid"], lp["sup_comment"], lp["sup_time"])}


def acknowledged(decisions):
    """The To fix items marked ✔ seen: their sup_ref_key (check:pid:when)."""
    if decisions is None or decisions.empty:
        return set()
    d = decisions[decisions["sup_type"] == "ack"]
    return set(d["sup_ref_key"].astype(str).str.strip())


def fix_key(check, pid, when):
    """The id of one To fix item: which check, which pid, and the time of the
    event. A new event on the same pid (another call) gets a new id, so it is
    flagged again even after the earlier one was marked seen."""
    w = "" if when is None or (isinstance(when, float) and pd.isna(when)) else str(when)
    return f"{check}:{str(pid).strip()}:{w.strip()}"


def decided_open(decisions):
    """Pids whose newest decision kept or put them back in the call piles
    (keep_trying, sent_back, reopened): already decided, so they leave the
    To validate list of open cases."""
    if decisions is None or decisions.empty:
        return set()
    lp = latest_per_pid(decisions[~decisions["sup_type"].isin(PAPERWORK)])
    return set(lp.loc[lp["sup_action"].isin(NOTE_ACTIONS), "pid"]) if len(lp) else set()


def validated_pids(decisions):
    """Pids whose closure is validated: their newest validation (or reopen)
    entry is a confirm or a correction. A reopen afterwards cancels it, so a
    pid closed again after being reopened needs validating again."""
    if decisions is None or decisions.empty:
        return set()
    d = decisions[(decisions["sup_type"] == "validation")
                  | (decisions["sup_action"] == "reopened")]
    lv = latest_per_pid(d)
    return set(lv.loc[lv["sup_action"].isin(FINAL_VALIDATION), "pid"]) if len(lv) else set()


# =============================================================================
# Who may edit
# =============================================================================
EDITOR_STATE = "_review_editor_ok"


def editor_name():
    return str(_secret("editor_name", "")).strip() or "supervisor"


def editor_configured():
    return bool(str(_secret("editor_password", "")).strip())


def editor_unlocked():
    return bool(st.session_state.get(EDITOR_STATE))


def editor_unlock_form():
    """A small password box. Separate from app_password: viewing the dashboard
    does not let anyone write to the log."""
    expected = str(_secret("editor_password", "")).strip()
    if not expected:
        st.info("Editing is off: there is no `editor_password` in Secrets.")
        return
    with st.form("review_unlock"):
        typed = st.text_input("Editor password", type="password")
        if st.form_submit_button("🔓 Unlock editing"):
            if hmac.compare_digest(typed.strip(), expected):
                st.session_state[EDITOR_STATE] = True
                st.rerun()
            else:
                st.error("Wrong editor password.")




# Data Team closures the supervisor must pass on (stop calling, update the
# tracking sheet): a case closed in the dashboard, or an enumerator closure
# corrected to another code. A plain confirmation changes nothing for the
# team, so it is not listed.
CLOSURE_ACTIONS = {"closed", "corrected"}


def closures_to_pass_on(decisions):
    """pid, reactivated_at (= when it was closed, so actioned() can read the
    done tick), reactivated_by, supervisor_note, closed_code, for pids whose
    NEWEST entry is a Data Team closure. Reopening it later takes it off."""
    cols = ["pid", "reactivated_at", "reactivated_by", "supervisor_note", "closed_code"]
    if decisions is None or decisions.empty:
        return pd.DataFrame(columns=cols)
    lp = latest_per_pid(decisions[~decisions["sup_type"].isin(PAPERWORK)])
    lp = lp[lp["sup_action"].isin(CLOSURE_ACTIONS)
            & lp["sup_callcode"].astype(str).str.startswith("0_")]
    if lp.empty:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame({"pid": lp["pid"].values,
                         "reactivated_at": pd.to_datetime(lp["sup_time"], errors="coerce").values,
                         "reactivated_by": lp["sup_by"].values,
                         "supervisor_note": lp["sup_comment"].values,
                         "closed_code": lp["sup_callcode"].values})[cols]

def actioned(decisions, react):
    """pid -> (who, when) for the pids in `react` (reactivated()) whose
    supervisor ticked "done" AFTER the case was put back to work: an older
    tick, from before a later reopen, does not count."""
    if decisions is None or decisions.empty or react is None or react.empty:
        return {}
    d = decisions[decisions["sup_type"] == "followup"].copy()
    if d.empty:
        return {}
    d["_t"] = pd.to_datetime(d["sup_time"], errors="coerce")
    # since the case was first put back to work in this run (run_start), so
    # saving the same case ACTIVE again does not undo a tick already made
    start = react["run_start"] if "run_start" in react.columns else react["reactivated_at"]
    start = pd.to_datetime(start).fillna(pd.to_datetime(react["reactivated_at"]))
    since = pd.Series(start.values, index=react["pid"].values)
    since = since[~since.index.duplicated(keep="first")]
    d = d[d["pid"].isin(since.index)]
    d = d[d["_t"] >= d["pid"].map(since)]
    d = d.sort_values("_t").drop_duplicates("pid", keep="last")
    return {p: (b, t) for p, b, t in zip(d["pid"], d["sup_by"], d["_t"])}


def called_before_done(decisions, subs):
    """Cases the Data Team sent back (sent_back / reopened / keep_trying) that
    an enumerator called BEFORE the supervisor ticked ✔ done in To be revised:
    the call went ahead without the supervisor confirming the note was acted
    on. A call after the tick is normal work and is not listed. One row per
    pid (its newest send-back): pid, reactivated_at, supervisor_note,
    called_at, called_by, done_at (blank when never ticked)."""
    cols = ["pid", "reactivated_at", "supervisor_note", "called_at", "called_by", "done_at"]
    if decisions is None or decisions.empty or subs is None or subs.empty:
        return pd.DataFrame(columns=cols)
    lp = latest_per_pid(decisions[~decisions["sup_type"].isin(PAPERWORK)])
    lp = lp[lp["sup_action"].isin(REACTIVATE)].copy()
    if lp.empty:
        return pd.DataFrame(columns=cols)
    lp["sent_at"] = pd.to_datetime(lp["sup_time"], errors="coerce")
    calls = subs[~_is_sup(subs)].copy()
    calls["_t"] = pd.to_datetime(calls.get("endtime", pd.Series("", index=calls.index)),
                                 errors="coerce", utc=True, format="ISO8601").dt.tz_localize(None)
    calls["pid"] = calls["pid"].astype(str).str.strip()
    ticks = decisions[decisions["sup_type"] == "followup"].copy()
    ticks["_t"] = pd.to_datetime(ticks["sup_time"], errors="coerce")
    rows = []
    for r in lp.itertuples(index=False):
        after = calls[(calls["pid"] == r.pid) & (calls["_t"] >= r.sent_at)].sort_values("_t")
        if after.empty:
            continue
        first = after.iloc[0]
        done = ticks[(ticks["pid"] == r.pid) & (ticks["_t"] >= r.sent_at)]["_t"].min()
        if pd.notna(done) and done <= first["_t"]:
            continue
        rows.append({"pid": r.pid, "reactivated_at": f"{r.sent_at:%Y-%m-%d %H:%M}",
                     "supervisor_note": r.sup_comment,
                     "called_at": f"{first['_t']:%Y-%m-%d %H:%M}",
                     "called_by": str(first.get("enum_name", "")),
                     "done_at": f"{done:%Y-%m-%d %H:%M}" if pd.notna(done) else ""})
    return pd.DataFrame(rows, columns=cols)

def form_sent(decisions, subs):
    """pids whose saved form has come in after the supervisor's send_form
    order: only the closure is left. The order must be the pid's newest
    decision, so keeping the case ACTIVE afterwards puts it back to work. The
    form is the Long Survey begun BEFORE the order (a fresh call started after
    it is not the saved form) and sent after it."""
    if decisions is None or decisions.empty or subs.empty or "pid" not in subs.columns:
        return set()
    lp = latest_per_pid(decisions[~decisions["sup_type"].isin(PAPERWORK)])
    if lp.empty:
        return set()
    lp = lp[lp["sup_action"] == "send_form"]
    order = dict(zip(lp["pid"], pd.to_datetime(lp["sup_time"], errors="coerce")))
    d = subs[~_is_sup(subs) & subs["pid"].isin(order)]
    if d.empty:
        return set()

    def when(c):
        return pd.to_datetime(d.get(c, pd.Series("", index=d.index)), errors="coerce",
                              utc=True, format="ISO8601").dt.tz_localize(None)
    blank = pd.Series("", index=d.index)
    long = ~(d.get("survey_type", blank).astype(str).str.contains("communication", case=False)
             | d.get("callcode", blank).astype(str).str.strip().str.startswith("4_"))
    o = pd.to_datetime(d["pid"].map(order))
    sent = pd.concat([when("endtime"), when("SubmissionDate")], axis=1).max(axis=1)
    return set(d.loc[long & (when("starttime") < o) & (sent > o), "pid"])


def reactivated(decisions, subs, now):
    """Pids put back to work (sent back or reopened) that nobody has called
    since: pid, reactivated_at, reactivated_by, supervisor_note, minutes. Only
    the pid's NEWEST entry counts, so closing it again later takes it off."""
    cols = ["pid", "reactivated_at", "reactivated_by", "supervisor_note", "minutes",
            "sup_action"]
    if decisions is None or decisions.empty or subs.empty:
        return pd.DataFrame(columns=cols)
    lp = latest_per_pid(decisions[~decisions["sup_type"].isin(PAPERWORK)])
    lp = lp[lp["sup_action"].isin(REACTIVATE)].copy()
    if lp.empty:
        return pd.DataFrame(columns=cols)
    lp["reactivated_at"] = pd.to_datetime(lp["sup_time"], errors="coerce")
    calls = subs[~_is_sup(subs)]
    t = pd.to_datetime(calls.get("endtime", pd.Series("", index=calls.index)), errors="coerce",
                       utc=True, format="ISO8601").dt.tz_localize(None)
    last_call = t.groupby(calls["pid"].astype(str).str.strip()).max()
    lp["_last_call"] = lp["pid"].map(last_call)
    waiting = lp[lp["_last_call"].isna() | (lp["_last_call"] < lp["reactivated_at"])].copy()
    waiting["minutes"] = ((now - waiting["reactivated_at"]).dt.total_seconds() // 60)
    # When the case was FIRST put back to work in this run: the same case
    # saved ACTIVE again (keep trying twice, sent back then keep trying) with
    # no call and no other decision in between is the same instruction, so a
    # ✔ done tick after the first one still counts (see actioned).
    nd = decisions[~decisions["sup_type"].isin(PAPERWORK)].copy()
    nd["_t"] = pd.to_datetime(nd["sup_time"], errors="coerce")
    nd = nd[nd["pid"].isin(set(waiting["pid"]))].sort_values("_t", kind="stable")
    first = {}
    for pid, g in nd.groupby("pid", sort=False):
        lc = last_call.get(pid, pd.NaT)
        start = None
        for a, t in zip(g["sup_action"][::-1], g["_t"][::-1]):
            if a not in REACTIVATE or (pd.notna(lc) and pd.notna(t) and t <= lc):
                break
            start = t
        first[pid] = start
    waiting["run_start"] = waiting["pid"].map(first)
    waiting["run_start"] = waiting["run_start"].where(waiting["run_start"].notna(),
                                                      waiting["reactivated_at"])
    return pd.DataFrame({"pid": waiting["pid"].values,
                         "reactivated_at": waiting["reactivated_at"].values,
                         "reactivated_by": waiting["sup_by"].values,
                         "supervisor_note": waiting["sup_comment"].values,
                         "minutes": waiting["minutes"].values,
                         "sup_action": waiting["sup_action"].values,
                         "run_start": pd.to_datetime(waiting["run_start"]).values})[cols + ["run_start"]]
