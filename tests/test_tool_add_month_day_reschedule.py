"""Tests for the month/day reschedule tool and Database handler."""
import json

from database import Database
from foundry_module import FoundryModel
from helpers import assert_params_match_method, assert_strict_schema
from conftest import read_rows

BOB = "13107810954"


class TestMonthDayRescheduleSchema:
    def test_strict_schema(self, tools_by_name):
        assert_strict_schema(
            tools_by_name["add_reschedule_request_month_day_arguments"])

    def test_properties(self, tools_by_name):
        props = tools_by_name[
            "add_reschedule_request_month_day_arguments"
        ].parameters["properties"]
        assert set(props) == {
            "student_name", "o_app_day", "month_day", "new_start", "new_end"
        }

    def test_arguments_bind_to_database_method(self, tools_by_name):
        assert_params_match_method(
            tools_by_name["add_reschedule_request_month_day_arguments"],
            Database.process_month_day_reschedule,
        )


class TestProcessMonthDayReschedule:
    def test_success_writes_requested_date_and_expiration(self, db, fake_now):
        fake_now(2026, 10, 5)
        assert db.find_user(BOB)

        message = db.process_month_day_reschedule(
            "wednesday", "10/08", "10:00", "11:00", "Bob")

        assert "thursday Oct 8" in message
        new = read_rows("mock_temp_apps.csv")[-1]
        assert new[1:8] == [
            "3", "3", "thursday", "10:00", "11:00", "0", "0"
        ]
        assert new[-1] == "2026-10-08T11:00"

    def test_expiration_waits_for_original_slot_when_new_date_is_earlier(
        self, db, fake_now
    ):
        fake_now(2026, 10, 5)
        assert db.find_user(BOB)

        message = db.process_month_day_reschedule(
            "wednesday", "10/06", "10:00", "11:00", "Bob")

        assert "tuesday Oct 6" in message
        assert read_rows("mock_temp_apps.csv")[-1][-1] == "2026-10-07T14:00"

    def test_invalid_month_day_does_not_write(self, db, fake_now):
        fake_now(2026, 10, 5)
        assert db.find_user(BOB)
        before = read_rows("mock_temp_apps.csv")

        message = db.process_month_day_reschedule(
            "wednesday", "13/40", "10:00", "11:00", "Bob")

        assert "Could not understand" in message
        assert read_rows("mock_temp_apps.csv") == before

    def test_date_collision_with_standard_appointment_does_not_write(
        self, db, fake_now
    ):
        fake_now(2026, 10, 5)
        assert db.find_user(BOB)
        before = read_rows("mock_temp_apps.csv")

        message = db.process_month_day_reschedule(
            "wednesday", "10/05", "14:00", "15:00", "Bob")

        assert message == "conflict with standard appointment 1"
        assert read_rows("mock_temp_apps.csv") == before

    def test_dispatch_invokes_month_day_handler(self, db, fake_now):
        fake_now(2026, 10, 5)
        assert db.find_user(BOB)

        message, error = FoundryModel.dispatch(
            "add_reschedule_request_month_day_arguments",
            json.dumps({
                "student_name": "Bob",
                "o_app_day": "wednesday",
                "month_day": "10/08",
                "new_start": "10:00",
                "new_end": "11:00",
            }),
            db,
        )

        assert error is None
        assert "thursday Oct 8" in message
        assert read_rows("mock_temp_apps.csv")[-1][-1] == "2026-10-08T11:00"

    def test_student_cannot_reschedule_another_students_appointment(
        self, db, fake_now
    ):
        fake_now(2026, 10, 5)
        assert db.find_user(BOB)
        before = read_rows("mock_temp_apps.csv")

        message, error = FoundryModel.dispatch(
            "add_reschedule_request_month_day_arguments",
            json.dumps({
                "student_name": "Alice",
                "o_app_day": "monday",
                "month_day": "10/08",
                "new_start": "10:00",
                "new_end": "11:00",
            }),
            db,
        )

        assert error == "forbidden"
        assert "only do this for their own appointments" in message
        assert read_rows("mock_temp_apps.csv") == before
