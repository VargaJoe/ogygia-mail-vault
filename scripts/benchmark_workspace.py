"""Measure shared query/count on a disposable, encrypted synthetic vault.

Run: python scripts/benchmark_workspace.py --rows 50000
No production vault, credentials or message contents are read.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rows', type=int, default=50000)
    args = parser.parse_args()
    if not 100 <= args.rows <= 1000000:
        parser.error('rows must be between 100 and 1000000')
    with tempfile.TemporaryDirectory(prefix='ogygia-benchmark-') as directory:
        vault = OgygiaStorage(Path(directory) / 'synthetic.cbox')
        vault.open('disposable-benchmark-password')
        account = vault.add_account({'name': 'Synthetic', 'imap_host': 'imap.example.test', 'imap_user': 'user@example.test', 'imap_pass': ''})
        conn = vault._get_conn()
        conn.executemany('''INSERT INTO emails(account_id,uid,folder,subject,sender,recipients,cc,date,body,received_date,is_read,is_flagged)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''', (
            (account, f'INBOX/{index}', 'INBOX' if index % 2 else 'Archive', f'Invoice {index}', 'sender@example.test', 'recipient@example.test',
             'copy@example.test' if index % 10 == 0 else '', f'2026-09-{index % 28 + 1:02d}T12:00:00', 'Synthetic searchable content ' + 'x' * 1024,
             '2026-09-30T12:00:00', index % 2, index % 20 == 0) for index in range(args.rows)))
        conn.commit()
        cases = {
            'folder_page_count': {'account_ids': [account], 'folder': 'INBOX'},
            'all_folder_page_count': {'all_folders': True},
            'recipient_cc_page_count': {'all_folders': True, 'recipient': 'copy@example.test'},
            'metadata_page_count': {'all_folders': True, 'subject': 'Invoice 123'},
            'body_page_count': {'all_folders': True, 'body': 'searchable content'},
        }
        results = {'rows': args.rows, 'sqlcipher': _HAS_SQLCIPHER, 'milliseconds_median': {}}
        for name, filters in cases.items():
            timings = []
            for _ in range(5):
                started = time.perf_counter()
                response = vault.query_messages(filters, limit=50)
                timings.append((time.perf_counter() - started) * 1000)
            results['milliseconds_median'][name] = round(statistics.median(timings), 2)
            assert response['count'] > 0
        plan = conn.execute("EXPLAIN QUERY PLAN SELECT id FROM emails WHERE account_id=? AND folder=? AND is_deleted=0 ORDER BY COALESCE(NULLIF(date,''),received_date) DESC,id DESC LIMIT 50", (account, 'INBOX')).fetchall()
        results['folder_query_plan'] = [row[-1] for row in plan]
        print(json.dumps(results, indent=2))
        vault.close()


if __name__ == '__main__':
    main()
