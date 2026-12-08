"""
Verifies that every tool schema in init_tools.py matches the Database method it is dispatched to.
Catches the kind of drift where the model sends `phone_number` but the method expects `phone_num`.

    python eval/check_tools.py

Also runs automatically at the start of run_eval.py (before any tokens are spent).
"""
import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def check_tool_schemas():
    """Returns a list of problem strings (empty list = all good)."""
    import init_tools
    from database import Database
    from foundry_module import TOOL_METHODS, TUTOR_ONLY_TOOLS, STUDENT_SELF_ONLY_TOOLS

    problems, seen = [], set()
    for tool in init_tools.build_tools():
        name, schema = tool.name, tool.parameters
        seen.add(name)
        method_name = TOOL_METHODS.get(name)
        if method_name is None:
            problems.append(f"{name}: not in TOOL_METHODS (foundry_module.py), so it can never be dispatched")
            continue
        sig = inspect.signature(getattr(Database, method_name))
        method_params = {p for p in sig.parameters if p != "self"}
        required_by_method = {p for p, v in sig.parameters.items()
                              if p != "self" and v.default is inspect.Parameter.empty}
        props = set(schema.get("properties", {}))
        required = set(schema.get("required", []))

        for p in sorted(props - method_params):
            problems.append(f"{name}: schema sends '{p}' but Database.{method_name} has no such parameter")
        for p in sorted(required_by_method - props):
            problems.append(f"{name}: Database.{method_name} requires '{p}' but the schema never provides it")
        for p in sorted(required - props):
            problems.append(f"{name}: '{p}' is listed as required but is not defined in properties")
        if getattr(tool, "strict", False) and props != required:
            problems.append(f"{name}: strict=True needs every property to be required "
                            f"(missing from required: {sorted(props - required)})")

    for name in sorted(set(TOOL_METHODS) - seen):
        problems.append(f"{name}: in TOOL_METHODS but not defined in init_tools.build_tools()")
    for name in sorted(TUTOR_ONLY_TOOLS - set(TOOL_METHODS)):
        problems.append(f"{name}: in TUTOR_ONLY_TOOLS but not in TOOL_METHODS")
    for name in sorted(STUDENT_SELF_ONLY_TOOLS - set(TOOL_METHODS)):
        problems.append(f"{name}: in STUDENT_SELF_ONLY_TOOLS but not in TOOL_METHODS")
    for tool in init_tools.build_tools():
        if tool.name in STUDENT_SELF_ONLY_TOOLS and "student_name" not in tool.parameters.get("properties", {}):
            problems.append(f"{tool.name}: in STUDENT_SELF_ONLY_TOOLS but has no student_name parameter to check")
    return problems


if __name__ == "__main__":
    probs = check_tool_schemas()
    if probs:
        print("Tool schema problems:")
        for p in probs:
            print("  -", p)
        sys.exit(1)
    print("All tool schemas match their Database methods.")
