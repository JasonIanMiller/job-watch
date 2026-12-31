# job-watch

Searches for jobs on a schedule, has Claude screen each new one against your own written
rules, and puts a notice in your inbox when one fits.

You write the rules in plain language. The watch searches a job-search service, drops the
titles and places you've ruled out, and asks Claude to judge what's left. It labels each job
**Strong**, **Check**, or **Outside**, with the line from the posting that decided it. It runs
on your Windows PC.

**Credit.** Designed and directed by Jason Miller. Built with Claude Code.

## Read this first

- **It needs a paid Claude plan**: Pro, Max, or Ultra. Each job screened uses some of that plan's
  usage limits, which you share with everything else you do in Claude.
- **It needs a JSearch account.** JSearch is a job-search service sold through RapidAPI. On
  December 27, 2026, its free plan gave 200 requests a month, with a hard limit and no credit
  card. Check the [current plans](https://rapidapi.com/letscrape-6bRBa3QguO5/api/jsearch/pricing)
  yourself.
- **Read JSearch's [terms](https://www.openwebninja.com/terms) before you sign up.** Its results
  come from Google for Jobs and other job sites. The terms leave you responsible for those
  sites' own terms and for privacy law.
- **Claude can be wrong.** A label is a reason to read a posting, or to skip one. Look through
  the Outside jobs now and then.
- **It only finds jobs.** It doesn't apply, fill in forms, or contact anyone.

## What a notice looks like

```text
Subject: Job watch: 2 new (W0001 Strong; W0005 Check, home area)

W0001  Strong
Sample Botanical Society: Director of Horticulture
Where: Not stated · Remote
Posted: 2026-12-28 05:00 CST
Pay: $68,000 - $82,000 per year
Apply: https://jobs.sample.invalid/a
Posting file: C:\Users\you\Job Watch\packets\W0001.md

W0005  Check
Sample Community Garden: Senior Gardener
Where: Chatham, IL · On site
Posted: 2026-12-28 05:00 CST
Pay: $68,000 - $82,000 per year
Apply: https://jobs.sample.invalid/f
Flags:
  - Level: leads no one — "This role has no direct reports."
Posting file: C:\Users\you\Job Watch\packets\W0005.md
```

You also get a summary on each of your watch days, even when nothing was found. If it doesn't
come, something is wrong.

## How it decides

1. **Search.** It runs your searches at the times you set.
2. **Filter.** Titles and places you've ruled out are dropped before Claude is called. So are
   scraper copies, if you turn that on.
3. **Skip what you have.** A job already in your own tracker isn't screened. That's optional.
4. **Screen.** Claude judges level, pay, travel, location, type of job, and the gaps in your
   experience, using the rules you wrote.
5. **Check the quotes.** If a quote behind an Outside isn't in the posting, the job becomes
   Check, and the notice says so.
6. **Label.** Code works out the label from those results. A job from a company on your list is
   Outside.

A company matches your list only by its name in the posting. A mention in the text never counts.
A number code before the name, as in "020 Summit, Inc.", is ignored.

**Scraper copies** are listings from sites that copy other sites' jobs and give their own name as the
employer. Set `reject_scraper_copies = true` in `sources.toml` to drop them. A listing is dropped when
the site's name and the employer's name are the same, and that name isn't in the job's link.

## Try it first

This uses made-up jobs. It needs no accounts, and it uses no network. Do step 1 of the setup,
then run:

```powershell
& $py -B tools\demo_dryrun.py
```

It prints where it saved the sample notices.

## What you need

- Windows 11, with Python 3.15 from [python.org](https://www.python.org/downloads/windows/).
  Nothing else was tested.
- Claude Code, from its [native Windows installer](https://code.claude.com/docs/en/setup), signed
  in with a Pro, Max, or Ultra plan. The npm version won't work: it cuts off long rules.
- A JSearch key.
- A mailbox that allows IMAP with a password. Many providers need an app password. A provider
  that allows only OAuth sign-in for IMAP won't work.
- Excel for Windows, if you want the workbook. It's optional.

## Set up

Put this folder where it will stay, because the scheduled task points to it. Then open PowerShell
in it.

**1. Make the Python environment.** The last line sets a shortcut that the other commands use. Run
it again in each new PowerShell window.

```powershell
python -m venv "$env:LOCALAPPDATA\job-watch\venv"
```

```powershell
& "$env:LOCALAPPDATA\job-watch\venv\Scripts\python.exe" -m pip install -r requirements.txt
```

```powershell
$py = "$env:LOCALAPPDATA\job-watch\venv\Scripts\python.exe"
```

**2. Copy the two example files.**

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\Job Watch"
```

```powershell
Copy-Item sources.example.toml "$env:USERPROFILE\Job Watch\sources.toml"
```

```powershell
Copy-Item rulebook.example.md "$env:USERPROFILE\Job Watch\rulebook.md"
```

**3. Edit your copies.** Notes in each file explain it.

| File | What's in it |
|---|---|
| `sources.toml` | Your searches, schedule, mailbox, alerts, and the people you know at companies |
| `rulebook.md` | Your screening rules, and the titles, places, and companies to drop |

Set `quota_reset` in `sources.toml`. Until you do, the watch refuses to search.

**4. Save your JSearch key and your mailbox password.** They go in Windows Credential Manager,
never in a file.

```powershell
powershell -ExecutionPolicy Bypass -File .\set_secret.ps1 search-key
```

```powershell
powershell -ExecutionPolicy Bypass -File .\set_secret.ps1 mail
```

**5. Check your settings.** This also checks how Claude Code is signed in. It searches nothing and
screens nothing.

```powershell
& $py -B -m jobwatch check --live --billing
```

Look for two lines that say `PASS`. A line that starts with `CONFIG ERROR` names the setting to
fix.

**6. Try one real search.** The first command lists the test searches and sends nothing. The second
sends one, which uses 1 request.

```powershell
& $py -B -m jobwatch testplan
```

```powershell
& $py -B -m jobwatch testplan --live --step 1
```

**7. Test your mailbox.** This shows the message and sends nothing. The last line it prints is the
command that files it.

```powershell
& $py -B -m jobwatch appendtest
```

**8. Choose the model.** Nothing is screened until you set `model` and `effort` in `sources.toml`.
See [Choosing the model](#choosing-the-model). Then turn off usage credits for your Claude account,
or set a spend limit you accept. With them on, use past your plan's limits costs money.

**9. Run it once.** This is the real thing. During your hours, it searches, screens, and files
notices.

```powershell
& $py -B -m jobwatch run --live
```

**10. Schedule it.** The first command shows the exact task and creates nothing. The second creates
it, turned off.

```powershell
powershell -ExecutionPolicy Bypass -File .\tools\create_task.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File .\tools\create_task.ps1 -Create
```

This one turns it on:

```powershell
Enable-ScheduledTask -TaskName job-watch
```

The task starts every 15 minutes, every day. Your settings decide what happens then, so changing
your hours never means changing the task. It runs only while you're signed in and the PC is awake.
A missed search runs once when the PC is back.

## The workbook

The optional Excel workbook lists every match from the last 30 days. Pick a reason in its
**Dismiss** column and save, and the watch stops treating that job as open. The watch reads the
workbook and never writes to it.

Build it with Excel closed, after the first real run:

```powershell
powershell -ExecutionPolicy Bypass -File .\tools\build_workbook.ps1
```

It won't replace a workbook that's already there.

## The day report

One page that shows how the watch did on a day: searches, requests used, jobs screened, messages,
and problems. Double-click `tools\Job Watch Day.cmd`. It only reads, and it opens in your browser.

For another day:

```powershell
& $py -B -m jobwatch.day --date 2026-12-28
```

- **OK** means there was no problem. **ATTENTION** lists each one and what to do.
- **(guess)** means the log gives no reason, so the page is guessing.
- **Copy for Claude** copies the whole report as text, so you can ask Claude about it.

## Commands

Every command is a dry run unless you add `--live`. A dry run replays saved searches, uses a
stand-in for Claude, and saves messages as files.

| Command, after `& $py -B -m jobwatch` | What it does |
|---|---|
| `check --live` | Checks your settings and whether the month fits your quota |
| `run --live` | One run, now |
| `report --live` | How useful the results have been |
| `report --live --week 2026-12-28` | Everything seen that week, with why each job was dropped |
| `rescreen --live --ids W0001,W0002 --max 2` | Shows the cost of screening again. Add `--yes` to do it |
| `credits --live` | The latest requests counted against your quota |
| `testplan --live --step 2` | The next step of the test searches in `test_plan.toml` |

**To pause,** set `paused = true` in `sources.toml`. Searches and screening stop, and the daily
summary goes on. **To stop everything,** run
`Disable-ScheduledTask -TaskName job-watch`.

## Choosing the model

Use a full Haiku, Sonnet, or Opus model ID, such as `claude-haiku-5-5`. Fable models aren't
accepted.

You can choose one yourself, or measure. `calibrate` compares 13 pairs of Claude 5.5 models and
effort levels on postings from your own searches:

1. `calibrate testset` collects the postings, and `calibrate export` prepares them for labeling.
2. You label them, or have Claude do it in a chat and review what it marks Outside.
3. `calibrate run` screens them with each pair. `calibrate report` names the cheapest pair that
   never marked a good job Outside, along with its other measures.

It can take several hundred Claude calls. It shows the count first, runs only outside your watch
hours, and needs your recorded approval. `& $py -B -m jobwatch calibrate --help` lists the steps.

With the author's own rules, which aren't the ones in the example, it picked `claude-sonnet-5-5`
at low effort. Yours may differ.

## What keeps it from overspending

- It adds up the month's searches first, and refuses to search if they won't fit your quota.
- It counts every request itself and compares that with JSearch's count. If they don't match, it
  stops searching and tells you.
- After a quota error, it doesn't try again until your next watch day.
- `daily_cap` limits the Claude calls in a day. A usage limit stops screening until your next watch
  day.
- It uses only a Pro, Max, or Ultra sign-in. If Claude Code would use an API key, it screens
  nothing.

## Safety and privacy

- **Your mailbox:** the watch adds its own messages to your inbox. It never reads, moves, or
  deletes mail, and it never sends mail to anyone.
- **Your key and password** stay in Windows Credential Manager. They're never logged or saved in a
  file.
- **On your PC:** results, logs, and copies of every search result are in
  `%LOCALAPPDATA%\job-watch`, and stay until you delete them. The watch won't keep them in OneDrive
  or in `%USERPROFILE%\Google Drive`. Your settings, posting files, and workbook are in
  `%USERPROFILE%\Job Watch`, which can sync.
- **What leaves your PC:** JSearch gets your search words, with any place or company names in
  them. Claude gets sections 1 to 5 of your rulebook and the posting. Your mail provider gets the
  notices.
- **What Claude doesn't get:** section 6 of your rulebook, your company list, your referral
  contacts, and your tracker. Keep company names out of sections 1 to 5.
- **Text from postings isn't trusted.** Claude runs with no tools and is told to ignore
  instructions in a posting. A posting can't add a formula to the workbook.

## Limits

- It works for US jobs only, with a home area in one state.
- JSearch decides what's found. It can miss jobs, or list one late.
- If a staffing firm posts the job, your company list sees only the firm's name.
- A number that's part of a company's name can be ignored too: "Lanterns, Inc." on your list also
  matches "84 Lanterns".
- `reject_scraper_copies` misses a scraper whose link has its name in it. It could also drop a real
  employer that lists its own jobs on a link without its name. The daily summary counts what it
  dropped by site, so look there now and then. Dropped copies still take up places in the search
  results.
- A mail app may not alert you to these messages, because they don't arrive the usual way. Step 7
  shows whether yours does.
- Your mailbox address is in `sources.toml`. If that file has a mistake before it has ever loaded,
  the watch can't send you a message about it. The log has the error.
- Windows limits a command's length, so sections 1 to 5 of your rulebook need to stay under about
  25,000 characters.

## Troubleshooting

Start with the day report, or `check --live`. The log is
`%LOCALAPPDATA%\job-watch\logs\watch.log`.

| What you see | What to do |
|---|---|
| Nothing runs | Run `check --live`. Look for `CONFIG ERROR`, `REFUSE`, `paused = true`, or a hold |
| `unknown setting` | The name is misspelled, or it's in the wrong section. The message lists the right ones |
| "not configured" | Set `model` and `effort` under `[screening]` |
| "billing-source check refused" | Run `claude auth status`. Sign in with a Pro, Max, or Ultra plan, and remove any API key |
| Jobs stay unscreened | See the last screener error in the summary. A Claude Code update may have changed something |
| "searches held", or "credit count mismatch" | Compare the count with your RapidAPI dashboard. If the dashboard shows the same number or 1 less, run `credits --live --clear-hold`. If it shows more, first run `credits --live --add N` with the difference. If it shows 2 or more fewer, find out why first |
| "vendor count is 1 behind" | Nothing. JSearch's count is sometimes late |
| "Tracker check skipped" | The tracker couldn't be read. Check its path, its sheet name, and its columns |
| The workbook doesn't refresh | Allow data connections when Excel asks |
| The task's last result isn't 0 | `267011` means it hasn't run yet. For anything else, read the log |
| "did not find executable" | Python was moved or upgraded. Delete `%LOCALAPPDATA%\job-watch\venv` and do step 1 again |

## What was tested

On December 27, 2026, on Windows 11 with Python 3.15.3:

- **This folder's 416 tests**, run again on December 31, which use made-up jobs, people, and
  companies. They ran with the network, saved passwords, and the real Claude Code blocked. They
  cover the settings, the filters, the quota rules, the labels, the messages, damaged workbooks,
  the day report, and `calibrate`.
- **The demo** in this README, run again on December 31.
- **The labels** from 6,000 made-up screenings, compared with the author's private version. All of
  them matched.
- **The scheduled task's definition**, which Windows accepted. The task wasn't created.
- **The workbook**, on December 29, in Excel 16 with made-up jobs: building it, refreshing and
  sorting it, and keeping each Dismiss and Note on its own row.

**Not tested with this public copy:**

- A real search, a real screening, or a real mailbox. The private version has done all three.
- How well Claude screens with this copy's instructions, which were edited for release.
- A Max or Ultra sign-in. The plan name Claude Code reports for each is a guess, so one of them
  could be refused.
- Saving a key or password, the scheduled task running on its own, and Windows 10.

Run the tests with:

```powershell
& $py -B -m unittest discover -s tests
```

## Remove it

```powershell
Unregister-ScheduledTask -TaskName job-watch
```

```powershell
cmdkey /delete:job-watch-search-key
```

```powershell
cmdkey /delete:job-watch-mail
```

Then delete `%LOCALAPPDATA%\job-watch`, `%USERPROFILE%\Job Watch`, and this folder. Notices stay in
your inbox. Cancel your JSearch plan on RapidAPI if you no longer need it.

## License

MIT. See [LICENSE](LICENSE).

This isn't connected with Anthropic, JSearch, RapidAPI, or Microsoft.
