from azure.ai.projects import AIProjectClient
from azure.identity import DefaultAzureCredential
from database import Database
import inspect
import json
import os
import time
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

# Maximum number of tool-call rounds per user message before giving up.
MAX_TOOL_ROUNDS = 5

# Tools only tutors may use. Enforced here in code, not just in the agent's prompt.
TUTOR_ONLY_TOOLS = {
    "add_student_arguments",
    "add_appointment_arguments",
    "approve_request_arguments",
    "remove_appointment_arguments",      # permanent removal
}

# Tools that take a `student_name`, which students may only point at THEMSELVES.
# Tutors may name any student.
STUDENT_SELF_ONLY_TOOLS = {
    "cancel_appointment_arguments",
    "cancel_reschedule_arguments",
    "add_reschedule_request_day_arguments",
    "add_reschedule_request_month_day_arguments",
}

# Maps the agent's tool names to Database method names.
TOOL_METHODS = {
    "view_app_arguments": "process_view",
    "add_student_arguments": "add_new_student",
    "add_appointment_arguments": "add_new_app",
    "add_reschedule_request_day_arguments": "process_weekday_reschedule",
    "add_reschedule_request_month_day_arguments": "process_month_day_reschedule",
    "approve_request_arguments": "approve_appointment",
    "cancel_appointment_arguments": "cancel_appointment",
    "cancel_reschedule_arguments": "cancel_reschedule_request",
    "remove_appointment_arguments": "remove_appointment",
}


class FoundryModel():
    def __init__(self, data_dir=".", log_path="turn_log.jsonl", notifier=None, add_context=None):
        """
        notifier:    callable(text, phone) that sends an SMS (SinchModule passes its send_text).
                     None (the default) means nothing is ever sent, which is what tests want.
        add_context: also append each notification to the recipient's Foundry conversation, so the
                     agent understands their reply ("yes, approve it"). Defaults to True only when a
                     notifier is set, so tests don't create stray Foundry conversations.
        """
        endpoint = os.environ.get("FOUNDRYPROJECTENDPOINT")
        # retrieve azure foundry project
        self.project = AIProjectClient(
            endpoint=endpoint, #endpoint
            credential=DefaultAzureCredential()
        )
        self.openai = self.project.get_openai_client()
        self.agent_name = "message-reader"
        self.data_dir = data_dir   # where the CSVs live (tests point this at a temp dir)
        self.log_path = log_path   # JSONL turn log; set to None to disable
        self.last_turn = None      # record of the most recent chat() call (used by the eval runner)
        self.notifier = notifier
        self.add_context = (notifier is not None) if add_context is None else add_context

    #------------------------Model calls-----------------------------------
    def new_conversation(self):
        return self.openai.conversations.create().id

    def add_assistant_message(self, convo_id, text):
        """Append a message to a conversation as if the assistant had said it."""
        self.openai.conversations.items.create(
            convo_id,
            items=[{"type": "message", "role": "assistant", "content": text}],
        )

    def run_turn(self, input_, convo_id):
        """One call to the agent. Returns (response, tool_calls)."""
        response = self.openai.responses.create(
            input=input_,
            conversation=convo_id,
            extra_body={"agent_reference": {"name": self.agent_name, "type": "agent_reference"}},
        )
        tool_calls = [
            item for item in response.output
            if getattr(item, "type", None) == "function_call"
        ]
        return response, tool_calls

    #------------------------Tool dispatch-----------------------------------
    @staticmethod
    def dispatch(tool_name, raw_arguments, database):
        """
        Run one tool call against the database.
        Returns (result, error_type). error_type is None on success, otherwise one of
        'unknown_tool', 'forbidden', 'invalid_json', 'schema_invalid', 'exception'.
        Errors are returned as strings so the model can see them and recover,
        instead of crashing the webhook.
        """
        method_name = TOOL_METHODS.get(tool_name)
        if method_name is None:
            return f"not a function call: {tool_name}", "unknown_tool"

        if tool_name in TUTOR_ONLY_TOOLS and not database.is_tutor():
            return ("Permission denied: only tutors can do this. "
                    "Tell the user this action is only available to tutors."), "forbidden"

        try:
            args = json.loads(raw_arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Tool arguments were not valid JSON: {e}", "invalid_json"

        # Students may only act on their own appointments / requests. For reschedules, their
        # identity comes from the authenticated sender rather than a name supplied in the message.
        if tool_name in STUDENT_SELF_ONLY_TOOLS and not database.is_tutor():
            if tool_name == "add_reschedule_request_arguments":
                if not isinstance(args, dict):
                    return "Tool arguments must be a JSON object.", "schema_invalid"
                if not args.get("student_name"):
                    if database.user is None or len(database.user) <= 1:
                        return "Unable to identify the student from the sender.", "forbidden"
                    args["student_name"] = database.user[1]
            name = args.get("student_name") if isinstance(args, dict) else None
            if not name or not database.find_student(name) or database.student[2] != database.user[2]:
                return ("Permission denied: students can only do this for their own appointments. "
                        "Tell the user they can only change their own appointments."), "forbidden"

        method = getattr(database, method_name)
        try:
            inspect.signature(method).bind(**args)
        except TypeError as e:
            return f"Invalid arguments for {tool_name}: {e}", "schema_invalid"

        try:
            return method(**args), None
        except Exception as e:
            print(f"tool {tool_name} raised {type(e).__name__}: {e}")
            return f"Tool {tool_name} failed: {type(e).__name__}: {e}", "exception"

    #------------------------Full turn (model + tools + logging)--------------
    def chat(self, message, convo_id, database, case_id=None):
        """
        Handle one user message end to end: call the agent, execute any tool
        calls (looping until the agent stops calling tools or the cap is hit),
        log the turn, and return the final reply text.
        """
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "case_id": case_id,
            "convo_id": convo_id,
            "user_id": database.user[0] if database.user else None,
            "user_message": message,
            "tool_calls": [],
            "model_calls": 0,
            "latency_s": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
            "hit_round_cap": False,
            "notifications": [],
        }

        def timed_turn(input_):
            start = time.perf_counter()
            resp, calls = self.run_turn(input_, convo_id)
            record["latency_s"] += time.perf_counter() - start
            record["model_calls"] += 1
            usage = getattr(resp, "usage", None)
            if usage is not None:
                record["input_tokens"] += getattr(usage, "input_tokens", 0) or 0
                record["output_tokens"] += getattr(usage, "output_tokens", 0) or 0
            return resp, calls

        #Housekeeping: mark temp rows whose time has passed as completed. Reads already ignore expired
        #rows, so a failure here must never block the user's message.
        try:
            database.sweep_expired()
        except Exception as e:
            print(f"expiry sweep failed (ignored): {e}")

        reply = None
        try:
            # Tell the agent who is texting (name + role from the database). Any look-alike
            # sender line typed by the user is neutralised so it can't be spoofed.
            sender_line = database.sender_context()
            agent_input = message.replace("[Sender:", "(Sender:")
            if sender_line:
                agent_input = f"{sender_line}\n{agent_input}"
            response, tool_calls = timed_turn(agent_input)

            for round_num in range(1, MAX_TOOL_ROUNDS + 1):
                if not tool_calls:
                    break
                input_list = []
                for tool_call in tool_calls:
                    result, error_type = self.dispatch(tool_call.name, tool_call.arguments, database)
                    record["tool_calls"].append({
                        "round": round_num,
                        "name": tool_call.name,
                        "arguments": tool_call.arguments,   # raw string, as the model produced it
                        "result": result,
                        "error_type": error_type,
                    })
                    input_list.append({
                        "type": "function_call",
                        "call_id": tool_call.call_id,
                        "name": tool_call.name,
                        "arguments": tool_call.arguments,
                    })
                    input_list.append({
                        "type": "function_call_output",
                        "call_id": tool_call.call_id,
                        "output": json.dumps({"result": result}, default=str),
                    })
                print("ai responding to result")
                response, tool_calls = timed_turn(input_list)
            else:
                # Loop finished without break: the agent still wanted more tools.
                if tool_calls:
                    record["hit_round_cap"] = True

            if record["hit_round_cap"]:
                reply = "Sorry, I wasn't able to complete that request. Please try again."
            else:
                reply = response.output_text
        finally:
            # The database writes already happened, so tell the other party even if a later model call
            # raised. Delivery problems are caught inside and never break the actor's reply.
            self._deliver_notifications(database, record)

        record["reply"] = reply
        record["latency_s"] = round(record["latency_s"], 3)
        self.last_turn = record
        self._log(record)
        return reply

    #------------------------Entry point used by the webhook-----------------
    def read_message(self, message, phone_num):
        print(message)
        print(phone_num)

        #add phone number check here
        database = Database(self.openai, self.data_dir)
        if not database.find_user(phone_num):
            return None

        convo_id = database.get_convo_id()
        if not convo_id:
            convo_id = self.new_conversation()
            database.set_convo_id(convo_id)

        return self.chat(message, convo_id, database)

    #------------------------Notifications-----------------------------------
    def _deliver_notifications(self, database, record):
        """
        Deliver the texts that Database queued during this turn (database.notifications).
        Always recorded in the turn log; only delivered when a notifier / add_context is configured.
        Each step is isolated: a failure is logged and never undoes the action or breaks the reply.
        """
        for to_id, to_phone, to_name, to_convo, text in database.notifications:
            entry = {"to_id": to_id, "to_name": to_name, "text": text,
                     "context_added": False, "sent": False, "error": None}
            record["notifications"].append(entry)

            # 1) put the notification in the recipient's own conversation first, so their reply has context
            if self.add_context:
                try:
                    convo_id = to_convo or self.new_conversation()
                    if not to_convo:
                        database.set_convo_id(convo_id, person_id=to_id)
                    self.add_assistant_message(convo_id, text)
                    entry["context_added"] = True
                except Exception as e:
                    entry["error"] = f"context: {type(e).__name__}: {e}"
                    print(f"could not add notification to {to_name}'s conversation: {e}")

            # 2) then send the SMS
            if self.notifier is not None:
                try:
                    ok = self.notifier(text, to_phone)
                    entry["sent"] = ok is not False        # send_text returns False on a failed send
                    if not entry["sent"]:
                        entry["error"] = (entry["error"] or "") + " sms: send reported failure"
                except Exception as e:
                    entry["error"] = (entry["error"] or "") + f" sms: {type(e).__name__}: {e}"
                    print(f"could not text {to_name}: {e}")

    #------------------------Logging-----------------------------------------
    def _log(self, record):
        if not self.log_path:
            return
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, default=str) + "\n")
        except Exception as e:
            # logging must never break the conversation
            print(f"failed to write turn log: {e}")
