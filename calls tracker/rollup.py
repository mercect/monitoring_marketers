# rollup.py — turn the raw phone-survey submission export into a case table.
# -----------------------------------------------------------------------------
# The survey (Kobo) emits ONE ROW PER CALL ATTEMPT / SUBMISSION. Monitoring needs
# ONE ROW PER CASE (pid). This module does that rollup, implementing the division
# of labor described in context/monitoring_flags.md:
#   - survey emits per-submission facts (callcode, status, flags…);
#   - here we add everything that needs cross-submission history or a live "now"
#     (attempts, resume_rounds, days_open, callback_overdue, action_bucket).
#
# It is intentionally plain pandas so it can run inside the dashboard with no
# external pipeline. Column names follow the survey field names exactly.
# -----------------------------------------------------------------------------
import re

import pandas as pd


def sheet_csv(url: str) -> str:
    """Turn a normal Google-Sheets URL (the one from your browser address bar,
    e.g. .../spreadsheets/d/<id>/edit#gid=<gid>) into a CSV endpoint pandas can
    read. Requires the sheet be shared 'Anyone with the link – Viewer'. Links
    that are already CSV/published/export are returned unchanged; anything that
    isn't a Sheets URL is passed straight through (e.g. a local file path)."""
    url = (url or "").strip()
    if not url or any(t in url for t in ("format=csv", "output=csv", "tqx=out:csv", "/pub?")):
        return url
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", url)
    if not m:
        return url
    gid = re.search(r"[#&?]gid=([0-9]+)", url)
    return (f"https://docs.google.com/spreadsheets/d/{m.group(1)}"
            f"/export?format=csv&gid={gid.group(1) if gid else '0'}")

# Status vocabulary, derived from the callcode prefix (authoritative):
#   1 / 0_* -> INACTIVE (incl. supervisor closures), 2_* -> PENDING,
#   3_* / 4_* -> ACTIVE.
OPEN_STATUSES = {"ACTIVE", "PENDING", "NOTIFICATION"}


def status_for(callcode, emitted=""):
    """Status family from the callcode prefix. Overrides the survey's emitted
    status so 4_* reads ACTIVE (not NOTIFICATION) and 0_* supervisor closures read
    INACTIVE. Falls back to the emitted status when the callcode is blank/odd."""
    cc = str(callcode).strip()
    if cc == "1" or cc.startswith("0_"):
        return "INACTIVE"
    if cc.startswith("2_"):
        return "PENDING"
    if cc.startswith(("3_", "4_")):
        return "ACTIVE"
    return str(emitted).strip().upper()

# callcode groupings used for bucketing / issues.
# Keep-calling = keep dialing (no-answer/off) OR still has numbers to try (wrong
# number / incorrect respondent).
CC_KEEP_CALLING = {"2_NA", "2_OF", "2_WN", "2_IN"}
CC_CALLBACK = {"2_SC", "3_SC", "4_SC", "2_OC", "2_D"}  # scheduled callback OR dropped-call follow-up
CC_RESUME = {"3_D", "4_D", "4_NA", "4_OF"}             # a held drop/partial to resume
CC_EXHAUSTED = {"0_WN", "0_IN"}                        # all numbers tried -> closed (issues only)


# =============================================================================
# ACTIVE PARTIAL SAVE
# -----------------------------------------------------------------------------
# A partial save is a half-finished interview sitting on the tablet it was taken
# on. It only EXISTS while it is still being held, so the question is about the
# pid's CURRENT state, not its history.
#
# The survey logs one through the notification path (survey_id = -3), which is
# the only producer of 4_* callcodes - 4_D held partial, 4_SC upcoming
# reschedule, 4_NA / 4_OF a fresh attempt on a case already held. Every one of
# them asks rs_tab_id ("the ID in which this case is stored as a partial save"),
# so a 4_* IS a held partial, whichever suffix it carries. Hence:
#
#       the LATEST submission's callcode starts with 4_, and the held Long
#       Survey form has not been submitted  ->  still partial-saved
#
# The second half matters because calls made AFTER the form was sent are still
# logged 4_* (seen in December 2026). See partial_sent_time().
#
# Anything logged since - a completion (1), a 2_*/3_* call outcome, a supervisor
# closure - means it was resumed or closed, so it is NOT a partial save any more.
#
# NB: this deliberately replaces the old ever-flag test on `was_partialsaved`,
# which never expired: a pid partial-saved once stayed flagged forever, including
# after it completed. On the 2026-09 sheet that flagged 6 pids, 3 of them already
# finished, while missing 9 partials that were genuinely still out there.
# `was_partialsaved` survives on the summary as HISTORY ("was this ever partial-
# saved?"), but nothing asking "is there a partial save to chase?" may read it.
# =============================================================================
def is_supervisor_row(df: pd.DataFrame) -> pd.Series:
    """Rows written by a SUPERVISOR rather than by a call: the SurveyCTO Data
    Team Correction form, and the dashboard's Supervisor review (review.py).

    Reads either flag: is_supervisor_closure is what the export carries,
    sup_correction is what the form calls it, and rows exist with one but not
    the other."""
    return (_truthy(_s(df, "is_supervisor_closure"))
            | _truthy(_s(df, "sup_correction")))


def is_supervisor_closure_row(df: pd.DataFrame) -> pd.Series:
    """Rows where a SUPERVISOR closed the case: a supervisor row carrying a 0_
    callcode. ONE definition, used by rollup() and summarize() so they cannot
    disagree about which cases are shut.

    A supervisor closure is TERMINAL, the same way a completion is. Its whole
    purpose is "stop calling this person" - the closures on this sheet say
    things like "asked to stop calling" - so an ordinary call logged afterwards
    is a coordination failure, not a reopening, and must not put the respondent
    back in a work queue. Enumerators cannot reopen a closed case by submitting
    against it; a SUPERVISOR still can.

    The LAST supervisor row decides (see supervisor_cut_at): when it is a
    closure the pid is cut there; when it is a supervisor REOPEN (a dashboard
    "send back", which carries an open 2_/3_ callcode) there is no cut, and the
    enumerators' later calls count again. Every SurveyCTO supervisor row on the
    sheet carries a 0_ code, so for them this is the same rule as before."""
    cc = _s(df, "callcode").astype(str).str.strip()
    return is_supervisor_row(df) & cc.str.startswith("0_")


def completion_overridden(df: pd.DataFrame) -> pd.Series:
    """Rows of pids whose COMPLETION a supervisor has corrected away.

    Completion normally beats everything (it is absorbing). The one exception
    is the dashboard's Supervisor review correcting a wrong complete to a 0_
    code: that writes a supervisor closure flagged `sup_override = 1`, and for
    that pid the callcode-1 rows stop counting as a completion, so the closure
    decides the status. Only review.py writes the flag; no SurveyCTO row has it."""
    ov = _truthy(_s(df, "sup_override"))
    if "pid" not in df.columns or not ov.any():
        return pd.Series(False, index=df.index)
    return df["pid"].isin(set(df.loc[ov, "pid"]))


def callback_when_for(callback_due, now) -> str:
    """How soon a callback falls due, relative to the reference "now". ONE
    definition, used by rollup() and summarize() so the case tables and the
    tracking sheet cannot disagree about what is overdue.

    Returns "" when there is no scheduled time at all, which is the NORMAL state
    for most holds: the survey only computes callback_due for an *Updated
    reschedule* log (rs_type=2), so a 4_D / 4_NA / 4_OF hold carries none. An
    empty string here means "no appointment", never "not yet worked out"."""
    if pd.isna(callback_due) or pd.isna(now):
        return ""
    if callback_due < now:
        return "overdue"
    if callback_due <= now + pd.Timedelta(hours=1):
        return "within 1h"
    if callback_due.date() == now.date():
        return "today"
    if callback_due.date() == (now + pd.Timedelta(days=1)).date():
        return "tomorrow"
    return "later"


def is_active_partialsave(callcode, rows=None) -> bool:
    """True when a partial save is STILL held on a device: the latest callcode
    is a 4_* and, with the pid's `rows`, its held form has not been submitted."""
    if not str(callcode).strip().startswith("4_"):
        return False
    return rows is None or pd.isna(partial_sent_time(rows))


def partial_sent_time(g):
    """SubmissionDate of the Long Survey form that was on hold, NaT while it is
    still on the tablet. `g` = every row of one pid.

    The held form is the one that was open (starttime to endtime) when the hold
    was logged, so a short no-answer form sent in between does not count. Only
    the LAST hold (rs_type 1) is looked at: a form held again is not sent yet.
    With no hold log, any 4_* row does."""
    kind = _s(g, "survey_type").astype(str).str.strip()
    main = g[kind.eq("Long Survey")]
    logs = g[kind.eq("Communications form")
             & _s(g, "callcode").astype(str).str.strip().str.startswith("4_")]
    if main.empty or logs.empty:
        return pd.NaT
    t = _to_dt(_s(logs, "endtime"))
    holds = t[pd.to_numeric(_s(logs, "rs_type"), errors="coerce").eq(1)].dropna()
    t = [holds.max()] if len(holds) else list(t.dropna())
    start, end = _to_dt(_s(main, "starttime")), _to_dt(_s(main, "endtime"))
    was_open = pd.Series(False, index=main.index)
    for x in t:
        was_open |= (start <= x) & (x <= end)
    return _to_dt(_s(main, "SubmissionDate"))[was_open].max()


# rs_section value -> the readable label the enumerator picked (XLSForm choice
# list `section_partialsave`). A 4_* submission records how far the interview got
# in rs_section and leaves last_section blank, so the Partial saves tab has to
# translate it. There is no 5.
PARTIALSAVE_SECTIONS = {
    "1": "Section A. Identity confirmation",
    "2": "Section B. Recall",
    "3": "Section C. Consent",
    "4": "Section D. Demographics",
    "6": "Section P. Purchases",
    "7": "Section S. Symptoms and drugs purchased/taken",
    "8": "Section E. Travel and marketer exposure",
    "9": "Section EO. Economic outcomes",
    "10": "Section: Pharmacy",
    "11": "Section M. Marketers",
}


# =============================================================================
# TEST / DUMMY SUBMISSIONS
# -----------------------------------------------------------------------------
# Rows the field team logged while trying the form out. They are NOT observations
# and must never reach a count, a rate, a queue or an export. Dropped at every
# entry point (data_io.load_submissions, generate_daily_csv, validate_setup,
# test_rollup) so no consumer can accidentally include them.
# Matched on enum_name, case- and whitespace-insensitive. To retire another test
# account, add its lower-cased name here — that is the only change needed.
# =============================================================================
TEST_ENUMERATORS = {"testing"}


def drop_test_attempts(submissions: pd.DataFrame):
    """(clean submissions, n_dropped). Removes rows whose enum_name is a known
    test account. A sheet with no enum_name column passes through untouched."""
    if "enum_name" not in submissions.columns or submissions.empty:
        return submissions, 0
    is_test = (submissions["enum_name"].astype(str).str.strip().str.lower()
               .isin(TEST_ENUMERATORS))
    return submissions.loc[~is_test].copy(), int(is_test.sum())


def _norm_cols(df):
    """Kobo CSV exports prefix fields with their group path (e.g.
    'callcodes_group/status'). Keep only the final segment so lookups are simple."""
    df = df.copy()
    df.columns = [str(c).split("/")[-1].split(".")[-1].strip() for c in df.columns]
    # de-duplicate collisions (keep first)
    df = df.loc[:, ~pd.Index(df.columns).duplicated()]
    return df


def _s(df, name, default=""):
    return df[name] if name in df.columns else pd.Series([default] * len(df), index=df.index)


def _truthy(series):
    return series.astype(str).str.strip().str.lower().isin(["1", "1.0", "true", "yes", "y"])


def _to_dt(series):
    # Normalize to tz-naive. Survey times are UTC ('...Z'); other fields
    # (e.g. callback_due) are naive. Sierra Leone is UTC+0 year-round, so
    # wall-clock == local time and utc=True doesn't shift the hour.
    dt = pd.to_datetime(series, errors="coerce", utc=True)
    return dt.dt.tz_localize(None)


# =============================================================================
# RECRUITMENT ELIGIBILITY  (roster-level, from the SAMPLE tab)
# -----------------------------------------------------------------------------
# Eligibility determinants now arrive as INDEPENDENT variables on the sample
# tab, one per reason, so they are counted separately as well as OR-ed together.
# Two stages, same formula, different exclusion sets:
#   stage=1 - recruitment-time determinants only. This is the pool that CAN be
#             called, so it must never key off a call outcome.
#   stage=2 - stage 1 PLUS the call outcomes that show the person was never
#             reachable / not the right one. This is the reported base: those
#             respondents are screened out, so it is the smaller of the two.
# =============================================================================

# label shown in the breakdown -> the sample-tab column(s) that can carry it, in
# priority order. The FIRST one present on the sheet wins, so each determinant is
# counted exactly once whether the tab uses the 2026-08 data-entry names
# (`ineligible_*`) or the earlier roster names (`is_*`). A determinant whose
# columns are all absent contributes nothing, so one can be added to the sheet
# later and is picked up here automatically.
ELIG_FLAG_LABELS = {
    "underage": ("ineligible_underage", "is_underage"),
    "outside Western Area": ("ineligible_outside_western_area", "is_owa"),
    "deaf or mute": ("ineligible_deaf_mute", "is_disabled"),
    "language issue": ("ineligible_language_barrier", "is_language"),
    "seated in row X": ("ineligible_row_x",),
    "not a passenger card": ("ineligible_nonpassenger_card",),
}
# Sign-up status and phone-count columns, same first-one-wins rule.
SIGNUP_STATUS_COLS = ("phone_sample_status", "rec_signup")
PHONE_COUNT_COLS = ("number_of_phone_numbers", "phones_provided")

# Sample-tab columns the DASHBOARD must not show or hand out. `pitch` is the
# recruitment arm and the rest are baseline covariates — none of them belong in
# a monitoring view the field team reads. Dropped by data_io.load_all() AFTER
# the rollup, so eligibility and every derived column are still computed from
# the full sheet; only the published frame is trimmed. The on-disk audit export
# (generate_daily_csv.py) is deliberately NOT trimmed — it is the verification
# trail and stays local.
HIDE_FROM_DASHBOARD = (
    "pitch", "signup_scan", "age", "education",
    "pre_symptom_pain", "pre_symptom_fever", "pre_symptom_malaria",
    "pre_symptom_cold", "pre_symptom_cough", "pre_symptom_none",
)


def hide_columns(df):
    """Drop HIDE_FROM_DASHBOARD from a frame about to be published on screen."""
    return df.drop(columns=[c for c in HIDE_FROM_DASHBOARD if c in df.columns])
# Call outcomes that close a pid as never-reachable / not the right person.
# ITEMISED, not lumped: each is its own screen-out reason in the breakdown, so a
# PI can see how many were lost to a wrong number as against a phone that was
# simply never answered. They used to share a single row called "not reachable /
# wrong person (calls)", which hid that split.
CALL_OUTCOME_EXCLUSIONS = {
    "0_WN": "wrong number (0_WN)",
    "0_IN": "incorrect respondent (0_IN)",
    "0_NA": "no answer (0_NA)",
    "0_OF": "phone off (0_OF)",
}
# The same codes as a bare set. Kept under the old name because it is imported by
# indicators.py and reads well in the formula box.
STAGE2_CALLCODES = set(CALL_OUTCOME_EXCLUSIONS)

# phone_sample_status (2026-08 sheet), punctuation-stripped -> sign-up class.
# 'Not eligible' folds the eligibility screen INTO the status, which rec_signup
# kept separate: it says the person was screened out, not whether they would have
# signed up. Classed as a sign-up here and then removed by recruit_exclusions() —
# exactly how the old sheet recorded them (an ineligible respondent still carried
# rec_signup='Sign Up'). That keeps them out of the refusal denominator, which is
# what the recruitment rate needs.
STATUS_SIGNUP_CLASS = {
    "eligiblesignedup": "signup",
    "eligiblerefused": "refusal",
    "noteligible": "signup",
}


def _first_col(df, names):
    """The first of `names` present on the frame, or None."""
    return next((c for c in names if c in df.columns), None)


def _signup_class(df):
    """Sign-up status normalised to signup / refusal / missing (missing = "").

    Reads `phone_sample_status` (2026-08 data-entry sheet), falling back to
    `rec_signup` (earlier roster). Punctuation and case are stripped so
    'Sign Up', 'sign-up' and 'SignUp' all read the same. A status value that is
    neither recognised nor blank reads as missing, so it lands outside every
    base rather than silently inflating one."""
    col = _first_col(df, SIGNUP_STATUS_COLS) or "rec_signup"
    s = (_s(df, col).astype(str).str.strip().str.lower()
         .str.replace(r"[^a-z]", "", regex=True))
    if col == "rec_signup":
        return s
    return s.map(STATUS_SIGNUP_CLASS).fillna("")


def _no_own_number(df, provided):
    """Series: none of the numbers on file is the respondent's own.

    The 2026-08 sheet carries this as a flag; the older roster carried
    `own_phone`, a COUNT of how many of the provided numbers are the
    respondent's own (verified: it never exceeds the provided count)."""
    if "ineligible_no_owned_phone" in df.columns:
        return _truthy(_s(df, "ineligible_no_owned_phone"))
    return pd.to_numeric(_s(df, "own_phone"), errors="coerce") == 0


# ineligible_type1 / ineligible_type2 are COMPUTED by summarize() from these very
# exclusions, so they must never be read back in as determinants - that would be
# circular. They are also absent from the data entry tab, which is the real source.
DERIVED_INELIGIBLE = ("ineligible_type1", "ineligible_type2")


def ineligible_columns(df: pd.DataFrame) -> list:
    """Every recruitment determinant on the frame: the data entry tab's
    ineligible_* columns, minus the two derived ones."""
    return sorted(c for c in df.columns
                  if c.startswith("ineligible_") and c not in DERIVED_INELIGIBLE)


# Readable names for the determinants we know about. A column that is not listed
# still works - it is discovered and labelled from its own name - so a new
# determinant on the data entry tab needs no code change, just a nicer label here
# if you want one.
INELIGIBLE_LABELS = {
    "ineligible_underage": "underage",
    "ineligible_outside_western_area": "outside Western Area",
    "ineligible_no_owned_phone": "no phone of their own",
    "ineligible_row_x": "seated in row X",
    "ineligible_language_barrier": "language barrier",
    "ineligible_deaf_mute": "deaf or mute",
    "ineligible_nonpassenger_card": "not a passenger card",
}


def _elig_label(col: str) -> str:
    """Readable name for a determinant column, falling back to the column name."""
    return INELIGIBLE_LABELS.get(col, col[len("ineligible_"):].replace("_", " ").strip() or col)


def recruit_exclusions(df: pd.DataFrame, stage: int = 1) -> pd.DataFrame:
    """One boolean column per exclusion reason, so the app can count each reason
    on its own AND take .any(axis=1) for the overall mask.

    Blanks are NOT read as 0 - a missing flag leaves the respondent eligible,
    which matters because refusals carry no phone/demographic data at all."""
    x = pd.DataFrame(index=df.index)
    found = ineligible_columns(df)
    if found:
        # EVERY ineligible_* column the data entry tab carries, discovered rather
        # than listed - a determinant added to the sheet is applied here with no
        # code change. Labelled from the column name so a new one is readable.
        for col in found:
            x[_elig_label(col)] = _truthy(_s(df, col))
    else:
        # Older roster: no ineligible_* columns, so fall back to the is_* names
        # and the phone counts they were paired with.
        prov = pd.to_numeric(
            _s(df, _first_col(df, PHONE_COUNT_COLS) or PHONE_COUNT_COLS[-1]), errors="coerce")
        x["no phone number"] = prov == 0
        x["no number is their own"] = _no_own_number(df, prov) & (prov != 0)
        for label, cols in ELIG_FLAG_LABELS.items():
            col = _first_col(df, cols)
            if col:
                x[label] = _truthy(_s(df, col))
    if stage >= 2:
        # One column per call outcome rather than one lumped column, so the
        # breakdown names the actual reason. Each still screens the respondent
        # out, so the base shrinks exactly as before - only the reporting splits.
        cc = _s(df, "current_callcode").astype(str).str.strip().str.upper()
        for code, label in CALL_OUTCOME_EXCLUSIONS.items():
            x[label] = cc == code
    return x.fillna(False).astype(bool)


def recruit_eligible(df: pd.DataFrame, stage: int = 1) -> pd.Series:
    """Signed up at recruitment AND not excluded at the given stage."""
    return (_signup_class(df) == "signup") & ~recruit_exclusions(df, stage).any(axis=1)


# The call-tracking monitor's ROSTER — its starting point for every figure it
# reports. These are the respondents who signed up AND cleared the eligibility
# screen, i.e. the only people the callers may ring.
SIGNED_UP_STATUS = "eligiblesignedup"      # phone_sample_status, punctuation-stripped


def eligible_roster(df: pd.DataFrame) -> pd.Series:
    """Boolean mask: `phone_sample_status = "Eligible - signed up"`.

    That column is the data-entry team's own verdict, so it is taken as
    authoritative rather than re-derived. On the older roster (no
    `phone_sample_status`) the equivalent pool is rec_signup='Sign Up' minus the
    determinants — recruit_eligible(stage=1) — so both sheet vintages resolve to
    the same idea. Verified on the 2026-08 sheet: the two agree on all 378 rows.

    Deliberately NOT stage 2: that keys off call outcomes, so it would drop pids
    the callers still have to work."""
    if "phone_sample_status" in df.columns:
        norm = (_s(df, "phone_sample_status").astype(str).str.strip().str.lower()
                .str.replace(r"[^a-z]", "", regex=True))
        return norm == SIGNED_UP_STATUS
    return recruit_eligible(df, stage=1)


def rollup(submissions: pd.DataFrame, now=None) -> pd.DataFrame:
    """submissions (one row per call attempt) -> cases (one row per pid)."""
    df = _norm_cols(submissions)
    if "pid" not in df.columns:
        raise ValueError("submissions must have a 'pid' column")

    df["_end"] = _to_dt(_s(df, "endtime"))
    df["_start"] = _to_dt(_s(df, "starttime"))
    df["_order"] = df["_end"].fillna(df["_start"])
    df["_ovr"] = completion_overridden(df)
    df["_is_answered"] = is_contact_row(df)
    df["_is_resumed"] = _truthy(_s(df, "is_resumed")) | _truthy(_s(df, "rawfollow"))
    df["_survey_id"] = pd.to_numeric(_s(df, "survey_id"), errors="coerce")

    if now is None:                       # reference "now": latest activity in the data
        now = df["_order"].max()
    now = pd.to_datetime(now)

    rows = []
    for pid, g in df.groupby("pid", sort=False):
        g = g.sort_values("_order", na_position="first")
        # Completion is ABSORBING (codebook item C) and TERMINAL: once a
        # submission carries callcode 1 the interview is done, so everything
        # logged afterwards is a stray re-contact, not an observation. The group
        # is cut at the completing row, so no post-completion call reaches an
        # attempt count, a shift bucket, an effort table or the case status.
        # They are reported as a flag + a count instead of being counted.
        # ...unless a supervisor corrected that completion away (see
        # completion_overridden): then the callcode-1 rows are not a completion.
        _done = g["callcode"].astype(str).str.strip().eq("1") & ~g["_ovr"]
        ever_complete = bool(_done.any())
        n_after_complete = 0
        if ever_complete:
            _first = int(_done.values.argmax())          # first completing row
            n_after_complete = len(g) - _first - 1
            g = g.iloc[:_first + 1]
        recontacted = n_after_complete > 0

        # A supervisor closure is terminal too - see is_supervisor_closure_row.
        # COMPLETION WINS over it, deliberately and regardless of order: a pid
        # closed as "phone off" that the team then got through to and FINISHED
        # is finished, and that really happens (YK39388A4 on the 2026-09 sheet).
        # So this only runs when the pid never completed. The LAST supervisor row
        # decides: a closure cuts the pid there, a supervisor re-open does not
        # cut, so a supervisor who re-opens or re-closes still wins while an
        # enumerator logging against a shut case does not.
        n_after_close = 0
        if not ever_complete:
            _sup = is_supervisor_row(g)
            if _sup.any():
                _last = int(len(_sup) - 1 - _sup.values[::-1].argmax())
                if bool(is_supervisor_closure_row(g.iloc[[_last]]).iloc[0]):
                    n_after_close = len(g) - _last - 1
                    g = g.iloc[:_last + 1]

        latest = g.iloc[-1]
        callcode = str(latest.get("callcode", "")).strip()
        status = status_for(callcode, latest.get("status", ""))
        open_case = status in OPEN_STATUSES and status != "NOTIFICATION"

        # was (survey_id == 2), but this export has no survey_id column, so it
        # silently counted 0 for every case. Uses the shared attempt rule now.
        attempts = int(is_attempt_row(g).sum())
        ever_picked = bool(g["_is_answered"].any())
        resume_rounds = int(g["_is_resumed"].sum())

        # dated off _order (endtime, falling back to starttime) so a round that
        # reached the respondent still dates when endtime is missing.
        answered_dates = g.loc[g["_is_answered"], "_order"].dropna()
        last_contact = answered_dates.max() if len(answered_dates) else pd.NaT
        first_seen = g["_order"].min()
        days_open = ""
        if status != "INACTIVE" and pd.notna(first_seen):
            days_open = int((now.normalize() - first_seen.normalize()).days)

        callback_due_raw = str(latest.get("callback_due", "")).strip()
        callback_due = _to_dt(pd.Series([callback_due_raw])).iloc[0]
        callback_overdue = int(
            open_case and callcode in CC_CALLBACK
            and pd.notna(callback_due) and callback_due < now
        )
        # when to call, relative to the reference "now"
        callback_when = callback_when_for(callback_due, now)

        numbers_wrong = pd.to_numeric(pd.Series([latest.get("numbers_wrong", 0)]), errors="coerce").iloc[0] or 0
        numbers_exhausted = int(callcode in CC_EXHAUSTED
                                or _truthy(pd.Series([latest.get("cc_incorrectnums", 0)])).iloc[0])
        new_number = str(latest.get("new_number", "") or latest.get("othercontact_phone", "")).strip()
        has_new_number = int(new_number not in ("", "nan"))
        # Is a partial save STILL held on a device? Latest callcode, and its
        # form not submitted - see is_active_partialsave(). This used to be an ever-flag over the whole
        # history, so it never expired.
        active_partialsave = is_active_partialsave(callcode, g)
        weak_lead = int(callcode == "2_OC" and not has_new_number)

        # --- action_bucket (priority order) - open cases only -----------------
        # Held-up (partial saves) first, then callbacks/drop follow-ups, then the
        # keep-calling pool (no-answer/off + still-have-numbers-to-try); anything
        # else open -> Review (which the app narrows to escalations).
        #
        # The Resume test is now purely code-based. It used to be
        # `was_partialsaved or callcode in CC_RESUME`, which dragged every pid
        # ever partial-saved into Resume regardless of what happened since.
        # CC_RESUME already holds 4_D / 4_NA / 4_OF, so every active partial save
        # lands here EXCEPT 4_SC - which keeps its Callback slot below because it
        # carries a scheduled time worth sorting on. The app then ALSO lists it
        # under Resume via the `active_partialsave` overlay, so a held 4_SC shows
        # in both queues rather than having to pick one.
        bucket = ""
        if open_case or status == "NOTIFICATION":
            if callcode in CC_RESUME:
                bucket = "Resume"
            elif callcode in CC_CALLBACK:
                bucket = "Callback"
            elif callcode in CC_KEEP_CALLING:
                bucket = "Keep calling"
            else:
                bucket = "Review"

        rows.append({
            "pid": pid,
            "enumerator": latest.get("enum_name", "") or latest.get("enumerator", ""),
            "status": status,
            "callcode": callcode,
            "attrition_reason": latest.get("attrition_reason", ""),
            "is_complete": int(ever_complete),
            # Whether a partial save is still out there. Derived from `callcode`,
            # which is right here on the case row, so it lives on CASES - and
            # deliberately is NOT merged in from the summary in the app's
            # open_with_buckets(), or it would collide into
            # active_partialsave_x/_y and vanish from every table naming it.
            "active_partialsave": int(active_partialsave),
            # NB: was_partialsaved deliberately lives on the SUMMARY only. Both
            # the action queues and the Inactive tab merge summary onto cases, so
            # carrying it here too would collide into was_partialsaved_x/_y and
            # silently disappear from every table that asks for it by name.
            # completed, then called again anyway - a coordination failure worth
            # showing supervisors rather than silently absorbing. The calls
            # themselves are NOT counted anywhere; only recorded here.
            "recontacted_after_complete": int(recontacted),
            "calls_after_complete": n_after_complete,
            # Same idea for a supervisor closure: counted and shown, never
            # silently absorbed, so the coordination failure stays visible.
            "calls_after_close": n_after_close,
            "recontacted_after_close": int(n_after_close > 0),
            "attempts_total": attempts,
            "ever_picked_up": int(ever_picked),
            "resume_rounds": resume_rounds,
            # Date AND time, in the same format as last_submission_time, so the two
            # can be compared at a glance (the name is kept for continuity).
            "last_contact_date": last_contact.strftime("%Y-%m-%d %H:%M") if pd.notna(last_contact) else "",
            "days_open": days_open,
            "is_correction": int(latest.get("is_supervisor_closure", 0) in (1, "1", "1.0", 1.0)),
            "action_bucket": bucket,
            "callback_due": callback_due_raw,
            "callback_by": str(latest.get("callback_by", "") or "").strip(),
            "callback_overdue": callback_overdue,
            "callback_when": callback_when,
            "contact_issue": str(latest.get("contact_issue", "") or "").strip(),
            "numbers_exhausted": numbers_exhausted,
            "has_new_number": has_new_number,
            "new_number": new_number if has_new_number else "",
            "stop_reason": str(latest.get("stop_reason", "") or "").strip(),
            "last_section_n": latest.get("last_section_n", ""),
            "rsd_reason": str(latest.get("rsd_reason", "") or "").strip(),
            "retake_mode": latest.get("retake_mode", ""),
            "weak_lead": weak_lead,
            "ineligible_type1": int(_truthy(pd.Series([latest.get("ineligible_type1", 0)])).iloc[0]),
            "ineligible_type2": int(_truthy(pd.Series([latest.get("ineligible_type2", 0)])).iloc[0]),
            "route_recruited": latest.get("route_recruited", ""),
            "treatment": latest.get("treatment", ""),
        })

    if not rows:
        # No submissions yet (a new round's sheet has only its header row):
        # return no cases but with every column, so the dashboard can show
        # empty tables instead of failing on a frame that has no columns.
        blank = {c: "" for c in submissions.columns}
        blank["pid"] = "__none__"
        return rollup(pd.DataFrame([blank]), now=now).iloc[0:0]
    cases = pd.DataFrame(rows)
    return cases


def is_attempt_row(df: pd.DataFrame) -> pd.Series:
    """Which submissions count as a CALL ATTEMPT. ONE definition, used by
    rollup(), summarize() and effort_by_enumerator() so their totals reconcile.

    Everything except a supervisor correction. `held_partial` marks a
    held-partial log; those rows carry 4_* callcodes (drop / reschedule
    notifications), and a 4_* IS a real call outcome — someone dialled and the
    call dropped — so they ARE counted. Only a held-partial log that is not a
    4_* stays out.

    NB: is_partialsaved is deliberately not consulted — it fires on any deep
    survey (including completions), so it would drop real attempts."""
    cc = _s(df, "callcode").astype(str).str.strip().str.upper()
    correction = _truthy(_s(df, "is_supervisor_closure"))
    held_non4 = _truthy(_s(df, "held_partial")) & ~cc.str.startswith("4_")
    return ~(correction | held_non4)


def is_contact_row(df: pd.DataFrame) -> pd.Series:
    """Which submissions mean the RESPONDENT WAS ACTUALLY ON THE LINE. ONE
    definition, used by rollup() and summarize() so last_contact_date,
    ever_picked_up and times_pickedup all agree.

    `is_answered` / `pickup` is the survey's own flag and stays authoritative
    wherever it is asked — but the notification path that emits the 4_* codes
    never asks it (every such row comes through blank), because by then the
    interview is already under way. So contact on a resume round has to be read
    off the callcode instead: a drop (4_D) or a reschedule (4_SC) can only come
    out of a live conversation, while 4_NA / 4_OF are a re-dial nobody picked
    up. Without this, a pid whose only conversations happened on resume rounds
    reported ever_picked_up = 0 and a BLANK last_contact_date — the Resume queue
    showed cases that had demonstrably been spoken to as never contacted.

    DROP_CODES / RESCHEDULE_CODES are the same vocabulary that drives
    times_dropped / times_rescheduled, and their non-4_* members already carry
    pickup = 1, so consulting them only ever ADDS the rounds the survey left
    blank. Completion (callcode 1) is contact by definition."""
    cc = _s(df, "callcode").astype(str).str.strip().str.upper()
    # A supervisor row is paperwork, not a call: a dashboard "send back" copies
    # the pid's last open callcode (say 2_SC), and must not read as a fresh
    # contact dated the moment the supervisor clicked Save.
    return ((_truthy(_s(df, "is_answered")) | _truthy(_s(df, "pickup"))
             | cc.isin(DROP_CODES | RESCHEDULE_CODES) | cc.eq("1"))
            & ~is_supervisor_row(df))


def drop_after_complete(df: pd.DataFrame, order_cols, complete_mask=None):
    """(rows up to and including each pid's completing call, n dropped per pid).

    Completion is TERMINAL: once a pid has a callcode 1 submission, anything
    logged after it is a stray re-contact and must not be counted as an
    observation — not as an attempt, a shift, or enumerator credit. `order_cols`
    is how submissions are put in time order within a pid."""
    if "pid" not in df.columns or not len(df):
        return df, pd.Series(dtype=int)
    if complete_mask is None:
        complete_mask = _s(df, "callcode").astype(str).str.strip() == "1"
    d = df.assign(_cmp=complete_mask.astype(int)).sort_values(
        ["pid"] + list(order_cols), na_position="first")
    post = (d.groupby("pid")["_cmp"].cumsum() - d["_cmp"]) > 0
    return d.loc[~post].drop(columns=["_cmp"]), post.groupby(d["pid"]).sum().astype(int)


def effort_by_enumerator(attempts: pd.DataFrame, pids=None) -> pd.DataFrame:
    """Historic effort credited to the enumerator who ACTUALLY made each call.

    Case-level columns carry the LATEST enumerator only, so a handed-over pid
    takes its whole history with it. This counts submissions instead, which is
    what you want for "how much has this person dialed": pids deliberately
    OVERLAP across enumerators, because several people try the same respondent.
    ATTEMPT is defined exactly as in summarize() so the totals reconcile."""
    cols = ["enumerator", "attempts", "pids_tried", "partial_saves", "completed"]
    df = _norm_cols(attempts)
    if "pid" not in df.columns or not len(df):
        return pd.DataFrame(columns=cols)
    df = df.copy()
    df["_enum"] = _s(df, "enum_name").astype(str).str.strip()
    df["_pid"] = df["pid"].astype(str).str.strip()
    if pids is not None:
        df = df[df["_pid"].isin(set(pids))]
    # a call placed after the pid had already completed is not credited effort
    _order = [c for c in ("endtime", "starttime", "SubmissionDate") if c in df.columns]
    if _order:
        df, _ = drop_after_complete(df, _order)
    att = df[is_attempt_row(df) & (df["_enum"] != "")]
    if not len(att):
        return pd.DataFrame(columns=cols)
    att = att.assign(_ps=_truthy(_s(att, "was_partialsaved")).astype(int))
    out = (att.groupby("_enum")
              .agg(attempts=("_pid", "size"), pids_tried=("_pid", "nunique"),
                   partial_saves=("_ps", "sum"))
              .reset_index())
    done = att[_s(att, "callcode").astype(str).str.strip() == "1"]
    done_n = done.groupby("_enum")["_pid"].nunique() if len(done) else pd.Series(dtype=int)
    out["completed"] = out["_enum"].map(done_n).fillna(0).astype(int)
    return out.rename(columns={"_enum": "enumerator"})[cols]


def attrition_summary(cases: pd.DataFrame) -> dict:
    """Two attrition definitions (see monitoring_flags.md §2)."""
    final = cases
    n = len(final)
    completed = int((final["callcode"] == "1").sum())
    inactive = final["status"] == "INACTIVE"
    not_complete = final["callcode"] != "1"

    def _rate(inelig_col):
        base = int((~_bool(final[inelig_col])).sum())          # recruited − ineligible
        attrited = int((inactive & not_complete & ~_bool(final[inelig_col])).sum())
        rate = round(100 * attrited / base) if base else 0
        return {"base": base, "attrited": attrited, "rate": rate}

    return {
        "cases": n,
        "completed": completed,
        "completion_rate": round(100 * completed / n) if n else 0,
        "def_a": _rate("ineligible_type1"),   # broad attrition
        "def_b": _rate("ineligible_type2"),   # conservative "true" attrition
    }


def _bool(series):
    return series.astype(str).str.strip().str.lower().isin(["1", "1.0", "true", "yes", "y"])


# =============================================================================
# FULL-SAMPLE RESPONDENT SUMMARY  (one row per pid over the ENTIRE sample)
# -----------------------------------------------------------------------------
# rollup() above only covers pids that produced >=1 attempt. The summary sheet
# starts from the SAMPLE tab (the full recruited roster) and left-joins the
# attempt rollup, so never-called respondents still appear. Each row =
#   identity/covariates (from the sample tab, passed through untouched)
#   + CURRENT STATE  (from the respondent's most recent attempt)
#   + HISTORY AGGREGATE (across ALL of the respondent's attempts).
# =============================================================================

# Every latest-submission column summarize() emits. Guaranteed present even when
# there are no attempts at all, so downstream code can rely on them existing.
LATEST_STATE_COLS = (
    "current_status", "current_callcode", "enumerator", "last_submission_time",
    "last_comment", "rsd_reason", "sup_attempt", "refuse_why", "call_length_min",
    "last_section_n", "last_section", "tab_id", "callback_due", "callback_by",
    "retake_mode", "d02_check", "d04_yn", "first_attempt_time",
)

# Covariate columns we can reconstruct a frame from when no sample tab is set.
FRAME_PASSTHRU = [
    "resp_name", "first_name", "firstname_inperson", "surname_inperson",
    "phone_1_prefill", "phone_2_prefill", "route_recruited", "date_recruited",
    "gender_pre", "age_pre", "educ_pre", "seat", "treatment", "batch_code",
    "recruited_before",
]


def frame_from_attempts(attempts: pd.DataFrame) -> pd.DataFrame:
    """Fallback 'sample' frame: distinct pids + their recruitment covariates,
    taken from the latest attempt. Lets the summary run before a sample tab is
    wired up — but it CANNOT contain never-called pids (they have no attempt)."""
    df = _norm_cols(attempts)
    if "pid" not in df.columns:
        return pd.DataFrame(columns=["pid"])
    df = df.copy()
    df["_ord"] = _to_dt(_s(df, "endtime")).fillna(_to_dt(_s(df, "starttime")))
    df = df.sort_values("_ord")
    cols = ["pid"] + [c for c in FRAME_PASSTHRU if c in df.columns]
    return df[cols].groupby("pid", as_index=False).last()


# --- submission classification vocab ----------------------------------------
RESCHEDULE_CODES = {"2_SC", "3_SC", "4_SC"}   # incl. 4_SC reschedule notification
DROP_CODES = {"2_D", "3_D", "4_D"}            # incl. 4_D held-partial notification
# 5 NON-overlapping shift windows, minutes since midnight, [lo, hi). Timed off
# starttime. Attempts outside 07:30–20:30 fall into off_hours; the 6 buckets sum
# to total_attempts.
SHIFTS = {
    "0730_0930": (450, 570),
    "0930_1230": (570, 750),
    "1230_1530": (750, 930),
    "1530_1730": (930, 1050),
    "1730_2030": (1050, 1230),
}


def _fmt_dt(x):
    return x.strftime("%Y-%m-%d %H:%M") if pd.notna(x) else ""


def _last_nonempty(series):
    for v in reversed(series.tolist()):
        s = str(v).strip()
        if s and s.lower() != "nan":
            return s
    return ""


SECTION_NOT_RECORDED = "not recorded on any form — ask the enumerator"


def _section_label(code):
    """rs_section number -> its label; a number not on the list -> 'Section
    <n>' (never blank when the form recorded something)."""
    c = str(code or "").strip()
    if c.lower() in ("", "nan", "none"):
        return ""
    if c.endswith(".0"):
        c = c[:-2]
    return PARTIALSAVE_SECTIONS.get(c, f"Section {c}")


def _lv(row, name):
    """A latest-row string value, trimmed."""
    return str(row.get(name, "") or "").strip()


def _minutes_of_day(dt_series):
    return dt_series.dt.hour * 60 + dt_series.dt.minute


def summarize(sample: pd.DataFrame, attempts: pd.DataFrame, now=None) -> pd.DataFrame:
    """Full tracking sheet: one row per respondent over the ENTIRE sample.
    Latest-submission state + history aggregated across all submissions.
    Columns follow context/tracking_sheet_codebook.md (FINAL 2026-08-02)."""
    frame = _norm_cols(sample).copy()
    if "pid" not in frame.columns:
        raise ValueError("the sample sheet must have a 'pid' column")
    frame["pid"] = frame["pid"].astype(str).str.strip()
    frame = frame.loc[~frame["pid"].duplicated(keep="first")].reset_index(drop=True)

    df = _norm_cols(attempts).copy()
    if "pid" in df.columns and len(df):
        df["pid"] = df["pid"].astype(str).str.strip()
        # recency keys: endtime, tie-break SubmissionDate, then KEY
        df["_end"] = _to_dt(_s(df, "endtime"))
        df["_start"] = _to_dt(_s(df, "starttime"))
        df["_subdate"] = _to_dt(_s(df, "SubmissionDate"))
        df["_key"] = _s(df, "KEY").astype(str)
        df["_ord"] = df["_end"].fillna(df["_start"])
        df["_mod"] = _minutes_of_day(df["_start"].fillna(df["_end"]))
        # Reference "now" for callback_when, derived exactly as rollup() does it
        # (latest activity in the data, not wall-clock) so the tracking sheet and
        # the case tables agree on what is overdue.
        _now = pd.to_datetime(now) if now is not None else df["_ord"].max()
        # ATTEMPT = not a supervisor correction and not a 4_D held-partial log.
        # NB: is_partialsaved is deliberately NOT excluded — it fires on any deep
        # survey (incl. completions), so it would drop real attempts.
        df["_correction"] = _truthy(_s(df, "is_supervisor_closure"))
        df["_is_attempt"] = is_attempt_row(df)
        df["_answered"] = is_contact_row(df)
        df["_incorrect"] = _truthy(_s(df, "is_incorrect"))
        df["_correct"] = _truthy(_s(df, "is_correct"))
        df["_dk"] = _truthy(_s(df, "is_dk_contact"))
        df["_oc"] = _truthy(_s(df, "is_othercontact"))
        # a completion a supervisor corrected away is not one - see
        # completion_overridden(), same rule as rollup()
        df["_complete"] = ((_s(df, "callcode").astype(str).str.strip() == "1")
                           & ~completion_overridden(df))
        df["_cc"] = _s(df, "callcode").astype(str).str.strip()
        # callcode suffix (the part after the first "_"): 2_SC -> SC, 0_R -> R, 1 -> ""
        df["_suffix"] = df["_cc"].apply(lambda cc: cc.split("_", 1)[1] if "_" in cc else "")
        df["_stop"] = _s(df, "stop_reason").astype(str).str.strip().str.lower()
        df["_resch"] = _s(df, "resch").astype(str).str.strip()
        df["_resched"] = (df["_cc"].isin(RESCHEDULE_CODES) | (df["_resch"] == "1")
                          | (df["_stop"] == "reschedule"))
        df["_drop"] = (df["_cc"].isin(DROP_CODES) | (df["_resch"] == "2")
                       | (df["_stop"] == "drop"))
        df["_dur"] = pd.to_numeric(_s(df, "duration"), errors="coerce").fillna(0)
        df["_nwrong"] = pd.to_numeric(_s(df, "numbers_wrong"), errors="coerce").fillna(0)
        df["_ntried"] = pd.to_numeric(_s(df, "numbers_tried"), errors="coerce").fillna(0)
        df["_navail"] = pd.to_numeric(_s(df, "number_phonenumbers"), errors="coerce").fillna(0)
        df["_elig1"] = _truthy(_s(df, "ineligible_type1"))
        df["_elig2"] = _truthy(_s(df, "ineligible_type2"))
        for key, (lo, hi) in SHIFTS.items():
            df[f"_sh_{key}"] = df["_is_attempt"] & df["_mod"].between(lo, hi, inclusive="left")
        in_shift = df["_mod"].between(450, 1230, inclusive="left")
        df["_sh_off"] = df["_is_attempt"] & ~in_shift.fillna(False)

        # Cut every pid at its completing submission — same terminal rule as
        # rollup(). Anything logged after callcode 1 is a stray re-contact, so it
        # must not reach total_attempts, the times_* counters, the shift buckets
        # or the per-enumerator effort table. Counted once here, then dropped.
        df, _n_after = drop_after_complete(df, ["_end", "_subdate", "_key"],
                                           complete_mask=df["_complete"])

        # Then cut at a supervisor closure, same terminal rule as rollup() - see
        # is_supervisor_closure_row. Applied AFTER the completion cut and only to
        # pids that never completed, so a completion still wins over an earlier
        # closure. The LAST supervisor row per pid decides: a closure cuts there,
        # a supervisor re-open does not, so a later supervisor entry re-opens or
        # re-closes the case and an enumerator cannot.
        df = df.sort_values(["pid", "_end", "_subdate", "_key"], na_position="first")
        df["_sup"] = is_supervisor_row(df)
        _ever_done = df.groupby("pid")["_complete"].transform("any")
        _rev = df.iloc[::-1]
        _last_sup = (_rev["_sup"] & ~_rev.groupby("pid")["_sup"].cumsum().gt(1)).iloc[::-1]
        df, _n_shut = drop_after_complete(
            df.drop(columns=["_sup"]), ["_end", "_subdate", "_key"],
            complete_mask=(_last_sup & is_supervisor_closure_row(df) & ~_ever_done))

        rows = []
        for pid, g in df.groupby("pid", sort=False):
            g = g.sort_values(["_end", "_subdate", "_key"], na_position="first")
            latest = g.iloc[-1]
            att = g[g["_is_attempt"]]
            first_att = att["_start"].min() if len(att) else g["_ord"].min()
            last_comment = _lv(latest, "comment_sp") if bool(latest.get("_correction")) \
                else _lv(latest, "final_comment")

            # ---- active partial save (see is_active_partialsave) -------------
            # The notification path that emits 4_* records the device in
            # rs_tab_id and the progress in rs_section, leaving tab_id and
            # last_section blank on that row. So when the pid is STILL holding a
            # partial, read both off that latest submission. Scanning the whole
            # history instead (as this used to) returns a tab_id from some older
            # submission - a device that is not the one holding it now.
            active_ps = is_active_partialsave(latest.get("_cc", ""), g)
            _hist_tab = (_last_nonempty(g.get("tab_id", pd.Series([], dtype=str)))
                         or _last_nonempty(g.get("rs_tab_id", pd.Series([], dtype=str))))
            _hist_section = _last_nonempty(g.get("last_section", pd.Series([], dtype=str)))
            # Never blank for a case to resume: each source falls back to the
            # next. rs_section numbers the form has but this list does not
            # (a new or renumbered choice) show as "Section <n>" instead of
            # disappearing; an earlier 4_* row's rs_section counts when the
            # latest one left it empty; last_section_n is the last resort.
            _hist_rs = _section_label(_last_nonempty(g.get("rs_section", pd.Series([], dtype=str))))
            _hist_n = _last_nonempty(g.get("last_section_n", pd.Series([], dtype=str)))
            _hist_n = f"Section {_hist_n}" if _hist_n else ""
            if active_ps:
                tab_id = _lv(latest, "rs_tab_id") or _lv(latest, "tab_id") or _hist_tab
                section = (_section_label(_lv(latest, "rs_section"))
                           or _lv(latest, "last_section") or _hist_section or _hist_n
                           or _hist_rs or SECTION_NOT_RECORDED)
            else:
                tab_id = _hist_tab
                section = _hist_section or _hist_n or _hist_rs
                if not section and latest.get("_cc", "") == "3_D":
                    section = SECTION_NOT_RECORDED

            rows.append({
                "pid": pid,
                # ---- current state (latest submission) -----------------------
                "enumerator": _lv(latest, "enum_name"),
                "current_status": status_for(latest.get("_cc", ""), latest.get("status", "")),
                "last_submission_time": _fmt_dt(latest.get("_ord")),
                "current_callcode": latest.get("_cc", ""),
                "last_comment": last_comment,
                "rsd_reason": _lv(latest, "rsd_reason"),
                "is_supervisor": int(bool(latest.get("_correction"))),
                "sup_attempt": _lv(latest, "cc_attempt_sp"),
                "refuse_why": _last_nonempty(g.get("refuse_why", pd.Series([], dtype=str))),
                "call_length_min": round(float(latest.get("_dur", 0)) / 60, 1),
                "is_complete": int(bool(g["_complete"].any())),          # absorbing
                # ever-flag, like the other history columns: 1 if ANY submission
                # for this pid was partially saved. Blank values read as 0, so an
                # export where the field is not yet populated shows 0, not noise.
                "was_partialsaved": int(bool(_truthy(
                    g.get("was_partialsaved", pd.Series("", index=g.index))).any())),
                # HISTORY vs NOW, kept apart deliberately:
                #   was_partialsaved   - was this pid EVER partial-saved?
                #   active_partialsave - is a partial save still held RIGHT NOW?
                # Only the second one may drive the Partial saves tab or the
                # Resume queue; the first never expires, so a completed pid stays
                # flagged forever. See is_active_partialsave().
                "active_partialsave": int(active_ps),
                "calls_after_complete": int(_n_after.get(pid, 0)),
                "recontacted_after_complete": int(_n_after.get(pid, 0) > 0),
                "calls_after_close": int(_n_shut.get(pid, 0)),
                "recontacted_after_close": int(_n_shut.get(pid, 0) > 0),
                "last_is_answered": int(bool(latest.get("_answered", False))),
                "last_is_incorrect": int(bool(latest.get("_incorrect", False))),
                "last_section_n": _lv(latest, "last_section_n"),
                # the readable label ("Section D: Demographics"), not the number
                # For a pid still holding a partial this is rs_section off the
                # latest 4_* row, translated; otherwise the last non-empty
                # last_section. Resolved above.
                "last_section": section,
                # tab id lives in one of two fields depending on the path taken
                # rs_tab_id on the 4_* notification path, tab_id on the
                # reschedule path. Resolved above, latest-4_* first.
                "tab_id": tab_id,
                "callback_due": _lv(latest, "callback_due"),
                # Blank whenever there is no scheduled time, which is normal for
                # a 4_D / 4_NA / 4_OF hold - only an *Updated reschedule* log
                # (rs_type=2) makes the survey compute callback_due at all.
                "callback_when": callback_when_for(
                    _to_dt(pd.Series([_lv(latest, "callback_due")])).iloc[0], _now),
                "callback_by": _lv(latest, "callback_by"),
                "retake_mode": _lv(latest, "retake_mode"),
                # ---- history (aggregated across submissions) -----------------
                "d02_check": _last_nonempty(g.get("d02_check", pd.Series([], dtype=str))),
                "d04_yn": _last_nonempty(g.get("d04_yn", pd.Series([], dtype=str))),
                "total_attempts": int(len(att)),
                "times_pickedup": int(g["_answered"].sum()),
                "attempts_0730_0930": int(g["_sh_0730_0930"].sum()),
                "attempts_0930_1230": int(g["_sh_0930_1230"].sum()),
                "attempts_1230_1530": int(g["_sh_1230_1530"].sum()),
                "attempts_1530_1730": int(g["_sh_1530_1730"].sum()),
                "attempts_1730_2030": int(g["_sh_1730_2030"].sum()),
                "attempts_off_hours": int(g["_sh_off"].sum()),
                "first_attempt_time": _fmt_dt(first_att),
                "times_rescheduled": int((g["_suffix"] == "SC").sum()),
                "times_dropped": int((g["_suffix"] == "D").sum()),
                "times_refused": int((g["_suffix"] == "R").sum()),
                "times_wrongnumber": int((g["_suffix"] == "WN").sum()),
                "times_noanswer": int((g["_suffix"] == "NA").sum()),
                "times_off": int((g["_suffix"] == "OF").sum()),
                "times_incorrect": int((g["_suffix"] == "IN").sum()),
                "times_ineligible": int((g["_suffix"] == "UN").sum()),
                "numbers_wrong": int(g["_nwrong"].max()),
                "times_dk_contact": int(g["_dk"].sum()),
                "times_othercontact": int(g["_oc"].sum()),
                "numbers_tried": int(g["_ntried"].max()),
                "numbers_available": int(g["_navail"].max()),
                # ---- eligibility building blocks (any submission) ------------
                "_elig1": int(g["_elig1"].any()),
                "_elig2": int(g["_elig2"].any()),
                # explicit "this pid produced a case row" marker. ever_attempted used
                # to test current_status for emptiness, which silently inverts if
                # the left-join's fillna("") is skipped - an all-NaN column comes
                # back float64, not object, so every never-called pid then reads
                # as the string "nan" and counts as CALLED.
                "_has_case": 1,
            })
        cases = pd.DataFrame(rows)
    else:
        cases = pd.DataFrame(columns=["pid"])

    # append computed columns absent from the frame (frame keeps recruitment truth)
    add = ["pid"] + [c for c in cases.columns if c != "pid" and c not in frame.columns]
    out = frame.merge(cases[add], on="pid", how="left")

    # never-called pids get NaN from the left-join; blank the string columns so
    # they don't read as the literal "nan" (ints are zero-filled below).
    for c in [c for c in add if c != "pid"]:
        if out[c].dtype == object:
            out[c] = out[c].fillna("")
    # With ZERO attempts there is no `cases` frame to merge, so none of the
    # latest-submission columns get created and anything reading them raises
    # KeyError. A roster with no calls logged yet is a legitimate state - a fresh
    # sample, or a cleared attempts tab - so emit the full column set regardless.
    for _c in LATEST_STATE_COLS:
        if _c not in out.columns:
            out[_c] = ""

    # ---- ever called / never-called defaults ---------------------------------
    # EVER ATTEMPTED = the pid was attempted at least once. Not "has a submission":
    # a row that is only a supervisor correction is paperwork, not a call, and
    # must not make a respondent look worked. Reads the attempt count, which is
    # is_attempt_row() — so a 4_* outcome counts, per the field rule.
    #
    # It must never key off a string being non-empty. It used to test
    # `current_status != ""`, which silently inverts: never-called pids get NaN
    # from the left-join, the fillna("") above only runs on object columns, and a
    # column that arrives ENTIRELY NaN is float64 — so astype(str) produced the
    # literal "nan", every never-called pid counted as called, and the
    # "to be assigned" queue emptied to 0.
    _has_case = (pd.to_numeric(_s(out, "_has_case"), errors="coerce").fillna(0) > 0
                 if "_has_case" in out.columns else pd.Series(False, index=out.index))
    out["ever_attempted"] = (
        pd.to_numeric(_s(out, "total_attempts"), errors="coerce").fillna(0) >= 1
    ).astype(int)
    # A pid with NO submission at all carries no current state, so nothing
    # downstream can read a stray "nan" as a real status. Keyed on _has_case, not
    # on ever_attempted: a correction-only pid keeps its status, but was not tried.
    for _c in ("current_status", "current_callcode", "enumerator", "last_submission_time"):
        if _c in out.columns:
            out.loc[~_has_case, _c] = ""
    # Two DIFFERENT questions, kept apart deliberately:
    #   ever_attempted - was anyone dialled?      (attempts >= 1)
    #   _has_case      - is there ANY submission? (incl. a supervisor correction)
    # A supervisor closure with no call is NOT an attempt, but it IS resolved and
    # it DOES carry survey data - so case_state and the ineligibility columns key
    # off _has_case, never off ever_attempted.
    out["_has_case"] = _has_case.astype(int)
    int_cols = ["is_complete", "last_is_answered", "last_is_incorrect", "is_supervisor",
                "total_attempts",
                "times_pickedup", "attempts_0730_0930", "attempts_0930_1230",
                "attempts_1230_1530", "attempts_1530_1730", "attempts_1730_2030",
                "attempts_off_hours", "times_rescheduled", "times_dropped", "times_refused",
                "times_wrongnumber", "times_noanswer", "times_off", "times_ineligible",
                "numbers_wrong", "times_incorrect", "times_dk_contact", "times_othercontact",
                "numbers_tried", "numbers_available", "_elig1", "_elig2",
                # never-called pids have no attempt row, so these arrive NaN
                "calls_after_complete", "recontacted_after_complete",
                "calls_after_close", "recontacted_after_close",
                "was_partialsaved", "active_partialsave", "ever_attempted"]
    for c in int_cols:
        out[c] = pd.to_numeric(_s(out, c), errors="coerce").fillna(0).astype(int)
    out["numbers_tried_of_available"] = (out["numbers_tried"].astype(str) + "/"
                                         + out["numbers_available"].astype(str))

    # shift coverage across the 5 windows (off_hours excluded): have we tried this
    # respondent at different times of day, or always the same slot?
    _shift_cols = ["attempts_0730_0930", "attempts_0930_1230", "attempts_1230_1530",
                   "attempts_1530_1730", "attempts_1730_2030"]
    out["shifts_covered_n"] = (out[_shift_cols] >= 1).sum(axis=1).astype(int)
    out["all_shifts_covered"] = (out["shifts_covered_n"] >= 5).astype(int)
    # which time windows are STILL to be tried, as letters (legend in the app):
    #   A 07:30-09:30 · B 09:30-12:30 · C 12:30-15:30 · D 15:30-17:30 · E 17:30-20:30
    _shift_letters = ["A", "B", "C", "D", "E"]

    def _to_try(r):
        n_tried = sum(1 for col in _shift_cols if r[col] > 0)
        if n_tried == 0:
            return "None tried"
        if n_tried == len(_shift_cols):
            return "All tried"
        return ", ".join(ltr for col, ltr in zip(_shift_cols, _shift_letters) if r[col] == 0)

    out["shifts_to_try"] = out.apply(_to_try, axis=1)

    # ever-flags (handy on the callback queue)
    out["ever_picked_up"] = (out["times_pickedup"] > 0).astype(int)
    out["ever_rescheduled"] = (out["times_rescheduled"] > 0).astype(int)
    out["ever_dropped"] = (out["times_dropped"] > 0).astype(int)
    out["is_incorrect"] = (out["times_incorrect"] > 0).astype(int)
    out["is_othercontact"] = (out["times_othercontact"] > 0).astype(int)

    # ---- eligibility: never-called keys off "no phone at recruitment" --------
    # Prefer an explicit no_phone flag; else the recruitment phone count / own-number
    # determinant = 0 (blanks are NOT 0); else fall back to empty prefill columns.
    if "no_phone" in out.columns:
        no_phone = _truthy(_s(out, "no_phone"))
    elif (_first_col(out, PHONE_COUNT_COLS) or "own_phone" in out.columns
          or "ineligible_no_owned_phone" in out.columns):
        prov = pd.to_numeric(
            _s(out, _first_col(out, PHONE_COUNT_COLS) or PHONE_COUNT_COLS[-1]),
            errors="coerce")
        no_phone = (prov == 0) | _no_own_number(out, prov)
    else:
        p1 = _s(out, "phone_1_prefill") if "phone_1_prefill" in out.columns else _s(out, "phone_1")
        p2 = _s(out, "phone_2_prefill") if "phone_2_prefill" in out.columns else _s(out, "phone_2")
        no_phone = (p1.astype(str).str.strip() == "") & (p2.astype(str).str.strip() == "")
    _seen = out["_has_case"] == 1
    out["ineligible_type1"] = out["_elig1"].where(_seen, no_phone.astype(int))
    out["ineligible_type2"] = out["_elig2"].where(_seen, no_phone.astype(int))
    out = out.drop(columns=["_elig1", "_elig2"])

    # eligible_to_call = the pool that CAN be called: signed up, has a number of
    # their own, and cleared every ineligibility determinant on the sheet.
    # (Excludes refusals and missing.)
    #
    # stage=1 ON PURPOSE, and it must stay that way. stage=2 additionally screens
    # out the call outcomes (0_WN / 0_IN / 0_NA / 0_OF), which is right for the PI
    # dashboard's reported base but wrong here: this column drives the field
    # team's "To be assigned" queue, so keying it off a call outcome would remove
    # pids the callers still have to work.
    if _first_col(out, SIGNUP_STATUS_COLS):
        out["eligible_to_call"] = recruit_eligible(out, stage=1).astype(int)
    else:
        out["eligible_to_call"] = (~no_phone).astype(int)

    # ---- open / attrition (DEFAULT rule; see note in the app) ----------------
    su_up = _s(out, "current_status").astype(str).str.upper()
    # Post-completion rows are already dropped above, so a completed pid's latest
    # row IS its completing row and status_for("1") already yields INACTIVE. Kept
    # as an explicit guarantee that completion closes the case.
    out.loc[out["is_complete"] == 1, "current_status"] = "INACTIVE"
    su_up = _s(out, "current_status").astype(str).str.upper()
    out["is_open"] = su_up.isin([s.upper() for s in OPEN_STATUSES]).astype(int)
    # plain-language state next to status: Action (open) / Archived (closed) / Not assigned
    out["case_state"] = "Action"
    out.loc[su_up == "INACTIVE", "case_state"] = "Archived"
    # "Not assigned" = nothing has been logged at all. A pid closed by a
    # supervisor without a call is Archived, not waiting to be handed out.
    out.loc[out["_has_case"] == 0, "case_state"] = "Not assigned"
    # attrited = an eligible pid CLOSED (INACTIVE) without completing.
    # Never-called and in-progress (open) pids are NOT attrition — they're unresolved.
    resolved = (su_up == "INACTIVE") & (out["is_complete"] == 0)
    out["attrited_a"] = (resolved & (out["ineligible_type1"] == 0)).astype(int)
    out["attrited_b"] = (resolved & (out["ineligible_type2"] == 0)).astype(int)

    return out.drop(columns=["_has_case"])


def summary_kpis(summary: pd.DataFrame) -> dict:
    """Headline numbers computed over the FULL sample (not just called cases)."""
    n = len(summary)
    attempted = int(summary["ever_attempted"].sum())
    completed = int((summary["is_complete"] == 1).sum())
    base_a = int((summary["ineligible_type1"] == 0).sum())
    base_b = int((summary["ineligible_type2"] == 0).sum())
    att_a, att_b = int(summary["attrited_a"].sum()), int(summary["attrited_b"].sum())
    r = lambda x, b: round(100 * x / b) if b else 0
    return {
        "respondents": n, "ever_attempted": attempted, "never_attempted": n - attempted,
        "completed": completed, "completion_rate": r(completed, n),
        "def_a": {"base": base_a, "attrited": att_a, "rate": r(att_a, base_a)},
        "def_b": {"base": base_b, "attrited": att_b, "rate": r(att_b, base_b)},
    }


if __name__ == "__main__":
    import sys
    src = sys.argv[1] if len(sys.argv) > 1 else "../sample_database.csv"
    subs = pd.read_csv(src, dtype=str, keep_default_na=False)
    cases = rollup(subs)
    print(f"submissions: {len(subs)}  ->  cases: {len(cases)}")
    print("\nstatus:\n", cases["status"].value_counts().to_string())
    print("\naction_bucket (open cases):\n",
          cases[cases["action_bucket"] != ""]["action_bucket"].value_counts().to_string())
    print("\nattrition:\n", attrition_summary(cases))
