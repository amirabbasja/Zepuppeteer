"""Command-line entry points for workflows, discovery, history, and legacy tasks."""

import argparse
import asyncio
from contextlib import AsyncExitStack
from dataclasses import asdict
import importlib.util
import inspect
import json
import math
import os
from pathlib import Path
import signal
import sys

from .brave import find_brave, install_brave
from .camoufox_browser import find_camoufox, install_camoufox, validate_desktop
from .deadlines import resolve_stop_at_time, utcnow
from .models import normalize_task_result
from .telegram.notifications import warn_scheduler_pauses
from .profiles import discover_profiles, load_profile, select_profiles
from .runner import run_profiles, run_workflow  # Keep the original public runner import working.
from .state import StateStore, default_state_db, read_history, read_sign_in_pauses
from .workflows import load_workflow, resolve_tasks, workflow_backend, workflow_path


def load_task(filename: str):
    path = Path(filename).expanduser().resolve(strict=True)
    spec = importlib.util.spec_from_file_location("zepuppeteer_user_task", path)
    if spec is None or spec.loader is None:
        raise ValueError("Task must be a Python module (.py file).")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    task = getattr(module, "run", None)
    if not inspect.iscoroutinefunction(task):
        raise ValueError("Task module must define async def run(context, profile).")
    return task


def _profile_arguments(result, *, required=False):
    result.add_argument("--profiles-dir", required=required, default=None if required else "./profiles",
                        help="Directory containing profile folders (default: ./profiles)")
    result.add_argument("--layout", choices=["auto", "isolated", "native"], default="auto")


def _state_argument(command):
    command.add_argument("--state-db", default=default_state_db(), metavar="PATH",
                         help="Override the app database for an existing custom installation")


def _browser_arguments(result):
    result.add_argument("--executable", help="Camoufox binary for workflows, or the selected browser for manual profile setup")
    result.add_argument("--no-install", action="store_true", help="Fail instead of fetching/installing a missing browser")
    result.add_argument("--dry-run", action="store_true", help="Preview without installing or launching")


def _selection_arguments(result):
    result.add_argument("--config-dir", default="./config", help="Configuration directory (default: ./config)")
    result.add_argument("--group", default="all", help="Named profile group (default: all enabled profiles)")
    result.add_argument("--profile", action="append", help="Intersect with a profile directory name; repeatable")
    result.add_argument("--tag", action="append", help="Require this profile tag; repeatable")


def _positive_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("Must be a finite positive number of seconds.")
    return seconds


def _positive_integer(value):
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Must be a positive integer.") from error
    if number < 1:
        raise argparse.ArgumentTypeError("Must be a positive integer.")
    return number


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        description="Run Camoufox workflows using a driver or native desktop input across profiles.",
        epilog="Legacy mode is also supported: zepuppeteer --profiles-dir PATH [--task FILE]")
    commands = result.add_subparsers(dest="command", required=True)
    install = commands.add_parser("install", help="Initialize the app database, optionally setting up the Cloudflare Telegram bot")
    install.add_argument("--cloudflare-bot", action="store_true", help="Also reuse or deploy the Telegram bot on Cloudflare")
    agent = commands.add_parser("agent", help="Connect configured local schedulers to the Cloudflare bot using REST polling")
    agent.add_argument("--config", default="./data/telegram-agent.json", help="Private machine registration/configuration JSON")
    agent.add_argument("--once", action="store_true", help="Report status, handle at most one command, acknowledge it, and exit")
    for name, description in (
        ("discontinue-schedule", "Remove saved plans and scheduling state so the current JSON can take effect today"),
        ("resume-schedule", "Clear a legacy schedule-disable marker without removing saved plans"),
    ):
        management = commands.add_parser(name, help=description)
        management.add_argument("--schedule", required=True, help="JSON configuration path identifying the schedule")
        _state_argument(management)
        management.add_argument("--dry-run", action="store_true", help="Preview the change without modifying the database")
    bot = commands.add_parser("bot", help="Keep Telegram commands available without a browser or scheduler")
    _state_argument(bot)
    bot.add_argument("--profiles-dir", default="./profiles")
    bot.add_argument("--config-dir", default="./config")
    workflow = commands.add_parser("run", help="Run an ordered workflow on selected profiles")
    _profile_arguments(workflow)
    _selection_arguments(workflow)
    _browser_arguments(workflow)
    workflow.add_argument("--workflow", required=True, help="Workflow name or path to a .toml file")
    _state_argument(workflow)
    workflow.add_argument("--artifacts-dir", default="./artifacts", help="Task output and failure evidence root")
    workflow.add_argument("--no-trace", action="store_true", help="Disable browser trace recording")
    workflow.add_argument("--stop-time", help="Manual workflow cutoff: HH:MM in UTC, or an ISO timestamp with offset")
    for name, aliases, description, filename in (
        ("session_scheduler", ["schedule"], "Run recurring sessions from JSON schemes and profile overrides", "schedule.json"),
        ("auto_scheduler", [], "Plan and persist daily activity budgets, then run the saved sessions", "auto_schedule.json"),
    ):
        schedule = commands.add_parser(name, aliases=aliases, help=description)
        _profile_arguments(schedule)
        _selection_arguments(schedule)
        _browser_arguments(schedule)
        schedule.add_argument("--schedule", default=f"./schedules/{filename}", help="JSON schedule configuration")
        schedule.add_argument("--poll-seconds", type=_positive_seconds, default=30,
                              help="Seconds between due-task scans (default: 30)")
        schedule.add_argument("--max-concurrent", type=_positive_integer, default=2,
                              help="Maximum simultaneous profile jobs (default: 2; use 1 for sequential execution)")
        schedule.add_argument("--once", action="store_true", help="Run currently due tasks once, then exit")
        schedule.add_argument("--overrun", action="store_true",
                              help="Remove this config's saved plans/progress and create a fresh schedule from its current JSON")
        _state_argument(schedule)
        schedule.add_argument("--artifacts-dir", default="./artifacts", help="Task output and failure evidence root")
        schedule.add_argument("--no-trace", action="store_true", help="Disable browser trace recording")
    profiles = commands.add_parser("profiles", help="List selected profiles without opening Brave")
    _profile_arguments(profiles)
    _selection_arguments(profiles)
    profiles.add_argument("--include-disabled", action="store_true")
    profiles.add_argument("--names", action="store_true", help="Print only profile names, one per line")
    profiles.add_argument("--browser", choices=["brave", "camoufox"], default="brave")
    create = commands.add_parser("createProfile", aliases=["create-profile"],
                                 help="Initialize or reopen a Brave profile for manual login")
    create.add_argument("profile_name", help="Profile directory name (existing configuration is preserved)")
    create.add_argument("--profiles-dir", default="./profiles")
    create.add_argument("--browser", choices=["brave", "camoufox"], default="brave",
                        help="Use camoufox to prepare driver task logins (default: brave)")
    create.add_argument("--executable", help="Path or command name of the selected browser binary")
    create.add_argument("--no-install", action="store_true", help="Fail instead of installing/fetching the selected browser")
    create.add_argument("--dry-run", action="store_true", help="Preview without creating files or opening Brave")
    open_profile = commands.add_parser("openProfile", aliases=["open-profile"],
                                       help="Open an existing profile in Camoufox for manual login")
    open_profile.add_argument("profile_name", help="Profile directory name")
    open_profile.add_argument("--profiles-dir", default="./profiles")
    open_profile.add_argument("--browser", choices=["brave", "camoufox"], default="camoufox",
                              help="Browser for manual login (default: camoufox)")
    open_profile.add_argument("--executable", help="Path or command name of the selected browser binary")
    open_profile.add_argument("--no-install", action="store_true", help="Fail instead of fetching missing Camoufox")
    open_profile.add_argument("--dry-run", action="store_true", help="Preview the selected browser and profile without launching")
    remove = commands.add_parser("removeProfile", aliases=["remove-profile"],
                                 help="Remove a closed Camoufox profile, including sessions and fingerprint")
    remove.add_argument("profile_name", help="Profile directory name")
    remove.add_argument("--profiles-dir", default="./profiles")
    remove.add_argument("--browser", choices=["camoufox"], default="camoufox",
                        help="Browser data to remove (default: camoufox)")
    remove.add_argument("--dry-run", action="store_true", help="Preview the Camoufox data directory to remove")
    vpn = commands.add_parser("vpnCheck", help="Check one profile's VPN without opening Brave")
    vpn.add_argument("profile_name", help="Profile directory name")
    vpn.add_argument("--profiles-dir", default="./profiles")
    vpn.add_argument("--timeout", type=float, default=15, help="Probe timeout in seconds (default: 15)")
    vpn.add_argument("--url", default="https://1.1.1.1/cdn-cgi/trace", help="HTTPS connectivity probe URL")
    history = commands.add_parser("history", help="Read execution history as JSON")
    _state_argument(history)
    history.add_argument("--limit", default=20, type=int)
    history.add_argument("--run-id", help="Show profile and step details for one run")
    resume = commands.add_parser("resume-profile", help="Allow future tasks after resolving sign-in, CAPTCHA, access, or VPN verification pauses")
    resume.add_argument("profile_name", help="Profile directory name")
    _state_argument(resume)
    return result


def legacy_parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        description="Launch Camoufox profiles sequentially, optionally running a Playwright task on each."
    )
    _profile_arguments(result, required=True)
    _browser_arguments(result)
    result.add_argument("--task", help="Python module defining async def run(context, profile)")
    _state_argument(result)
    return result


def _profile_json(profile):
    from .profile_desktop import assigned_display
    from .execution_policy import execution_policy
    # Settings may contain account-specific data; discovery output omits their contents.
    return {"name": profile.name, "user_data_dir": str(profile.user_data_dir),
            "profile_directory": profile.profile_directory, "enabled": profile.enabled, "tags": profile.tags,
            "browser_display_name": profile.browser_display_name, "desktop_display": assigned_display(profile),
            "execution": asdict(execution_policy(profile))}


async def run(args) -> None:
    command = getattr(args, "command", None)
    if command == "schedule":
        command = args.command = "session_scheduler"
    if command == "install":
        from .auto_scheduler import AutoScheduleStore
        from .telegram.commands import initialize
        with AutoScheduleStore() as state:
            initialize(state)
            print(f"Application database ready at {state.path}")
        if args.cloudflare_bot:
            from .telegram.cloudflare import install_cloudflare_bot
            install_cloudflare_bot()
        return
    if command == "agent":
        from .telegram.agent import run_agent
        run_agent(args.config, once=args.once)
        return
    if command in {"discontinue-schedule", "resume-schedule"}:
        from .schedule_management import change_schedule_status
        result = change_schedule_status(args.state_db, args.schedule,
                                        discontinue=command == "discontinue-schedule", dry_run=args.dry_run)
        print(json.dumps(result, indent=2))
        return
    if command in {"session_scheduler", "auto_scheduler"} and not args.dry_run and not args.overrun:
        from .schedule_management import read_schedule_status
        status = read_schedule_status(args.state_db, args.schedule)
        if status["discontinued"]:
            print(f"Schedule has a legacy disable marker: {status['schedule']}\n"
                  "Use discontinue-schedule with the same --schedule path to remove its saved plan and start fresh.", flush=True)
            return
    if command == "bot" or (command not in {"session_scheduler", "auto_scheduler", "profiles", "history", "resume-profile", "removeProfile", "remove-profile"}
                             and not getattr(args, "dry_run", False)):
        from .telegram.bot import telegram_app_bot
        profiles = getattr(args, "profile", None) or []
        if getattr(args, "profile_name", None):
            profiles = [args.profile_name]
        async with telegram_app_bot(command or "legacy", state_db=getattr(args, "state_db", None),
                                    profiles=profiles, required=command == "bot",
                                    profiles_dir=getattr(args, "profiles_dir", "./profiles"),
                                    config_dir=getattr(args, "config_dir", "./config")):
            if command == "bot":
                print("Telegram command listener running. Press Ctrl+C to stop.", flush=True)
                await asyncio.Event().wait()
            else:
                await _run(args)
    else:
        await _run(args)


async def _run(args) -> None:
    command = getattr(args, "command", None)
    if command == "resume-profile":
        with StateStore(args.state_db) as state:
            resumed = state.resume_profile(args.profile_name)
        print(f"Profile {args.profile_name!r} " + ("resumed." if resumed else "has no active pause."))
        return
    if command in {"removeProfile", "remove-profile"}:
        from .tasks.removeProfile import removeProfile
        result = await removeProfile(args.profile_name, profiles_dir=args.profiles_dir, dry_run=args.dry_run)
        if not result.success:
            raise RuntimeError(result.error)
        return
    if command in {"openProfile", "open-profile", "createProfile", "create-profile"} and args.browser == "camoufox":
        from .tasks.camoufox_profile import camoufox_profile
        result = await camoufox_profile(args.profile_name, profiles_dir=args.profiles_dir,
            executable=args.executable, no_install=args.no_install, dry_run=args.dry_run,
            create=command in {"createProfile", "create-profile"})
        if not result.success:
            raise RuntimeError(result.error)
        return
    if command in {"openProfile", "open-profile"}:
        from .tasks.openProfile import openProfile
        result = await openProfile(args.profile_name, profiles_dir=args.profiles_dir, executable=args.executable,
                                   dry_run=args.dry_run)
        if not normalize_task_result(result).success:
            raise RuntimeError(result["error"])
        return
    if command in {"createProfile", "create-profile"}:
        from .tasks.createProfile import createProfile
        result = await createProfile(args.profile_name, profiles_dir=args.profiles_dir, executable=args.executable,
                                     no_install=args.no_install, dry_run=args.dry_run)
        if not normalize_task_result(result).success:
            raise RuntimeError(result["error"])
        return
    if command == "vpnCheck":
        from .tasks.vpnCheck import vpnCheck
        result = await vpnCheck(args.profile_name, profiles_dir=args.profiles_dir, timeout=args.timeout, url=args.url)
        if not normalize_task_result(result).success:
            raise RuntimeError(result["error"])
        return
    if command == "history":
        print(json.dumps(read_history(args.state_db, limit=args.limit, run_id=args.run_id), indent=2))
        return
    workflow = load_workflow(workflow_path(args.workflow, args.config_dir)) if command == "run" else None
    browser_name = getattr(args, "browser", "brave") if command == "profiles" else "camoufox"
    automated = command in {"run", "session_scheduler", "auto_scheduler"} or getattr(args, "task", None)
    pauses = read_sign_in_pauses(args.state_db) if automated else {}
    deferred = pauses if pauses and not args.dry_run else {}
    available_profiles = discover_profiles(args.profiles_dir, args.layout, browser=browser_name, defer_browser_for=deferred)
    profiles = select_profiles(
        available_profiles, group=getattr(args, "group", None),
        groups_file=Path(getattr(args, "config_dir", "config")) / "groups.toml",
        names=getattr(args, "profile", None), tags=getattr(args, "tag", None),
        include_disabled=getattr(args, "include_disabled", False))
    if command == "profiles":
        if browser_name == "camoufox":
            profiles = [profile for profile in profiles if profile.user_data_dir.is_dir()]
        if args.names:
            print("\n".join(profile.name for profile in profiles))
        else:
            print(json.dumps([_profile_json(profile) for profile in profiles], indent=2))
        return
    if command == "auto_scheduler":
        await _run_auto_command(args, available_profiles, profiles)
        return
    manual_stop = (resolve_stop_at_time(args.stop_time, utcnow())
                   if command == "run" and args.stop_time else None)
    if workflow and any(step.wait_until_stop for step in workflow.steps) and manual_stop is None:
        raise ValueError(f"Workflow {workflow.name} requires --stop-time HH:MM, or a daily/weekly schedule window.")
    tasks = resolve_tasks(workflow) if workflow else None
    scheduled_jobs = []
    if command == "session_scheduler":
        from .schedule_config import load_schedule
        from .session_scheduler import ScheduleStore, run_scheduler, schedule_plan, scheduler_lock

        selected = {profile.name for profile in profiles}
        scheduled_jobs = [job for job in load_schedule(args.schedule, available_profiles, args.config_dir)
                          if job.profile.name in selected]
        if not scheduled_jobs:
            raise ValueError("No enabled scheduled tasks match the selected profiles.")
        profiles = list({(job.profile.name, job.profile.user_data_dir): job.profile for job in scheduled_jobs}.values())
        tasks = {}
        for job in scheduled_jobs:
            tasks.update(resolve_tasks(job.workflow))
    task_filename = getattr(args, "task", None)
    workflows = [workflow] if workflow else [job.workflow for job in scheduled_jobs]
    needs_driver = not workflows or any(workflow_backend(item) == "driver" for item in workflows)
    needs_desktop = any(workflow_backend(item) == "desktop" for item in workflows)
    if args.dry_run:
        executable = find_camoufox(args.executable)
        plan = {
            "executable": executable or "Camoufox will be installed with python -m camoufox fetch",
            "browser": "camoufox",
            "automation": "mixed" if needs_driver and needs_desktop else "driver" if needs_driver else "desktop",
            "profiles": [_profile_json(profile) for profile in profiles],
        }
        if workflow:
            plan["workflow"] = asdict(workflow)
            plan["state_db"] = str(Path(args.state_db).expanduser().resolve())
            plan["artifacts_dir"] = str(Path(args.artifacts_dir).expanduser().resolve())
        for item in plan["profiles"]:
            if item["name"] in pauses:
                item["sign_in_required"] = pauses[item["name"]]
        if scheduled_jobs:
            plan["schedule"] = str(Path(args.schedule).expanduser().resolve())
            plan["max_concurrent"] = args.max_concurrent
            plan["desktop_lifecycle"] = "on-demand"
            plan["scheduled_tasks"] = schedule_plan(scheduled_jobs, args.state_db, fresh=args.overrun)
            if args.overrun:
                plan["overrun"] = True
            for item, job in zip(plan["scheduled_tasks"], scheduled_jobs):
                item["browser"] = "camoufox"
                item["automation"] = workflow_backend(job.workflow)
                item["user_data_dir"] = str(job.profile.user_data_dir)
                item["desktop_display"] = _profile_json(job.profile)["desktop_display"]
            plan["state_db"] = str(Path(args.state_db).expanduser().resolve())
            plan["artifacts_dir"] = str(Path(args.artifacts_dir).expanduser().resolve())
        print(json.dumps(plan, indent=2))
        return
    if scheduled_jobs:
        from .profile_desktop import assign_desktop, desktop_dependencies
        from .schedule_worker import execute_scheduled_job

        await warn_scheduler_pauses(scheduled_jobs, read_sign_in_pauses(args.state_db), scheduler="session_scheduler")
        # Install/locate the binary once; each worker owns its browser session.
        async with AsyncExitStack() as preparation:
            _, args.executable = await _browser_session("desktop", args, preparation)
        desktop_dependencies()
        with scheduler_lock(args.state_db), ScheduleStore(args.state_db) as state:
            if args.overrun:
                from .schedule_management import remove_saved_schedule
                with state.connection:
                    state.connection.execute("BEGIN IMMEDIATE")
                    removed = remove_saved_schedule(state.connection, args.schedule)
                print(f"Overrun: cleared saved scheduling state for {Path(args.schedule).expanduser().resolve()}: {removed}", flush=True)
            for profile in profiles:
                assign_desktop(profile)

            async def execute(job):
                return await execute_scheduled_job(job, state, args)

            print(f"Watching {len(scheduled_jobs)} scheduled task(s); "
                  f"up to {args.max_concurrent} simultaneous profiles; poll interval {args.poll_seconds:g}s.", flush=True)
            from .telegram.bot import telegram_scheduler_bot
            async with telegram_scheduler_bot(scheduled_jobs, state,
                                              command="session_scheduler",
                                              profiles_dir=args.profiles_dir, config_dir=args.config_dir):
                failed = await run_scheduler(scheduled_jobs, execute, state, poll_seconds=args.poll_seconds,
                                             once=args.once, artifact_root=args.artifacts_dir,
                                             max_concurrent=args.max_concurrent)
        if failed:
            raise RuntimeError(f"{failed} scheduled task(s) failed; inspect workflow history for details.")
        return
    # Validate task and environment before changing the system.
    task = load_task(task_filename) if task_filename else None
    async with AsyncExitStack() as browser_sessions:
        sessions = {}

        async def session_for(backend):
            if backend not in sessions:
                sessions[backend] = await _browser_session(backend, args, browser_sessions)
            return sessions[backend]

        async def browser_for(backend, profile):
            if profile.name in deferred:
                root = Path(args.profiles_dir).expanduser().resolve()
                native = args.layout == "native" or (args.layout == "auto" and (root / "Local State").is_file())
                profile = load_profile(root / profile.name, native=native, browser="camoufox")
            playwright, executable = await session_for(backend)
            return playwright, executable, profile

        # Keep startup validation for runnable work. A scheduler started with only
        # paused profiles can prepare its browser later, after a manual resume.
        assignments = ([(job.profile, workflow_backend(job.workflow)) for job in scheduled_jobs] if scheduled_jobs else
                       [(profile, workflow_backend(workflow) if workflow else "driver") for profile in profiles])
        for profile, backend in assignments:
            if profile.name not in pauses or not (workflow or scheduled_jobs or task):
                await session_for(backend)
        if workflow:
            with StateStore(args.state_db) as state:
                summary = await run_workflow(None, profiles, None, workflow, tasks, state,
                                             args.artifacts_dir, trace=not args.no_trace,
                                             scheduled_stop_at=manual_stop, browser_for=browser_for)
            if summary.failed:
                raise RuntimeError(f"Workflow {workflow.name} failed for {summary.failed} profile(s); "
                                   f"inspect history with --run-id {summary.run_id}.")
        else:
            playwright, executable = sessions.get("driver", (None, None))
            await run_profiles(playwright, profiles, executable, task, state_db=args.state_db,
                               task_name=Path(task_filename).name if task_filename else None, browser_for=browser_for)


async def _run_auto_command(args, available_profiles, profiles):
    from .auto_schedule_config import load_auto_schedule
    from .auto_scheduler import AutoScheduleStore, auto_schedule_plan, planned_jobs, run_auto_scheduler
    from .session_scheduler import scheduler_lock

    requirements = load_auto_schedule(args.schedule, available_profiles, args.config_dir)
    selected = {profile.name for profile in profiles}
    if not any(job.profile.name in selected for job in requirements):
        raise ValueError("No enabled auto_scheduler tasks match the selected profiles.")
    for job in requirements:
        resolve_tasks(job.workflow)
    if args.dry_run:
        plan = auto_schedule_plan(requirements, args.state_db, max_concurrent=args.max_concurrent, fresh=args.overrun)
        plan["entries"] = [entry for entry in plan["entries"] if entry["profile"] in selected]
        plan["scheduler"] = "auto_scheduler"
        if args.overrun:
            plan["overrun"] = True
        plan["state_db"] = str(Path(args.state_db).expanduser().resolve())
        print(json.dumps(plan, indent=2))
        return
    from .profile_desktop import desktop_dependencies
    from .schedule_worker import execute_scheduled_job
    from .telegram.bot import telegram_scheduler_bot

    with scheduler_lock(args.state_db), AutoScheduleStore(args.state_db) as state:
        if args.overrun:
            removed = state.overrun_day(requirements, utcnow(), max_concurrent=args.max_concurrent)
            print(f"Overrun: replaced saved scheduling state for {Path(args.schedule).expanduser().resolve()}: {removed}", flush=True)
        plan = state.ensure_day(requirements, utcnow(), max_concurrent=args.max_concurrent)
        jobs = [job for job in planned_jobs(plan) if job.profile.name in selected]
        for job in jobs:
            resolve_tasks(job.workflow)
        await warn_scheduler_pauses(jobs, read_sign_in_pauses(args.state_db), scheduler="auto_scheduler")
        async with AsyncExitStack() as preparation:
            _, args.executable = await _browser_session("desktop", args, preparation)
        desktop_dependencies()
        print(f"auto_scheduler: saved day {plan['day']} ({plan['timezone']}) in {state.path}; "
              f"{len(jobs)} selected session(s).", flush=True)

        async def execute(job):
            return await execute_scheduled_job(job, state, args)

        async with telegram_scheduler_bot(jobs, state, command="auto_scheduler",
                                          profiles_dir=args.profiles_dir, config_dir=args.config_dir):
            failed = await run_auto_scheduler(requirements, execute, state, poll_seconds=args.poll_seconds,
                once=args.once, artifact_root=args.artifacts_dir, max_concurrent=args.max_concurrent,
                selected_profiles=selected, live_jobs=jobs)
    if failed:
        raise RuntimeError(f"{failed} auto_scheduler attempt(s) failed; inspect workflow history for details.")


async def _browser_session(backend, args, stack):
    validate_desktop()
    executable = find_camoufox(args.executable)
    if not executable:
        if args.no_install:
            raise RuntimeError("Camoufox is not installed. Run python -m camoufox fetch or remove --no-install.")
        install_camoufox()
        executable = find_camoufox()
        if not executable:
            raise RuntimeError("Camoufox fetch finished but the browser could not be found.")
    if backend == "desktop":
        return None, executable
    try:
        from playwright.async_api import async_playwright
    except ImportError as error:
        raise RuntimeError("Playwright is missing. Install the project with: python -m pip install -e .") from error
    return await stack.enter_async_context(async_playwright()), executable


def main(argv=None) -> None:
    arguments = list(sys.argv[1:] if argv is None else argv)
    modern = not arguments or not arguments[0].startswith("-") or arguments[0] in {"-h", "--help"}
    args = (parser() if modern else legacy_parser()).parse_args(arguments)
    # asyncio.run handles SIGINT by cancelling the runner, executing its finally blocks.
    previous_term = signal.getsignal(signal.SIGTERM)

    def terminate(*_):
        signal.raise_signal(signal.SIGINT)

    signal.signal(signal.SIGTERM, terminate)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        raise SystemExit(130)
    except Exception as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1)
    finally:
        signal.signal(signal.SIGTERM, previous_term)
