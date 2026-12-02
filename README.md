# Zepuppeteer

Zepuppeteer runs reusable **Python + Playwright driver workflows in persistent
Camoufox profiles**. Each account keeps its own cookies and website sessions.
The runner opens one profile, executes its ordered tasks, records results, and
closes the browser before continuing. `colab_driver*` workflows use Camoufox's
Firefox build and Playwright; `colab_human*` workflows use normal Camoufox
with local screenshots and OS input, sharing the same saved account profile.
All browser sessions use visible windows on your desktop or VNC display.

## Quick start

Requires Python 3.10+ and a normal desktop user account. Run these commands from
the repository root:

```bash
# Native dependencies, including WireGuard VPN checks (Ubuntu/Debian).
sudo apt-get update
sudo apt-get install -y curl ca-certificates wireguard-tools iproute2 util-linux procps

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip install -e .
python -m zepuppeteer install
python -m camoufox fetch

mkdir -p profiles/account-1/src profiles/account-2/src
cp examples/profile.toml profiles/account-1/profile.toml
cp examples/profile.toml profiles/account-2/profile.toml

# Inspect exactly which profiles and tasks would run.
python -m zepuppeteer --profiles-dir ./profiles --dry-run

# Execute the local demo in your desktop or VNC session.
python -m zepuppeteer --profiles-dir ./profiles --task examples/demo_task.py

# Inspect persisted results.
python -m zepuppeteer history
```

The app install command creates or updates `data/runs.sqlite` in the checkout.
The scheduler, Telegram, history, and profile recovery find that same file from
any working directory. Reinstalling preserves existing runs, schedules, and pauses.
The scheduler service installer runs this database setup automatically.
For a wheel installation outside a checkout, the database lives in
`$XDG_STATE_HOME/zepuppeteer/runs.sqlite`, which defaults to
`~/.local/state/zepuppeteer/runs.sqlite`.

Alternatively, use `uv sync --locked --link-mode copy`, then `uv run zepuppeteer install`.
Prefix further Python commands with `uv run`.
`uv.lock` pins dependencies. Python 3.10 uses `tomli` for TOML parsing; newer
Python versions use the built-in `tomllib`.

If `python -m camoufox fetch` reports `No module named camoufox`, check the
interpreter: the Cloudspace/Conda `python` is separate from this repository's
`.venv`. Activate it with `source .venv/bin/activate`, or use its Python directly
from the repository root:

```bash
.venv/bin/python -m camoufox fetch
.venv/bin/python -m zepuppeteer createProfile PROFILE --browser camoufox
.venv/bin/python -m zepuppeteer openProfile PROFILE
```

If `.venv` has not been installed yet, run `uv sync --locked` first. Install
the project's dependencies before fetching the browser; the fetch command
downloads browser assets, not the Python package itself.

Some Studio environments set `UV_LINK_MODE=symlink`. When the package cache is
temporary, those links break after the cache is cleared. Use `--link-mode copy`
when installing or updating dependencies. To repair an existing environment:

```bash
uv sync --locked --extra human --reinstall --link-mode copy
```

Driver execution fetches a missing Camoufox browser with `python -m camoufox fetch`.
Use `--no-install` to require an existing installation, or
`--executable /path/to/camoufox-bin` to choose a Camoufox binary. A separate
`playwright install` download is unnecessary. The lockfile pairs Camoufox 0.5.9
with a supported Playwright version. Keep both dependencies synchronized.

Driver logins live in `profiles/<id>/camoufox/`, separate from Brave data in
`src/` or a configured native Brave profile. Existing Chromium cookies and
profiles cannot be opened as Firefox profiles. Log in once for each account:

```bash
python -m zepuppeteer createProfile account-1 --browser camoufox
python -m zepuppeteer openProfile account-1
python -m zepuppeteer run --workflow colab_driver --profile account-1
```

`createProfile` preserves existing `profile.toml` settings. Both manual commands open a
regular Camoufox window without Playwright or a debugging connection and retain
any configured VPN until it closes. They reuse the saved fingerprint and logins. Close
the account's browser before running its workflow. Camoufox launches suppress
session/crash restoration while retaining cookies and saved logins.
All Camoufox profile launches allow first-party and third-party cookies and enable
service workers so Colab can display output from its separate output domain.
Close an already-open window and reopen it to use an updated manual launcher.
Use `.venv/bin/python -m zepuppeteer openProfile PROFILE --browser camoufox` if
your shell's `python` still points to another environment.

`openProfile` defaults to Camoufox; use `--browser brave` for manual Brave logins.
Both workflow modes use Camoufox. The default `createProfile` command still
prepares a separate manual Brave profile; use `--browser camoufox` for Colab.
A schedule can contain both automation modes; `--executable` selects Camoufox
for both. Linux browser processes inherit the
desktop environment and use system GNOME schemas when available.

## Moving this codebase to a server

Use a normal desktop user on the server and provide a working desktop or VNC
session with `DISPLAY` or `WAYLAND_DISPLAY`. Setting a variable without a running
display is insufficient. The runner does not offer headless mode.

1. Copy the source, `pyproject.toml`, `requirements.txt`, `uv.lock`, and `config/`.
   Transfer ignored account manifests, schedules, and `.env` credentials separately.
2. Recreate the environment with `uv sync --locked --link-mode copy` (or the pip commands above),
   then run `python -m camoufox fetch` as the account that will run the workflows.
3. For driver tasks, create each account with
   `python -m zepuppeteer createProfile PROFILE --browser camoufox` and log in.
   To transfer existing Camoufox sessions, stop browsers on both machines before
   copying `profiles/<id>/camoufox/`; verify or renew the login on the destination.
4. For human tasks, install the desktop extra and local OCR described below.
   Both modes use `profiles/<id>/camoufox/`; neither requires Brave or resolves
   `brave_browser_displayName` for Colab workflows.
5. Install WireGuard / Xray prerequisites if VPN routing is configured. Configure
   the server user's own desktop environment, sudo access, and Telegram credentials.
6. Preview the schedule, then run one profile before enabling unattended operation:

```bash
python -m zepuppeteer run --workflow colab_driver --profile acc-5 --dry-run
python -m zepuppeteer run --workflow colab_driver --profile acc-5
python -m zepuppeteer schedule --dry-run
python -m zepuppeteer schedule --once --no-install
```

Account configuration stays under `[profile.platforms.colab]`, including
`login_username`, `notebook_url`, and `notebook_name`. Browser data is local;
Colab runtimes remain remote service state. Copying browser data does not ensure
that an existing login will work on another machine.

## Architecture

The main concepts are deliberately separate:

| Concept | Responsibility | Example |
| --- | --- | --- |
| Profile | Stable account identity, browser data, tags, settings | `account-1` |
| Group | Named collection of profile directory names | `demo` |
| Website adapter | A site's selectors, login checks, and navigation | `websites/demo.py` |
| Task | One operation with a verified result | `demo.fill_form` |
| Workflow | Ordered steps, inputs, parameters, and execution rules | `config/workflows/demo.toml` |
| Runner | Browser lifecycle, timeouts, retries, failure isolation | `runner.py` |
| State store | Durable run, profile, and step results | `data/runs.sqlite` |

```mermaid
flowchart TD
    CLI[CLI] --> Profiles[Discover and select profiles]
    CLI --> Plan[Load workflow and resolve task modules]
    Profiles --> Runner[Sequential workflow runner]
    Plan --> Runner
    Runner --> Browser[Camoufox driver context or native Camoufox desktop per profile]
    Browser --> Tasks[Ordered task functions]
    Tasks --> Sites[Website adapters]
    Tasks --> Outputs[Outputs passed to later steps]
    Runner --> State[SQLite execution history]
    Runner --> Artifacts[Task files and failure evidence]
```

The execution sequence is:

1. Discover profiles, read optional metadata, and apply the selection filters.
2. Parse the workflow and validate step IDs, dependencies, timeout values, retry
   declarations, task modules, and async function signatures.
3. In a dry run, print the plan and exit before creating history, artifacts, or a
   browser. Task modules are imported during validation, so keep module-level code
   free of side effects. Configuration and task code are trusted local inputs.
4. Check the desktop environment and locate or install the selected browser.
5. Create a history record with pending entries for every selected profile and
   step. Open a persistent browser context for the first profile.
6. Run its tasks in order, pass declared outputs to dependent steps, and commit
   each result to SQLite. All websites in that workflow use this same profile's
   browser context.
7. Close the browser, record the profile outcome, and continue according to the
   workflow's failure policy. Print a run summary when execution finishes.

Profile-specific differences belong in metadata. Website-specific selectors
belong in website adapters. Task functions perform the work; the runner owns
execution policy and browser cleanup. A task implementation is shared by every
profile that runs it.

## Repository layout

```text
config/
  groups.toml                  # Named profile selections
  workflows/
    demo.toml                  # Runnable two-step workflow
    colab_driver.toml          # Camoufox + Playwright Colab startup
    colab_driver_runtime_keep_alive.toml # Perform one action on an existing Colab runtime
    colab_driver_stop_runtime.toml    # Disconnect and delete the configured Colab runtime
    colab_driver_session.toml         # Start, keep alive until stop_time, then stop Colab
    colab_human.toml           # Screenshot-based Run all startup
    colab_human_session.toml   # Native desktop startup, activity, and #cleanup shutdown
    colab_human_runtime_keep_alive.toml # Save or scroll and focus a cell through the desktop
    colab_human_stop_runtime.toml # Interrupt, run #cleanup, and disconnect visually
    kaggle.toml                # Open and inspect Kaggle notebook editors
examples/
  profile.toml                 # Optional profile metadata template
  demo_task.py                 # Original single-file task example
  schedule.json                # JSON schemes and per-profile schedule overrides
  colab_driver_session_schedule.json   # Schedule a bounded Colab session
  colab_human_session_schedule.json # Schedule a screenshot-based Colab session
zepuppeteer/
  __main__.py                  # python -m zepuppeteer entry point
  cli.py                       # Commands, validation, environment setup
  config.py                    # TOML reading and JSON compatibility checks
  models.py                    # Profile, Workflow, Step, TaskContext, TaskResult
  profiles.py                  # Browser data discovery and profile selection
  workflows.py                 # Workflow schema and task module resolution
  schedule_config.py           # JSON schedule validation and timezone-aware recurrence
  scheduler.py                 # Persistent due times and concurrent profile scheduling
  schedule_worker.py           # Isolated scheduled browser/desktop worker
  profile_desktop.py           # Profile display assignments and on-demand VNC lifecycle
  camoufox_browser.py          # Camoufox discovery, Firefox launch config, VPN options
  brave.py                     # Brave lookup and native profile/network helpers
  runner.py                    # Workflow and legacy task execution
  desktop.py                   # Native Camoufox, X11 window focus, screenshots, mouse/keyboard
  notifications.py             # Telegram alerts for NeedsAttention failures
  state.py                     # SQLite history and read-only queries
  profile_transfer.py          # Existing verified profile import/export logic
  websites/
    demo.py                    # Selectors and interactions for the local demo
    colab.py                   # Colab navigation, readiness, and access checks
    kaggle.py                  # Kaggle navigation, readiness, and access checks
  tasks/
    demo/
      fill_form.py             # Submit a form; save and return a report
      verify_result.py         # Consume and verify the preceding task's report
    colab_driver/
      start_runtime.py         # Verify the notebook, connect its runtime, and Run all
      runtime_keep_alive.py    # Perform one keep-alive action on an active runtime
      stop_runtime.py          # Stop the runtime and verify disconnection
    colab_human/
      start_runtime.py         # Visually run #config and numbered training cells
      runtime_keep_alive.py    # Visually save or inspect resources without editing code
      stop_runtime.py          # Visually interrupt, run #cleanup, and disconnect
      session.py               # Account settings and cell-marker plans
      screen.py                # Local OCR and supplied button-image matching
      ocr.py                   # Explicit screen-based Colab interaction rules
      src/                     # User-provided button and status PNG reference images
    kaggle/
      open_notebook.py         # Verify a notebook's account, name, and session
scripts/                       # Profile transfer and password utility entry points
src/utils.py                   # Existing AES-GCM password helpers used by scripts
profiles/                      # Account metadata and separate browser data; ignored by Git
schedules/                     # Local JSON schedules; ignored by Git
data/                          # Local SQLite history; ignored by Git
artifacts/                     # Local task output and evidence; ignored by Git
.env                           # Local Telegram credentials; ignored by Git
tests/                         # Unit tests and disposable-browser integration tests
pyproject.toml                 # Package, Python version, dependencies, console command
uv.lock                        # Resolved dependency versions
```

`profiles/`, `schedules/`, `data/`, and `artifacts/` contain local runtime data.
Create profile metadata explicitly with `createProfile` or by copying the example
TOML; installing the project leaves existing profile metadata untouched.
Configuration files and examples live in this checkout; when running from another
working directory, supply the appropriate directory/path flags.

## Profiles and browser data

### Camoufox profiles for Colab workflows

Driver runs, schedules, and legacy Playwright tasks store each account in
`profiles/<id>/camoufox/` and read the same `profiles/<id>/profile.toml` manifest.
Use `createProfile PROFILE --browser camoufox` for the initial login and
`openProfile PROFILE` to renew it. `profiles --browser camoufox`
lists initialized driver profiles and their paths without opening a browser;
accounts without a `camoufox/` directory are omitted. `brave_browser_displayName`
and `profile_directory` continue to select Brave data for manual Brave sessions and
are ignored by both Colab workflow modes. Neither browser copies or rewrites the other's
saved sessions. Firefox's profile lock prevents concurrent use of a driver profile.

Each driver profile generates its device fingerprint once and saves it in
`profiles/<id>/camoufox/fingerprint.json`. Profile creation, manual reopening,
scheduled workflows, and regular driver runs reuse that same identity. Different
profiles generate their own identities. Existing Camoufox profiles get this file
on their next launch; their cookies and login data are retained.
The saved GPU is passed directly to Camoufox, avoiding a separate browser window
to inspect the host GPU before the workflow starts.

Back up `fingerprint.json` together with the rest of the Camoufox profile. An
unreadable, invalid, or incompatible fingerprint stops the launch instead of
silently generating a replacement. Restore the saved file if it becomes damaged.
The identity remains pinned across browser restarts; browser-version updates and
changes to the host OS, hardware, or display can still affect reported values.
Moving a fingerprint to a different OS is rejected. Dry runs create no fingerprint.

Remove a Camoufox profile after closing its browser:

```bash
.venv/bin/python -m zepuppeteer removeProfile PROFILE --browser camoufox --dry-run
.venv/bin/python -m zepuppeteer removeProfile PROFILE --browser camoufox
```

`remove-profile` is an alias. Removal deletes `profiles/<id>/camoufox/`, including
cookies, saved sessions, and `fingerprint.json`. It preserves `profile.toml`,
Brave data, other accounts, history, and schedule files. The command refuses an
active or unrecognized browser lock and needs no installed browser or display.
If the filesystem rejects directory renames with `Invalid cross-device link`,
removal deletes the selected profile in place and removes its lock file last.
Dry runs only preview the directory; running removal again reports it already
absent. Disable scheduled runs for the account before removing it, because a
later driver run can recreate its browser data with a new fingerprint.

### Brave profiles for manual sessions

The recommended managed layout matches the import/export utilities:

```text
profiles/
  account-1/
    profile.toml               # Optional metadata
    src/                       # Brave user-data directory
      Local State              # Created by Brave or imported
      Default/                 # Or Profile N for an imported profile
  account-2/
    src/
```

After adding an account's information to `profiles/<id>/profile.toml`, initialize
its Brave profile and open it for manual login:

```bash
python -m zepuppeteer createProfile acc-5
# Preview paths without creating files or launching Brave:
python -m zepuppeteer createProfile acc-5 --dry-run
```

The command reads the existing TOML and preserves its contents. With
`profile.brave_browser_displayName`, it creates that named profile in the
installed Brave browser's user-data root if missing, or reopens the matching
profile if it already exists. Other Brave profiles and settings are preserved.
Without a display-name setting, it initializes or reopens the account's local
`src/` data. Existing flat browser data also keeps its original location.

`createProfile` opens regular Brave using the same native launcher as
`openProfile PROFILE --browser brave`, without Playwright control or automation
launch flags. Configured VPN routing remains active throughout the manual login session.

Before opening Brave, `createProfile` saves these privacy defaults:

| Setting | Value |
| --- | --- |
| Trackers & ads blocking | Aggressive |
| Block fingerprinting | Enabled (Brave's standard protection) |
| Reduce language fingerprinting | Enabled |
| Cookies | Allow first-party and third-party cookies, including storage needed for Colab output |
| Startup | Open New Tab; do not restore previous or pinned tabs |
| Warn before closing a window with multiple tabs | Disabled; close all its tabs without confirmation |

These defaults apply to new profiles and existing profiles reopened with
`createProfile`, and persist for later manual and automated launches.
Close all Brave windows sharing its data root first. Startup settings and the
pinned-tab list are reset; cookies, saved logins, site exceptions, and unrelated
preferences are retained. This disables Brave's multi-tab confirmation; a site's
own unsaved-work dialog or a download warning can still appear.
The original preferences are backed up once
as `Preferences.before-zepuppeteer-privacy` beside `Preferences`; any earlier
`Preferences.before-zepuppeteer-shields` backup is retained. A dry run does not
change preferences or create backups.

Profile creation installs no extensions and adds no user-agent, GPU, or screen
spoofing. Keep extensions minimal; existing extensions are preserved. Keep Brave
updated through the operating system's package manager: browser updates are
system-wide and are not performed during profile creation. On Ubuntu/Debian,
update the installed stable Brave package with:

```bash
sudo apt-get update
sudo apt-get install --only-upgrade brave-browser
```

Separate profiles isolate stored sessions but still share the machine and may
share an IP address. These privacy defaults do not guarantee independent device
identities or acceptance by a website's sign-in checks.

Log in to the required websites in the browser, complete any MFA, then close the
browser to finish. Subsequent workflows using `--profile acc-5` reuse that browser
data. Websites can still expire sessions or require login again.

You can also pass a new account name. In that case, the command creates its folder,
a default `profile.toml` with enabled metadata and empty settings, and `src/` for
persistent Brave data. Add account-specific workflow settings to the generated
TOML before running workflows.

Use `--profiles-dir PATH`, `--executable PATH`, or `--no-install` as needed.
`create-profile` is an alias. This task requires a desktop display and a non-hidden
profile directory name. Existing account configuration and saved logins are
retained. Browser data stays in place if setup is interrupted or browser startup
fails. Run the same setup command again to finish logging in:

```bash
python -m zepuppeteer createProfile acc-5
```

For Python callers, `await createProfile("acc-5", profiles_dir="./profiles")`
from `zepuppeteer.tasks.createProfile` returns a `TaskResult` with the profile ID,
manifest path, and browser data directory after the browser closes. Profile
creation is a standalone setup task, performed before running workflows.

An empty `src/` is initialized by Brave on first execution. A profile metadata
file can also designate a new managed profile before `src/` exists. Folder names
are stable identifiers: `account-1` remains the profile's ID even if its browser
display name changes.

An optional `profile.toml` uses this schema:

```toml
enabled = true
tags = ["reports", "team-a"]

# Set this only when selecting an existing internal browser profile.
# profile_directory = "Profile 2"

[settings]
timezone = "Asia/Tehran"

[settings.portal_a]
base_url = "https://example.com"
username_env = "PORTAL_A_USERNAME"
password_env = "PORTAL_A_PASSWORD"
```

Tasks access the settings through `ctx.profile.settings`. Environment variable
names are ordinary configuration: a task must resolve them explicitly, for
example with `os.environ[settings["password_env"]]`. The framework does not log in
to websites automatically. Listing profiles and printing a dry-run plan omit
settings contents. Other metadata is left untouched.

For manual logins in an existing driver profile, open Camoufox:

```bash
python -m zepuppeteer openProfile acc-5
# Preview the selected browser and saved profile without launching:
python -m zepuppeteer openProfile acc-5 --dry-run
# Open the account's separate Brave data for a manual session:
python -m zepuppeteer openProfile acc-5 --browser brave
```

`openProfile` (alias `open-profile`) defaults to a visible Camoufox window using
the account's existing `camoufox/` data. Log in to the websites you need, then
close the browser before running workflows. VPN-enabled profiles use their
configured VPN for the entire browser session, including manual logins.
With `--browser brave`, close all Brave windows sharing that data root before
opening one. For Brave profiles without VPN routing, an already-running instance
can open the new window and return immediately.
Use `--profiles-dir PATH` or `--executable PATH`
as needed. Missing Camoufox data must first be set up with
`createProfile PROFILE --browser camoufox`; use `createProfile PROFILE` for Brave.

To open a named profile from the installed Brave browser on Ubuntu, set:

```toml
[profile]
brave_browser_displayName = "AI-acc5"
```

The runner matches that exact display name in
`~/.config/BraveSoftware/Brave-Browser/Local State` and launches the corresponding
internal directory from that user-data root. With this setting, `--profile acc-5`
uses the installed named profile, including its existing sessions; `acc-5/src`
is not used. Missing or duplicate display names are errors, so an unrelated or
new profile is never silently selected. Close Brave before running automation
against its user-data root. Do not combine this setting with `profile_directory`.

When `src/` contains a single `Default` or `Profile N` folder, discovery selects
that internal browser profile automatically. This includes imported profiles that
use names such as `Profile 2`. If several internal profiles exist, set
`profile_directory` explicitly; a configured internal directory must already
exist. Ambiguous flat-plus-src layouts and symlinked browser roots are rejected.

The folder ID and Brave's displayed name are different identifiers: for example,
`--profile acc-5` with the setting above can select the installed `Profile 2`,
whose displayed name is `AI-acc5`. `Profile 2` is Brave's internal directory,
not account number 2. Without a display-name setting, the managed local data
described above remains the default.
Use `brave://version` to check the active **Profile Path**, or Brave Settings →
**Profile name and icon** to check the displayed name. The launcher preserves
Brave's desktop keyring so imported cookies and saved sessions remain readable;
Playwright's basic password store and mock keychain defaults are filtered out.

Two older layouts remain supported:

- **Flat isolated:** each immediate folder directly contains Brave's `Local State`
  and `Default`/`Profile N`, or is empty. Adding metadata to an initialized flat
  profile keeps its existing data location.
- **Native Brave root:** a root containing `Local State` is recognized automatically;
  its `Default` and `Profile N` folders become separate selectable profiles sharing
  that root. Pass the root, not an individual internal profile folder.

```bash
python -m zepuppeteer profiles --profiles-dir "$HOME/.config/BraveSoftware/Brave-Browser"
```

Use `--layout isolated` or `--layout native` to override root detection. Hidden and
symlinked profile folders are ignored. Discovery uses natural order, so
`account2` precedes `account10`. Close Brave instances using the selected data
before execution. The runner does not delete lock files or terminate unrelated
browsers. Native profiles share a data root and always execute sequentially.

## Groups and profile selection

`config/groups.toml` contains explicit profile directory names:

```toml
[groups]
demo = ["account-1", "account-2"]
reports = ["account-1", "account-3"]
```

The built-in group `all` selects all enabled profiles and does not require a group
configuration file. It is the default and its name is reserved. Named groups may
overlap. Unknown group names and missing group members fail before execution;
disabled members are excluded. Group declaration order does not override natural
profile discovery order.

```bash
python -m zepuppeteer profiles
python -m zepuppeteer profiles --names
python -m zepuppeteer profiles --group demo
python -m zepuppeteer profiles --include-disabled
python -m zepuppeteer run --workflow demo --group demo --profile account-1
python -m zepuppeteer run --workflow demo --tag reports --tag team-a
```

`--profile` and `--tag` are repeatable. Explicit names, group membership, and tags
are intersected; a profile must have every requested tag. An empty selection
produces an error instead of silently doing nothing. Use `--config-dir PATH` to
select another directory containing `groups.toml` and `workflows/`.

## Workflow configuration

A workflow name resolves to `config/workflows/<name>.toml`. You can also pass an
explicit TOML path with `--workflow ./somewhere/workflow.toml`.

```toml
name = "demo"
on_profile_failure = "continue"

[[steps]]
id = "submit"
task = "demo.fill_form"
timeout_seconds = 30
retries = 0

[steps.params]
prefix = "Hello "

[[steps]]
id = "verify"
task = "demo.verify_result"
input_from = "submit"
timeout_seconds = 10
```

| Field | Meaning | Default |
| --- | --- | --- |
| `name` | Workflow identifier | TOML filename stem |
| `on_profile_failure` | `continue` with the next profile, or `stop` the run | `continue` |
| `parameters` | Named workflow parameters and their default values | Empty table |
| `steps[].task` | Module below `zepuppeteer.tasks`, such as `demo.fill_form` | Required |
| `steps[].id` | Unique step identifier; required to distinguish repeated uses of one task | Task name |
| `steps[].params` | JSON-compatible task parameters | Empty table |
| `steps[].input_from` | Earlier step ID whose outputs become this step's inputs | No inputs |
| `steps[].timeout_seconds` | Positive timeout for each task attempt | `120` |
| `steps[].retries` | Additional attempts after the first failure | `0` |
| `steps[].retry_safe` | Explicit declaration that repeating this task is safe | `false` |
| `steps[].retry_delay_seconds` | Nonnegative delay between attempts | `1` |
| `steps[].always_run` | Run cleanup after a live workflow's failure or cutoff | `false` |
| `steps[].wait_until_stop` | Treat reaching the cutoff as normal completion for a timed waiting step | `false` |

Unknown workflow and step options are rejected to catch spelling mistakes.
Dependencies must point to earlier steps; execution follows the listed order.
Only the declared source's outputs are passed as inputs. Multiple steps may use
the same task with different IDs and parameters.

Declare workflow inputs in a top-level `[parameters]` table. Refer to one from
a step with `{ parameter = "NAME" }`; the value keeps its JSON type. For example,
`colab_driver_session.toml` declares and uses its timing inputs like this:

```toml
[parameters]
keep_alive_every_minutes = [15, 15]
task_number = { default = "random", choices = [1, 2, 3, 4, 5, "random"] }

[[steps]]
id = "keep_alive"
task = "colab_driver.runtime_keep_alive"
timeout_seconds = 691200
wait_until_stop = true

[steps.params]
every_minutes = { parameter = "keep_alive_every_minutes" }
task_number = { parameter = "task_number" }
```

Parameter references work within nested step values. The optional numeric
`multiply` and `add` fields calculate `value * multiply + add`; these can calculate
a derived numeric value when a workflow needs one. The scheduler passes
named values through its task's `params` object. Omitted inputs use the TOML
defaults, including for manual runs. Unknown inputs and references are rejected,
and supplied inputs must match their defaults' types (integers and floats are
both accepted for numeric defaults).

A parameter can declare `{ default = VALUE, choices = [...] }` to accept only
the listed values. Choices can mix types, so `task_number` accepts integer
actions `1`–`5` or the string `"random"`. Choice matching also checks types;
booleans and fractional numbers are not accepted as task numbers.

A retry declaration must include `retry_safe = true`. For example, a read-only
report lookup could use `retries = 2` and `retry_delay_seconds = 5`. For operations
that submit, publish, purchase, or upload, the task must verify the previous
outcome before repeating the action. The runner cannot infer whether a website
committed an operation before a connection failed. A timeout cancels the task's
Python coroutine; it cannot undo an action already accepted by a website.

## Scheduler configuration

Give the scheduler a **JSON file** containing named `schemes` and `profiles`
that select those schemes. Keep local files in `schedules/`, which is ignored by
Git. A versioned template is available at `examples/schedule.json`.

### Writing the schedule JSON file

Start by copying the template:

```bash
mkdir -p schedules
cp examples/schedule.json schedules/schedule.json
```

Edit `schedules/schedule.json` using standard JSON: double-quote keys and strings,
use lowercase `true` and `false`, and omit comments and trailing commas.

1. Set `timezone` for daily and weekly clock times, or omit it to use `UTC`.
2. Under `schemes`, choose a name such as `standard` and add its `tasks` object.
   Each task entry needs a recurrence `type` and the matching timing fields.
3. Choose what each entry runs: use a task module as its key, give a custom key
   an explicit `task` value, or set `workflow` to a workflow name or TOML path.
4. Under `profiles`, assign each account to a scheme. Use existing directory IDs
   from `python -m zepuppeteer profiles --names`, such as `acc-5`; these IDs can
   differ from Brave display names. Remove example assignments you do not need.
5. Add `overrides` inside a profile assignment for changes that apply only to
   that account. Each override key must match a task key in its assigned scheme.

| JSON field | What to write |
| --- | --- |
| `timezone` | Optional IANA timezone name, such as `UTC` or `Asia/Tehran`. |
| `schemes.NAME.tasks` | Required, nonempty object of named task entries shared by assigned profiles. |
| `schemes.NAME.timezone` | Optional timezone that replaces the top-level timezone for this scheme. |
| `profiles.PROFILE.scheme` | Required name of an existing scheme for this profile directory ID. |
| `profiles.PROFILE.overrides.TASK_ID` | Optional replacement fields for one task on this profile. |
| `profiles.PROFILE.enabled` | Optional boolean; `false` disables this profile assignment. Defaults to `true`. |
| `schemes.NAME.tasks.TASK_ID.enabled` | Optional boolean; `false` disables the task for every assigned profile unless overridden. Defaults to `true`. |
| `telegram_updates` | Optional notification flags, described below. |

For example, this complete file defines two reusable schemes and assigns three
existing profiles to them:

```json
{
    "timezone": "UTC",
    "telegram_updates": {
        "task_errors": true,
        "task_start": false,
        "Task_finish": false
    },
    "schemes": {
        "standard": {
            "tasks": {
                "colab_driver.start_runtime": {
                    "type": "daily",
                    "at": "09:00",
                    "timeout_seconds": 1200
                },
                "kaggle.open_notebook": {
                    "type": "interval",
                    "every_minutes": 360,
                    "tolerance_minutes": [-30, 30]
                },
                "weekly_kaggle": {
                    "workflow": "kaggle",
                    "type": "weekly",
                    "start_day": "monday",
                    "start_time": "12:00",
                    "stop_day": "monday",
                    "stop_time": "13:00"
                }
            }
        },
        "light": {
            "timezone": "Europe/London",
            "tasks": {
                "colab_driver.start_runtime": {
                    "type": "interval",
                    "every_hours": 24,
                    "timeout_seconds": 1200
                }
            }
        }
    },
    "profiles": {
        "account-1": {"scheme": "standard"},
        "account-2": {
            "scheme": "standard",
            "overrides": {
                "colab_driver.start_runtime": {"at": "18:00"},
                "kaggle.open_notebook": {"enabled": false}
            }
        },
        "account-3": {"scheme": "light"}
    }
}
```

Account 1 follows `standard`. Account 2 uses the same scheme, changes Colab's
time to 18:00, and disables Kaggle. Account 3 uses `light`. Profiles without an
assignment are ignored; profiles disabled in `profile.toml` are excluded. Set
`"enabled": false` on a profile assignment to disable its schedule independently.

The top-level `telegram_updates` object controls Telegram messages for scheduled
task entries, using the existing `.env` or environment bot credentials:

| Key | Default | Meaning |
| --- | --- | --- |
| `task_errors` | `true` | Send the error text when a task fails and is suspended. |
| `task_start` | `false` | Send a message immediately before a due task runs. |
| `Task_finish` | `false` | Send a message after completion, including its success flag and any error. |

These exact key names are case-sensitive, including the capital `T` in
`Task_finish`. Values must be JSON booleans. The object and individual keys may
be omitted to use their defaults. Set all three to `false` to disable scheduler
Telegram messages, including `NeedsAttention` alerts. A workflow scheduled as one
entry produces one set of messages for that entry. With both `task_errors` and
`Task_finish` enabled, a failed attempt sends an error message and a finish
message. Suspended tasks do not send more messages on later scans. Cancellation
does not send finish/error messages. Dry runs never send Telegram messages, and
delivery failures do not change task results or suspension behavior. Restart the
scheduler after editing these settings; notification-only changes preserve due
times. Normal `run` commands retain their existing attention alerts.

### Receiving commands from Telegram

Configure `telegram_bot_token` and a **numeric** `telegram_chat_id` in `.env`
or their environment variables. Long-running `run`, `schedule` (including
`--once`), `createProfile`, `openProfile`, `vpnCheck`, and legacy commands listen
while they execute. Dry runs, profile listings, and history queries do not start
listeners. Commands are independent of the `telegram_updates` notification flags.

To keep the bot available while no browser workflow or scheduler is running:

```bash
python -m zepuppeteer bot
```

This command requires no browser installation, display, Playwright session, or
schedule file. It can report saved state and launch workflows on the configured desktop on demand.
The workflow's browser and the project's dependencies must be installed before requesting a
workflow. Use `/help` (or `/start`) in your configured Telegram chat:

| Telegram command | One-line explanation |
| --- | --- |
| `/ping` | Check that the command listener is online. |
| `/status [PROFILE]` | Show active app processes and current or last-recorded scheduler state. |
| `/schedules [PROFILE]` | Show active schedule definitions or the most recently registered definitions. |
| `/history [PROFILE]` | Show the last ten completed scheduler and workflow attempts. |
| `/upcoming [PROFILE]` | Show each task's next saved time, labelled as historical when the scheduler is offline. |
| `/run WORKFLOW PROFILE` | Queue a configured workflow for one enabled profile, using its installed browser on the configured desktop. |
| `/stop REQUEST_ID` | Cancel a pending request or gracefully stop a running Telegram workflow. |
| `/stop` | Stop the current Telegram workflow, or cancel the next pending request if none is running. |
| `/requests` | Show the last ten Telegram workflow requests and their IDs and statuses. |
| `/help`, `/start` | Show available bot commands. |

Profile filters on queries support names containing spaces. Quote names in
execution commands, for example `/run demo "account one"`. Workflow arguments
must be names from `config/workflows/`; arbitrary file paths and shell commands
are not accepted. `/stop` controls only workflows started through this bot,
not unrelated manual jobs or the scheduler itself. Starting a workflow does not
change schedule due times or clear suspensions. Requests run sequentially;
Browser profile locks prevent reuse of browser data that is busy.
A completion reply reports the result; `/requests` remains available if delivery
fails. Child-process logs are saved in `data/telegram-requests/REQUEST_ID.log`
(next to the app database), and normal history/artifacts are retained.

Only the configured chat receives replies or can submit workflow requests;
messages from bots are ignored. For a group chat, this authorizes its human
members, so use a private chat if commands should be yours alone. Replies omit
profile settings, task parameters, stored credentials, and task outputs.

Processes started from the same installation share the app database automatically.
Use the same profiles and config directories for each process. These default to
`./profiles` and `./config` and can be set with `--profiles-dir` and `--config-dir`.
One local process polls
per token; other live processes wait and take over when the owner exits. If a
request is executing when its listener stops, that request is stopped and marked
interrupted, rather than automatically replayed. The standalone `bot` process
is the recommended persistent listener. Heartbeats expire after 15 seconds;
a dead process is then no longer shown as active. Reading saved state never
recovers, executes, or reschedules tasks.

If every listener is stopped, immediate Telegram replies are impossible.
[Telegram retains unreceived updates for at most 24 hours](https://core.telegram.org/bots/api#getting-updates).
On restart, pending query messages receive current results with a delayed-command
notice. Start/stop messages more than five minutes old are rejected with a
request to resend them; queued workflows also expire after five minutes.
Persisted offsets and command receipts prevent handled commands from creating
duplicate workflow requests or a retried `/stop` from stopping a different job.
Browser actions interrupted by a crash are marked interrupted and never replayed
automatically. A reply can be delivered again if the process stops between
sending it and saving its Telegram offset.

The listener uses Telegram's [getUpdates API](https://core.telegram.org/bots/api#getupdates).
A webhook or a separate external poller for the same token prevents this from
working. Webhooks are not removed automatically. Temporary transport failures
retry without stopping browser tasks; error logs omit the bot token.

For automatic restart on Linux, edit the paths and `DISPLAY` in
`examples/zepuppeteer-bot.service` for your desktop/VNC session. Add its
`XAUTHORITY` and session environment if required, then install it as a **user** service:

```bash
mkdir -p ~/.config/systemd/user
cp examples/zepuppeteer-bot.service ~/.config/systemd/user/zepuppeteer-bot.service
systemctl --user daemon-reload
systemctl --user enable --now zepuppeteer-bot.service
systemctl --user status zepuppeteer-bot.service
```

The template runs `.venv/bin/python` from the repository directory so `.env`,
configuration, and SQLite state resolve consistently. It restarts after exits
and crashes while the user service manager is running. For a server that must
keep listening after logout, enable lingering for the intended account:

```bash
sudo loginctl enable-linger "$USER"
```

The host must remain powered on and have network access. To inspect logs or stop
and disable the listener:

```bash
journalctl --user -u zepuppeteer-bot.service -f
systemctl --user disable --now zepuppeteer-bot.service
```

Scheduler attempt history is saved in `data/runs.sqlite` alongside workflow
history, including failures before a browser or workflow could start. This new
history starts when this feature is installed; older workflow history remains
available through the CLI `history` command. An active scheduler reports its selected configuration; a standalone listener
reports saved entries in its shared state database. `/upcoming` shows the next occurrence per
task, rather than predicting later interval times that depend on future task
completion and sampled tolerance. A running task's next due time is provisional
until it finishes; suspended tasks have no eligible run until scheduler restart.

### Task timing and overrides

Each task needs one of these timing definitions:

| Timing fields | Meaning |
| --- | --- |
| `"type": "daily", "at": "09:00"` | Run once per local date at 09:00 in the scheme's timezone. |
| `"type": "weekly", "days": ["monday", "friday"], "at": "12:00"` | Run at noon on each listed weekday. Use full weekday names. |
| `"type": "interval", "every_hours": 6` | Run immediately on first activation, then six hours after each completed attempt. Fractional hours are accepted. |
| `"type": "interval", "every_hours": 6, "tolerance_hours": [-0.5, 0.5]` | Randomize the wait after each attempt between 5.5 and 6.5 hours. |
| `"type": "interval", "every_minutes": 30` | Run immediately on first activation, then 30 minutes after each completed attempt. Fractional minutes are accepted. |
| `"type": "interval", "every_minutes": 30, "tolerance_minutes": [-5, 5]` | Randomize the wait after each attempt between 25 and 35 minutes. |

Choose exactly one interval field: `every_hours` or `every_minutes`. Optionally
add one tolerance field: `tolerance_hours` or `tolerance_minutes`. Give it two
signed offsets, `[minimum, maximum]`, in the named unit. You can mix units: an
interval of `"every_hours": 6` with `"tolerance_minutes": [-30, 30]` waits between
5.5 and 6.5 hours. The scheduler samples uniformly within the range once per
attempt, then measures the chosen wait from that attempt's completion. The first
activation still runs immediately. The chosen wait is persisted, so restarts and
dry-run previews do not choose a new time. Polling and earlier tasks can delay
execution beyond the chosen due time.

Omit tolerance or use `[0, 0]` for a fixed interval. Profile overrides can replace
the interval unit or tolerance unit: setting `every_minutes` replaces inherited
`every_hours`, and setting `tolerance_minutes` replaces inherited
`tolerance_hours` (and vice versa). Setting `[0, 0]` disables inherited tolerance.
Both bounds must be finite numbers in ascending order, and the shortest possible
wait, after converting the units and adding the minimum offset, must remain
positive. Daily and weekly tasks reject interval and tolerance fields.

`timezone` defaults to `UTC`. A scheme can override the top-level value with an
IANA name such as `Asia/Tehran` or `Europe/London`. Clock times use 24-hour
`HH:MM` format. Daily/weekly times follow local daylight-saving changes: a
repeated time runs at its first occurrence, and a nonexistent time moves forward
by the clock-change gap. Intervals measure elapsed time independently of local
clock changes.

A task key normally names an existing module under `zepuppeteer.tasks`, such as
`colab_driver.start_runtime`. To use your own schedule ID, add a `task` field:

```json
{
    "morning_colab": {
        "task": "colab_driver.start_runtime",
        "type": "daily",
        "at": "09:00",
        "timeout_seconds": 1200,
        "params": {"verbose": true}
    }
}
```

Place that entry inside a scheme's `tasks` object. Direct tasks accept `params`,
`timeout_seconds` (default 120), `retries` (default 0), `retry_safe` (default
false), and `retry_delay_seconds` (default 1), with the same validation as workflow
steps. Retries require `"retry_safe": true`. Use `"workflow": "kaggle"` or a TOML
path to schedule a complete ordered workflow instead. Workflow entries accept
`params` keyed by the names declared in the TOML's `[parameters]` table, for
example `"params": {"keep_alive_every_minutes": [8, 15]}`. Omitted inputs keep their
TOML defaults. Step settings and retries belong in the workflow TOML.
A task entry must choose either a
direct task or a workflow. Schedule a whole workflow when steps pass outputs to
one another; independently scheduled tasks do not share step outputs.

Overrides replace individual fields on an existing task. For direct tasks, a
`params` override replaces the entire parameters object. For workflows, profile
overrides merge named parameters, preserving other scheme and TOML defaults.
Nested parameter values are replaced as a whole. Unknown workflow parameters
are rejected. When changing `type`, provide all timing
fields for the new type; inherited fields for the old type are removed. Unknown
fields, profiles, schemes, task overrides, duplicate JSON keys, invalid times,
and invalid enabled task modules fail validation before any browser launches.

### Validating and running a schedule

Preview the resolved configuration and next due times first:

```bash
python -m zepuppeteer schedule --dry-run
python -m zepuppeteer schedule --no-install
```

The default file is `./schedules/schedule.json`. Pass `--schedule PATH` to select
another JSON file, and `--config-dir PATH` to select the directory containing
named workflow TOMLs and groups. Paths are relative to the working directory.
Profile selection also supports `--group`, repeated `--profile`, and repeated
`--tag`. By default the scheduler scans every 30 seconds; change this with
`--poll-seconds`. Keep the process running for continuous scheduling, and restart
it after editing the JSON or workflow files. Ctrl+C stops it and waits for all active
browsers, VPNs, and profile desktops to close. To drain work due at startup, then exit:

```bash
python -m zepuppeteer schedule --schedule ./schedules/schedule.json --once --no-install
python -m zepuppeteer history
```

The scheduler runs up to two profiles simultaneously by default. Use
`--max-concurrent N` to set the limit, or `--max-concurrent 1` for sequential
execution. Jobs using the same profile or browser-data directory queue behind
one another; each workflow's steps remain ordered. Due-time scans continue while
long jobs are running. `--once` waits for all jobs due at startup, including queued
jobs, and attempts each at most once.

Each scheduled occurrence runs in a separate worker process with its own visible
VNC desktop, browser, and configured VPN. It uses the existing artifact and
workflow-history handling. One task's failure is recorded and
does not prevent other tasks or profiles from running. Every completed task
returns a dictionary with `success` (a boolean) and `error` (an empty string on
success, otherwise the error description). A `NeedsAttention` failure includes
its exact message. Results appear in the workflow summary's `results` object,
per-step execution history, and the scheduler's JSON result output.

### On-demand profile desktops

Install the native desktop prerequisites once (Ubuntu/Debian):

```bash
sudo apt-get install -y tigervnc-standalone-server tigervnc-viewer openbox xauth x11-utils
```

VPN browser verification and restriction checks also require the human desktop
extra and local Tesseract, including for scheduled driver exceptions:

```bash
python -m pip install -e '.[human]'
python scripts/install_ocr.py
```

The launcher also finds user-local desktop executables in `data/desktop/bin/`.
Use that location for a local Openbox/viewer runtime when system installation is
unavailable. That runtime is ignored by Git; provision the prerequisites again
when moving to another host.

`createProfile` assigns each account a persistent display number, saved in
`profiles/<id>/.desktop.json`, without changing its existing `profile.toml`.
The scheduler assigns displays to older profiles automatically. `profiles` and
schedule dry runs show `desktop_display`; unassigned profiles show `null` until
creation or a real scheduler start. Dry runs never allocate or start desktops.

The main desktop stays running. A profile's TigerVNC server and window manager
start only when its browser is needed. After the browser and VPN finish, the
worker stops that profile's desktop, including on errors or cancellation.
`openProfile` and the manual login session in `createProfile` use the same lifecycle
and open a VNC viewer window on the main desktop. Close the browser to finish the
session; closing just the viewer disconnects the view. Clipboard sharing with
the main desktop is disabled.
Saved cookies, browser data, and the desktop assignment persist between jobs.
No idle profile desktop stays running between scheduled occurrences.

The worker prints the active VNC Unix socket path, which a compatible local VNC
viewer can open from the main desktop. For example, replace SOCKET below with
the printed path:

```bash
vncviewer -AcceptClipboard=0 -SendClipboard=0 SOCKET
```

Each desktop has independent mouse, keyboard focus, and clipboard state.
VNC listens on a private Unix socket with
mode `0600`, and X11 uses a private authentication cookie; no TCP listener is
opened. Logs are saved in `profiles/<id>/desktop.log`. The next launch can clean
up a desktop left by a killed worker after verifying its recorded process identity;
existing unowned displays are never stopped or reused. Only the assigned profile
desktop is managed; the main display is never terminated.

Openbox is the default when installed. Another supported installed window manager
is selected when available, or set `ZEPUPPETEER_WINDOW_MANAGER` to a command and
arguments for your preferred manager. Every browser remains visible in its VNC
session; human workflows continue using local screenshots/OCR and OS input.

```bash
python -m zepuppeteer schedule --max-concurrent 2 --no-install
```

### Profile isolation, VPN verification, and execution limits

Each scheduled occurrence runs in its own process, with at most one active job
for a profile. Cross-process leases lock the canonical browser-data directory,
including aliases, throughout the session. Manual setup and opening commands
use the same lease, so another scheduler, checkout, or differently named profile
cannot open that data at the same time. Human input and screenshots are serialized
inside each worker's separate visible desktop.

Browser downloads go to `profiles/<id>/downloads/`. Worker output and browser
diagnostics go to separate files in `profiles/<id>/logs/`, with one run identifier
per occurrence. Each worker has a private `0700` temporary directory and its own
`TMPDIR`, `TMP`, and `TEMP`; it is removed on completion or cancellation. These
environment settings are never changed in the scheduler process. Task artifacts
remain separated by run, profile, step, and attempt.

Scheduled browser jobs require a VPN by default. Configure `[profile] use_vpn = true`
and the credentials under `[profile.vpn]`. Before browser launch, the VPN verifies
the namespace's interfaces, IPv4/IPv6 routes, resolver configuration, numeric-IP
connectivity, and hostname resolution. It temporarily disables its own tunnel
interface and verifies that direct egress fails, then restores the interface.
The visible browser subsequently opens numeric-IP and hostname verification pages;
local screenshot OCR must match their exit addresses to probes through that VPN
before workflow navigation starts. Firefox DNS-over-HTTPS is disabled for these
sessions. Verification results are saved in `logs/vpn-verification.json`.

Optional `profile.vpn.expected_exit_ips` accepts a list of provider IP addresses
or CIDRs. The session also checks VPN health during tasks and before native input;
a changed exit IP or failed check stops work and pauses the profile. Separate
tunnels may legitimately use the same public exit address; distinct public IPs
depend on the VPN provider configuration.

Set limits in the profile's TOML (these are the defaults):

```toml
[settings.execution]
require_vpn = true
max_attempts = 3
retry_delay_seconds = 30
max_retry_delay_seconds = 300
min_profile_interval_seconds = 1
min_platform_interval_seconds = 1
min_action_interval_seconds = 0.5
vpn_check_interval_seconds = 15
```

Job-start limits apply per profile and platform in the scheduler's shared database;
OS-input limits apply within each worker. Retry attempts and exponential backoff
are persisted across restarts. A scheduled window gets at most `max_attempts`
attempts, with pending cleanup eligible on the final attempt. A step also cannot
exceed that attempt limit, including after recovery. Set `require_vpn = false`
explicitly only for local/offline work that needs no VPN. Rate intervals may be
zero to disable that particular throttle; retry delays must stay within the
configured maximum, and the health-check interval must be positive.

CAPTCHA, identity verification, HTTP 429, access restrictions, and other
`NeedsAttention` prerequisites pause the entire profile across jobs and restarts.
They are not retried automatically. Generic detection reads visible English
challenge/access messages through local OCR; website adapters should report
additional or localized restrictions with `NeedsAttention` or `ProfileBlocked`.
After resolving the issue manually, use `python -m zepuppeteer resume-profile PROFILE`
to allow future jobs. Completed, failed, and skipped occurrences remain in history.
Screenshot text is processed locally; no external vision service is required.

**When a task confirms that the browser needs sign-in, all automated tasks for that
profile pause across workflows and restarts.** The detecting step fails. Each
remaining step, including cleanup, and each step in later due workflows is
recorded as skipped. Each skip queues its own Telegram message with the profile,
workflow, step, task, and reason, even when optional schedule updates are off.
The runner also queues an alert when it first detects sign-out. Undelivered
alerts are retried by subsequent workflows, the scheduler, or the standalone bot.

Open the affected browser profile manually and sign in. Then run
`python -m zepuppeteer resume-profile PROFILE`. The command clears the pause in
the app database. Future tasks are eligible at their next due time.
Skipped occurrences stay in history. Other profiles continue independently.

**Other failed tasks outside a scheduled stop window are suspended for that
task and profile until the scheduler restarts.**
The scheduler makes no immediate retry, even if the task/workflow config enables
`retries`. Later intervals cannot rerun it. Another schedule entry or workflow
containing the same failed task module is also suspended for that profile.
Independent tasks on that profile and the same task on other profiles continue.
Restarting the scheduler clears suspension and restores eligibility at the saved
next due time, or once immediately if overdue. `--once` starts a new scheduler
session each invocation and exits unsuccessfully if any due task fails.
Dry-run output includes `suspended` and the last error/status without clearing
suspensions. Cancelling a run does not suspend tasks.

Due times, last attempts, last successful completions, and results persist in
`data/runs.sqlite`, keyed by the absolute configuration
file path, profile ID, and task ID. Keep the same paths and database to preserve
timers across restarts. On restart, overdue work runs
once rather than replaying every missed occurrence. On first activation, a
daily/weekly task runs once if today's scheduled time has passed; otherwise it
waits for the next matching time. A changed task definition resets its due time
using these first-activation rules and discards the old workflow checkpoint.

Before browser work begins, the scheduler commits a workflow ID and the chosen
next interval to SQLite. Each completed step and its outputs are also committed.
After power loss, forced termination, Ctrl+C, or SIGTERM, restarting the same
schedule command with the same database resumes unfinished work before other due
jobs. Completed steps are skipped, saved outputs remain available to later steps,
and the active step starts again in a new browser. The same workflow history and
artifact directory are retained, with a new attempt directory for the resumed
step. If the workflow finished just before shutdown, its saved result is reused.
`--dry-run` marks unfinished jobs with `"resuming": true` and `"due": true`.

Progress is saved between steps. A resumed step can repeat website actions that
happened before its result was saved, but its stop deadline never moves. Daily
workflow entries require `start_time` and `stop_time`. Weekly workflow entries
also require `start_day` and `stop_day`. Times use the scheme's timezone. A daily
stop clock before or equal to its start clock belongs to the following day;
weekly stop days can cross the week boundary. The original occurrence and its
absolute stop timestamp are committed before any browser work starts.

Recovery checks each workflow independently against its original `stop_time`.
If its execution window is still open, it resumes the interrupted step, retains
completed steps and their outputs, and keeps the original cutoff. Failed
attempts remain retryable at the scheduler poll interval. During an uninterrupted
run, the cutoff ends timed workload and allows the normal Colab shutdown step.

If the cutoff has already passed at recovery, the workflow's remaining tasks
still resume from their checkpoints. A Telegram notice says that the named
workflow could not finalize properly before its stop time. Completed tasks are
not repeated. An expired keep-alive window completes immediately instead of
starting another timer, then later tasks, including `colab_driver.stop_runtime`, run.
A successful overdue recovery is recorded as `completed_late`; a failed recovery
remains `unfinished`. Other workflows continue recovering independently.

A missed-cutoff occurrence always produces a Telegram `workflow_unfinished`
notification, even if the ordinary notification flags are disabled. Overdue
recovery queues its notice before executing remaining tasks. Failed Telegram
delivery stays queued and retries after network recovery or another restart.
Delivery acknowledgments persist, preventing the same occurrence's notice from
being sent again on each recovery. Configure the bot token and chat ID as described above. A fully
completed occurrence is not reported as unfinished merely because the scheduler
restarted later.

On Linux, an exclusive lock prevents multiple schedulers using the same state
database. Keep the repository, profile data, and SQLite database on persistent
storage. `--dry-run` reads state without creating directories, changing due times,
writing history, installing browsers, or opening windows. Its preview includes
`stop_at`, `expired`, and `resuming`.

### Automatic scheduler startup after reboot

The installer initializes the app database as the service user, then creates a
systemd user service using this repository's virtual environment. It enables user lingering with
`loginctl`, so the service starts at boot without a login session. It restarts
after process crashes and runs visible browser windows on the configured desktop without a terminal. The complete
boot setup is included in the installer; no additional Python packages are
needed. Linux must provide `systemctl` and `loginctl`. Preview it first:

```bash
.venv/bin/python scripts/install_scheduler_service.py --schedule schedules/pearl_worker.json --user-service
.venv/bin/python scripts/install_scheduler_service.py --schedule schedules/pearl_worker.json --user-service --install
systemctl --user status zepuppeteer-scheduler.service
journalctl --user -u zepuppeteer-scheduler.service -f
```

Run the install command from the repository root in your desktop or VNC terminal.
The generated service captures `DISPLAY`, `WAYLAND_DISPLAY`, `XAUTHORITY`,
`XDG_RUNTIME_DIR`, and `DBUS_SESSION_BUS_ADDRESS` when set. Rerun the installer
from that session if these values change. VNC or the desktop must be available
when browser work starts; lingering alone does not start a desktop. It writes
`~/.config/systemd/user/zepuppeteer-scheduler.service`, enables it at boot, and starts
or restarts it. The generated example is `examples/zepuppeteer-scheduler.service`;
rerun the installer after moving the repository or changing the service's schedule
path. Edits to the JSON schedule take effect when the service restarts:

```bash
systemctl --user restart zepuppeteer-scheduler.service
systemctl --user disable --now zepuppeteer-scheduler.service
```

A system-wide installation is also available with `sudo` and `--install` without
`--user-service`; it writes `/etc/systemd/system/zepuppeteer-scheduler.service`.
User lingering may require administrator authorization on some distributions.

Inside Lightning Studios, the same installer also registers a managed block in
`~/.lightning_studio/on_start.sh`, which Lightning runs whenever the Studio
launches ([on-start actions documentation](https://lightning.ai/docs/platform/build/ai-studio/on-start-actions)).
The block restores lingering and starts the existing scheduler service, covering
boots that recreate system-owned service settings. Existing startup commands are
preserved, and the original file is backed up as `on_start.sh.before-zepuppeteer`.
Reinstalling updates the block instead of adding duplicates. The hook checks the
service with `--start-only`, avoiding a restart if boot already started it. It checks the
service's persistent enablement link, so `systemctl --user disable --now
zepuppeteer-scheduler.service` also disables this boot restoration.

The scheduler reconnects the browser to an existing Colab runtime during recovery
without issuing Run all again. Remote notebook execution and Google login still
need to be available; the app cannot reconstruct a runtime that Colab has deleted.

## Colab driver and human workflows

The driver implementation in `zepuppeteer/tasks/colab_driver/` uses Camoufox
through Playwright, with the existing selectors and browser JavaScript. Its workflow names are
`colab_driver`, `colab_driver_session`, `colab_driver_runtime_keep_alive`, and
`colab_driver_stop_runtime`. Replace old `colab.*` task references with
`colab_driver.*` and old `colab*` workflow names with their `colab_driver*`
counterparts. Profile configuration remains under `profile.platforms.colab`.
The checked-in schedule examples use the new names. Local schedules must also
use the new names before a scheduler restart.
Namespace-only changes preserve saved due times. Resuming an older driver
checkpoint translates its task names while retaining completed steps and outputs;
human workflows have separate identities and do not reuse driver checkpoints.

`zepuppeteer/tasks/colab_human/` is a separate implementation. It launches normal
Camoufox directly, focuses and maximizes the owned native window, and reads local screenshots with OCR and image matching.
It reuses the Camoufox fingerprint, cookies, and configured VPN from manual setup.
It uses OS mouse movements, clicks, scrolling, and keyboard input. It never
starts Playwright, opens a debugging connection, inspects the DOM, reads HTML,
or injects JavaScript. One human workflow owns the X11/VNC desktop at a time;
leave that desktop available and do not use it concurrently for other work.
Wayland-only sessions are not supported by the current desktop controls.

Install its optional dependencies:

```bash
python -m pip install -e '.[human]'
# Or use the lockfile and optional extra:
uv sync --locked --extra human
```

Human mode uses local Tesseract OCR to read screenshot text, and OpenCV template
matching to locate user-provided button/status crops. No vision-model endpoint,
API key, or external inference service is needed. Screenshots stay local.
Training status text is copied through the native X11 clipboard, using the
existing `python-xlib` dependency and normal keyboard input.

Install Tesseract normally, or use the rootless Ubuntu/Debian helper (this
workspace uses the local installation under `data/ocr`):

```bash
sudo apt-get install tesseract-ocr
# Alternative when sudo is unavailable:
python scripts/install_ocr.py
```

For a custom install destination, set `TESSERACT_CMD` to that installation's
`usr/bin/tesseract`; its adjacent libraries and English OCR data are detected automatically.

Place your cropped PNG images in `zepuppeteer/tasks/colab_human/src/`. Include the
button's outline and a little surrounding background, using the same browser
zoom, desktop scale, and theme as the running browser. Flat, undistinctive crops
are rejected. The matcher requires one high-confidence match; repeated cell
buttons are searched only beside the identified cell, never across the whole
page. No hardcoded button coordinates are used.

The main images are:

| Filename | What to crop |
| --- | --- |
| `connect.png`, `reconnect.png` | The disconnected runtime controls; Reconnect also confirms successful shutdown. |
| `connecting.png` | The runtime is still connecting. |
| `connected.png` | The green connection checkmark, searched only in the runtime toolbar. |
| `runtime_view_resources.png` | The View resources entry inside Colab's Runtime menu. |
| `run_all.png` | The notebook toolbar's Run all control, used for startup. |
| `cell_details.png` | The tagged cell's three-dot details menu. |
| `cell_view_output.png` | The View output fullscreen menu entry. |
| `cell_run.png` | An idle cell's Run control, used for shutdown cleanup. |
| `cell_running.png` | Optional running-cell crop; execution can instead be read from `[*]` or the Executing footer for the cell started in this session. |
| `cell_complete.png` | A successfully completed cell indicator. |
| `cell_error.png` | A failed-cell indicator, if shown. |
| `cell_queued.png` | A queued-cell indicator, if shown. |

Buttons are located from their reference images. Supply the controls needed by
your workflow using these names: `file_menu.png`, `save.png`,
`saved.png`, `runtime_menu.png`, `interrupt.png`,
`runtime_view_resources.png`, `disconnect.png`, `disconnect_message.png`, and
`disconnect_yes.png`. The disconnect dialog heading must be visible before Yes
is clicked. Disconnection then requires two observations of Connect/Reconnect;
Reconnect is never clicked to confirm deletion. `runtime_connected.png` remains
an optional alternative to `connected.png`. OCR can also read the fixed RAM/Disk
labels, without matching their changing numeric values. When an existing session
stays at Connecting, two fresh copies of the tagged status output can establish
activity if their text changes. Unchanged saved output does not establish a
working connection. Missing or ambiguous matches stop the task and keep
screenshots for review; the application does not invent button positions.

Set `ocr_templates_dir` in `[profile.platforms.colab]` to use another directory;
relative paths are resolved against `profile.toml`. Optional
`ocr_image_threshold` defaults to `0.94`, and `ocr_image_scales` defaults to
`[1.0]`. For different screenshot scales, supply explicit scales such as
`[0.9, 1.0, 1.1]`. Broad scaling or low thresholds make similar buttons harder to
distinguish. OCR currently uses English UI text. It navigates through the visible
Find interface and small scroll movements, re-reading screenshots after each
movement. It does not read hidden notebook HTML or accessibility properties.

Cells are identified by their first nonblank source line:

```python
#config
#training-1
#training-2
#training-5::status
#cleanup
```

Use unique markers and allow leading blank lines. Human mode waits 30 seconds
after opening the notebook before assessing it. After checking the connection
and remaining runtime duration, human startup clicks the toolbar's Run all
control using `run_all.png`. After the two-second pause used for every click,
it waits another 30 seconds before startup finishes and the window can close.
It does not scan individual
cell states or individually run cells. The result reports `run_all_clicked=true`, without
claiming that configuration or training completed.

Colab queues all code cells in notebook order, including `#cleanup` if execution
reaches it. Arrange the notebook for Run all. `training_numbers` and
`notebook_reference` are no longer required or used to select startup cells.
The `#config` marker is still used by keep-alive task 2, and shutdown locates
`#cleanup`, runs it separately, and waits for fresh completion before deletion.

When training status is needed, use one training source header containing
`::status`, such as `#training-5::status`. Human mode finds that header, clicks
its source to activate the cell, opens `cell_details.png`, and selects
`cell_view_output.png`. In fullscreen it clears the previous clipboard selection,
presses Ctrl+A and Ctrl+C, reads the copied text locally, and presses Escape to
return. Escape is also sent if copying fails. The fullscreen output is not
captured or read with OCR. Each successful sample is saved as
`training-status-NNNN.txt` under the task's artifact directory.

The connection check uses this flow when an existing session opens at Connecting,
sampling again after at least two seconds. Two different nonempty copies count
as live output activity; a normal connected indicator also remains valid. An
explicit Connect/Reconnect control is not overridden by saved output. Startup
preserves an existing session confirmed through output updates, reports
`training_output_updating=true`, and does not click Run all again. If status
cannot be copied, the check continues waiting for the normal connection indicator.
An explicitly requested new connection waits for that indicator as usual.

Human mode checks for a visible Sign in button or Google login page. It does not
open the account menu or verify an email address, and needs no `account_menu.png`.

Human keep-alive has exactly two actions: task `1` (File > Save), task `2`
(scroll down/up, click inside the `#config` source to focus its cell, then finish),
or `"random"` to choose between them. It does not open View resources during
keep-alive, reconnect a disconnected runtime, insert, delete, edit, or execute
cells. Startup opens Runtime > View resources to read remaining runtime duration,
using `runtime_menu.png` followed by `runtime_view_resources.png`; it does not
use the connection dropdown. A standalone keep-alive closes its owned browser when the task finishes;
a session workflow keeps the browser for the next action and cleanup. The session
workflow repeats these actions until its cutoff. Shutdown visually interrupts
execution, verifies `#cleanup` completed, and only then requests disconnection
and runtime deletion. Browser traces are unavailable for human workflows;
numbered screenshots, local OCR word/coordinate JSON, and `actions.jsonl` provide the execution record instead.

```bash
python -m zepuppeteer run --workflow colab_human --profile acc-5 --dry-run
python -m zepuppeteer run --workflow colab_human --profile acc-5 --no-install
python -m zepuppeteer run --workflow colab_human_runtime_keep_alive --profile acc-5
python -m zepuppeteer run --workflow colab_human_stop_runtime --profile acc-5
python -m zepuppeteer run --workflow colab_human_session --profile acc-5 --stop-time 11:40
python -m zepuppeteer schedule --schedule examples/colab_human_session_schedule.json --dry-run
```

## Google Colab driver task

`colab_driver.start_runtime` starts notebook execution. Its implementation is
`zepuppeteer/tasks/colab_driver/start_runtime.py`, with website navigation in
`zepuppeteer/websites/colab.py` and a ready-to-use workflow at
`config/workflows/colab_driver.toml`.

For each selected profile it opens a notebook in Camoufox's existing startup
window, waits for the editor and title, verifies the Google account and configured notebook name, and checks
that the notebook is connected to a runtime. With `auto_connect = true`, a
disconnected notebook uses Additional connection options → Connect to a hosted
runtime and waits up to 600 seconds (10 minutes) for connected indicators. If a
connection is already in progress, it waits without submitting another request. With
`auto_connect = false` (the default), a missing connection requires attention.

After connection, the task opens View resources and waits up to 120 seconds
(2 minutes) for the duration in "At your current usage level, this runtime may
last up to 4 hours 10 minutes." This example yields 15,000 seconds of remaining
runtime. Both `remaining_quota` and `time_remaining` report seconds; compute-unit
balances do not affect this check. Loading indicators, calculating text, and
missing durations are retried. If the duration remains unavailable, the task
reports an unverified quota. A confirmed duration of zero stops notebook execution.

The task logs the verified runtime duration, clicks Run all once, and waits for
the last **code** cell whose first line is not `#cleanup` to show a running
indicator, including when the runtime was already connected. Trailing cleanup
cells stay queued behind training and are excluded from this startup check.
An earlier running setup cell, a queued training cell, and saved output are not accepted
as proof that the main job started. Existing running or queued cells cause
`NeedsAttention` before clicking, so a previous job is not restarted accidentally.
`job_start_timeout_seconds` controls this wait and defaults to 300 seconds.

The Colab steps reuse the same window; the runner closes the profile when its
workflow finishes. It confirms job startup, not completion, and does not maintain a browser
connection or guarantee the job continues after closure. The included Colab
workflow allows 1,200 seconds per attempt to accommodate navigation, verification,
runtime startup, and earlier cells reaching the final job. Increase the workflow
timeout as well if increasing the job-start wait beyond that budget.

All three Colab tasks (`start_runtime`, `runtime_keep_alive`, and `stop_runtime`)
automatically choose Leave/Yes when the browser asks to leave a notebook with
unfinished work.

```bash
python -m zepuppeteer run --workflow colab_driver --dry-run
python -m zepuppeteer run --workflow colab_driver --profile acc-5
python -m zepuppeteer run --workflow colab_driver --profile acc-5
```

The current task reads its URL, account, and expected notebook name from this
table in the account's `profile.toml`:

```toml
[profile.platforms.colab]
login_username = "account@example.com"
notebook_url = "https://colab.research.google.com/drive/YOUR_NOTEBOOK_ID"
notebook_name = "your-notebook.ipynb"
use_vpn = false # Set true when profile VPN settings are configured.
auto_connect = true
job_start_timeout_seconds = 300
```

`use_vpn` defaults to `false`. When `true`, Camoufox is launched through the profile's
configured VPN before any notebook navigation, and the tunnel stays active until
Camoufox closes. Colab checks that same live tunnel before opening the notebook.
Missing tools, invalid settings, or failed connectivity raise `NeedsAttention`;
the browser is never retried through a direct connection. Configure the VPN as
described below.

`notebook_name` must match the title exactly, excluding the trailing ` - Colab`.
Use `notebook_url`, not the older `worker_url` key. The current implementation
does not use `params.notebook_url`, `settings.colab.notebook_url`, or a public
notebook fallback to select the URL; older template/workflow comments describing
those options do not apply to this version of the task. HTTPS Colab URLs are
accepted, including Drive/GitHub notebook paths, account-selection queries such
as `?authuser=1`, and cell fragments. Other hosts and URL credentials are rejected.

A sign-in/consent redirect, access restriction, blocking dialog, wrong/unverified
Google account, mismatched notebook name, unavailable connection menu, or runtime
that remains disconnected/unverified after the connection wait raises
`NeedsAttention`. The runner sends a Telegram alert when configured;
open the profile with `openProfile PROFILE --browser camoufox`, resolve the prerequisite, close Camoufox, and retry.
Login is not automated. Editor readiness is based on structural roles and the
notebook title. Login and runtime checks use English UI labels; website UI
changes or a different language may require updating the selectors. The login
and initial runtime checks each wait up to 15 seconds; after requesting or
observing an in-progress connection with `auto_connect`, the runtime wait is up
to 600 seconds (10 minutes). If the last code cell never starts, the job-start
wait also raises `NeedsAttention`; inspect earlier cells for errors or input requests.
Blocking consent/quota dialogs or other manual prerequisites require attention;
the task does not automatically accept them.

The successful result has `status="success"` and outputs `job_started=true`
and `last_cell_id`. It does not produce a success screenshot or `notebook.json`.
The runner still collects screenshots, error details, and traces on failure.
Success verifies the account, notebook name, runtime connection, and that the
last code cell started executing; it does not verify the job's eventual result.

### Keeping an existing Colab runtime active

`colab_driver.runtime_keep_alive` opens the same configured notebook and verifies its
VPN, Google account, notebook name, and existing runtime connection. By default,
it performs one of the five actions in `keepAlive`, keeping the page for later
workflow steps. It does not connect a disconnected runtime or click Run all,
even when `auto_connect = true`.
If the toolbar is stuck at Connecting, connected indicators or changing live
output can verify that the existing runtime is active; unchanged saved output
does not count. An unverified or disconnected runtime returns a failure requiring
attention, with its tab retained for runner evidence.

```bash
python -m zepuppeteer run --workflow colab_driver_runtime_keep_alive --profile acc-5
```

The workflow at `config/workflows/colab_driver_runtime_keep_alive.toml` chooses one action
at random by default. Set `task_number` in its step parameters to select one,
or set it to `"random"` to choose a fresh random action each time:

```toml
[steps.params]
task_number = 1
```

| `task_number` | Action |
| --- | --- |
| `1` | Save the notebook through File → Save. |
| `2` | Open View resources from Additional connection options. |
| `3` | Insert a code cell, then delete that new cell. |
| `4` | Insert a cell, type a status message, delete the cell without executing it, and save. |
| `5` | Update the first code cell below its `# Status update` marker with a timestamped status comment, then save. |
| `"random"` | Choose one of actions 1–5 independently for each action. |

The result reports `kept_alive`, `runtime_status`, and the performed `task_number`.
For independent repeated invocations, add `colab_driver.runtime_keep_alive` to a schedule.
For a fixed window within an ordered workflow, set these step parameters:

```toml
[steps.params]
duration_minutes = 120
every_minutes = [13, 20]
task_number = "random"
```

Timed mode keeps the notebook tab open, checks its connection before each action,
and performs an action immediately, then at randomized intervals for two hours.
`every_minutes` is a two-number range `[minimum, maximum]`; each interval is
sampled uniformly from that range. The example above chooses intervals from 13
to 20 minutes. Equal bounds such as `[15, 15]` give a fixed interval. Bounds must
be finite, nonnegative, and ordered. Fractional minutes are accepted, with no
fixed upper cap. A zero interval allows the next action to start as soon as the
previous action finishes; actions run sequentially.
The window starts when this step begins; action time counts toward the window
and does not shift the next interval. The final wait ends at the window deadline;
an action already in progress finishes before the step returns. `duration_minutes`
must be a finite positive number. `every_minutes` defaults to `[15, 15]` and
requires `duration_minutes`. Set `task_number` to an integer from 1 to 5 for a
fixed action, or `"random"` for a fresh random choice each time. Omitting it also
chooses random actions. Timed results also report
`actions_performed` and `duration_minutes`.
Set the step's `timeout_seconds` above the window length; the default 120-second
step timeout is too short for a two-hour window.

### Scheduling start, keep alive, then stop

`config/workflows/colab_driver_session.toml` starts the notebook, keeps it active within
its declared schedule window, then runs `colab_driver.stop_runtime`. The stop task
interrupts execution, runs `#cleanup`, and confirms runtime deletion. Startup and
reboot downtime count toward the same clock cutoff; there is no duration timer
to reset.

Add one entry to your scheme's `tasks` object:

```json
{
    "colab_driver_session": {
        "workflow": "colab_driver_session",
        "type": "daily",
        "start_time": "10:40",
        "stop_time": "11:40",
        "params": {
            "keep_alive_every_minutes": [8, 15],
            "task_number": "random"
        }
    }
}
```

For a weekly window, supply both days as well:

```json
{
    "colab_driver_session": {
        "workflow": "colab_driver_session",
        "type": "weekly",
        "start_day": "monday",
        "start_time": "10:40",
        "stop_day": "friday",
        "stop_time": "11:40",
        "params": {
            "keep_alive_every_minutes": [8, 15],
            "task_number": "random"
        }
    }
}
```

Both clocks use the scheme's timezone, which defaults to the top-level timezone.
Start and stop fields are required for every daily or weekly workflow reference;
legacy `at`/`days` remain supported for independently scheduled direct tasks.
`keep_alive_every_minutes` defaults to `[15, 15]`. Each interval is sampled again
from the range, and the first action is immediate. `task_number` defaults to
`"random"` and accepts integer actions 1–5; action 5 requires a `# Status update`
marker in the first code cell. The old duration and tolerance workflow parameters
are no longer accepted.

A complete example is `examples/colab_driver_session_schedule.json`. Your local schedule
can be previewed without opening a browser:

```bash
python -m zepuppeteer schedule --schedule schedules/pearl_worker.json --dry-run
python -m zepuppeteer schedule --schedule schedules/pearl_worker.json
```

Manual runs can set an explicit cutoff with `--stop-time` (HH:MM in UTC, or an
ISO timestamp with timezone offset):

```bash
python -m zepuppeteer run --workflow colab_driver_session --profile acc-5 --stop-time 11:40 --no-trace
```

Independent profiles can run concurrently, subject to `--max-concurrent`; jobs
for one profile queue. Recovery resumes unfinished workflows from their saved
steps, including overdue workflows. A missed stop time triggers a Telegram notice
that the workflow could not finalize properly before its cutoff; remaining tasks
continue. An interrupted keep-alive step keeps its original cutoff. If that
cutoff is already past, it finishes immediately and the shutdown step follows.
Cleanup can take additional time after the cutoff; notebook workload stops then,
while the stop task performs interruption, cleanup, and runtime deletion.

### Stopping a Colab runtime

`colab_driver.stop_runtime` verifies the configured notebook, Google account, and VPN,
then performs these steps in order:

1. Select Runtime → Interrupt execution when cells are running or queued, and
   wait until every code cell has stopped.
2. Find exactly one **code cell whose first line is `#cleanup`**, run that cell
   once, and wait for its execution to finish.
3. Select Runtime → Disconnect and delete runtime, confirm its shutdown dialog
   when present, and verify that the runtime disconnects.

For this task, `connecting` is treated as `connected` because Colab can leave
the toolbar stuck at Connecting while code still runs. Interruption and cleanup
must still complete, and the final shutdown must report `disconnected`.

Put your notebook's cleanup code below the marker, for example:

```python
#cleanup
print("Cleanup finished")
```

The marker must be on the first line, with the exact spelling `#cleanup`;
surrounding whitespace is allowed. A marker in a later line, markdown, or saved
output does not identify a cleanup cell. Duplicate matching code cells require
attention. Completion must come from this invocation: saved output or a cancelled
queue entry does not prove that cleanup ran. Missing cells, failed interruption,
cleanup errors, execution timeouts, or lost runtime connections stop the task
before it requests runtime deletion, preserving the tab for runner evidence.

The final deletion discards the runtime's in-memory state and temporary files;
save any needed results in your cleanup code. See the
[Colab runtime documentation](https://research.google.com/colaboratory/faq.html?hl=en).

```bash
python -m zepuppeteer run --workflow colab_driver_stop_runtime --profile acc-5
```

The workflow at `config/workflows/colab_driver_stop_runtime.toml` allows 900 seconds for
the complete task. Set these optional step parameters to adjust individual waits:

| Parameter | Default | Waits for |
| --- | --- | --- |
| `interrupt_timeout_seconds` | `60` | All running and queued code cells to stop. |
| `cleanup_timeout_seconds` | `300` | The `#cleanup` cell to execute and finish. |
| `stop_timeout_seconds` | `60` | The runtime to disconnect after the shutdown request. |

Increase the workflow's `timeout_seconds` as needed when increasing these waits.
Successful results include `cleanup_completed=true`, `cleanup_cell_id`,
`runtime_status="disconnected"`, and `runtime_stopped=true`. A runtime that is
already disconnected is skipped with `cleanup_completed=false` and
`runtime_stopped=false`; the task does not start a runtime to run cleanup.
Unverified shutdowns or blocking dialogs return a failure and retain the tab.

## Kaggle task

`kaggle.open_notebook` follows the Colab task structure: the task is in
`zepuppeteer/tasks/kaggle/open_notebook.py`, navigation is in
`zepuppeteer/websites/kaggle.py`, and `config/workflows/kaggle.toml` runs it.

Configure each account's `profile.toml` with:

```toml
[profile.platforms.kaggle]
login_username = "your-kaggle-username"
notebook_url = "https://www.kaggle.com/code/your-kaggle-username/your-notebook/edit"
notebook_name = "Your Notebook"
```

`login_username` is the Kaggle handle from your profile URL, rather than the
email used to sign in. The task verifies the account menu's profile link; a
notebook author's profile link is not proof of the active account. Notebook names
must match the page title exactly, excluding an optional ` | Kaggle` or
` - Kaggle` suffix. Use the displayed title, rather than the URL slug.

```bash
python -m zepuppeteer run --workflow kaggle --profile acc-5 --dry-run
python -m zepuppeteer run --workflow kaggle --profile acc-5
python -m zepuppeteer run --workflow kaggle --profile acc-5
```

The task reads those three values from `[profile.platforms.kaggle]`; it skips
profiles without that table. Workflow parameters and `settings.kaggle` do not
override them. HTTPS notebook URLs on `kaggle.com` and `www.kaggle.com` are
accepted, and a missing `/edit` suffix is added while preserving the query and
fragment. The configured account must already have access to the existing editor.
See [Kaggle's notebook documentation](https://www.kaggle.com/docs/notebooks) for
the service's notebook interface.

The task opens a new tab, waits for the editor's Save Version control and code
editor, then checks the account, notebook title, and running session. Sign-in or
verification, blocking dialogs, unsuitable account/name/session state, and
restricted access raise `NeedsAttention`, using the runner's existing Telegram
notification and failure evidence handling. It leaves the tab open on failure
and closes it on success, returning `status="success"` with `outputs={}`.

Login and session checks each wait up to 15 seconds and use English accessible
labels. Unrecognized UI returns an unverified state and requires attention.
These selectors have local DOM-fixture coverage; a signed-in Kaggle notebook
has not been used for end-to-end verification. The task does not sign in, start
sessions, edit or execute cells, or save notebook versions automatically.

## Profile VPN routing and connectivity checks

To require the configured VPN for every launch of a profile, add:

```toml
[profile]
use_vpn = true
```

`use_vpn = true` under `[profile.platforms.colab]` or another platform also
enables VPN routing when that platform runs in a workflow. Manual `openProfile`
and `createProfile` launches enable routing when any platform requires it.
The setting applies to the entire browser session and all its tabs, not only the
platform's notebook tab. Set up the VPN credentials under `[profile.vpn]` as below.

All Colab tasks (`start_runtime`, `runtime_keep_alive`, and `stop_runtime`) verify
the browser's live VPN before opening the notebook when `use_vpn = true`. A
missing or failed VPN stops the task before navigation. A successful check prints
`[acc-5] VPN connected | Ping 12.50 ms`; the displayed value measures an HTTPS
probe through that browser's tunnel, so it also works with V2Ray without ICMP.

VPN-enabled browsers run as your normal user inside their own Linux network
namespace. The launcher verifies the browser is in the intended kernel network
namespace before starting the browser. WireGuard is the only external interface in
its namespace; IPv4 and IPv6 destinations outside its configured routes are
unreachable. DNS uses the WireGuard configuration's numeric DNS servers, with a
public resolver fallback when none is specified. V2Ray uses a private bridge to Xray from a namespace
containing only loopback. Direct connections, proxy bypasses, QUIC, and WebRTC
cannot create an external route outside the configured VPN. A failed tunnel
leaves the browser disconnected.

The tunnel remains open for the browser's lifetime and is removed after the
browser exits. Host routes and host DNS settings stay unchanged. Existing Brave
instances using the same user-data root must be closed first, including other
native profiles sharing that root, so Chromium cannot hand the window to a
browser running outside the VPN. Linux, `ip`, `setpriv` (util-linux), and sudo
permission to create network namespaces are required for browser VPN routing.
Camoufox receives Firefox SOCKS proxy and remote-DNS settings for V2Ray;
Chromium-only proxy flags are excluded from its launch. WebRTC is disabled for
VPN-enabled Camoufox sessions. Browsers run as a normal desktop user.

`vpnCheck` accepts a profile directory name and tests an HTTPS request through
that profile's VPN without opening Brave. This standalone diagnostic creates its
own temporary probe tunnel; it does not launch or reconfigure a browser:

```bash
python -m zepuppeteer vpnCheck acc-5
python -m zepuppeteer vpnCheck acc-5 --profiles-dir ./profiles --timeout 20
```

Add one of these configurations to `profiles/<account>/profile.toml`:

```toml
[profile.vpn]
vpn_protocol = "wireguard"
wireguard_file = "tunnel.conf"
```

```toml
[profile.vpn]
vpn_protocol = "v2ray"
v2ray_link = "vless://YOUR_ID@vpn.example.com:443?security=tls&type=ws&path=%2Fvpn"
```

The same keys directly under `[profile]` or at the top level are also accepted.
`wireguard_file` can be absolute or relative to the containing `profile.toml`.
The command exits with an error for missing tools, invalid settings, or failed
connectivity; it never installs software. Both protocols need `curl`. V2Ray
needs `xray` on PATH and supports VLESS, VMess, Trojan, and SIP002 Shadowsocks
share links. Supported transports are TCP/RAW, WebSocket, gRPC, HTTPUpgrade, and
XHTTP, with none/TLS/REALITY security as appropriate. Unsupported link formats,
TCP header obfuscation, Shadowsocks plugins, and links disabling TLS verification
are rejected. Xray validates the generated configuration before starting.

WireGuard needs Linux network namespaces, kernel WireGuard support, `wg`
(wireguard-tools), and `ip` (iproute2). A normal user also needs `sudo` access.
Terminal runs reuse cached authorization or show sudo's native password prompt
before creating any network resources. The preflight runs the read-only
`sudo -n ip netns list`, so command-specific passwordless sudo access works even
when `sudo -v` requires a password. You can also run `sudo ip netns list` in the
same terminal before retrying the command. Runs without a terminal never prompt and
need sudo authorization configured in advance. All subsequent privileged
commands use `sudo -n`.
Keys and peer endpoints are validated before sudo or network setup. Endpoint
hostnames are resolved using the host's DNS and passed to `wg` as numeric IPs;
DNS errors identify that prerequisite directly. If `wg setconf` fails, its
diagnostic is shown with WireGuard keys redacted.

The stripped WireGuard configuration is staged as a root-owned mode-600 file in
`/etc/wireguard`, which is allowed by Ubuntu's `wg` AppArmor policy. The task uses
the standard `mkdir`, `install`, and `rm` utilities for this. It removes the file
immediately after loading, and also attempts removal on failure or cancellation.

The task creates a temporary WireGuard interface, moves it into a disposable
namespace, and routes only the probe IP there. It leaves host routes and DNS
unchanged, ignores wg-quick shell hooks, and does not reuse existing VPN
interfaces. Configured ListenPort and FwMark are omitted to avoid host conflicts.
See WireGuard's [network namespace documentation](https://www.wireguard.com/netns/)
for the interface isolation mechanism.

The default probe is `https://1.1.1.1/cdn-cgi/trace`. Override it with `--url`;
WireGuard requires a numeric IP host covered by the configuration's AllowedIPs
and a matching IPv4/IPv6 interface address. This checks internet access through
the tunnel, so a private-network VPN may need its own reachable HTTPS endpoint.
The result prints total HTTPS request latency in milliseconds. WireGuard also
attempts three ICMP pings when `ping` is installed; blocked/missing ICMP does not
fail an otherwise successful HTTPS check. V2Ray reports HTTPS latency because
the SOCKS proxy does not carry ICMP ping.

Xray runs as a temporary process with an authenticated SOCKS listener on
127.0.0.1 and no direct outbound fallback. Its temporary configuration is private
and removed on exit. Temporary processes, interfaces, and namespaces are cleaned
up on success, failure, timeout, or cancellation. Credentials are not printed.
The generated configuration uses the official
[Xray transports](https://xtls.github.io/en/config/transport.html) and
[config validation command](https://github.com/XTLS/Xray-docs-next/blob/main/docs/en/document/command.md).

For Python callers, use `await vpnCheck("acc-5", profiles_dir="./profiles")`
from `zepuppeteer.tasks.vpnCheck`. It returns a `TaskResult` with `profile`,
`vpn_protocol`, `connected`, `latency_ms`, and optional `ping_ms`. Existing
browser workflows can include `task = "vpnCheck"`; the task reads the current
profile's manifest and accepts `timeout` and `url` in `[steps.params]`.

## Writing tasks and website adapters

To add a website, create its adapter under `zepuppeteer/websites/`, then create a
package under `zepuppeteer/tasks/<site>/` with an `__init__.py` and task modules.
Put reusable login checks, selectors, and navigation in the adapter. Use
Playwright's role/label locators and explicit result checks there. Keep workflow
failure policy and browser launching in the runner.

Every workflow task exposes this contract:

```python
from zepuppeteer.models import NeedsAttention, TaskContext, task_result
from zepuppeteer.websites.my_portal import MyPortal


@task_result
async def run(ctx: TaskContext) -> dict:
    # MyPortal is your site's adapter; implement these methods for the real site.
    settings = ctx.profile.settings["my_portal"]
    page = await ctx.browser.new_page()
    portal = MyPortal(page, base_url=settings["base_url"])
    await portal.open()
    if not await portal.is_logged_in():
        raise NeedsAttention("Log in to my_portal before running this profile.")
    report_path = await portal.export_report(
        period=ctx.params["period"], destination=ctx.artifact_dir
    )
    await portal.verify_report(report_path)
    await page.close()
    return {
        "success": True,
        "error": "",
        "outputs": {"report_path": str(report_path)},
    }
```

This example illustrates a custom adapter; `MyPortal` is not included. The working
reference is `tasks/demo/fill_form.py` together with `websites/demo.py`.

`TaskContext` provides:

- `browser`: the current profile's Playwright `BrowserContext`.
- `profile`: its name, browser data paths, enabled flag, tags, and settings.
- `params`: a fresh copy of this step's parameters.
- `inputs`: a fresh copy of the declared earlier step's output dictionary.
- `artifact_dir`: an existing, unique directory for this attempt's files.
- `run_id` and `step_id`: identifiers for diagnostics and saved outputs.

Every task must return a dictionary with these required fields:

```json
{
    "success": true,
    "error": ""
}
```

For failure, return `{"success": false, "error": "The failure description"}`.
`success` must be a boolean; `error` must be a string, empty on success and
nonempty on failure. Optional `outputs` and `message` provide workflow data and
diagnostics. Outputs must be JSON-compatible dictionaries; convert paths to
strings. Dates, bytes, NaN, and arbitrary Python objects are rejected.

The `@task_result` decorator converts raised exceptions into failure dictionaries
while allowing cancellation to propagate. A raised `NeedsAttention("MFA is required")`
returns `success: false` and `error: "MFA is required"`, preserving that exact text.
All available Colab, Kaggle, VPN, profile setup/opening, and legacy example task
entry points use this decorator. A Colab keepAlive completion returns normally
with a result instead of exiting the application. Standalone CLI commands retain
a nonzero exit code when their task returns a failure dictionary.

`TaskResult` remains a dictionary helper: `TaskResult(outputs={...})` fills the
required success/error fields, and `TaskResult(success=False, error="...")`
creates a failure. Use `TaskResult(status="skipped", message="Nothing to export")`
when there is no work; this is a successful, skipped result. The decorator adds
`needs_attention: true` for `NeedsAttention` and `false` for other exceptions so
the runner preserves attention notification behavior. An explicit failure
dictionary defaults to requiring attention; set `needs_attention: false` for an
ordinary failure. A task that detects sign-out can raise `SignInRequired` or
return a failed result with `sign_in_required: true`. The runner persists the
profile pause before it delivers Telegram notifications.

When a workflow task reports `NeedsAttention`, the runner sends a Telegram alert
with the profile ID (and Brave display name when configured), platform, and
description. The platform is the first component of the task name, such as
`colab` for `colab_driver.start_runtime`. Successful tasks and ordinary failures do not
send attention alerts.

Configure the bot in `.env` at the repository root:

```dotenv
telegram_bot_token="your-bot-token"
telegram_chat_id="your-chat-id"
```

`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` environment variables take precedence
over `.env`. Telegram requests have a 10-second network timeout and run outside
the async event loop. Notification failures are logged without changing the
original task failure. The `.env` file is ignored by Git.
Accepted sends print Telegram's message ID so delivery attempts are visible in
the terminal.

Tasks must await their work and cooperate with cancellation. Close task-owned
pages after success; leaving a failing page open lets the runner capture it.
The runner closes the whole context after the profile finishes. Tasks should not
close that shared context or launch a second instance of the same profile.

## Failures, history, and artifacts

A failed required step stops the current profile's workflow and marks its
remaining steps skipped. The default `continue` policy runs the next profile;
`stop` also marks unstarted profiles skipped. A task that deliberately returns
`skipped` skips later steps that require its output, while independent subsequent
steps may still run. A profile with no failed steps counts as successful even if
some or all steps were deliberately skipped.

Each attempt gets a directory under:

```text
artifacts/<run-id>/<profile>-<hash>/<step>-<hash>/attempt-1/
```

Filesystem components are sanitized and include a short hash to prevent name
collisions. Task files can be retained on success. Failed attempts also retain a
`failure.json` with the error and open-page URLs, screenshots of up to five open
pages, and a Playwright `trace.zip` when tracing is available. Browser launch/setup
errors are recorded at the profile directory. Evidence collection is best effort:
its failure does not replace the task's original error. Successful attempt traces
are discarded; `--no-trace` disables trace recording. Task timeouts cover the task
coroutine; launch, cleanup, evidence capture, and retry delays are separate.

SQLite stores three levels of history:

| Table | Recorded information |
| --- | --- |
| `runs` | Workflow name, run ID, status, UTC timestamps, artifact root |
| `profile_runs` | Each selected profile's status, timestamps, and failure |
| `step_runs` | Task/step IDs, status, attempt count, latest attempt directory, outputs, message, error |

Writes are committed after each transition. A step row holds its final result and
attempt count; earlier failed attempts remain in their artifact directories.
Run statuses are `running`, `success`, `failed`, or `cancelled`. Profile/step
entries also use `pending` and `skipped`. Summary `skipped` counts unstarted
profiles; inspect step details for individual skipped tasks.

```bash
python -m zepuppeteer history --limit 10
python -m zepuppeteer history --run-id RUN_ID
```

History opens an existing database read-only. An absent database returns an empty
history list. A normal run exits with status 0 when selected profiles succeed and
1 if any profile fails. Invalid arguments use argparse's status 2. Ctrl+C or
SIGTERM cancels active work, closes its browser, records cancellation where
possible, and exits with status 130. Forced termination or power loss can leave
`running` entries; history is not proof that an interrupted website action did
not happen.

To investigate a failure, inspect its history and evidence, fix the cause, and use
`--profile` to select the affected account for a new run. A new run starts the
workflow from its first step. The `schedule` command automatically resumes
interrupted workflows from their saved step checkpoints. Manual `run` commands
do not resume previous runs; failed-step replay and parallel workers are not
implemented.

Browser data, history outputs, downloads, screenshots, and traces can contain
account information. They are ignored by Git, retained locally without automatic
cleanup, and should be handled like the underlying account data.

## Existing launcher and single-file tasks

The original commands and `run(context, profile)` task contract remain available:

```bash
# Open profiles in sequence; close each window to advance.
python -m zepuppeteer --profiles-dir ./profiles

# Preview discovery without opening or installing a browser.
python -m zepuppeteer --profiles-dir ./profiles --dry-run

# Run the original local interaction example on every enabled profile.
python -m zepuppeteer --profiles-dir ./profiles --task ./examples/demo_task.py
```

Legacy tasks define `async def run(context, profile)` in a Python file. `context`
is a Playwright persistent `BrowserContext`. They return the same `success`/`error`
dictionary; use `@task_result` to convert exceptions into failure dictionaries.
The runner owns browser lifecycle,
closes it after the task, and stops at the first failure. Legacy execution does
not use workflow history, retries, or failure artifacts. Existing imports of `Profile` and
`discover_profiles` from `zepuppeteer.brave`, and `run_profiles` from
`zepuppeteer.cli`, remain supported.

Legacy tasks now receive a Camoufox-backed Playwright `BrowserContext`. The
launcher uses Camoufox's generated Firefox options and does not install the old
Chromium `navigator.webdriver` JavaScript override. For direct Python use, discover
profiles with `discover_profiles(path, browser="camoufox")` and pass an installed
Camoufox executable to `run_profiles`. Existing task APIs remain the same.

Camoufox isolates ordinary JavaScript evaluation from page-defined globals. The
launcher enables its main-world API; use `page.evaluate("mw:...")` when reading
page-owned models. The Colab adapter reads Monaco and CodeMirror through that
API using JSON cell identities because main-world calls cannot accept element
handles. DOM locators and execution-state observers keep using Playwright's
isolated context. See [Camoufox's main-world documentation](https://camoufox.com/python/main-world-eval/).

## Profile transfer and password utilities

The import/export scripts below transfer Brave data for manual browser sessions. They
do not convert Chromium sessions into Camoufox profiles.

The existing scripts remain available:

```bash
python scripts/password_enc.py
python scripts/password_dec.py

python scripts/import_brave_profile.py "Work account" account-1 --dry-run
python scripts/import_brave_profile.py "Work account" account-1
python scripts/export_brave_profile.py "Work account" account-1
```

Password tools prompt for their inputs and use the AES-GCM helpers in
`src/utils.py`. Import/export accepts the Brave display name followed by the
repository profile folder name. Profile paths are relative to this repository,
regardless of the shell's current directory. The destination layout is
`profiles/<name>/src`, and `profile.toml` is left untouched.

**Transfers move data by default.** After copying and verifying SHA-256 checksums,
they update `Local State` and remove the source folder. Close Brave instances
using either location. `--copy` preserves the source, `--replace` backs up an
existing matching destination, and `--dry-run` previews changes. Use
`--brave-dir PATH` to override Ubuntu's Brave root or `--profiles-dir PATH` to use
another repository profile root.

Replaced folders and metadata snapshots are retained for recovery. Transfer
errors during the commit attempt to restore both sides; the operation is not a
filesystem-wide atomic transaction. Other profiles and destination global
settings are preserved. Encrypted cookies and saved logins still depend on the
original system keyring; transfer does not decrypt or migrate keyring secrets.

## Validation and development

```bash
python -m unittest discover -s tests -v
```

Tests exercise legacy compatibility, all profile layouts, imported internal
profile selection, metadata and group filtering, workflow schema validation,
output handoff, timeouts, retry declarations and attempts, skipped dependencies,
failure policies, cancellation including browser cleanup, JSON output validation,
SQLite history, and dry-run side effects. Installer tests mock APT commands.
Transfer tests verify copying, replacement, rollback, metadata preservation, and
running-browser checks.

When Camoufox and Playwright are installed, driver integration tests run local
workflow on two disposable profiles, check real failure screenshots/traces, and
verify `navigator.webdriver` across pages, frames, popups, reloads, and navigation.
They use temporary browser data and local/intercepted pages; they never use the
repository's account sessions. These tests need an environment that permits
launching visible Camoufox; they are skipped if Camoufox, Playwright, or a display is absent.
Colab tests cover URL/configuration validation, profile overrides, saved artifacts,
delayed/localized editors, sign-in redirects, permission dialogs, HTTP failures,
and incomplete editor shells. Automated Colab browser tests intercept requests
with local fixtures and do not depend on Google's availability.

Useful references: [Playwright Python](https://playwright.dev/python/docs/library),
[persistent browser contexts](https://playwright.dev/python/docs/api/class-browsertype#browser-type-launch-persistent-context),
[locators](https://playwright.dev/python/docs/locators),
[tracing](https://playwright.dev/python/docs/api/class-tracing), and
[Camoufox Python usage](https://camoufox.com/python/usage/), and
[Brave Linux installation](https://brave.com/linux/).

## Command reference

Run these commands from the repository root; replace placeholders such as
`PROFILE`, `WORKFLOW`, and `RUN_ID` with your own values. After installation,
`zepuppeteer` can replace `python -m zepuppeteer`; with uv, prefix Python commands
with `uv run`.

| Command | One-line explanation |
| --- | --- |
| `sudo apt-get update` | Refresh Ubuntu/Debian's native package index before installation. |
| `sudo apt-get install --only-upgrade brave-browser` | Upgrade an already-installed stable Brave package on Ubuntu/Debian. |
| `sudo apt-get install -y curl ca-certificates wireguard-tools iproute2 util-linux procps` | Install HTTPS and WireGuard connectivity-check dependencies on Ubuntu/Debian. |
| `sudo ip netns list` | Check sudo access to the network namespace command before retrying WireGuard connectivity checks. |
| `python3 -m venv .venv` | Create a local Python virtual environment. |
| `source .venv/bin/activate` | Activate the virtual environment in the current shell. |
| `python -m pip install -r requirements.txt` | Install the project's Python dependencies, including Camoufox and Playwright. |
| `python -m pip install -e .` | Install the project and its dependencies in editable mode. |
| `python -m zepuppeteer install` (or `uv run zepuppeteer install`) | Create or update the app database in place and print its location. |
| `uv sync --locked --extra human` | Install locked dependencies including native desktop controls for human workflows. |
| `python -m pip install -e '.[human]'` | Install the project with screenshot and OS input support. |
| `uv sync --locked` | Set up the project environment using the pinned dependencies in `uv.lock`. |
| `uv sync --locked --link-mode copy` | Install locked dependencies as local files so clearing a temporary package cache cannot break them. |
| `uv sync --locked --extra human --reinstall --link-mode copy` | Repair the environment with local copies of all locked dependencies, including the existing human extra. |
| `python -m camoufox fetch` | Download the Camoufox browser and fingerprint assets for the installed Python package. |
| `.venv/bin/python -m camoufox fetch` | Fetch Camoufox using this repository's environment without activating it. |
| `python -m camoufox version` | Inspect the Camoufox package and installed browser versions. |
| `python -m camoufox --help` | Show Camoufox's browser management commands. |
| `python -m zepuppeteer createProfile PROFILE --browser camoufox` | Create or reopen the driver's separate Firefox profile for manual login. |
| `.venv/bin/python -m zepuppeteer createProfile PROFILE --browser camoufox` | Set up a driver's login using the repository's installed dependencies directly. |
| `python -m zepuppeteer openProfile PROFILE --browser camoufox` | Open normal Camoufox without a driver, using the saved fingerprint, login data, and VPN. |
| `.venv/bin/python -m zepuppeteer openProfile PROFILE --browser camoufox` | Open the saved Camoufox profile using this repository's Python environment directly. |
| `python -m zepuppeteer profiles --browser camoufox` | List driver profile paths without requiring Brave or launching a browser. |
| `.venv/bin/python -m zepuppeteer removeProfile PROFILE --browser camoufox` | Remove the closed account's Camoufox browser data, sessions, and saved fingerprint. |
| `.venv/bin/python -m zepuppeteer removeProfile PROFILE --browser camoufox --dry-run` | Preview the Camoufox directory to remove without changing files. |
| `python -m zepuppeteer remove-profile PROFILE` | Remove Camoufox data using the alternate command name; Camoufox is the default browser for removal. |
| `python -m zepuppeteer bot` | Keep Telegram queries and workflow control available without running a browser or scheduler. |
| `python -m zepuppeteer bot --profiles-dir PATH --config-dir PATH` | Run the listener with the app database and specified profile and configuration directories. |
| `mkdir -p ~/.config/systemd/user` | Create the user service unit directory on Linux. |
| `cp examples/zepuppeteer-bot.service ~/.config/systemd/user/zepuppeteer-bot.service` | Install the edited Telegram listener user service template. |
| `systemctl --user daemon-reload` | Reload user service definitions after editing the unit. |
| `systemctl --user enable --now zepuppeteer-bot.service` | Start the listener and enable it whenever the user service manager starts. |
| `systemctl --user status zepuppeteer-bot.service` | Inspect the listener service's status. |
| `sudo loginctl enable-linger "$USER"` | Keep this account's user service manager running after logout. |
| `journalctl --user -u zepuppeteer-bot.service -f` | Follow the listener service's logs. |
| `systemctl --user disable --now zepuppeteer-bot.service` | Stop the listener and disable automatic startup. |
| `.venv/bin/python scripts/install_scheduler_service.py --schedule SCHEDULE.json` | Preview the boot service for a schedule without installing it. |
| `sudo .venv/bin/python scripts/install_scheduler_service.py --schedule SCHEDULE.json --user "$USER" --install` | Initialize the app database and install, enable, and start the scheduler system service. |
| `.venv/bin/python scripts/install_scheduler_service.py --schedule SCHEDULE.json --user-service --install` | Initialize the app database, install the user service, enable lingering, and start the scheduler. |
| `.venv/bin/python scripts/install_scheduler_service.py --schedule SCHEDULE.json --user-service --install --start-only` | Restore boot configuration and start the scheduler without restarting an active instance. |
| `systemctl --user status zepuppeteer-scheduler.service` | Inspect the scheduler user service status. |
| `systemctl status zepuppeteer-scheduler.service` | Inspect a system-wide scheduler service installation. |
| `journalctl --user -u zepuppeteer-scheduler.service -f` | Follow the scheduler user service logs. |
| `systemctl --user restart zepuppeteer-scheduler.service` | Restart the scheduler user service and reload its schedule. |
| `systemctl --user disable --now zepuppeteer-scheduler.service` | Stop the user scheduler service and disable its startup. |
| `journalctl -u zepuppeteer-scheduler.service -f` | Follow the scheduler service logs. |
| `sudo systemctl restart zepuppeteer-scheduler.service` | Restart the service and reload its schedule JSON. |
| `sudo systemctl disable --now zepuppeteer-scheduler.service` | Stop the scheduler service and disable automatic boot startup. |
| `python -m zepuppeteer --help` | Show the available application commands. |
| `python -m zepuppeteer COMMAND --help` | Show the arguments accepted by a particular application command. |
| `python -m zepuppeteer profiles` | List enabled profiles and their browser paths as JSON. |
| `python -m zepuppeteer profiles --names` | Print only selected profile directory names, one per line. |
| `python -m zepuppeteer profiles --include-disabled` | List profiles including those disabled in their metadata. |
| `python -m zepuppeteer createProfile PROFILE` | Initialize or reopen a Brave profile for manual login, preserving existing configuration. |
| `python -m zepuppeteer create-profile PROFILE` | Run the same profile initialization command using its alternate name. |
| `python -m zepuppeteer createProfile PROFILE --dry-run` | Preview profile initialization without creating files or opening Brave. |
| `python -m zepuppeteer openProfile PROFILE` | Open the account's existing Camoufox profile for manual login (the default browser). |
| `.venv/bin/python -m zepuppeteer openProfile PROFILE` | Open an existing Camoufox profile with the project's dependencies, bypassing a separate Conda Python. |
| `python -m zepuppeteer open-profile PROFILE` | Run the manual browser launcher using its alternate name. |
| `python -m zepuppeteer openProfile PROFILE --dry-run` | Preview the account's existing Camoufox profile without opening it or changing files. |
| `python -m zepuppeteer openProfile PROFILE --browser brave` | Open the account's separate Brave profile for a manual login session. |
| `python -m zepuppeteer openProfile PROFILE --browser brave --dry-run` | Print the account's resolved native Brave command without opening it. |
| `python -m zepuppeteer run --workflow WORKFLOW` | Run a named workflow or workflow TOML file across selected profiles. |
| `python -m zepuppeteer run --workflow WORKFLOW --dry-run` | Validate and print the workflow plan without opening a browser or writing execution history. |
| `python -m zepuppeteer run --workflow WORKFLOW` | Execute the workflow in visible browser windows. |
| `python -m zepuppeteer run --workflow demo --group demo` | Run the local demo workflow on the configured demo profile group. |
| `python -m zepuppeteer run --workflow colab_driver --profile PROFILE` | Run the configured Google Colab notebook workflow for one profile. |
| `python -m zepuppeteer run --workflow colab_driver_runtime_keep_alive --profile PROFILE` | Perform one keep-alive action on the profile's existing Colab runtime. |
| `python -m zepuppeteer run --workflow colab_driver_stop_runtime --profile PROFILE` | Interrupt execution, run the `#cleanup` cell to completion, then delete the Colab runtime. |
| `python -m zepuppeteer run --workflow colab_driver_session --profile PROFILE --stop-time HH:MM --no-trace` | Start Colab, keep it active until the UTC cutoff, then shut down its runtime. |
| `python -m zepuppeteer schedule --schedule examples/colab_driver_session_schedule.json --dry-run` | Preview the example Colab start/stop window without opening a browser. |
| `python -m zepuppeteer run --workflow colab_human --profile PROFILE --dry-run` | Preview the screenshot-based Camoufox startup without using the desktop. |
| `python -m zepuppeteer run --workflow colab_human --profile PROFILE --no-install` | Open normal Camoufox, verify the runtime, and click Run all using its image crop. |
| `python -m zepuppeteer run --workflow colab_human_runtime_keep_alive --profile PROFILE` | Save or scroll and focus a cell using screenshots and native mouse/keyboard input. |
| `python -m zepuppeteer run --workflow colab_human_stop_runtime --profile PROFILE` | Visually interrupt training, verify #cleanup completion, and disconnect the runtime. |
| `python -m zepuppeteer run --workflow colab_human_session --profile PROFILE --stop-time HH:MM` | Run the native desktop Colab session until its UTC cutoff, then clean up and stop. |
| `python -m zepuppeteer schedule --schedule examples/colab_human_session_schedule.json --dry-run` | Preview the example human Colab schedule without opening a desktop session. |
| `python -m zepuppeteer run --workflow kaggle --profile PROFILE` | Verify the configured Kaggle notebook's account, title, and running session. |
| `mkdir -p schedules` | Create the local schedule directory ignored by Git. |
| `cp examples/schedule.json schedules/schedule.json` | Copy the schedule template for editing with your profile IDs and timing. |
| `python -m zepuppeteer schedule --dry-run` | Validate the JSON schedule and preview resolved tasks and due times without side effects. |
| `sudo apt-get install -y tigervnc-standalone-server tigervnc-viewer openbox xauth x11-utils` | Install the VNC server, window manager, X11 authentication, and display readiness tools for profile desktops. |
| `vncviewer -AcceptClipboard=0 -SendClipboard=0 SOCKET` | View an active profile desktop from its printed Unix socket without sharing clipboards. |
| `python -m zepuppeteer schedule --max-concurrent 2 --no-install` | Run up to two profile jobs concurrently, starting and stopping each assigned desktop as needed. |
| `python -m zepuppeteer schedule --no-install` | Continuously execute due tasks using their installed browsers on your desktop. |
| `python -m zepuppeteer schedule --schedule PATH` | Run the scheduler with a particular JSON configuration file. |
| `python -m zepuppeteer schedule --once --no-install` | Run currently due tasks once and exit, reporting failure if any task fails. |
| `python -m zepuppeteer schedule --profile PROFILE --poll-seconds 60` | Schedule only the selected profile, checking for due work every minute. |
| `python -m zepuppeteer vpnCheck PROFILE` | Check HTTPS connectivity through the profile's configured VPN without opening Brave. |
| `python -m zepuppeteer vpnCheck PROFILE --timeout 20 --url https://1.1.1.1/cdn-cgi/trace` | Check VPN connectivity with an explicit timeout and HTTPS probe URL. |
| `python -m zepuppeteer history` | Print recent workflow execution history as JSON. |
| `python -m zepuppeteer resume-profile PROFILE` | Clear sign-in, CAPTCHA, access, or VPN-verification pauses after manual resolution so future tasks can run. |
| `python -m zepuppeteer history --limit 10` | Show at most ten recent workflow runs. |
| `python -m zepuppeteer history --run-id RUN_ID` | Show profile and step results for a particular run. |
| `python -m zepuppeteer history --state-db /path/to/runs.sqlite` | Read history from a specific SQLite database. |
| `python -m zepuppeteer --profiles-dir ./profiles` | Open enabled profiles sequentially in legacy mode, advancing when each browser closes. |
| `python -m zepuppeteer --profiles-dir ./profiles --dry-run` | Preview Camoufox profile discovery without opening or installing a browser. |
| `python -m zepuppeteer --profiles-dir ./profiles --task ./examples/demo_task.py` | Run the legacy single-file demo task on each enabled profile on your desktop. |
| `python -m zepuppeteer --profiles-dir ./profiles --help` | Show the options supported by the legacy launcher. |
| `sudo apt-get install tesseract-ocr` | Install the local OCR engine from Ubuntu/Debian packages. |
| `python scripts/install_ocr.py` | Install official OCR packages under data/ocr without root. |
| `python scripts/install_ocr.py --destination PATH` | Extract the rootless OCR installation to a chosen directory. |
| `python scripts/install_ocr.py --help` | Show the rootless OCR installer options. |
| `python scripts/password_enc.py` | Prompt for a password and string key, then print an encrypted token. |
| `python scripts/password_dec.py` | Prompt for an encrypted token and its original key, then print the decrypted password. |
| `python scripts/import_brave_profile.py "Work account" PROFILE` | Move a named native Brave profile into the repository's managed profile storage. |
| `python scripts/export_brave_profile.py "Work account" PROFILE` | Move a managed profile back into native Brave storage under the supplied display name. |
| `python scripts/import_brave_profile.py --help` | Show import arguments and transfer options. |
| `python scripts/export_brave_profile.py --help` | Show export arguments and transfer options. |
| `python -m unittest discover -s tests -v` | Run the unit tests and any browser integration tests whose prerequisites are available. |

Common options can be combined with the commands that support them:

| Option | One-line explanation |
| --- | --- |
| `--profiles-dir PATH` | Select the profile root for discovery, workflows, scheduling, profile creation, manual opening, VPN checks, legacy launching, or transfers. |
| `--layout auto`, `--layout isolated`, `--layout native` | Choose browser-data discovery layout for `profiles`, `run`, `schedule`, or the legacy launcher. |
| `--config-dir PATH` | Select the group and workflow configuration directory for `profiles`, `run`, or `schedule`. |
| `--group NAME` | Select a named profile group for `profiles`, `run`, or `schedule`. |
| `--profile PROFILE` | Filter `profiles`, `run`, or `schedule` by profile directory name; repeat to select multiple names. |
| `--names` | Print only profile directory names for `profiles`, preserving the selected filters and order. |
| `--tag TAG` | Require a profile tag for `profiles`, `run`, or `schedule`; repeat to require multiple tags. |
| `--executable PATH` | Select Camoufox for both workflow modes/legacy tasks, or the chosen browser for manual profile setup. |
| `--browser camoufox`, `--browser brave` | Select profile storage (default: camoufox for `openProfile`, brave for `profiles` and `createProfile`). |
| `--no-install` | Require an installed browser instead of fetching Camoufox or installing Brave. |
| `--dry-run` | Preview workflows, scheduling, profile creation, manual opening, legacy launching, or transfers without performing their changes. |
| `--state-db PATH` | Optional compatibility override for commands that already use a custom SQLite file. |
| `--artifacts-dir PATH` | Choose the task-output and failure-evidence root for `run` or `schedule`. |
| `--no-trace` | Disable Playwright trace recording for `run` or `schedule`. |
| `--schedule PATH` | Select the scheduler JSON file (default `./schedules/schedule.json`). |
| `--max-concurrent N` | Limit simultaneous scheduled profile jobs (default 2); use 1 for sequential execution. |
| `--poll-seconds SECONDS` | Set the positive number of seconds between scheduler scans (default 30). |
| `--once` | Drain tasks due at scheduler startup, including queued tasks, then exit. |
| `--brave-dir PATH` | Override native Brave's user-data root for import or export. |
| `--copy` | Preserve the transfer source instead of moving it during import or export. |
| `--replace` | Back up and replace an existing matching transfer destination during import or export. |

Profile transfers **move data by default**; close Brave instances using either
location before importing or exporting. Use `--dry-run` to preview a transfer
and `--copy` when the source should remain in place.
