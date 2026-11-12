"""
Offline tests for temporary-appointment expiry and date resolution. No LLM, no network, no SMS.

    python eval/test_expiry.py

Each test copies the fixture CSVs to a temp folder and gives Database a fixed clock, so results never depend
on the day you run them. Fixture facts used below (all weekly):
    Alice (id 4):  monday 10:00-11:00 (app 4),  friday 13:00-14:00 (app 5)
    Ben   (id 5):  wednesday 16:00-17:00 (app 6)
    Alice has a pending request (temp 3): friday -> thursday 11:00-12:00, expires 2026-11-06T14:00
    Tutor Jim:     13104069080          Alice: 13105551111          Ben: 13105552222
2026-11-02 is a Monday.
"""
import csv
import shutil
import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from database import Database  # noqa: E402

ALICE, BEN, JIM = "13105551111", "13105552222", "13104069080"
MON_9AM = "2026-11-02T09:00"


def fresh():
    d = tempfile.mkdtemp(prefix="expiry_")
    shutil.copytree(HERE / "fixtures" / "default", d, dirs_exist_ok=True)
    return d


def db(d, phone, now=MON_9AM):
    t = datetime.fromisoformat(now)
    x = Database(d, clock=lambda: t)
    assert x.find_user(phone), phone
    return x


def temp_rows(d):
    return list(csv.reader(open(Path(d) / "mock_temp_apps.csv", encoding="utf-8")))


def own_view(d, phone, now=MON_9AM):
    user_db = db(d, phone, now)
    return user_db.process_view(2, user_db.user[1])


def days(view):
    return [row[1] for row in view]


# ------------------------------------------------------------------ date resolution
def test_next_occurrence_today_until_it_ends_then_next_week():
    d = fresh()
    assert str(db(d, ALICE, "2026-11-02T09:00")._next_occurrence_date("monday", "11:00")) == "2026-11-02"
    assert str(db(d, ALICE, "2026-11-02T10:30")._next_occurrence_date("monday", "11:00")) == "2026-11-02"  # in progress
    assert str(db(d, ALICE, "2026-11-02T11:30")._next_occurrence_date("monday", "11:00")) == "2026-11-09"


def test_reschedule_later_in_same_week():
    d = fresh(); a = db(d, ALICE)
    msg = a.process_weekday_reschedule(
        "monday", "wednesday", "14:00", "15:00", a.user[1])
    assert "wednesday Nov 4" in msg, msg
    assert temp_rows(d)[-1][-1] == "2026-11-04T15:00", temp_rows(d)[-1]
    text = a.notifications[0][4]
    assert "monday Nov 2" in text and "wednesday Nov 4" in text and "request #" in text, text


def test_reschedule_to_earlier_day_expires_at_the_LATER_slot():
    # friday -> wednesday: the Friday occurrence must stay hidden through Friday, not reappear Wednesday evening
    d = fresh(); a = db(d, ALICE)
    a.process_weekday_reschedule(
        "friday", "wednesday", "11:00", "12:00", a.user[1])
    assert temp_rows(d)[-1][-1] == "2026-11-06T14:00", temp_rows(d)[-1]


def test_new_slot_already_passed_moves_to_next_week():
    d = fresh(); a = db(d, ALICE, "2026-11-04T10:00")          # Wednesday
    msg = a.process_weekday_reschedule(
        "friday", "monday", "16:00", "17:00", a.user[1])   # Mon Nov 2 already gone -> Mon Nov 9
    assert "monday Nov 9" in msg, msg
    assert temp_rows(d)[-1][-1] == "2026-11-09T17:00", temp_rows(d)[-1]


def test_bad_input_is_rejected_before_anything_is_written():
    d = fresh(); a = db(d, ALICE); before = len(temp_rows(d))
    assert "Could not understand" in a.process_weekday_reschedule(
        "monday", "funday", "14:00", "15:00", a.user[1])
    assert "Could not understand" in a.process_weekday_reschedule(
        "monday", "wednesday", "2pm", "3pm", a.user[1])
    assert "end time must be after" in a.process_weekday_reschedule(
        "monday", "wednesday", "15:00", "14:00", a.user[1])
    assert len(temp_rows(d)) == before and not a.notifications


# ------------------------------------------------------------------ cancellations expire
def test_cancel_hides_appointment_until_the_occurrence_is_over():
    d = fresh()
    msg = db(d, ALICE).cancel_appointment("Alice", "monday")
    assert "monday Nov 2" in msg, msg
    last = temp_rows(d)[-1]
    assert last[3] == "canceled" and last[-1] == "2026-11-02T11:00", last
    assert days(own_view(d, ALICE, "2026-11-02T09:30")) == ["friday"], "cancelled monday must be hidden, no phantom row"
    assert "monday" in days(own_view(d, ALICE, "2026-11-02T11:01")), "monday must be back once its occurrence has passed"


def test_cancel_twice_is_refused_but_next_week_is_allowed():
    d = fresh()
    assert "successfully" in db(d, ALICE).cancel_appointment("Alice", "monday")
    assert "already canceled" in db(d, ALICE, "2026-11-02T09:30").cancel_appointment("Alice", "monday")
    msg = db(d, ALICE, "2026-11-02T11:01").cancel_appointment("Alice", "monday")   # now it is next Monday's occurrence
    assert "successfully" in msg and "Nov 9" in msg, msg


def test_old_cancel_spelling_still_recognised():
    d = fresh()
    with open(Path(d) / "mock_temp_apps.csv", "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([7, 4, 4, "cancel", "00:00", "00:00", 1, 0, ""])
    assert days(own_view(d, ALICE)) == ["friday"]


def test_tutor_cancelling_for_student_records_the_students_id_and_notifies_them():
    d = fresh(); j = db(d, JIM)
    j.cancel_appointment("Ben", "wednesday")
    assert temp_rows(d)[-1][2] == "5"                       # Ben, not the tutor
    assert j.notifications[0][2] == "Ben Carter" and "Nov 4" in j.notifications[0][4]


# ------------------------------------------------------------------ expired rows stop mattering
def test_expired_requests_no_longer_block_the_slot():
    d = fresh()
    first_db = db(d, BEN)
    first = first_db.process_weekday_reschedule(
        "wednesday", "thursday", "11:00", "12:00", first_db.user[1])  # clashes with Alice's live temp 3
    assert "conflict with temporary appointment 3" in first, first
    later_db = db(d, BEN, "2026-11-07T09:00")
    later = later_db.process_weekday_reschedule(
        "wednesday", "thursday", "11:00", "12:00", later_db.user[1])
    assert "changed to thursday Nov 12" in later, later


def test_expired_request_cannot_be_approved_or_cancelled():
    d = fresh(); late = "2026-11-07T09:00"
    assert "no temporary appointment requests" in db(d, JIM, late).approve_appointment("Alice", True)
    assert "already expired" in db(d, JIM, late).approve_appointment("Alice", True, temp_id=3)
    assert "already expired" in db(d, ALICE, late).cancel_reschedule_request("Alice", temp_id=3)


def test_live_request_can_still_be_approved():
    d = fresh()
    assert "approved" in db(d, JIM).approve_appointment("Alice", True)


def test_approved_reschedule_hides_original_then_hands_it_back():
    d = fresh(); db(d, JIM).approve_appointment("Alice", True)
    live = days(own_view(d, ALICE, "2026-11-03T09:00"))
    assert "thursday" in live and "friday" not in live, live
    expired = days(own_view(d, ALICE, "2026-11-07T15:00"))
    assert "friday" in expired and "thursday" not in expired, expired


# ------------------------------------------------------------------ bookkeeping + migration
def test_sweep_marks_expired_rows_completed_and_is_idempotent():
    d = fresh()
    assert db(d, JIM, "2026-11-02T09:00").sweep_expired() == 0
    assert db(d, JIM, "2026-11-07T09:00").sweep_expired() == 3           # rows 0, 2 (Nov 2) and 3 (Nov 6)
    assert [r[7] for r in temp_rows(d)[1:]] == ["1", "1", "1"]
    assert db(d, JIM, "2026-11-07T09:00").sweep_expired() == 0


def test_old_csv_without_expires_at_is_migrated_and_old_rows_stay_live():
    d = fresh(); p = Path(d) / "mock_temp_apps.csv"
    rows = [r[:-1] for r in csv.reader(open(p, encoding="utf-8"))]       # simulate the pre-expiry file
    csv.writer(open(p, "w", newline="", encoding="utf-8")).writerows(rows)
    j = db(d, JIM, "2030-01-01T09:00")
    j.sweep_expired()
    assert temp_rows(d)[0][-1] == "expires_at" and all(len(r) == 9 for r in temp_rows(d))
    assert [r[7] for r in temp_rows(d)[1:]] == ["0", "0", "0"], "rows with no expires_at must never expire"
    # and a new request on the migrated file works
    alice = db(d, ALICE)
    assert "changed to" in alice.process_weekday_reschedule(
        "monday", "wednesday", "14:00", "15:00", alice.user[1])


def test_completed_flag_alone_also_ends_a_row():
    d = fresh(); a = db(d, ALICE)
    assert a._is_live(["9", "5", "4", "thursday", "11:00", "12:00", "0", "0", ""])
    assert not a._is_live(["9", "5", "4", "thursday", "11:00", "12:00", "0", "1", ""])


if __name__ == "__main__":
    import io, contextlib
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):      # Database prints a lot of debug output
                fn()
            print(f"PASS  {name}")
        except Exception:
            failed += 1
            print(f"FAIL  {name}\n" + "".join("      " + l for l in traceback.format_exc().splitlines(True)))
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
