# Starting runs from osaid-review

Nothing is set up there yet. It needs three things, none of them in this repository:

1. The GitHub App its `trio-harness` connection uses, installed on `jwoglom/controlx2-test-harness`.
2. Its App for reading pull requests, able to read `jwoglom/controlX2`.
3. A project in `webapp/config/projects.toml`. This is a starting point, never loaded by osaid-review:

```toml
[projects.controlx2]
name = "controlX2"
access = [{ permission = "write" }]
root = "jwoglom/controlX2"
base_branch = "main"
discover = "none"

[projects.controlx2.run_comments]
post = true

[projects.controlx2.strategies.emulator]
label = "Emulator test"
summary = "Builds the pull request's phone app and runs it on an Android emulator against a simulated Mobi."
result = "osaid_review_result"

[projects.controlx2.strategies.emulator.pr_inputs]
root = { controlx2 = "{pr.url}" }

[projects.controlx2.strategies.emulator.fixed_inputs]
post_comment = "false"              # osaid-review posts the comment itself

[[projects.controlx2.strategies.emulator.fields]]
input = "agent_instructions"
label = "What to test"
type = "text"
max_length = 10000

[projects.controlx2.strategies.emulator.runners.actions]
driver = "github_workflow"
label = "GitHub Actions"
runs_on = "GitHub-hosted Linux runners, through jwoglom/controlx2-test-harness"
typical_minutes = [20, 60]
max_per_user = 6
limit_hours = 6
connection = "trio-harness"
repo = "jwoglom/controlx2-test-harness"
workflow = "controlx2-e2e.yml"
ref = "main"
job = "e2e"
```

The result it reads is the `osaid-review-result` artifact, which `harness/report.py` writes.
