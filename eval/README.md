# Agent eval harness

Run from the project root (the folder with `database.py`):

    python eval/run_eval.py --list                  # List all cases (doesn't call the model)
    python eval/run_eval.py                         # Run every case
    python eval/run_eval.py --cases eval/hypothetical_interactions.json --list
    python eval/run_eval.py --cases eval --tag abstention # Run only cases tagged "abstention"
    python eval/run_eval.py --cases eval --case greeting # Run one case by ID
    python eval/run_eval.py --cases eval --tag abstention --runs 5  # Repeat each matching case five times
    python eval/run_eval.py --cases eval --tag tool-selection     #tool selection
    python eval/run_eval.py --cases eval --tag tool-selection --list  #list tool selection cases
    python eval/run_eval.py --cases eval --tag multi-turn
These are real calls to your deployed Foundry agent, so they use tokens.

## Layout

    eval/
      run_eval.py
      hypothetical_interactions.json
      fixtures/default/       shared mock_people_database.csv, mock_schedule.csv, mock_temp_apps.csv
      results/                per-turn results + the raw turn log of each run

## Case format

    {
      "id": "unique_case_id",
      "tags": ["used", "for", "slicing"],
      "user_phone": "13105551111",     // must exist in the fixture people CSV
      "fixture": "default",            // optional, folder under fixtures/
      "turns": [
        {"user": "message", "expect_tool": null},                       // must NOT call a tool
        {"user": "message"},                                            // not scored (filler)
        {"user": "message", "expect_tool": "view_app_arguments",
         "expect_args": {"specificity": 0}}                             // optional, exact match per key
      ]
    }

- `expect_tool: null` means abstention. Key omitted means the turn is sent but not scored.
- `expect_tools` can score multiple first-round tool calls. Set `"ordered": true` for exact call order,
  or omit it/false for an unordered batch. `expect_tools_alternatives` lists additional acceptable batches
  using the same `expect_tools` and `ordered` fields.
- `prior_assistant_message` can seed assistant context before a turn is sent.
- All turns of a case share one conversation, so later turns rely on context from earlier ones.
- `expect_args` is only checked when the right tool was chosen, and only for the keys you list.
  List just the fields that matter (e.g. skip `new_end` if the agent may assume a duration).
- All current cases use the shared `default` fixture, which includes the siblings and pending requests used by
  shared-phone cases. You can add a separate fixture folder and reference it with `"fixture"` when needed.

## What is measured

Based on the tools called in the FIRST model round of each turn (later rounds are follow-ups to tool results):
exact tool-call-set accuracy, abstention accuracy, multi-tool batch accuracy, per-tool precision/recall,
single-tool confusions, multi-tool batch mismatches, accuracy by tag, per-argument accuracy,
run-to-run inconsistency, latency and tokens.

## Things to know

- Fixture column layout (people: id, role, phone, name, convo_id) is inferred from the code. Adjust the
  fixture CSVs and phone numbers in the cases if yours differ.
- Expected args reflect how your agent's instructions define things (e.g. `specificity` values, 24h times).
  If a test fails because the expectation is wrong rather than the agent, edit the case.
- If the agent calls a tool in an unexpected round-1 order (e.g. `view` before `reschedule`), it counts as a
  tool-selection miss. That is usually the useful signal, but loosen the case if either behavior is acceptable.
