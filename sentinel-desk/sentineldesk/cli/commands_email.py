"""Email-evidence commands: ask, email scan/sync/reprocess, daily landing loop."""

from __future__ import annotations

import argparse

from .. import db
from ..agent.embeddings import embedder_for
from ..agent.model import load_model_provider
from ..agent.rag_index import index_emails
from ..agent.tools import default_tool_registry
from ..agent.workflow import answer_with_workflow
from ..config import Paths, ensure_dirs
from ..daily import build_daily_landing_summary
from ..email.connectors import EmailSyncRequest, LocalJsonEmailConnector
from ..email.ingest import (
    ingest_messages,
    load_email_json,
    reprocess_stored_messages,
    stored_email_messages,
)
from ..email.imap import ImapAccount, ImapSyncError, resolve_imap_account
from ..email.models import EmailMessage
from ..gmail_sync import DEFAULT_DAILY_GMAIL_QUERY, run_gmail_readonly_sync
from ..gmail_sync_diagnostics import record_gmail_sync_failure
from ..imap_sync import (
    IMAP_CONFIG_EXAMPLE,
    check_imap_account,
    configured_imap_accounts,
    imap_failure_payload,
    run_imap_sync_accounts,
)
from .common import paths_from_args, print_json


def load_email_messages(path: str) -> list[EmailMessage]:
    return load_email_json(path)


def cmd_ask(args: argparse.Namespace) -> int:
    paths = paths_from_args(args)
    messages = load_email_messages(args.email_json) if args.email_json else stored_email_messages(paths)
    answer = answer_with_workflow(args.question, provider=load_model_provider(paths), messages=messages, registry=default_tool_registry(paths), paths=paths)
    print_json(
        {
            "intent": answer.intent.value,
            "answer": answer.answer,
            "confidence": answer.confidence,
            "uncertain": answer.uncertain,
            "requires_confirmation": answer.requires_confirmation,
            "tool_calls": list(answer.tool_calls),
            "citations": [citation.__dict__ for citation in answer.citations],
            "metadata": answer.metadata,
        }
    )
    return 0


def cmd_email_scan(args: argparse.Namespace) -> int:
    paths = paths_from_args(args)
    ensure_dirs(paths)
    connector = LocalJsonEmailConnector(args.json, materialize_date_tokens=bool(getattr(args, "fixture_dates", False)))
    messages = list(connector.search(EmailSyncRequest(query=args.query or "", limit=args.limit)).messages)
    print_json(ingest_messages(paths, messages))
    return 0


def cmd_email_sync_gmail(args: argparse.Namespace) -> int:
    paths = paths_from_args(args)
    ensure_dirs(paths)
    db.init_db(paths)
    query = args.query or ""
    state = db.get_connector_state(paths, connector="gmail_api", account_id=args.account)
    since = args.since if args.since is not None else str((state or {}).get("cursor") or "")
    try:
        result = run_gmail_readonly_sync(
            paths,
            account_id=args.account,
            query=query,
            since=args.since,
            limit=args.limit,
            credentials_env=args.credentials_env,
            token_env=args.token_env,
        )
    except Exception as error:
        diagnostics = record_gmail_sync_failure(
            paths,
            error=error,
            account_id=args.account,
            command="email sync-gmail",
            query=query,
            since=since,
            limit=args.limit,
            credentials_env=args.credentials_env,
            token_env=args.token_env,
            actor="user",
        )
        print_json({"error": "gmail_sync_failed", "diagnostics": diagnostics})
        return 1
    print_json({"oauth": result["oauth"], "sync": {key: value for key, value in result.items() if key != "oauth"}})
    return 0


def cmd_email_sync_imap(args: argparse.Namespace) -> int:
    paths = paths_from_args(args)
    ensure_dirs(paths)
    db.init_db(paths)
    accounts = _imap_accounts_or_report(paths, args)
    if accounts is None:
        return 1
    if args.check:
        checks: list[dict[str, object]] = []
        for account in accounts:
            try:
                checks.append(check_imap_account(account))
            except Exception as error:
                checks.append(imap_failure_payload(account, error))
        print_json({"checks": checks, "external_writes_performed": False})
        return 1 if any("error" in item for item in checks) else 0
    summary = run_imap_sync_accounts(
        paths,
        accounts,
        query=args.query or "",
        since=args.since,
        limit=args.limit,
        actor="user",
        command="email sync-imap",
    )
    print_json(summary)
    return 1 if summary["accounts_failed"] else 0


def _imap_accounts_or_report(paths: Paths, args: argparse.Namespace) -> list[ImapAccount] | None:
    """--account picks one configured mailbox (or describes an ad-hoc one with
    the override flags); without it, every [[imap.accounts]] entry is used."""
    account_arg = getattr(args, "imap_account", None)
    try:
        configured = configured_imap_accounts(paths)
        if account_arg:
            matches = [account for account in configured if account.address == account_arg.strip().lower()]
            accounts = matches or [
                resolve_imap_account(
                    account_arg,
                    provider=args.provider or "",
                    host=args.host or "",
                    port=args.port or 0,
                    password_env=args.password_env or "",
                    username=args.username or "",
                    folder=args.folder or "",
                )
            ]
        else:
            accounts = configured
    except ImapSyncError as error:
        print_json({"error": error.kind, "message": str(error), "hint": error.hint})
        return None
    if not accounts:
        print_json(
            {
                "error": "no_imap_accounts",
                "message": f"No mailboxes configured. Add [[imap.accounts]] entries to {paths.config}, or pass --account.",
                "example_config": IMAP_CONFIG_EXAMPLE,
            }
        )
        return None
    return accounts


def cmd_email_reprocess(args: argparse.Namespace) -> int:
    paths = paths_from_args(args)
    ensure_dirs(paths)
    print_json(
        reprocess_stored_messages(
            paths,
            limit=args.limit,
            rebuild_calendar_drafts=not args.no_calendar_drafts,
        )
    )
    return 0


def cmd_daily_run(args: argparse.Namespace) -> int:
    paths = paths_from_args(args)
    ensure_dirs(paths)
    db.init_db(paths)
    if sum(bool(flag) for flag in (args.email_json, args.sync_gmail, args.sync_imap)) > 1:
        print_json({"error": "Use only one of --email-json, --sync-gmail, --sync-imap."})
        return 1
    sync_summary: dict[str, object] | None = None
    imap_failed = False
    if args.email_json:
        fixture_dates = bool(getattr(args, "fixture_dates", False))
        connector = LocalJsonEmailConnector(args.email_json, materialize_date_tokens=fixture_dates)
        messages = list(connector.search(EmailSyncRequest(query=args.query or "", limit=args.limit)).messages)
        ingest_summary = ingest_messages(paths, messages)
        sync_summary = {
            "mode": "local_json",
            "external_network": False,
            "source": str(args.email_json),
            "query": args.query or "",
            # Recorded so a reader of the summary can tell whether message text was
            # taken verbatim or had fixture date tokens materialized.
            "fixture_dates_materialized": fixture_dates,
            **ingest_summary,
        }
    elif args.sync_gmail:
        state = db.get_connector_state(paths, connector="gmail_api", account_id=args.account)
        since = args.since if args.since is not None else str((state or {}).get("cursor") or "")
        query = args.query or DEFAULT_DAILY_GMAIL_QUERY
        try:
            sync_summary = run_gmail_readonly_sync(
                paths,
                account_id=args.account,
                query=args.query or "",
                default_query=DEFAULT_DAILY_GMAIL_QUERY,
                since=args.since,
                limit=args.limit,
                credentials_env=args.credentials_env,
                token_env=args.token_env,
            )
        except Exception as error:
            diagnostics = record_gmail_sync_failure(
                paths,
                error=error,
                account_id=args.account,
                command="daily run --sync-gmail",
                query=query,
                since=since,
                limit=args.limit,
                credentials_env=args.credentials_env,
                token_env=args.token_env,
                actor=args.actor,
            )
            print_json(
                {
                    "error": "gmail_sync_failed",
                    "diagnostics": diagnostics,
                    "daily_summary": build_daily_landing_summary(
                        paths,
                        task_limit=args.task_limit,
                        calendar_limit=args.calendar_limit,
                        actor=args.actor,
                        record_audit=False,
                        account_id=args.account,
                        google_credentials_env=args.credentials_env,
                        google_token_env=args.token_env,
                    ),
                }
            )
            return 1
        sync_summary = {**sync_summary, "oauth": _redacted_daily_oauth_summary(sync_summary.get("oauth", {}))}
    elif args.sync_imap:
        args.imap_account = None
        accounts = _imap_accounts_or_report(paths, args)
        if accounts is None:
            return 1
        imap_summary = run_imap_sync_accounts(
            paths,
            accounts,
            query=args.query or "",
            since=args.since,
            limit=args.limit,
            actor=args.actor,
            command="daily run --sync-imap",
        )
        imap_failed = bool(imap_summary["accounts_failed"])
        sync_summary = _redacted_daily_imap_summary(imap_summary)
    if args.reprocess_stored:
        reprocess_summary = reprocess_stored_messages(
            paths,
            limit=args.reprocess_limit,
            rebuild_calendar_drafts=not args.no_calendar_drafts,
        )
        if sync_summary:
            sync_summary = {**sync_summary, "reprocess": reprocess_summary}
        else:
            sync_summary = reprocess_summary
    embed_summary = _daily_embed_step(paths, force=getattr(args, "embed", False))
    if embed_summary is not None:
        sync_summary = {**(sync_summary or {}), "embed": embed_summary}
    print_json(
        build_daily_landing_summary(
            paths,
            sync_summary=sync_summary,
            task_limit=args.task_limit,
            calendar_limit=args.calendar_limit,
            actor=args.actor,
            account_id=args.account,
            google_credentials_env=args.credentials_env,
            google_token_env=args.token_env,
        )
    )
    return 1 if imap_failed else 0


def _daily_embed_step(paths: Paths, *, force: bool) -> dict[str, object] | None:
    """Incrementally embed newly synced mail into the RAG store when --embed is
    passed or [model] auto_embed is on. Already-embedded mail is skipped, so
    this is cheap on a daily run."""
    provider = load_model_provider(paths)
    if not (force or provider.auto_embed):
        return None
    embedder = embedder_for(provider)
    count = index_emails(paths, embedder=embedder, skip_indexed=True)
    return {"emails_embedded": count, "embedder": embedder.name}


def _redacted_daily_oauth_summary(summary: dict[str, object]) -> dict[str, object]:
    safe = dict(summary)
    if safe.get("account_id"):
        safe["account_id"] = "[REDACTED_CONNECTOR_METADATA]"
    return safe


def _redacted_daily_imap_summary(summary: dict[str, object]) -> dict[str, object]:
    """The daily summary masks mailbox addresses (y***@qq.com) and drops
    cursors, matching the Gmail path's connector-metadata redaction."""
    safe = dict(summary)
    for key in ("accounts", "failures"):
        rows = []
        for row in summary.get(key) or []:
            row = dict(row)
            address = str(row.get("account") or "")
            masked = _mask_address(address)
            row["account"] = masked
            if row.get("cursor"):
                row["cursor"] = "[REDACTED_CONNECTOR_METADATA]"
            if address and row.get("message"):
                row["message"] = str(row["message"]).replace(address, masked)
            rows.append(row)
        safe[key] = rows
    return safe


def _mask_address(address: str) -> str:
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "[REDACTED_CONNECTOR_METADATA]"
