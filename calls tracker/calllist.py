# calllist.py — call-list order: which list a pid is on, and its place in it.
# -----------------------------------------------------------------------------
# Two columns on the data_entry tab define the call lists: `assigned_list`
# (4 or 5, written "4" or "03Nov-D4") and `call_order` (position in that list,
# restarting for each assigned day). Used by the queues in app.py and by the
# assignment checks in assign.py.
# -----------------------------------------------------------------------------
import pandas as pd

from data_io import parse_dates


def assigned_list_number(s):
    """The call-list day (4 or 5) from `assigned_list`, whichever way the sheet
    writes it: a plain "4" / "5", "Day 4", or a batch-stamped "03Nov-D4". The
    number AFTER the D is the day; taking the first number instead read
    "03Nov-D4" as day 3 and merged that batch's two lists. Blank when there is
    no recognisable day. Used for SORTING only: the tables show assigned_list
    exactly as the sheet writes it."""
    s = pd.Series(s).fillna("").astype(str).str.strip()
    after_d = s.str.extract(r"(?i)(?:d|day)\s*(\d+)\s*$")[0]
    # "04Dec-04" / "04Dec- 4": the number after the dash, when there is no D
    after_dash = s.str.extract(r"^\d{1,2}[A-Za-z]{3}\s*-\s*0*(\d+)\s*$")[0]
    plain = s.str.extract(r"^(\d+)$")[0]
    return after_d.fillna(after_dash).fillna(plain).fillna("").astype(str)


def list_date(s, today=None):
    """The recruitment date written in the list name ("04Dec-D4" -> 4 Dec), as a
    Timestamp; NaT when the name has none. The year is the one that puts the
    date closest before `today` (a "28Dec" list read in January is last year's)."""
    s = pd.Series(s).fillna("").astype(str).str.strip()
    t = pd.Timestamp(today or pd.Timestamp.now(tz="UTC").date())
    dm = s.str.extract(r"^(\d{1,2}[A-Za-z]{3})")[0]
    d = pd.to_datetime(dm + str(t.year), format="%d%b%Y", errors="coerce")
    late = d > t + pd.Timedelta(days=31)
    return d.where(~late, d - pd.DateOffset(years=1))


def with_list_order(df):
    """df plus the keys that put pids in CALL-LIST ORDER, from two columns on
    the data_entry tab: `assigned_list` (4 or 5, which call list the pid is on)
    and `call_order` (its position in that list; the numbering restarts for each
    assigned day). Adds _rec (recruitment date), _day and _ord, so sorting on
    (_rec, _day, _ord) gives each recruitment day's day-4 list, then its day-5
    list, each in order. Guarantees both columns exist to show, blank until the
    sheet has them."""
    out = df.copy()
    for c in ("assigned_list", "call_order"):
        if c not in out.columns:
            out[c] = ""
    out["_day"] = pd.to_numeric(assigned_list_number(out["assigned_list"]), errors="coerce")
    out["_ord"] = pd.to_numeric(out["call_order"], errors="coerce")
    if "date_recruited" in out.columns:
        rec = parse_dates(out["date_recruited"])
        rec.index = out.index
    else:
        rec = pd.Series(pd.NaT, index=out.index, dtype="datetime64[ns]")
    # A blank or unreadable date_recruited: the date in the list name instead
    # ("04Dec-D4" was recruited on 4 Dec), so the list still has call days.
    name_d = list_date(out["assigned_list"])
    name_d.index = out.index
    out["_rec"] = pd.to_datetime(rec, errors="coerce").fillna(name_d)
    return out


def first_call_date(df):
    """The day each pid's list is first called: recruitment date + the list's
    day number (a "12Nov-D4" pid recruited on 12 Nov is first called on 16 Nov).
    NaT when either is missing."""
    o = with_list_order(df)
    return (o["_rec"].dt.normalize() + pd.to_timedelta(o["_day"], unit="D")).dt.date


def lists_due(never_called, today, lookback=3):
    """Never-called pids left on each list due by `today`, one row per list:
    assigned_list, due (first-call date), left. Lists due today first, then
    lists due in the previous `lookback` days that still have pids left
    (overdue). Older lists are left out: they are not today's work."""
    cols = ["assigned_list", "due", "left"]
    if never_called is None or never_called.empty:
        return pd.DataFrame(columns=cols)
    # Compare as Timestamps: the dates come back as plain objects, or as
    # datetime64 when none of them is known, and datetime64 cannot be
    # compared with a date (TypeError: Invalid comparison).
    due = pd.to_datetime(pd.Series(first_call_date(never_called).values, index=never_called.index),
                         errors="coerce")
    t = pd.Timestamp(today).normalize()
    keep = due.notna() & (due <= t) & (due >= t - pd.Timedelta(days=lookback))
    if not keep.any():
        return pd.DataFrame(columns=cols)
    d = never_called[keep].assign(due=due[keep].dt.date)
    out = (d.groupby(["assigned_list", "due"]).size().rename("left").reset_index())
    return out.sort_values(["due", "assigned_list"], ascending=[False, True]).reset_index(drop=True)[cols]


def _sheet_day(s):
    """'16Nov2026' (the data_entry format), '16/11/2026' or ISO -> date."""
    s = pd.Series(s).fillna("").astype(str).str.strip()
    d = pd.to_datetime(s, format="%d%b%Y", errors="coerce")
    rest = d.isna() & s.ne("")
    if rest.any():
        d = d.where(~rest, parse_dates(s[rest]).reindex(s.index))
    return d.dt.date


def list_windows(roster, days=3):
    """One row per call list: assigned_list, first and last call day (dates).
    Uses the roster's own first_call_date / last_call_day when it has them;
    otherwise recruitment date + the list's day number, for `days` days."""
    cols = ["assigned_list", "first", "last"]
    if roster is None or roster.empty or "assigned_list" not in roster.columns:
        return pd.DataFrame(columns=cols)
    r = roster[roster["assigned_list"].fillna("").astype(str).str.strip().ne("")]
    if r.empty:
        return pd.DataFrame(columns=cols)
    first, last = _window(r, days)
    w = pd.DataFrame({"assigned_list": r["assigned_list"].astype(str).str.strip().values,
                      "first": first.values, "last": last.values})
    return (w.groupby("assigned_list", as_index=False).agg(first=("first", "min"), last=("last", "max"))
            .assign(first=lambda x: x["first"].dt.date, last=lambda x: x["last"].dt.date)[cols])


def list_status(first, last, today):
    """Where a call list stands on `today`: "not started", "active", "last day"
    (close it today) or "ended"."""
    if pd.isna(first) or pd.isna(last):
        return ""
    if today < first:
        return "not started"
    if today > last:
        return "ended"
    return "last day" if today == last else "active"


def active_lists(roster, today, days=3):
    """The call lists being worked on `today`: first call day <= today <= last
    call day. Uses the roster's own first_call_date / last_call_day when it has
    them; otherwise recruitment date + the list's day number, for `days` days."""
    if roster is None or roster.empty or "assigned_list" not in roster.columns:
        return []
    r = roster[roster["assigned_list"].fillna("").astype(str).str.strip().ne("")]
    if r.empty:
        return []
    first, last = _window(r, days)
    t = pd.Timestamp(today)
    on = ((first <= t) & (t <= last)).fillna(False).values
    return sorted(set(r.loc[on, "assigned_list"].astype(str).str.strip()))


def _window(r, days):
    """Per roster row: (first, last) call day as Timestamps (see list_windows)."""
    first = (_sheet_day(r["first_call_date"]) if "first_call_date" in r.columns
             else pd.Series(pd.NaT, index=r.index))
    first = pd.Series(first.values, index=r.index)
    first = first.where(first.notna(), pd.Series(first_call_date(r).values, index=r.index))
    last = (pd.Series(_sheet_day(r["last_call_day"]).values, index=r.index)
            if "last_call_day" in r.columns else pd.Series(pd.NaT, index=r.index))
    fallback = pd.Series([f + pd.Timedelta(days=days - 1) if pd.notna(f) else pd.NaT for f in first],
                         index=r.index)
    last = last.where(last.notna(), fallback)
    return pd.to_datetime(first, errors="coerce"), pd.to_datetime(last, errors="coerce")
