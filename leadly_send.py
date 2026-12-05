#!/usr/bin/env python3
"""Leadly Day-1 sender: SalesHandy -> Hostinger SMTP.

Default is a DRY RUN: pulls leads, filters and dedupes them, and writes a
review queue to ~/leadly/queue/. Nothing is sent.

Real send only happens with:
    python3 leadly_send.py --send --queue ~/leadly/queue/queue_YYYY-MM-DD.json
and only to the addresses in that approved queue file.

Credentials come from environment variables (station keys), falling back to
~/leadly/.env (chmod 600). None are stored in this file.
"""
import argparse
import ast
import json
import os
import random
import re
import smtplib
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import make_msgid

import requests

HOME = os.environ.get('LEADLY_HOME') or os.path.expanduser('~/leadly')
DB_PATH = os.path.join(HOME, 'leadly_email.db')
LEGACY_DB = os.path.join(HOME, 'leadly_webhook', 'leadly_email.db')
QUEUE_DIR = os.path.join(HOME, 'queue')
LOCK_PATH = os.path.join(HOME, '.leadly_send.lock')
ENV_PATH = os.path.join(HOME, '.env')

SMTP_HOST, SMTP_PORT = 'smtp.hostinger.com', 465
DAILY_CAP = 125
BATCH_SIZE = 5
BATCH_PAUSE = (720, 900)  # seconds between batches of 5
PAGE_SIZE = 100
PAGE_PAUSE = 3   # seconds between SalesHandy page requests (rate-limit courtesy)
MAX_PAGES = 50  # absolute ceiling: 5,000 prospects

BLOCKED_DOMAINS = {'saleshandy.com', 'example.com', 'example.org', 'test.com'}
# Owner's own addresses: never email these, whatever SalesHandy returns.
BLOCKED_EMAILS = {e.strip().lower() for e in os.environ.get('LEADLY_BLOCKED_EMAILS', '').split(',') if e.strip()}
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$')

EMAIL_TEMPLATES = {
    1: {
        'A': {
            'subject': 'Start capturing leads in minutes with Leadly',
            'body': ('Hi {first_name},\n\nLeadly helps you capture and sort new leads '
                     'without the spreadsheet work.\n'
                     'You can set up a free account in a couple of minutes.\n\n'
                     'Get started: https://useleadly.io/signup\n\n—\nThe Leadly Team\n\n'
                     'Not interested? Reply STOP and we will not email you again.\n'
                     'Questions: tryleadly@gmail.com'),
        },
        'B': {
            'subject': 'How small sales teams are automating lead capture',
            'body': ('Hi {first_name},\n\nSmall sales teams lose a lot of time chasing '
                     'and sorting leads by hand. Leadly automates that part.\n\n'
                     'Try it free: https://useleadly.io/signup\n\n'
                     '—\nThe Leadly Team\n\n'
                     'Not interested? Reply STOP and we will not email you again.\n'
                     'Questions: tryleadly@gmail.com'),
        },
    }
}


# ---------- config ----------

def load_config():
    cfg = {}
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                try:
                    cfg[k] = ast.literal_eval(v)
                except (ValueError, SyntaxError):
                    cfg[k] = v
    for k in list(cfg) + ['SALESHANDY_API_KEY'] + [
            f'HOSTINGER_{p}_{i}' for p in ('USER', 'PW') for i in range(1, 6)]:
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    accounts = []
    for i in range(1, 6):
        u, p = cfg.get(f'HOSTINGER_USER_{i}'), cfg.get(f'HOSTINGER_PW_{i}')
        if u and p:
            accounts.append({'email': u, 'password': p})
    return cfg.get('SALESHANDY_API_KEY'), accounts


# ---------- database ----------

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS user_cohorts
                 (id INTEGER PRIMARY KEY, email TEXT UNIQUE, first_name TEXT,
                  last_email_day INTEGER DEFAULT 0, variant TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS email_sends
                 (id INTEGER PRIMARY KEY, recipient_email TEXT, email_day INTEGER,
                  variant TEXT, subject TEXT, sent_at DATETIME,
                  sender_account TEXT, status TEXT)''')
    cols = [r[1] for r in c.execute('PRAGMA table_info(email_sends)')]
    if 'message_id' not in cols:
        c.execute('ALTER TABLE email_sends ADD COLUMN message_id TEXT')
    # Replies / bounces / STOPs logged by leadly_replies.py
    c.execute('''CREATE TABLE IF NOT EXISTS email_events
                 (id INTEGER PRIMARY KEY, event_type TEXT, recipient_email TEXT,
                  mailbox TEXT, message_id TEXT UNIQUE, in_reply_to TEXT,
                  subject TEXT, received_at TEXT, logged_at TEXT)''')
    conn.commit()
    migrate_legacy(conn)
    conn.close()


def migrate_legacy(conn):
    """Copy the 25 earlier sends from the webhook DB so they count for dedupe."""
    if not os.path.exists(LEGACY_DB):
        return
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM email_sends WHERE status = 'sent_legacy'")
    if c.fetchone()[0]:
        return  # already migrated
    legacy = sqlite3.connect(LEGACY_DB)
    rows = legacy.execute('SELECT recipient_email, recipient_name, variant, subject, '
                          'sent_at, sender_email FROM email_sends').fetchall()
    legacy.close()
    for email, name, variant, subject, sent_at, sender in rows:
        e = (email or '').strip().lower()
        if not e:
            continue
        c.execute('INSERT INTO email_sends (recipient_email, email_day, variant, subject, '
                  'sent_at, sender_account, status) VALUES (?, 1, ?, ?, ?, ?, ?)',
                  (e, variant, subject, sent_at, sender, 'sent_legacy'))
        c.execute('INSERT OR IGNORE INTO user_cohorts (email, first_name, last_email_day, '
                  'variant) VALUES (?, ?, 1, ?)', (e, name, variant))
    conn.commit()
    print(f'Migrated {len(rows)} legacy send records into {DB_PATH}')


def already_sent(conn, email, day=1):
    row = conn.execute("SELECT 1 FROM email_sends WHERE lower(recipient_email) = ? "
                       "AND email_day = ? AND status IN ('sent', 'sent_legacy', 'sent_mac_pending') LIMIT 1",
                       (email, day)).fetchone()
    return row is not None


def suppressed(conn, email):
    """True if this address replied STOP or hard-bounced (logged by leadly_replies.py)."""
    try:
        row = conn.execute("SELECT event_type FROM email_events WHERE lower(recipient_email) = ? "
                           "AND event_type IN ('unsubscribe', 'bounce') LIMIT 1",
                           (email,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


# ---------- leads ----------

def pull_leads(api_key, enough=None):
    """Page through SalesHandy prospects.

    enough(leads) -> bool: stop paging as soon as it returns True, so a small
    queue costs one or two requests. If SalesHandy refuses a LATER page (e.g.
    rate limit) the leads already pulled are kept; a refusal on page 1 returns None.
    """
    if not api_key:
        print('ERROR: SALESHANDY_API_KEY not set')
        return None
    # Docs: https://developer.saleshandy.com/api-reference/prospects/list
    headers = {'x-api-key': api_key, 'Accept': 'application/json'}
    leads, page = [], 1
    while page <= MAX_PAGES:
        if page > 1:
            time.sleep(PAGE_PAUSE)
        params = {'pageSize': PAGE_SIZE, 'page': page, 'sort': 'DESC', 'sortBy': 'createdAt'}
        try:
            r = requests.get('https://open-api.saleshandy.com/v1/prospects',
                             headers=headers, params=params, timeout=20)
        except Exception as e:
            print(f'SalesHandy request failed: {e}')
            return leads if leads else None
        if r.status_code != 200:
            print(f'SalesHandy response {r.status_code} on page {page}: {r.text[:500]}')
            if leads:
                print(f'Keeping the {len(leads)} prospects already pulled.')
                return leads
            return None
        payload = r.json().get('payload') or []
        for p in payload:
            attrs = {a.get('key'): a.get('value') for a in p.get('attributes', [])}
            leads.append({'email': p.get('email') or attrs.get('Email'),
                          'first_name': attrs.get('First Name'),
                          'verification': p.get('verificationStatus')})
        if len(payload) < PAGE_SIZE:
            break
        if enough and enough(leads):
            print(f'Enough clean leads after page {page}; stopping early.')
            break
        page += 1
    print(f'SalesHandy: pulled {len(leads)} prospects over {page} page(s)')
    return leads


def build_queue(leads, conn, limit=DAILY_CAP):
    limit = max(1, min(limit, DAILY_CAP))
    queue, skipped, seen = [], [], set()
    for lead in leads:
        email = (lead.get('email') or '').strip().lower()
        fname = (lead.get('first_name') or '').strip() or 'there'
        reason = None
        if not EMAIL_RE.match(email):
            reason = 'invalid email'
        elif email in BLOCKED_EMAILS:
            reason = "Commander's own address (blocklist)"
        elif suppressed(conn, email):
            reason = f'suppressed ({suppressed(conn, email)})'
        elif email.split('@', 1)[1] in BLOCKED_DOMAINS:
            reason = 'blocked domain (sample/vendor contact)'
        elif (lead.get('verification') or '').lower() in ('invalid', 'bounced'):
            reason = f"SalesHandy verification: {lead.get('verification')}"
        elif email in seen:
            reason = 'duplicate in this pull'
        elif already_sent(conn, email):
            reason = 'already sent Day 1'
        if reason:
            skipped.append({'email': email or '(blank)', 'reason': reason})
            continue
        seen.add(email)
        queue.append({'email': email, 'first_name': fname,
                      'variant': 'A' if len(queue) % 2 == 0 else 'B'})
    over_cap = queue[limit:]
    queue = queue[:limit]
    for q in over_cap:
        skipped.append({'email': q['email'], 'reason': f'over queue limit ({limit})'})
    return queue, skipped


def write_queue(queue, skipped, accounts, pulled):
    os.makedirs(QUEUE_DIR, exist_ok=True)
    stamp = datetime.now().strftime('%Y-%m-%d_%H%M')
    jpath = os.path.join(QUEUE_DIR, f'queue_{stamp}.json')
    mpath = os.path.join(QUEUE_DIR, f'queue_{stamp}.md')
    for i, q in enumerate(queue):
        q['sender'] = accounts[i % len(accounts)]['email'] if accounts else None
        q['subject'] = EMAIL_TEMPLATES[1][q['variant']]['subject']
    with open(jpath, 'w') as f:
        json.dump({'created': datetime.now().isoformat(timespec='seconds'),
                   'pulled': pulled, 'queue': queue, 'skipped': skipped}, f, indent=2)
    lines = [f'# Leadly Day-1 send queue — {stamp}', '',
             f'Pulled from SalesHandy: {pulled} · To send: {len(queue)} · Skipped: {len(skipped)}',
             '', 'Status: STAGED — not sent. Approve or reject.', '',
             '## To send', '', '| # | Email | Name | Variant | Sender |', '|---|---|---|---|---|']
    for i, q in enumerate(queue, 1):
        lines.append(f"| {i} | {q['email']} | {q['first_name']} | {q['variant']} | {q['sender']} |")
    lines += ['', '## Skipped', '', '| Email | Reason |', '|---|---|']
    for s in skipped:
        lines.append(f"| {s['email']} | {s['reason']} |")
    with open(mpath, 'w') as f:
        f.write('\n'.join(lines) + '\n')
    return jpath, mpath


# ---------- send ----------

def send_queue(queue_path, accounts):
    with open(queue_path) as f:
        queue = json.load(f)['queue']
    conn = sqlite3.connect(DB_PATH)
    sent = failed = 0
    for idx, q in enumerate(queue):
        email = q['email'].strip().lower()
        if email in BLOCKED_EMAILS or suppressed(conn, email):
            print(f'skip (blocked/suppressed): {email}')
            continue
        if already_sent(conn, email):
            print(f'skip (already sent): {email}')
            continue
        tmpl = EMAIL_TEMPLATES[1][q['variant']]
        sender = accounts[idx % len(accounts)]
        msg = MIMEMultipart()
        msg['From'] = sender['email']
        msg['To'] = email
        msg['Subject'] = tmpl['subject']
        msg['Message-ID'] = make_msgid(domain='coleaandrews.com')
        msg['List-Unsubscribe'] = f"<mailto:{sender['email']}?subject=STOP>"
        msg.attach(MIMEText(tmpl['body'].format(first_name=q['first_name']), 'plain'))
        try:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as srv:
                srv.login(sender['email'], sender['password'])
                srv.send_message(msg)
            status = 'sent'
            sent += 1
            print(f"sent Day1-{q['variant']}: {email} via {sender['email']}")
        except Exception as e:
            status = 'failed'
            failed += 1
            print(f'FAILED: {email} - {e}')
        conn.execute('INSERT INTO email_sends (recipient_email, email_day, variant, subject, '
                     'sent_at, sender_account, status, message_id) VALUES (?, 1, ?, ?, ?, ?, ?, ?)',
                     (email, q['variant'], tmpl['subject'], datetime.now().isoformat(),
                      sender['email'], status, msg['Message-ID']))
        if status == 'sent':
            conn.execute('INSERT INTO user_cohorts (email, first_name, last_email_day, variant) '
                         'VALUES (?, ?, 1, ?) ON CONFLICT(email) DO UPDATE SET last_email_day = 1',
                         (email, q['first_name'], q['variant']))
        conn.commit()
        if (idx + 1) % BATCH_SIZE == 0 and idx + 1 < len(queue):
            sync_state()
            time.sleep(random.randint(*BATCH_PAUSE))
    conn.close()
    sync_state()
    return sent, failed


def sync_state():
    """Optional hook (GitHub Actions): save the send log after every batch,
    so a cancelled job can never cause a re-send."""
    cmd = os.environ.get('LEADLY_SYNC_CMD')
    if cmd:
        subprocess.run(cmd, shell=True, check=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--send', action='store_true', help='actually send (needs --queue)')
    ap.add_argument('--queue', help='approved queue JSON to send from')
    ap.add_argument('--limit', type=int, default=DAILY_CAP,
                    help=f'queue size for a dry run (max {DAILY_CAP})')
    args = ap.parse_args()

    if os.path.exists(LOCK_PATH):
        print(f'Another run holds {LOCK_PATH}; refusing to start (prevents double sends).')
        sys.exit(2)
    open(LOCK_PATH, 'w').write(str(os.getpid()))
    try:
        api_key, accounts = load_config()
        init_db()
        if args.send:
            if not args.queue or not os.path.exists(args.queue):
                print('ERROR: --send requires an approved --queue file')
                sys.exit(1)
            if not accounts:
                print('ERROR: no Hostinger credentials configured')
                sys.exit(1)
            sent, failed = send_queue(args.queue, accounts)
            print(f'Send complete: {sent} sent, {failed} failed')
            return
        conn = sqlite3.connect(DB_PATH)
        today = datetime.now().strftime('%Y-%m-%d')
        sent_today = conn.execute("SELECT COUNT(*) FROM email_sends WHERE status = 'sent' "
                                  "AND substr(sent_at, 1, 10) = ?", (today,)).fetchone()[0]
        remaining = DAILY_CAP - sent_today
        if remaining <= 0:
            conn.close()
            print(f'Daily cap reached: {sent_today} sent today. Nothing to queue.')
            return
        limit = max(1, min(args.limit, remaining))
        leads = pull_leads(api_key,
                           enough=lambda ls: len(build_queue(ls, conn, limit)[0]) >= limit)
        if leads is None:
            conn.close()
            print('Dry run aborted: could not pull leads.')
            sys.exit(1)
        queue, skipped = build_queue(leads, conn, limit)
        conn.close()
        jpath, mpath = write_queue(queue, skipped, accounts, len(leads))
        print(f'DRY RUN — nothing sent. Pulled {len(leads)}, queued {len(queue)}, '
              f'skipped {len(skipped)}.')
        print(f'Queue: {mpath}')
        print(f'QUEUE_JSON={jpath}')
    finally:
        os.remove(LOCK_PATH)


if __name__ == '__main__':
    main()
