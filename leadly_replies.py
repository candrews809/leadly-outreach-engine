"""Leadly reply/bounce tracker: reads the 5 Hostinger inboxes (read-only) and
logs replies, STOP requests, auto-replies and bounces into leadly_email.db.

Usage:
  python3 leadly_replies.py            # check inboxes, log new events, print summary
  python3 leadly_replies.py --dry      # check and print, write nothing
  python3 leadly_replies.py --since 2026-10-25

Mailboxes are opened with readonly=True and every fetch uses BODY.PEEK,
so nothing is marked as read, moved or deleted.
"""
import argparse
import email
import imaplib
import re
import sqlite3
import sys
from datetime import datetime
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime

import leadly_send as ls

IMAP_HOST, IMAP_PORT = 'imap.hostinger.com', 993
ADDR_RE = re.compile(r'[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+')
BOUNCE_FROM = ('mailer-daemon', 'postmaster', 'mail delivery')
BOUNCE_SUBJ = re.compile(r'undeliver|delivery status|delivery fail|mail delivery|returned mail|'
                         r'failure notice|could not be delivered', re.I)
AUTO_SUBJ = re.compile(r'out of (the )?office|automatic reply|auto[- ]?reply|away from|'
                       r'vacation|on leave', re.I)
STOP_RE = re.compile(r'^\s*(stop|unsubscribe|remove( me)?|opt[- ]?out)\b', re.I | re.M)


def dh(v):
    try:
        return str(make_header(decode_header(v or '')))
    except Exception:
        return v or ''


def body_text(msg, limit=20000):
    parts = []
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        if part.get_content_maintype() in ('text', 'message') or \
                part.get_content_type() == 'message/delivery-status':
            payload = part.get_payload(decode=True)
            if payload:
                parts.append(payload.decode(part.get_content_charset() or 'utf-8', 'replace'))
            elif isinstance(part.get_payload(), list):
                parts.append(str(part.get_payload()[0]) if part.get_payload() else '')
    return '\n'.join(parts)[:limit]


def classify(msg, sent_set):
    frm = parseaddr(msg.get('From', ''))[1].lower()
    name = dh(msg.get('From', '')).lower()
    subj = dh(msg.get('Subject', ''))
    text = body_text(msg)
    if any(b in frm or b in name for b in BOUNCE_FROM) or BOUNCE_SUBJ.search(subj):
        m = re.search(r'Final-Recipient:\s*rfc822;\s*(\S+)', text, re.I)
        cands = [m.group(1).strip('<>').lower()] if m else []
        cands += [a.lower() for a in ADDR_RE.findall(text)]
        hit = next((a for a in cands if a in sent_set), None)
        return ('bounce', hit) if hit else (None, None)
    if frm not in sent_set:
        return (None, None)
    auto = (msg.get('Auto-Submitted', 'no').lower() != 'no') or AUTO_SUBJ.search(subj) \
        or msg.get('X-Autoreply') or msg.get('X-Autorespond')
    if auto:
        return ('auto_reply', frm)
    # only the new part of the reply, not the quoted original
    fresh = re.split(r'\n\s*(>|On .+wrote:)', text, maxsplit=1)[0]
    if STOP_RE.search(fresh) or STOP_RE.search(subj):
        return ('unsubscribe', frm)
    return ('reply', frm)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry', action='store_true')
    ap.add_argument('--since', default=None, help='YYYY-MM-DD (default: first send date)')
    args = ap.parse_args()

    _, accounts = ls.load_config()
    if not accounts:
        sys.exit('No Hostinger accounts configured.')
    ls.init_db()
    conn = sqlite3.connect(ls.DB_PATH, timeout=30)
    sent_set = {r[0].strip().lower() for r in conn.execute(
        "SELECT recipient_email FROM email_sends WHERE status IN ('sent','sent_legacy','sent_mac_pending')")}
    since = args.since or (conn.execute('SELECT min(substr(sent_at,1,10)) FROM email_sends')
                           .fetchone()[0] or datetime.now().strftime('%Y-%m-%d'))
    imap_since = datetime.strptime(since[:10], '%Y-%m-%d').strftime('%d-%b-%Y')

    new, seen_total, errors = [], 0, []
    for acct in accounts:
        try:
            m = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=20)
            m.login(acct['email'], acct['password'])
            m.select('INBOX', readonly=True)
            typ, data = m.search(None, 'SINCE', imap_since)
            ids = data[0].split() if typ == 'OK' else []
            seen_total += len(ids)
            for i in ids:
                typ, raw = m.fetch(i, '(BODY.PEEK[])')
                if typ != 'OK' or not raw or not isinstance(raw[0], tuple):
                    continue
                msg = email.message_from_bytes(raw[0][1])
                etype, who = classify(msg, sent_set)
                if not etype:
                    continue
                mid = (msg.get('Message-ID') or f"{acct['email']}:{i.decode()}").strip()
                try:
                    rcv = parsedate_to_datetime(msg.get('Date')).isoformat()
                except Exception:
                    rcv = None
                ev = (etype, who, acct['email'], mid, (msg.get('In-Reply-To') or '').strip(),
                      dh(msg.get('Subject', ''))[:200], rcv, datetime.now().isoformat())
                exists = conn.execute('SELECT 1 FROM email_events WHERE message_id=?',
                                      (mid,)).fetchone()
                if exists:
                    continue
                new.append(ev)
                if not args.dry:
                    conn.execute('INSERT OR IGNORE INTO email_events (event_type, recipient_email, '
                                 'mailbox, message_id, in_reply_to, subject, received_at, '
                                 'logged_at) VALUES (?,?,?,?,?,?,?,?)', ev)
            m.logout()
            print(f"checked {acct['email']}: {len(ids)} inbox messages since {imap_since}")
        except Exception as e:
            errors.append(f"{acct['email']}: {e}")
            print(f"ERROR {acct['email']}: {e}")
    conn.commit()

    print(f"\n{'DRY RUN - nothing written. ' if args.dry else ''}New events: {len(new)}")
    for ev in new:
        print(f"  {ev[0]:<12} {ev[1]:<40} via {ev[2]}  {ev[5]}")
    print('\nTotals in DB:')
    for t, n in conn.execute('SELECT event_type, COUNT(DISTINCT recipient_email) '
                             'FROM email_events GROUP BY event_type'):
        print(f'  {t}: {n} people')
    sends = len(sent_set)
    replied = conn.execute("SELECT COUNT(DISTINCT recipient_email) FROM email_events "
                           "WHERE event_type IN ('reply','unsubscribe')").fetchone()[0]
    print(f'  reply rate: {replied}/{sends} people emailed '
          f'({(100.0 * replied / sends) if sends else 0:.1f}%)')
    conn.close()
    if errors:
        sys.exit(2)


if __name__ == '__main__':
    main()
