"""Optional polling of the existing personal Telegram bot.

Only /signal from the configured private owner is handled. No webhook changes,
command/menu rewrites, broker calls, raw message logs or user-message storage.
"""
from __future__ import annotations

import json
import os
import re
from urllib.request import Request, urlopen

MAX_COMMAND_AGE = 90 * 60
MAX_QUEUE_AGE = 24 * 3600


def api(method, params):
    if method not in ('getWebhookInfo', 'getUpdates'):
        raise ValueError('unsupported Telegram method')
    token = os.environ.get('TELEGRAM_BOT_TOKEN','').strip()
    if not token:
        raise RuntimeError('missing bot configuration')
    try:
        req = Request(f'https://api.telegram.org/bot{token}/{method}',
                      data=json.dumps(params).encode(),headers={'Content-Type':'application/json'})
        with urlopen(req, timeout=12) as res:
            raw = res.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError('oversized response')
        reply = json.loads(raw)
        if reply.get('ok') is not True:
            raise RuntimeError('Telegram refused polling')
        return reply['result']
    except Exception as exc:
        # Never log HTTP body, token, URL, recipient, or arbitrary update contents.
        raise RuntimeError('Telegram polling failed ('+type(exc).__name__+')') from None


def owner_command(update, owner, now):
    msg=update.get('message')
    if not isinstance(msg,dict):
        return False
    chat=msg.get('chat'); sender=msg.get('from')
    if not isinstance(chat,dict) or not isinstance(sender,dict):
        return False
    if chat.get('type')!='private' or str(chat.get('id'))!=owner or str(sender.get('id'))!=owner or sender.get('is_bot') is not False:
        return False
    d=msg.get('date'); text=msg.get('text')
    return (type(d) is int and 0<=now-d<=MAX_COMMAND_AGE and isinstance(text,str) and text.strip()=='/signal')


def poll(cursor, now, reply, sender, save, *, request=api, owner=None):
    """Poll one page, collapse repeated requests, and advance cursor before send.

    If the send fails/has unknown outcome we don't retry automatically; a fresh
    explicit /signal can request another response. No raw payload is retained.
    """
    owner=os.environ.get('TELEGRAM_CHAT_ID','').strip() if owner is None else owner
    if not re.fullmatch(r'[1-9][0-9]*',owner):
        print('Telegram /signal disabled: exactly one private chat required',flush=True)
        return 0
    try:
        hook=request('getWebhookInfo',{})
        if not isinstance(hook,dict) or not isinstance(hook.get('url'),str):
            raise ValueError('invalid webhook status')
        if hook['url']:
            print('Telegram /signal unavailable: existing webhook preserved',flush=True)
            return 0
        params={'limit':100,'timeout':1}
        # Telegram may pick a new random update id after a week without updates.
        # Its queue lasts at most 24 hours; stale cursors can safely be omitted.
        last=cursor.get('last_received',0); offset=cursor.get('next_offset',0)
        if type(last) is int and now-last<=MAX_QUEUE_AGE and type(offset) is int and offset>0:
            params['offset']=offset
        rows=request('getUpdates',params)
        if not isinstance(rows,list) or len(rows)>100 or any(not isinstance(u,dict) or type(u.get('update_id')) is not int or u['update_id']<0 for u in rows):
            raise ValueError('invalid update list')
        if 'offset' in params:
            rows=[u for u in rows if u['update_id']>=params['offset']]
        if not rows:
            print('Telegram /signal polling OK: no new request',flush=True)
            return 0
        wants=any(owner_command(u,owner,now) for u in rows)
        # Acknowledge only through a later successful positive-offset call.
        # Store only the cursor, never messages or ids of other chats.
        cursor.update(next_offset=max(u['update_id'] for u in rows)+1,last_received=now)
        save()
        if not wants:
            print('Telegram /signal polling OK: no eligible owner request',flush=True)
            return 0
        sender(reply())
        print('Telegram /signal reply accepted',flush=True)
        return 1
    except Exception as exc:
        print('Telegram /signal unavailable ('+type(exc).__name__+'); no automatic retry of response',flush=True)
        return 0
