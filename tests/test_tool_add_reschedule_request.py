"""Tool: add_reschedule_request_weekday_arguments -> Database.process_weekday_reschedule,
_find_og_app, check_conflicts (see test_database_core) and append_new_temp_app."""
import csv
import json

import pytest

from database import Database
from foundry_module import FoundryModel
from helpers import assert_params_match_method, assert_strict_schema
from conftest import read_rows

BOB = "13107810954"  # student, standard appointment: wednesday 13:00-14:00 (app 3)


@pytest.fixture
def bob_db(db):
    assert db.find_user(BOB)
    return db


class TestRescheduleSchema:
    def test_strict_schema(self, tools_by_name):
        assert_strict_schema(
            tools_by_name["add_reschedule_request_weekday_arguments"])

    def test_properties(self, tools_by_name):
        props = tools_by_name[
            "add_reschedule_request_weekday_arguments"
        ].parameters["properties"]
        assert set(props) == {"student_name", "o_app_day", "new_day", "new_start", "new_end"}

    def test_arguments_bind_to_weekday_reschedule(self, tools_by_name):
        assert_params_match_method(
            tools_by_name["add_reschedule_request_weekday_arguments"],
            Database.process_weekday_reschedule,
        )


class TestFindOriginalAppointment:
    def test_found(self, bob_db):
        assert bob_db._find_og_app("wednesday") is True
        assert bob_db.og_app[0] == "3"

    def test_wrong_day(self, bob_db):
        assert bob_db._find_og_app("monday") is False  # monday belongs to Jim / Alice

    def test_day_with_no_appointment(self, bob_db):
        assert bob_db._find_og_app("sunday") is False


class TestProcessReschedule:
    def test_original_not_found_asks_for_clarification(self, bob_db):
        msg = bob_db.process_weekday_reschedule(
            "friday", "thursday", "10:00", "11:00", "Bob")
        assert "friday" in msg and "not found" in msg

    def test_conflict_with_standard_appointment(self, bob_db):
        before = read_rows("mock_temp_apps.csv")
        msg = bob_db.process_weekday_reschedule(
            "wednesday", "monday", "14:30", "15:30", "Bob")
        assert msg == "conflict with standard appointment 1"
        assert read_rows("mock_temp_apps.csv") == before

    def test_conflict_with_existing_temp_appointment(self, bob_db):
        before = read_rows("mock_temp_apps.csv")
        msg = bob_db.process_weekday_reschedule(
            "wednesday", "friday", "09:30", "10:30", "Bob")
        assert msg == "conflict with temporary appointment 0"
        assert read_rows("mock_temp_apps.csv") == before

    def test_success_writes_pending_request_and_confirms(self, bob_db):
        msg = bob_db.process_weekday_reschedule(
            "wednesday", "thursday", "10:00", "11:00", "Bob")
        assert msg.startswith("Appointment for 3 changed to thursday")

        rows = read_rows("mock_temp_apps.csv")
        new = rows[-1]
        assert new[1:8] == ["3", "3", "thursday", "10:00", "11:00", "0", "0"]  # pending
        ids = [r[0] for r in rows[1:]]
        assert len(ids) == len(set(ids)), "temp ids must be unique"

    def test_may_overlap_its_own_original_slot(self, bob_db):
        msg = bob_db.process_weekday_reschedule(
            "wednesday", "wednesday", "13:30", "14:30", "Bob")
        assert "changed to wednesday" in msg

    def test_rescheduled_request_does_not_modify_standard_schedule(self, bob_db):
        before = read_rows("mock_schedule.csv")
        bob_db.process_weekday_reschedule(
            "wednesday", "thursday", "10:00", "11:00", "Bob")
        assert read_rows("mock_schedule.csv") == before

    def test_tutor_reschedules_the_named_student_appointment(self, tutor_db):
        with open("mock_people_database.csv", "a", newline="", encoding="utf-8") as file:
            csv.writer(file).writerow(["10", "Carol Choi", "1112223333", "student", ""])
        with open("mock_schedule.csv", "a", newline="", encoding="utf-8") as file:
            csv.writer(file).writerow(["9", "10", "wednesday", "15:00", "16:00"])

        message = tutor_db.process_weekday_reschedule(
            "wednesday", "thursday", "13:00", "14:00", student_name="Carol Choi")

        assert "changed to thursday" in message
        assert read_rows("mock_temp_apps.csv")[-1][1:8] == [
            "9", "10", "thursday", "13:00", "14:00", "1", "0"]
        assert tutor_db.process_view(2, "Carol Choi") == [
            ["Carol Choi", "thursday", "01:00 PM", "02:00 PM"]]
        assert tutor_db.notifications[-1][2] == "Carol Choi"
        assert "approved" in tutor_db.notifications[-1][4]

    def test_student_cannot_reschedule_someone_elses_appointment(self, bob_db):
        with open("mock_people_database.csv", "a", newline="", encoding="utf-8") as file:
            csv.writer(file).writerow(["10", "Carol Choi", "1112223333", "student", ""])
        with open("mock_schedule.csv", "a", newline="", encoding="utf-8") as file:
            csv.writer(file).writerow(["9", "10", "wednesday", "15:00", "16:00"])
        before = read_rows("mock_temp_apps.csv")

        message, error = FoundryModel.dispatch(
            "add_reschedule_request_weekday_arguments",
            json.dumps({
                "student_name": "Carol Choi",
                "o_app_day": "wednesday",
                "new_day": "thursday",
                "new_start": "13:00",
                "new_end": "14:00",
            }),
            bob_db,
        )

        assert error == "forbidden"
        assert "Permission denied" in message
        assert read_rows("mock_temp_apps.csv") == before

    @pytest.mark.parametrize(
        ("student_name", "student_id", "app_id", "original_day"),
        [
            ("Bob", "3", "3", "wednesday"),
            ("Bobby Carter", "10", "9", "monday"),
        ],
    )
    def test_shared_phone_sender_can_reschedule_each_named_student(
        self, bob_db, student_name, student_id, app_id, original_day
    ):
        with open("mock_people_database.csv", "a", newline="", encoding="utf-8") as file:
            csv.writer(file).writerow(["10", "Bobby Carter", BOB, "student", ""])
        with open("mock_schedule.csv", "a", newline="", encoding="utf-8") as file:
            csv.writer(file).writerow(["9", "10", "monday", "09:00", "10:00"])
        assert bob_db.find_user(BOB)

        message, error = FoundryModel.dispatch(
            "add_reschedule_request_weekday_arguments",
            json.dumps({
                "student_name": student_name,
                "o_app_day": original_day,
                "new_day": "thursday",
                "new_start": "10:00",
                "new_end": "11:00",
            }),
            bob_db,
        )

        assert error is None
        assert "changed to thursday" in message
        assert read_rows("mock_temp_apps.csv")[-1][1:8] == [
            app_id, student_id, "thursday", "10:00", "11:00", "0", "0"
        ]
