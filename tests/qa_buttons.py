#!/usr/bin/env python3
"""Offline button QA. Run from bot venv: python tests/qa_buttons.py --out DIR.
--inventory-only requires only Python 3.10+. No polling, HTTP or subprocess.
"""
from __future__ import annotations
import argparse, ast, asyncio, hashlib, json, os, shutil, sqlite3, sys, tempfile, traceback
from collections import Counter, defaultdict, deque
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
ROOT=Path(__file__).resolve().parents[1]
ADMIN,GUEST,PENDING,APPROVED=range(710001,710005)
FIELDS=set('callback_data url copy_text web_app login_url switch_inline_query switch_inline_query_current_chat switch_inline_query_chosen_chat callback_game pay'.split())
ME=dict(id=710000,is_bot=True,first_name='QA',username='fixture_qa_bot')
NODES=[dict(name=f'QA-{i:02}',type='trojan',server=f'node{i}.invalid',port=443,password='qa') for i in range(12)]

def inventory():
    sites,hashes={},{}
    for path in sorted(ROOT.glob('*.py')):
        if path.name.startswith(('test_','_patch')) or path.name=='patch_extract.py':continue
        raw=path.read_bytes();tree=ast.parse(raw);hashes[path.name]=hashlib.sha256(raw).hexdigest()
        parents={c:p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
        aliases={'InlineKeyboardButton'}|{a.asname for n in ast.walk(tree) if isinstance(n,ast.ImportFrom) for a in n.names if a.name=='InlineKeyboardButton' and a.asname}
        for n in ast.walk(tree):
            label,action=None,{}
            if isinstance(n,ast.Call) and ast.unparse(n.func).split('.')[-1] in aliases:
                kw={k.arg:k.value for k in n.keywords};label=n.args[0] if n.args else kw.get('text');action={k:v for k,v in kw.items() if k in FIELDS}
                if not action:action={'url':n.args[1]} if len(n.args)==2 else {'unresolved':n}
            elif isinstance(n,ast.Dict):
                kw={k.value:v for k,v in zip(n.keys,n.values) if isinstance(k,ast.Constant)}
                if 'text' in kw:label,action=kw['text'],{k:v for k,v in kw.items() if k in FIELDS}
            elif isinstance(n,ast.Constant) and isinstance(n.value,str):
                call=parents.get(parents.get(parents.get(n)))
                if isinstance(call,ast.Call) and ast.unparse(call.func).endswith('ReplyKeyboardMarkup'):label,action=n,{'reply_text':n}
            if not action:continue
            fn=n
            while fn in parents and not isinstance(fn,(ast.FunctionDef,ast.AsyncFunctionDef)):fn=parents[fn]
            for kind,v in action.items():
                key=f'{path.name}:{n.lineno}:{n.col_offset}:{kind}'
                sites[key]=dict(file=path.name,line=n.lineno,end=n.end_lineno,factory=getattr(fn,'name','<module>'),kind=kind,template=ast.unparse(v),literal=v.value if isinstance(v,ast.Constant) else None,label=ast.unparse(label) if label else '',samples=[],status='missing',reason='site not observed')
    return sites,hashes

def transport():
    from telegram.request import BaseRequest
    class Offline(BaseRequest):
        read_timeout=1.0
        def __init__(self):self.calls=[]
        async def initialize(self):pass
        async def shutdown(self):pass
        async def do_request(self,url,method,request_data=None,**kw):
            n=url.rsplit('/',1)[-1];p=dict(request_data.parameters) if request_data else {}
            if isinstance(p.get('reply_markup'),str):p['reply_markup']=json.loads(p['reply_markup'])
            self.calls.append((n,p))
            if n=='getMe':res=ME
            elif n in ('answerCallbackQuery','deleteMessage','sendChatAction'):res=True
            elif n.startswith(('send','editMessage')):res=dict(message_id=int(p.get('message_id',123)),date=1700000000,chat={'id':int(p.get('chat_id',ADMIN)),'type':'private'},text=p.get('text','QA'),**{'from':ME})
            else:raise RuntimeError('unmodelled Telegram method: '+n)
            return 200,json.dumps({'ok':True,'result':res}).encode()
    return Offline()

def update(data,kind,uid,i):
    user=dict(id=uid,is_bot=False,first_name='QA',username='qa_user',language_code='zh');msg={'message_id':i,'date':1700000000,'chat':{'id':uid,'type':'private'},'from':user,'text':data}
    if kind=='callback_data':
        msg.update({'from':ME,'text':'QA menu'});return dict(update_id=i,callback_query={'id':str(i),'from':user,'chat_instance':'qa','data':data,'message':msg})
    if data.startswith('/'):msg['entities']=[{'type':'bot_command','offset':0,'length':len(data.split()[0])}]
    return dict(update_id=i,message=msg)

async def seed(b):
    s=b.store;await s.init();sub=await s.add_sub(ADMIN,'QA-A','https://source.invalid/a');sid=sub['id']
    await s.update_sub(ADMIN,sid,nodes_json=json.dumps(NODES),manual_total=100,manual_expire=4102444800)
    await s.set_subscription_refresh(ADMIN,sid,True,120);rule=await s.add_subscription_rule(ADMIN,sid,'exclude','never-matches')
    await s.upsert_path_map(ADMIN,'QA-00','QA-MAPPED');mid=(await s.list_path_maps(ADMIN))[0]['id']
    other=await s.add_sub(ADMIN,'QA-Recycle','https://source.invalid/deleted');await s.delete_sub(ADMIN,other['id']);did=(await s.list_deleted(ADMIN))[0]['id']
    for i in (0,1):await s.add_temp(ADMIN,f'trojan://qa@node{i}.invalid:443#QA-{i:02}',f'QA-{i:02}')
    await b.ensure_collect_sub(ADMIN);code=await s.create_share(PENDING,'QA sender','QA-CONTENT',2,ADMIN)
    for user in (PENDING,APPROVED):await s.auth_request(user,'QA','tester')
    await s.auth_decide(APPROVED,True,ADMIN)
    dead=[dict(n,err='timeout') for n in NODES*3];await s.set_feature_setting(ADMIN,b._deadnodes_key(ADMIN),json.dumps(dict(ok=0,bad=len(dead),subs=1,groups=[dict(sub='QA-A',total=len(dead),dead=dead)])))
    return dict(sid=sid,rid=rule['id'],mid=mid,did=did,code=code,token=sub['token'])

def copy_db(a,b):
    # 2026-12-01：db.py 把库设成 journal_mode=WAL。若目标库还留着未 checkpoint 的
    # -wal，backup 覆盖主库后旧 WAL 会被回放，把刚写进去的状态整段盖掉/复活已删行。
    # 覆盖前先 checkpoint 再删掉 -wal/-shm，保证目标库从一份干净的主库文件开始。
    if Path(b).exists():
        with sqlite3.connect(b) as d:
            with suppress(Exception):d.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    for suffix in ('-wal','-shm'):
        p=Path(str(b)+suffix)
        if p.exists():p.unlink()
    with sqlite3.connect(a) as c,sqlite3.connect(b) as d:c.backup(d)
    with sqlite3.connect(b) as d:
        with suppress(Exception):d.execute('PRAGMA journal_mode=WAL')

def guard(root,events):
    def audit(e,a):
        if e in {'socket.connect','socket.bind','socket.getaddrinfo','socket.gethostbyname','socket.sendto','socket.sendmsg','subprocess.Popen','os.system','os.posix_spawn','os.fork','os.exec','os.spawn'} or (e=='sqlite3.connect' and not Path(a[0]).resolve().is_relative_to(root)):
            events.append(e);raise RuntimeError('offline boundary: '+e)
    sys.addaudithook(audit)

def snapshot(db):
    with sqlite3.connect(db) as c:
        c.row_factory=sqlite3.Row
        return {name:[dict(r) for r in c.execute('select * from '+name)] for name in ('subscriptions','feature_settings','subscription_rules','subscription_refresh','temp_nodes','auth_users','shares','short_links','deleted_subs','path_maps')}

def contracts(data,kind,uid,ud,before,after,calls):
    checks=[]
    def eq(what,want,got):checks.append(dict(check=what,expected=want,actual=got,ok=want==got))
    p=data.split(':');pre=':'.join(p[:2]);action=p[1] if len(p)>1 else '';methods=[n for n,_ in calls]
    txt='\n'.join(str(v.get('text','')) for _,v in calls)
    vals=[x['callback_data'] for _,payload in calls for row in (payload.get('reply_markup') or {}).get('inline_keyboard',[]) for x in row if 'callback_data' in x]
    def value(table,key,field,default=None,src=after):return next((r.get(field) for r in src[table] if all(r.get(k)==v for k,v in key.items())),default)
    def field(col,src=after):return value('subscriptions',{'id':int(p[2])},col,src=src)
    if kind!='callback_data':
        if any(n.startswith('send') for n in methods):eq('response for test actor',True,any(v.get('chat_id')==uid and bool(v.get('text') or n in ('sendPhoto','sendDocument')) for n,v in calls))
        return checks
    if data=='noop':eq('placeholder acknowledged',True,'answerCallbackQuery' in methods)
    elif data=='list:home':eq('main reply keyboard',True,any((v.get('reply_markup') or {}).get('keyboard') for _,v in calls))
    elif data in ('list:jump','path:add') or pre in ('sub:rename','sub:editurl','sub:setflow','sub:setexp'):eq('next input state',pre.replace(':','_'),ud.get('await'))
    elif pre in ('sub:mflow','sub:mexp'):eq('manual override',-1 if p[3]=='unlimited' else None,field('manual_total' if action=='mflow' else 'manual_expire'))
    elif pre in ('sub:del','cpdel:yes'):eq('subscription moved into recycle bin',True,field('id') is None and len(after['deleted_subs'])==1+len(before['deleted_subs']))
    elif pre=='sub:token':eq('new token',True,field('token') not in (None,field('token',before)))
    elif pre=='recycle:restore':eq('restored fixture subscription',True,any(x['name']=='QA-Recycle' for x in after['subscriptions']))
    elif pre=='path:delete':eq('map removed',0,len(after['path_maps']))
    elif pre in ('rule:clear','rule:del'):
        eq('target rules removed',0,sum(r['sub_id']==int(p[2]) for r in after['subscription_rules']));eq('other rules retained',[r for r in before['subscription_rules'] if r['sub_id']!=int(p[2])],[r for r in after['subscription_rules'] if r['sub_id']!=int(p[2])])
    elif pre=='rule:preview':
        eq('preview screen',True,'规则预览' in txt);eq('preview count',True,f"{len(json.loads(field('nodes_json') or '[]'))} 个节点" in txt)
    elif pre=='auth:st':eq('pending status screen',True,'等待管理员处理' in txt and 'auth:st' in vals)
    elif pre=='auth:re':eq('queue actions',True,f'auth:ok:{PENDING}' in vals and f'auth:rev:{APPROVED}' in vals)
    elif pre in ('upd:cancel','cpdel:no','upd:keepfailed'):
        eq('cancel/keep response',True,('保留' if pre=='upd:keepfailed' else '取消') in txt);eq('subscriptions unchanged',before['subscriptions'],after['subscriptions'])
    elif pre=='upd:delfailed':eq('doomed removed; other subs retained',[r['id'] for r in before['subscriptions'] if r['name']!='QA-doomed'],[r['id'] for r in after['subscriptions']]);eq('doomed row archived',True,any(r['name']=='QA-doomed' for r in after['deleted_subs']))
    elif pre in ('upd:deadnodes','deadnodes:rescan'):
        eq('scan totals',True,'失效 7 个' in txt and 'deadnodes:export' in vals);eq('new dead-node report persisted',True,after['feature_settings']!=before['feature_settings'])
    elif pre=='collect:list':eq('both fixture nodes listed',True,'node0.invalid:443' in txt and 'node1.invalid:443' in txt)
    elif pre in ('collect:clean','collect:dedup'):eq('remaining fixture rows',1 if action=='clean' else 2,len(after['temp_nodes']));eq('one deleted',len(before['temp_nodes'])-1,len(after['temp_nodes']))
    elif pre in ('collect:probe','sub:ping'):
        n=2 if pre=='collect:probe' or str(field('url')).startswith('collect:') else 12
        eq('latency fixture totals',True,f'成功 {n//2} / 失败 {n//2}' in txt)
    elif pre in ('sub:exit','sub:exittext'):eq('fixture exit table and retry',True,'192.0.2.2' in txt and f'sub:exit:{p[2]}:force' in vals)
    elif pre=='guard:resetip':eq('binding cleared','',value('feature_settings',{'user_id':uid,'key':'guard_ip_bind'},'value'))
    elif pre=='guard:log':eq('log panel',True,'最近访问' in txt and 'guard:panel' in vals)
    elif pre=='auto:panel':eq('interval persisted',int(p[2]),value('subscription_refresh',{'sub_id':1},'interval_minutes'))
    elif p[0]=='cnretest':eq('retired feature notice',True,'入口已关闭' in txt)
    elif p[0]=='cpshare':eq('fixture share link',True,'https://qa.invalid/sub/'+field('token')+('' if action=='smart' else '/'+action) in txt)
    elif p[0] in ('ad','anytls','route','cpsort'):
        k={'ad':'adblock','anytls':'anytls','route':'routing','cpsort':'sort_mode'}[p[0]];eq('saved '+k,p[-1],value('feature_settings',dict(user_id=uid,key=k),'value'))
    elif pre=='guard:toggle':eq('guard setting changed',True,before['feature_settings']!=after['feature_settings'])
    elif pre in ('sub:auto','auto:toggle'):
        k={'sub_id':int(p[2])};eq('refresh enabled',1-int(value('subscription_refresh',k,'enabled',0,before)),value('subscription_refresh',k,'enabled'))
    elif pre in ('auth:req','auth:ok','auth:no','auth:rev'):
        key={'user_id':uid if pre=='auth:req' else int(p[2])};eq('request status',{'req':'pending','ok':'approved','no':'rejected','rev':'revoked'}[action],value('auth_users',key,'status'))
    elif pre=='share:c':eq('claim count',1,value('shares',{'code':p[2]},'claimed_count'));eq('delivered fixture content',True,'QA-CONTENT' in txt)
    elif data=='collect:clear':eq('collection emptied',0,len(after['temp_nodes']))
    elif pre=='sub:refresh':
        if str(field('url')).startswith('http'):eq('refresh saved traffic',77,field('traffic_total'))
        else:eq('local refresh notice',True,'合集无需刷新' in txt);eq('collection unchanged',before['temp_nodes'],after['temp_nodes'])
    elif data=='upd:run':eq('generated document',True,'sendDocument' in methods)
    elif data in ('fmt:all','deadnodes:export'):eq('document sent',True,'sendDocument' in methods)
    elif pre in ('sub:pick','sub:shortpick','collect:fmt','agg:fmt','fmt:c') and 'platform' not in p:
        new=[r for r in after['short_links'] if r not in before['short_links']];eq('new local short link',1,len(new));
        if new:eq('returned generated short code',True,('/s/'+new[0]['code']) in json.dumps(calls,default=str))
    elif pre in ('sub:open','sub:tokenask','sub:delask','sub:back','list:updateall','list:page','rule:open','auto:openpanel','guard:panel','fmt:home','collect:home','deadnodes:page','sub:vn'):
        k={'sub:open':'sub:refresh:','sub:tokenask':'sub:token:','sub:delask':'sub:del:','sub:back':'sub:open:','list:page':'sub:open:','list:updateall':'upd:run','rule:open':'rule:clear:','auto:openpanel':'auto:toggle:','guard:panel':'guard:toggle:','fmt:home':'fmt:all','collect:home':'collect:pick','deadnodes:page':'deadnodes:export','sub:vn':'sub:open:'}[pre];eq('returned keyboard contains '+k,True,any(v.startswith(k) for v in vals))
    elif any(x in data for x in (':platform:',)) or pre in ('sub:fmt','sub:short','agg:home','collect:pick'):
        eq('returned format choices',True,any(v.split(':')[-1] in ('smart','clash','clashmeta','base64','mihomo','singbox') or ':platform:' in v for v in vals) if ':platform:' not in data else len(vals)>=2)
    return checks

def instrument(src,dest,sites):
    # Wrap expression evaluation in the temporary copy, not product source. Preserve
    # original line numbers via compile(AST); track exact site even for identical IDs.
    import builtins, importlib.abc, importlib.util
    byfile=defaultdict(dict)
    for key,row in sites.items():byfile[row['file']].setdefault((row['line'],int(key.split(':')[-2])),{})[row['kind']]=key
    class Loader(importlib.abc.MetaPathFinder,importlib.abc.Loader):
        def find_spec(self,fullname,path,target=None):
            f=dest/(fullname+'.py');return importlib.util.spec_from_loader(fullname,self,origin=str(f)) if f.is_file() else None
        def create_module(self,spec):return None
        def exec_module(self,module):
            f=dest/(module.__name__+'.py');module.__file__=str(f);tree=ast.parse(f.read_bytes());index=byfile[f.name]
            def wrap(v,key):return ast.copy_location(ast.Call(func=ast.Name(id='_qa_observe',ctx=ast.Load()),args=[ast.Constant(key),v],keywords=[]),v)
            for n in list(ast.walk(tree)):
                entries=index.get((getattr(n,'lineno',None),getattr(n,'col_offset',None)),{})
                if isinstance(n,ast.Call):
                    for kw in n.keywords:
                        if kw.arg in entries:kw.value=wrap(kw.value,entries[kw.arg])
                if isinstance(n,ast.Dict):
                    for i,k in enumerate(n.keys):
                        if isinstance(k,ast.Constant) and k.value in entries:n.values[i]=wrap(n.values[i],entries[k.value])
            exec(compile(ast.fix_missing_locations(tree),str(f),'exec'),module.__dict__)
    observed=defaultdict(set)
    def observe(key,v):
        val=v.to_dict() if hasattr(v,'to_dict') else v
        observed[key].add(json.dumps(val,ensure_ascii=False,sort_keys=True));return v
    builtins._qa_observe=observe;sys.meta_path.insert(0,Loader());return observed

async def run(report,work):
    sites=report['sites'];db=work/'qa.db';base=work/'seed.db';dest=work/'app';dest.mkdir()
    for f in report['hashes']:shutil.copyfile(ROOT/f,dest/f)
    os.chdir(work);keep={k:v for k,v in os.environ.items() if k.upper() in ('SYSTEMROOT','WINDIR','PATH','LANG','LC_ALL','TMP','TEMP','TMPDIR')};os.environ.clear();os.environ.update(keep)
    os.environ.update(BOT_TOKEN='710000:offline-qa',BOT_USERNAME=ME['username'],DB_PATH=str(db),DATA_DIR=str(work),ALLOWED_USER_IDS=str(ADMIN),ADMIN_IDS=str(ADMIN),PUBLIC_BASE_URL='https://qa.invalid',SUBSTORE_ENGINE_FMT='0',PROBE_OFFLINE='1')
    guard(work,report['blocked_io']);sys.path.insert(0,str(dest));obs=instrument(ROOT,dest,sites)
    import telegram, bot as b
    from telegram.ext import Application, ApplicationBuilder
    if Path(b.store.path).resolve()!=db:raise RuntimeError('unexpected store path')
    req=transport();builder=ApplicationBuilder().request(req).get_updates_request(transport()).job_queue(None)
    with patch.object(Application,'builder',return_value=builder):app=b.build_app()
    report['ptb']=telegram.__version__;errors=[];trace=[]
    for group,hs in app.handlers.items():
        for h in hs:
            orig=h.callback
            async def traced(u,c,orig=orig,g=group):
                trace.append(f'{g}:{orig.__module__}.{orig.__name__}');return await orig(u,c)
            h.callback=traced
    for cb in list(app.error_handlers):app.remove_error_handler(cb)
    async def err(u,c):errors.append(repr(c.error))
    app.add_error_handler(err)
    async def latency(nodes,**kw):return [b.ProbeResult(n['name'],n['type'],n['server'],n['port'],i%2==0,12 if i%2==0 else None,'timeout' if i%2 else '') for i,n in enumerate(nodes)]
    async def fetch(url,*a,**kw):
        if not url.startswith('https://source.invalid/'):raise ValueError('unmodelled fixture source')
        return NODES,{'traffic_total':77},None
    async def exitprobe(label,nodes,*a):return {'rows':[{'node':n,'eIp':'192.0.2.1','xIp':'192.0.2.2'} for n in nodes],'stat':{'direct':len(nodes)}}
    async def rich(bot,chat,mid,html,kb):req.calls.append(('sendRichMessage',dict(chat_id=chat,text=html,reply_markup=kb)));return True
    b.fetch_subscription=fetch;b.run_latency_test=latency;b.EP.run_exit_probe=exitprobe;b.SPR.available=lambda:False;b.PR.send_rich=rich
    # 2026-12-01：下面 run() 会 os.environ.clear() 再把白名单键放回去 —— 上面刚设的
    # PROBE_OFFLINE 因此被清掉，bot._fetch_sub_text 的离线短路失效，聚合/手动流量/规则预览
    # 这些回调都会去抓 https://qa.invalid 被 guard 拦成 blocked external operation。
    # 直接替换取正文函数，不再依赖环境变量。
    async def _nofetch(sub,*a,**kw):return ''
    b._fetch_sub_text=_nofetch
    results={};client=report['client_actions'];emitted=defaultdict(set);queue=deque();seen=set()
    def add(kind,v):
        if (kind,v) not in seen:seen.add((kind,v));queue.append((kind,v))
    try:
        ids=await seed(b);await b.store.close();copy_db(db,base)
        for row in sites.values():
            if row['kind'] in ('reply_text','callback_data') and isinstance(row['literal'],str):add(row['kind'],row['literal'])
        for cmd in ('/start','/sort','/share QA-A','/del QA-A','/path','/undo','/anytls','/rule 1','/auth'):add('command',cmd)
        s,r,m,d,code=(ids[k] for k in ('sid','rid','mid','did','code'))
        for val in (f'sub:open:{s}:0',f'rule:open:{s}',f'rule:del:{s}:{r}',f'path:delete:{m}',f'recycle:restore:{d}',f'share:c:{code}',f'auth:ok:{PENDING}',f'auth:no:{PENDING}',f'auth:rev:{APPROVED}','ad:toggle:off','route:toggle:off','anytls:toggle:keep','agg:home','collect:home','fmt:home','deadnodes:page:0',f'cnretest:cancel:{s}',f'sub:exittext:{s}',f'sub:auto:{s}',f'sub:exit:{s}:force',f'cpdel:yes:{s}',f'sub:delask:{s}:0',f'sub:tokenask:{s}:0',f'sub:fmt:{s}',f'sub:short:{s}',f'sub:vn:{s}:0:1'):add('callback_data',val)
        async with app:
            while queue and len(results)<2000:
                kind,data=queue.popleft();key=kind+' '+data;uid=GUEST if data=='auth:req' else PENDING if data=='auth:st' else ADMIN
                await b.store.close();copy_db(base,db);app.drop_user_data(uid);app.drop_chat_data(uid);b._LAST_PROBE.clear();b._EXIT_CACHE.clear()
                # Recreate the prerequisite state of dynamic buttons discovered after a
                # different case (e.g. approval button emitted by a brand-new request).
                if data.startswith(('auth:ok:','auth:no:')):await b.store.auth_request(int(data.split(':')[-1]),'QA pending','tester')
                if data.startswith('auth:rev:'):
                    target=int(data.split(':')[-1]);await b.store.auth_request(target,'QA approved','tester');await b.store.auth_decide(target,True,ADMIN)
                if data=='guard:resetip':await b.store.set_feature_setting(uid,'guard_ip_bind','192.0.2.17')
                if data=='collect:dedup':await b.store.add_temp(uid,'trojan://qa@node0.invalid:443#QA-copy','QA-copy')
                if data=='upd:delfailed':
                    doomed=await b.store.add_sub(uid,'QA-doomed','https://source.invalid/expired');await b.store.update_sub(uid,doomed['id'],last_error='HTTP 404',fail_streak=5,nodes_json='[]')
                if data=='collect:clean':
                    sub=await b.ensure_collect_sub(uid);nodes=await b.nodes_for_probe(uid,sub);b._remember_probe(sub,await latency(nodes))
                if data.startswith('sub:exittext:'):b._exit_cache_remember(int(data.split(':')[2]),'QA-A',await exitprobe('QA-A',NODES))
                req.calls.clear();errors.clear();trace.clear();obs.clear();i=len(results)+1;blocked=len(report['blocked_io']);before=snapshot(db)
                case=results[key]=dict(kind=kind,data=data,uid=uid,status='missing',checks=[])
                try:
                    u=telegram.Update.de_json(update(data,kind,uid,i),app.bot);await asyncio.wait_for(app.process_update(u),20)
                    case['checks']=contracts(data,kind,uid,app.user_data.get(uid,{}),before,snapshot(db),req.calls)
                    for n,payload in req.calls:
                        kb=payload.get('reply_markup') or {}
                        for row in kb.get('inline_keyboard',[]):
                            for item in row:
                                for t in FIELDS & item.keys():
                                    v=item[t];sv=json.dumps(v,ensure_ascii=False,sort_keys=True)
                                    for site,values in obs.items():
                                        if sites[site]['kind']==t and sv in values:emitted[site].add(sv)
                                    if t=='callback_data':add(t,v)
                                    else:
                                        ck=t+' '+sv;ok=(bool(urlsplit(v).netloc) and urlsplit(v).scheme in ('https','http','tg')) if t=='url' else (bool(v.get('text')) and len(v['text'])<=256) if t=='copy_text' else None
                                        client[ck]=dict(kind=t,value=v,from_case=key,status='missing' if ok is None else 'passed' if ok else 'failed',scope='payload shape only; not clicked')
                        for row in kb.get('keyboard',[]):
                            for item in row:
                                label=item['text'] if isinstance(item,dict) else item;add('reply_text',label)
                                for sk,site in sites.items():
                                    if site['kind']=='reply_text' and site['literal']==label:emitted[sk].add(json.dumps(label,ensure_ascii=False))
                    if not trace:errors.append('no registered handler fired')
                    if any('操作失败' in str(p.get('text','')) for _,p in req.calls):errors.append('generic error response')
                    if len(report['blocked_io'])!=blocked:errors.append('blocked external operation')
                    if errors or any(not c['ok'] for c in case['checks']):case['status']='failed'
                    elif case['checks']:case['status']='passed'
                    else:case['reason']='dispatched; missing specific behavior assertion'
                except Exception as exc:case['status']='failed';errors.append(repr(exc))
                case.update(handlers=list(trace),errors=list(errors),responses=[dict(method=n,chat=p.get('chat_id'),text=str(p.get('text',''))[:500],keyboard=p.get('reply_markup')) for n,p in req.calls]);report['cases'][key]=case
        report['queue_remaining']=len(queue)
    finally:
        await b.store.close()
        for k,row in sites.items():
            statuses=[]
            for sv in sorted(emitted[k]):
                val=json.loads(sv);row['samples'].append(val);typ=row['kind'];statuses.append((results.get(typ+' '+val,{}) if typ in ('callback_data','reply_text') else client.get(typ+' '+sv,{})).get('status','missing'))
            if statuses:row.update(status='failed' if 'failed' in statuses else 'missing' if 'missing' in statuses else 'passed',reason='generated sample(s): see per-action results')

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--out',type=Path,default=Path(os.getenv('OUT_DIR','qa-evidence')));ap.add_argument('--inventory-only',action='store_true');args=ap.parse_args();out=args.out.resolve();out.mkdir(parents=True,exist_ok=True)
    sites,hashes=inventory();report=dict(sites=sites,hashes=hashes,cases={},client_actions={},blocked_io=[],scope='Python top-level bot modules; one fixture per distinct payload. Site requires constructed+emitted button. URL/copy are structural only.')
    if not args.inventory_only:
        orig=Path.cwd()
        with tempfile.TemporaryDirectory(prefix='button-sweep-') as tmp:
            try:asyncio.run(run(report,Path(tmp).resolve()))
            except Exception:report['setup_error']=traceback.format_exc()
            finally:os.chdir(orig)
    report['summary']={k:dict(Counter(r['status'] for r in rs.values())) for k,rs in [('sites',sites),('cases',report['cases']),('client_actions',report['client_actions'])]};report['site_kinds']=dict(Counter(r['kind'] for r in sites.values()))
    dest=out/'qa_buttons.json';dest.write_text(json.dumps(report,indent=2,ensure_ascii=False,default=str),encoding='utf-8');print(dest,report['summary']);print(report.get('setup_error',''));return 1 if any('failed' in v for v in report['summary'].values()) else 2 if 'setup_error' in report or any('missing' in v for v in report['summary'].values()) else 0

if __name__=='__main__':raise SystemExit(main())
