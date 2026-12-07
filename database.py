import csv
import functools
import os
import threading
import pandas as pd
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from azure.ai.projects import AIProjectClient
from azure.identity import DefaultAzureCredential

PEOPLE_CSV = "mock_people_database.csv"
SCHEDULE_CSV = "mock_schedule.csv"
TEMP_APPS_CSV = "mock_temp_apps.csv"

#Default timezone is LA
DEFAULT_TIMEZONE = "America/Los_Angeles"
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

#mock_temp_apps.csv columns: temp_id, app_id, student_id, new_day, new_start, new_end, approval, completed, expires_at
#A cancellation is a temp row whose new_day is CANCEL_MARKER. "cancel" is the older spelling, still recognised.
CANCEL_MARKER = "canceled"
CANCEL_MARKERS = {"cancel", "canceled"}

#The CSV files are shared by every webhook thread. This lock makes each read-modify-write atomic and
#keeps readers from seeing a half-written file. (Single process only; it can't protect several workers.)
_CSV_LOCK = threading.RLock()

def _append_csv_row(path, row):
    """Append one row. If the file doesn't end with a newline (common after hand-editing), add one first,
    otherwise the new row gets glued onto the previous line ('17:00' + '9,4,...' -> '17:009,4,...')."""
    needs_newline = False
    if os.path.exists(path) and os.path.getsize(path) > 0:
        with open(path, mode='rb') as f:
            f.seek(-1, os.SEEK_END)
            needs_newline = f.read(1) not in (b"\n", b"\r")
    with open(path, mode='a', encoding='utf-8', newline='') as f:
        if needs_newline:
            f.write("\r\n")
        csv.writer(f).writerow(row)
        
        
def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _CSV_LOCK:
            return fn(*args, **kwargs)
    return wrapper

#Column positions in mock_people_database.csv.
#Inferred from find_user / get_convo_id / set_convo_id. If your CSV header
#differs, this is the only place that needs to change.
PEOPLE_ID = 0
PEOPLE_NAME = 1
PEOPLE_PHONE = 2
PEOPLE_ROLE = 3
PEOPLE_CONVO = 4
PEOPLE_NUM_COLS = 5


class Database:
    def __init__(self, openai, data_dir=".", clock=None):
        # data_dir lets tests point at a temp copy of the CSVs instead of
        # relying on the process working directory.
        self.openai = openai
        self.data_dir = data_dir
        self.phone_num = None
        self.user = None
        self.og_app = None
        self.temp_app = None
        self.student = None
        self.notifications = [] #meant for sending text notifications to multiple people
        self._clock = clock     # callable returning the current local datetime; tests inject a fixed one


    def _path(self, filename):
        return os.path.join(self.data_dir, filename)


    #------------------------Time, dates and expiry--------------------------------
    def now(self):
        """Current local time as a naive datetime, in the tutor's timezone."""
        if self._clock is not None:
            return self._clock()
        try:
            return datetime.now(ZoneInfo(os.environ.get("APP_TIMEZONE", DEFAULT_TIMEZONE))).replace(tzinfo=None)
        except ZoneInfoNotFoundError:
            return datetime.now()


    @staticmethod
    def _parse_time(t):
        return datetime.strptime(t, "%H:%M").time()      # ValueError on anything but HH:MM


    @staticmethod
    def _weekday_index(day):
        return WEEKDAYS.index(str(day).strip().lower())  # ValueError on anything but a weekday name


    @staticmethod
    def _label(day, d):
        """'monday Nov 2': a weekday name together with the concrete date it refers to."""
        return f"{day} {d:%b} {d.day}"


    def _next_occurrence_date(self, day, end):
        """Date of the next occurrence of a weekly slot (day, ending at `end`) that hasn't finished yet."""
        now, target, end_t = self.now(), self._weekday_index(day), self._parse_time(end)
        for offset in range(8):
            d = (now + timedelta(days=offset)).date()
            if d.weekday() == target and datetime.combine(d, end_t) > now:
                return d


    def _resolve_reschedule(self, new_day, new_end):
        """
        Turn weekday names into real dates for the appointment in self.og_app.
          - the original occurrence is its next upcoming one;
          - the new slot is on `new_day` of the SAME Mon-Sun week (moved a week later if it already passed);
          - the request expires when BOTH slots are over, so the original stays hidden until it would have ended.
        Returns (original_date, new_date, expires_at_iso).
        """
        orig_date = self._next_occurrence_date(self.og_app[2], self.og_app[4])
        week_start = orig_date - timedelta(days=orig_date.weekday())
        new_date = week_start + timedelta(days=self._weekday_index(new_day))
        new_end_t = self._parse_time(new_end)
        if datetime.combine(new_date, new_end_t) <= self.now():
            new_date += timedelta(days=7)
        expires = max(datetime.combine(orig_date, self._parse_time(self.og_app[4])),
                      datetime.combine(new_date, new_end_t))
        return orig_date, new_date, expires.isoformat(timespec="minutes")
    
    
    def _resolve_month_day_reschedule(self, month_day, new_end):
        orig_date = self._next_occurrence_date(self.og_app[2], self.og_app[4])
        now = self.now()
        new_end_time = self._parse_time(new_end)
        datetime.strptime(f"{month_day}/2000", "%m/%d/%Y")
        year = now.year
        while True:
            try:
                date_obj = datetime.strptime(f"{month_day}/{year}", "%m/%d/%Y")
            except ValueError:
                year += 1
                continue
            new_date = date_obj.date()
            new_slot_end = datetime.combine(new_date, new_end_time)
            if new_slot_end > now:
                break
            year += 1

        new_day = date_obj.strftime("%A").lower()
        expires = max(
            datetime.combine(orig_date, self._parse_time(self.og_app[4])),
            new_slot_end,
        )
        
        return orig_date, new_day, new_date, expires.isoformat(timespec="minutes")
    
    
    def _is_live(self, app):
        """A temp row is live until it is marked completed or its expires_at passes.
        Rows with no expires_at (older data) never expire."""
        if len(app) > 7 and str(app[7]) == "1":
            return False
        expires = app[8].strip() if len(app) > 8 else ""
        if not expires:
            return True
        try:
            return datetime.fromisoformat(expires) > self.now()
        except ValueError:
            if expires != "expires_at":   #the header row is expected to be unreadable; anything else is a typo
                print(f"WARNING: temp row {app[0]} has an unreadable expires_at {expires!r}; it will never expire. Fix it in the CSV.")
            return True


    @staticmethod
    def _is_cancel_row(app):
        return len(app) > 3 and app[3].strip().lower() in CANCEL_MARKERS


    @_locked
    def _ensure_temp_schema(self):
        """Add the expires_at column to an older mock_temp_apps.csv (existing rows get an empty value)."""
        path = self._path(TEMP_APPS_CSV)
        with open(path, mode='r', encoding='utf-8', newline='') as file:
            rows = list(csv.reader(file))
        if not rows or "expires_at" in [c.strip() for c in rows[0]]:
            return
        rows[0].append("expires_at")
        for r in rows[1:]:
            if r:
                r.extend([""] * (len(rows[0]) - len(r)))
        with open(path, mode='w', encoding='utf-8', newline='') as file:
            csv.writer(file).writerows(rows)


    @_locked
    def sweep_expired(self):
        """Mark temp rows whose time has passed as completed=1. This is bookkeeping/history only: every read
        already ignores expired rows via _is_live, so nothing depends on this having run. Returns rows marked."""
        self._ensure_temp_schema()
        path = self._path(TEMP_APPS_CSV)
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
        if df.empty:
            return 0
        expired = df.apply(lambda r: r["completed"] != "1" and not self._is_live(
            [r["temp_id"], r["app_id"], r["student_id"], r["new_day"], r["new_start"], r["new_end"],
             r["approval"], r["completed"], r["expires_at"]]), axis=1)
        if expired.any():
            df.loc[expired, "completed"] = "1"
            df.to_csv(path, index=False)
        return int(expired.sum())


    #------------------------Who is the sender-------------------------------------
    def is_tutor(self):
        return (self.user is not None and len(self.user) > PEOPLE_ROLE
                and self.user[PEOPLE_ROLE].strip().lower() == "tutor")


    def sender_context(self):
        """One-line sender description that is prepended to each user message for the agent."""
        if self.user is None:
            return None
        name = " ".join(str(self.user[PEOPLE_NAME]).replace("[", "").replace("]", "").split())
        role = self.user[PEOPLE_ROLE].strip().lower() if len(self.user) > PEOPLE_ROLE else "unknown"
        time = self.now().strftime("%A, %B %d, %Y at %I:%M %p")
        return f"[Sender: {name}, role: {role}, time: {time}]"


    @staticmethod
    def _next_id(df):
        # max existing id (first column) + 1. Unlike row-count based ids this
        # never skips values or collides with existing rows.
        ids = pd.to_numeric(df.iloc[:, 0], errors="coerce").dropna()
        return 0 if ids.empty else int(ids.max()) + 1


    #------------------------Getters and Setters-----------------------------------
    #find and set current user from database
    @_locked
    def find_user(self, phone_num):
        print("attempting to find user")
        print(phone_num)
        user_list = []
        with open(self._path(PEOPLE_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            #find user phone number in database
            for u in reader:
                if len(u) > PEOPLE_PHONE and u[PEOPLE_PHONE] == phone_num:
                    user_list.append(u)
        
        self.phone_num = phone_num
        if len(user_list) == 1:
            self.user = user_list[0]
            print(self.user)
            print(f"user is: {self.user[PEOPLE_NAME]}")
            return True
        elif len(user_list) > 1:
            user_str = ""
            for u in user_list:
                user_str += f"{u[PEOPLE_NAME]}"
            self.user = ["?", user_str, phone_num, "student", user_list[0][PEOPLE_CONVO]]
            print(f"multiple students registered under phone number: \n{user_list}")
            return True
        print(f"user {phone_num} not found")
        return False


    #the (single) tutor's row from the people CSV, or None if there isn't one
    def get_tutor(self):
        with open(self._path(PEOPLE_CSV), mode='r', encoding='utf-8') as file:
            for p in csv.reader(file):
                if len(p) > PEOPLE_ROLE and p[PEOPLE_ROLE].strip().lower() == "tutor":
                    return p
        return None


    #find student in database by name (for when a tutor needs to reference a specific student).
    @_locked
    def find_student(self, name):
        print(f"finding {name} in {PEOPLE_CSV}")
        normalized_name = " ".join(name.casefold().split())
        partial_matches = []
        self.student = None
        if not normalized_name:
            print("student name is empty")
            return False
        with open(self._path(PEOPLE_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)

            # Prefer a complete name so a first-name match cannot select a different student.
            for s in reader:
                if (len(s) <= PEOPLE_ROLE or s[PEOPLE_ROLE].strip().lower() != "student"):
                    continue
                candidate_name = " ".join(s[PEOPLE_NAME].casefold().split())
                if candidate_name == normalized_name:
                    print(f"student found: {s}")
                    self.student = s
                    return True
                if normalized_name in candidate_name:
                    partial_matches.append(s)
        if len(partial_matches) == 1:
            self.student = partial_matches[0]
            print(f"student found: {self.student}")
            return True
        else:
            print("multiple students with name found")
            return False
        print(f"student {name} not found")
        return False


    #verify that original appointment exists (the sender's own by default, or a given student's)
    def _find_og_app(self, ap_day, student_id=None):
        sid = str(student_id if student_id is not None else self.user[0])
        with open(self._path(SCHEDULE_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if app[1] == sid and app[2] == ap_day:
                    self.og_app = app
                    print(f"original appointment on {ap_day} found")
                    return True
        print(f"original appointment on {ap_day} not found")
        return False


    #find the selected student's appointment by id. Ids arrive from the model as ints
    #but are strings in the CSV, so compare as strings.
    def _find_og_app_with_id(self, ap_id):
        with open(self._path(SCHEDULE_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if app[1] == str(self.student[0]) and app[0] == str(ap_id):
                    self.og_app = app
                    print(f"original appointment {ap_id} found")
                    return True
        print(f"original appointment {ap_id} not found")
        return False


    #verify that temporary appointment exists (and, if student_id is given, that it belongs to that student)
    def _find_temp_app(self, temp_id, student_id=None):
        with open(self._path(TEMP_APPS_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if app[0] == str(temp_id) and (student_id is None or app[2] == str(student_id)):
                    self.temp_app = app
                    print(f"temporary appointment {temp_id} found")
                    return True
        print(f"temporary appointment {temp_id} not found")
        return False


    #defence in depth: foundry_module.dispatch already blocks this, but the database layer should
    #never let a student act on somebody else's records even if it is called directly.
    def _acting_on_other_student(self):
        return (not self.is_tutor()) and self.student is not None and self.student[PEOPLE_PHONE] != self.user[PEOPLE_PHONE]


    #all temporary appointments belonging to the currently selected student
    def _find_student_temp_apps(self):
        found = []
        with open(self._path(TEMP_APPS_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if len(app) > 2 and app[2] == self.student[0] and self._is_live(app):
                    found.append(app)
        # first row may be the header, which never matches a student id
        return found


    #Set conversation id if none exists already
    @_locked
    def set_convo_id(self, convo_id, person_id=None):
        # dtype=str: an empty convo_id column would otherwise load as float64
        # and reject a string value on current pandas versions.
        df = pd.read_csv(self._path(PEOPLE_CSV), dtype=str)
        df.columns = df.columns.str.strip()  # the header is ' convo_id' (leading space) in mock_people_database.csv
        pid = person_id if person_id is not None else self.user[PEOPLE_ID]
        df.loc[df['id'] == str(pid), 'convo_id'] = convo_id
        df.to_csv(self._path(PEOPLE_CSV), index=False)

    #get conversation id
    def get_convo_id(self):
        if self.user is not None and len(self.user) > PEOPLE_CONVO:
            return self.user[PEOPLE_CONVO]
        return None


    #----------------------View schedule methods----------------------
    def _convert_app_list_times(self, app_list):
        for app in app_list:
            print(app)
            if len(app_list[0]) == 3:
                start_index, end_index = 1, 2
            else:
                start_index, end_index = 2, 3
            app[start_index], app[end_index] = self.convert_24_to_12h(app[start_index], app[end_index])
            print(f"{app[start_index]}, {app[end_index]}")
        return app_list
    

    def _is_active_temp(self, app):
        """An approved, unexpired reschedule (cancellation rows are handled by _is_active_cancel)."""
        return len(app) > 7 and str(app[6]) == "1" and not self._is_cancel_row(app) and self._is_live(app)


    def _is_active_cancel(self, app):
        """An unexpired cancellation of one occurrence of a standing appointment."""
        return len(app) > 7 and str(app[6]) == "1" and self._is_cancel_row(app) and self._is_live(app)


    @_locked
    def process_view(self, specificity=1, student_name=None):
        print("process_view accessed")
        if specificity == 0:
            print("complete schedule view")
            return self.return_complete_app_list()
        elif specificity == 1:
            print("day schedule view")
            return self.return_day_list()
        elif specificity == 2:
            print("student's schedule view")
            if not self.find_student(student_name):
                return f"student \'{student_name}\' not found in database."
            if self.student[PEOPLE_PHONE] != self.user[PEOPLE_PHONE] and not self.is_tutor():
                return "not allowed to view student schedules without same phone number."
            return self.return_indie_app_list(self.student)
        elif specificity == 3:
            print("shared phone number schedule view")
            return self.return_shared_app_list()
        else:
            return "Error: specificity argument was not one of the established values, please try again."


    def return_complete_app_list(self):
        return_list = []
        og_app_ids = []
        
        print("we do infact get to this point")
        with open(self._path(TEMP_APPS_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            print("reading file")
            for app in reader:
                print(app)
                if self._is_active_cancel(app):
                    print(f"canceled appointment found: {app[1]}")
                    og_app_ids.append(app[1])
                elif self._is_active_temp(app):
                    if self.is_tutor():
                        return_list.append([self._get_student_name(app[2]), app[3], app[4], app[5]])
                    else:
                        return_list.append([app[3], app[4], app[5]])
                    og_app_ids.append(app[1])
        with open(self._path(SCHEDULE_CSV), mode='r', encoding='utf-8') as file:
            print("looking at schedule now")
            reader = csv.reader(file)
            for app in reader:
                print(app)
                if not app or app[0] == "app_id":
                    continue
                if app[0] not in og_app_ids:
                    if self.is_tutor():
                        return_list.append([self._get_student_name(app[1]), app[2], app[3], app[4]])
                    else:
                        return_list.append([app[2], app[3], app[4]])
        converted_list = self._convert_app_list_times(return_list)
        return converted_list


    def return_day_list(self):
        # Days are assumed to be stored as full names ("Tuesday"), matching
        # what the reschedule tool passes in. Compared case-insensitively.
        curr_day = self.now().strftime("%A").lower()
        return_list = []
        og_app_ids = []
        with open(self._path(TEMP_APPS_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if self._is_active_cancel(app):
                    og_app_ids.append(app[1])
                elif self._is_active_temp(app) and app[3].lower() == curr_day:
                    return_list.append([self._get_student_name(app[2]), app[3], app[4], app[5]])
                    og_app_ids.append(app[1])
        with open(self._path(SCHEDULE_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                # schedule rows are [app_id, student_id, day, start, end]
                if len(app) > 2 and app[2].lower() == curr_day and app[0] not in og_app_ids:
                    return_list.append([self._get_student_name(app[1]), app[2], app[3], app[4]])
        converted_list = self._convert_app_list_times(return_list)
        return converted_list


    #returns app or temp app for user
    def return_indie_app_list(self, person):
        return_list = []
        og_app_ids = []
        with open(self._path(TEMP_APPS_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if self._is_active_cancel(app):
                    og_app_ids.append(app[1])
                elif len(app) > 2 and app[2] == person[0] and self._is_active_temp(app):
                    return_list.append([self._get_student_name(app[2]), app[3], app[4], app[5]])
                    og_app_ids.append(app[1])
        with open(self._path(SCHEDULE_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if app[1] == person[0] and app[0] not in og_app_ids:
                    return_list.append([self._get_student_name(app[1]), app[2], app[3], app[4]])
        converted_list = self._convert_app_list_times(return_list)
        return converted_list
    
    
    #returns app or temp app for user
    def return_shared_app_list(self):
        return_list = []
        og_app_ids = []
        student_id_list = []
        if self.user[PEOPLE_ID] == "?":
            df = pd.read_csv(self._path(PEOPLE_CSV), dtype=str)
            id_series = df.loc[df['phone_num'] == self.user[PEOPLE_PHONE], 'id']
            student_id_list = id_series.toList()
        else:
            student_id_list.append(self.user[PEOPLE_ID])
        with open(self._path(TEMP_APPS_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if self._is_active_cancel(app):
                    og_app_ids.append(app[1])
                elif len(app) > 2 and app[2] in student_id_list and self._is_active_temp(app):
                    return_list.append([self._get_student_name(app[2]), app[3], app[4], app[5]])
                    og_app_ids.append(app[1])
        with open(self._path(SCHEDULE_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if app[1] in student_id_list and app[0] not in og_app_ids:
                    return_list.append([self._get_student_name(app[1]), app[2], app[3], app[4]])
        converted_list = self._convert_app_list_times(return_list)
        return converted_list
    
    
    #returns app or temp app for user
    def return_student_app_list(self):
        return_list = []
        with open(self._path(SCHEDULE_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if app[1] == self.student[0]:
                    return_list.append([self._get_student_name(app[1]), app[2], app[3], app[4]])
        converted_list = self._convert_app_list_times(return_list)
        return converted_list
    
    
    def _get_student_name(self, student_id):
        df = pd.read_csv(self._path(PEOPLE_CSV), dtype=str)
        student = df[df["id"] == str(student_id)]
        if student.empty:
            raise LookupError(f"student id {student_id!r} not found in {PEOPLE_CSV}")
        return student["name"].iloc[0]
    
    
    #unfinished availability specific methods, not used anywhere, no plans for implementation currently.
    def _convert_tuple_list_times(self, available_slots):
        for start, end in available_slots:
            start, end = self.convert_24_to_12h(start, end)
        return available_slots
            
    
    def find_availability(self, day=None):
        if day:
            available_slots = self.availability_for_day(day)
            return self._convert_tuple_list_times(available_slots)
        
    
    def availability_for_day(self, day):
        occupied_times = []
        og_app_ids = []
        with open(self._path(TEMP_APPS_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if self._is_active_cancel(app):
                    og_app_ids.append(app[1])
                elif self._is_active_temp(app) and app[3].lower() == day:
                    occupied_times.append((app[4], app[5]))
                    og_app_ids.append(app[1])
        with open(self._path(SCHEDULE_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                # schedule rows are [app_id, student_id, day, start, end]
                if len(app) > 2 and app[2].lower() == day and app[0] not in og_app_ids:
                    occupied_times.append((app[3], app[4]))
        
        occupied_times = sorted(occupied_times)
        available_slots = [("8:00", "20:00")]
            
        for app_start, app_end in occupied_times:
            next_available_slots = []
            
            for slot_start, slot_end in available_slots:
                # Case 1: Appointment is completely outside this slot
                if app_end <= slot_start or app_start >= slot_end:
                    next_available_slots.append((slot_start, slot_end))
                
                else:
                    # Case 2: There is time available BEFORE the appointment starts
                    if app_start > slot_start:
                        next_available_slots.append((slot_start, app_start))
                    
                    # Case 3: There is time available AFTER the appointment ends
                    if app_end < slot_end:
                        next_available_slots.append((app_end, slot_end))
                        
            available_slots = next_available_slots
            
        return available_slots
                    
        
    #--------------------------Reschedule Process-----------------------------
    #check for conflicts with standard schedule AND any existing temp appointments
    @_locked
    def process_weekday_reschedule(self, o_app_day, new_day, new_start, new_end, student_name):
        if not student_name:
            return "Please provide the student's name for the appointment to reschedule."
        if not self.find_student(student_name):
            return f"student '{student_name}' not found in database."
        if self._acting_on_other_student():
            return "Permission denied: students can only reschedule their own appointments."
        if not self._find_og_app(o_app_day, self.student[PEOPLE_ID]):
            return f"{self.student[PEOPLE_NAME]}'s appointment on {o_app_day} was not found. Please clarify with the user."

        try:
            if self._parse_time(new_end) <= self._parse_time(new_start):
                return "The new end time must be after the start time. Please clarify with the user."
            orig_date, new_date, expires_at = self._resolve_reschedule(new_day, new_end)
        except ValueError:
            return ("Could not understand that day or time. Days must be weekday names and times must be "
                    "HH:MM. Please clarify with the user.")

        df = pd.read_csv(self._path(TEMP_APPS_CSV), dtype=str)
        remaining = df[(df["student_id"] != str(self.student[PEOPLE_ID]))|(df["app_id"] != str(self.og_app[0]))]
        remaining.to_csv(self._path(TEMP_APPS_CSV), index=False)
        
        conflict_check_result = self.check_conflicts(new_day, new_start, new_end)
        if conflict_check_result:
            return conflict_check_result
        return_message = self.append_new_temp_app(new_day, new_start, new_end, expires_at, new_date)
        start, end = self.convert_24_to_12h(self.temp_app[4], self.temp_app[5])
        old_label, new_label = self._label(o_app_day, orig_date), self._label(new_day, new_date)
        if self.is_tutor():
            self._queue(
                self.student,
                f"Your tutor rescheduled your appointment from {old_label} to {new_label} "
                f"{start}-{end}. This change is approved."
            )
        else:
            if self.user[PEOPLE_PHONE] == self.student[PEOPLE_PHONE]:
                request = f"{self.user[PEOPLE_NAME]} asked to move their {old_label} appointment"
            else:
                request = (f"{self.user[PEOPLE_NAME]} asked to move "
                           f"{self.student[PEOPLE_NAME]}'s {old_label} appointment")
            self._queue(self.get_tutor(), f"{request} to {new_label} {start}-{end} (request #{self.temp_app[0]}). Reply to approve or deny.")
        return return_message

    
    @_locked
    def process_month_day_reschedule(self, o_app_day, month_day, new_start, new_end, student_name):
        if not student_name:
            return "Please provide the student's name for the appointment to reschedule."
        if not self.find_student(student_name):
            return f"student '{student_name}' not found in database."
        if self._acting_on_other_student():
            return "Permission denied: students can only reschedule their own appointments."
        if not self._find_og_app(o_app_day, self.student[PEOPLE_ID]):
            return f"{self.student[PEOPLE_NAME]}'s appointment on {o_app_day} was not found. Please clarify with the user."

        try:
            if self._parse_time(new_end) <= self._parse_time(new_start):
                return "The new end time must be after the start time. Please clarify with the user."
            orig_date, new_day, new_date, expires_at = self._resolve_month_day_reschedule(
                month_day, new_end)
        except ValueError:
            return ("Could not understand that day or time. Days must be day of the week names and times must be "
                    "HH:MM. Please clarify with the user.")
    
        df = pd.read_csv(self._path(TEMP_APPS_CSV), dtype=str)
        remaining = df[(df["student_id"] != str(self.student[PEOPLE_ID]))|(df["app_id"] != str(self.og_app[0]))]
        remaining.to_csv(self._path(TEMP_APPS_CSV), index=False)
        
        conflict_check_result = self.check_conflicts(new_day, new_start, new_end)
        if conflict_check_result:
            return conflict_check_result
        return_message = self.append_new_temp_app(new_day, new_start, new_end, expires_at, new_date)
        start, end = self.convert_24_to_12h(self.temp_app[4], self.temp_app[5])
        old_label, new_label = self._label(o_app_day, orig_date), self._label(new_day, new_date)
        if self.is_tutor():
            self._queue(
                self.student,
                f"Your tutor rescheduled your appointment from {old_label} to {new_label} "
                f"{start}-{end}. This change is approved."
            )
        else:
            if self.user[PEOPLE_PHONE] == self.student[PEOPLE_PHONE]:
                request = f"{self.user[PEOPLE_NAME]} asked to move their {old_label} appointment"
            else:
                request = (f"{self.user[PEOPLE_NAME]} asked to move "
                           f"{self.student[PEOPLE_NAME]}'s {old_label} appointment")
            self._queue(self.get_tutor(), f"{request} to {new_label} {start}-{end} (request #{self.temp_app[0]}). Reply to approve or deny.")
        return return_message
    

    def check_conflicts(self, new_day, new_start, new_end):
        og_app_id = self.og_app[0] if self.og_app else None

        with open(self._path(SCHEDULE_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if app[0] == og_app_id:
                    continue
                if app[2] == new_day and (app[3] < new_end and app[4] > new_start):
                    return f"conflict with standard appointment {app[0]}"
        with open(self._path(TEMP_APPS_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if app[1] == og_app_id or not self._is_live(app):
                    continue
                if app[3] == new_day and (app[4] < new_end and app[5] > new_start):
                    return f"conflict with temporary appointment {app[0]}"
        return None


    #append new temp reschedule
    @_locked
    def append_new_temp_app(self, new_day, new_start, new_end, expires_at="", new_date=None):
        self._ensure_temp_schema()
        df = pd.read_csv(self._path(TEMP_APPS_CSV))
        id = self._next_id(df)
        ap_start, ap_end = self.convert_24_to_12h(new_start, new_end)  # raises on bad times, before anything is written
        approval = 1 if self.is_tutor() else 0
        new_temp_app = [id, self.og_app[0], self.og_app[1], new_day, new_start, new_end, approval, 0, expires_at]
        print(f"new_temp_app: {new_temp_app}")
        _append_csv_row(self._path(TEMP_APPS_CSV), new_temp_app)

        self.temp_app = new_temp_app
        #will also return message for the tutor, requires second phone number though
        when = f"{self._label(new_day, new_date)}, {new_date:%Y}" if new_date else new_day
        return f"Appointment for {self.og_app[0]} changed to {when}, {ap_start}-{ap_end}."
    
    
    @_locked
    def append_temp_cancel(self):
        self._ensure_temp_schema()
        df = pd.read_csv(self._path(TEMP_APPS_CSV))
        id = self._next_id(df)
        #the cancellation lasts until the cancelled occurrence is over; then the standing appointment is back
        occurrence = self._next_occurrence_date(self.og_app[2], self.og_app[4])
        expires_at = datetime.combine(occurrence, self._parse_time(self.og_app[4])).isoformat(timespec="minutes")
        #student_id is the appointment's owner (og_app[1]), which is not always the sender:
        #a tutor can cancel on behalf of a student.
        new_temp_app = [id, self.og_app[0], self.og_app[1], CANCEL_MARKER, "00:00", "00:00", 1, 0, expires_at]
        print(f"(canceled app) new_temp_app: {new_temp_app}")
        _append_csv_row(self._path(TEMP_APPS_CSV), new_temp_app)
        return occurrence


    def _is_already_canceled(self, app_id):
        with open(self._path(TEMP_APPS_CSV), mode='r', encoding='utf-8') as file:
            reader = csv.reader(file)
            for app in reader:
                if self._is_active_cancel(app) and app[1] == str(app_id):
                    return True
        return False


    @_locked
    def cancel_appointment(self, student_name, day):
        if not self.find_student(student_name):
            return f"student \'{student_name}\' not found in database. Make sure the student is registered in the database first."
        if self._acting_on_other_student():
            return "Permission denied: students can only cancel their own appointments."

        if not self._find_og_app(day, self.student[0]):
            return f"{student_name}'s appointment on {day} was not found. Please clarify with the user."
        if self._is_already_canceled(self.og_app[0]):
            return f"The appointment on {day} is already canceled."

        occurrence = self.append_temp_cancel()
        label = self._label(day, occurrence)
        start, end = self.convert_24_to_12h(self.og_app[3], self.og_app[4])
        if self.is_tutor():
            text = f"Your tutor canceled your appointment on {label} {start}-{end}. Please consult them if you have any questions."
        else:
            text = f"{self.user[PEOPLE_NAME]} canceled their appointment on {label} {start}-{end}. Please discuss with them if you have any questions."
        self._queue(self._other_party(), text)
        return f"appointment on {label} successfully canceled temporarily."


    @_locked
    def cancel_reschedule_request(self, student_name, temp_id=None):
        if not self.find_student(student_name):
            return f"student \'{student_name}\' not found in database. Make sure the student is registered in the database first."
        if self._acting_on_other_student():
            return "Permission denied: students can only cancel their own requests."

        if temp_id is None:
            temp_app_list = self._find_student_temp_apps()
            if len(temp_app_list) == 0:
                print("_find_student_temp_app couldnt find anything")
                return f"no temporary appointment requests found for student '{student_name}'."
            if len(temp_app_list) > 1:
                return ("student has many temporary appointment requests. "
                        "Send this list back to the student and ask to clarify "
                        "with the temporary appointment's id number. "
                        f"\n{temp_app_list}")
            temp_id = temp_app_list[0][0]
        #the id must belong to this student, so nobody can remove another student's request by id
        if not self._find_temp_app(temp_id, self.student[0]):
            print("_find_temp_app couldnt find anything")
            return f"temporary appointment {temp_id} not found for {student_name}."
        if not self._is_live(self.temp_app):
            return f"temporary appointment {temp_id} has already expired."

        #read as strings: the id may be an int (from the model) or a str (from the lookup above)
        df = pd.read_csv(self._path(TEMP_APPS_CSV), dtype=str)
        remaining = df[df["temp_id"] != str(temp_id)]
        if len(remaining) == len(df):
            return f"temporary appointment {temp_id} could not be removed."
        remaining.to_csv(self._path(TEMP_APPS_CSV), index=False)
        if self.is_tutor():
            text = f"Your tutor canceled your reschedule request #{temp_id}."
        else:
            text = f"{self.user[PEOPLE_NAME]} has canceled their reschedule request #{temp_id}."
        self._queue(self._other_party(), text)
        return f"temporary appointment {temp_id} removed."


    @_locked
    def remove_appointment(self, student_name, day, app_id=None):
        if not self.is_tutor():
            return "Permission denied: only tutors can permanently remove appointments."
        if not self.find_student(student_name):
            return f"student \'{student_name}\' not found in database. Make sure the student is registered in the database first."

        if app_id is None:
            if not self._find_og_app(day, self.student[0]):
                app_list = self.return_student_app_list()
                return (f"{student_name}'s appointment on {day} was not found. "
                        "Send this list back to the tutor and ask to clarify "
                        "which appointment day and appointment ID they want to remove."
                        f"\n{app_list}")
        elif not self._find_og_app_with_id(app_id):
            return f"appointment {app_id} not found for {student_name}."

        removed_id = str(self.og_app[0])
        sched = pd.read_csv(self._path(SCHEDULE_CSV), dtype=str)
        sched[sched["app_id"] != removed_id].to_csv(self._path(SCHEDULE_CSV), index=False)

        #also drop temp rows (reschedule requests / cancellations) that pointed at the removed appointment
        temp = pd.read_csv(self._path(TEMP_APPS_CSV), dtype=str)
        temp[temp["app_id"] != removed_id].to_csv(self._path(TEMP_APPS_CSV), index=False)
        start, end = self.convert_24_to_12h(self.og_app[3], self.og_app[4])
        self._queue(self.student, f"You no longer have an appointment on {self.og_app[2]} {start}-{end} with your tutor. Please consult them if you have any questions.")
        return f"appointment {removed_id} for {student_name} on {self.og_app[2]} permanently removed."


    #approve or deny schedule request
    @_locked
    def approve_appointment(self, student_name, approval, temp_id=None):
        if not self.is_tutor():
            return "Permission denied: only tutors can approve or deny requests."
        if not self.find_student(student_name):
            return f"student \'{student_name}\' not found in database. Make sure the student is registered in the database first."

        if temp_id is None:  # NOT `if not temp_id`: temp id 0 is valid
            temp_app_list = self._find_student_temp_apps()
            if len(temp_app_list) == 0:
                return f"no temporary appointment requests found for student '{student_name}'."
            if len(temp_app_list) > 1:
                return ("student has many temporary appointment requests. "
                        "Send this list back to the student and ask to clarify "
                        "with the temporary appointment's id number. "
                        f"\n{temp_app_list}")
            temp_id = temp_app_list[0][0]

        if not self._find_temp_app(temp_id, self.student[0]):
            return f"temporary appointment {temp_id} not found for {student_name}."
        if not self._is_live(self.temp_app):
            return f"temporary appointment {temp_id} has already expired, so it can no longer be approved or denied."

        # The agent sends a boolean; the CSV (and _is_active_temp) use 1 / 0.
        approval_value = 1 if approval in (True, 1, "1", "true", "True") else 0
        df = pd.read_csv(self._path(TEMP_APPS_CSV))
        df.loc[df['temp_id'] == int(temp_id), 'approval'] = approval_value
        df.to_csv(self._path(TEMP_APPS_CSV), index=False)
        approval_str = "approved!" if approval_value == 1 else "denied, please talk to your tutor."
        start, end = self.convert_24_to_12h(self.temp_app[4], self.temp_app[5])
        self._queue(self.student, f"Your reschedule request #{temp_id} ({self.temp_app[3]} {start}-{end}) was {approval_str}")
        return f"temporary appointment {temp_id} {'approved' if approval_value else 'denied'}"


    #-----------------------Adding new entries to database (Tutor Specific)----------------------------
    #Add new student to database
    @_locked
    def add_new_student(self, name, phone_num):
        df = pd.read_csv(self._path(PEOPLE_CSV), dtype=str)
        stored_phone = f"1{phone_num}"
        existing_people = df[df.iloc[:, PEOPLE_PHONE] == stored_phone]
        id = self._next_id(df)

        # Build the row using the column constants so it matches what
        # find_user / find_student read. Unknown columns are left empty.
        new_student = [""] * PEOPLE_NUM_COLS
        new_student[PEOPLE_ID] = id
        new_student[PEOPLE_PHONE] = stored_phone
        new_student[PEOPLE_NAME] = name
        new_student[PEOPLE_ROLE] = "student"
        if not existing_people.empty:
            convo_id = existing_people.iloc[0, PEOPLE_CONVO]
            if pd.notna(convo_id):
                new_student[PEOPLE_CONVO] = convo_id
        else:
            new_student[PEOPLE_CONVO] = self.new_conversation()
        _append_csv_row(self._path(PEOPLE_CSV), new_student)
        if existing_people.empty:
            self._queue(new_student, f"Hello {name}'s parents! I am your tutor's virtual scheduling assistant! I can help with viewing and rescheduling your appointments for your tutor. If you want to reschedule any appointment, just text me and I'll get it done!")
        return f"New student {name} added."


    def new_conversation(self):
        return self.openai.conversations.create().id
    
    
    #Add new appointment to database
    @_locked
    def add_new_app(self, student_name, day, start_time, end_time):
        if self.check_conflicts(day, start_time, end_time):
            return "conflicts with another appointment, select a different time."
        if not self.find_student(student_name):
            return f"student \'{student_name}\' not found in database. Make sure the student is registered in the database first."

        df = pd.read_csv(self._path(SCHEDULE_CSV))
        id = self._next_id(df)
        new_app = [id, self.student[0], day, start_time, end_time]
        print(new_app)
        _append_csv_row(self._path(SCHEDULE_CSV), new_app)

        ap_start, ap_end = self.convert_24_to_12h(start_time, end_time)
        return f"Appointment for {student_name} on {day}, {ap_start}-{ap_end} added."


    #convert 24 hour time to am/pm time for the azure agent.
    def convert_24_to_12h(self, start_str, end_str):
        obj_start = datetime.strptime(start_str, "%H:%M")
        obj_end = datetime.strptime(end_str, "%H:%M")
        return obj_start.strftime("%I:%M %p"), obj_end.strftime("%I:%M %p")


    #-------------------------------------Text Notifications------------------------------------------------------
    #Queue a text for `recipient` (a people-CSV row). Called by the tool methods ONLY after their write
    #succeeded. Nothing is sent here: foundry_module delivers self.notifications after the turn.
    def _queue(self, recipient, text):
        if recipient is None:
            return None
        if recipient[PEOPLE_ID] == self.user[PEOPLE_ID]:
            return None  #don't send notifications to the person you're already responding to.
        self.notifications.append((
            recipient[PEOPLE_ID],
            recipient[PEOPLE_PHONE],
            recipient[PEOPLE_NAME],
            recipient[PEOPLE_CONVO] if len(recipient) > PEOPLE_CONVO else "",
            text
        ))
        return True


    #who needs to hear about an action the sender took on self.student
    def _other_party(self):
        if self.is_tutor():
            return self.student
        return self.get_tutor()
