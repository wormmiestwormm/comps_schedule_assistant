"""Tool: add_student_arguments  ->  Database.add_new_student."""
import database as database_module
from database import Database
from helpers import assert_params_match_method, assert_strict_schema
from conftest import PEOPLE_HEADER, read_rows


class TestAddStudentSchema:
    def test_properties_present(self, tools_by_name):
        props = tools_by_name["add_student_arguments"].parameters["properties"]
        assert {"name", "phone_num"} <= set(props)
        assert all(p["type"] == "string" for p in props.values())

    def test_strict_schema(self, tools_by_name):
        assert_strict_schema(tools_by_name["add_student_arguments"])

    def test_arguments_bind_to_add_new_student(self, tools_by_name):
        assert_params_match_method(tools_by_name["add_student_arguments"],
                                   Database.add_new_student)


class TestAddNewStudent:
    def test_appends_row_with_next_id(self, tutor_db):
        tutor_db.add_new_student("Dave", "5551234567")
        last = read_rows("mock_people_database.csv")[-1]
        assert last[:3] == ["4", "Dave", "15551234567"]

    def test_returns_confirmation(self, tutor_db):
        assert tutor_db.add_new_student("Dave", "5551234567") == "New student Dave added."

    def test_existing_rows_untouched(self, tutor_db):
        before = read_rows("mock_people_database.csv")
        tutor_db.add_new_student("Dave", "5551234567")
        assert read_rows("mock_people_database.csv")[:len(before)] == before

    def test_ids_stay_unique_over_several_adds(self, tutor_db):
        for i in range(3):
            tutor_db.add_new_student(f"S{i}", f"555000000{i}")
        ids = [r[0] for r in read_rows("mock_people_database.csv")[1:]]
        assert len(ids) == len(set(ids)) == 6

    def test_row_has_every_column_and_student_role(self, tutor_db):
        tutor_db.add_new_student("Dave", "5551234567")
        rows = read_rows("mock_people_database.csv")
        assert len(rows[-1]) == len(PEOPLE_HEADER)
        assert rows[-1][3] == "student"

    def test_new_student_can_text_the_bot_immediately(self, tutor_db):
        tutor_db.add_new_student("Dave", "5551234567")
        fresh = Database()
        assert fresh.find_user("15551234567") is True

    def test_brand_new_phone_queues_initial_message(self, tutor_db, monkeypatch):
        message = "Welcome, Dave."
        monkeypatch.setattr(
            database_module, "NEW_STUDENT_INITIAL_MESSAGE", message)

        tutor_db.add_new_student("Dave", "5551234567")

        notification = tutor_db.notifications[-1]
        assert notification[1:] == (
            "15551234567", "Dave", "", message)

    def test_existing_phone_does_not_queue_initial_message(
        self, tutor_db, monkeypatch
    ):
        monkeypatch.setattr(
            database_module, "NEW_STUDENT_INITIAL_MESSAGE", "Welcome, Bobby.")

        tutor_db.add_new_student("Bobby", "3107810954")

        last = read_rows("mock_people_database.csv")[-1]
        assert last[:5] == ["4", "Bobby", "13107810954", "student", "conv_existing"]
        assert tutor_db.notifications == []
