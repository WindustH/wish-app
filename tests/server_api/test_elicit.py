import json
import shlex
import uuid
from wish_test.server import ServerTestCase

NODES = [
    {'id':'place', 'question':'Where?', 'options':['train','home']},
    {'id':'timing', 'question':'When?', 'options':['now','later']},
    {'id':'offline', 'parent':'place','when':'train','question':'Offline?', 'options':['text','titles']},
    {'id':'amount','parent':'offline','when':'text','question':'How many?', 'options':['all','recent']},
    {'id':'room','parent':'place','when':'home','question':'Where at home?', 'options':['bed','desk']},
]

def answer(key,selected):
    return {'id':key,'answer':{'kind':'preference','selected':selected}}

class ElicitTests(ServerTestCase):
    def test_elicit_main_turn_and_branch_revisions(self):
        sid = self.api('POST','/api/sessions',{'provider':'mock','cwd':str(self.root),'tools':{'elicit_delivery':'tool'},
            'config':{'model':'test','stream':False,'tools':[], 'run':{'tools':'Serial'}}},201)['session']['id']
        base = f'/api/sessions/{sid}'
        def op(action,expected=200,**body):
            return self.api('POST',base+'/elicit',dict(action=action,**body),expected)
        doc=op('create',title='Reading',nodes=NODES)
        key=doc['id']
        file=self.api('GET',base+'/resources')['items'][0]
        meta=self.api('GET',base+'/resources/'+file['id']+'/meta')
        self.assertEqual(meta['elicit_id'],key)
        self.assertEqual(meta['mime_type'],'application/vnd.wish.elicit+json')
        linked=self.api('POST',base+'/resources/link',{'path':file['local_path'],'temporary':True})
        self.assertEqual(linked['mime_type'],meta['mime_type'])
        op('create',400,title='bad tree',nodes=[NODES[-1]])
        for retired in ('indifferent','none_of_these'):
            child={**NODES[2],'when':retired,'id':'legacy'}
            op('create',400,title='unreachable',nodes=[NODES[0],child])
            op('plan',400,id=key,revision=1,nodes=[child])
            decision={'id':'timing','answer':{'kind':retired}}
            op('decide',400,id=key,revision=1,decisions=[decision])
            op('import',400,document={**doc,'nodes':[*NODES,child]})
            op('import',400,document={**doc,'revision':2,'history':[{'revision':2,'decisions':[decision]}]})
        op('decide',400,id=key,revision=1,decisions=[answer('offline','text')])
        before=len(self.upstream.requests)
        train=op('decide',id=key,revision=1,decisions=[answer('place','train'),answer('offline','text'),answer('amount','recent'),{'id':'timing','answer':{'kind':'uncertain'}}])
        self.assertEqual(len(self.upstream.requests),before)
        op('plan',409,id=key,revision=1,nodes=[NODES[0]])
        op('plan',400,id=key,revision=5,nodes=[NODES[0]])
        self.assertEqual(op('read',id=key)['answered'],4)
        self.stop(); self.start()  # a cold open must not lose pending choices
        self.api('POST',base+'/input',{'text':'Discuss.'},202)
        self.wait_finished(sid,drain_queue=True)
        first=self.upstream.requests[-1]
        self.assertIn('elicit',[t['function']['name'] for t in first['tools']])
        self.assertIn('uncertain',json.dumps(first['messages']))
        self.assertIn('recent',json.dumps(first['messages']))
        self.assertNotIn('A preference means',str(first['messages'][-1]))
        self.assertNotIn('semantics',op('read',id=key))
        op('decide',id=key,revision=5,decisions=[answer('place','home')])
        self.assertEqual([x['node']['id'] for x in op('read',id=key)['items']],['place','timing','room'])
        self.api('POST',base+'/input',{'text':'Again.'},202)
        self.wait_finished(sid,drain_queue=True)
        self.assertIn('inactive_count',str(self.upstream.requests[-1]['messages'][-1]))
        self.assertIn('offline',str(self.upstream.requests[-1]['messages'][-1]))
        op('restore',id=key,revision=6,at=5)
        self.assertEqual(op('read',id=key)['answered'],4)
        self.assertNotEqual(op('import',document=train)['id'],key)
        self.assertEqual(len(op('list')),2)
        op('more',id=key,revision=7,request=str(uuid.uuid4()))
        self.wait_finished(sid,drain_queue=True)
        # The actual upstream message should not replay the tree, preferences or help.
        refill=self.upstream.requests[-1]['messages'][-1]['content']
        self.assertEqual(refill,f'Elicit: read {key} (v7) and add follow-up questions.')
        op('more',id=key,revision=7,request=str(uuid.uuid4()))
        self.wait_finished(sid,drain_queue=True)
        self.assertEqual(self.upstream.requests[-1]['messages'][-1]['content'],refill)
        self.api('PUT',base+'/tools',{'elicit':False})
        op('list',409)

    def test_elicit_multi_select(self):
        sid=self.mcp_session()
        def op(action,expected=200,**body):
            return self.api('POST',f'/api/sessions/{sid}/elicit',dict(action=action,**body),expected)
        doc=op('create',title='Reading',nodes=NODES)
        key=doc['id']
        self.assertNotIn('supports_multi_select',doc)
        editor=self.api('POST',f'/api/sessions/{sid}/elicit?editor=1',{'action':'open','id':key})
        self.assertTrue(editor['supports_multi_select'])
        for invalid in [[], ['train','train'], ['train','unknown'], ['indifferent','home']]:
            op('decide',400,id=key,revision=1,decisions=[answer('place',invalid)])
        op('decide',id=key,revision=1,decisions=[answer('place',['train','home']),answer('offline','text'),answer('room','bed')])
        self.assertEqual(op('read',id=key)['active'],5)
        op('decide',id=key,revision=4,decisions=[answer('place','home')])
        self.assertEqual(op('read',id=key)['answered'],2)
        log=op('read',id=key,view='changes')['items']
        self.assertEqual([x['revision'] for x in log],[2,3,4,5])
        self.assertEqual(log[0]['node']['options'],['train','home'])
        self.assertEqual(log[0]['change']['answer']['selected'],['train','home'])
        self.assertFalse(log[1]['active'])
        op('restore',id=key,revision=5,at=4)
        restored=op('read',id=key)
        self.assertEqual(restored['answered'],3)
        self.assertEqual(restored['items'][0]['answer']['selected'],['train','home'])

    def test_elicit_shell(self):
        sid=self.mcp_session()
        code,text=self.run_command(sid,'wish elicit '+shlex.quote(json.dumps({'action':'create','title':'Book','nodes':NODES})))
        self.assertEqual(code,0,text)
        doc=self.api('POST',f'/api/sessions/{sid}/elicit',{'action':'list'})[0]
        self.assertEqual(doc['total'],5)
        [item]=self.api('GET',f'/api/sessions/{sid}/resources')['items']
        self.assertEqual(doc['resource'],item['id'])
        rid=json.loads(text)['resource']
        env=self.api('GET',f'/api/sessions/{sid}/environment')
        self.assertEqual(env[rid.lstrip('$')],item['id'])
        code,text=self.run_command(sid,'wish library mention '+shlex.quote(rid))
        self.assertEqual(code,0,text)
        self.assertEqual(json.loads(text)['mention']['id'],rid)
        code,text=self.run_command(sid,'wish elicit read '+doc['id'])
        self.assertEqual(code,0,text)
        self.assertNotIn('Offline?',text)
        code,text=self.run_command(sid,'wish elicit read '+doc['id']+' --view changes')
        self.assertEqual(code,0,text)
        self.assertEqual(json.loads(text)['items'],[])
        code,text=self.run_command(sid,"wish elicit '{\"action\":\"decide\"}'")
        self.assertNotEqual(code,0)

    def test_elicit_script_and_native_tool(self):
        sid=self.create(model='preempt-tools')
        base=f'/api/sessions/{sid}'
        create=dict(action='create',title='Commute',nodes=NODES)
        self.preempt_calls(sid,[dict(name='script',arguments={'code':"return await wish.call('elicit',"+json.dumps(create)+")"})])
        self.wait_finished(sid,drain_queue=True,timeout=15)
        docs=self.api('POST',base+'/elicit',{'action':'list'})
        self.assertEqual(len(docs),1)
        self.api('PUT',base+'/tools',{'elicit_delivery':'tool'})
        self.preempt_calls(sid,[dict(name='elicit',arguments={**create,'title':'Native'})])
        self.wait_finished(sid,drain_queue=True)
        self.assertEqual({d['title'] for d in self.api('POST',base+'/elicit',{'action':'list'})},{'Commute','Native'})
