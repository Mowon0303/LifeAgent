"""Readonly IMAP connector, exercised through the real ``imaplib`` against a
scripted local IMAP server, so literal handling, partial fetches, and response
parsing are the library's own rather than a fake client's."""

from __future__ import annotations

import base64
import contextlib
import imaplib
import io
import json
import os
import re
import socketserver
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from sentineldesk import clock, db
from sentineldesk.cli import main
from sentineldesk.config import get_paths
from sentineldesk.email.connectors import EmailSyncRequest
from sentineldesk.email.imap import (
    ImapEmailConnector,
    ImapSyncError,
    html_to_text,
    message_from_mime,
    resolve_imap_account,
)
from sentineldesk.imap_sync import configured_imap_accounts, run_imap_readonly_sync, run_imap_sync_accounts


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _gb2312_word(text: str) -> str:
    # Labelled gb2312 but encoded as GBK, the way real Chinese mail often is.
    return "=?gb2312?B?" + base64.b64encode(text.encode("gbk")).decode("ascii") + "?="


def qq_bill(message_id: str = "<bill-1@qq.com>") -> bytes:
    body = base64.b64encode("您好，本期账单金额 ￥320.50，请于2026年10月15日前缴费。经办人：朱镕基".encode("gbk")).decode("ascii")
    return (
        f"From: {_gb2312_word('腾讯客服')} <service@qq.com>\r\n"
        "To: you@qq.com\r\n"
        f"Subject: {_gb2312_word('缴费提醒 镕')}\r\n"
        "Date: Tue, 06 Oct 2026 10:00:00 +0800\r\n"
        f"Message-ID: {message_id}\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: text/plain; charset="gb2312"\r\n'
        "Content-Transfer-Encoding: base64\r\n"
        "\r\n"
        f"{body}\r\n"
    ).encode("ascii")


def tuition_notice() -> bytes:
    html = (
        "<html><body><p>Hello,</p><p>Your tuition payment of <b>$1,200</b> is due by October 20, 2026.</p>"
        "<style>p{color:red}</style><div>Registrar</div></body></html>"
    )
    attachment = base64.b64encode(b"Submit the enrollment form by October 25, 2026.").decode("ascii")
    return (
        "From: Registrar <registrar@school.example>\r\n"
        "To: you@gmail.com\r\n"
        "Subject: Tuition payment due\r\n"
        "Date: Mon, 05 Oct 2026 09:30:00 -0700\r\n"
        "Message-ID: <tuition-7@school.example>\r\n"
        "List-Unsubscribe: <mailto:unsub@school.example>\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="b1"\r\n'
        "\r\n"
        "--b1\r\n"
        'Content-Type: text/html; charset="utf-8"\r\n'
        "Content-Transfer-Encoding: 8bit\r\n"
        "\r\n"
        f"{html}\r\n"
        "--b1\r\n"
        'Content-Type: text/plain; name="notice.txt"\r\n'
        'Content-Disposition: attachment; filename="notice.txt"\r\n'
        "Content-Transfer-Encoding: base64\r\n"
        "\r\n"
        f"{attachment}\r\n"
        "--b1--\r\n"
    ).encode("utf-8")


def plain_message(subject: str, body: str, message_id: str | None) -> bytes:
    header_id = f"Message-ID: {message_id}\r\n" if message_id else ""
    return (
        "From: someone@example.com\r\n"
        f"Subject: {subject}\r\n"
        "Date: Wed, 07 Oct 2026 08:00:00 +0000\r\n"
        f"{header_id}"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "Content-Transfer-Encoding: 8bit\r\n"
        "\r\n"
        f"{body}\r\n"
    ).encode("utf-8")


class ScriptedImapServer:
    """Just enough IMAP4rev1 for the connector, recording every command."""

    def __init__(self, *, password: str = "app-pass", uidvalidity: int = 777, require_id: bool = False,
                 reject_partial: bool = False, attrs_after_literal: bool = False) -> None:
        self.password = password
        self.uidvalidity = uidvalidity
        self.require_id = require_id
        self.reject_partial = reject_partial
        self.attrs_after_literal = attrs_after_literal
        self.messages: list[dict[str, object]] = []
        self.commands: list[tuple[str, str]] = []
        self.literals: list[bytes] = []
        self._next_uid = 101
        owner = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                owner._serve(self.rfile, self.wfile)

        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.port = self._server.server_address[1]

    def add(self, raw: bytes, *, days_ago: int = 1) -> int:
        uid = self._next_uid
        self._next_uid += 1
        day = clock.today() - timedelta(days=days_ago)
        self.messages.append({"uid": uid, "raw": raw, "day": day, "internal": f'{day.day:02d}-{MONTHS[day.month - 1]}-{day.year} 10:00:00 +0800'})
        return uid

    def client(self, account: object = None) -> imaplib.IMAP4:
        return imaplib.IMAP4("127.0.0.1", self.port, timeout=5)

    def verbs(self) -> list[str]:
        return [verb for verb, _ in self.commands]

    def fetched_uids(self) -> list[int]:
        uids: list[int] = []
        for verb, args in self.commands:
            if verb == "UID FETCH":
                uids.extend(int(item) for item in args.split(" ", 1)[0].split(","))
        return uids

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _serve(self, rfile: io.BufferedReader, wfile: io.BufferedWriter) -> None:
        def send(text: str | bytes) -> None:
            wfile.write(text.encode("utf-8") if isinstance(text, str) else text)
            wfile.flush()

        send("* OK scripted IMAP ready\r\n")
        id_seen = False
        while True:
            line = rfile.readline()
            if not line:
                return
            line = line.rstrip(b"\r\n")
            literal = None
            match = re.search(rb"\{(\d+)\}$", line)
            if match:
                send("+ go ahead\r\n")
                literal = rfile.read(int(match.group(1)))
                rfile.readline()
                line = line[: match.start()].rstrip()
                self.literals.append(literal)
            tag, _, rest = line.decode("utf-8").partition(" ")
            verb, _, args = rest.partition(" ")
            verb = verb.upper()
            if verb == "UID":
                sub, _, args = args.partition(" ")
                verb = f"UID {sub.upper()}"
            self.commands.append((verb, args))
            if verb == "CAPABILITY":
                send(f"* CAPABILITY IMAP4rev1 ID X-GM-EXT-1\r\n{tag} OK done\r\n")
            elif verb == "LOGIN":
                login = re.fullmatch(r'(\S+) "((?:[^"\\]|\\.)*)"', args)
                password = re.sub(r"\\(.)", r"\1", login.group(2)) if login else ""
                if password == self.password:
                    send(f"{tag} OK LOGIN completed\r\n")
                else:
                    send(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials (Failure)\r\n")
            elif verb == "ID":
                id_seen = True
                send(f'* ID ("name" "scripted")\r\n{tag} OK ID completed\r\n')
            elif verb in {"EXAMINE", "SELECT"}:
                if self.require_id and not id_seen:
                    send(f"{tag} NO SELECT Unsafe Login. Please contact kefu@188.com for help\r\n")
                    continue
                send(
                    f"* {len(self.messages)} EXISTS\r\n* OK [UIDVALIDITY {self.uidvalidity}] ok\r\n"
                    f"* OK [UIDNEXT {self._next_uid}] ok\r\n{tag} OK [READ-ONLY] {verb} completed\r\n"
                )
            elif verb == "UID SEARCH":
                send(f"* SEARCH {' '.join(str(uid) for uid in self._search(args, literal))}\r\n{tag} OK SEARCH completed\r\n")
            elif verb == "UID FETCH":
                self._fetch(tag, args, send)
            elif verb == "LOGOUT":
                send(f"* BYE logging out\r\n{tag} OK LOGOUT completed\r\n")
                return
            else:
                send(f"{tag} BAD unsupported in scripted server\r\n")

    def _search(self, args: str, literal: bytes | None) -> list[int]:
        tokens = args.split()
        selected = list(self.messages)
        index = 0
        while index < len(tokens):
            token = tokens[index].upper()
            if token == "CHARSET":
                index += 2
                continue
            if token == "UID":
                low = int(tokens[index + 1].split(":")[0])
                in_range = [item for item in selected if int(item["uid"]) >= low]
                # RFC 3501: "n:*" always includes the highest UID, even below n.
                selected = in_range or ([max(selected, key=lambda item: int(item["uid"]))] if selected else [])
                index += 2
                continue
            if token == "SINCE":
                day, month, year = tokens[index + 1].split("-")
                since = date(int(year), MONTHS.index(month) + 1, int(day))
                selected = [item for item in selected if item["day"] >= since]
                index += 2
                continue
            if token == "X-GM-RAW":
                needle = (literal or b"").decode("utf-8")
                selected = [item for item in selected if needle in bytes(item["raw"]).decode("utf-8", "ignore")]
            index += 1
        return [int(item["uid"]) for item in selected]

    def _fetch(self, tag: str, args: str, send) -> None:
        uid_set, _, items = args.partition(" ")
        partial = re.search(r"BODY\.PEEK\[\]<0\.(\d+)>", items)
        if partial and self.reject_partial:
            send(f"{tag} BAD partial fetch not supported\r\n")
            return
        wanted = {int(uid) for uid in uid_set.split(",")}
        for seq, item in enumerate(self.messages, start=1):
            if int(item["uid"]) not in wanted:
                continue
            raw = bytes(item["raw"])
            body = raw[: int(partial.group(1))] if partial else raw
            name = "BODY[]<0>" if partial else "BODY[]"
            attrs = f'UID {item["uid"]} RFC822.SIZE {len(raw)} INTERNALDATE "{item["internal"]}"'
            if self.attrs_after_literal:
                send(f"* {seq} FETCH ({name} {{{len(body)}}}\r\n".encode() + body + f" {attrs})\r\n".encode())
            else:
                send(f"* {seq} FETCH ({attrs} {name} {{{len(body)}}}\r\n".encode() + body + b")\r\n")
        send(f"{tag} OK FETCH completed\r\n")


@contextlib.contextmanager
def env(**values: str):
    old = {name: os.environ.get(name) for name in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for name, value in old.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class ImapConnectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ScriptedImapServer()
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = get_paths(Path(self.tmp.name) / "home")

    def tearDown(self) -> None:
        self.server.close()
        self.tmp.cleanup()

    def sync(self, account, **kwargs):
        return run_imap_readonly_sync(self.paths, account, client_factory=self.server.client, **kwargs)

    def test_first_sync_reads_chinese_mail_readonly_and_stores_cursor(self) -> None:
        bill_uid = self.server.add(qq_bill())
        self.server.add(tuition_notice())
        account = resolve_imap_account("you@qq.com")
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            summary = self.sync(account)

        self.assertEqual(summary["messages_persisted"], 2)
        self.assertEqual(summary["cursor"], "777:102")
        # Readonly at the protocol level: EXAMINE, BODY.PEEK, and never STORE.
        self.assertIn("EXAMINE", self.server.verbs())
        self.assertNotIn("SELECT", self.server.verbs())
        self.assertFalse(any(verb in {"UID STORE", "STORE", "EXPUNGE"} for verb in self.server.verbs()))
        fetches = [args for verb, args in self.server.commands if verb == "UID FETCH"]
        self.assertTrue(fetches and all("BODY.PEEK[]" in args for args in fetches))

        stored = {row["subject"]: row for row in db.list_email_messages(self.paths)}
        bill = stored["缴费提醒 镕"]  # gb2312-labelled GBK decodes, including 镕
        self.assertEqual(bill["sender"], "腾讯客服 <service@qq.com>")
        self.assertIn("￥320.50", bill["body_text"])
        self.assertIn("朱镕基", bill["body_text"])
        self.assertEqual(bill["received_at"], "2026-10-06T10:00:00+08:00")
        state = db.get_connector_state(self.paths, connector="imap", account_id="you@qq.com")
        self.assertEqual(state["cursor"], "777:102")
        self.assertEqual(state["scopes"], ["imap:readonly"])
        self.assertTrue(bill_uid)

    def test_english_mail_flows_through_extraction_and_calendar_drafts(self) -> None:
        self.server.add(tuition_notice())
        with env(SENTINEL_IMAP_PASSWORD_GMAIL="app-pass"):
            summary = self.sync(resolve_imap_account("you@gmail.com"))
        self.assertGreater(summary["facts_extracted"], 0)
        self.assertGreater(summary["deadline_events_drafted"], 0)
        row = db.list_email_messages(self.paths)[0]
        self.assertIn("is due by October 20, 2026.", row["body_text"])
        self.assertNotIn("color:red", row["body_text"])
        self.assertEqual(row["attachment_names"], ["notice.txt"])
        self.assertIn("October 25, 2026", row["attachment_texts"][0])
        self.assertEqual(row["list_unsubscribe"], "<mailto:unsub@school.example>")

    def test_incremental_sync_fetches_only_new_mail_oldest_first(self) -> None:
        self.server.add(plain_message("one", "first", "<1@x>"))
        account = resolve_imap_account("you@qq.com")
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            first = self.sync(account)
            self.assertEqual(first["cursor"], "777:101")
            for index in range(3):
                self.server.add(plain_message(f"new {index}", "body", f"<n{index}@x>"))
            self.server.commands.clear()
            second = self.sync(account, limit=2)
            # The backlog is larger than the limit: the two oldest new messages
            # are fetched and the third is reported, not skipped.
            self.assertEqual(self.server.fetched_uids(), [102, 103])
            self.assertEqual(second["cursor"], "777:103")
            self.assertEqual(second["pending"], 1)
            self.assertIn("more_messages_pending:1", second["warnings"])
            self.server.commands.clear()
            third = self.sync(account, limit=2)
            self.assertEqual(self.server.fetched_uids(), [104])
            self.assertEqual(third["cursor"], "777:104")
            self.server.commands.clear()
            fourth = self.sync(account)
        # "UID 105:*" returns the highest UID (104) per RFC 3501; it must not be re-fetched.
        self.assertEqual(self.server.fetched_uids(), [])
        self.assertEqual(fourth["messages_seen"], 0)
        self.assertEqual(fourth["cursor"], "777:104")

    def test_first_sync_takes_newest_messages_in_window_and_reports_the_rest(self) -> None:
        for index in range(4):
            self.server.add(plain_message(f"m{index}", "body", f"<w{index}@x>"))
        self.server.add(plain_message("too old", "body", "<old@x>"), days_ago=90)
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            summary = self.sync(resolve_imap_account("you@qq.com"), limit=3)
        self.assertEqual(self.server.fetched_uids(), [102, 103, 104])
        self.assertIn("older_messages_in_window_not_fetched:1", summary["warnings"])
        self.assertEqual(summary["cursor"], "777:104")
        self.assertNotIn(105, self.server.fetched_uids())  # 90 days old: outside the 30-day window

    def test_uidvalidity_change_resyncs_the_window(self) -> None:
        self.server.add(plain_message("one", "first", "<1@x>"))
        account = resolve_imap_account("you@qq.com")
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            self.sync(account)
            self.server.uidvalidity = 900
            summary = self.sync(account)
        self.assertIn("uidvalidity_changed_resyncing_window", summary["warnings"])
        self.assertEqual(summary["cursor"], "900:101")

    def test_netease_sends_imap_id_before_examine(self) -> None:
        self.server.require_id = True
        self.server.add(plain_message("网易通知", "请查收", "<163@x>"))
        with env(SENTINEL_IMAP_PASSWORD_163="app-pass"):
            summary = self.sync(resolve_imap_account("you@163.com"))
        self.assertEqual(summary["messages_persisted"], 1)
        verbs = self.server.verbs()
        self.assertLess(verbs.index("ID"), verbs.index("EXAMINE"))

    def test_gmail_query_runs_server_side_as_utf8_literal(self) -> None:
        self.server.add(plain_message("学费", "请尽快缴费", "<g1@x>"))
        self.server.add(plain_message("newsletter", "nothing to do", "<g2@x>"))
        with env(SENTINEL_IMAP_PASSWORD_GMAIL="app-pass"):
            summary = self.sync(resolve_imap_account("you@gmail.com"), query="缴费")
        self.assertEqual(self.server.literals, ["缴费".encode("utf-8")])
        search = [args for verb, args in self.server.commands if verb == "UID SEARCH"][0]
        self.assertTrue(search.startswith("CHARSET UTF-8 SINCE ") and search.endswith("X-GM-RAW"))
        self.assertEqual(summary["messages_persisted"], 1)

    def test_non_gmail_query_filters_locally_including_chinese_terms(self) -> None:
        self.server.add(plain_message("学费", "请尽快缴费", "<q1@x>"))
        self.server.add(plain_message("newsletter", "nothing to do", "<q2@x>"))
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            summary = self.sync(resolve_imap_account("you@qq.com"), query="缴费 OR invoice")
        self.assertEqual(self.server.literals, [])
        self.assertEqual(summary["messages_persisted"], 1)
        self.assertEqual(db.list_email_messages(self.paths)[0]["subject"], "学费")

    def test_server_rejecting_partial_fetch_falls_back_to_whole_message(self) -> None:
        self.server.reject_partial = True
        self.server.add(plain_message("one", "body", "<p@x>"))
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            summary = self.sync(resolve_imap_account("you@qq.com"))
        self.assertEqual(summary["messages_persisted"], 1)
        self.assertEqual(len([verb for verb in self.server.verbs() if verb == "UID FETCH"]), 2)

    def test_fetch_attributes_after_the_literal_are_parsed(self) -> None:
        self.server.attrs_after_literal = True
        self.server.add(plain_message("one", "body", "<a@x>"))
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            summary = self.sync(resolve_imap_account("you@qq.com"))
        self.assertEqual(summary["messages_persisted"], 1)
        self.assertEqual(summary["cursor"], "777:101")

    def test_oversized_message_is_fetched_as_a_prefix_and_flagged(self) -> None:
        self.server.add(plain_message("big", "x" * 5000, "<big@x>"))
        account = resolve_imap_account("you@qq.com")
        connector = ImapEmailConnector(account, client_factory=self.server.client, max_message_bytes=600)
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            result = connector.search(EmailSyncRequest(limit=10))
        self.assertEqual(result.messages[0].subject, "big")
        self.assertEqual(result.metadata["truncated_messages"], 1)
        self.assertIn("uid 101: message_truncated", result.warnings)

    def test_wrong_password_is_classified_audited_and_does_not_stop_other_accounts(self) -> None:
        self.server.add(plain_message("one", "body", "<w@x>"))
        accounts = [resolve_imap_account("you@qq.com"), resolve_imap_account("you@gmail.com")]
        with env(SENTINEL_IMAP_PASSWORD_QQ="wrong", SENTINEL_IMAP_PASSWORD_GMAIL="app-pass"):
            summary = run_imap_sync_accounts(self.paths, accounts, client_factory=self.server.client)
        self.assertEqual(summary["accounts_synced"], 1)
        self.assertEqual(summary["accounts_failed"], 1)
        failure = summary["failures"][0]
        self.assertEqual(failure["error"], "login_rejected")
        self.assertIn("授权码", failure["hint"])
        self.assertNotIn("wrong", json.dumps(summary))
        failed = [event for event in db.list_audit_events(self.paths) if event["action"] == "email.connector.sync.failed"]
        self.assertEqual(failed[0]["metadata"]["connector"], "imap")
        self.assertEqual(failed[0]["metadata"]["error"], "login_rejected")

    def test_missing_password_env_names_the_variable(self) -> None:
        account = resolve_imap_account("you@qq.com")
        os.environ.pop("SENTINEL_IMAP_PASSWORD_QQ", None)
        summary = run_imap_sync_accounts(self.paths, [account], client_factory=self.server.client)
        failure = summary["failures"][0]
        self.assertEqual(failure["error"], "missing_password")
        self.assertIn("SENTINEL_IMAP_PASSWORD_QQ", failure["message"])
        self.assertIn("SENTINEL_IMAP_PASSWORD_QQ", failure["set_env"])
        self.assertEqual(self.server.commands, [])


class ImapAccountResolutionTests(unittest.TestCase):
    def test_provider_inferred_from_domain(self) -> None:
        cases = {
            "a@gmail.com": ("gmail", "imap.gmail.com"),
            "a@foxmail.com": ("qq", "imap.qq.com"),
            "a@126.com": ("126", "imap.126.com"),
            "A@iCloud.com": ("icloud", "imap.mail.me.com"),
        }
        for address, (key, host) in cases.items():
            account = resolve_imap_account(address)
            self.assertEqual((account.provider.key, account.provider.host), (key, host), address)
        account = resolve_imap_account("a@163.com")
        self.assertTrue(account.provider.send_id)
        self.assertEqual(account.password.name, "SENTINEL_IMAP_PASSWORD_163")
        self.assertEqual(resolve_imap_account("A@iCloud.com").address, "a@icloud.com")

    def test_outlook_is_rejected_with_oauth_explanation(self) -> None:
        with self.assertRaises(ImapSyncError) as raised:
            resolve_imap_account("a@outlook.com")
        self.assertEqual(raised.exception.kind, "oauth_required")

    def test_unknown_domain_needs_a_provider_or_host(self) -> None:
        with self.assertRaises(ImapSyncError) as raised:
            resolve_imap_account("a@company.example")
        self.assertEqual(raised.exception.kind, "unknown_provider")
        custom = resolve_imap_account("a@company.example", host="mail.company.example", port=1993)
        self.assertEqual((custom.provider.host, custom.provider.port), ("mail.company.example", 1993))
        self.assertEqual(custom.password.name, "SENTINEL_IMAP_PASSWORD_CUSTOM")
        exmail = resolve_imap_account("a@company.example", provider="exmail")
        self.assertEqual(exmail.provider.host, "imap.exmail.qq.com")

    def test_non_inbox_folder_gets_its_own_cursor_key(self) -> None:
        self.assertEqual(resolve_imap_account("a@qq.com").state_key, "a@qq.com")
        self.assertEqual(resolve_imap_account("a@qq.com", folder="Bills").state_key, "a@qq.com/Bills")

    def test_config_accounts_parse_and_fail_loudly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = get_paths(Path(tmp))
            paths.config.write_text(
                '[[imap.accounts]]\naddress = "me@qq.com"\n\n'
                '[[imap.accounts]]\naddress = "me@gmail.com"\nfolder = "[Gmail]/All Mail"\n',
                encoding="utf-8",
            )
            accounts = configured_imap_accounts(paths)
            self.assertEqual([account.provider.key for account in accounts], ["qq", "gmail"])
            self.assertEqual(accounts[1].folder, "[Gmail]/All Mail")

            paths.config.write_text('[[imap.accounts]]\naddress = "a@qq.com"\n[[imap.accounts]]\naddress = "b@qq.com"\n', encoding="utf-8")
            with self.assertRaises(ImapSyncError) as shared:
                configured_imap_accounts(paths)
            self.assertIn("password_env", str(shared.exception))

            paths.config.write_text('[[imap.accounts]]\naddress = "a@qq.com"\npasword_env = "X"\n', encoding="utf-8")
            with self.assertRaises(ImapSyncError) as typo:
                configured_imap_accounts(paths)
            self.assertIn("pasword_env", str(typo.exception))


class MimeConversionTests(unittest.TestCase):
    def test_same_message_id_in_two_mailboxes_is_one_message(self) -> None:
        first, _ = message_from_mime(qq_bill("<same@x>"), fallback_key="qq|1")
        second, _ = message_from_mime(qq_bill("<SAME@x>"), fallback_key="gmail|9")
        self.assertEqual(first.message_id, second.message_id)
        self.assertTrue(first.message_id.startswith("imap-"))
        self.assertEqual(first.source_id, f"imap:{first.message_id}")

    def test_missing_message_id_falls_back_to_mailbox_position(self) -> None:
        one, _ = message_from_mime(plain_message("x", "y", None), fallback_key="qq|1")
        two, _ = message_from_mime(plain_message("x", "y", None), fallback_key="qq|2")
        self.assertNotEqual(one.message_id, two.message_id)

    def test_replies_share_the_thread_root(self) -> None:
        root, _ = message_from_mime(plain_message("q", "y", "<root@x>"), fallback_key="k")
        reply_raw = plain_message("Re: q", "z", "<reply@x>").replace(b"Content-Type", b"References: <root@x>\r\nContent-Type", 1)
        reply, _ = message_from_mime(reply_raw, fallback_key="k")
        self.assertEqual(root.thread_id, reply.thread_id)

    def test_raw_8bit_gbk_header_is_repaired(self) -> None:
        raw = b"Subject: " + "发票已开具".encode("gbk") + b"\r\nContent-Type: text/plain\r\n\r\nbody\r\n"
        message, _ = message_from_mime(raw, fallback_key="k")
        self.assertEqual(message.subject, "发票已开具")

    def test_plain_text_is_preferred_over_html_alternative(self) -> None:
        raw = (
            b'Content-Type: multipart/alternative; boundary="a"\r\n\r\n'
            b"--a\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nPay $5 by Friday\r\n"
            b"--a\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<td>Pay $5 by Friday</td>\r\n--a--\r\n"
        )
        message, _ = message_from_mime(raw, fallback_key="k")
        self.assertEqual(message.body_text, "Pay $5 by Friday")

    def test_html_to_text_keeps_block_line_breaks(self) -> None:
        self.assertEqual(html_to_text("<p>Line one</p><div>Line <b>two</b></div><script>x()</script>"), "Line one\nLine two")


class ImapCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ScriptedImapServer()
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        paths = get_paths(self.home)
        paths.home.mkdir(parents=True)
        paths.config.write_text('[[imap.accounts]]\naddress = "you@qq.com"\n', encoding="utf-8")
        self.factory = patch("sentineldesk.email.imap._ssl_client", self.server.client)
        self.factory.start()

    def tearDown(self) -> None:
        self.factory.stop()
        self.server.close()
        self.tmp.cleanup()

    def run_cli(self, *argv: str) -> tuple[int, dict]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--home", str(self.home), *argv])
        return code, json.loads(output.getvalue())

    def test_check_logs_in_without_fetching(self) -> None:
        self.server.add(plain_message("one", "body", "<c@x>"))
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            code, payload = self.run_cli("email", "sync-imap", "--check")
        self.assertEqual(code, 0)
        self.assertEqual(payload["checks"][0]["login"], "ok")
        self.assertEqual(payload["checks"][0]["messages_in_folder"], 1)
        self.assertNotIn("UID FETCH", self.server.verbs())

    def test_sync_imap_syncs_configured_accounts(self) -> None:
        self.server.add(tuition_notice())
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            code, payload = self.run_cli("email", "sync-imap")
        self.assertEqual(code, 0)
        self.assertEqual(payload["accounts"][0]["account"], "you@qq.com")
        self.assertEqual(payload["messages_seen"], 1)

    def test_sync_imap_without_accounts_shows_example_config(self) -> None:
        get_paths(self.home).config.write_text("", encoding="utf-8")
        code, payload = self.run_cli("email", "sync-imap")
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"], "no_imap_accounts")
        self.assertIn("[[imap.accounts]]", payload["example_config"])

    def test_daily_run_sync_imap_masks_mailbox_and_cursor(self) -> None:
        self.server.add(tuition_notice())
        with env(SENTINEL_IMAP_PASSWORD_QQ="app-pass"):
            code, payload = self.run_cli("daily", "run", "--sync-imap")
        self.assertEqual(code, 0)
        sync = payload["sync"]
        self.assertEqual(sync["mode"], "imap_readonly")
        self.assertEqual(sync["accounts"][0]["account"], "y***@qq.com")
        self.assertEqual(sync["accounts"][0]["cursor"], "[REDACTED_CONNECTOR_METADATA]")
        self.assertNotIn("you@qq.com", json.dumps(payload))

    def test_daily_run_rejects_two_sources(self) -> None:
        code, payload = self.run_cli("daily", "run", "--sync-imap", "--sync-gmail")
        self.assertEqual(code, 1)
        self.assertIn("--sync-imap", payload["error"])


if __name__ == "__main__":
    unittest.main()
