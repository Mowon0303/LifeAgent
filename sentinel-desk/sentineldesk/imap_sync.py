"""Explicit readonly IMAP sync for the mailboxes listed in config.toml:

    [[imap.accounts]]
    address = "you@qq.com"
    # provider = "qq"                              # inferred from the domain
    # password_env = "SENTINEL_IMAP_PASSWORD_QQ"   # the default for qq
    # folder = "INBOX"

    [[imap.accounts]]
    address = "you@gmail.com"                      # SENTINEL_IMAP_PASSWORD_GMAIL

Passwords never live in the config: each account names an environment variable
holding its app password / authorization code.
"""

from __future__ import annotations

import tomllib
from typing import Any, Callable

from . import db
from .config import Paths
from .email.connectors import EmailSyncRequest
from .email.imap import ImapAccount, ImapEmailConnector, ImapSyncError, resolve_imap_account
from .email.ingest import sync_connector
from .extract import utc_now
from .shell_hints import env_literal_hint


IMAP_FAILURE_ACTION = "email.connector.sync.failed"
IMAP_CONFIG_EXAMPLE = '[[imap.accounts]]\naddress = "you@qq.com"\n\n[[imap.accounts]]\naddress = "you@gmail.com"'
_ACCOUNT_KEYS = {"address", "provider", "host", "port", "password_env", "username", "folder"}


def configured_imap_accounts(paths: Paths) -> list[ImapAccount]:
    """Accounts from ``[[imap.accounts]]``. A malformed entry fails loudly
    instead of being skipped, so a typo cannot silently drop a mailbox."""
    if not paths.config.exists():
        return []
    try:
        config = tomllib.loads(paths.config.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ImapSyncError("invalid_config", f"{paths.config.name} is not valid TOML: {error}") from error
    section = config.get("imap") or {}
    entries = section.get("accounts") if isinstance(section, dict) else None
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ImapSyncError("invalid_config", "imap.accounts must be written as [[imap.accounts]] tables.")
    accounts: list[ImapAccount] = []
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict) or not str(entry.get("address") or "").strip():
            raise ImapSyncError("invalid_config", f"[[imap.accounts]] entry {index} needs an address.")
        unknown = sorted(set(entry) - _ACCOUNT_KEYS)
        if unknown:
            raise ImapSyncError("invalid_config", f"[[imap.accounts]] entry {index} has unknown keys: {', '.join(unknown)}.")
        accounts.append(
            resolve_imap_account(
                str(entry["address"]),
                provider=str(entry.get("provider") or ""),
                host=str(entry.get("host") or ""),
                port=int(entry.get("port") or 0),
                password_env=str(entry.get("password_env") or ""),
                username=str(entry.get("username") or ""),
                folder=str(entry.get("folder") or ""),
            )
        )
    _reject_shared_password_env(accounts)
    return accounts


def check_imap_account(account: ImapAccount, *, client_factory: Callable[[ImapAccount], Any] | None = None) -> dict[str, Any]:
    return {"account": account.address, **ImapEmailConnector(account, client_factory=client_factory).check()}


def run_imap_readonly_sync(
    paths: Paths,
    account: ImapAccount,
    *,
    query: str = "",
    since: str | None = None,
    limit: int = 50,
    client_factory: Callable[[ImapAccount], Any] | None = None,
) -> dict[str, Any]:
    """Sync one mailbox folder: new mail since the stored cursor (or the
    lookback window on first run) is ingested into the local evidence store."""
    db.init_db(paths)
    state = db.get_connector_state(paths, connector=ImapEmailConnector.name, account_id=account.state_key)
    resolved_since = since if since is not None else str((state or {}).get("cursor") or "")
    connector = ImapEmailConnector(account, client_factory=client_factory)
    summary = sync_connector(
        paths,
        connector,
        EmailSyncRequest(query=query, since=resolved_since, limit=limit),
        account_id=account.state_key,
    )
    result = connector.last_result
    return {
        "mode": "imap_readonly",
        "external_network": True,
        "external_writes_performed": False,
        "account": account.address,
        "provider": account.provider.key,
        "folder": account.folder,
        "query": query,
        "since": resolved_since,
        "messages_seen": summary["messages_seen"],
        "messages_persisted": summary["messages_persisted"],
        "facts_extracted": summary["facts_extracted"],
        "deadline_events_drafted": summary["deadline_events_drafted"],
        "cursor": summary["cursor"],
        "pending": (result.metadata or {}).get("pending", 0) if result else 0,
        "warnings": list(result.warnings) if result else [],
    }


def run_imap_sync_accounts(
    paths: Paths,
    accounts: list[ImapAccount],
    *,
    query: str = "",
    since: str | None = None,
    limit: int = 50,
    actor: str = "user",
    command: str = "email sync-imap",
    client_factory: Callable[[ImapAccount], Any] | None = None,
) -> dict[str, Any]:
    """Sync every account; one failing mailbox does not stop the others, but
    it is reported (and audited) rather than dropped."""
    synced: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for account in accounts:
        try:
            synced.append(run_imap_readonly_sync(paths, account, query=query, since=since, limit=limit, client_factory=client_factory))
        except Exception as error:
            failures.append(record_imap_sync_failure(paths, account, error, actor=actor, command=command))
    return {
        "mode": "imap_readonly",
        "external_network": bool(accounts),
        "external_writes_performed": False,
        "accounts_synced": len(synced),
        "accounts_failed": len(failures),
        "messages_seen": sum(item["messages_seen"] for item in synced),
        "facts_extracted": sum(item["facts_extracted"] for item in synced),
        "deadline_events_drafted": sum(item["deadline_events_drafted"] for item in synced),
        "accounts": synced,
        "failures": failures,
    }


def imap_failure_payload(account: ImapAccount, error: Exception) -> dict[str, Any]:
    kind = error.kind if isinstance(error, ImapSyncError) else type(error).__name__
    payload: dict[str, Any] = {
        "account": account.address,
        "provider": account.provider.key,
        "folder": account.folder,
        "error": kind,
        "message": str(error),
        "hint": getattr(error, "hint", ""),
    }
    if kind == "missing_password":
        payload["set_env"] = env_literal_hint(account.password.name, "<app-password-or-authorization-code>")
    return payload


def record_imap_sync_failure(paths: Paths, account: ImapAccount, error: Exception, *, actor: str, command: str) -> dict[str, Any]:
    failure = imap_failure_payload(account, error)
    kind = failure["error"]
    db.init_db(paths)
    db.insert_audit_event(
        paths,
        action=IMAP_FAILURE_ACTION,
        actor=actor,
        subject=f"imap:{account.provider.key}",
        capability="email_read",
        side_effect="external_read_failed_local_audit",
        allowed=False,
        confirmation_id="",
        metadata={"connector": ImapEmailConnector.name, "provider": account.provider.key, "command": command, "error": kind},
        created_at=utc_now(),
    )
    return failure


def _reject_shared_password_env(accounts: list[ImapAccount]) -> None:
    owners: dict[str, str] = {}
    for account in accounts:
        env = account.password.name
        if owners.setdefault(env, account.address) != account.address:
            raise ImapSyncError(
                "invalid_config",
                f"{owners[env]} and {account.address} would both read {env}; give one of them its own password_env.",
            )
