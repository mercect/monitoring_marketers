#!/usr/bin/env python
"""Robust, replicable checks for the rollup.  Run:  python test_rollup.py

Three layers of verification:
  1. INVARIANTS  — properties that MUST hold for any input (structural correctness).
     Run against the demo fixture and, if secrets.toml is set, the LIVE sheet too.
  2. BASELINE    — the demo fixture is deterministic, so its key numbers are pinned.
     If the logic changes unintentionally, these fail. (If you change logic on
     purpose, update EXPECTED below.)
  3. DETERMINISM — summarize() run twice on the same input must be identical.

Exit code 0 = all passed; 1 = at least one failed (details printed).
"""
import sys
from pathlib import Path

import pandas as pd

from rollup import (summarize, frame_from_attempts, sheet_csv, status_for,
                    drop_test_attempts)

HERE = Path(__file__).parent
SHIFT_COLS = ["attempts_0730_0930", "attempts_0930_1230", "attempts_1230_1530",
              "attempts_1530_1730", "attempts_1730_2030", "attempts_off_hours"]
FLAGS = ["is_complete", "ever_attempted", "ever_picked_up", "ineligible_type1",
         "ineligible_type2", "attrited_a", "attrited_b", "is_open",
         "recontacted_after_complete"]

# Pinned baseline for the committed demo fixture (../sample_database.csv).
# total_attempts 77 -> 78 on 2026-08-31: a 4_* callcode is a real call outcome and
# now counts as an attempt (fixture pid P023, a 4_D held-partial log).
# ever_attempted 40 -> 39 on 2026-08-31: it means ATTEMPTED at least once, and
# fixture pid P019 is a supervisor closure with no call behind it.
EXPECTED = {"rows": 40, "completed": 4, "ever_attempted": 39, "attrited_a": 10,
            "attrited_b": 3, "total_attempts": 78, "times_refused": 2,
            "times_rescheduled": 7}


def check_invariants(s, label, fails):
    def ok(name, cond):
        if not bool(cond):
            fails.append(f"[{label}] {name}")

    ok("one row per pid", s["pid"].is_unique)
    ok("shift buckets sum to total_attempts",
       (s[SHIFT_COLS].sum(axis=1) == s["total_attempts"]).all())
    for f in FLAGS:
        ok(f"{f} is 0/1", set(pd.unique(s[f])) <= {0, 1})
    ok("shifts_covered_n in 0..5", s["shifts_covered_n"].between(0, 5).all())

    # Only validate the derivation for callcodes with a RECOGNIZED prefix. An odd or
    # blank callcode makes status fall back to the sheet's value — that's a data issue
    # (caught by validate_setup's "unknown callcode" warning), not a rollup bug.
    def _recognized(cc):
        cc = str(cc).strip()
        return cc == "1" or cc.startswith(("0_", "2_", "3_", "4_"))
    # Completion is absorbing and closes the case, so a pid that finished and was
    # then rung again is INACTIVE while its LAST callcode is still a call outcome.
    # Those are exempt here and covered by the completion invariants below.
    called = s[s["current_callcode"].map(_recognized) & (s["is_complete"] == 0)]
    ok("current_status matches callcode prefix (recognized, not-yet-complete)",
       (called["current_status"] == called["current_callcode"].map(status_for)).all())

    done = s["is_complete"] == 1
    ok("a completed pid is always INACTIVE",
       (s.loc[done, "current_status"].astype(str).str.upper() == "INACTIVE").all())
    ok("a completed pid is never open", (s.loc[done, "is_open"] == 0).all())
    ok("recontacted_after_complete implies complete",
       (s.loc[s["recontacted_after_complete"] == 1, "is_complete"] == 1).all())
    # completion is terminal: the last submission kept for a completed pid IS the
    # completing one, and the stray calls after it are counted, never aggregated.
    ok("a completed pid's current callcode is 1",
       (s.loc[done, "current_callcode"].astype(str).str.strip() == "1").all())
    ok("recontacted_after_complete == (calls_after_complete > 0)",
       (s["recontacted_after_complete"] == (s["calls_after_complete"] > 0).astype(int)).all())
    ok("calls_after_complete is 0 for pids that never completed",
       (s.loc[~done, "calls_after_complete"] == 0).all())

    su = s["current_status"].astype(str).str.upper()
    # EVER CALLED means attempted at least once - not "has a submission".
    ok("ever_attempted == (total_attempts >= 1)",
       (s["ever_attempted"] == (s["total_attempts"] >= 1).astype(int)).all())
    ok("a 'Not assigned' pid carries no current state",
       (s.loc[s["case_state"] == "Not assigned", "current_callcode"]
         .astype(str).str.strip() == "").all())
    # Not assigned => never called, but NOT the converse: a supervisor closure
    # with no call is Archived and never-called at the same time.
    ok("'Not assigned' implies never attempted",
       (s.loc[s["case_state"] == "Not assigned", "ever_attempted"] == 0).all())
    ok("case_state 'Archived' iff INACTIVE",
       ((s["case_state"] == "Archived") == (su == "INACTIVE")).all())

    at = s["attrited_a"] == 1
    # NB: not "and called" - a supervisor can close a pid nobody ever dialled, and
    # that is still a resolved case that did not complete.
    ok("attrited_a => INACTIVE, not complete, eligible",
       ((su[at] == "INACTIVE") & (s.loc[at, "is_complete"] == 0)
        & (s.loc[at, "ineligible_type1"] == 0)).all())
    ok("attrited_b is a subset of attrited_a", (s["attrited_b"] <= s["attrited_a"]).all())
    ok("ever_picked_up == (times_pickedup>0)",
       (s["ever_picked_up"] == (s["times_pickedup"] > 0).astype(int)).all())
    ok("reason counts are non-negative",
       (s[["times_refused", "times_dropped", "times_rescheduled", "times_wrongnumber",
           "times_noanswer", "times_off", "times_incorrect"]] >= 0).all().all())


def check_review_rules(fails):
    """Supervisor review (review.py): each action has the agreed effect.
    Built from a tiny hand-made frame, so it runs without any data file."""
    import warnings
    warnings.filterwarnings("ignore", message="No runtime found")
    from review import apply_decisions, clean_log, COLUMNS

    def sub(pid, t, cc, key, **kw):
        return dict(pid=pid, endtime=f"2026-11-0{t}T10:00:00.000Z", callcode=cc,
                    KEY=key, enum_name="E", survey_type="Long Survey", **kw)
    att = pd.DataFrame([
        sub("A", 1, "2_NA", "a1"), sub("A", 2, "0_WN", "a2"),      # confirm
        sub("B", 1, "2_SC", "b1", callback_due="2026-11-05 09:00"),
        sub("B", 2, "0_IN", "b2"),                                  # send back
        sub("C", 1, "1", "c1"),                                     # wrong complete
        sub("D", 1, "4_D", "d1"),                                   # close open case
        sub("E", 1, "2_NA", "e1"), sub("E", 2, "0_R", "e2"),        # unvalidated
    ])
    dec = clean_log(pd.DataFrame([dict(zip(COLUMNS, r)) for r in [
        ("2026-11-03 08:00:00", "S", "A", "validation", "confirmed", "0_WN", "", "a2"),
        ("2026-11-03 08:01:00", "S", "B", "validation", "sent_back", "", "go on", "b2"),
        ("2026-11-03 08:02:00", "S", "C", "validation", "corrected", "0_R", "x", "c1"),
        ("2026-11-03 08:03:00", "S", "D", "decision", "closed", "0_NA", "y", "d1"),
    ]]))
    # enumerators keep calling A and E after the review
    late = pd.DataFrame([sub("A", 4, "2_NA", "a4"), sub("E", 4, "2_NA", "e4")])
    a1 = apply_decisions(pd.concat([att, late], ignore_index=True), dec)
    s = summarize(frame_from_attempts(a1), a1).set_index("pid")

    def ok(name, cond):
        if not bool(cond):
            fails.append(f"[review rules] {name}")
    ok("confirmed closure is final (later call ignored, flagged)",
       s.at["A", "current_callcode"] == "0_WN" and s.at["A", "recontacted_after_close"] == 1)
    ok("sent back returns to the last open state", s.at["B", "current_callcode"] == "2_SC")
    ok("sent back keeps the callback time", s.at["B", "callback_due"] == "2026-11-05 09:00")
    # B's own 2_SC is a contact (a reschedule needs a conversation); the
    # supervisor's re-open row, which copies that 2_SC, must not add another.
    ok("a supervisor row is not a contact or an attempt",
       s.at["B", "total_attempts"] == 2 and s.at["B", "times_pickedup"] == 1)
    ok("corrected complete -> 0_ code, no longer complete",
       s.at["C", "current_callcode"] == "0_R" and s.at["C", "is_complete"] == 0)
    ok("closed decision closes the case", s.at["D", "current_callcode"] == "0_NA")
    ok("unvalidated closure reopens on a later call", s.at["E", "current_callcode"] == "2_NA")
    ok("clean_log drops unknown actions",
       len(clean_log(pd.DataFrame([dict(zip(COLUMNS, ["t", "S", "X", "decision",
                                                     "bogus", "", "", ""]))]))) == 0)


def check_enumerator_names(fails):
    """enumerators.py: every spelling becomes the official name; unknown names
    stay as typed; supervisor rows are not reported as unknown."""
    import warnings
    warnings.filterwarnings("ignore", message="No runtime found")
    from enumerators import alias_map, apply_names, unknown_names
    roster = pd.DataFrame({"name": ["Issa Adams Kamara", "Mohammed Tunis"],
                           "also_typed_as": ["Issa Adams; Issa Adsms", "Mohamed Tunis"]})
    amap = alias_map(roster)
    subs = pd.DataFrame({"enum_name": ["Issa Adams", "ISSA ADAMS", "Issa Adsms",
                                       "issa adams kamara", "Mohamed  Tunis", "Someone Else",
                                       "Supervisor"],
                         "is_supervisor_closure": ["0", "0", "0", "0", "0", "0", "1"]})
    got = apply_names(subs, amap)["enum_name"].tolist()
    want = ["Issa Adams Kamara"] * 4 + ["Mohammed Tunis", "Someone Else", "Supervisor"]
    if got != want:
        fails.append(f"[enumerator names] merged to {got}")
    from enumerators import supervisors
    sup = pd.DataFrame({"name": ["A", "B", "C", "D"], "supervisor": ["1", "", "yes", "0"]})
    if supervisors(sup) != ["A", "C"]:
        fails.append(f"[enumerator names] supervisors read as {supervisors(sup)}")
    if unknown_names(apply_names(subs, amap), amap) != {"Someone Else": 1}:
        fails.append("[enumerator names] unknown names should be just 'Someone Else'")


def check_assignments(fails):
    """assign.py: first assignment per pid; late / unassigned / other-caller
    checks; out-of-order detection within one call list."""
    import warnings
    warnings.filterwarnings("ignore", message="No runtime found")
    import assign
    from review import COLUMNS

    def row(t, pid, to, reason=""):
        return dict(zip(COLUMNS, [t, "Sup", pid, "assignment", "assigned", "", reason, "", to]))
    dec = pd.DataFrame([row("2026-11-14 08:00:00", "A", "Enum 1"),
                        row("2026-11-14 08:00:00", "B", "Enum 2"),
                        row("2026-11-14 08:00:00", "C", "Enum 3"),
                        row("2026-11-14 09:00:00", "A", "Enum 9")])   # a later one is ignored
    asg = assign.assignments(dec)
    ok = lambda name, cond: None if cond else fails.append(f"[assignments] {name}")
    ok("first assignment kept", asg.set_index("pid").at["A", "assigned_to"] == "Enum 1")
    subs = pd.DataFrame({
        "pid": ["A", "C", "D", "E"],
        "endtime": ["2026-11-14T08:10:00.000Z", "2026-11-14T08:12:00.000Z",
                    "2026-11-14T08:20:00.000Z", "2026-11-14T07:00:00.000Z"],
        "enum_name": ["Enum 1", "Enum 7", "Enum 4", "Enum 5"]})
    roster = pd.DataFrame({"pid": list("ABCDE")})
    c = assign.checks(roster, subs, asg, now=pd.Timestamp("2026-11-14 08:45"))
    ok("B late (assigned 45 min ago, never called)", list(c["late"]["pid"]) == ["B"])
    ok("C called by someone else", list(c["other"]["pid"]) == ["C"])
    ok("D called without assignment, E (before go-live) not",
       list(c["unassigned"]["pid"]) == ["D"])
    # F: closed by a supervisor with no call (Archived); G: typed " g " on the
    # call form; H: not on the roster. None of them is waiting.
    dec2 = pd.concat([dec, pd.DataFrame([row("2026-11-14 08:00:00", p, "Enum 1") for p in "FGH"])])
    subs2 = pd.concat([subs, pd.DataFrame({"pid": [" g "], "endtime": ["2026-11-14T08:30:00.000Z"],
                                           "enum_name": ["Enum 1"]})])
    roster2 = pd.DataFrame({"pid": list("ABCDEFG"), "eligible_to_call": 1,
                            "case_state": ["Active", "Not assigned", "Active", "Active", "Active",
                                           "Archived", "Active"]})
    c2 = assign.checks(roster2, subs2, assign.assignments(dec2), now=pd.Timestamp("2026-11-14 08:45"))
    ok("only B waits: closed, typed-differently and off-roster pids do not",
       list(c2["late"]["pid"]) == ["B"])
    # out of order: list 06/11 day 4, #1 waiting, ticking #3 skips it; #2 is assigned
    r = pd.DataFrame({"pid": ["p1", "p2", "p3"], "date_recruited": "06/11/2026",
                      "assigned_list": "4", "call_order": ["1", "2", "3"],
                      "case_state": "Not assigned"})
    gaps = assign.out_of_order(["p3"], r, {"p2"})
    ok("ticking #3 while #1 waits is out of order", list(gaps) == ["p3"] and "p1" in gaps["p3"][0])
    ok("ticking #1 is in order", assign.out_of_order(["p1"], r, {"p2"}) == {})
    # undoing an assignment
    from review import clean_log as _cl, COLUMNS as _C
    _d = lambda rows: _cl(pd.DataFrame([dict(zip(_C, r + ("",))) for r in rows]))
    a1 = ("2026-11-16 08:00:00", "S", "p1", "assignment", "assigned", "", "", "")
    un = ("2026-11-16 09:00:00", "S", "p1", "assignment", "unassigned", "", "wrong list", "")
    a2 = ("2026-11-16 10:00:00", "S", "p1", "assignment", "assigned", "", "", "")
    ok("an undo takes the pid off the assigned list", assign.assignments(_d([a1, un])).empty)
    ok("assigned again after the undo counts, from the new time",
       str(assign.assignments(_d([a1, un, a2]))["assigned_at"].iloc[0])[:16] == "2026-11-16 10:00")


def check_decision_list_info(fails):
    """review.py: every saved decision carries the pid's list and call order."""
    import warnings
    warnings.filterwarnings("ignore", message="No runtime found")
    import review
    ok = lambda name, cond: None if cond else fails.append(f"[decisions list] {name}")
    review.set_pid_info(pd.DataFrame({"pid": ["FM1", "FM2"], "assigned_list": ["12Nov-D4", None],
                                      "call_order": [7.0, None]}))
    r = review.with_list_info({"pid": " FM1 ", "sup_type": "assignment"})
    ok("list and order filled", r["assigned_list"] == "12Nov-D4" and r["call_order"] == "7")
    ok("unknown pid left blank", review.with_list_info({"pid": "X"})["call_order"] == "")
    ok("blank roster values stay blank", review.with_list_info({"pid": "FM2"})["assigned_list"] == "")
    ok("columns at the end of the log",
       review.COLUMNS[9:11] == ["assigned_list", "call_order"] and review.COLUMNS[8] == "assigned_to"
       and review.COLUMNS[-1] == "old_pid")
    review.set_pid_info(pd.DataFrame({"pid": []}))


def check_form_labels(fails):
    """form_labels.py: coded answers shown as labels; completing interview length."""
    from form_labels import label_answers, completion_duration
    ok = lambda name, cond: None if cond else fails.append(f"[form labels] {name}")
    d = label_answers(pd.DataFrame({"qc3_underst": ["2", "2.0", "", "9"],
                                    "qc6_difficult": ["2 3", "-55", "1", None],
                                    "partial_end_survey": ["1", "0", "2", ""]}))
    ok("single choice labelled", list(d["qc3_underst"]) == ["Good", "Good", "", "9"])
    ok("multiple choice labelled", d["qc6_difficult"].iloc[0] == "Noise · Network"
       and d["qc6_difficult"].iloc[1] == "Other, specify" and d["qc6_difficult"].iloc[3] == "")
    ok("partial_end_survey labelled", d["partial_end_survey"].iloc[2].startswith("Completed ONLY"))
    subs = pd.DataFrame({
        "pid": ["A", "A", "B", "C"], "callcode": ["3_D", "1", "1", "2_NA"],
        "survey_type": "Long Survey", "duration": ["300", "1530", "", "40"],
        "starttime": ["2026-11-16T08:00:00.000Z"] * 2 + ["2026-11-16T09:00:00.000Z", ""],
        "endtime": ["2026-11-16T08:05:00.000Z", "2026-11-16T08:30:00.000Z",
                    "2026-11-16T09:20:00.000Z", ""]})
    dur = completion_duration(subs).set_index("pid")["duration_min"]
    ok("duration of the completing form, in minutes", dur["A"] == 25.5)
    ok("blank duration: end - start", dur["B"] == 20.0)
    ok("no complete, no duration", "C" not in dur.index)


def check_new_round_tabs(fails):
    """data_io.py: a new spreadsheet's tabs are recognised by their columns;
    listed old-round tabs stay flagged."""
    import warnings
    warnings.filterwarnings("ignore", message="No runtime found")
    from data_io import recognise_tab, _tab_of, UNRECOGNISED
    ok = lambda name, cond: None if cond else fails.append(f"[new round tabs] {name}")
    roster = pd.DataFrame(columns=["pid", "phone_sample_status", "assigned_list"])
    calls = pd.DataFrame(columns=["pid", "callcode", "KEY"])
    new_link = "https://docs.google.com/spreadsheets/d/abc/edit#gid=123456"
    tab, _ = _tab_of(new_link)
    ok("an unknown gid is unrecognised at first", tab == UNRECOGNISED)
    ok("a roster-shaped tab is data_entry", recognise_tab(tab, roster, "data_entry") == "data_entry")
    ok("a call-form tab is phone_survey", recognise_tab(tab, calls, "phone_survey") == "phone_survey")
    ok("a call-form tab is not taken for the roster",
       recognise_tab(tab, calls, "data_entry") == UNRECOGNISED)
    old, _ = _tab_of("https://docs.google.com/spreadsheets/d/x/edit#gid=342765187")
    ok("the November roster is flagged as old",
       recognise_tab(old, roster, "data_entry") != "data_entry")


def check_form_sent(fails):
    import review as rv
    ok = lambda name, cond: None if cond else fails.append(f"[form sent] {name}")
    iso = lambda s: f"2026-12-{s}:00.000Z"
    subs = pd.DataFrame([dict(pid=p, starttime=iso(a), endtime=iso(b), SubmissionDate=iso(b),
                              survey_type=t, callcode=c) for p, a, b, t, c in [
        ("SENT", "16T15:00", "18T16:00", "Long Survey", "3_SC"),
        ("HELD", "16T15:00", "18T16:00", "Communications form", "4_NA"),
        ("NEWCALL", "18T15:50", "18T16:00", "Long Survey", "2_NA"),
        ("BEFORE", "16T15:00", "17T16:00", "Long Survey", "3_D"),
        ("KEPT", "16T15:00", "18T16:00", "Long Survey", "3_D"),
        ("NOORDER", "16T15:00", "18T16:00", "Long Survey", "3_D")]])
    rows = [["2026-12-18 15:44:00", "S", p, "decision", "send_form", "", "send"]
            for p in ("SENT", "HELD", "NEWCALL", "BEFORE", "KEPT")]
    rows += [["2026-12-18 16:30:00", "S", "KEPT", "decision", "keep_trying", "", "call again"],
             ["2026-12-18 16:31:00", "S", "SENT", "followup", "actioned", "", ""]]
    d = pd.DataFrame([dict(zip(rv.COLUMNS, r)) for r in rows], columns=rv.COLUMNS).fillna("")
    got = rv.form_sent(d, subs)
    ok(f"only the saved form sent after the order, not kept ACTIVE since: {got}", got == {"SENT"})
    ok("empty log", rv.form_sent(rv.empty_log(), subs) == set())


def check_pid_fix(fails):
    import review as rv
    ok = lambda name, cond: None if cond else fails.append(f"[pid fix] {name}")
    subs = pd.DataFrame({"pid": ["X", "X", "Y"], "KEY": ["k1", "k2", "k3"],
                         "callcode": ["2_NA", "1", "2_OF"],
                         "endtime": ["2026-12-15T09:00:00.000Z", "2026-12-15T10:00:00.000Z",
                                     "2026-12-15T11:00:00.000Z"]})
    def log(*rows):
        return pd.DataFrame([dict(zip(rv.COLUMNS, r)) for r in rows]).fillna("")
    d = log(["2026-12-16 08:00:00", "Mercè", "Y", "pid_fix", "moved", "", "number matches Y",
             "k2", "", "", "", "X"])
    out = rv.apply_pid_fixes(subs, d)
    ok("the one submission moves", list(out["pid"]) == ["X", "Y", "Y"])
    ok("saved-as pid kept", out.loc[1, "pid_saved_as"] == "X" and out.loc[0, "pid_saved_as"] == "")
    ok("survives the log cleaning", len(rv.clean_log(d)) == 1)
    back = log(["2026-12-16 08:00:00", "Mercè", "Y", "pid_fix", "moved", "", "a", "k2", "", "", "", "X"],
               ["2026-12-16 09:00:00", "Mercè", "X", "pid_fix", "moved", "", "undo", "k2", "", "", "", "Y"])
    ok("newest entry wins (moved back)", list(rv.apply_pid_fixes(subs, back)["pid"]) == ["X", "X", "Y"])
    ok("no fixes: unchanged", rv.apply_pid_fixes(subs, log()).equals(subs) if len(log()) else True)
    fx = rv.pid_fixes(d)
    ok("corrections list", fx[["key", "old_pid", "new_pid"]].values.tolist() == [["k2", "X", "Y"]])


def check_put_back(fails):
    import assign
    ok = lambda name, cond: None if cond else fails.append(f"[put back] {name}")
    d = pd.DataFrame({"sup_time": ["2026-12-15 09:00:05", "2026-12-15 11:40:00", "2026-12-15 09:10:00",
                                   "2026-12-15 09:20:00", "2026-12-15 09:30:00"],
                      "sup_by": ["John", "Mercè", "John", "Mercè", "John"],
                      "pid": ["A", "A", "B", "B", "B"], "sup_type": "assignment",
                      "sup_action": ["assigned", "unassigned", "assigned", "unassigned", "assigned"],
                      "sup_comment": ["", "called another case", "", "", ""]})
    pb = assign.put_back(d)
    ok("undone and not handed out again", list(pb["pid"]) == ["A"])
    ok("note says when, who and why", pb["note"].iloc[0] == "↩ put back 15 Dec 11:40 by Mercè: called another case")
    ok("re-assigned after the undo: not put back", "B" not in set(pb["pid"]))
    ok("no log: nothing", assign.put_back(pd.DataFrame()).empty)


def check_backups(fails):
    import datetime as dt
    import attendance as at
    ok = lambda name, cond: None if cond else fails.append(f"[back-ups] {name}")
    raw = pd.DataFrame({"date": ["2026-12-12"] * 4, "enumerator": ["Ann", "Ann", "Bo", "Cy"],
                        "team": "A1", "shift_start": "7:00", "shift_end": "14:00",
                        "list": ["08Dec-D4", "07Dec-D5", "08Dec-D4", "08Dec-D4"],
                        "Back Up": ["1", "", "", "1"]})      # the back-up row may come first
    day = dt.date(2026, 12, 12)
    sch = at.clean_schedule(raw, {})
    s = sch.set_index("enumerator")
    ok("one row per person, own list kept", len(sch) == 3 and s.at["Ann", "list"] == "07Dec-D5"
       and s.at["Ann", "backup"] == "08Dec-D4" and s.at["Bo", "backup"] == "")
    ok("only a back-up: no own list", s.at["Cy", "list"] == "" and s.at["Cy", "backup"] == "08Dec-D4")
    txt = at.clean_schedule(pd.DataFrame({
        "date": ["2026-12-11"] * 5, "enumerator": ["Ann", "Bo", "Cy", "Di", "Ed"],
        "list": ["07Dec-D4"] * 5,
        "Back Up": ["Backup for 7 Dec D5, 8 Dec D4", "Swapped with Umu", "08dec-d4", "7 Dec D4, 08Dec-D4", ""],
        "": ["Backup for 4 Dec D5 ", "", "", "", "took 04Dec-D5 cases"]}), {}).set_index("enumerator")
    ok("lists named in the column", txt["backup"].to_dict() ==
       {"Ann": "07Dec-D5, 08Dec-D4, 04Dec-D5", "Bo": "", "Cy": "08Dec-D4", "Di": "08Dec-D4", "Ed": ""})
    ok("naming back-up lists keeps the own list", txt["list"].eq("07Dec-D4").all())
    ok("no Back Up column: as before",
       at.clean_schedule(raw.iloc[1:3].drop(columns="Back Up"), {})["backup"].eq("").all())
    chk = at.clean_checkins(pd.DataFrame(), {})
    calls = pd.DataFrame({"enumerator": ["Ann", "Ann", "Bo"], "pid": ["p1", "p2", "p2"],
                          "time": "", "callcode": "", "list": "", "list_key": ""})
    t = at.day_table(day, sch, chk, calls).set_index("enumerator")
    ok("day table shows the back-up list", t.at["Ann", "backup_list"] == "08Dec-D4")
    w = at.lists_worked(day, sch, calls, None, {"p1": "8Dec-D4", "p2": "7Dec-D5"})
    w = w.set_index(["enumerator", "list"])["on_plan"]
    ok("a back-up list is on plan", bool(w[("Ann", "8Dec-D4")]) and bool(w[("Ann", "7Dec-D5")])
       and not w[("Bo", "7Dec-D5")])
    n = at.on_now(sch, chk, pd.Timestamp("2026-12-12 09:00"))
    ok("on now: own list, plus a back-up row",
       sorted(zip(n["enumerator"], n["list"], n["backup"])) ==
       [("Ann", "07Dec-D5", False), ("Ann", "08Dec-D4", True), ("Bo", "08Dec-D4", False),
        ("Cy", "08Dec-D4", True)])


def check_list_windows(fails):
    import datetime as dt
    from calllist import list_windows, list_status
    ok = lambda name, cond: None if cond else fails.append(f"[list windows] {name}")
    r = pd.DataFrame({"pid": ["a", "b", "c"], "assigned_list": ["4Dec-D5", "4Dec-D5", "7Dec-D4"],
                      "first_call_date": ["2026-12-09", "2026-12-09", "2026-12-11"],
                      "last_call_day": ["2026-12-11", "2026-12-11", "2026-12-13"]})
    w = list_windows(r).set_index("assigned_list")
    ok("one row per list", len(w) == 2 and w.at["4Dec-D5", "last"] == dt.date(2026, 12, 11))
    t = dt.date(2026, 12, 11)
    ok("last day", list_status(w.at["4Dec-D5", "first"], w.at["4Dec-D5", "last"], t) == "last day")
    ok("active", list_status(w.at["7Dec-D4", "first"], w.at["7Dec-D4", "last"], t) == "active")
    ok("ended", list_status(dt.date(2026, 12, 7), dt.date(2026, 12, 9), t) == "ended")
    ok("not started", list_status(dt.date(2026, 12, 12), dt.date(2026, 12, 14), t) == "not started")


def check_list_dates(fails):
    """calllist.py: a list's call days when date_recruited is blank, and
    list names written 04Dec-04."""
    import datetime as dt
    from calllist import active_lists, assigned_list_number
    ok = lambda name, cond: None if cond else fails.append(f"[list dates] {name}")
    r = pd.DataFrame({"pid": list("abcd"), "date_recruited": ["", "", "", "garbage"],
                      "assigned_list": ["03Dec-D5", "04Dec-D4", "03Dec-D4", "05Dec-04"]})
    ok("blank date_recruited: the date in the list name is used",
       active_lists(r, dt.date(2026, 12, 8)) == ["03Dec-D4", "03Dec-D5", "04Dec-D4"])
    ok("05Dec-04 is day 4", list(assigned_list_number(pd.Series(["05Dec-04", "03Nov-D4"]))) == ["4", "4"])
    ok("05Dec-04 is called from 9 Dec", "05Dec-04" in active_lists(r, dt.date(2026, 12, 9)))

def check_fix_seen(fails):
    """review.py: To fix items marked seen are remembered by check, pid and
    event time; a new event on the same pid is a new item."""
    import warnings
    warnings.filterwarnings("ignore", message="No runtime found")
    from review import acknowledged, fix_key, clean_log, COLUMNS, notes_by_pid, decided_open
    ok = lambda name, cond: None if cond else fails.append(f"[fix seen] {name}")
    k = fix_key("after_complete", " FM1 ", "2026-12-08 10:00")
    d = clean_log(pd.DataFrame([dict(zip(COLUMNS, ["2026-12-08 11:00:00", "Sup", "FM1", "ack", "seen",
                                                   "", "Called again after completing", k, "", "", ""]))]))
    ok("the seen row is kept by the log", len(d) == 1)
    ok("it is read back", k in acknowledged(d))
    ok("a later call on the same pid is a new item",
       fix_key("after_complete", "FM1", "2026-12-08 15:00") not in acknowledged(d))
    ok("seen is paperwork: no note, no decision", notes_by_pid(d) == {} and decided_open(d) == set())

def check_reopen(fails):
    """review.py: a validated (final) closure that is reopened goes back to its
    last open state, is listed as reactivated until the next call, and needs
    validating again if closed afterwards."""
    import warnings
    warnings.filterwarnings("ignore", message="No runtime found")
    from review import (apply_decisions, clean_log, COLUMNS, reactivated, validated_pids)

    def sub(pid, t, cc, key):
        return dict(pid=pid, endtime=f"2026-11-0{t}T10:00:00.000Z", callcode=cc, KEY=key,
                    enum_name="E", survey_type="Long Survey")
    att = pd.DataFrame([sub("A", 1, "2_SC", "a1"), sub("A", 2, "0_WN", "a2")])

    def dec(rows):
        return clean_log(pd.DataFrame([dict(zip(COLUMNS, r + ("",))) for r in rows]))
    d = dec([("2026-11-03 08:00:00", "S", "A", "validation", "confirmed", "0_WN", "", "a2"),
             ("2026-11-04 08:00:00", "S", "A", "decision", "reopened", "", "try again", "a2")])
    ok = lambda name, cond: None if cond else fails.append(f"[reopen] {name}")
    s = summarize(frame_from_attempts(apply_decisions(att, d)), apply_decisions(att, d)).set_index("pid")
    ok("reopened final closure is open again", s.at["A", "current_callcode"] == "2_SC")
    now = pd.Timestamp("2026-11-04 09:00")
    r = reactivated(d, apply_decisions(att, d), now)
    ok("listed as reactivated, 60 min waiting",
       list(r["pid"]) == ["A"] and int(r["minutes"].iloc[0]) == 60)
    ok("reopen cancels the earlier validation", "A" not in validated_pids(d))
    called = pd.concat([att, pd.DataFrame([sub("A", 5, "2_NA", "a5")])], ignore_index=True)
    ok("a call afterwards takes it off the list",
       reactivated(d, apply_decisions(called, d), now).empty)
    # ACTIVE on an open case (keep trying): listed, but no extra row added
    o = pd.DataFrame([sub("B", 1, "2_NA", "b1")])
    k = dec([("2026-11-04 08:00:00", "S", "B", "decision", "keep_trying", "", "evening", "b1")])
    ok("keep trying adds no row", len(apply_decisions(o, k)) == 1)
    ok("keep trying is listed in To be revised", list(reactivated(k, o, now)["pid"]) == ["B"])
    # 📤 send the saved form (from To be resumed): listed in To be revised with
    # its action, no extra row, and the form coming in takes it off
    sf = dec([("2026-11-04 08:00:00", "Merce", "B", "decision", "send_form", "", "send it", "b1")])
    r = reactivated(sf, o, now)
    ok("send form adds no row", len(apply_decisions(o, sf)) == 1)
    ok("send form is listed in To be revised",
       list(r["pid"]) == ["B"] and r["sup_action"].iloc[0] == "send_form")
    sent = pd.concat([o, pd.DataFrame([sub("B", 5, "4_D", "b5")])], ignore_index=True)
    ok("the form coming in takes it off", reactivated(sf, sent, now).empty)

    # 📄 Everything else in Supervisor review: every called pid not waiting
    # for validation, by kind, and the corrections it can save.
    import warnings
    warnings.filterwarnings("ignore", message="No runtime found")
    import review_tab as rt
    from review import status_keys
    ev = pd.DataFrame([sub("C", 1, "1", "c1"), sub("F", 1, "0_WN", "f1"),
                       sub("O", 1, "2_NA", "o1"), sub("V", 1, "0_R", "v1")])
    dv = dec([("2026-11-03 08:00:00", "S", "F", "validation", "confirmed", "0_WN", "", "f1")])
    sv = summarize(frame_from_attempts(apply_decisions(ev, dv)), apply_decisions(ev, dv))
    oc = pd.DataFrame({"pid": ["O"], "action_bucket": ["Keep calling"], "resume_queue": [0]})
    tk = rt.to_validate(sv, oc, dv, status_keys(ev)).set_index("pid")
    if "O" not in tk.index or tk.at["O", "why"] != rt.TO_REVIEW + " (keep calling)":
        fails.append("[to validate] a keep-calling pid sits with To be reviewed")
    oc = oc.assign(action_bucket="Callback")
    todo = rt.to_validate(sv, oc, dv, status_keys(ev))
    oth = rt.everything_else(sv, oc, todo, status_keys(ev), ev).set_index("pid")
    ok = lambda name, cond: None if cond else fails.append(f"[everything else] {name}")
    ok("unvalidated closure stays in To validate, not here",
       list(todo["pid"]) == ["V"] and "V" not in oth.index)
    ok("complete / final / open by kind",
       oth.at["C", "kind"] == "complete" and oth.at["F", "kind"] == "final"
       and oth.at["O", "kind"] == "open" and oth.at["O", "why"] == "⏰ To be followed up")
    fix = dec([("2026-11-03 08:00:00", "S", "C", "validation", "corrected", "0_IN", "wrong person", "c1"),
               ("2026-11-03 09:00:00", "S", "F", "validation", "corrected", "0_IN", "other code", "f1")])
    sf = summarize(frame_from_attempts(apply_decisions(ev, fix)), apply_decisions(ev, fix)).set_index("pid")
    ok("a corrected complete takes the 0_ code", sf.at["C", "current_callcode"] == "0_IN")
    ok("a corrected final closure takes the new code", sf.at["F", "current_callcode"] == "0_IN")
    # Open cases (resume / hard to reach): a saved decision takes them off
    # To validate; before, keep trying left them there for good.
    oc2 = pd.DataFrame({"pid": ["O", "R"], "action_bucket": ["Review", "Resume"],
                        "resume_queue": [0, 1]})
    ok = lambda name, cond: None if cond else fails.append(f"[decided open] {name}")
    t0 = rt.to_validate(sv, oc2, dv, status_keys(ev))
    ok("undecided open cases are listed", {"O", "R"} <= set(t0["pid"]))
    kt = pd.concat([dv, dec([("2026-11-04 08:00:00", "S", "O", "decision", "keep_trying", "", "evenings", "o1"),
                             ("2026-11-04 08:05:00", "S", "R", "assignment", "assigned", "", "", "")])],
                   ignore_index=True)
    t1 = rt.to_validate(sv, oc2, kt, status_keys(ev))
    ok("keep trying takes it off the list", "O" not in set(t1["pid"]))
    ok("paperwork (an assignment) does not", "R" in set(t1["pid"]))
    ok("it is still editable in Everything else",
       "O" in set(rt.everything_else(sv, oc2, t1, status_keys(ev), ev)["pid"]))


def check_attendance(fails):
    """attendance.py: planned vs checked in vs the lists actually called."""
    import warnings
    warnings.filterwarnings("ignore", message="No runtime found")
    import datetime as dt
    import attendance as at
    from enumerators import alias_map
    ok = lambda name, cond: None if cond else fails.append(f"[attendance] {name}")
    ok("a name typed without its last part matches", at._name_score("Issa Adams", "Issa Adams Kamara") > 0
       and at._name_score("Issa Kamara", "Issa Adams Kamara") == 0)
    ok("list spellings meet", at.list_key("12 Nov D4") == at.list_key("12Nov-D4")
       == at.list_key("12nov-d4") and at.list_key("03Nov-D5") == at.list_key("3Nov-D5"))
    roster = pd.DataFrame({"name": ["Salieu Nabay", "Ann B", "Cy D", "Di E"],
                           "also_typed_as": ["Sallieu Nabay", "", "", ""], "supervisor": ""})
    amap = alias_map(roster)
    sch = at.clean_schedule(pd.DataFrame({
        "date": ["2026-11-16"] * 3, "enumerator": ["Salieu Nabay", "Ann B", "Cy D"],
        "team": "A1", "shift_start": ["14:00", "7:00", "7:00"], "shift_end": ["21:00", "14:00", "14:00"],
        "list": ["12Nov-D4", "12Nov-D4", "12Nov-D5"]}), amap)
    chk = at.clean_checkins(pd.DataFrame({
        "today": ["16-Nov-2026", "16-Nov-2026", "16-Nov-2026"],
        "starttime": ["2026-11-16T13:50:00.000+00", "2026-11-16T07:40:00.000+00", "2026-11-16T09:00:00.000+00"],
        "enum_name": ["Sallieu Nabay", "Ann B", "Di E"],
        "sod_arrival_hhmm": ["13:50", "07:40", "09:00"], "sod_late_min": ["", "40", ""],
        "sod_shift_lab": ["14:00-21:00", "7:00-14:00", "7:00-14:00"]}), amap)
    day = dt.date(2026, 11, 16)
    subs = pd.DataFrame({
        "enum_name": ["Salieu Nabay", "Salieu Nabay", "Cy D", "Ann B"],
        "pid": ["p1", "p9", "p5", "p1"], "callcode": "2_NA",
        "endtime": ["2026-11-16T15:00:00.000Z", "2026-11-16T15:10:00.000Z",
                    "2026-11-16T08:00:00.000Z", "2026-11-15T08:00:00.000Z"]})
    pid_list = pd.Series({"p1": "12Nov-D4", "p9": "13Nov-D5", "p5": "12Nov-D5"})
    calls = at.calls_of_day(subs, day, pid_list)
    ok("only that day's calls", len(calls) == 3)
    t = at.day_table(day, sch, chk, calls, known=set(amap.values())).set_index("enumerator")
    ok("check-in spelling matched to the schedule", t.at["Salieu Nabay", "checked_in"] == "✅")
    ok("attendance only: no other-list flag or columns",
       "another list" not in " ".join(t["flag"]) and "other_list" not in t.columns
       and t.at["Salieu Nabay", "calls"] == 2)
    ok("calling without check-in", "Calling without check-in" in t.at["Cy D", "flag"])
    ok("late flagged", "Late 40" in t.at["Ann B", "flag"] and "No check-in" not in t.at["Ann B", "flag"])
    ok("checked in but not planned", "Not on the schedule" in t.at["Di E", "flag"])
    off = at.off_list_calls(t.reset_index(), calls)
    ok("off-list call listed", list(off["pid"]) == ["p9"])
    a = at.assignment(t.reset_index())
    d4 = a[a["list"] == "12Nov-D4"]
    ok("assignment groups by shift and list", len(a) == 3 and set(d4["checked_in"]) == {"1/1"})
    ok("assignment shows only in / not in", "🟠" not in " ".join(a["people"]))
    # before the shift starts: ⏳ waiting, not 🔴 missing
    w = at.day_table(day, sch, chk.iloc[0:0], calls.iloc[0:0],
                     now=pd.Timestamp("2026-11-16 10:00")).set_index("enumerator")
    ok("afternoon shift not started -> waiting", w.at["Salieu Nabay", "flag"].startswith("⏳ Shift starts 14:00"))
    ok("morning shift started, no check-in -> red", w.at["Ann B", "flag"].startswith("🔴 No check-in"))
    w = at.day_table(day, sch, chk.iloc[0:0], calls.iloc[0:0],
                     now=pd.Timestamp("2026-11-17 10:00")).set_index("enumerator")
    ok("a past day is never waiting", w.at["Salieu Nabay", "flag"].startswith("🔴"))

    # start_end_day_nov2026 as SurveyCTO writes it to the Sheet: blank
    # calculates must not drop a check-in.
    new = at.clean_checkins(pd.DataFrame({
        "starttime": ["Nov 16, 2026 7:32:10 AM", "Nov 16, 2026 7:48:00 AM", "Nov 16, 2026 7:59:00 AM",
                      "Nov 16, 2026 2:01:00 PM", "Nov 16, 2026 10:12:00 AM"],
        "today": ["Nov 16, 2026", "", "Nov 16, 2026", "Nov 16, 2026", "Nov 16, 2026"],
        "form_part": ["start", "start", "start", "end", "start"],
        "enum_name": ["Ann B", "Cy D", "Other", "Ann B", "Ann B"],
        "enum_oth": ["", "", "Di E", "", ""],
        "sod_arrival": ["7:30:00 AM", "", "7:58:00 AM", "", "10:10:00 AM"],
        "sod_arrival_hhmm": ["07:30", "", "", "", ""],
        "tablet_name": ["T03", "T07", "T11", "", "T03"],
        "eod_time": ["", "", "", "2:00 PM", ""]}), amap).set_index("enumerator")
    ok("new form: blank date and arrival fall back to starttime",
       new.at["Cy D", "arrived"] == "07:48" and new.at["Cy D", "date"] == day)
    ok("new form: an Other name is read from enum_oth", new.at["Di E", "arrived"] == "07:58")
    ok("new form: first arrival kept, end of day joined",
       new.at["Ann B", "arrived"] == "07:30" and new.at["Ann B", "left"] == "14:00")
    ok("new form: tablet read", new.at["Cy D", "tablet"] == "T07")

    # A close spelling on the form joins the planned person, and says so.
    sch2 = at.clean_schedule(pd.DataFrame({
        "date": "2026-11-16", "enumerator": ["Freda Rose Psongo", "Mohammed Tunis", "Salieu Nabay"],
        "team": "A1", "shift_start": "7:00", "shift_end": "14:00", "list": "12Nov-D4"}), {})
    chk2 = at.clean_checkins(pd.DataFrame({
        "today": "2026-11-16", "starttime": "2026-11-16T07:30:00.000Z",
        "enum_name": ["Freda R psongo", "Mohamed Tunis", "Alieu Nabay"],
        "sod_arrival_hhmm": "07:30"}), {})
    calls2 = pd.DataFrame({"enumerator": ["Mohamed Tunis"], "pid": ["p1"], "time": "08:00",
                           "callcode": "2_NA", "list": "12Nov-D4", "list_key": at.list_key("12Nov-D4")})
    c2, k2, typed = at.align_names(day, sch2, chk2, calls2)
    t2 = at.day_table(day, sch2, c2, k2, typed=typed).set_index("enumerator")
    ok("close spellings join the planned person",
       t2.at["Freda Rose Psongo", "checked_in"] == "✅" and t2.at["Mohammed Tunis", "calls"] == 1
       and "also_typed_as" in t2.at["Freda Rose Psongo", "flag"])
    ok("a different first letter is not joined",
       t2.at["Salieu Nabay", "checked_in"] == "—" and "Alieu Nabay" in t2.index)

    # Start form typed exactly, end form typed another way: one row, both halves.
    chk3 = at.clean_checkins(pd.DataFrame({
        "today": "2026-11-16", "starttime": ["2026-11-16T07:30:00.000Z", "2026-11-16T14:05:00.000Z"],
        "enum_name": ["Freda Rose Psongo", "Freda R psongo"],
        "form_part": ["start", "end"], "sod_arrival_hhmm": ["07:30", ""],
        "eod_time": ["", "14:05"], "eod_balance": ["", "12"]}), {})
    c3, k3, typed3 = at.align_names(day, sch2, chk3, calls2.iloc[0:0])
    t3 = at.day_table(day, sch2, c3, k3, typed=typed3)
    fr = t3[t3["enumerator"] == "Freda Rose Psongo"]
    ok("start and end typed differently: one row with both",
       len(fr) == 1 and fr["arrived"].iloc[0] == "07:30" and fr["left"].iloc[0] == "14:05"
       and fr["balance_end"].iloc[0] == "12" and "Freda R psongo" not in set(t3["enumerator"]))


def check_lists_due(fails):
    """calllist.py: which list is due on which day, and how many are left."""
    import datetime as dt
    from calllist import first_call_date, lists_due
    ok = lambda name, cond: None if cond else fails.append(f"[lists due] {name}")
    r = pd.DataFrame({"pid": ["a", "b", "c", "d", "e"],
                      "date_recruited": ["12/11/2026", "12/11/2026", "12/11/2026", "13/11/2026", "01/11/2026"],
                      "assigned_list": ["12Nov-D4", "12Nov-D4", "12Nov-D5", "13Nov-D4", "4"]})
    fc = list(first_call_date(r))
    ok("12Nov-D4 is first called on 16 Nov", fc[0] == dt.date(2026, 11, 16))
    ok("12Nov-D5 on 17 Nov, 13Nov-D4 on 17 Nov", fc[2] == fc[3] == dt.date(2026, 11, 17))
    blank = pd.DataFrame({"pid": ["x"], "date_recruited": [""], "assigned_list": [""]})
    ok("no known list day: empty, no crash", lists_due(blank, dt.date(2026, 11, 19)).empty)
    d16 = lists_due(r, dt.date(2026, 11, 16))
    ok("on the 16th only 12Nov-D4, 2 left", list(d16["assigned_list"]) == ["12Nov-D4"] and int(d16["left"].iloc[0]) == 2)
    d17 = lists_due(r, dt.date(2026, 11, 17))
    ok("on the 17th: today's two lists, then 12Nov-D4 overdue",
       list(d17["assigned_list"]) == ["12Nov-D5", "13Nov-D4", "12Nov-D4"])
    ok("old lists are left out", "4" not in set(lists_due(r, dt.date(2026, 11, 17))["assigned_list"]))


def check_active_lists_and_done(fails):
    """calllist.active_lists (the filter's default) and review.actioned (the
    done tick in To be revised)."""
    import datetime as dt
    import warnings
    warnings.filterwarnings("ignore", message="No runtime found")
    from calllist import active_lists
    from review import actioned, clean_log, COLUMNS, reactivated, notes_by_pid
    ok = lambda name, cond: None if cond else fails.append(f"[active/done] {name}")
    r = pd.DataFrame({"pid": ["a", "b", "c"], "date_recruited": "12/11/2026",
                      "assigned_list": ["12Nov-D4", "12Nov-D5", ""],
                      "first_call_date": ["16Nov2026", "17Nov2026", ""],
                      "last_call_day": ["18Nov2026", "19Nov2026", ""]})
    ok("16 Nov: only 12Nov-D4", active_lists(r, dt.date(2026, 11, 16)) == ["12Nov-D4"])
    ok("18 Nov: both lists", active_lists(r, dt.date(2026, 11, 18)) == ["12Nov-D4", "12Nov-D5"])
    ok("20 Nov: none", active_lists(r, dt.date(2026, 11, 20)) == [])
    ok("without the sheet's dates: recruited + day number",
       active_lists(r.drop(columns=["first_call_date", "last_call_day"]), dt.date(2026, 11, 16)) == ["12Nov-D4"])

    def dec(rows):
        return clean_log(pd.DataFrame([dict(zip(COLUMNS, r + ("",))) for r in rows]))
    subs = pd.DataFrame([dict(pid="A", endtime="2026-11-01T10:00:00.000Z", callcode="2_SC",
                              KEY="a1", enum_name="E", survey_type="Long Survey")])
    d = dec([("2026-11-04 08:00:00", "S", "A", "decision", "reopened", "", "call evening", "a1"),
             ("2026-11-04 09:00:00", "Sup", "A", "followup", "actioned", "", "", "")])
    now = pd.Timestamp("2026-11-04 10:00")
    react = reactivated(d, subs, now)
    ok("a done tick keeps the case in To be revised", list(react["pid"]) == ["A"])
    ok("a done tick keeps the note", "call evening" in notes_by_pid(d).get("A", ""))
    ok("the tick is read back", actioned(d, react).get("A", ("",))[0] == "Sup")
    old = dec([("2026-11-03 09:00:00", "Sup", "A", "followup", "actioned", "", "", ""),
               ("2026-11-04 08:00:00", "S", "A", "decision", "reopened", "", "again", "a1")])
    ok("a tick from before a later reopen does not count",
       actioned(old, reactivated(old, subs, now)) == {})
    again = dec([("2026-11-04 08:00:00", "S", "A", "validation", "sent_back", "", "other number", "a1"),
                 ("2026-11-04 09:00:00", "Sup", "A", "followup", "actioned", "", "", ""),
                 ("2026-11-04 09:30:00", "S", "A", "decision", "keep_trying", "", "other number", "a1")])
    ok("saved ACTIVE again after the tick: the tick still counts",
       "A" in actioned(again, reactivated(again, subs, now)))
    closed_between = dec([("2026-11-04 08:00:00", "S", "A", "validation", "sent_back", "", "x", "a1"),
                          ("2026-11-04 09:00:00", "Sup", "A", "followup", "actioned", "", "", ""),
                          ("2026-11-04 09:10:00", "S", "A", "decision", "closed", "0_R", "refused", "a1"),
                          ("2026-11-04 09:30:00", "S", "A", "decision", "reopened", "", "retry", "a1")])
    ok("closed then reopened: a new instruction, the old tick does not count",
       actioned(closed_between, reactivated(closed_between, subs, now)) == {})
    # called before / after the tick
    from review import called_before_done
    sb = ("2026-11-04 08:00:00", "S", "A", "validation", "sent_back", "", "check number", "a1")
    tick = ("2026-11-04 09:00:00", "Sup", "A", "followup", "actioned", "", "", "")
    call_at = lambda h: pd.DataFrame([dict(pid="A", endtime=f"2026-11-04T{h}:30:00.000Z", callcode="2_NA",
                                           KEY=f"c{h}", enum_name="E", survey_type="Long Survey")])
    both = lambda h: pd.concat([subs, call_at(h)], ignore_index=True)
    ok("called before the tick is flagged", list(called_before_done(dec([sb, tick]), both("08"))["pid"]) == ["A"])
    ok("called after the tick is not", called_before_done(dec([sb, tick]), both("10")).empty)
    ok("called and never ticked is flagged", list(called_before_done(dec([sb]), both("10"))["pid"]) == ["A"])
    ok("not called yet is not flagged", called_before_done(dec([sb]), subs).empty)
    # Data Team closures to pass on, until ticked
    from review import closures_to_pass_on
    cl = ("2026-11-04 08:00:00", "S", "C", "decision", "closed", "0_D", "stop calling", "c1")
    cf = ("2026-11-04 08:00:00", "S", "F", "validation", "confirmed", "0_WN", "", "f1")
    rc = ("2026-11-05 08:00:00", "S", "C", "decision", "reopened", "", "again", "c1")
    tk = ("2026-11-04 09:00:00", "Sup", "C", "followup", "actioned", "", "", "")
    ok("a closure is listed, a plain confirmation is not",
       list(closures_to_pass_on(dec([cl, cf]))["pid"]) == ["C"])
    ok("reopening it takes it off", closures_to_pass_on(dec([cl, rc])).empty)
    ok("its done tick is read", "C" in actioned(dec([cl, tk]), closures_to_pass_on(dec([cl, tk]))))
    # the tablet holding a partial save: rs_tab_oth, else rs_tab, else rs_tab_id
    from data_io import tablet_column
    t = tablet_column(pd.DataFrame({"rs_tab": ["Tab 1", "other", ""], "rs_tab_oth": ["", "Moto 8", ""],
                                    "rs_tab_id": ["", "", "old 3"]}))
    ok("tablet from rs_tab / rs_tab_oth / rs_tab_id", list(t["rs_tab_id"]) == ["Tab 1", "Moto 8", "old 3"])
    # the form stores the tablet's number; the dashboard shows its name
    t = tablet_column(pd.DataFrame({"rs_tab": ["12", "21.0", "-55", "-55", ""],
                                    "rs_tab_oth": ["", "", "Borrowed phone", "", ""],
                                    "rs_tab_id": ["", "", "", "", "7"],
                                    "tab_id": ["60", "-55", "Doogee Tab 11", "", "99"]}))
    ok("tablet codes become names", list(t["rs_tab_id"]) ==
       ["Moto G22 Phone 4", "Doogee Tab 11", "Borrowed phone", "Other (not specified)", "7"])
    ok("tab_id codes become names", list(t["tab_id"]) ==
       ["Samsung Tab 25", "Other (not specified)", "Doogee Tab 11", "", "99"])
    # top-ups already paid: the partial interview and the partial save log add up
    from data_io import topups_by_pid
    tp = topups_by_pid(pd.DataFrame({
        "pid": ["A", "A", "B", "C", "C"],
        "survey_type": ["Communications form", "Long Survey", "Communications form",
                        "Long Survey", "Long Survey"],
        "callcode": ["4_D", "3_D", "4_D", "3_D", "3_D"],
        "endtime": ["2026-11-16T09:00:00.000Z", "2026-11-17T09:00:00.000Z",
                    "2026-11-16T09:00:00.000Z", "2026-11-16T09:00:00.000Z", "2026-11-16T10:00:00.000Z"],
        "rs_topup": ["1", "", "0", "", ""], "topup_rate_rs": ["30", "", "", "", ""],
        "topup_mobile_lab_rs": ["Top Up", "", "", "", ""],
        "topup_check_ps": ["", "1", "", "", ""], "topup_rate": ["", "10", "", "", ""],
        "topup_mobile_lab": ["", "Mobile Money", "", "", ""],
        "partial_end_survey": ["", "2", "", "1", ""]})).set_index("pid")
    ok("top-ups add up across partial and resume log",
       tp.at["A", "topup_received"] == "Yes" and tp.at["A", "topup_total"] == 40
       and tp.at["A", "topups"].startswith("30 · Top Up") and "(partial)" in tp.at["A", "topups"])
    ok("rs_topup = 0 is no top-up", tp.at["B", "topup_received"] == "No")
    ok("latest partial_end_survey kept", tp.at["A", "partial_end_survey"] == "2"
       and tp.at["C", "partial_end_survey"] == "1")
    # To be resumed: last_section is never blank
    from rollup import summarize, frame_from_attempts, SECTION_NOT_RECORDED

    def ls(rows):
        a = pd.DataFrame([dict(pid=p, endtime=f"2026-11-1{d}T10:00:00.000Z", callcode=c, KEY=f"{p}{d}",
                               enum_name="E", survey_type=t, rs_section=rs, last_section=l,
                               last_section_n=n) for p, d, c, t, rs, l, n in rows])
        return summarize(frame_from_attempts(a), a).set_index("pid")["last_section"]
    s = ls([("A", 1, "4_D", "Communications form", "12", "", ""),          # a number not on the list
            ("B", 1, "4_D", "Communications form", "7", "", ""),
            ("B", 2, "4_NA", "Communications form", "", "", ""),           # latest left it blank
            ("C", 1, "3_D", "Long Survey", "", "", "8"),                   # only the number
            ("D", 1, "4_NA", "Communications form", "", "", "")])          # nothing anywhere
    ok("unknown rs_section shows its number", s["A"] == "Section 12")
    ok("an earlier rs_section is used", s["B"].startswith("Section S"))
    ok("last_section_n as a last resort", s["C"] == "Section 8")
    ok("nothing recorded says so", s["D"] == SECTION_NOT_RECORDED)


def check_pace(fails):
    """pace.py: today's starts, projection, idle flags, hourly counts, lag."""
    import pace
    ok = lambda name, cond: None if cond else fails.append(f"[pace] {name}")
    now = pd.Timestamp("2026-11-17 12:00")
    calls = pd.DataFrame({
        "pid": ["a", "b", "c", "a", "z"],
        "enumerator": ["E1", "E1", "E2", "E1", "E2"],
        "t": pd.to_datetime(["2026-11-17 08:00", "2026-11-17 10:00", "2026-11-17 11:30",
                             "2026-11-17 11:00", "2026-11-16 10:00"]),
        "callcode": ["2_NA", "2_OF", "1", "2_NA", "2_NA"]})
    roster = pd.DataFrame({"pid": ["a", "b", "c", "d", "e", "z"],
                           "assigned_list": ["L1"] * 5 + ["L0"],
                           "case_state": ["Action", "Action", "Archived", "Not assigned", "Not assigned", "Action"],
                           "eligible_to_call": 1})
    L = pace.lists_today(roster, calls, ["L1"], now, {"L1": "21:00"}).iloc[0]
    ok("3 started today, 2 left, 1 completed", (L.started_today, L.left, L.completed_today) == (3, 2, 1))
    ok("rate = 3 in 4 hours, so the 2 left take ~2h40", round(L.rate_per_hour, 2) == 0.75
       and str(L.projected)[:16] == "2026-11-17 14:40" and L.on_track)
    late = pace.lists_today(roster, calls, ["L1"], now, {"L1": "13:00"}).iloc[0]
    ok("off track when the projection is after the day end", late.on_track is not None and not late.on_track)
    sch = pd.DataFrame({"date": [now.date()] * 3, "enumerator": ["E1", "E2", "E3"],
                        "list": ["L1"] * 3, "shift": ["7:00–14:00", "7:00–14:00", "8:00–15:00"]})
    chk = pd.DataFrame({"date": [now.date()], "enumerator": ["E1"], "arrived": ["07:05"]})
    P = pace.people_today(calls, sch, chk, now, first_call_pids={"a", "b", "c"}).set_index("enumerator")
    ok("E1: 3 calls today, 2 new cases, idle 60 min -> flagged",
       P.at["E1", "calls"] == 3 and P.at["E1", "new_cases"] == 2 and P.at["E1", "idle_min"] == 60
       and P.at["E1", "flag"].startswith("🔴"))
    ok("E2: recent call, not flagged", P.at["E2", "flag"] == "" and P.at["E2", "idle_min"] == 30)
    ok("E3: on shift 4h without a call -> flagged", P.at["E3", "flag"].startswith("🟠"))
    H = pace.calls_by_hour(calls, now)
    ok("calls by hour from 08:00 to now", list(H["hour"])[0] == "08:00" and list(H["hour"])[-1] == "12:00"
       and int(H["calls"].sum()) == 4 and int(H["new_cases"].sum()) == 3)
    asg = pd.DataFrame({"pid": ["a", "d"], "assigned_at": pd.to_datetime(["2026-11-17 07:40", "2026-11-17 09:00"])})
    ok("assign lag: a called after 20 min, d waiting",
       pace.assign_lag(asg, calls, now) == {"median_min": 20, "called": 1, "waiting": 1})


def check_lists_worked(fails):
    """attendance.lists_worked: pids per enumerator x list, assigned or called."""
    import datetime as dt
    import attendance as at
    ok = lambda name, cond: None if cond else fails.append(f"[lists by enumerator] {name}")
    day = dt.date(2026, 11, 17)
    sch = pd.DataFrame({"date": [day], "enumerator": ["Ann"], "list": ["12Nov-D4"]})
    calls = pd.DataFrame({"enumerator": ["Ann", "Ann", "Ann", "Bob"],
                          "pid": ["a", "a", "x", "b"]})
    asg = pd.DataFrame({"pid": ["a", "c", "z"], "assigned_to": ["Ann", "Ann", "Ann"],
                        "assigned_at": pd.to_datetime(["2026-11-17 08:00", "2026-11-17 09:00",
                                                       "2026-11-16 09:00"])})
    pl = pd.Series({"a": "12Nov-D4", "c": "12Nov-D4", "x": "03Nov-D5", "b": "12Nov-D4", "z": "12Nov-D4"})
    W = at.lists_worked(day, sch, calls, asg, pl).set_index(["enumerator", "list"])
    ok("planned list: a called + c assigned only, counted once each",
       W.loc[("Ann", "12Nov-D4"), ["pids", "called", "assigned_only"]].tolist() == [2, 1, 1]
       and W.loc[("Ann", "12Nov-D4"), "on_plan"] == True)   # noqa: E712
    ok("another list is off plan", W.loc[("Ann", "03Nov-D5"), "on_plan"] == False)  # noqa: E712
    ok("not on the schedule: on_plan is None", W.loc[("Bob", "12Nov-D4"), "on_plan"] is None)
    ok("an assignment made on another day is not counted", W["pids"].sum() == 4)
    # On now: a check-in typed with a close spelling counts for the planned person
    sch2 = pd.DataFrame({"date": [day, day], "enumerator": ["Mariama Musu Sesay", "Issa Adams Kamara"],
                         "list": "L", "list_key": "L", "shift": "08:00–15:00"})
    chk2 = at.clean_checkins(pd.DataFrame({"today": "17-Nov-2026", "enum_name": ["Mariama M Sesay", "Issa Adams"],
                                           "sod_arrival_hhmm": ["08:05", "08:10"]}), {})
    ok("on now: close spellings on the check-in form count as checked in",
       at.on_now(sch2, chk2, pd.Timestamp("2026-11-17 10:55"))["checked_in"].all())


def check_baseline(s, fails):
    got = {"rows": len(s), "completed": int((s["is_complete"] == 1).sum()),
           "ever_attempted": int(s["ever_attempted"].sum()),
           "attrited_a": int(s["attrited_a"].sum()), "attrited_b": int(s["attrited_b"].sum()),
           "total_attempts": int(s["total_attempts"].sum()),
           "times_refused": int(s["times_refused"].sum()),
           "times_rescheduled": int(s["times_rescheduled"].sum())}
    for k, want in EXPECTED.items():
        if got[k] != want:
            fails.append(f"[baseline] {k}: got {got[k]}, expected {want}")


def _secret(key):
    p = HERE / ".streamlit" / "secrets.toml"
    if not p.exists():
        return ""
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith(key) and "=" in line:
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _live_only(fails):
    """The live-sheet half of main(), for when the demo fixture is not present."""
    a_url, s_url = sheet_csv(_secret("sheet_csv_url")), sheet_csv(_secret("sample_csv_url"))
    if a_url and s_url:
        attempts = pd.read_csv(a_url, dtype=str, keep_default_na=False)
        sample = pd.read_csv(s_url, dtype=str, keep_default_na=False)
        attempts, _ = drop_test_attempts(attempts)
        live = summarize(sample, attempts)
        check_invariants(live, "phone survey sample", fails)
        print(f"phone survey sample: {len(live)} pids checked")
    else:
        print("phone survey sample: skipped (no secrets.toml)")
    print()
    if fails:
        sep = chr(10) + "  - "
        print("FAILED:" + sep + sep.join(fails))
        return 1
    print("ALL CHECKS PASSED")
    return 0

def check_partial_sent(fails):
    """A held partial stops being held once its Long Survey form is submitted,
    even if later calls are still logged 4_* (seen in December 2026)."""
    from rollup import rollup
    L, C = "Long Survey", "Communications form"

    def row(pid, kind, cc, st, en, rs="", sub=None):
        iso = lambda x: f"2026-12-{x[:2]}T{x[3:]}:00.000Z"
        return dict(pid=pid, survey_type=kind, callcode=cc, rs_type=rs, enum_name="E",
                    KEY=f"{pid}{st}{kind}", starttime=iso(st), endtime=iso(en),
                    SubmissionDate=iso(sub or en))
    hold = lambda p: row(p, C, "4_SC", "08 20:08", "08 20:15", "1")
    d = pd.DataFrame([
        # held, called, sent, called again twice
        hold("SENT"), row("SENT", C, "4_NA", "09 18:30", "09 18:40", "3"),
        row("SENT", L, "3_D", "08 18:37", "10 11:58"),
        row("SENT", C, "4_D", "10 18:56", "10 19:10", "3"),
        row("SENT", C, "4_NA", "10 20:48", "10 20:57", "3"),
        # never sent
        hold("HELD"), row("HELD", C, "4_NA", "09 18:30", "09 18:40", "3"),
        # only a short no-answer form came in: the partial is still out there
        hold("SHORT"), row("SHORT", L, "2_NA", "09 10:00", "09 10:05"),
        row("SHORT", C, "4_NA", "09 18:30", "09 18:40", "3"),
        # sent late from the tablet, after a second form was put on hold
        hold("AGAIN"), row("AGAIN", L, "3_D", "08 18:37", "08 21:00", sub="10 12:00"),
        row("AGAIN", C, "4_D", "09 18:30", "09 18:40", "1"),
        # no hold log, the form was open during the 4_* call
        row("NOLOG", C, "4_NA", "09 18:30", "09 18:40", "3"),
        row("NOLOG", L, "3_D", "08 18:37", "10 11:58"),
        row("NOLOG", C, "4_NA", "10 20:48", "10 20:57", "3"),
    ])
    want = {"SENT": 0, "HELD": 1, "SHORT": 1, "AGAIN": 1, "NOLOG": 0}
    for name, t in (("summary", summarize(frame_from_attempts(d), d)), ("cases", rollup(d))):
        got = t.set_index("pid")["active_partialsave"].astype(int).to_dict()
        if got != want:
            fails.append(f"[partial sent] {name}: got {got}, want {want}")


def main():
    fails = []

    # --- Supervisor review rules (hand-made frame, always runs) ----------------
    check_review_rules(fails)
    check_enumerator_names(fails)
    check_assignments(fails)
    check_reopen(fails)
    check_decision_list_info(fails)
    check_form_labels(fails)
    check_new_round_tabs(fails)
    check_list_dates(fails)
    check_list_windows(fails)
    check_backups(fails)
    check_put_back(fails)
    check_pid_fix(fails)
    check_form_sent(fails)
    check_fix_seen(fails)
    check_attendance(fails)
    check_lists_due(fails)
    check_active_lists_and_done(fails)
    check_pace(fails)
    check_lists_worked(fails)
    check_partial_sent(fails)
    print("supervisor review rules + enumerator names + assignments + reopen + attendance: checked")

    # --- fixture: invariants + baseline + determinism -------------------------
    # The demo fixture is real-data-shaped but synthetic. It is NOT in the git
    # repo (the repo is code-only and gitignores *.csv), so skip this layer when
    # it is absent rather than crashing — the live-sheet checks below still run.
    _fixture = HERE.parent / "sample_database.csv"
    if not _fixture.exists():
        print("data entry sample:     skipped (no sample_database.csv beside the repo)")
        return _live_only(fails)
    subs = pd.read_csv(_fixture, dtype=str, keep_default_na=False)
    frame = frame_from_attempts(subs)
    s1 = summarize(frame, subs)
    check_invariants(s1, "data entry sample", fails)
    check_baseline(s1, fails)
    if not s1.equals(summarize(frame, subs)):
        fails.append("[data entry sample] summarize() is not deterministic")
    print(f"data entry sample:     {len(s1)} pids checked")

    # --- live sheet (optional): invariants only -------------------------------
    a_url, s_url = sheet_csv(_secret("sheet_csv_url")), sheet_csv(_secret("sample_csv_url"))
    if a_url and s_url:
        attempts = pd.read_csv(a_url, dtype=str, keep_default_na=False)
        sample = pd.read_csv(s_url, dtype=str, keep_default_na=False)
        attempts, _ = drop_test_attempts(attempts)   # as the dashboards see it
        live = summarize(sample, attempts)
        check_invariants(live, "phone survey sample", fails)
        print(f"phone survey sample: {len(live)} pids checked")
    else:
        print("phone survey sample: skipped (no secrets.toml)")

    print()
    if fails:
        print("FAILED:\n  - " + "\n  - ".join(fails))
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
