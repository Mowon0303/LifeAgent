"""Readonly IMAP connector: one code path for Gmail, QQ Mail, NetEase
(163/126/yeah), iCloud, Yahoo, and any other mailbox that accepts an app
password or authorization code over IMAP.

Readonly is enforced by the protocol, not by convention: the folder is opened
with EXAMINE (``select(readonly=True)``) and bodies are fetched with
``BODY.PEEK``, so a sync never marks mail as read or changes any flag.

Outlook.com / Hotmail is deliberately not here: Microsoft no longer accepts
passwords or app passwords over IMAP, only OAuth, so a password-based preset
would just fail at login.
"""

from __future__ import annotations

import email
import hashlib
import imaplib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parsedate_to_datetime
from typing import Any, Callable

from sentineldesk import clock
from sentineldesk.extract import VisibleTextParser
from sentineldesk.secrets import SecretRef, SecretUnavailable, env_secret, resolve_secret

from .attachments import decode_mime_text, parse_attachment_bytes
from .connectors import EmailSyncRequest, EmailSyncResult
from .models import EmailMessage


DEFAULT_LOOKBACK_DAYS = 30
# Bytes fetched per message. Larger messages are fetched as a prefix: headers
# and text parts come first in practice, so only trailing attachments are lost.
DEFAULT_MAX_MESSAGE_BYTES = 5_000_000
FETCH_BATCH_SIZE = 20
IMAP_READONLY_SCOPE = "imap:readonly"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class ImapSyncError(RuntimeError):
    """A classified IMAP failure. ``kind`` is stable for diagnostics; the
    message never contains the password."""

    def __init__(self, kind: str, message: str, *, hint: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.hint = hint


@dataclass(frozen=True)
class ImapProvider:
    key: str
    host: str
    port: int = 993
    # NetEase answers SELECT with "Unsafe Login" until the client identifies
    # itself with the RFC 2971 ID command.
    send_id: bool = False
    # Gmail's X-GM-RAW search runs Gmail query syntax on the server.
    gmail_search: bool = False
    credential_hint: str = ""


IMAP_PROVIDERS: dict[str, ImapProvider] = {
    provider.key: provider
    for provider in (
        ImapProvider(
            "gmail",
            "imap.gmail.com",
            gmail_search=True,
            credential_hint="Use a Google app password (myaccount.google.com/apppasswords, requires 2-Step Verification), not the account password.",
        ),
        ImapProvider("qq", "imap.qq.com", credential_hint="Enable IMAP in QQ Mail web settings and use the generated authorization code (授权码), not the QQ password."),
        ImapProvider("exmail", "imap.exmail.qq.com", credential_hint="Use the Tencent Exmail client-specific password if one is required."),
        ImapProvider("163", "imap.163.com", send_id=True, credential_hint="Enable IMAP in 163 Mail web settings and use the client authorization password (授权码)."),
        ImapProvider("126", "imap.126.com", send_id=True, credential_hint="Enable IMAP in 126 Mail web settings and use the client authorization password (授权码)."),
        ImapProvider("yeah", "imap.yeah.net", send_id=True, credential_hint="Enable IMAP in yeah.net web settings and use the client authorization password (授权码)."),
        ImapProvider("icloud", "imap.mail.me.com", credential_hint="Use an Apple app-specific password (account.apple.com, requires two-factor authentication)."),
        ImapProvider("yahoo", "imap.mail.yahoo.com", credential_hint="Use a Yahoo app password (Account security > Generate app password)."),
    )
}

DOMAIN_PROVIDERS = {
    "gmail.com": "gmail",
    "googlemail.com": "gmail",
    "qq.com": "qq",
    "vip.qq.com": "qq",
    "foxmail.com": "qq",
    "163.com": "163",
    "126.com": "126",
    "yeah.net": "yeah",
    "icloud.com": "icloud",
    "me.com": "icloud",
    "mac.com": "icloud",
    "yahoo.com": "yahoo",
}

OAUTH_ONLY_DOMAINS = {"outlook.com", "hotmail.com", "live.com", "msn.com", "passport.com"}


@dataclass(frozen=True)
class ImapAccount:
    address: str
    provider: ImapProvider
    password: SecretRef
    username: str = ""
    folder: str = "INBOX"

    @property
    def login_name(self) -> str:
        return self.username or self.address

    @property
    def state_key(self) -> str:
        """``connector_states.account_id``: one cursor per mailbox folder."""
        return self.address if self.folder.upper() == "INBOX" else f"{self.address}/{self.folder}"


def default_password_env(provider_key: str) -> str:
    return f"SENTINEL_IMAP_PASSWORD_{re.sub(r'[^A-Za-z0-9]', '_', provider_key).upper()}"


def resolve_imap_account(
    address: str,
    *,
    provider: str = "",
    host: str = "",
    port: int = 0,
    password_env: str = "",
    username: str = "",
    folder: str = "",
) -> ImapAccount:
    """Build an account from an address plus optional overrides. The provider
    is inferred from the address domain unless named or a host is given."""
    address = address.strip().lower()
    if "@" not in address:
        raise ImapSyncError("invalid_account", f"Not an email address: {address!r}")
    domain = address.rsplit("@", 1)[1]
    if provider:
        key = provider.strip().lower()
        if key not in IMAP_PROVIDERS:
            raise ImapSyncError("unknown_provider", f"Unknown IMAP provider {key!r}; known: {', '.join(sorted(IMAP_PROVIDERS))}. Use --host for anything else.")
        base = IMAP_PROVIDERS[key]
    elif host:
        base = ImapProvider("custom", host)
    elif domain in OAUTH_ONLY_DOMAINS:
        raise ImapSyncError(
            "oauth_required",
            f"{domain} does not accept passwords or app passwords over IMAP; Microsoft requires OAuth, which this connector does not implement.",
            hint="Forward this mailbox to one that IMAP can read, or add a Microsoft Graph connector.",
        )
    elif domain in DOMAIN_PROVIDERS:
        base = IMAP_PROVIDERS[DOMAIN_PROVIDERS[domain]]
    else:
        raise ImapSyncError(
            "unknown_provider",
            f"Cannot infer the IMAP server for {domain}; known providers: {', '.join(sorted(IMAP_PROVIDERS))}.",
            hint="Pass a provider name, or the server host (and port if not 993).",
        )
    resolved = ImapProvider(
        key=base.key,
        host=host or base.host,
        port=port or base.port,
        send_id=base.send_id,
        gmail_search=base.gmail_search,
        credential_hint=base.credential_hint,
    )
    folder = folder or "INBOX"
    if not folder.isascii():
        raise ImapSyncError("invalid_folder", "Non-ASCII folder names need modified UTF-7 and are not supported yet; use INBOX or an ASCII folder name.")
    return ImapAccount(
        address=address,
        provider=resolved,
        password=env_secret(password_env or default_password_env(resolved.key)),
        username=username,
        folder=folder,
    )


class ImapEmailConnector:
    name = "imap"
    source_type = "imap"
    trust_label = "email_provider_imap"

    def __init__(
        self,
        account: ImapAccount,
        *,
        client_factory: Callable[[ImapAccount], Any] | None = None,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        lookback_days: int = DEFAULT_LOOKBACK_DAYS,
        today: date | None = None,
    ) -> None:
        self.account = account
        self.client_factory = client_factory or _ssl_client
        self.max_message_bytes = max_message_bytes
        self.lookback_days = lookback_days
        self.today = today
        # The full result of the latest search, including warnings and
        # metadata that sync_connector does not pass through.
        self.last_result: EmailSyncResult | None = None

    def check(self) -> dict[str, Any]:
        """Log in and open the folder readonly without fetching anything."""
        conn = self._open()
        try:
            mailbox = self._guarded(_examine, conn, self.account.folder)
        finally:
            _logout(conn)
        return {
            "provider": self.account.provider.key,
            "host": self.account.provider.host,
            "folder": self.account.folder,
            "login": "ok",
            "messages_in_folder": mailbox["exists"],
            "uidvalidity": mailbox["uidvalidity"],
            "external_network": True,
            "external_writes_performed": False,
        }

    def search(self, request: EmailSyncRequest) -> EmailSyncResult:
        conn = self._open()
        try:
            result = self._guarded(self._search, conn, request)
        finally:
            _logout(conn)
        self.last_result = result
        return result

    def _guarded(self, func: Callable[..., Any], *args: Any) -> Any:
        """imaplib raises (rather than returns) on BAD responses and dropped
        connections; turn those into classified errors."""
        host = self.account.provider.host
        try:
            return func(*args)
        except imaplib.IMAP4.abort as error:
            raise ImapSyncError("connection_lost", f"{host} dropped the connection: {_server_text(error)}") from error
        except imaplib.IMAP4.error as error:
            raise ImapSyncError("protocol_error", f"{host} returned an IMAP error: {_server_text(error)}") from error
        except OSError as error:
            raise ImapSyncError("connection_lost", f"Connection to {host} failed: {error}") from error

    def _open(self) -> Any:
        provider = self.account.provider
        try:
            password = resolve_secret(self.account.password)
        except SecretUnavailable as error:
            raise ImapSyncError(
                "missing_password",
                f"Environment variable {self.account.password.name} is not set; it must hold the app password / authorization code for {self.account.address}.",
                hint=provider.credential_hint,
            ) from error
        try:
            conn = self.client_factory(self.account)
        except (OSError, imaplib.IMAP4.error) as error:
            raise ImapSyncError("connect_failed", f"Could not reach {provider.host}:{provider.port}: {error}") from error
        try:
            conn.login(self.account.login_name, password)
        except (imaplib.IMAP4.abort, OSError) as error:
            _logout(conn)
            raise ImapSyncError("connection_lost", f"Connection to {provider.host} failed during login: {_server_text(error)}") from error
        except imaplib.IMAP4.error as error:
            _logout(conn)
            raise ImapSyncError(
                "login_rejected",
                f"{provider.host} rejected the login: {_server_text(error)}",
                hint=provider.credential_hint or "Check that IMAP is enabled and that the password is an app password / authorization code.",
            ) from error
        if provider.send_id:
            try:
                conn.xatom("ID", '("name" "LifeAgent" "version" "0.1.0" "vendor" "LifeAgent")')
            except imaplib.IMAP4.error:
                pass  # Best effort: SELECT reports "Unsafe Login" if it mattered.
        return conn

    def _search(self, conn: Any, request: EmailSyncRequest) -> EmailSyncResult:
        account = self.account
        mailbox = _examine(conn, account.folder)
        uidvalidity = mailbox["uidvalidity"]
        warnings: list[str] = []
        cursor = _parse_cursor(request.since)
        if cursor and cursor[0] != uidvalidity:
            warnings.append("uidvalidity_changed_resyncing_window")
            cursor = None
        if cursor:
            last_uid = cursor[1]
            criteria = ["UID", f"{last_uid + 1}:*"]
            mode = "incremental"
        else:
            last_uid = 0
            criteria = ["SINCE", _imap_date(self._window_start(request.since))]
            mode = "window"

        server_query = bool(request.query and account.provider.gmail_search)
        uids = [uid for uid in _uid_search(conn, criteria, gmail_raw=request.query if server_query else "") if uid > last_uid]
        uids.sort()
        if mode == "incremental":
            # Oldest first, so a backlog larger than the limit is never skipped:
            # the cursor only advances past what was actually fetched.
            selected = uids[: request.limit]
            pending = len(uids) - len(selected)
            if pending:
                warnings.append(f"more_messages_pending:{pending}")
        else:
            # First sync: the newest messages in the window. Older ones are
            # intentionally left behind; widen the window with --since.
            selected = uids[-request.limit :] if request.limit > 0 else []
            pending = 0
            skipped = len(uids) - len(selected)
            if skipped:
                warnings.append(f"older_messages_in_window_not_fetched:{skipped}")

        messages: list[EmailMessage] = []
        truncated = 0
        for batch_start in range(0, len(selected), FETCH_BATCH_SIZE):
            batch = selected[batch_start : batch_start + FETCH_BATCH_SIZE]
            for record in self._fetch(conn, batch):
                message, message_warnings = message_from_mime(
                    record["raw"],
                    fallback_key=f"{account.provider.host}|{account.login_name}|{account.folder}|{uidvalidity}|{record['uid']}",
                    internal_date=record["internal_date"],
                )
                if record["size"] > len(record["raw"]):
                    truncated += 1
                    message_warnings.append("message_truncated")
                warnings.extend(f"uid {record['uid']}: {item}" for item in message_warnings)
                messages.append(message)

        if request.query and not server_query:
            messages = [message for message in messages if _matches_query(message, request.query)]

        if mode == "incremental":
            high_uid = max(selected) if selected else last_uid
        else:
            high_uid = max(uids) if uids else max(mailbox["uidnext"] - 1, 0)
        new_cursor = f"{uidvalidity}:{high_uid}" if uidvalidity and high_uid else ""
        return EmailSyncResult(
            connector=self.name,
            source_type=self.source_type,
            trust_label=self.trust_label,
            messages=tuple(messages),
            warnings=tuple(warnings),
            cursor=new_cursor,
            account_id=account.state_key,
            scopes=(IMAP_READONLY_SCOPE,),
            metadata={
                "provider": account.provider.key,
                "host": account.provider.host,
                "folder": account.folder,
                "mode": mode,
                "uidvalidity": uidvalidity,
                "matched_uids": len(uids),
                "fetched": len(selected),
                "pending": pending,
                "truncated_messages": truncated,
                "query_applied": "server" if server_query else ("local" if request.query else "none"),
            },
        )

    def _window_start(self, since: str) -> date:
        parsed = _parse_iso_date(since)
        if parsed:
            return parsed
        return (self.today or clock.today()) - timedelta(days=self.lookback_days)

    def _fetch(self, conn: Any, uids: list[int]) -> list[dict[str, Any]]:
        uid_set = ",".join(str(uid) for uid in uids)
        items = f"(UID RFC822.SIZE INTERNALDATE BODY.PEEK[]<0.{self.max_message_bytes}>)"
        try:
            typ, data = conn.uid("FETCH", uid_set, items)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            typ, data = "BAD", []
        if typ != "OK":
            # A server that rejects partial fetches still gets a whole-message fetch.
            typ, data = conn.uid("FETCH", uid_set, "(UID RFC822.SIZE INTERNALDATE BODY.PEEK[])")
        if typ != "OK":
            raise ImapSyncError("fetch_failed", f"FETCH failed: {_server_text(data)}")
        return _parse_fetch_response(data)


def message_from_mime(raw: bytes, *, fallback_key: str, internal_date: str = "") -> tuple[EmailMessage, list[str]]:
    """Convert one RFC 822 message into an ``EmailMessage``.

    ``message_id`` is a hash of the Message-ID header, so the same mail seen in
    two mailboxes (or synced twice) is one stored row; ``fallback_key`` is used
    only when the header is missing.
    """
    warnings: list[str] = []
    msg = email.message_from_bytes(raw)
    header_id = _decode_header(msg.get("Message-ID")).strip().strip("<>").strip()
    identity = header_id.lower() if header_id else f"uid:{fallback_key}"
    message_id = "imap-" + _digest(identity)
    thread_root = _thread_root(msg) or identity
    thread_id = "imap-thread-" + _digest(thread_root)

    plain: list[str] = []
    html_parts: list[str] = []
    attachment_names: list[str] = []
    attachment_texts: list[str] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        content_type = part.get_content_type()
        filename = _decode_header(part.get_filename()) if part.get_filename() else ""
        disposition = (part.get("Content-Disposition") or "").split(";", 1)[0].strip().lower()
        data = _payload_bytes(part)
        if filename or disposition == "attachment":
            name = filename or f"attachment.{content_type.rsplit('/', 1)[-1]}"
            attachment_names.append(name)
            parsed = parse_attachment_bytes(name, data, content_type=content_type, charset=part.get_content_charset())
            if parsed.text:
                attachment_texts.append(parsed.text)
            warnings.extend(f"{name}: {item}" for item in parsed.warnings if item != "unsupported_attachment_type")
            continue
        if content_type == "text/plain":
            plain.append(decode_mime_text(data, part.get_content_charset()))
        elif content_type == "text/html":
            html_parts.append(decode_mime_text(data, part.get_content_charset()))

    # Alternatives carry the same content; storing both would double every
    # value. Prefer plain text, as the Gmail connector does.
    body_text = "\n".join(plain).strip() if any(item.strip() for item in plain) else html_to_text("\n".join(html_parts))
    return (
        EmailMessage(
            message_id=message_id,
            thread_id=thread_id,
            sender=_decode_header(msg.get("From")),
            subject=_decode_header(msg.get("Subject")),
            received_at=_received_at(msg.get("Date"), internal_date),
            body_text=body_text,
            attachment_texts=tuple(attachment_texts),
            attachment_names=tuple(attachment_names),
            source_type=ImapEmailConnector.source_type,
            trust_label=ImapEmailConnector.trust_label,
            list_unsubscribe=_decode_header(msg.get("List-Unsubscribe")),
        ),
        warnings,
    )


def html_to_text(value: str) -> str:
    """Visible text of an HTML body, keeping line breaks at block elements
    (the extractor's quoted-reply detection works line by line)."""
    if not value.strip():
        return ""
    parser = VisibleTextParser()
    parser.feed(value)
    parser.close()
    lines = (re.sub(r"[ \t ]+", " ", line).strip() for line in " ".join(parser.parts).split("\n"))
    return "\n".join(line for line in lines if line)


def _ssl_client(account: ImapAccount) -> Any:
    return imaplib.IMAP4_SSL(account.provider.host, account.provider.port, timeout=30)


def _examine(conn: Any, folder: str) -> dict[str, int]:
    typ, data = conn.select(_quote_mailbox(folder), readonly=True)
    if typ != "OK":
        text = _server_text(data)
        hint = (
            "NetEase still flagged the session as an unsafe login after the IMAP ID command; check that IMAP is enabled and the authorization code is current."
            if "unsafe login" in text.lower()
            else ""
        )
        raise ImapSyncError("folder_unavailable", f"Could not open {folder} readonly: {text}", hint=hint)
    return {
        "exists": _int_response(data),
        "uidvalidity": _int_response(conn.response("UIDVALIDITY")[1]),
        "uidnext": _int_response(conn.response("UIDNEXT")[1]),
    }


def _uid_search(conn: Any, criteria: list[str], *, gmail_raw: str = "") -> list[int]:
    if gmail_raw:
        # The query goes as a UTF-8 literal so non-ASCII terms survive.
        conn.literal = gmail_raw.encode("utf-8")
        typ, data = conn.uid("SEARCH", "CHARSET", "UTF-8", *criteria, "X-GM-RAW")
    else:
        typ, data = conn.uid("SEARCH", *criteria)
    if typ != "OK":
        raise ImapSyncError("search_failed", f"SEARCH failed: {_server_text(data)}")
    uids: list[int] = []
    for chunk in data or []:
        if isinstance(chunk, bytes):
            uids.extend(int(token) for token in chunk.split() if token.isdigit())
    return uids


def _parse_fetch_response(data: list[Any]) -> list[dict[str, Any]]:
    """Group imaplib's FETCH output into one record per message. Attributes may
    appear before the literal (inside the tuple) or after it (in the trailing
    bytes), depending on the server."""
    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for item in data or []:
        if isinstance(item, tuple):
            current = {"meta": item[0].decode("latin-1"), "raw": item[1] or b""}
            records.append(current)
        elif isinstance(item, bytes) and current is not None:
            current["meta"] += " " + item.decode("latin-1")
    parsed: list[dict[str, Any]] = []
    for record in records:
        meta = record["meta"]
        uid_match = re.search(r"\bUID (\d+)", meta)
        if not uid_match:
            continue
        size_match = re.search(r"\bRFC822\.SIZE (\d+)", meta)
        date_match = re.search(r'\bINTERNALDATE "([^"]+)"', meta)
        parsed.append(
            {
                "uid": int(uid_match.group(1)),
                "raw": record["raw"],
                "size": int(size_match.group(1)) if size_match else len(record["raw"]),
                "internal_date": date_match.group(1) if date_match else "",
            }
        )
    return parsed


def _parse_cursor(value: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"(\d+):(\d+)", (value or "").strip())
    return (int(match.group(1)), int(match.group(2))) if match else None


def _parse_iso_date(value: str) -> date | None:
    try:
        return date.fromisoformat((value or "").strip()[:10])
    except ValueError:
        return None


def _imap_date(value: date) -> str:
    # Built by hand: strftime("%b") follows the process locale.
    return f"{value.day:02d}-{_MONTHS[value.month - 1]}-{value.year}"


def _received_at(date_header: Any, internal_date: str) -> str:
    """ISO 8601 with the sender's offset. Stored mail is ordered by this string,
    so RFC 2822 text ("Tue, 6 Oct ...") would sort by weekday name."""
    text = _decode_header(date_header)
    if text:
        try:
            return parsedate_to_datetime(text).isoformat()
        except (TypeError, ValueError, IndexError):
            pass
    match = re.fullmatch(r"\s*(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})\s*", internal_date or "")
    if match and match.group(2).title() in _MONTHS:
        offset = timedelta(hours=int(match.group(8)), minutes=int(match.group(9)))
        tz = timezone(offset if match.group(7) == "+" else -offset)
        moment = datetime(
            int(match.group(3)),
            _MONTHS.index(match.group(2).title()) + 1,
            int(match.group(1)),
            int(match.group(4)),
            int(match.group(5)),
            int(match.group(6)),
            tzinfo=tz,
        )
        return moment.isoformat()
    return ""


def _thread_root(msg: Message) -> str:
    references = _decode_header(msg.get("References"))
    ids = re.findall(r"<([^<>]+)>", references)
    if ids:
        return ids[0].strip().lower()
    reply_to = re.findall(r"<([^<>]+)>", _decode_header(msg.get("In-Reply-To")))
    return reply_to[0].strip().lower() if reply_to else ""


def _decode_header(value: Any) -> str:
    """Decode RFC 2047 words, widening gb2312/gbk to gb18030, and repair raw
    8-bit (unencoded) Chinese headers."""
    if value is None:
        return ""
    try:
        # Pass Header objects through as-is: the parser wraps raw 8-bit header
        # bytes in an "unknown-8bit" Header whose str() is replacement marks,
        # while decode_header hands back the original bytes.
        chunks = decode_header(value)
    except Exception:
        return _repair_surrogates(str(value)).strip()
    widened = []
    for chunk, charset in chunks:
        if isinstance(chunk, bytes) and charset and charset.lower() in {"gb2312", "gbk", "x-gbk", "cp936"}:
            charset = "gb18030"
        widened.append((chunk, charset))
    if not any(charset == "unknown-8bit" for _, charset in widened):
        try:
            return _repair_surrogates(str(make_header(widened))).strip()
        except Exception:
            pass
    parts = [decode_mime_text(chunk, charset) if isinstance(chunk, bytes) else chunk for chunk, charset in widened]
    return _repair_surrogates("".join(parts)).strip()


def _repair_surrogates(text: str) -> str:
    if not any("\udc80" <= char <= "\udcff" for char in text):
        return text
    return decode_mime_text(text.encode("utf-8", "surrogateescape"))


def _payload_bytes(part: Message) -> bytes:
    try:
        data = part.get_payload(decode=True)
    except Exception:
        data = None
    if isinstance(data, bytes):
        return data
    payload = part.get_payload()
    return payload.encode("utf-8", "surrogateescape") if isinstance(payload, str) else b""


def _matches_query(message: EmailMessage, query: str) -> bool:
    """Local filter for servers without Gmail search: matches when any term
    appears (OR semantics, like the default daily Gmail query). Unlike the ASCII
    tokenizer in ``find_messages``, Chinese terms count."""
    terms = [term.lower() for term in query.split() if term.upper() not in {"OR", "AND"}]
    haystack = message.searchable_text.lower()
    return not terms or any(term in haystack for term in terms)


def _quote_mailbox(folder: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9._/\-\[\]]+", folder):
        return folder
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _int_response(data: Any) -> int:
    for item in data or []:
        if isinstance(item, bytes) and item.strip().isdigit():
            return int(item.strip())
    return 0


def _server_text(data: Any) -> str:
    if isinstance(data, BaseException):
        data = data.args[0] if data.args else str(data)
    if isinstance(data, (list, tuple)):
        data = b" ".join(item for item in data if isinstance(item, bytes))
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def _logout(conn: Any) -> None:
    try:
        conn.logout()
    except Exception:
        pass


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]
