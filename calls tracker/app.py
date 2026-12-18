# app.py — Attrition & call-tracking monitor (revised 2026-08-02)
# -----------------------------------------------------------------------------
# You do NOT need to know Python to use this. To run it, follow GET_STARTED.md.
# In short, from the "dashboard" folder run:   streamlit run app.py
#
# What changed in this revision:
#   - Reads the RAW survey submission export (one row per call attempt) and rolls
#     it up to one row per case here (see rollup.py) — no separate pipeline needed.
#   - New status model: 0_/1=INACTIVE, 2_=PENDING, 3_=ACTIVE, 4_=NOTIFICATION.
#   - Work queues are driven by open cases (ACTIVE + PENDING), not ACTIVE only.
#   - Adds completion rate and both attrition definitions.
#
# Where the data comes from:
#   - A Google Sheet CSV link in .streamlit/secrets.toml (the published Kobo
#     export), else the local sample_database.csv so it works today. The loading
#     itself lives in data_io.py, shared with the PI dashboard.
#
# Not here any more: the Indicators tab (headline recruitment / attrition rates).
# It moved to the Principal Investigators dashboard — pi_app.py, rendered from
# indicators.py. This dashboard is the call-tracking / case-management view.
# -----------------------------------------------------------------------------
import pathlib
import html
import re

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from auth import require_password
from data_io import (load_all, route_column, parse_dates,
                     REFRESH_SECONDS, code_stamp, EXPECTED_SAMPLE_TAB, topups_by_pid)
from rollup import (OPEN_STATUSES, summary_kpis,
                    eligible_roster, recruit_exclusions,
                    CC_CALLBACK, CC_KEEP_CALLING, CC_RESUME,
                    is_attempt_row, is_contact_row, _to_dt)
import assign
import attendance
import pace
import column_help as ch
import enumerators
from calllist import (active_lists, list_windows, list_status, assigned_list_number, first_call_date, lists_due,
                      with_list_order)
import review
import review_tab
from form_labels import completion_duration, label_answers

st.set_page_config(page_title="Call-Tracking Monitor Dashboard", page_icon="📞", layout="wide")

# Password gate — see auth.py. Must come straight after set_page_config, before
# anything is drawn, so no data leaks onto the page for a signed-out visitor.
require_password("🔒 Call-Tracking Monitor")

# 0/1 flag columns shown as No/Yes on screen (the CSV download stays numeric 0/1).
FLAG_COLS = {
    "ever_attempted", "ever_picked_up", "ever_rescheduled", "ever_dropped",
    "is_complete", "last_is_answered", "last_is_incorrect", "ineligible_type1",
    "ineligible_type2", "is_open", "attrited_a", "attrited_b", "all_shifts_covered",
    "callback_overdue", "no_phone", "whatsapp_any", "is_supervisor",
    "is_incorrect", "is_othercontact", "eligible_to_call",
    # recruitment determinants carried through from the 2026-08 sample tab
    "ineligible_underage", "ineligible_outside_western_area", "ineligible_no_owned_phone",
    "ineligible_row_x", "ineligible_language_barrier", "ineligible_deaf_mute",
    "ineligible_nonpassenger_card", "recontacted_after_complete", "was_partialsaved",
    "recontacted_after_close",
    "active_partialsave",
}


def yesno(df):
    """Display copy: map known 0/1 flag columns to No/Yes (leaves everything else)."""
    out = df.copy()
    for c in set(out.columns) & FLAG_COLS:
        s = out[c].astype(str).str.strip()
        out[c] = s.map({"1": "Yes", "1.0": "Yes", "0": "No", "0.0": "No"}).fillna(s)
    return out


# Overdue callbacks are RED rather than filtered out. They stay in "To be
# followed up" with every other callback — an overdue promise is the most owed
# call on the list, not one to hide, and it is never escalated away to Review
# (see open_with_buckets) — so the only thing left to do is make it impossible
# to miss while scanning.
OVERDUE_CSS = "color: #e03131; font-weight: 600"


def style_overdue(df, when_col="callback_when", mask=None):
    """Red, bold text on every row whose callback is overdue.

    Returns a Styler (st.dataframe renders one directly), or the frame untouched
    when there is nothing to mark — a queue that carries no callback timing, or
    an empty one. Written with axis=None so the mask is applied by LABEL: the
    callback queue is sorted before it gets here, so a positional lookup would
    colour the wrong rows."""
    if df.empty:
        return df
    if mask is not None:
        # explicit rows to paint (the follow-up queue, which shows no overdue column)
        overdue = mask.reindex(df.index, fill_value=False).astype(bool)
    elif when_col in df.columns:
        overdue = df[when_col].astype(str).str.strip().str.lower().eq("overdue")
    else:
        return df
    if not overdue.any():
        return df
    styles = pd.DataFrame("", index=df.index, columns=df.columns)
    styles.loc[overdue, :] = OVERDUE_CSS
    return df.style.apply(lambda _: styles, axis=None)


RED, ORANGE, GREY = "#e03131", "#f08c00", "#868e96"
BLUE, GREEN = "#1c7ed6", "#2f9e44"
# One translucent colour per call list (oldest list first), shared by
# Attendance and the "On now" lines in Active pids.
LIST_TINTS = ["rgba(28,126,214,.18)", "rgba(47,158,68,.20)", "rgba(240,140,0,.20)",
              "rgba(132,94,247,.20)", "rgba(12,166,120,.20)", "rgba(230,73,128,.18)"]


def flag_tiles(items):
    """A row of big count tiles: [(count, label, colour), ...], or with a 4th
    item, a small "where to go" line under the label. A tile with a count of 0
    turns grey, so only what needs attention stands out. Plain HTML with a
    translucent fill, so it reads in both the light and dark theme."""
    tiles = []
    for item in items:
        n, label, colour = item[:3]
        hint = item[3] if len(item) > 3 else ""
        c = colour if n else GREY
        tiles.append(
            f'<div style="box-sizing:border-box;border:1px solid {c};border-left:5px solid {c};'
            f'border-radius:8px;padding:6px 12px;min-width:165px;max-width:260px;background:{c}1A">'
            f'<div style="font-size:1.45rem;font-weight:700;line-height:1.2;color:{c}">{n}</div>'
            f'<div style="font-size:0.85rem;opacity:.85;line-height:1.25">{label}</div>'
            + (f'<div style="font-size:0.72rem;opacity:.6;margin-top:1px">{hint}</div>'
               if hint else "") + '</div>')
    st.markdown('<div style="display:flex;gap:10px;flex-wrap:wrap;margin:2px 0 12px">'
                + "".join(tiles) + "</div>", unsafe_allow_html=True)


def category_row(title, total_n, where, items, tile_w=165):
    """One line of Do now: the category (name, total, list to open) as a fixed-
    width label, then its count tiles, all the same size so the rows line up.
    Wraps on a narrow screen. Same colour rules as flag_tiles."""
    def tile(item):
        n, label, colour = item[:3]
        hint = item[3] if len(item) > 3 else ""
        c = colour if n else GREY
        return (f'<div style="flex:0 0 {tile_w}px;box-sizing:border-box;border:1px solid {c};'
                f'border-left:5px solid {c};border-radius:8px;padding:6px 12px;background:{c}1A">'
                f'<div style="font-size:1.45rem;font-weight:700;line-height:1.2;color:{c}">{n}</div>'
                f'<div style="font-size:0.85rem;opacity:.85;line-height:1.25">{label}</div>'
                + (f'<div style="font-size:0.72rem;opacity:.6;margin-top:1px">{hint}</div>'
                   if hint else "") + '</div>')
    head = (f'<div style="flex:0 0 200px;box-sizing:border-box;padding:4px 4px 4px 0">'
            f'<div style="font-size:1.05rem;font-weight:700;line-height:1.3">{title}</div>'
            + (f'<div style="font-size:1.6rem;font-weight:700;line-height:1.2">{total_n}'
               f'<span style="font-size:0.85rem;font-weight:400;opacity:.7"> pids</span></div>'
               if total_n is not None else "") +
            f'<div style="font-size:0.75rem;opacity:.6">{where}</div></div>')
    st.markdown('<div style="display:flex;gap:10px;flex-wrap:wrap;align-items:stretch;'
                'margin:2px 0 10px;padding-bottom:10px;border-bottom:1px solid rgba(128,128,128,.18)">'
                + head + "".join(tile(i) for i in items) + "</div>", unsafe_allow_html=True)



def _tile_html(item, width):
    n, label, colour = item[:3]
    hint = item[3] if len(item) > 3 else ""
    c = colour if n else GREY
    return (f'<div style="flex:0 0 {width}px;box-sizing:border-box;border:1px solid {c};'
            f'border-left:5px solid {c};border-radius:8px;padding:6px 12px;background:{c}1A">'
            f'<div style="font-size:1.45rem;font-weight:700;line-height:1.2;color:{c}">{n}</div>'
            f'<div style="font-size:0.85rem;opacity:.85;line-height:1.25">{label}</div>'
            + (f'<div style="font-size:0.72rem;opacity:.6;margin-top:1px">{hint}</div>'
               if hint else "") + '</div>')


def progress_row(title, where, rows, tile_w=140):
    """A Progress line: the list's label on the left, then one row of tiles
    per (row label, tiles) in `rows`, stacked, so Overall and Today line up
    column by column. A None tile leaves an empty slot of the same width."""
    head = (f'<div style="flex:0 0 200px;box-sizing:border-box;padding:4px 4px 4px 0">'
            f'<div style="font-size:1.05rem;font-weight:700;line-height:1.3">{title}</div>'
            f'<div style="font-size:0.75rem;opacity:.6">{where}</div></div>')
    body = []
    for label, tiles in rows:
        cells = "".join(_tile_html(t, tile_w) if t is not None
                        else f'<div style="flex:0 0 {tile_w}px"></div>' for t in tiles)
        body.append('<div style="display:flex;gap:10px;flex-wrap:wrap;align-items:stretch">'
                    f'<div style="flex:0 0 58px;font-size:0.78rem;opacity:.65;padding-top:8px">{label}</div>'
                    + cells + '</div>')
    st.markdown('<div style="display:flex;gap:10px;flex-wrap:wrap;margin:2px 0 10px;padding-bottom:10px;'
                'border-bottom:1px solid rgba(128,128,128,.18)">' + head
                + '<div style="display:flex;flex-direction:column;gap:8px">' + "".join(body) + '</div></div>',
                unsafe_allow_html=True)

def call_first_flags(rows, att):
    """To keep calling: which pids to call first. The ones behind the rest:
    fewer attempts than the queue's middle (median), or, when at least half
    share the lowest count, everyone on that lowest count. Names the pids
    when there are a few. Nothing to prioritise when all have the same count."""
    att = att.astype(int)
    if att.empty or att.nunique() == 1:
        n = int(att.iloc[0]) if len(att) else 0
        return [(len(att), f"all on {n} attempt{'s' if n != 1 else ''}: take the top row", BLUE)]
    first = att < att.median()
    if not first.any():
        first = att == att.min()
    lo, hi = int(att[first].min()), int(att[first].max())
    span = f"{lo}" if lo == hi else f"{lo}–{hi}"
    pids = rows.loc[first[first].index, "pid"].astype(str).tolist() if "pid" in rows.columns else []
    hint = ", ".join(pids) if len(pids) <= 6 else "at the top of the table"
    rest = att[~first]
    return [(int(first.sum()), f"call first: {span} attempt{'s' if hi != 1 else ''}", ORANGE, hint),
            (len(rest), f"the rest: {int(rest.min())}+ attempts", BLUE)]


def queue_flags(key, rows, red=None):
    """The flag tiles above each work queue: the one or two counts that say
    what needs attention first. `rows` is the queue before columns are trimmed."""
    def num(col):
        return pd.to_numeric(rows.get(col, pd.Series(0, index=rows.index)),
                             errors="coerce").fillna(0)
    if key == "Callback":
        when = rows.get("callback_when", pd.Series("", index=rows.index)).astype(str)
        return [(int(red.sum()) if red is not None else 0, "overdue", RED),
                (int(when.eq("within 1h").sum()), "due in the next hour", ORANGE)]
    if key == "Keep calling":
        return call_first_flags(rows, num("total_attempts"))
    if key == "Resume":
        held = num("active_partialsave") == 1
        tab = rows.get("tab_id", pd.Series("", index=rows.index)).fillna("").astype(str).str.strip()
        paid = rows.get("topup_received", pd.Series("", index=rows.index)).astype(str)
        return [(int(held.sum()), "held on a tablet now", BLUE),
                (int((held & tab.eq("")).sum()), "no tablet id", RED),
                (int(paid.eq("Yes").sum()), "top-up already received", GREEN),
                (int(paid.eq("No").sum()), "no top-up yet", ORANGE)]
    if key == "Review":
        return [(int((num("total_attempts") > ATTEMPTS_MAX).sum()),
                 f"more than {ATTEMPTS_MAX} attempts", RED),
                (int((num("shifts_covered_n") >= SHIFTS_MOST).sum()),
                 f"{SHIFTS_MOST}+ shifts tried", ORANGE)]
    return []


# A never-called pid recruited this many days ago or more is flagged: people go
# cold fast, and "17 never called" alone does not say whether they signed up
# yesterday or last week.
WAIT_DAYS = 3


def data_now(summary):
    """The dashboard's "now": the latest submission in the data, the same
    reference rollup() uses for overdue callbacks."""
    return pd.to_datetime(summary["last_submission_time"], errors="coerce").max()


def days_waiting(frame, now):
    """Whole days since each pid was recruited (blank date -> NaN)."""
    if "date_recruited" not in frame.columns or pd.isna(now):
        return pd.Series(float("nan"), index=frame.index)
    rec = parse_dates(frame["date_recruited"])
    rec.index = frame.index
    return (now.normalize() - rec.dt.normalize()).dt.days


def todays_pace(subs, day):
    """Calls made, respondents reached and interviews completed on `day`, in
    total and per enumerator. Calls = attempts (supervisor rows are paperwork);
    reached = calls where the respondent was on the line; completed = pids
    whose interview finished that day."""
    cols = ["enumerator", "calls", "reached", "completed"]
    if subs.empty or pd.isna(day) or "pid" not in subs.columns:
        return {"calls": 0, "reached": 0, "completed": 0}, pd.DataFrame(columns=cols)
    t = _to_dt(subs["endtime"] if "endtime" in subs.columns else pd.Series("", index=subs.index))
    if "starttime" in subs.columns:
        t = t.fillna(_to_dt(subs["starttime"]))
    d = subs.loc[t.dt.date == day.date()].copy()
    if d.empty:
        return {"calls": 0, "reached": 0, "completed": 0}, pd.DataFrame(columns=cols)
    d["_call"] = is_attempt_row(d)
    d["_reached"] = is_contact_row(d) & d["_call"]
    d["_done"] = d["callcode"].astype(str).str.strip().eq("1") if "callcode" in d.columns else False
    d["enumerator"] = (d["enum_name"].astype(str).str.strip()
                       if "enum_name" in d.columns else "")
    calls = d[d["_call"]]
    per = (calls.groupby("enumerator")
                .agg(calls=("pid", "size"), reached=("_reached", "sum"))
                .reset_index())
    done_by = calls[calls["_done"]].groupby("enumerator")["pid"].nunique()
    per["completed"] = per["enumerator"].map(done_by).fillna(0).astype(int)
    per["reached"] = per["reached"].astype(int)
    per = per[per["enumerator"] != ""].sort_values("calls", ascending=False)
    totals = {"calls": int(len(calls)), "reached": int(calls["_reached"].sum()),
              "completed": int(calls.loc[calls["_done"], "pid"].nunique())}
    return totals, per[cols]



def list_progress(summary_view, subs, day):
    """Progress per call list (assigned_list), newest list first, after an
    "All lists" row: pids in the sample, and the share attempted, reached
    (picked up at least once) and completed, overall and on `day`."""
    t = _to_dt(subs["endtime"] if "endtime" in subs.columns else pd.Series("", index=subs.index))
    if "starttime" in subs.columns:
        t = t.fillna(_to_dt(subs["starttime"]))
    d = subs.loc[t.dt.date == day] if len(subs) else subs
    calls = d[is_attempt_row(d)] if len(d) else d
    today = {"attempted": set(calls.get("pid", [])),
             "reached": set(calls.loc[is_contact_row(calls), "pid"]) if len(calls) else set(),
             "completed": set(calls.loc[calls["callcode"].astype(str).str.strip().eq("1"), "pid"])
             if len(calls) and "callcode" in calls.columns else set()}
    overall = {"attempted": "ever_attempted", "reached": "ever_picked_up", "completed": "is_complete"}
    lists = summary_view["assigned_list"].fillna("").astype(str).str.strip()         if "assigned_list" in summary_view.columns else pd.Series("", index=summary_view.index)
    groups = [("All lists", summary_view)]
    for name in sorted({v for v in lists if v}, key=_list_key, reverse=True):
        groups.append((name, summary_view[lists == name]))
    rows = []
    for name, g in groups:
        n = len(g)
        row = {"list": name, "pids": n,
               # open now: called at least once and not closed (case_state Action)
               "active": int((g.get("case_state", pd.Series("", index=g.index)).astype(str)
                              == "Action").sum())}
        for k, col in overall.items():
            v = pd.to_numeric(g.get(col, 0), errors="coerce").fillna(0)
            row[f"{k}_all"] = int((v == 1).sum())
            row[f"{k}_today"] = int(g["pid"].isin(today[k]).sum())
        rows.append(row)
    return pd.DataFrame(rows)


# Survey-quality questions at the end of the interview (some are not on the
# form yet; their columns stay blank until they are).
QC_FIELDS = ["qc1_noise", "qc2_drops", "qc3_underst", "qc4_attention",
             "qc4_attention_yes", "qc6_difficult", "qc6_difficult_other"]
END_FIELDS = ["full_end_survey", "partial_end_survey"]


def latest_answers(subs, cols):
    """pid -> the latest non-empty answer to each form field in `cols`, from
    Long Survey rows only (the Communications form carries no interview
    content; supervisor rows are paperwork). A field the form does not have
    yet comes back blank. Adds topup_amount: the top-up rate of the
    completion, or of the resume if that is the only one."""
    d = subs
    if "survey_type" in d.columns:
        d = d[d["survey_type"].astype(str).str.strip().eq("Long Survey")]
    d = d[~review._is_sup(d)] if len(d) else d
    t = _to_dt(d["endtime"] if "endtime" in d.columns else pd.Series("", index=d.index))
    if "starttime" in d.columns:
        t = t.fillna(_to_dt(d["starttime"]))
    d = d.assign(_t=t.values).sort_values("_t")
    out = pd.DataFrame({"pid": d["pid"].dropna().unique()}) if len(d) else pd.DataFrame(columns=["pid"])
    want = list(dict.fromkeys(list(cols) + ["topup_rate", "topup_rate_rs"]))
    for c in want:
        if c in d.columns:
            v = d[d[c].astype(str).str.strip().ne("")].groupby("pid")[c].last()
            out[c] = out["pid"].map(v).fillna("").astype(str)
        else:
            out[c] = ""
    out["topup_amount"] = out["topup_rate"].where(out["topup_rate"] != "", out["topup_rate_rs"])
    return out

# 📨 Assigned, not called yet: after this many minutes with no form sent, the
# supervisor checks the enumerator is still on the call.
ON_CALL_CHECK_MIN = 60

# Enumerators working at once = how many pids are handed out together. Those
# are tried at about the same time, so within one round the order can blur;
# a pid more than this many places behind the front of its list was skipped.
ASSIGN_WINDOW = 8


def skipped_in_order(roster, window=ASSIGN_WINDOW, handed=(), off_list=()):
    """pid -> the front of its call list, for never-called pids left behind.

    A call list is one recruitment day's day-4 or day-5 list. Its FRONT is the
    highest `call_order` already tried (any submission at all). A never-called
    pid whose call_order is more than `window` places behind that front should
    already have been handed out: with 8 enumerators trying #20-28, #8 is
    skipped. Pids without a call_order are never flagged.

    off_list: pids called without being assigned (someone took a case off the
    list). They do not move the front: the list carries on in the order it
    was following, and the pids between are not flagged."""
    if roster.empty:
        return pd.Series(dtype=float)
    d = with_list_order(roster)
    # tried = called at all, or assigned in the dashboard (assign.py)
    tried = (d["case_state"].astype(str) != "Not assigned") | d["pid"].isin(set(handed))
    lst = d["date_recruited"].astype(str) + "|" + d["_day"].astype(str)
    sets = tried & d["_ord"].notna() & ~d["pid"].isin(set(off_list))
    front = d.loc[sets].groupby(lst[sets])["_ord"].max()
    d["_front"] = lst.map(front)
    behind = (~tried) & d["_ord"].notna() & d["_front"].notna() & (d["_ord"] < d["_front"] - window)
    return pd.Series(d.loc[behind, "_front"].values, index=d.loc[behind, "pid"].values)


ORANGE_CSS = "color: #f08c00; font-weight: 600"


def style_rows(df, red=None, orange=None):
    """Red rows for `red`, orange for `orange` (red wins where both apply)."""
    if df.empty:
        return df
    red = (red.reindex(df.index, fill_value=False).astype(bool) if red is not None
           else pd.Series(False, index=df.index))
    orange = (orange.reindex(df.index, fill_value=False).astype(bool) if orange is not None
              else pd.Series(False, index=df.index)) & ~red
    if not (red.any() or orange.any()):
        return df
    styles = pd.DataFrame("", index=df.index, columns=df.columns)
    styles.loc[orange, :] = ORANGE_CSS
    styles.loc[red, :] = OVERDUE_CSS
    return df.style.apply(lambda _: styles, axis=None)


NO_CALLBACK_TIME = "Not specified, check final comments"


def _blank(s):
    return s.fillna("").astype(str).str.strip().replace({"nan": ""}).eq("")


def followup_view(rows):
    """Display columns for ⏰ To be followed up (the Callback queue).

    overdue      Yes / No, from callback_overdue (red rows, see style_overdue)
    callback_due blank -> "Not specified, check final comments": a 2_D drop or a
                 reschedule logged without a time carries none, and the time, if
                 any, was written in the comment instead
    callback_by  WHO calls back: the survey records "enumerator" or "respondent".
                 blank -> "enumerator" (our side calls back unless the respondent
                 said they would)
    comments     rsd_reason and last_comment (the final comment) in one column,
                 so the queue needs one free-text column instead of two"""
    out = rows.copy()
    out["overdue"] = (pd.to_numeric(out.get("callback_overdue", 0), errors="coerce")
                      .fillna(0).eq(1).map({True: "Yes", False: "No"}))
    due = out.get("callback_due", pd.Series("", index=out.index)).fillna("").astype(str).str.strip()
    out["callback_due"] = due.mask(_blank(due), NO_CALLBACK_TIME)
    by = out.get("callback_by", pd.Series("", index=out.index)).fillna("").astype(str).str.strip()
    out["callback_by"] = by.mask(_blank(by), "enumerator")
    out["comments"] = merged_comments(out)
    return out


def merged_comments(rows):
    """rsd_reason, then last_comment (the final comment), in one column: only
    one if the other is empty, once if they are identical. rsd_reason alone is
    blank on most rows, so it never earns a column of its own."""
    rsd = rows.get("rsd_reason", pd.Series("", index=rows.index)).fillna("").astype(str).str.strip()
    com = rows.get("last_comment", pd.Series("", index=rows.index)).fillna("").astype(str).str.strip()
    return [r if (not c or c == r) else c if not r else f"{r} — {c}"
            for r, c in zip(rsd.replace({"nan": ""}), com.replace({"nan": ""}))]


def review_resume_view(rows):
    """Display columns for 🔎 To be reviewed and ▶️ To be resumed: comments
    merged, and "never reached" where nobody has spoken to the respondent yet
    (a blank last_contact_date looked like missing data)."""
    out = rows.copy()
    out["comments"] = merged_comments(out)
    lc = out.get("last_contact_date", pd.Series("", index=out.index)).fillna("").astype(str).str.strip()
    out["last_contact_date"] = lc.mask(lc.isin(["", "nan", "NaT"]), "never reached")
    return out


def count_pct(series, label):
    """Value counts as a small table with a % column and a Total row."""
    vc = series[series.astype(str).str.strip() != ""].value_counts()
    total = int(vc.sum())
    d = vc.rename_axis(label).reset_index(name="pids")
    d["%"] = (100 * d["pids"] / total).round().astype(int).astype(str) + "%" if total else "0%"
    d.loc[len(d)] = ["Total", total, "100%"]
    return d


SHIFTS_MOST, ATTEMPTS_MAX = 4, 8   # keep-calling escalation thresholds

# WhatsApp outreach is hidden for now (not in use). The `whatsapp` overlay is
# still computed in open_with_buckets, so flipping this back to True restores
# both the queue section and the monitoring-summary row with no other change.
SHOW_WHATSAPP = False
# ⏱️ Pace today tab (pace.py): hidden for now; set True to show it again.
SHOW_PACE = False


# Open pids whose saved form came in after the supervisor's send order
# (review.form_sent), set once the data is loaded: nobody calls them again,
# they only wait for the supervisor to close them.
_TO_CLOSE = set()


def open_with_buckets(cases, summary):
    """Open pids with effort columns merged and the Review escalation applied.
    Single source of truth for the action queues AND the monitoring summary."""
    su = cases["status"].astype(str).str.upper()
    oc = cases[su.isin({s.upper() for s in OPEN_STATUSES})].copy()
    oc["_active_first"] = (oc["status"].str.upper() == "ACTIVE").astype(int)
    # The times_* history counts live on the SUMMARY only, so they have to be
    # merged in here or the queues cannot show them. ever_rescheduled /
    # ever_dropped were merged in for the Callback queue alone and are no longer
    # used, so they are gone.
    # NB: `active_partialsave` is NOT pulled in here. It already rides on `cases`
    # (rollup derives it from the case's own callcode), so merging the summary's
    # copy too would collide into active_partialsave_x/_y and disappear from every
    # table that names it - the same trap documented for was_partialsaved.
    eff = summary[[c for c in
                   ["pid", "total_attempts", "shifts_covered_n", "shifts_to_try",
                    "numbers_tried_of_available", "numbers_wrong",
                    "times_rescheduled", "times_dropped",
                    "times_noanswer", "times_off",
                    "last_section", "tab_id", "last_comment", "last_submission_time",
                    "assigned_list", "call_order", "date_recruited"]
                   if c in summary.columns]]
    oc = oc.merge(eff, on="pid", how="left")
    oc["shifts_tried"] = (oc["shifts_covered_n"].fillna(0).astype(int).astype(str) + "/5")
    ta = oc["total_attempts"].fillna(0)
    sc = oc["shifts_covered_n"].fillna(0)
    # Escalation = a pid worked hard and still not finished. Shifts and attempts
    # are an OR, not an AND: either one on its own is grounds for a supervisor to
    # look. `is_complete` is always 0 here (open cases only), but the test is kept
    # so the rule reads as written: "and still no completion".
    #
    # A CALLBACK IS NEVER ESCALATED, on either count. A scheduled callback is a
    # promise to the respondent with a time attached, so the only useful thing to
    # do with it is ring it at that time — moving it to Review buried it in a
    # supervisor list and took it off the call list, which is the opposite of what
    # a due appointment needs. Overdue used to escalate too, and does not any
    # more: it is a colour on the row now (style_overdue), not a different queue.
    # Callbacks therefore stay put, and "To be followed up" is once again exactly
    # the Callback bucket — no overlay needed, unlike Resume below.
    _is_callback = oc["action_bucket"] == "Callback"
    many_shifts = sc >= SHIFTS_MOST
    many_att = ta > ATTEMPTS_MAX
    esc_worked = (many_shifts | many_att) & (oc["is_complete"] != 1) & ~_is_callback
    # say which condition fired, so the queue is actionable rather than a bare label
    _why = pd.DataFrame({
        f"{SHIFTS_MOST}+/5 shifts": many_shifts & esc_worked,
        f">{ATTEMPTS_MAX} attempts": many_att & esc_worked,
    })
    # A list comprehension, NOT _why.apply(..., axis=1): on an EMPTY frame apply
    # returns a DataFrame rather than a Series, and assigning that to a single
    # column raises. Zero open cases is normal (every queue filtered out, or a
    # roster with nothing open), so this path has to survive it.
    oc["review_reason"] = [" + ".join(_why.columns[row]) for row in _why.values]
    oc.loc[esc_worked, "action_bucket"] = "Review"
    # non-exclusive overlay: the Resume queue is every pid STILL holding a partial
    # save (last submission a 4_* - see rollup.is_active_partialsave) plus the
    # code-based Resume bucket (3_D). An overlay rather than a bucket because a
    # 4_SC partial also carries a scheduled callback time and belongs in the
    # Callback list too, and a partial escalated for review has to stay visible
    # here as well. `action_bucket` remains the exclusive partition the monitoring
    # summary totals on, so nothing is double-counted there.
    _aps = (pd.to_numeric(oc["active_partialsave"], errors="coerce").fillna(0)
            if "active_partialsave" in oc.columns else pd.Series(0, index=oc.index))
    oc["resume_queue"] = ((oc["action_bucket"] == "Resume") | (_aps == 1)).astype(int)
    # Saved form sent: out of every call queue, into 🛂 Supervisor review.
    _cl = oc["pid"].isin(_TO_CLOSE)
    oc.loc[_cl, "action_bucket"] = "To close"
    oc.loc[_cl, "resume_queue"] = 0
    # non-exclusive overlay: an open 2_ pid attempted >= 3 times should also be tried
    # on WhatsApp (it still shows in its primary queue too).
    oc["whatsapp"] = (oc["callcode"].astype(str).str.startswith("2_") & (ta >= 3)).astype(int)
    return oc


# Curated columns for the on-screen Respondent summary (the CSV download keeps all).


st.title("📞 Call-Tracking Monitor Dashboard")

try:
    # Supervisor review log (review.py). Never raises: when the service account
    # is not set up it comes back empty and the dashboard runs exactly as before.
    decisions, decisions_meta = review.load_decisions()
    # One name per enumerator, from the `enumerators` tab (enumerators.py).
    enum_roster, enum_meta = enumerators.load_enumerators()
    name_map = enumerators.alias_map(enum_roster)
    subs, sample, cases, summary, meta = load_all(decisions=decisions, name_map=name_map)
except Exception as e:
    st.error(f"Could not load / roll up the data.\n\n{e}")
    st.stop()

# ---- WRONG-ROSTER GUARD -----------------------------------------------------
# Reading the wrong sample tab is the one failure that looks completely healthy:
# every figure computes fine, they are just about the wrong people. Say so loudly
# and at the top, because nothing further down the page would give it away.
_sample_tab = meta["sample"]["tab"]
if _sample_tab != EXPECTED_SAMPLE_TAB:
    st.error(
        f"🛑 **Reading the wrong roster tab: `{_sample_tab}`** — "
        f"expected `{EXPECTED_SAMPLE_TAB}`. Every number on this page is about "
        "the wrong set of respondents. The page still renders normally, which "
        "is exactly why this needs saying here."
    )
    st.caption(
        "**Fix:** open this app's ⚙ **Settings → Secrets** and set "
        "`sample_csv_url` to the link of this round's `data_entry` tab (it ends in "
        "`gid=<number>`; it must have the `pid` and `phone_sample_status` columns). The app "
        "restarts on its own. Locally the same line lives in "
        "`dashboard/.streamlit/secrets.toml`."
    )

# ---- ROSTER: the eligible sign-ups, and nothing else ------------------------
# The data_entry tab carries the WHOLE recruited roster: eligible sign-ups,
# refusals, and everyone screened out by an ineligibility determinant. Only
# `phone_sample_status = "Eligible - signed up"` may be called, so that pool is
# THE STARTING POINT for every figure this dashboard reports — KPIs, queues,
# per-enumerator effort, completion and attrition rates all denominate on it.
# Filtering here, immediately after the load, means nothing downstream can widen
# it back out. The PI dashboard is unaffected: it keeps the full roster.
_roster = eligible_roster(summary)
n_full = len(summary)
# A row the sheet calls signed-up while an ineligibility determinant also fires
# is a data-entry contradiction. Zero on the 2026-08 sheet; surfaced, not hidden.
n_conflict = int((_roster & (summary["eligible_to_call"] == 0)).sum())
summary_full = summary          # pre-filter frame, for the diagnostics panel
review.set_pid_info(summary_full)   # decisions rows carry list + call order
summary = summary[_roster].copy()
_roster_pids = set(summary["pid"])
n_offroster_cases = int((~cases["pid"].isin(_roster_pids)).sum())
cases = cases[cases["pid"].isin(_roster_pids)].copy()
subs = subs[subs["pid"].isin(_roster_pids)].copy() if "pid" in subs.columns else subs

# Supervisor review: the note for the enumerators (keep trying / sent back) rides
# on every case row so each queue can show it, and a validated flag for the
# Inactive tab. cases_roster is kept BEFORE the sidebar filters, for the review
# tab, which must list everything waiting whichever batch the sidebar is on.
_notes = review.notes_by_pid(decisions)
cases["supervisor_note"] = cases["pid"].map(_notes).fillna("")
_validated = review.validated_pids(decisions)
_TO_CLOSE = review.form_sent(decisions, subs)
# First assignments made in the dashboard (assign.py): who has been handed out,
# and the dropdown of enumerators to hand out to.
_asg = assign.assignments(decisions)
_handed = set(_asg["pid"])
_enum_names = (list(enum_roster["name"]) if len(enum_roster) else
               sorted({n for n in subs.get("enum_name", pd.Series(dtype=str)).astype(str).str.strip()
                       if n} - {review.editor_name()}))
_asg_checks = assign.checks(summary, subs, _asg)
# Called without being assigned: they do not move a list's front (skipped_in_order).
_off_list = set(_asg_checks["unassigned"]["pid"]) if len(_asg_checks["unassigned"]) else set()
cases_roster = cases


_, right = st.columns([4, 1])
if right.button("🔄 Refresh now"):
    st.cache_data.clear()
    st.rerun()

# Which tabs this view is actually built from, and when they were read. Without
# this there is no way to tell a stale cache from fresh data on screen.
# (the data-source and roster detail now live in the diagnostics panel at the
#  very bottom of the page — see "What this page is built from")

# --- Filter: one row across the top of the page, always visible -------------
# Priority list (assigned_list, e.g. "12Nov-D4"), keyed by pid, so it narrows
# `cases` and the summary through the pid list. Empty = all lists.
#   Supervisor review, To be revised and Attendance ignore it on purpose.
route_col = route_column(summary)          # still shown as a column in tables

_aday = (summary["assigned_list"].fillna("").astype(str).str.strip()
         if "assigned_list" in summary.columns else pd.Series("", index=summary.index))


def _list_key(v):
    """Order the lists by date, then day number: '03Nov-D4' < '03Nov-D5' < '12Nov-D4'.
    Plain values without a date ('4', '5') come first."""
    d = pd.to_datetime(v.split("-")[0], format="%d%b", errors="coerce")
    n = pd.to_numeric(assigned_list_number(pd.Series([v])), errors="coerce").iloc[0]
    return (pd.notna(d), d.dayofyear if pd.notna(d) else 0, n if pd.notna(n) else 0, v)


list_options = sorted({v for v in _aday if v}, key=_list_key)

# A tinted box so the filter reads as a control, apart from the content. The
# container's key becomes the CSS class st-key-filter_bar; the fill is
# translucent so it works in the light and the dark theme.
st.markdown("""<style>
.st-key-filter_bar {background: rgba(28,126,214,.11); border: 1px solid rgba(28,126,214,.40);
  border-radius: 10px; padding: 10px 16px 4px;}
</style>""", unsafe_allow_html=True)
_filter_box = st.container(key="filter_bar")
with _filter_box:
    # Starts on the lists being called today (first call day to last call day,
    # e.g. 12Nov-D4 on 16-18 Nov); clear it to see every list.
    _active_today = [v for v in active_lists(summary, pd.Timestamp.now(tz="UTC").date())
                     if v in list_options]
    # `default` only applies the first time the page opens: a tab left open
    # since yesterday kept yesterday's lists (Do now, Progress, the queues).
    # Follow today's lists when they change, unless someone picked their own.
    _ss = st.session_state
    _prev_auto = _ss.get("flt_lists_auto")
    if _prev_auto is not None and list(_prev_auto) != _active_today:
        if "flt_lists" not in _ss or list(_ss["flt_lists"]) == list(_prev_auto):
            _ss["flt_lists"] = _active_today
    elif "flt_lists" in _ss:
        _ss["flt_lists"] = [v for v in _ss["flt_lists"] if v in list_options]
    _ss["flt_lists_auto"] = _active_today
    picked_lists = st.multiselect("🔎 Filter · Priority list (assigned_list)", list_options,
                                  default=None if "flt_lists" in _ss else _active_today,
                                  key="flt_lists", placeholder="All lists",
                                  help="Starts on the lists being called today. Pick other "
                                       "call lists, or clear it to see all.")
base_pids = set(summary.loc[_aday.isin(picked_lists).values, "pid"]) if picked_lists else None
keep_pids = base_pids

summary_view = summary
summary_base = summary if base_pids is None else summary[summary["pid"].isin(base_pids)]
if keep_pids is not None:
    cases = cases[cases["pid"].isin(keep_pids)]
    summary_view = summary_view[summary_view["pid"].isin(keep_pids)]
_filter_box.caption(f"Showing **{len(summary_view)}** of {len(summary)} pids.")

# Tab ORDER is set here; the `with tab_*:` bodies further down can stay in any
# order, Streamlit renders each into its own tab regardless.
_TAB_NAMES = ["🧾 Calls summary", "🗓️ Attendance", "🧭 Lists by enumerator"]     + (["⏱️ Pace today"] if SHOW_PACE else []) + ["✅ Active pids", "🗄️ Inactive pids", "💾 Partial saves", "🛂 Supervisor review", "📖 Guide"]
_tabs = st.tabs(_TAB_NAMES)
if SHOW_PACE:
    (tab_summary, tab_attend, tab_lists, tab_pace, tab_action, tab_archive, tab_partial,
     tab_review, tab_guide) = _tabs
else:
    (tab_summary, tab_attend, tab_lists, tab_action, tab_archive, tab_partial,
     tab_review, tab_guide) = _tabs
    tab_pace = None

# ============================================================================
# TAB 1 — RESPONDENT SUMMARY (supervisor view: one row per respondent, whole sample)
# ============================================================================
with tab_summary:
    # Reads top to bottom in the order an enumerator works: what to do now (by
    # priority), what has gone wrong, then how far along we are. Explanations
    # live in guide.html (the 📖 Guide tab).
    sk = summary_kpis(summary_view)
    resp = sk["respondents"] or 1
    ea_pct = round(100 * sk["ever_attempted"] / resp)
    total_att = int(pd.to_numeric(summary_view["total_attempts"], errors="coerce").fillna(0).sum())
    avg_att = round(total_att / sk["ever_attempted"], 1) if sk["ever_attempted"] else 0
    # "contacted" = ever picked up; it denominates the second completion tile.
    n_picked = int((summary_view["ever_picked_up"] == 1).sum())
    # TWO completion rates: how far through the sample we are, vs. how well the
    # interview converts once someone answers. Completing requires answering, so
    # the second cannot exceed 100%.
    done_of_contacted = round(100 * sk["completed"] / n_picked) if n_picked else 0

    # ---- the work, counted once for the whole page ----------------------------
    ocb = open_with_buckets(cases, summary)
    cnt = ocb["action_bucket"].value_counts() if len(ocb) else pd.Series(dtype=int)
    n_followup, n_resume = int(cnt.get("Callback", 0)), int(cnt.get("Resume", 0))
    # What the Resume queue LISTS: held partials + 3_D, overlapping the other
    # queues. `n_resume` (the exclusive bucket) is what `actionable` totals on,
    # so nothing double-counts.
    n_resume_shown = int(ocb["resume_queue"].sum()) if len(ocb) else 0
    n_keep, n_review = int(cnt.get("Keep calling", 0)), int(cnt.get("Review", 0))
    # What To keep calling LISTS: its buckets without the partial saves (those
    # are resumed from ▶️ To be resumed). n_keep / n_review stay the exclusive
    # buckets that `actionable` totals on.
    _kc = (ocb[ocb["resume_queue"] != 1]["action_bucket"].value_counts() if len(ocb)
           else pd.Series(dtype=int))
    n_keep_shown, n_review_shown = int(_kc.get("Keep calling", 0)), int(_kc.get("Review", 0))
    # Never-called pids follow only the priority list (no call date
    # to filter on): summary_base, as in To be assigned.
    _unassigned = summary_base[(summary_base["case_state"] == "Not assigned")
                               & (summary_base["eligible_to_call"] == 1)]
    n_assign = len(_unassigned)
    n_whatsapp = int(ocb["whatsapp"].sum()) if len(ocb) else 0   # hidden unless SHOW_WHATSAPP
    total = len(set(summary_view["pid"]) | set(_unassigned["pid"]))
    actionable = n_followup + n_resume + n_keep + n_review + n_assign
    pct = round(100 * actionable / total) if total else 0
    # the follow-up queue split by urgency, so the most owed calls lead
    _cb = ocb[ocb["action_bucket"] == "Callback"] if len(ocb) else ocb
    n_overdue = (int((pd.to_numeric(_cb["callback_overdue"], errors="coerce").fillna(0) == 1).sum())
                 if len(_cb) and "callback_overdue" in _cb.columns else 0)
    n_next_hour = (int(_cb["callback_when"].astype(str).eq("within 1h").sum())
                   if len(_cb) and "callback_when" in _cb.columns else 0)
    n_other_cb = max(n_followup - n_overdue - n_next_hour, 0)
    _now = data_now(summary)
    # never-called pids left on the lists due today (first-call day = recruited
    # + 4 or 5), and on lists due in the last few days that still have some
    _clock_day = pd.Timestamp.now(tz="UTC").date()        # Sierra Leone = GMT
    _due = lists_due(_unassigned, _clock_day, lookback=WAIT_DAYS)
    _due_tiles = []
    for _r in _due.itertuples():
        if _r.due == _clock_day:
            _due_tiles.append((int(_r.left), f"left on {_r.assigned_list}", BLUE, "first call today"))
        else:
            _due_tiles.append((int(_r.left), f"left on {_r.assigned_list}", RED,
                               f"due {_r.due:%a %d %b}, overdue"))
    if not any(_r.due == _clock_day for _r in _due.itertuples()):
        _due_tiles.insert(0, (0, "no list due today", BLUE))
    n_due = int(_due["left"].sum()) if len(_due) else 0

    # ---- 1. DO NOW: the work, grouped by what the enumerator has to do --------
    # Each category is one line: its name and total on the left, the counts
    # that need attention on the right (most urgent first).
    _rc = summary_view[summary_view.get("recontacted_after_complete", 0) == 1]
    _ac = summary_view[summary_view.get("recontacted_after_close", 0) == 1]
    _held = summary_view[pd.to_numeric(summary_view.get("active_partialsave", 0),
                                       errors="coerce").fillna(0) == 1]
    _tab = (_held["tab_id"] if "tab_id" in _held.columns
            else pd.Series("", index=_held.index)).fillna("").astype(str).str.strip()
    _no_tab = _held[_tab.eq("")]
    # never-called pids the call list has moved past (see skipped_in_order)
    _skipped = skipped_in_order(summary, handed=_handed, off_list=_off_list)
    n_skipped = int(summary_view["pid"].isin(_skipped.index).sum())

    # same pids as 📨 Assigned, not called yet in ✅ Active pids (sidebar lists)
    _late_asg = _asg_checks.get("late", pd.DataFrame())
    if len(_late_asg) and base_pids is not None:
        _late_asg = _late_asg[_late_asg["pid"].isin(base_pids)]
    n_asg_late = len(_late_asg)

    def _category(title, total_n, items, where):
        category_row(title, total_n, where, items)

    st.subheader(f"🎯 Do now — {actionable} open pids ({pct}% of {total})")
    _category("⏰ To follow up", n_followup,
              [(n_overdue, "overdue", RED, "call first"),
               (n_next_hour, "due in the next hour", ORANGE),
               (n_other_cb, "later", BLUE)], "⏰ To be followed up")
    _category("▶️ To resume", n_resume_shown,
              [(n_resume_shown, "partial saves to resume", BLUE, "on the tablet that saved it"),
               (len(_no_tab), "with no tablet id", RED, "💾 Partial saves")], "▶️ To be resumed")
    _category("🆕 To assign", n_due,
              _due_tiles
              + [(n_skipped, "skipped in list order", RED, "assign now"),
                 (n_asg_late, f"assigned, not called in {assign.LATE_MINUTES} min",
                  RED, "📨 Assigned, not called yet")], "🆕 To be assigned")
    _category("📵 Keep trying", n_keep_shown + n_review_shown,
              [(n_keep_shown, "to keep calling", BLUE),
               (n_review_shown, "hard to reach", ORANGE, "supervisor")],
              "📵 To keep calling")
    if SHOW_WHATSAPP:
        _category("📱 WhatsApp", n_whatsapp, [(n_whatsapp, "to message", BLUE)], "📱 WhatsApp")
    st.caption("Top to bottom = priority. The lists are in ✅ Active pids.")

    # ---- 2. FIX: calls that should not have happened (only when they did) -----
    # cases the Data Team sent back (Supervisor review: ACTIVE / reopened) that
    # nobody has called since: same rule as 🔁 To be revised, whole roster
    _sent_back = review.reactivated(decisions, subs, assign.utc_now())
    _sent_back = _sent_back[~_sent_back["pid"].isin(_TO_CLOSE)]
    _sent_back = _sent_back[_sent_back["pid"].isin(open_with_buckets(cases_roster, summary)["pid"])]
    _sent_back = _sent_back[~_sent_back["pid"].isin(review.actioned(decisions, _sent_back))]
    # A sent-back case called BEFORE its supervisor ticked ✔ done in To be
    # revised: the call went ahead without the note being confirmed. After the
    # tick, calls are normal work and are not flagged.
    _early = review.called_before_done(decisions, subs)
    # ✔ seen: items a supervisor marked as seen (nothing more to do) leave the
    # section; a new event on the same pid (another call) is flagged again.
    _acked = review.acknowledged(decisions)

    def _unseen(rows, check, when_col):
        if rows is None or len(rows) == 0:
            return rows, 0
        when = rows[when_col] if when_col in rows.columns else pd.Series("", index=rows.index)
        keys = [review.fix_key(check, p, w) for p, w in zip(rows["pid"], when)]
        rows = rows.assign(_ack=keys)
        seen = rows["_ack"].isin(_acked)
        return rows[~seen], int(seen.sum())
    _rc, _n_seen_rc = _unseen(_rc, "after_complete", "last_submission_time")
    _ac, _n_seen_ac = _unseen(_ac, "after_close", "last_submission_time")
    _early, _n_seen_early = _unseen(_early, "before_done", "called_at")
    _un, _n_seen_un = _unseen(_asg_checks["unassigned"], "unassigned", "first_call_at")
    _n_seen = _n_seen_rc + _n_seen_ac + _n_seen_early + _n_seen_un
    _fix = [(len(_sent_back), "sent back by the Data Team to revise", RED,
             "call first · 🔁 To be revised"),
            (len(_rc), "called again after completing", RED, "table below"),
            (len(_ac), "called after a supervisor closed them", RED, "table below"),
            (len(_un), "called without being assigned", ORANGE,
             "table below"),
            (len(_early), "called before the supervisor ticked ✔ done", ORANGE,
             "sent back · table below")]
    # (Who makes a call does not matter: a pid first called by someone other
    # than the enumerator it was assigned to is not flagged.)
    st.divider()
    if any(f[0] for f in _fix):
        st.subheader("⚠️ To fix")
        flag_tiles([f for f in _fix if f[0]])
    else:
        st.subheader("✅ Nothing to fix")
    # Only the editor (the Data Team supervisor who unlocked editing in
    # 🛂 Supervisor review) marks items as seen; everyone else sees the tables.
    _ack_can = review.editor_unlocked() and not review.writer_problem()
    if "ack_round" not in st.session_state:
        st.session_state["ack_round"] = 0
    if st.session_state.get("ack_flash"):
        st.success(st.session_state.pop("ack_flash"))

    def _fix_table(title, rows, cols, check, rename=None):
        """One To fix table with a ✔ seen tick for the editor: tick, save.
        Saved in the decisions log (ack / seen) under the editor's name; the
        item then leaves this list. Read-only for everyone else."""
        if rows is None or rows.empty:
            return
        st.markdown(f"**{title} ({len(rows)})**")
        show = rows[[c for c in cols if c in rows.columns]].rename(columns=rename or {})
        if not _ack_can:
            ch.dataframe(show, width="stretch", hide_index=True)
            return
        show.insert(0, "seen", False)
        r = st.session_state["ack_round"]
        with st.form(f"ack_form_{check}_{r}", border=False):
            ed = ch.data_editor(
                show, hide_index=True, width="stretch", key=f"ack_ed_{check}_{r}",
                disabled=[c for c in show.columns if c != "seen"],
                column_config={"seen": st.column_config.CheckboxColumn(
                    "✔ seen", width="small",
                    help="Tick once you have seen it and nothing more can be done. It "
                         "leaves this list; a new call on the pid flags it again.")})
            _n1, _n2 = st.columns([3, 1])
            note = _n1.text_input("Note (optional)", key=f"ack_note_{check}_{r}",
                                  placeholder="e.g. assigned TS29060A3 but called this one")
            go = _n2.form_submit_button(f"✔ Mark ticked as seen (as {review.editor_name()})")
        if go:
            picked = rows.loc[ed.index[ed["seen"].astype(bool)]]
            by = review.editor_name()
            if picked.empty:
                st.warning("Tick at least one row first.")
            else:
                try:
                    review.append_decisions([
                        {"sup_time": review.now_text(), "sup_by": by.strip(), "pid": p,
                         "sup_type": "ack", "sup_action": "seen",
                         "sup_comment": title + (f" — {note.strip()}" if note.strip() else ""),
                         "sup_ref_key": k}
                        for p, k in zip(picked["pid"], picked["_ack"])])
                except Exception as e:
                    st.error(f"Not saved — {e}")
                else:
                    st.session_state["ack_round"] += 1
                    st.session_state["ack_flash"] = (f"✔ Marked {len(picked)} as seen: "
                                                     + ", ".join(picked["pid"].astype(str)))
                    st.cache_data.clear()
                    st.rerun()

    if any(f[0] for f in _fix) and not _ack_can:
        st.caption("🔒 Only the Data Team supervisor can mark these as seen: unlock "
                   "editing in 🛂 Supervisor review (🔒 Unlock editing).")
    _fix_table("Called again after completing", _rc,
               ["pid", "route_recruited", "enumerator", "current_callcode",
                "total_attempts", "last_submission_time"], "after_complete")
    _fix_table("Called after a supervisor closed them", _ac,
               ["pid", "route_recruited", "enumerator", "current_callcode",
                "calls_after_close", "last_submission_time"], "after_close")
    if _early is not None and len(_early):
        _fix_table("Called before the supervisor ticked ✔ done", _early,
                   [c for c in _early.columns if c != "_ack"], "before_done")
    if _un is not None and len(_un):
        _fix_table("Called without being assigned",
                   _un.assign(first_call_at=pd.to_datetime(_un["first_call_at"])
                              .dt.strftime("%d %b %H:%M")),
                   [c for c in _un.columns if c != "_ack"], "unassigned",
                   rename={"first_caller": "called_by"})
    if _n_seen:
        st.caption(f"✔ {_n_seen} item(s) already marked as seen are hidden "
                   "(they are in the decisions log, type ack).")

    # ---- 3. PROGRESS: per call list, overall and today -------------------------
    # Same layout as Do now: one line per list (newest first, after all lists
    # together). Pids in the sample are always grey (a size, not a signal);
    # then the share attempted, reached (picked up at least once) and
    # completed, over the whole survey and today. Shares are of everyone on
    # the list (unconditional).
    _prog_day = pd.Timestamp.now(tz="UTC").date()          # Sierra Leone = GMT
    _subs_view = subs[subs["pid"].isin(keep_pids)] if keep_pids is not None else subs
    _prog = list_progress(summary_view, _subs_view, _prog_day)
    st.divider()
    st.subheader(f"📈 Progress — today is {_prog_day:%a %d %b}")

    def _pc(k, n):
        return f"{round(100 * k / n)}%" if n else "–"
    for _p in _prog.itertuples():
        _first = ""
        if _p.list != "All lists":
            _fc = first_call_date(summary_view[summary_view["assigned_list"].astype(str).str.strip()
                                               == _p.list].head(1))
            _first = f"first call {_fc.iloc[0]:%a %d %b}" if len(_fc) and pd.notna(_fc.iloc[0]) else ""
        def _share(k, w):
            v = getattr(_p, f"{k}_{w}")
            return (_pc(v, _p.pids), k, (GREEN if k == "completed" else BLUE) if v else GREY, f"{v} pids")
        progress_row(f"📋 {_p.list}", _first or "every list together", [
            ("Overall", [(_p.pids, "in the sample", GREY)]
             + [_share(k, "all") for k in ("attempted", "reached", "completed")]),
            ("Today", [None] + [_share(k, "today") for k in ("attempted", "reached", "completed")]),
            ("Now", [None, (_p.active, "active pids", BLUE if _p.active else GREY,
                            f"open now · {_pc(_p.active, _p.pids)} of the list")]),
        ])
    st.caption("Shares are of everyone on the list. Reached = picked up the phone at least once. "
               "Today = calls made today (Sierra Leone time).")


# ============================================================================
# TAB 2 — ACTION QUEUES (enumerator view: what to do now, per open case)
# ============================================================================
with tab_action:
    # NB: only the QUEUES depend on `cases` (they are built from call attempts).
    # "To be assigned" is built from `summary` and is exactly what you need to see
    # when nothing has been called yet — so it must live OUTSIDE this guard, or a
    # roster with no submissions shows an empty tab instead of the whole workload.
    if cases.empty:
        st.info("No calls logged yet.")
    else:
        status = cases["status"].astype(str).str.upper()

        st.subheader("Work queues — open pids")
        # One line of key for the shift letters; every other explanation of the
        # queues (codes, rules, columns) lives in guide.html (the 📖 Guide tab).
        st.caption("Shifts: A 07:30–09:30 · B 09:30–12:30 · C 12:30–15:30 · "
                   "D 15:30–17:30 · E 17:30–20:30")

        open_cases = open_with_buckets(cases, summary)   # shared with the monitoring summary

        # ---- 🔁 To be revised — Data Team checked -----------------------------
        # Cases the supervisor sent back or reopened in Supervisor review, that
        # nobody has called since. First on the page: a direct instruction. The
        # first call afterwards moves the pid back into its normal queue; while
        # it waits here it is left out of the other queues, so nobody calls it
        # twice.
        # Whole roster, whatever the sidebar shows: a supervisor's instruction
        # must not be hidden by the batch filter.
        _open_all = open_with_buckets(cases_roster, summary)
        _react = review.reactivated(decisions, subs, assign.utc_now())
        _react = _react[_react["pid"].isin(_open_all["pid"]) & ~_react["pid"].isin(_TO_CLOSE)]
        # A case the supervisor ticked ✔ done leaves this list (it is not new
        # work any more) and goes back to its usual queue until it is called;
        # it is listed under "Done" below for the Data Team.
        # Data Team closures are listed too, so the supervisor passes them on
        # (stop calling, update the tracking sheet) and ticks ✔ done.
        _now_rev = assign.utc_now()
        _closes = review.closures_to_pass_on(decisions)
        _closes["minutes"] = ((_now_rev - pd.to_datetime(_closes["reactivated_at"]))
                              .dt.total_seconds() // 60) if len(_closes) else []
        _rev_all = pd.concat(
            [_react.assign(action=_react["sup_action"].map(
                {"send_form": "📤 send the saved form"}).fillna("↩ back to work"))
             .drop(columns=["sup_action"]),
             _closes.assign(action=lambda x: "⛔ closed " + x["closed_code"].astype(str)
                                             + ": stop calling")
             .drop(columns=["closed_code"])],
            ignore_index=True)
        _done = review.actioned(decisions, _rev_all)
        _react_todo = _react[~_react["pid"].isin(_done)]
        _rev_todo = _rev_all[~_rev_all["pid"].isin(_done)]
        st.markdown(f"#### 🔁 To be revised — Data Team checked ({len(_rev_todo)})")
        if _rev_all.empty:
            st.caption("Nothing here right now.")
        else:
            _rv = _rev_all.merge(_open_all[[c for c in ["pid", "assigned_list", "shifts_to_try",
                                                      "total_attempts"]
                                          if c in _open_all.columns]], on="pid", how="left")
            # The last REAL call (who, and its code): the latest row is the
            # supervisor's own reopen entry, which says neither.
            _calls = subs[~review._is_sup(subs)].copy()
            _calls["_t"] = pd.to_datetime(_calls.get("endtime"), errors="coerce", utc=True,
                                          format="ISO8601")
            _last = (_calls.sort_values("_t").groupby("pid").tail(1)
                     .set_index("pid")[["callcode", "_t"]])
            _rv["callcode"] = _rv["pid"].map(_last["callcode"]).fillna("")
            _rv["last_submission_time"] = (_rv["pid"].map(_last["_t"])
                                           .dt.tz_localize(None).dt.strftime("%Y-%m-%d %H:%M")
                                           .fillna(""))
            _rv["reactivated_at"] = pd.to_datetime(_rv["reactivated_at"]).dt.strftime("%Y-%m-%d %H:%M")
            _rv["minutes_waiting"] = _rv["minutes"].astype("Int64")
            _rv = _rv.sort_values("minutes_waiting", ascending=False)
            _rv = _rv.rename(columns={"callcode": "last_callcode", "enumerator": "last_enumerator"})
            # Just what the enumerator needs: the pid, the supervisor's note, and
            # the last real call (its code and when).
            # the call list, for every row (closed cases are not in _open_all)
            if "assigned_list" in summary.columns:
                _rv["assigned_list"] = _rv["pid"].map(
                    summary.drop_duplicates("pid").set_index("pid")["assigned_list"]).fillna("")
            _rcols = [c for c in ["assigned_list", "pid", "action", "supervisor_note",
                                  "last_callcode", "last_submission_time"] if c in _rv.columns]
            # ✔ done: the supervisor ticks a case once they have acted on the
            # note; saved in the decisions log (followup / actioned), so the
            # Data Team sees who did it and when. A tick from before a later
            # reopen does not count.
            _rv["done"] = _rv["pid"].isin(_done)
            _rv["done_by"] = _rv["pid"].map(lambda p: _done[p][0] if p in _done else "")
            _rv["done_at"] = _rv["pid"].map(
                lambda p: f"{_done[p][1]:%Y-%m-%d %H:%M}" if p in _done else "")
            if "revise_round" not in st.session_state:
                st.session_state["revise_round"] = 0
            if st.session_state.get("revise_flash"):
                st.success(st.session_state.pop("revise_flash"))
            _todo_rows = _rv[~_rv["done"]]
            if _todo_rows.empty:
                st.caption("✔ All done.")
            else:
                st.caption("Tick a case once the action has been taken (back to work: the "
                           "enumerator has the note; closed: calling stopped and the tracking "
                           "sheet updated), choose who did it, and save. It then leaves this list.")
            if not _todo_rows.empty:
                # A tick that does not count: made before the case was put back to
                # work again (a newer instruction). Said on the row, so a case that
                # "keeps coming back" shows why.
                _ticks = decisions[decisions["sup_type"] == "followup"].copy()
                _ticks["_t"] = pd.to_datetime(_ticks["sup_time"], errors="coerce")
                _ticks = _ticks.sort_values("_t").drop_duplicates("pid", keep="last").set_index("pid")
                _since = (_rev_all.set_index("pid")["run_start"] if "run_start" in _rev_all.columns
                          else pd.Series(dtype="datetime64[ns]"))
                _since = _since[~_since.index.duplicated()]

                def _why_back(p):
                    if p not in _ticks.index:
                        return ""
                    t, b = _ticks.at[p, "_t"], _ticks.at[p, "sup_by"]
                    s_ = _since.get(p, pd.NaT)
                    when = f"{s_:%d %b %H:%M}" if pd.notna(s_) else "later"
                    return f"ticked by {b} {t:%d %b %H:%M}, then put back to work again {when}"
                _todo_rows = _todo_rows.assign(earlier_tick=[_why_back(p) for p in _todo_rows["pid"]])
                _show_cols = _rcols + (["earlier_tick"] if _todo_rows["earlier_tick"].ne("").any() else [])
                # One form: the ticks, who did it and the save go together in one
                # click. Before, choosing "Done by" re-ran the page first, which
                # could drop the ticks, so the save never happened.
                _sups = enumerators.supervisors(enum_roster)
                _problem = review.writer_problem()
                if _problem:
                    st.info(f"Saving is off: {_problem}")
                with st.form(f"revise_form_{st.session_state['revise_round']}", border=False):
                    _ed = ch.data_editor(
                        _todo_rows[["done"] + _show_cols], hide_index=True,
                        width="stretch", key=f"revise_editor_{st.session_state['revise_round']}",
                        disabled=_show_cols,
                        column_config={"done": st.column_config.CheckboxColumn(
                            "✔ done", width="small",
                            help="Tick once the supervisor has taken the action in the note."),
                            "earlier_tick": st.column_config.Column(
                                "⚠ ticked before", help="A tick made before the case was put back "
                                "to work again does not count: tick it again once the new "
                                "instruction is passed on.")})
                    _fc1, _fc2 = st.columns([2, 1])
                    _by = _fc1.selectbox("Done by", _sups, index=None, key="revise_by",
                                         placeholder="Who took the action (goes into the log)") or ""
                    _go = _fc2.form_submit_button("✔ Mark ticked as done", type="primary",
                                                  disabled=bool(_problem) or _todo_rows.empty)
                if _go:
                    _new = _ed[_ed["done"] & ~_ed["pid"].isin(_done)]
                    if _new.empty:
                        st.warning("Tick at least one case first.")
                    elif not _by.strip():
                        st.warning("Choose who took the action (Done by), then save again. "
                                   "Your ticks are still there.")
                    else:
                        try:
                            review.append_decisions([
                                {"sup_time": review.now_text(), "sup_by": _by.strip(), "pid": p,
                                 "sup_type": "followup", "sup_action": "actioned"}
                                for p in _new["pid"]])
                        except Exception as e:
                            st.error(f"Not saved — {e}")
                        else:
                            st.session_state["revise_round"] += 1
                            st.session_state.pop("revise_by", None)
                            st.session_state["revise_flash"] = (f"✔ Marked {len(_new)} as done: "
                                                                + ", ".join(_new["pid"]))
                            st.cache_data.clear()
                            st.rerun()
            _done_rows = _rv[_rv["done"]]
            if len(_done_rows):
                with st.expander(f"✔ Done ({len(_done_rows)})"):
                    ch.dataframe(_done_rows[_rcols + ["done_by", "done_at"]],
                                 width="stretch", hide_index=True)
        # ticked ones go back to their usual queue; the rest wait here
        open_cases = open_cases[~open_cases["pid"].isin(_react_todo["pid"])]

        BUCKETS = [
            ("Callback", "⏰ To be followed up"),
            ("Resume", "▶️ To be resumed (partial saved)"),
            # 🔎 hard to reach (bucket Review) is shown inside To keep calling,
            # counted in its tile: the same pile, called the same way.
            ("Keep calling", "📵 To keep calling"),
        ]
        COLS = {
            # History COUNTS, not ever-flags: for a callback the useful question is
            # how many times this has already happened, not merely whether it has.
            # Trimmed to what the enumerator needs to make the callback. The
            # display columns overdue / comments are built in the loop below
            # (followup_view): blanks in callback_due / callback_by are filled
            # in, and rsd_reason + last_comment are merged into one column.
            # No overdue column: an overdue row is simply red (style_overdue).
            "Callback":     ["pid", "callcode", "callback_due",
                             "callback_by", "shifts_to_try", "active_partialsave",
                             "total_attempts", "last_contact_date",
                             "last_submission_time", "comments"],
            # Trimmed to what an enumerator needs to pick up the phone: who,
            # what happened last, how hard it has been tried, which numbers are
            # left, and whether any of them is a dud. status / days_open /
            # last_contact_date are dropped - every pid here is open by
            # definition, and neither date changes what to dial next.
            # numbers_wrong is the survey's own count of this respondent's
            # numbers that turned out WRONG - per call on the form, so the
            # summary keeps the highest any call recorded. Not times_wrongnumber, which counts
            # ATTEMPTS that ended on a wrong-number code: a number can be known
            # bad without another attempt being spent on it, so that one reads 0
            # while a number really is wrong.
            # Which shifts are left and whether they ever picked up, then the
            # total calls, then the last call: its code, who made it, and the
            # comment. Rows follow call_order, which is not shown.
            # callcode / enumerator are shown as last_callcode / last_enumerator.
            "Keep calling": ["pid", "shifts_to_try",
                             "ever_picked_up", "total_attempts",
                             "numbers_wrong", "last_submission_time",
                             "callcode", "enumerator", "last_comment"],
            # last_section is the readable label, not last_section_n. tab_id comes
            # from tab_id or rs_tab_id, whichever the submission carried.
            # callback_when / callback_due belong here as much as on the Callback
            # queue: a 4_SC held partial is a partial WITH an appointment, and
            # without these the enumerator could see it was held but not when it
            # was promised. Blank for a 4_D / 4_NA / 4_OF hold, which carries no
            # scheduled time - see the caption under this queue.
            # Revised: no status (always ACTIVE), no callback_when / callback_due
            # (a hold or drop carries no appointment, so they were always blank),
            # rsd_reason + last_comment merged into comments.
            # Order set by the supervisor (14 Dec 2026), up to comments; the
            # rest after. No topup_total (topups lists each one).
            "Resume":       ["pid", "tab_id", "last_submission_time", "enumerator",
                             "total_attempts", "last_section", "shifts_to_try",
                             "callcode", "active_partialsave", "comments",
                             "last_question", "topup_received", "topups",
                             "days_open", "last_contact_date"],
            # Revised: no status (the callcode says it), no callback_when (callbacks
            # never come here, so always blank), no active_partialsave (held
            # partials go to Resume, so always No), comments merged. No
            # review_reason or numbers_tried_of_available either.
            # ever_picked_up and the times_* counts as in Resume; the last call
            # (who, and its code) at the end, before the comments.
            "Review":       ["pid", "shifts_to_try", "total_attempts", "ever_picked_up",
                             "times_dropped", "times_rescheduled", "times_noanswer",
                             "times_off", "days_open",
                             "last_contact_date", "last_submission_time",
                             "enumerator", "callcode", "comments"],
        }

        # 📤 The supervisor (editor unlocked) ticks the partial saves the
        # enumerators must send now: the supervisor decides which partials are
        # sent, not the enumerator. Saved as decision / send_form with the
        # note; each pid moves to 🔁 To be revised until the form comes in.
        def _send_form_editor(rows):
            rnd = st.session_state.setdefault("sendform_round", 0)
            show = rows.copy()
            show.insert(0, "send", False)
            with st.form(f"sendform_{rnd}", border=False):
                _sed = ch.data_editor(
                    show, hide_index=True, width="stretch", key=f"sendform_editor_{rnd}",
                    disabled=[c for c in show.columns if c != "send"],
                    column_config={"send": st.column_config.CheckboxColumn(
                        "📤 send", width="small",
                        help="Tick to tell the enumerator to send this saved form now. "
                             "It moves to 🔁 To be revised with your note.")})
                _s1, _s2 = st.columns([3, 1])
                _note = _s1.text_input("Note for the enumerator", value=review.SEND_FORM_NOTE,
                                       key=f"sendform_note_{rnd}")
                _sgo = _s2.form_submit_button("📤 Tell them to send", type="primary")
            st.caption("📤 Supervisor only: tick the partial saves to send now and click "
                       "**Tell them to send**. They move to 🔁 To be revised with the note, "
                       "and leave it once the form comes in.")
            if _sgo:
                _pick = _sed[_sed["send"]]
                if _pick.empty:
                    st.warning("Tick at least one partial save first.")
                    return
                _k = review.status_keys(subs)
                try:
                    review.append_decisions([
                        {"sup_time": review.now_text(), "sup_by": review.editor_name(),
                         "pid": p, "sup_type": "decision", "sup_action": "send_form",
                         "sup_comment": _note.strip() or review.SEND_FORM_NOTE,
                         "sup_ref_key": _k.get(p, "")} for p in _pick["pid"]])
                except Exception as e:
                    st.error(f"Not saved — {e}")
                else:
                    st.session_state["sendform_round"] = rnd + 1
                    st.session_state["revise_flash"] = (
                        f"📤 {len(_pick)} to send, now in To be revised: " + ", ".join(_pick["pid"]))
                    st.cache_data.clear()
                    st.rerun()

        # One queue section: heading, flags, table. A function so 🔎 To be
        # reviewed and 📵 To keep calling can be drawn at the bottom (below).
        def _render_queue(key, label):
            # Resume reads its non-exclusive overlay (held partials + 3_D);
            # every other queue reads the exclusive bucket. Callbacks are never
            # escalated, so the Callback bucket is already the whole list.
            if key == "Resume":
                rows = open_cases[open_cases["resume_queue"] == 1].copy()
                # Top-ups already paid (Long Survey partial or the Communications
                # form's partial-save log, rs_topup), so nobody pays twice.
                _tpq = topups_by_pid(subs)[["pid", "topup_received", "topup_total", "topups"]]
                rows = rows.drop(columns=[c for c in _tpq.columns if c != "pid" and c in rows.columns])                            .merge(_tpq, on="pid", how="left")
                rows["topup_received"] = rows["topup_received"].fillna("No")
                rows["topups"] = rows["topups"].fillna("")
                # last_question: "In which question has the participant
                # stopped?" from the latest Long Survey (the question's variable
                # name). Blank for a partial still held on the tablet.
                _lq = latest_answers(subs, ["last_question"])[["pid", "last_question"]]
                rows = rows.drop(columns=[c for c in ("last_question",) if c in rows.columns])                            .merge(_lq, on="pid", how="left")
                rows["last_question"] = rows["last_question"].fillna("")
            elif key == "Keep calling":
                # To keep calling + the hard to reach (bucket Review), one pile;
                # hard_to_reach only feeds the tile, it is not a column.
                # A partial save is resumed from ▶️ To be resumed, never re-dialled
                # from here: held partials (resume_queue) are left out.
                rows = open_cases[open_cases["action_bucket"].isin(["Keep calling", "Review"])
                                  & (open_cases["resume_queue"] != 1)].copy()
                _rr = rows.get("review_reason", pd.Series("", index=rows.index)).fillna("").astype(str)
                _is_rev = rows["action_bucket"].eq("Review")
                rows["hard_to_reach"] = [("🔎 " + (r or "check the code")) if v else ""
                                         for r, v in zip(_rr, _is_rev)]
            else:
                rows = open_cases[open_cases["action_bucket"] == key].copy()
            if key == "Callback":
                # Overdue first, then soonest due. Sorted on the PARSED time, not
                # the raw string: callback_due is free text like "2026-09-02 8:00",
                # so a lexical sort put 8:00 after 16:00 and floated the untimed
                # ones (a 2_D drop has no scheduled time) above real appointments.
                rows["_cb_dt"] = pd.to_datetime(rows["callback_due"], errors="coerce")
                rows = rows.sort_values(["callback_overdue", "_cb_dt"],
                                        ascending=[False, True],
                                        na_position="last").drop(columns="_cb_dt")
                rows = followup_view(rows)
            elif key == "Keep calling":
                # The next-attempt pile: fewest attempts first, and within the same
                # number of attempts, CALL-LIST ORDER (recruitment day, assigned
                # day, then `call_order`). Without a call_order yet, fewest shift windows tried
                # and the longest left come next, as before.
                rows = with_list_order(rows)
                rows["_last"] = pd.to_datetime(rows.get("last_submission_time"),
                                               errors="coerce")
                rows = rows.sort_values(
                    ["total_attempts", "_rec", "_day", "_ord", "shifts_covered_n", "_last"],
                    na_position="last").drop(columns=["_last", "_rec", "_day", "_ord"])
            else:
                rows = review_resume_view(rows.sort_values("_active_first", ascending=False))
            # The supervisor's note (Supervisor review: keep trying / sent back)
            # sits right after the pid, so the enumerator reads it before
            # dialling. Only shown when some pid in this queue has one.
            # assigned_list (which call list: day 4 or 5) always leads, in front
            # of the pid, in every queue.
            _cols = ([c for c in ["assigned_list"] if c in rows.columns]
                     + [c for c in COLS[key] if c in rows.columns and c != "assigned_list"])
            if (key not in ("Keep calling", "Resume") and "supervisor_note" in rows.columns
                    and rows["supervisor_note"].ne("").any()):
                _cols.insert(_cols.index("pid") + 1, "supervisor_note")
            # One call list at a time, as in To be assigned: All, or one list
            # with its count. Flags, table and On now follow the pick.
            st.markdown(f"#### {label} ({len(rows)})")
            _al = (rows["assigned_list"] if "assigned_list" in rows.columns
                   else pd.Series("", index=rows.index)).fillna("").astype(str).str.strip()
            _ql = sorted({v for v in _al if v}, key=_list_key)
            if len(_ql) > 1:
                _qc = _al.value_counts()
                _qpick = st.radio(f"Call list ({label})", ["All"] + _ql, horizontal=True,
                                  key=f"qlist_{key}", label_visibility="collapsed",
                                  format_func=lambda v: f"{v} ({len(_al) if v == 'All' else int(_qc.get(v, 0))})")
                if _qpick != "All":
                    rows = rows[_al.values == _qpick]
            # Which rows to paint red, read BEFORE trimming the columns: the
            # follow-up queue no longer shows its overdue flag, only the colour.
            _red = (rows["overdue"].eq("Yes") if key == "Callback" and "overdue" in rows.columns
                    else None)
            # Each queue: heading, a flag or two for what needs attention, the
            # table. Explanations live in guide.html (the 📖 Guide tab). Counted BEFORE the
            # columns are trimmed, since some flags read columns not shown.
            _flags = queue_flags(key, rows, _red)
            rows = rows[_cols]
            if key in ("Keep calling", "Review", "Resume"):
                rows = rows.rename(columns={"callcode": "last_callcode",
                                            "enumerator": "last_enumerator"})
            if len(rows):
                flag_tiles(_flags)
                if key == "Resume" and _ack_can:
                    _send_form_editor(yesno(rows))
                else:
                    ch.dataframe(style_overdue(yesno(rows), mask=_red),
                                 width="stretch", hide_index=True)
                if key in ("Callback", "Keep calling", "Review"):
                    _on_now_line(rows)
            else:
                st.caption("Nothing here right now.")

        # ---- 👥 On now: who is on shift right now, for handing cases over ----
        # From the check-in Sheet (schedule + start-of-day form). Shown under
        # To be followed up, To be reviewed and To keep calling, for the lists in that queue.
        _now_sl = pd.Timestamp.now(tz="UTC").tz_localize(None)        # = Sierra Leone
        _a_chk, _a_sch, _ = attendance.load_attendance()
        _a_sch = attendance.clean_schedule(_a_sch, name_map)
        _onnow = attendance.on_now(_a_sch, attendance.clean_checkins(_a_chk, name_map), _now_sl)
        _today_lists = sorted({v for v in _a_sch.loc[_a_sch["date"] == _now_sl.date(), "list"]
                               .astype(str) if v.strip()}, key=_list_key)
        _tint_now = {attendance.list_key(v): LIST_TINTS[i % len(LIST_TINTS)]
                     for i, v in enumerate(_today_lists)}

        def _on_now_line(queue_rows):
            """👥 On now, for the lists in this queue: who is on shift right now
            (✅ checked in, ⏳ not yet), one coloured group per list."""
            if _onnow.empty:
                st.caption("👥 On now: nobody is on shift right now (or no schedule for today).")
                return
            keys = (set(queue_rows["assigned_list"].astype(str).map(attendance.list_key))
                    if "assigned_list" in queue_rows.columns else set())
            on = _onnow[_onnow["list_key"].isin(keys)] if keys else _onnow
            if on.empty:
                st.caption("👥 On now: nobody on shift right now is on these lists.")
                return
            groups = []
            for lk, g in on.groupby("list_key", sort=False):
                names = " · ".join(("✅ " if c else "⏳ ") + n + (" (🔄 back-up)" if b else "")
                                   for n, c, b in zip(g["enumerator"], g["checked_in"], g["backup"]))
                groups.append(f'<span style="background:{_tint_now.get(lk, "rgba(128,128,128,.15)")};'
                              f'padding:3px 10px;border-radius:6px;margin:0 6px 6px 0;display:inline-block;'
                              f'font-size:0.85rem"><b>{g["list"].iloc[0]}</b>: {names}</span>')
            st.markdown(f'<div style="margin:2px 0 14px"><span style="font-size:0.85rem;opacity:.7;'
                        f'margin-right:6px">👥 On now ({_now_sl:%H:%M}):</span>' + "".join(groups)
                        + "</div>", unsafe_allow_html=True)

        # Open cases laid out down the page, one section per queue. Keep
        # calling (with the hard to reach) is left out here: it closes the tab,
        # after To be assigned and Assigned, not called yet.
        for key, label in BUCKETS:
            if key != "Keep calling":
                _render_queue(key, label)

        # non-exclusive overlay: WhatsApp outreach (these pids also appear above)
        if SHOW_WHATSAPP:
            wa = open_cases[open_cases["whatsapp"] == 1].copy()
            st.markdown(f"#### 📱 To be reached out on WhatsApp ({len(wa)})")
            if wa.empty:
                st.caption("Nothing here right now.")
            else:
                wa_cols = ["assigned_list", "pid", "enumerator", "status", "callcode", "action_bucket",
                           "total_attempts", "shifts_to_try", "numbers_tried_of_available",
                           "last_comment"]
                ch.dataframe(yesno(wa[[c for c in wa_cols if c in wa.columns]]),
                             width="stretch", hide_index=True)

    # Not yet assigned — recruited but never worked. Built from `summary`, so it
    # renders whether or not any calls exist. NOTE: the sample tab has no explicit
    # "assigned" column, so "no submission yet" is the proxy for unassigned.
    # case_state, not ever_attempted: a pid a supervisor closed with no call is
    # Archived, and must not reappear here as work to hand out.
    new_cases = summary[(summary["case_state"] == "Not assigned")
                        & (summary["eligible_to_call"] == 1)].copy()
    if base_pids is not None:
        new_cases = new_cases[new_cases["pid"].isin(base_pids)]
    # Assigned in the dashboard = handed out: it waits in the list below instead.
    new_cases = new_cases[~new_cases["pid"].isin(_handed)]
    st.markdown(f"#### 🆕 To be assigned ({len(new_cases)})")

    # One call list at a time: each list is handed out on its own, in its own
    # call_order. Starts on a list being called today.
    _alist = (new_cases.get("assigned_list", pd.Series("", index=new_cases.index))
              .fillna("").astype(str).str.strip())
    _asg_lists = sorted({v for v in _alist if v}, key=_list_key)
    if len(_asg_lists) > 1 or (_asg_lists and (_alist == "").any()):
        _counts = _alist.value_counts()
        _opts = _asg_lists + (["(no list)"] if (_alist == "").any() else [])
        _today_lists = [v for v in active_lists(summary, pd.Timestamp.now(tz="UTC").date())
                        if v in _asg_lists]
        _pick = st.radio("Assign from list", _opts,
                         index=_opts.index(_today_lists[0]) if _today_lists else 0,
                         horizontal=True, key="assign_list_pick",
                         format_func=lambda v: f"{v} ({int(_counts.get('' if v == '(no list)' else v, 0))})")
        new_cases = new_cases[_alist.values == ("" if _pick == "(no list)" else _pick)]
    _list_now = (_pick if len(_asg_lists) > 1 or (_asg_lists and (_alist == "").any())
                 else (_asg_lists[0] if _asg_lists else ""))
    _list_now = "" if _list_now == "(no list)" else _list_now

    # Who can be assigned this list: the enumerators the schedule (check-in
    # Sheet, schedule tab) puts on it today. Everyone when the schedule has
    # nobody on it.
    _assign_names = _enum_names
    if _list_now:
        _sch_raw = attendance.load_attendance()[1]
        _sch_all = attendance.clean_schedule(_sch_raw, name_map)
        _sch_today = _sch_all[_sch_all["date"] == pd.Timestamp.now(tz="UTC").date()]
        _lk_now = attendance.list_key(_list_now)
        # the list's own people first, then its back-ups
        _backs = [n for n, b in zip(_sch_today["enumerator"], _sch_today["backup"])
                  if _lk_now in {attendance.list_key(x) for x in attendance.backup_lists(b)}]
        _on_list = list(dict.fromkeys(
            list(_sch_today.loc[_sch_today["list_key"] == _lk_now, "enumerator"]) + _backs))
        if _on_list:
            _assign_names = _on_list
            st.caption(f"Assign to: the {len(_on_list)} "
                       f"enumerator{'s' if len(_on_list) != 1 else ''} scheduled on "
                       f"**{_list_now}** today ("
                       + ", ".join(n + (" 🔄 back-up" if n in _backs else "") for n in _on_list) + ").")
        else:
            st.caption(f"Nobody is scheduled on {_list_now} today, so every enumerator is listed.")

    # Headline: what was skipped in call-list order. Measured over the WHOLE
    # roster, so a sidebar filter cannot hide what was already tried.
    _front = skipped_in_order(summary, handed=_handed, off_list=_off_list)
    _n_skip = int(new_cases["pid"].isin(_front.index).sum())
    # ↩ Put back: assignments undone in Supervisor review. They go first, with
    # the reason in `note`; after them the list goes on in call_order.
    _pb = assign.put_back(decisions)
    _pb = _pb[_pb["pid"].isin(set(summary.loc[summary["case_state"] == "Not assigned", "pid"]))]
    _pb_note = dict(zip(_pb["pid"], _pb["note"]))
    _pb_other = sorted({str(v) for v in summary.loc[summary["pid"].isin(_pb["pid"])
                                                    & ~summary["pid"].isin(new_cases["pid"]),
                                                    "assigned_list"] if str(v).strip()}
                       ) if "assigned_list" in summary.columns else []
    flag_tiles([(_n_skip, "skipped: should already have been tried", RED)]
               + ([(len(_pb), "↩ put back: assign first", RED,
                    "on top of the list" + (f" · also in {', '.join(_pb_other)}" if _pb_other else ""))]
                  if len(_pb) else []))

    if new_cases.empty:
        st.caption("Nothing to assign.")
    else:
        # CALL-LIST ORDER: first attempts go strictly by `call_order`, so the top
        # row is always the next pid to hand out (blank orderings last).
        new_cases["days_waiting"] = days_waiting(new_cases, data_now(summary))
        new_cases["note"] = new_cases["pid"].map(_pb_note).fillna("")
        new_cases["_back"] = new_cases["note"].eq("")
        new_cases = (with_list_order(new_cases)
                     .sort_values(["_back", "_ord", "_day", "_rec"], na_position="last")
                     .drop(columns=["_rec", "_day", "_ord", "_back"]))
        new_cases["skipped"] = [f"⚠ list is at #{int(_front[p])}" if p in _front.index else ""
                                for p in new_cases["pid"]]
        _red_skip = new_cases["skipped"].ne("")
        newcols = [c for c in ["assigned_list", "pid", "note", "call_order", "skipped", "days_waiting",
                               "phone_sample_status", "own_phone", "phones_provided",
                               "rec_signup"]
                   if c in new_cases.columns]
        if not new_cases["note"].ne("").any():
            newcols.remove("note")
        _show = yesno(new_cases[newcols])
        _show["days_waiting"] = new_cases["days_waiting"].astype("Int64")
        # Tick, choose the enumerator, Assign: recorded in the decisions log.
        assign.assign_panel(_show, summary, _handed, _assign_names,
                            enumerators.supervisors(enum_roster))

    # ---- assigned in the dashboard, not called yet ---------------------------
    _wait = _asg_checks.get("waiting", pd.DataFrame())
    if len(_wait) and base_pids is not None:
        _wait = _wait[_wait["pid"].isin(base_pids)]
    st.markdown(f"#### 📨 Assigned, not called yet ({len(_wait)})")
    if _wait.empty:
        st.caption("Nothing waiting.")
    else:
        # Over an hour with nothing sent: the call may still be going on (the
        # form only arrives when it is sent). The supervisor checks with the
        # enumerator; the pids are named in the tile.
        _hour = _wait[_wait["minutes"] > ON_CALL_CHECK_MIN].sort_values("minutes", ascending=False)
        _who = [f"{p} ({(str(t).strip().split() or ['?'])[0]})"
                for p, t in zip(_hour["pid"], _hour["assigned_to"])]
        flag_tiles([(len(_hour), "over an hour: check they are still on the call", RED,
                     " · ".join(_who))])
        _w = _wait.merge(summary[[c for c in ["pid", "assigned_list", "call_order"]
                                  if c in summary.columns]], on="pid", how="left")
        _w["assigned_at"] = pd.to_datetime(_w["assigned_at"]).dt.strftime("%d %b %H:%M")
        _w["minutes_waiting"] = _w["minutes"].astype("Int64")
        _w = _w.sort_values("minutes_waiting", ascending=False)
        _wcols = [c for c in ["assigned_list", "pid", "call_order", "assigned_to",
                              "assigned_at", "minutes_waiting", "assigned_by", "reason"]
                  if c in _w.columns]
        ch.dataframe(style_rows(_w[_wcols], red=_w["minutes_waiting"] > ON_CALL_CHECK_MIN),
                     width="stretch", hide_index=True)

    # 📵 To keep calling, with the hard to reach: the last queue on the page.
    if not cases.empty:
        _render_queue("Keep calling", "📵 To keep calling")

    with st.expander(f"See raw submissions ({len(subs)} rows, one per call attempt)"):
        ch.dataframe(subs, width="stretch", hide_index=True)

# ============================================================================
# TAB — PARTIAL SAVES (which tablet is holding each half-finished interview)
# ----------------------------------------------------------------------------
# A partial save lives on the DEVICE it was taken on, so it can only be resumed
# from that tablet. This tab answers the operational question: how many are out
# there, which tablet is each sitting on, and who last touched it.
# ============================================================================
with tab_attend:
    # Planned (schedule tab) vs checked in (start-of-day form) vs the lists
    # actually called, for one day. Whole roster: the filters at the top do
    # not apply. See attendance.py.
    st.subheader("🗓️ Attendance and lists")
    _raw_chk, _raw_sch, _ameta = attendance.load_attendance()
    if not _ameta["ok"]:
        st.warning(f"Check-in Sheet: {_ameta['msg']}")
    elif _ameta["msg"]:
        st.caption(f"Check-in Sheet: {_ameta['msg']}")
    _sch = attendance.clean_schedule(_raw_sch, name_map)
    _chk = attendance.clean_checkins(_raw_chk, name_map)
    _today = pd.Timestamp.now(tz="UTC").date()        # Sierra Leone = GMT
    _days = sorted(set(_sch["date"]) | set(_chk["date"]) | {_today})
    _past = [d for d in _days if d <= _today]
    _day = st.selectbox("Day", _days, index=_days.index(_past[-1] if _past else _days[0]),
                        format_func=lambda d: f"{d:%a %d %b}" + (" (today)" if d == _today else ""),
                        key="att_day")
    _pid_list = (summary.drop_duplicates("pid").set_index("pid")["assigned_list"]
                 if "assigned_list" in summary.columns else pd.Series(dtype=str))
    _calls = attendance.calls_of_day(subs, _day, _pid_list)
    # A spelling missing from the enumerators tab ("Freda R psongo" for
    # "Freda Rose Psongo") is joined to the planned person it clearly is,
    # and flagged 🟣 so the spelling can be added to also_typed_as.
    _chk, _calls, _typed = attendance.align_names(_day, _sch, _chk, _calls)
    _rows = attendance.day_table(_day, _sch, _chk, _calls,
                                 known=set(name_map.values()) if name_map else None,
                                 typed=_typed, now=pd.Timestamp.now(tz="UTC").tz_localize(None))
    if _rows.empty:
        st.info("Nobody planned, checked in or calling on this day.")
    else:
        # One tile per planned shift: checked in / expected. Green = everyone,
        # orange = some, red = nobody, grey = the shift has not started yet.
        _plan = _rows[(_rows["planned_list"] != "") | (_rows["backup_list"] != "")]
        _now = pd.Timestamp.now(tz="UTC").tz_localize(None)

        def _start_min(shift):
            m = re.match(r"\s*(\d{1,2}):(\d{2})", str(shift))
            return int(m[1]) * 60 + int(m[2]) if m else 24 * 60
        _tiles = []
        for _sft in sorted(_plan["shift"].unique(), key=_start_min):
            _g = _plan[_plan["shift"] == _sft]
            _n, _k = len(_g), int((_g["checked_in"] == "✅").sum())
            _started = _day < _today or (_day == _today
                                         and _now.hour * 60 + _now.minute >= _start_min(_sft))
            _col = (GREY if not _started else GREEN if _k == _n else RED if _k == 0 else ORANGE)
            _hint = (f"starts {str(_sft).split('–')[0]}" if not _started
                     else "everyone in" if _k == _n else f"{_n - _k} not checked in")
            _tiles.append((f"{_k}/{_n}", f"Shift {_sft}", _col, _hint))
        flag_tiles(_tiles)

        # The day's assignment: one card per call list, saying where the list
        # stands (active, last day = close it today, ended) and who works it,
        # by shift, each person ✅ checked in or ⏳ not yet.
        st.markdown("#### 📋 Who is on each list")
        # One colour per call list, the same in both tables, so who is on
        # which list reads at a glance. Translucent: works in either theme.
        _LIST_TINTS = LIST_TINTS
        _day_lists = sorted({v for v in _rows["planned_list"].astype(str) if v.strip()}
                            | {b for v in _rows["backup_list"] for b in attendance.backup_lists(v)},
                            key=_list_key)
        _tint = {v: _LIST_TINTS[i % len(_LIST_TINTS)] for i, v in enumerate(_day_lists)}

        def _by_list(df, col):
            return df.style.apply(
                lambda r: [f"background-color: {_tint.get(str(r[col]), '')}"] * len(r), axis=1
            ).format(na_rep="", precision=0)
        _plan_rows = _rows[_rows["planned_list"].astype(str).str.strip() != ""]
        if not _day_lists:
            st.caption("Nobody is planned on this day.")
        else:
            _win = list_windows(summary).set_index("assigned_list")
            _win.index = _win.index.map(attendance.list_key)
            _ls = summary.drop_duplicates("pid").assign(
                _k=lambda x: x["assigned_list"].map(attendance.list_key))
            _open_st = _ls["current_status"].astype(str).str.upper().isin(["ACTIVE", "PENDING"])
            _n_open = _ls[_open_st].groupby("_k").size()
            _n_done = _ls[pd.to_numeric(_ls.get("is_complete", 0), errors="coerce")
                          .fillna(0) == 1].groupby("_k").size()
            _BADGE = {"active": ("🟢 ACTIVE", "#2f9e44"), "last day": ("🔴 LAST DAY: close today", "#e03131"),
                      "ended": ("⚫ ENDED", "#495057"), "not started": ("⚪ NOT STARTED", "#868e96")}
            _cards = []
            for _lst in _day_lists:
                _k = attendance.list_key(_lst)
                _g = _plan_rows[_plan_rows["planned_list"] == _lst]
                _in, _n = int((_g["checked_in"] == "✅").sum()), len(_g)
                _f, _l = (_win.at[_k, "first"], _win.at[_k, "last"]) if _k in _win.index else (pd.NaT, pd.NaT)
                _stt = list_status(_f, _l, _day)
                _bt, _bc = _BADGE.get(_stt, ("", "#868e96"))
                _span = (f"{_f:%d %b} – {_l:%d %b}" if pd.notna(_f) and pd.notna(_l) else "")
                _when = (f"day {(_day - _f).days + 1} of {(_l - _f).days + 1}"
                         if _stt in ("active", "last day") else _span)
                _people = ""
                for _sft in sorted(_g["shift"].unique(), key=_start_min):
                    _p = _g[_g["shift"] == _sft].sort_values(["checked_in", "enumerator"],
                                                             ascending=[False, True])
                    _names = "".join(f'<div>{"✅" if c == "✅" else "⏳"} {html.escape(str(e))}</div>'
                                     for e, c in zip(_p["enumerator"], _p["checked_in"]))
                    _people += (f'<div style="margin-top:6px"><div style="font-size:.75rem;opacity:.65">'
                                f'{html.escape(str(_sft))}</div>{_names}</div>')
                # Back-ups: on another list today, they step in here if needed.
                # Not part of the checked-in count of this list.
                _bk = _rows[[_lst in attendance.backup_lists(v) for v in _rows["backup_list"]]]
                if len(_bk):
                    _names = "".join(
                        f'<div>{"✅" if c == "✅" else "⏳"} {html.escape(str(e))} '
                        f'<span style="font-size:.75rem;opacity:.65">{html.escape(str(sh))}'
                        f'{" · on " + html.escape(str(p)) if p else ""}</span></div>'
                        for e, c, sh, p in zip(_bk["enumerator"], _bk["checked_in"],
                                               _bk["shift"], _bk["planned_list"]))
                    _people += ('<div style="margin-top:8px;padding-top:6px;border-top:1px dashed '
                                'rgba(128,128,128,.5)"><div style="font-size:.75rem;font-weight:700">'
                                f'🔄 Back-up</div>{_names}</div>')
                _cards.append(
                    f'<div style="flex:1 1 230px;max-width:340px;border-radius:10px;padding:10px 12px;'
                    f'background:{_tint.get(_lst, "")};border-left:6px solid {_bc}">'
                    f'<div style="font-size:1.15rem;font-weight:700">{html.escape(_lst)}</div>'
                    f'<div style="font-size:.8rem;font-weight:700;color:{_bc}">{_bt}</div>'
                    f'<div style="font-size:.75rem;opacity:.7">{_when}</div>'
                    f'<div style="font-size:.85rem;margin-top:4px"><b>{_in}/{_n}</b> checked in · '
                    f'{int(_n_open.get(_k, 0))} open · {int(_n_done.get(_k, 0))} complete</div>'
                    f'{_people}</div>')
            st.markdown('<div style="display:flex;flex-wrap:wrap;gap:12px;margin-bottom:10px">'
                        + "".join(_cards) + "</div>", unsafe_allow_html=True)
            st.caption("🟢 active · 🔴 last day: close the list today · ⚫ ended (still planned!) · "
                       "⚪ not started yet. ✅ checked in · ⏳ not checked in yet. "
                       "🔄 back-up: works another list, steps in here if needed "
                       "(not in the checked-in count).")
        st.markdown("#### 👥 Everyone today")
        _show = _rows if _rows["backup_list"].ne("").any() else _rows.drop(columns="backup_list")
        ch.dataframe(_by_list(_show, "planned_list"), hide_index=True, width="stretch",
                     column_config={"late_min": st.column_config.NumberColumn(format="%d"),
                                    "flag": st.column_config.Column(
                                        help="🔴 no check-in · ⏳ shift not started yet · "
                                             "🔵 not on the schedule · 🟡 late · "
                                             "🟣 matched by a close spelling (add it to also_typed_as) · "
                                             "⚪ name not in the enumerators tab")})


# ============================================================================
# TAB — 🧭 LISTS BY ENUMERATOR (how far do we deviate from the plan?)
# For one day, every enumerator x call list: the pids they were assigned in
# the dashboard that day or called that day, against the list the schedule
# put them on. Whole roster; the filter at the top does not apply.
# ============================================================================
with tab_lists:
    st.subheader("🧭 Lists by enumerator")
    st.caption("For each enumerator, the call lists of the pids they worked on the day: "
               "assigned to them in the dashboard that day, or called by them that day "
               "(a pid counts once). The planned list comes from the schedule. Whole "
               "roster: the filter at the top does not apply.")
    _l_chk, _l_sch, _l_meta = attendance.load_attendance()
    if not _l_meta["ok"]:
        st.warning(f"Check-in Sheet: {_l_meta['msg']} Planned lists cannot be shown.")
    _l_sch = attendance.clean_schedule(_l_sch, name_map)
    _l_chk = attendance.clean_checkins(_l_chk, name_map)
    _l_today = pd.Timestamp.now(tz="UTC").date()
    _l_asg_days = set(pd.to_datetime(_asg["assigned_at"], errors="coerce").dt.date.dropna()) \
        if len(_asg) else set()
    _l_call_days = set(pd.to_datetime(subs.get("endtime", pd.Series(dtype=str)), errors="coerce",
                                      utc=True, format="ISO8601").dt.date.dropna())
    _l_days = sorted({d for d in set(_l_sch["date"]) | _l_asg_days | _l_call_days | {_l_today}
                      if d <= _l_today})
    _l_day = st.selectbox("Day", _l_days, index=len(_l_days) - 1,
                          format_func=lambda d: f"{d:%a %d %b}" + (" (today)" if d == _l_today else ""),
                          key="lists_day")
    _l_pid_list = (summary.drop_duplicates("pid").set_index("pid")["assigned_list"]
                   if "assigned_list" in summary.columns else pd.Series(dtype=str))
    _l_calls = attendance.calls_of_day(subs, _l_day, _l_pid_list)
    _, _l_calls, _ = attendance.align_names(_l_day, _l_sch, _l_chk, _l_calls)
    _LW = attendance.lists_worked(_l_day, _l_sch, _l_calls, _asg, _l_pid_list, name_map)
    if _LW.empty:
        st.info("Nobody was assigned a pid or made a call on this day.")
    else:
        _LW["list"] = _LW["list"].replace("", "no list")
        _pl = _LW[_LW["on_plan"].notna()]
        _on = int(_pl.loc[_pl["on_plan"] == True, "pids"].sum())     # noqa: E712
        _offp = int(_pl.loc[_pl["on_plan"] == False, "pids"].sum())  # noqa: E712
        _unsch = _LW[_LW["on_plan"].isna()]
        _share = round(100 * _offp / (_on + _offp)) if (_on + _offp) else 0
        flag_tiles([
            (_on, "pids on the planned list", GREEN),
            (_offp, "pids on another list", ORANGE if _offp else GREY),
            (f"{_share}%", "off plan", RED if _share >= 25 else ORANGE if _share else GREEN,
             "of the pids worked by scheduled people"),
            (int(_pl.loc[_pl["on_plan"] == False, "enumerator"].nunique()),   # noqa: E712
             "people off plan", ORANGE, "worked at least one pid on another list"),
            (int(_unsch["enumerator"].nunique()), "not on the schedule", BLUE,
             f"{int(_unsch['pids'].sum())} pids"),
        ])

        # One row per enumerator, one column per list. A cell: pids worked on
        # that list, "+ n📋" = assigned that day but not called by them yet.
        _lists = sorted(set(_LW["list"]) - {"no list"}, key=_list_key) \
            + (["no list"] if "no list" in set(_LW["list"]) else [])
        _cell = {(r.enumerator, r.list): (f"{r.called}" if not r.assigned_only else
                                          f"{r.called} + {r.assigned_only}📋" if r.called else
                                          f"{r.assigned_only}📋")
                 for r in _LW.itertuples()}
        _people = _LW.groupby("enumerator").agg(
            planned_list=("planned_list", "first"), backup_list=("backup_list", "first"),
            pids=("pids", "sum")).reset_index()
        _offn = _LW[_LW["on_plan"] == False].groupby("enumerator")["pids"].sum()  # noqa: E712
        _people["off_plan"] = _people["enumerator"].map(_offn).fillna(0).astype(int)
        _people["off_plan_%"] = [
            f"{round(100 * o / n)}%" if p and n else "" for p, o, n in
            zip(_people["planned_list"], _people["off_plan"], _people["pids"])]
        for _c in _lists:
            _people[_c] = [_cell.get((n, _c), "") for n in _people["enumerator"]]
        # most off plan first, then the unscheduled, then everyone on plan
        _people["_o"] = [(0 if o else 2) if p else 1 for p, o in
                         zip(_people["planned_list"], _people["off_plan"])]
        _people = _people.sort_values(["_o", "off_plan", "enumerator"], ascending=[True, False, True]) \
            .drop(columns=["_o"]).reset_index(drop=True)
        _people["off_plan"] = [str(o) if p else "" for p, o in
                               zip(_people["planned_list"], _people["off_plan"])]
        _people["planned_list"] = _people["planned_list"].replace("", "— not scheduled")
        _people = _people[["enumerator", "planned_list"]
                          + (["backup_list"] if _people["backup_list"].ne("").any() else [])
                          + ["pids", "off_plan", "off_plan_%"] + _lists]

        # green = the planned list, orange = another list, blue = not scheduled
        def _dev_style(row):
            out = []
            for c in row.index:
                if c in _lists and row[c]:
                    if row["planned_list"].startswith("—"):
                        out.append("background-color: rgba(28,126,214,.15)")
                    elif attendance.list_key(c) in {
                            attendance.list_key(x) for x in
                            [row["planned_list"]] + attendance.backup_lists(row.get("backup_list", ""))}:
                        out.append("background-color: rgba(46,160,67,.22)")
                    else:
                        out.append("background-color: rgba(240,140,0,.28)")
                else:
                    out.append("")
            return out
        st.markdown(" ".join(
            f'<span style="background:{c};padding:2px 10px;border-radius:6px;margin-right:6px;'
            f'font-size:0.85rem">{t}</span>' for t, c in [
                ("planned or back-up list", "rgba(46,160,67,.22)"), ("another list", "rgba(240,140,0,.28)"),
                ("not on the schedule", "rgba(28,126,214,.15)")]), unsafe_allow_html=True)
        ch.dataframe(_people.style.apply(_dev_style, axis=1), hide_index=True, width="stretch",
                     column_config={c: st.column_config.Column(
                         help=f"pids on {c} worked that day. '+ n📋' = assigned that day, "
                              "not called by them yet.") for c in _lists})
        st.caption("A pid on another list can be fine: a callback, a case sent back from "
                   "Supervisor review, or a pid you assigned on purpose.")
        with st.expander("Per enumerator and list (long table)"):
            ch.dataframe(_LW.assign(on_plan=_LW["on_plan"].map(
                {True: "✅ planned", False: "🟠 other"}).fillna("🔵 not scheduled")),
                hide_index=True, width="stretch")


# ============================================================================
# TAB — ⏱️ PACE TODAY (is the day moving?) — calculations in pace.py
# Self-contained: to remove it, delete this block, its entry in st.tabs above
# and `import pace`.
# ============================================================================
if SHOW_PACE:
    with tab_pace:
        _pn = pd.Timestamp.now(tz="UTC").tz_localize(None)          # Sierra Leone = UTC
        st.subheader(f"⏱️ Pace today — {_pn:%a %d %b}, {_pn:%H:%M}")
        st.caption("Is the day moving? How fast each list is being started, who is working, "
                   "and how quickly assigned cases get their first call. Whole roster; the "
                   "filter at the top does not apply.")
        _pcalls = pace.calls_of(subs, review._is_sup)
        _p_chk, _p_sch, _ = attendance.load_attendance()
        _p_sch = attendance.clean_schedule(_p_sch, name_map)
        _p_chk = attendance.clean_checkins(_p_chk, name_map)
        _p_today = _p_sch[_p_sch["date"] == _pn.date()]
        # same close-spelling matching as Attendance ('Issa Adams' -> 'Issa Adams Kamara')
        _p_chk, _pcalls, _ = attendance.align_names(_pn.date(), _p_sch, _p_chk, _pcalls)

        # ---- 1. Lists worked today ------------------------------------------------
        _plists = sorted(set(active_lists(summary, _pn.date()))
                         | {v for v in _p_today["list"].astype(str) if v.strip()}, key=_list_key)
        _plists = [v for v in _plists
                   if v in set(summary.get("assigned_list", pd.Series(dtype=str)).astype(str))]
        # the day ends for a list when its last scheduled shift ends
        _pend = {}
        for _r in _p_today.itertuples():
            _e = str(_r.shift).split("–")[-1].strip()
            if _e and (_r.list not in _pend or pace._mins(_e) > pace._mins(_pend[_r.list])):
                _pend[_r.list] = _e
        st.markdown("#### 📋 Lists today")
        _L = pace.lists_today(summary, _pcalls, _plists, _pn, _pend)
        if _L.empty:
            st.caption("No call list is being worked today.")
        for _l in _L.itertuples():
            if _l.left == 0:
                _proj = ("✔", "all started", GREEN, "nothing left to start")
            elif _l.projected is None:
                _proj = ("—", "not started yet", GREY, f"day ends {_l.day_end}")
            else:
                _late = not _l.on_track
                _proj = (f"{_l.projected:%H:%M}" if _l.projected.date() == _pn.date() else "tomorrow",
                         "all started by (at this rate)", RED if _late else GREEN,
                         f"day ends {_l.day_end}" + (" · too slow" if _late else ""))
            category_row(f"📋 {_l.list}", _l.pids,
                         (f"{_l.rate_per_hour:.1f} new cases / hour" if pd.notna(_l.rate_per_hour)
                          and _l.rate_per_hour else "no new case started today"), [
                             (_l.started_today, "started today", BLUE, "first call today"),
                             (_l.last_hour, "started in the last hour", BLUE),
                             (_l.left, "left to start", ORANGE if _l.left else GREY, "never called"),
                             (_l.completed_today, "completed today", GREEN),
                             _proj])

        # ---- 2. Enumerators today -------------------------------------------------
        st.markdown("#### 👥 Enumerators today")
        _P = pace.people_today(_pcalls, _p_sch, _p_chk, _pn)
        if _P.empty:
            st.caption("Nobody is scheduled or calling today.")
        else:
            flag_tiles([
                (int(_P["on_shift"].eq("on now").sum()), "on shift now", BLUE),
                (int(_P["flag"].str.startswith("🔴").sum()), f"idle {pace.IDLE_MIN}+ min on shift", RED),
                (int(_P["flag"].str.startswith("🟠").sum()), "on shift, no call yet", ORANGE),
                (int(_P["calls"].sum()), "calls today", BLUE),
                (int(_P["new_cases"].sum()), "new cases started", BLUE)])
            _ptint = {v: LIST_TINTS[i % len(LIST_TINTS)] for i, v in
                      enumerate(sorted({x for x in _P["list"].astype(str) if x.strip()}, key=_list_key))}
            _Pd = _P.copy()        # blanks, not "None", for what does not apply
            _Pd["idle_min"] = _Pd["idle_min"].map(lambda v: "" if pd.isna(v) else str(int(v)))
            _Pd["calls_per_hour"] = _Pd["calls_per_hour"].map(lambda v: "" if pd.isna(v) else f"{v:.1f}")
            ch.dataframe(
                _Pd.style.apply(lambda r: [f"background-color: {_ptint.get(str(r['list']), '')}"] * len(r),
                                axis=1),
                hide_index=True, width="stretch",
                column_config={"flag": st.column_config.Column(
                                   help=f"🔴 on shift and nothing submitted for {pace.IDLE_MIN}+ min · "
                                        f"🟠 on shift {pace.NOT_STARTED_MIN}+ min without a call")})

        # ---- 3. Calls by hour -----------------------------------------------------
        st.markdown("#### 🕐 Calls by hour")
        _H = pace.calls_by_hour(_pcalls, _pn)
        if _H.empty:
            st.caption("No calls yet today.")
        else:
            import altair as alt
            _bars = (alt.Chart(_H)
                     .mark_bar(color=BLUE, cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
                     .encode(x=alt.X("hour:N", sort=None, title="hour (Sierra Leone time)",
                                     axis=alt.Axis(labelAngle=0)),
                             y=alt.Y("calls:Q", title="calls", axis=alt.Axis(tickMinStep=1)),
                             tooltip=[alt.Tooltip("hour:N"), alt.Tooltip("calls:Q"),
                                      alt.Tooltip("new_cases:Q", title="new cases")])
                     .properties(height=220))
            st.altair_chart(_bars, use_container_width=True)
            st.caption(f"{int(_H['calls'].sum())} calls today, {int(_H['new_cases'].sum())} of them "
                       "first calls on a new case. A dip shows a break or a gap between shifts.")

        # ---- 4. Handover ----------------------------------------------------------
        st.markdown("#### 🔄 Handover")
        _lag = pace.assign_lag(assign.assignments(decisions), _pcalls, _pn)
        flag_tiles([
            (f"{_lag['median_min']} min" if _lag["median_min"] is not None else "—",
             "assigned → first call (median)",
             (RED if _lag["median_min"] > assign.LATE_MINUTES else GREEN)
             if _lag["median_min"] is not None else GREY, "assignments made today"),
            (_lag["called"], "assigned today and called", GREEN),
            (_lag["waiting"], "assigned today, not called yet", ORANGE)])

# ============================================================================
with tab_partial:
    st.subheader("💾 Partial saves")

    NO_TAB = "⚠️ no tablet id recorded"
    ps = summary_view[summary_view.get("active_partialsave", 0) == 1].copy()
    if "tab_id" in ps.columns:
        ps["tab_id"] = ps["tab_id"].astype(str).str.strip().replace("", NO_TAB)
    else:
        ps["tab_id"] = NO_TAB

    if ps.empty:
        st.info("No partial saves held now.")
    else:
        n_pids = len(ps)
        n_tabs = int(ps["tab_id"].nunique())
        n_lost = int((ps["tab_id"] == NO_TAB).sum())
        # Top-ups already paid on each pid (partial, resume log or complete),
        # so nobody pays twice or forgets the one still owed.
        _tp = topups_by_pid(subs)
        ps = ps.drop(columns=[c for c in _tp.columns if c != "pid" and c in ps.columns]) \
               .merge(_tp, on="pid", how="left")
        ps["topup_received"] = ps["topup_received"].fillna("No")
        ps["topups"] = ps["topups"].fillna("")
        ps["partial_end_survey"] = ps["partial_end_survey"].fillna("")
        n_paid = int((ps["topup_received"] == "Yes").sum())
        flag_tiles([(n_pids, "held now", BLUE), (n_tabs, "tablets holding them", BLUE),
                    (n_lost, "no tablet id", RED),
                    (n_paid, "already received a top-up", BLUE),
                    (n_pids - n_paid, "no top-up yet", GREY)])

        # A tablet id that is really a callcode or the pid itself. `rs_tab_id` is a
        # free-text box sitting between two coded questions on the 4_* log, and it
        # is regularly filled with the wrong thing. Untraceable in practice, so say
        # so rather than presenting "0_OC" as if it were a device. Nothing is
        # rewritten - the value shown is what the enumerator typed.
        _looks_like_cc = ps["tab_id"].str.match(r"^[0-4]_[A-Za-z]{1,4}$|^1$")
        _is_the_pid = (ps["tab_id"].str.upper().str.strip()
                       == ps["pid"].astype(str).str.upper().str.strip())
        _bad = ps[_looks_like_cc | _is_the_pid]
        if len(_bad):
            st.warning(
                f"⚠️ **{len(_bad)} with a tablet id that is not a tablet:** "
                + "  ·  ".join(f"`{p}` → *{t}* ({e})" for p, t, e in
                               zip(_bad["pid"], _bad["tab_id"], _bad["enumerator"])))

        # ---- by tablet -------------------------------------------------------
        st.markdown("#### 📱 By tablet")
        by_tab = (ps.groupby("tab_id")
                    .agg(pids=("pid", "nunique"),
                         enumerators=("enumerator", lambda s: ", ".join(
                             sorted({x for x in s.astype(str).str.strip() if x}))),
                         last_submission=("last_submission_time", "max"))
                    .reset_index()
                    .sort_values("pids", ascending=False)
                    .rename(columns={"tab_id": "tablet"}))
        by_tab["which pids"] = by_tab["tablet"].map(
            ps.groupby("tab_id")["pid"].apply(lambda s: ", ".join(sorted(s))))
        ch.dataframe(by_tab, width="stretch", hide_index=True)

        # ---- one row per partial save ---------------------------------------
        st.markdown("#### 📄 Every partial save")
        pcols = [c for c in ["assigned_list", "pid", "tab_id", "enumerator", "last_submission_time",
                             "topup_received", "topup_total", "topups", "partial_end_survey",
                             "current_status", "current_callcode",
                             "callback_when", "callback_due", "action_bucket",
                             "last_section", "total_attempts", "days_open",
                             "route_recruited", "last_comment"]
                 if c in ps.columns]
        ch.dataframe(label_answers(ps[pcols]).sort_values(["tab_id", "last_submission_time"],
                                           ascending=[True, False]),
                     width="stretch", hide_index=True)


# ============================================================================
# TAB 3 — ARCHIVED (closed / inactive cases whose callcode starts with 0_)
# ============================================================================
with tab_archive:
    arch = cases[cases["status"].astype(str).str.upper() == "INACTIVE"].copy()
    # (ineligible_type1 already comes from cases/rollup — don't re-merge it)
    # last_comment = final_comment, replaced by the supervisor's comment_sp when
    # a supervisor closed the case — so no separate comment_sp column is needed.
    # route lives on the sample tab; drop the blank one from cases before merging.
    if route_col and route_col in arch.columns:
        arch = arch.drop(columns=[route_col])
    scols = ["pid", "total_attempts", "last_comment", "is_supervisor", "refuse_why",
             "numbers_wrong", "numbers_tried_of_available", "is_incorrect",
             "is_othercontact", "was_partialsaved"]
    if route_col and route_col in summary.columns:
        scols.insert(1, route_col)
    arch = arch.merge(summary[scols], on="pid", how="left")
    # Supervisor review: validated = confirmed / corrected in the review tab, or
    # closed by a supervisor in the first place (Data Team Correction form or a
    # dashboard decision). Everything else closed is still waiting for review.
    _sup = pd.to_numeric(arch["is_supervisor"], errors="coerce").fillna(0) == 1
    arch["validated"] = ["✔" if (p in _validated or s) else "pending"
                         for p, s in zip(arch["pid"], _sup)]
    st.subheader(f"🗄️ Inactive pids ({len(arch)})")
    if len(arch):
        flag_tiles([(int((arch["validated"] == "pending").sum()),
                     "waiting for supervisor validation", ORANGE)])
    if arch.empty:
        st.info("No inactive pids yet.")
    else:
        base = ["pid", "validated", "enumerator", "callcode", "attrition_reason", "ineligible_type1",
                "is_incorrect", "is_othercontact", "refuse_why", "numbers_wrong",
                "numbers_tried_of_available", "is_supervisor", "was_partialsaved",
                "total_attempts", "last_contact_date", "last_comment"]
        if route_col:
            base.insert(2, route_col)
        acols = [c for c in base if c in arch.columns]
        # One section per way of closing, most common outcome first. A pid
        # that completed counts as completed even if rung again afterwards
        # (is_complete), whatever its last callcode says.
        _cc = arch["callcode"].astype(str).str.strip()
        _done = pd.to_numeric(arch.get("is_complete", 0), errors="coerce").fillna(0) == 1
        _kind = _cc.where(~_done, "1")
        INACTIVE_TYPES = [("1", "✅ Completed"), ("0_R", "Refusal (0_R)"),
                          ("0_UN", "Ineligible (0_UN)"),
                          ("0_IN", "Incorrect respondent (0_IN)"),
                          ("0_WN", "Wrong number (0_WN)"), ("0_OC", "Other contact (0_OC)"),
                          ("0_NA", "No answer — supervisor (0_NA)"),
                          ("0_OF", "Phone off — supervisor (0_OF)"),
                          ("0_D", "Keeps dropping — supervisor (0_D)"),
                          ("0_SC", "Keeps rescheduling — supervisor (0_SC)")]
        _known = {c for c, _ in INACTIVE_TYPES}
        _answers = latest_answers(subs, QC_FIELDS + END_FIELDS + ["topup_mobile_lab", "stop_reason", "c01"])
        _groups = INACTIVE_TYPES + [("_other", "Other closure")]
        # 🧩 Partially completed takes, instead of their usual section:
        #   - partial-saved interviews the Data Team closed (a supervisor
        #     closure, not a complete), and
        #   - completes whose form ended as a partial (partial_end_survey = 1),
        #     which leave ✅ Completed.
        _psaved = pd.to_numeric(arch.get("was_partialsaved", 0), errors="coerce").fillna(0) == 1
        _pend = set(_answers.loc[_answers["partial_end_survey"].astype(str).str.strip() == "1", "pid"])
        _partial_closed = arch[(_psaved & _sup & ~_done) | (_done & arch["pid"].isin(_pend))]
        for _code, _label in _groups:
            _mask = (~_kind.isin(_known)) if _code == "_other" else _kind.eq(_code)
            _mask = _mask & ~arch["pid"].isin(_partial_closed["pid"])
            _g = arch[_mask]
            if _g.empty:
                continue
            st.markdown(f"#### {_label} ({len(_g)})")
            if _code == "0_R":
                # Refusal: why they refused, the consent answer (c01) and the
                # effort it took before they said no
                _ref_cols = ["pid", "assigned_list", "enumerator", "last_submission_time",
                             "notification_form", "refuse_why", "c01", "total_attempts",
                             "numbers_wrong", "times_rescheduled", "times_dropped",
                             "times_noanswer", "times_off", "last_comment"]
                _r = (_g[["pid"]]
                      .merge(summary.drop_duplicates("pid"), on="pid", how="left", suffixes=("", "_s"))
                      .merge(_answers[["pid", "c01"]], on="pid", how="left"))
                # The refusal itself: the latest 0_R submission. On the
                # notification (Communications) form the reason is
                # rs_refuse_why; on the Long Survey it is refuse_why.
                _rs = subs[subs["callcode"].astype(str).str.strip().eq("0_R")].copy()
                _rs["_t"] = _to_dt(_rs["endtime"]) if "endtime" in _rs.columns else pd.NaT
                _rs = _rs.sort_values("_t").drop_duplicates("pid", keep="last").set_index("pid")
                _notif = (_rs["survey_type"].astype(str).str.strip().eq("Communications form")
                          if "survey_type" in _rs.columns else pd.Series(False, index=_rs.index))
                _why_ls = _rs.get("refuse_why", pd.Series("", index=_rs.index)).fillna("").astype(str)
                _why_rs = _rs.get("rs_refuse_why", pd.Series("", index=_rs.index)).fillna("").astype(str)
                _why = _why_rs.where(_notif & _why_rs.str.strip().ne(""), _why_ls)
                _r["notification_form"] = _r["pid"].map(_notif).map({True: "Yes", False: "No"}).fillna("")
                _r["refuse_why"] = _r["pid"].map(_why).where(_r["pid"].isin(_rs.index),
                                                             _r.get("refuse_why", ""))
                ch.dataframe(yesno(_r[[c for c in _ref_cols if c in _r.columns]]),
                             width="stretch", hide_index=True)
                continue
            if _code != "1":
                ch.dataframe(yesno(_g[acols]), width="stretch", hide_index=True)
                continue
            # ✅ Completed: the interview and its quality, one row per pid
            _done_cols = ["pid", "assigned_list", "enumerator", "last_submission_time",
                          "duration_min", "was_partialsaved", "total_attempts", "numbers_wrong",
                          "times_rescheduled", "times_dropped", "times_noanswer", "times_off",
                          "topup_amount", "topup_mobile_lab", "last_comment"] + QC_FIELDS + END_FIELDS
            _c = (_g[["pid"]]
                  .merge(summary.drop_duplicates("pid"), on="pid", how="left", suffixes=("", "_s"))
                  .merge(_answers, on="pid", how="left")
                  .merge(completion_duration(subs), on="pid", how="left"))
            _c = label_answers(_c)
            ch.dataframe(yesno(_c[[c for c in _done_cols if c in _c.columns]]),
                         width="stretch", hide_index=True)

            # 🧩 Partially completed: every pid ever partial-saved, whatever its
            # status now, with how far the interview got.
            _ps = summary_view[summary_view["pid"].isin(_partial_closed["pid"])]
            st.markdown(f"#### 🧩 Partially completed ({len(_ps)})")
            st.caption("Partial-saved interviews the Data Team closed, and completes whose form "
                       "ended as a partial (partial_end_survey = 1). last_section = how far the "
                       "interview got.")
            if len(_ps):
                _ps_cols = ["pid", "assigned_list", "enumerator", "last_submission_time",
                            "current_status", "current_callcode", "last_section_n", "last_section",
                            "stop_reason", "topup_amount", "topup_mobile_lab"] + QC_FIELDS + END_FIELDS
                _p = _ps.drop(columns=[c for c in ("stop_reason",) if c in _ps.columns])                         .merge(_answers, on="pid", how="left")
                ch.dataframe(yesno(label_answers(_p[[c for c in _ps_cols if c in _p.columns]])
                                   .sort_values("last_submission_time", ascending=False)),
                             width="stretch", hide_index=True)

# ============================================================================
# TAB 7 — SUPERVISOR REVIEW (validate closures, decide hard cases) — review_tab.py
# Whole eligible roster, NOT the sidebar-filtered view: see review_tab.py.
# ============================================================================
with tab_review:
    review_tab.render(summary, subs, open_with_buckets(cases_roster, summary),
                      decisions, decisions_meta)

# ============================================================================
# TAB 8 — GUIDE (how to read every tab, queue, flag and code) — guide.html
# Shown in its own frame so its styles cannot leak into the dashboard. The
# frame scrolls on its own, and the contents links jump within it.
# ============================================================================
with tab_guide:
    _guide = pathlib.Path(__file__).with_name("guide.html")
    if _guide.exists():
        components.html(_guide.read_text(encoding="utf-8"), height=1100, scrolling=True)
    else:
        st.info("The guide file (guide.html) is missing next to app.py.")

# ============================================================================
# FOOTER — what this page is built from
# ----------------------------------------------------------------------------
# Sits below the tabs, so it shows whichever tab is open. Everything needed to
# answer "is the dashboard looking at the right data, and is it running the
# right code?" without opening a terminal.
# ============================================================================
st.divider()
with st.expander("🔧 What this page is built from — sources, filters, checks",
                 expanded=False):
    _a, _s = meta["attempts"], meta["sample"]

    st.markdown("**Reading**")
    ch.dataframe(pd.DataFrame([
        {"what": "Call attempts", "origin": _a["origin"], "tab": _a["tab"],
         "gid": _a["gid"], "rows": _a["rows"], "read at": _a["read"]},
        {"what": "Roster (data entry)", "origin": _s["origin"], "tab": _s["tab"],
         "gid": _s["gid"], "rows": _s["rows"], "read at": _s["read"]},
        {"what": "Supervisor decisions",
         "origin": "Google Sheet (service account)" if decisions_meta.get("ok") else "⚠️ not read",
         "tab": review.TAB, "gid": "", "rows": decisions_meta.get("rows", 0),
         "read at": decisions_meta.get("msg", "") or "ok"},
        {"what": "Enumerator names",
         "origin": "Google Sheet" if enum_meta.get("rows") else "⚠️ not read — names shown as typed",
         "tab": enumerators.TAB, "gid": "", "rows": enum_meta.get("rows", 0),
         "read at": enum_meta.get("msg", "") or "ok"},
    ]), width="stretch", hide_index=True)
    st.caption(f"**Rollup logic {meta['code_stamp']}** — when the calculation code this "
               f"process is running was last edited. Sheet data auto-refreshes every "
               f"{REFRESH_SECONDS // 60} min (**🔄 Refresh now** re-reads immediately), "
               "but picking up changed *code* needs a full restart of this window.")

    st.markdown("**Roster filter** — who this dashboard reports on")
    # Split by the sheet's own phone_sample_status rather than lumping the two
    # excluded groups together: "refused" and "ineligible" are different things
    # and the combined line hid which was which.
    _status = summary_full["phone_sample_status"].astype(str).str.strip()         if "phone_sample_status" in summary_full.columns else pd.Series(dtype=str)
    _n_ref = int((_status == "Eligible - refused").sum())
    _n_inel = int((_status == "Not eligible").sum())
    _n_other = n_full - len(summary) - _n_ref - _n_inel
    _rows = [
        {"phone_sample_status": "Eligible - signed up", "pids": len(summary),
         "in the dashboard?": "✅ yes — this is the roster"},
        {"phone_sample_status": "Eligible - refused", "pids": _n_ref,
         "in the dashboard?": "❌ no — refused at recruitment"},
        {"phone_sample_status": "Not eligible", "pids": _n_inel,
         "in the dashboard?": "❌ no — INELIGIBLE, failed a screening determinant"},
    ]
    if _n_other:
        _rows.append({"phone_sample_status": "(unrecognised status)", "pids": _n_other,
                      "in the dashboard?": "❌ no — ⚠️ check the data entry tab"})
    _rows.append({"phone_sample_status": "TOTAL recruited", "pids": n_full,
                  "in the dashboard?": ""})
    ch.dataframe(pd.DataFrame(_rows), width="stretch", hide_index=True)
    # Per call list: how many pids are in the dashboard, and the status of the
    # ones that are not. A list missing from the 🔎 filter shows here why
    # (e.g. its rows say "Eligible signed-up" with a typo, or are blank).
    if "assigned_list" in summary_full.columns:
        _lst = summary_full["assigned_list"].fillna("").astype(str).str.strip().replace("", "(blank)")
        _in = summary_full["pid"].isin(set(summary["pid"]))
        _by = pd.DataFrame({"assigned_list": _lst, "in": _in,
                            "status": _status.reindex(summary_full.index).fillna("")
                            .replace("", "(blank)")})
        _tab = (_by.groupby("assigned_list")
                .apply(lambda g: pd.Series({
                    "pids on the tab": len(g),
                    "in the dashboard": int(g["in"].sum()),
                    "not counted (their phone_sample_status)": ", ".join(
                        f"{k} ×{v}" for k, v in g.loc[~g["in"], "status"].value_counts().items())}),
                       include_groups=False)
                .reset_index())
        _tab = _tab.iloc[sorted(range(len(_tab)), key=lambda i: _list_key(_tab.at[i, "assigned_list"]),
                                reverse=True)]
        st.markdown("**By call list** — a list missing from the 🔎 filter has no pid counted here")
        ch.dataframe(_tab, width="stretch", hide_index=True)
    st.caption("Every figure on this page is denominated on the **Eligible - signed up** "
               "pool. Refusals and ineligibles cannot be called, so they are excluded — "
               "they are counted here so the three add back up to everyone recruited.")

    if _n_inel:
        st.markdown(f"**Why those {_n_inel} are ineligible** — determinants on the data "
                    "entry tab. They **overlap**, so they do not sum to the total.")
        _why = recruit_exclusions(
            summary_full[_status == "Not eligible"], stage=1).sum()
        _why = _why[_why > 0].sort_values(ascending=False)
        ch.dataframe(pd.DataFrame({"determinant": _why.index, "pids": _why.values}),
                     width="stretch", hide_index=True)

    st.markdown("**Rows excluded from every count**")
    _strays = int(pd.to_numeric(summary.get("calls_after_complete", 0),
                                errors="coerce").fillna(0).sum())
    ch.dataframe(pd.DataFrame([
        {"excluded": "Test submissions (enum_name = Testing)", "rows": _a["dropped_test"]},
        {"excluded": "Calls logged after the pid had completed", "rows": _strays},
        {"excluded": "Attempts on pids with no roster row", "rows": n_offroster_cases},
    ]), width="stretch", hide_index=True)

    st.markdown("**Checks**")
    _rc = int(pd.to_numeric(summary.get("recontacted_after_complete", 0),
                            errors="coerce").fillna(0).sum())
    _ac_n = int(pd.to_numeric(summary.get("recontacted_after_close", 0),
                              errors="coerce").fillna(0).sum())
    _unknown = (enumerators.unknown_names(subs, name_map) if name_map else {})
    _checks = [
        {"check": "Signed-up rows that also carry an ineligibility flag",
         "count": n_conflict, "verdict": "OK" if not n_conflict else "⚠️ check data entry"},
        {"check": "Completed, then called again anyway",
         "count": _rc, "verdict": "OK" if not _rc else "⚠️ see Calls summary"},
        {"check": "Closed by a supervisor, then logged against anyway",
         "count": _ac_n, "verdict": "OK" if not _ac_n else "⚠️ see Calls summary"},
        {"check": "Pids with attempts but no roster row",
         "count": n_offroster_cases, "verdict": "OK" if not n_offroster_cases else "older sample"},
        {"check": "Names in submissions not on the enumerators tab",
         "count": len(_unknown),
         "verdict": ("OK" if not _unknown else "; ".join(f"{k} ({v})" for k, v in
                                                    list(_unknown.items())[:8])
                     + (" …" if len(_unknown) > 8 else ""))},
    ]
    ch.dataframe(pd.DataFrame(_checks), width="stretch", hide_index=True)

    st.caption(f"In view now: **{len(summary_view)} pids**, **{len(cases)} cases**, "
               f"**{len(subs)} attempt rows** (after any sidebar filters). "
               "Run `CHECK.bat` for the full validation suite.")
