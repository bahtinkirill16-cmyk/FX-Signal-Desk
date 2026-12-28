"""Offline /signal tests, never contact Telegram or fetch credentials."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from storyline.agent import signal_reply, scan
from storyline.telegram_commands import poll, owner_command, api
from storyline.model import swing,HOUR
from test_storyline import fixture,T
from dataclasses import asdict


def update(i, owner=123, chat_type='private', text='/signal', date=T, sender=None):
    return {'update_id':i,'message':{'chat':{'id':owner,'type':chat_type},'from':{'id':owner if sender is None else sender,'is_bot':False},'text':text,'date':date}}


class TestCommands(unittest.TestCase):
    def test_owner_gate(self):
        self.assertTrue(owner_command(update(1),'123',T))
        for x in [update(1,owner=456),update(1,chat_type='group'),update(1,sender=456),update(1,text='/signal sell'),update(1,date=T-6000),update(1,date=T+20)]:
            self.assertFalse(owner_command(x,'123',T))

    def test_existing_webhook_never_polled_or_deleted(self):
        calls=[]
        def request(m,p):calls.append(m);return {'url':'https://example.test/secret'}
        self.assertEqual(poll({},T,lambda:'WAIT',lambda s:self.fail('send'),lambda:self.fail('save'),request=request,owner='123'),0)
        self.assertEqual(calls,['getWebhookInfo'])

    def test_batch_coalesced_cursor_saved_before_send(self):
        cursor={};calls=[];sent=[];saved=[]
        def request(m,p):calls.append((m,p));return {'url':''} if m=='getWebhookInfo' else [update(1,owner=456),update(2),update(3)]
        def sender(s):self.assertEqual(saved, [4]);sent.append(s)
        self.assertEqual(poll(cursor,T,lambda:'WAIT',sender,lambda:saved.append(cursor['next_offset']),request=request,owner='123'),1)
        self.assertEqual(sent,['WAIT']); self.assertEqual(cursor,{'next_offset':4,'last_received':T})
        self.assertEqual(poll(cursor,T+60,lambda:'WAIT',sender,lambda:saved.append(cursor['next_offset']),request=request,owner='123'),0)
        self.assertEqual(calls[-1][1]['offset'],4);self.assertEqual(sent,['WAIT'])

    def test_no_response_to_other_chats_and_old_commands(self):
        cursor={}
        def request(m,p):return {'url':''} if m=='getWebhookInfo' else [update(10,owner=456),update(11,date=T-6000)]
        self.assertEqual(poll(cursor,T,lambda:self.fail('reply'),lambda s:self.fail('send'),lambda:None,request=request,owner='123'),0)
        self.assertEqual(cursor['next_offset'],12)

    def test_no_retry_of_uncertain_send(self):
        cursor={}; count=[]
        def request(m,p):return {'url':''} if m=='getWebhookInfo' else [update(100)]
        def failed(s):count.append(s);raise TimeoutError('secret')
        self.assertEqual(poll(cursor,T,lambda:'WAIT',failed,lambda:None,request=request,owner='123'),0)
        self.assertEqual(cursor['next_offset'],101)
        self.assertEqual(poll(cursor,T+60,lambda:'WAIT',failed,lambda:None,request=request,owner='123'),0)
        self.assertEqual(count,['WAIT'])

    def test_bad_owner_and_malformed_response(self):
        self.assertEqual(poll({},T,lambda:'WAIT',lambda s:None,lambda:None,request=lambda *a:self.fail('no network'),owner='-999'),0)
        self.assertEqual(poll({},T,lambda:'WAIT',lambda s:self.fail('send'),lambda:self.fail('save'),request=lambda *a:[],owner='123'),0)

    def test_no_api_secret_leak(self):
        with patch.dict('os.environ',{'TELEGRAM_BOT_TOKEN':'sensitive-token'}),patch('storyline.telegram_commands.urlopen',side_effect=OSError('sensitive-token')):
            with self.assertRaises(RuntimeError) as e:api('getUpdates',{})
            self.assertNotIn('sensitive-token',str(e.exception))

    def test_reply_only_valid_current_plan(self):
        bars,forming=fixture();p=swing('XAUUSD',bars,len(bars)-1);data={'XAUUSD':(bars,forming)}
        pending={'XAUUSD':asdict(p)}
        self.assertIn('WAIT',signal_reply(T+60,data,[],{})); self.assertIn('WAIT',signal_reply(T+60,data,None,pending))
        self.assertIn('#XAUUSD LONG',signal_reply(T+60,data,[],pending));self.assertIn('SL',signal_reply(T+60,data,[],pending))
        self.assertIn('WAIT',signal_reply(T+HOUR-50,data,[],pending))
        self.assertIn('WAIT',signal_reply(T+HOUR+30,data,[],pending))

    def test_integration_no_extra_order_or_alert_except_request(self):
        bars,forming=fixture();data={'XAUUSD':(bars,forming),'calendar':([], 'offline fixture')};messages=[]
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state.json'
            def cp(cursor,now,reply,sender,save):
                def request(m,p):return {'url':''} if m=='getWebhookInfo' else [update(1234)]
                return poll(cursor,now,reply,sender,save,owner='123',request=request)
            def run(ts):return scan(True,False,clock=lambda:ts,collector=lambda *a:(data,[]),sender=messages.append,path=path,commands=True,command_poll=cp)
            self.assertEqual(run(T+60),2);self.assertEqual(len(messages),3)
            self.assertIn('/signal',messages[-1]);self.assertIn('#XAUUSD LONG',messages[-1])
            self.assertEqual(run(T+120),0);self.assertEqual(len(messages),3)
            s=json.loads(path.read_text());self.assertEqual(s['telegram_commands']['next_offset'],1235)
            self.assertEqual(len(s['pending']),1)
            with self.assertRaises(ValueError):scan(False,commands=True,command_poll=cp)
