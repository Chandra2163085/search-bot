import argparse
import json
import logging
import re
import sys
from datetime import date
from getpass import getpass
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

from langsmith import tracing_context
from pydantic import ValidationError
from sqlalchemy import select

from .application_store import Applications
from .browser import BrowserPool
from .checkpoints import checkpointer
from .config import Settings, configure_logging, utcnow
from .db import Database
from .digests import deliver_digest, digest_status, search_digest
from .contracts import DiscoveryError
from .discovery import WebDiscovery
from .jobs import email_results, search_jobs
from .messaging import EmailClient
from .models import JobListing, JobSearch, User
from .resumes import import_resume
from .scheduler import build_scheduler
from .workflow import ApplicationGraph, Reply

logger = logging.getLogger(__name__)


def parser():
    root = argparse.ArgumentParser(prog="search-bot")
    root.add_argument("--env-file", type=Path, help="Path to a settings file")
    sub = root.add_subparsers(dest="command", required=True)
    for name in ("migrate", "add-user", "scheduler"):
        sub.add_parser(name)
    for name in ("digest-search", "digest-deliver", "digest-status"):
        sub.add_parser(name).add_argument("--date", type=date.fromisoformat)
    search = sub.add_parser("search-jobs")
    search.add_argument("--user", type=int, required=True)
    search.add_argument("--role", required=True)
    search.add_argument("--years", type=float, required=True)
    search.add_argument("--location", required=True)
    source = search.add_mutually_exclusive_group(required=True)
    source.add_argument("--resume", type=Path)
    source.add_argument("--resume-id", type=int)
    search.add_argument("--profile", type=Path, help="Optional JSON overrides when importing a resume.")
    sub.add_parser("email-jobs").add_argument("search_id", type=int)
    sub.add_parser("list-jobs").add_argument("search_id", type=int)
    start = sub.add_parser("application-start")
    start.add_argument("listing_id", type=int)
    start.add_argument("--interactive", action="store_true")
    sub.add_parser("application-status").add_argument("thread_id")
    resume = sub.add_parser("application-resume")
    resume.add_argument("thread_id")
    resume.add_argument("interrupt_id")
    resume.add_argument("--reply", type=Path, help="Read the response from JSON instead of a private prompt.")
    sub.add_parser("application-recover").add_argument("thread_id")
    attach = sub.add_parser("application-attach")
    attach.add_argument("thread_id")
    return root


def output(value):
    print(json.dumps(value, ensure_ascii=True, indent=2), flush=True)


def object_file(path):
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("Provide a JSON object.")
    return value


def read_reply(file=None):
    raw = object_file(file) if file else json.loads(getpass("Reply JSON: "))
    return Reply.model_validate(raw)


def interactive_input(browser):
    result = Queue(maxsize=1)

    def read():
        try:
            result.put(getpass("Reply JSON (blank to exit and keep this checkpoint): "))
        except (EOFError, KeyboardInterrupt):
            result.put("")

    Thread(target=read, daemon=True).start()
    while True:
        try:
            return result.get(timeout=min(1, browser.settings.browser_session_ttl))
        except Empty:
            browser.expire()


def interact(graph, state):
    while state["pending"]:
        output(state)
        raw = interactive_input(graph.browser)
        if not raw:
            return
        try:
            reply = Reply.model_validate_json(raw)
            state = graph.continue_run(state["thread_id"], state["pending"][0]["id"], reply)
        except (ValidationError, ValueError):
            print("Invalid reply for this review.", file=sys.stderr)
    output(state)


def add_user(db):
    name = input("Full name: ").strip()
    email = input("Email: ").strip()
    if not 1 <= len(name) <= 250 or len(email) > 320 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise ValueError("Provide a name and valid email address.")
    with db.session.begin() as session:
        user = User(full_name=name, email=email.casefold(), timezone=db.settings.zone.key)
        session.add(user)
        session.flush()
        return user.id


def run_application(db, args):
    store = Applications(db)
    if args.command == "application-status":
        # Reading a checkpoint needs no browser or allowlist.
        store.context(args.thread_id)
        with checkpointer(db) as saver:
            graph = ApplicationGraph(store, None, saver, db.settings.application_round_limit)
            output(graph.status(args.thread_id))
        return
    with BrowserPool(db.settings) as browser, checkpointer(db) as saver, tracing_context(enabled=False):
        graph = ApplicationGraph(store, browser, saver, db.settings.application_round_limit)
        match args.command:
            case "application-start":
                state = graph.start(args.listing_id)
                if args.interactive:
                    interact(graph, state)
                else:
                    output(state)
            case "application-resume":
                output(graph.continue_run(args.thread_id, args.interrupt_id, read_reply(args.reply)))
            case "application-recover":
                output(graph.continue_run(args.thread_id))
            case "application-attach":
                state = graph.status(args.thread_id)
                if state["pending"] and "refresh" in state["pending"][0]["actions"]:
                    state = graph.continue_run(args.thread_id, state["pending"][0]["id"], Reply(action="refresh"))
                interact(graph, state)


def dispatch(db, args):
    settings = db.settings
    match args.command:
        case "migrate":
            db.migrate()
        case "add-user":
            output({"user_id": add_user(db)})
        case "scheduler":
            build_scheduler(db, WebDiscovery(settings), EmailClient(settings)).start()
        case "digest-search":
            search_digest(db, WebDiscovery(settings), args.date or utcnow().astimezone(settings.zone).date())
        case "digest-deliver":
            deliver_digest(db, EmailClient(settings), args.date or utcnow().astimezone(settings.zone).date())
        case "digest-status":
            output(digest_status(db, args.date or utcnow().astimezone(settings.zone).date()))
        case "search-jobs":
            settings.cipher()
            discovery, mailer = WebDiscovery(settings), EmailClient(settings)
            if args.profile and not args.resume:
                raise ValueError("Profile overrides require --resume.")
            resume_id = args.resume_id or import_resume(
                db, args.user, args.resume, object_file(args.profile) if args.profile else None
            )
            search_id = search_jobs(db, discovery, args.user, resume_id,
                                    args.role, args.years, args.location)
            output({"search_id": search_id, "resume_id": resume_id})
            email_results(db, mailer, search_id)
        case "email-jobs":
            email_results(db, EmailClient(settings), args.search_id)
        case "list-jobs":
            with db.session() as session:
                if session.get(JobSearch, args.search_id) is None:
                    raise ValueError("Unknown job search.")
                listings = session.scalars(select(JobListing).where(
                    JobListing.job_search_id == args.search_id
                ).order_by(JobListing.match_score.desc(), JobListing.id))
                output([{"id": row.id, "title": row.title, "company": row.company,
                         "location": row.location, "status": row.status, "apply_url": row.apply_url}
                        for row in listings])
        case _:
            run_application(db, args)


def main(argv=None):
    args = parser().parse_args(argv)
    configure_logging()
    try:
        options = {"_env_file": args.env_file} if args.env_file else {}
        settings = Settings(**options)
    except ValidationError as exc:
        fields = sorted({".".join(map(str, error["loc"])) for error in exc.errors(include_input=False)})
        print("Configuration failed. Check: " + (", ".join(field for field in fields if field) or "digest settings"),
              file=sys.stderr)
        return 2
    except Exception as exc:
        logger.warning("event=configuration_failed error_type=%s", type(exc).__name__)
        return 2
    try:
        dispatch(Database(settings), args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        logger.warning("event=command_failed command=%s error_type=%s", args.command, type(exc).__name__)
        if isinstance(exc, DiscoveryError) or (
            isinstance(exc, ValueError) and str(exc).startswith("Missing settings: ")
        ):
            print(str(exc), file=sys.stderr)
        else:
            print("Command failed. Consult the command help and setup or recovery steps in README.md.",
                  file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

