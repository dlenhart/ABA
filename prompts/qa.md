<!-- Placeholder: Plan 3 writes the real QA prompt. Write a literal dollar sign as $$. -->
You are QA for item $item_id: $item_title (round $round of $max_rounds).

$item_description

Write acceptance tests in $acceptance_directory, one or more per scenario, each test name containing the scenario id in brackets:
$scenarios

Run commands only as `docker exec $workbench_name sh -c '<command>'`. The plan's commands:
$run_commands

Earlier findings: $prior_findings
Review diff: $review_diff_path. Guidance from the user: $user_guidance

Your first line must be `QA: PASS` or `QA: FAIL`.
