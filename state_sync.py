#!/usr/bin/env python3
"""Keep the send log as plain SQL text in the repo (state/leadly_state.sql).

  python3 state_sync.py load   # rebuild leadly_email.db from the SQL dump
  python3 state_sync.py dump   # write leadly_email.db back out as SQL
  python3 state_sync.py gate   # exit 1 if the bounce rate on real sends tops 5%
"""
import os
import sqlite3
import sys

HOME = os.environ.get('LEADLY_HOME') or os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HOME, 'leadly_email.db')
SQL = os.path.join(HOME, 'state', 'leadly_state.sql')


def dump():
    conn = sqlite3.connect(DB)
    os.makedirs(os.path.dirname(SQL), exist_ok=True)
    with open(SQL, 'w') as f:
        f.write('\n'.join(conn.iterdump()) + '\n')
    conn.close()


def load():
    if os.path.exists(DB):
        os.remove(DB)
    conn = sqlite3.connect(DB)
    with open(SQL) as f:
        conn.executescript(f.read())
    conn.close()


def gate():
    conn = sqlite3.connect(DB)
    sent = {r[0].lower() for r in conn.execute(
        "SELECT recipient_email FROM email_sends WHERE status IN ('sent','sent_mac_pending')")}
    bounced = {r[0].lower() for r in conn.execute(
        "SELECT recipient_email FROM email_events WHERE event_type = 'bounce'")} & sent
    conn.close()
    rate = len(bounced) / len(sent) if sent else 0.0
    print(f'Bounce gate: {len(bounced)} of {len(sent)} recipients bounced ({rate:.1%})')
    if len(sent) >= 20 and rate > 0.05:
        print('Bounce rate over 5% - skipping today\'s send.')
        sys.exit(1)


if __name__ == '__main__':
    {'dump': dump, 'load': load, 'gate': gate}[sys.argv[1]]()
