"""External agent: sync -> events -> scoped search -> preview -> label -> undo.

Set OGYGIA_AGENT_KEY in the environment. The key is never printed or saved.
python scripts/agent_workspace.py --server https://mail.example.test --account 1 --once
Add --apply to commit previewed local labels, --retry to retry failed jobs once.
Use --undo OPERATION_ID to reverse a previous local batch.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen


class AgentClient:
    def __init__(self, server: str, key: str):
        parsed = urlparse(server)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('Use a server URL without credentials, query or fragment.')
        self.base = server.rstrip('/') + '/agent'
        self.key = key

    def call(self, path: str, payload: dict | None = None):
        data = json.dumps(payload).encode() if payload is not None else None
        request = Request(self.base + path, data=data, headers={
            'Authorization': 'Bearer ' + self.key, 'Content-Type': 'application/json',
        }, method='POST' if payload is not None else 'GET')
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)
        except HTTPError as exc:
            # Deliberately omit server error bodies, request headers and key.
            raise RuntimeError(f'Agent endpoint {path.split("?")[0]} returned HTTP {exc.code}.') from None

    def wait(self, job_id: str, timeout: int = 180):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.call('/jobs/' + job_id)
            if job['status'] in {'completed', 'cancelled', 'interrupted', 'failed'}:
                return job
            time.sleep(1)
        self.call('/jobs/' + job_id + '/stop', {})
        raise RuntimeError('Sync time limit reached; cooperative stop requested.')


def workflow(client: AgentClient, state: dict, accounts: list[int] | None, label: str,
             apply: bool = False, retry: bool = False):
    capabilities = client.call('/capabilities')
    required = {'read', 'sync'} | ({'write'} if apply else set())
    if not required.issubset(capabilities['permissions']):
        raise RuntimeError('The key needs read and sync permissions, plus write for --apply.')
    job = client.call('/jobs', {'account_ids': accounts} if accounts else {})
    job = client.wait(job['id'])
    if retry and job['status'] in {'failed', 'interrupted', 'cancelled'}:
        job = client.wait(client.call('/jobs/' + job['id'] + '/retry', {})['id'])
    state['last_job_id'] = job['id']
    print(json.dumps({'job_id': job['id'], 'status': job['status'], 'warnings': len(job.get('warnings', []))}))

    cursor = state.get('cursor')
    events = client.call('/events?' + urlencode({'limit': 1000, **({'cursor': cursor} if cursor else {})}))
    if events['resync_required']:
        # Expired cursor: reconstruct current scoped state through /query.
        print('Event cursor expired; rebuilding the current scoped view.')
    filters = {'all_folders': True, 'is_read': False}
    if accounts:
        filters['account_ids'] = accounts
    response = client.call('/query', {'filters': filters, 'limit': 1000})
    ids = [message['id'] for message in response['items']]
    if ids:
        request = {'message_ids': ids, 'action': 'label_add', 'value': label}
        preview = client.call('/bulk', {**request, 'dry_run': True})
        print(json.dumps({'preview_matched': preview['matched'], 'preview_changed': preview['changed'],
                          'total_matching': response['count'], 'more_messages': bool(response['next_cursor'])}))
        if apply:
            # Exact preview membership, bounded to 1,000. Repeated transmission
            # of this request must reuse its idempotency key.
            request['message_ids'] = preview['message_ids']
            request['idempotency_key'] = uuid.uuid4().hex
            applied = client.call('/bulk', request)
            state['last_operation_id'] = applied['operation_id']
            print(json.dumps({'operation_id': applied['operation_id'], 'changed': applied['changed']}))
    state['cursor'] = events['next_cursor']
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server', required=True)
    parser.add_argument('--account', action='append', type=int)
    parser.add_argument('--state', type=Path, default=Path('.agent-workspace-state.json'))
    parser.add_argument('--label', default='Agent reviewed')
    parser.add_argument('--interval', type=int, default=300)
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--retry', action='store_true')
    parser.add_argument('--undo', metavar='OPERATION_ID')
    args = parser.parse_args()
    key = os.environ.get('OGYGIA_AGENT_KEY', '').strip()
    if not key:
        parser.error('Set OGYGIA_AGENT_KEY in the environment.')
    if args.interval < 30 or args.account and any(account <= 0 for account in args.account):
        parser.error('Use positive account IDs and an interval of at least 30 seconds.')
    client = AgentClient(args.server, key)
    if args.undo:
        result = client.call('/bulk/' + args.undo + '/undo', {})
        print(json.dumps({'undo': result['operation_id'], 'items': result['items']}))
        return
    state = json.loads(args.state.read_text()) if args.state.exists() else {}
    while True:
        workflow(client, state, args.account, args.label, args.apply, args.retry)
        temporary = args.state.with_suffix(args.state.suffix + '.tmp')
        temporary.write_text(json.dumps(state), encoding='utf-8')
        temporary.replace(args.state)
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == '__main__':
    main()
