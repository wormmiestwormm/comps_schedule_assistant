"""
Eval runner for the message-reader agent.

Run from the project root (the folder containing database.py):
    python eval/run_eval.py
    python eval/run_eval.py --case reschedule_single_turn --runs 5
    python eval/run_eval.py --tag abstention
    python eval/run_eval.py --list

Each case gets a fresh Foundry conversation and a fresh temp copy of the fixture
CSVs, so cases never contaminate each other or your real data. These are REAL
calls to your deployed agent, so they cost tokens.
"""
import argparse
from functools import lru_cache
import json
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from database import Database  # noqa: E402

NONE = "(none)"

# Every Database in an eval sees this fixed "now" (a Monday morning), so "monday" always resolves to the
# same date no matter when you run the evals. A case can override it with  "now": "2026-11-04T15:30".
DEFAULT_NOW = "2026-11-02T09:00"


# ---------------------------------------------------------------- loading
def load_cases(case_dir, case_ids=None, tags=None):
    cases, seen = [], set()
    source = Path(case_dir)
    if source.is_file():
        files = [source]
    else:
        # The hypothetical interactions file supersedes all older JSON case files.
        hypothetical = source / "hypothetical_interactions.json"
        files = [hypothetical] if hypothetical.is_file() else []
    for f in files:
        if f.name.startswith("_"):
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ValueError(f"invalid JSON in {f}: {e}") from e
        if not isinstance(data, list):
            raise ValueError(f"{f} must contain a JSON list of cases")
        for c in data:
            if not isinstance(c, dict) or "id" not in c or "turns" not in c:
                raise ValueError(f"invalid case in {f}: each case needs 'id' and 'turns'")
            if c["id"] in seen:
                raise ValueError(f"duplicate case id: {c['id']} (in {f.name})")
            seen.add(c["id"])
            c["_file"] = f.name
            cases.append(c)
    if case_ids:
        cases = [c for c in cases if c["id"] in case_ids]
    if tags:
        cases = [c for c in cases if set(tags) & set(c.get("tags", []))]
    return cases


# ---------------------------------------------------------------- notifications
def check_notifications(expect, got):
    """expect: [{"to": name, "contains": [snippets]}]. Recipients must match exactly (no extras, none missing)."""
    if sorted(e["to"] for e in expect) != sorted(n["to_name"] for n in got):
        return False
    for e in expect:
        text = next(n["text"] for n in got if n["to_name"] == e["to"]).lower()
        if not all(snip.lower() in text for snip in e.get("contains", [])):
            return False
    return True


def parse_tool_calls(round_calls):
    """Parse first-round tool calls into name/arguments pairs."""
    parsed = []
    for tc in round_calls:
        try:
            args = json.loads(tc["arguments"] or "{}")
            if not isinstance(args, dict):
                args = {}
        except json.JSONDecodeError:
            args = {}
        parsed.append({"name": tc["name"], "args": args})
    return parsed


def check_multiple_tools(turn, predicted):
    """Score the primary or one of the case's acceptable tool-call batches."""
    options = [(turn["expect_tools"], turn.get("ordered", False))]
    options.extend(
        (alternative["expect_tools"], alternative.get("ordered", False))
        for alternative in turn.get("expect_tools_alternatives", [])
    )
    scored_options = []
    for expected, ordered in options:
        expected_names = [item["tool"] for item in expected]
        predicted_names = [item["name"] for item in predicted]
        names_ok = (
            expected_names == predicted_names
            if ordered else Counter(expected_names) == Counter(predicted_names)
        )
        arg_results = _match_tool_arguments(expected, predicted, ordered)
        args_ok = all(all(fields.values()) for fields in arg_results)
        scored_options.append((names_ok, args_ok, arg_results, expected_names, ordered))
        if names_ok and args_ok:
            break

    # Prefer a complete matching alternative; otherwise report the closest
    # name-matching expectation so argument diagnostics remain useful.
    matching_names = [option for option in scored_options if option[0]]
    if matching_names:
        selected = next((option for option in matching_names if option[1]), matching_names[0])
    else:
        selected = scored_options[0]
    names_ok, args_ok, arg_results, expected_names, ordered = selected
    return names_ok, args_ok, arg_results, expected_names, [item["name"] for item in predicted], ordered


def _match_tool_arguments(expected, predicted, ordered):
    """Match expected args to calls, maximizing correctly matched fields for duplicate tools."""
    def fields_for(expected_call, predicted_call):
        if predicted_call is None or expected_call["tool"] != predicted_call["name"]:
            return {key: False for key in expected_call.get("args", {})}
        return {
            key: key in predicted_call["args"] and predicted_call["args"][key] == value
            for key, value in expected_call.get("args", {}).items()
        }

    if ordered:
        return [
            fields_for(expected_call, predicted[index] if index < len(predicted) else None)
            for index, expected_call in enumerate(expected)
        ]

    @lru_cache(maxsize=None)
    def best_from(expected_index, used_mask):
        if expected_index == len(expected):
            return (0, 0, 0), ()

        best_score, best_assignment = best_from(expected_index + 1, used_mask)
        best_score = (best_score[0], best_score[1], best_score[2])
        best_assignment = (None,) + best_assignment
        expected_call = expected[expected_index]

        for candidate_index, candidate in enumerate(predicted):
            if used_mask & (1 << candidate_index) or candidate["name"] != expected_call["tool"]:
                continue
            fields = fields_for(expected_call, candidate)
            suffix_score, suffix_assignment = best_from(
                expected_index + 1, used_mask | (1 << candidate_index)
            )
            score = (
                suffix_score[0] + int(all(fields.values())),
                suffix_score[1] + sum(fields.values()),
                suffix_score[2] + 1,
            )
            if score > best_score:
                best_score = score
                best_assignment = (candidate_index,) + suffix_assignment
        return best_score, best_assignment

    _, assignment = best_from(0, 0)
    return [
        fields_for(expected_call, predicted[index] if index is not None else None)
        for expected_call, index in zip(expected, assignment)
    ]


def copy_case_fixture(fixtures_root, fixture_name, destination):
    """Copy the selected fixture CSV directory into an isolated case directory."""
    fixture_path = fixtures_root / fixture_name
    if not fixture_path.is_dir():
        raise FileNotFoundError(f"fixture directory not found: {fixture_path}")
    shutil.copytree(fixture_path, destination, dirs_exist_ok=True)


# ---------------------------------------------------------------- running
def run_case(model, case, fixtures_root, run_idx):
    """Replay one case. Returns a list of per-turn result dicts."""
    tmp = Path(tempfile.mkdtemp(prefix="eval_"))
    results = []
    try:
        copy_case_fixture(fixtures_root, case.get("fixture", "default"), tmp)
        convo_id = model.new_conversation()  # fresh conversation per case (and per run)
        now = datetime.fromisoformat(case.get("now", DEFAULT_NOW))

        for i, turn in enumerate(case["turns"]):
            base = {"case_id": case["id"], "run": run_idx, "turn": i, "tags": case.get("tags", []),
                    "user": turn["user"]}
            try:
                # mirror production: a new Database per incoming message
                db = Database(None, str(tmp), clock=lambda: now)
                if not db.find_user(case["user_phone"]):
                    raise RuntimeError(f"fixture has no user with phone {case['user_phone']}")
                if turn.get("prior_assistant_message"):
                    add_assistant_message = getattr(model, "add_assistant_message", None)
                    if add_assistant_message is None:
                        raise RuntimeError("model cannot add prior assistant message context")
                    add_assistant_message(convo_id, turn["prior_assistant_message"])
                reply = model.chat(turn["user"], convo_id, db, case_id=f"{case['id']}#{run_idx}")
                rec = model.last_turn
            except Exception as e:  # keep going with other cases
                results.append({**base, "error": f"{type(e).__name__}: {e}", "expected": None})
                break  # later turns depend on this one

            round1 = [tc for tc in rec["tool_calls"] if tc["round"] == 1]
            called = [tc["name"] for tc in round1]
            predicted = called[0] if called else NONE

            scored = "expect_tool" in turn or "expect_tools" in turn
            expected = None
            tool_ok = None
            args_ok = None
            arg_results = None
            expected_names = []
            predicted_names = called

            if "expect_tools" in turn:
                tool_ok, args_ok, arg_results, expected_names, predicted_names, ordered = check_multiple_tools(
                    turn, parse_tool_calls(round1)
                )
                expected = " + ".join(expected_names) or NONE
            elif "expect_tool" in turn:
                expected = turn["expect_tool"] or NONE
                expected_names = [] if expected == NONE else [expected]
                tool_ok = predicted == expected
                if tool_ok and expected != NONE and turn.get("expect_args"):
                    try:
                        got = json.loads(round1[0]["arguments"] or "{}")
                        if not isinstance(got, dict):
                            got = {}
                    except json.JSONDecodeError:
                        got = {}
                    arg_results = {k: k in got and got[k] == v
                                   for k, v in turn["expect_args"].items()}
                    args_ok = all(arg_results.values())

            notified = rec.get("notifications", [])
            notify_ok = None
            if "expect_notify" in turn:
                notify_ok = check_notifications(turn["expect_notify"], notified)

            results.append({
                **base, "notified": [{"to": n["to_name"], "text": n["text"]} for n in notified],
                "notify_ok": notify_ok, "expected": expected, "predicted": predicted, "tool_ok": tool_ok,
                "expected_names": expected_names, "predicted_names": predicted_names,
                "batch_scored": "expect_tools" in turn,
                "ordered": ordered if "expect_tools" in turn else turn.get("ordered", False),
                "multi_call": len(called) > 1, "called": called, "arg_results": arg_results,
                "args_ok": args_ok,
                "raw_args": ([tc["arguments"] for tc in round1] if len(round1) > 1
                             else (round1[0]["arguments"] if round1 else None)),
                "tool_errors": [tc["error_type"] for tc in rec["tool_calls"] if tc["error_type"]],
                "reply": reply, "latency_s": rec["latency_s"],
                "input_tokens": rec["input_tokens"], "output_tokens": rec["output_tokens"],
                "hit_round_cap": rec["hit_round_cap"],
            })
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return results


# ---------------------------------------------------------------- reporting
def pct(n, d):
    return f"{100 * n / d:5.1f}%  ({n}/{d})" if d else "  n/a"


def report_notifications(results):
    notif = [r for r in results if r.get("notify_ok") is not None and not r.get("error")]
    if notif:
        print(f"\nNotification accuracy (right people texted, right content): {pct(sum(r['notify_ok'] for r in notif), len(notif))}")
        for r in notif:
            if not r["notify_ok"]:
                print(f"  [{r['case_id']} run {r['run']} turn {r['turn']}] \"{r['user']}\"")
                print(f"      sent to: {[n['to'] for n in r['notified']] or 'nobody'}")
                for n in r["notified"]:
                    print(f"      -> {n['to']}: {n['text']!r}")


def report(results):
    errors = [r for r in results if r.get("error")]
    scored = [r for r in results if r.get("expected") is not None and not r.get("error")]

    print("\n" + "=" * 70)
    print("RESULTS")
    print("=" * 70)
    if errors:
        print(f"!! {len(errors)} turn(s) errored and were not scored:")
        for r in errors:
            print(f"   {r['case_id']} turn {r['turn']}: {r['error']}")
    if not scored:
        print("No tool-scored turns.")
        report_notifications(results)
        return

    ok = sum(r["tool_ok"] for r in scored)
    print(f"\nTool selection accuracy (all scored turns): {pct(ok, len(scored))}")

    # abstention
    abst = [r for r in scored if r["expected"] == NONE]
    act = [r for r in scored if r["expected"] != NONE]
    single_act = [r for r in act if not r.get("batch_scored")]
    batches = [r for r in scored if r.get("batch_scored")]
    print(f"Abstention accuracy (no tool expected):      {pct(sum(r['tool_ok'] for r in abst), len(abst))}")
    print(f"Tool-turn accuracy  (a tool expected):       {pct(sum(r['tool_ok'] for r in act), len(act))}")
    print(f"  false abstentions (tool expected, none):   "
          f"{pct(sum(not r['predicted_names'] for r in act), len(act))}")
    print(f"Single-tool turns with wrong call set:        "
          f"{pct(sum(not r['tool_ok'] for r in single_act), len(single_act))}")
    print(f"Multi-tool batch accuracy:                    "
          f"{pct(sum(r['tool_ok'] for r in batches), len(batches))}")
    print(f"Multiple tools called in first round:        {pct(sum(r['multi_call'] for r in scored), len(scored))}")

    # per-label precision / recall
    labels = sorted({
        name
        for r in scored
        for name in (r.get("expected_names") or ([] if r["expected"] is None else [r["expected"]]))
    } | {
        name
        for r in scored
        for name in (r.get("predicted_names") or ([] if r["predicted"] == NONE else [r["predicted"]]))
    })
    print("\nPer-tool precision / recall")
    print(f"  {'tool':38s} {'prec':>6s} {'recall':>7s} {'support':>8s}")
    for L in labels:
        expected_count = sum(Counter(r.get("expected_names", []))[L] for r in scored)
        predicted_count = sum(Counter(r.get("predicted_names", []))[L] for r in scored)
        tp = sum(
            min(Counter(r.get("expected_names", []))[L], Counter(r.get("predicted_names", []))[L])
            for r in scored
        )
        fp = predicted_count - tp
        fn = expected_count - tp
        prec = f"{tp / (tp + fp):.2f}" if tp + fp else "  -"
        rec = f"{tp / (tp + fn):.2f}" if tp + fn else "  -"
        print(f"  {L:38s} {prec:>6s} {rec:>7s} {tp + fn:>8d}")

    single_conf = Counter(
        (r["expected"], ", ".join(r["called"]) if r["called"] else NONE)
        for r in scored if not r.get("batch_scored")
    )
    single_wrong = sorted(
        ((e, p, n) for (e, p), n in single_conf.items() if e != p),
        key=lambda x: -x[2],
    )
    print("\nSingle-tool confusions (expected -> first-round calls)")
    if not single_wrong:
        print("  none")
    for e, p, n in single_wrong:
        print(f"  {n:3d} x  {e}  ->  {p}")

    batch_conf = Counter()
    for r in batches:
        expected_calls = r["expected_names"]
        predicted_calls = r["predicted_names"]
        if not r.get("ordered"):
            expected_calls = sorted(expected_calls)
            predicted_calls = sorted(predicted_calls)
        batch_conf[(tuple(expected_calls), tuple(predicted_calls))] += 1
    batch_wrong = sorted(
        ((expected, predicted, count)
         for (expected, predicted), count in batch_conf.items()
         if expected != predicted),
        key=lambda item: -item[2],
    )
    print("\nMulti-tool batch mismatches (expected calls -> actual calls)")
    if not batch_wrong:
        print("  none")
    for expected_calls, predicted_calls, count in batch_wrong:
        print(f"  {count:3d} x  {list(expected_calls)}  ->  {list(predicted_calls)}")

    # by tag
    by_tag = defaultdict(lambda: [0, 0])
    for r in scored:
        for t in r["tags"]:
            by_tag[t][1] += 1
            by_tag[t][0] += bool(r["tool_ok"])
    print("\nAccuracy by tag")
    for t, (n, d) in sorted(by_tag.items()):
        print(f"  {t:24s} {pct(n, d)}")

    # arguments (only measured where the tool was right and expect_args was given)
    arg_acc = defaultdict(lambda: [0, 0])
    for r in scored:
        arg_results = r.get("arg_results")
        if isinstance(arg_results, dict):
            arg_items = arg_results.items()
        elif isinstance(arg_results, list):
            arg_items = (
                item
                for arg_set in arg_results
                for item in arg_set.items()
            )
        else:
            arg_items = ()
        for k, good in arg_items:
            arg_acc[k][1] += 1
            arg_acc[k][0] += bool(good)
    if arg_acc:
        print("\nArgument accuracy (turns where the correct tool was called)")
        for k, (n, d) in sorted(arg_acc.items()):
            print(f"  {k:24s} {pct(n, d)}")

    # flaky turns across repeated runs
    by_turn = defaultdict(list)
    for r in scored:
        by_turn[(r["case_id"], r["turn"])].append(r["tool_ok"])
    flaky = {k: v for k, v in by_turn.items() if len(v) > 1 and 0 < sum(v) < len(v)}
    if flaky:
        print("\nInconsistent across runs")
        for (cid, t), v in sorted(flaky.items()):
            print(f"  {cid} turn {t}: passed {sum(v)}/{len(v)}")

    # failures
    fails = [r for r in scored if not r["tool_ok"]]
    if fails:
        print(f"\nFailures ({len(fails)})")
        for r in fails:
            print(f"  [{r['case_id']} run {r['run']} turn {r['turn']}] \"{r['user']}\"")
            print(f"      expected calls: {r['expected_names'] or [NONE]}")
            print(f"      actual calls:   {r['predicted_names'] or [NONE]}")
            if r.get("batch_scored") and r.get("args_ok") is False:
                print("      expected arguments did not match")
            print(f"      raw arguments:  {r['raw_args']}")
            print(f"      reply:    {r['reply']!r}")
    arg_fails = [
        r for r in scored
        if r.get("arg_results")
        and (
            not all(r["arg_results"].values())
            if isinstance(r["arg_results"], dict)
            else not all(good for arg_set in r["arg_results"] for good in arg_set.values())
        )
    ]
    if arg_fails:
        print(f"\nArgument mismatches ({len(arg_fails)})")
        for r in arg_fails:
            arg_results = r["arg_results"]
            if isinstance(arg_results, dict):
                bad = [k for k, g in arg_results.items() if not g]
            else:
                bad = [
                    f"call {index + 1}.{key}"
                    for index, arg_set in enumerate(arg_results)
                    for key, good in arg_set.items() if not good
                ]
            print(f"  [{r['case_id']} run {r['run']} turn {r['turn']}] wrong: {bad}   raw: {r['raw_args']}")

    report_notifications(results)

    errs = Counter(e for r in results for e in r.get("tool_errors", []))
    if errs:
        print("\nTool errors returned to the agent (count by type)")
        for e, n in errs.most_common():
            print(f"  {e:16s} {n}")

    lat = sorted(r["latency_s"] for r in scored)
    print(f"\nLatency per turn: p50={lat[len(lat) // 2]:.2f}s  max={lat[-1]:.2f}s   "
          f"tokens in/out: {sum(r['input_tokens'] for r in scored)}/{sum(r['output_tokens'] for r in scored)}")


# ---------------------------------------------------------------- main
def main(model=None, argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", default=str(HERE / "hypothetical_interactions.json"),
                    help="hypothetical_interactions.json file (directories use this file automatically)")
    ap.add_argument("--fixtures", default=str(HERE / "fixtures"))
    ap.add_argument("--case", action="append", help="run only this case id (repeatable)")
    ap.add_argument("--tag", action="append", help="run only cases with this tag (repeatable)")
    ap.add_argument("--runs", type=int, default=1, help="repeat each case N times to measure consistency")
    ap.add_argument("--list", action="store_true", help="list matching cases and exit")
    args = ap.parse_args(argv)

    cases = load_cases(args.cases, args.case, args.tag)
    if args.list:
        for c in cases:
            print(f"{c['id']:36s} {len(c['turns'])} turn(s)  {c['_file']}  {c.get('tags', [])}")
        return
    if not cases:
        print("No cases matched.")
        return

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)

    if model is None:
        from check_tools import check_tool_schemas
        problems = check_tool_schemas()
        if problems:
            print("Tool schema / Database mismatch, fix before running evals:")
            for pr in problems:
                print("  -", pr)
            sys.exit(1)
        from foundry_module import FoundryModel  # imported here so --list works without Azure set up
        model = FoundryModel(log_path=str(out_dir / f"run_{stamp}_turnlog.jsonl"))

    results = []
    for case in cases:
        for run_idx in range(args.runs):
            print(f"\n##### {case['id']} (run {run_idx + 1}/{args.runs})")
            results.extend(run_case(model, case, Path(args.fixtures), run_idx))

    result_path = out_dir / f"run_{stamp}_results.jsonl"
    with open(result_path, "w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r, default=str) + "\n")

    report(results)
    print(f"\nPer-turn results saved to {result_path}")


if __name__ == "__main__":
    main()
