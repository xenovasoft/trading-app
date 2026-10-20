# Engine timer

The engine checks the market **every 5 minutes**, once per new 5-minute bar,
which is its smallest timeframe.

## How it runs

GitHub does not fire frequent schedules reliably. Measured on 2026-10-19:
22 scheduled runs in 3 days against 288 intended (8%), a median gap of 199
minutes. No run failed; GitHub simply skipped them.

So `.github/workflows/signal-check.yml` no longer relies on the schedule to
set the pace. Each run loops for 5h35m, checking every 5 minutes, then starts
its own successor with `workflow_dispatch` (the one event a run's built-in
token is allowed to trigger). The schedule stays only as a backup that
restarts the chain if a hand-over is ever lost.

This is free because the repository is **public**: GitHub-hosted runners cost
nothing on public repositories. If the repository is ever made private, the
loop must be removed. It would use about 43,000 Actions minutes a month,
against a private repo's 2,000 free.

## Stop and start

| To | Do |
|---|---|
| Stop everything, including the backup schedule | `gh workflow disable signal-check.yml` |
| Start again | `gh workflow enable signal-check.yml`, then `gh workflow run signal-check.yml` |
| End only the current run | Cancel it in the Actions tab. A cancelled run does not start a successor, though the backup schedule may restart the chain within a few hours. |

Changing this workflow file needs the `workflow` permission on your GitHub
login (`gh auth refresh -h github.com -s workflow`). GitHub requires it for
anything under `.github/workflows/`.

## Check it is working

The terminal's status line and the home screen's demo panel show when the
bot last checked. It should stay under 5 minutes, and turns amber past 15.

```bash
gh run list --workflow=signal-check.yml --limit 5
```

One run should be `in_progress` at any time. Its log shows `check 1`,
`check 2`, … about 5 minutes apart.

## Fallback: an outside timer

If the loop ever has to go (for example the repo turns private), an outside
service can trigger single runs instead. cron-job.org is free:

- **URL:** `https://api.github.com/repos/xenovasoft/trading-app/actions/workflows/signal-check.yml/dispatches`
- **Method:** `POST`, **body:** `{"ref":"main"}`
- **Headers:** `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`,
  `X-GitHub-Api-Version: 2022-11-28`, `User-Agent: signal-engine-timer`
- **Token:** fine-grained, this repository only, **Actions: Read and write**,
  nothing else.

A successful call returns HTTP 204. This exact request was verified on
2026-10-19. With an outside timer, remove the loop from the workflow so each
trigger runs one check.
