import asyncio
import concurrent.futures
import json
import logging
import re
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
import gc
import torch
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse, JSONResponse
from exllamav3 import Job
from agent_runtime import load_agent, ArgmaxSampler, TopPSampler

MODEL = 'inkling-2-mini'
PROFILES = {'inkling-2-mini-96k': (98304,4,3,16384), MODEL: (32768,6,6,8192), 'inkling-2-mini-128k': (131072,3,2,32768)}
active_profile = None
EFFORTS = 'none minimal low medium high xhigh max'.split()
KEY = Path('agent.key').read_text().strip()
last_use = time.monotonic()
def release_idle():
    global runtime
    if runtime is not None and time.monotonic()-last_use >= 600:
        runtime = None
        gc.collect()
        torch.cuda.empty_cache()
        log.info('Model unloaded after 10 minutes idle')

@asynccontextmanager
async def lifespan(app):
    async def sweep():
        while True:
            await asyncio.sleep(60)
            await asyncio.get_running_loop().run_in_executor(worker,release_idle)
    sweeper = asyncio.create_task(sweep())
    try:
        yield
    finally:
        sweeper.cancel()

app = FastAPI(lifespan=lifespan,docs_url=None, redoc_url=None, openapi_url=None)
worker = concurrent.futures.ThreadPoolExecutor(max_workers=1)
runtime = None
log = logging.getLogger('uvicorn.error')
END = '<|end_message|>'
HEADER = re.compile(r'<\|message_model\|>([^<]*)<\|content_(text|thinking|invoke_tool_json)\|>')

def auth(request):
    if not secrets.compare_digest(request.headers.get('authorization', '').encode(), ('Bearer '+KEY).encode()):
        raise HTTPException(401, 'Bearer token required')

@app.get('/v1/models')
def models(request: Request):
    auth(request)
    return {'object':'list','data':[{'id':name,'object':'model','created':0,'owned_by':'local'} for name in PROFILES]}

def parse(pending, state, names, emit, final=False):
    while pending:
        if not state['kind']:
            header = HEADER.search(pending)
            if not header:
                break
            state.update(kind=header[2], name=header[1])
            pending = pending[header.end():]
        pos = pending.find(END)
        if state['kind'] == 'invoke_tool_json':
            if pos < 0:
                break
            call = json.loads(pending[:pos])
            name = call.get('name',state['name'])
            args = call.get('args',call.get('arguments',{}))
            if name not in names or not isinstance(args,dict):
                raise ValueError('Invalid tool call')
            emit({'tool_calls':[{'index':state['count'],'id':'call_'+uuid.uuid4().hex[:16],'type':'function','function':{'name':name,'arguments':json.dumps(args,ensure_ascii=False)}}]})
            state['count'] += 1
        else:
            n = pos if pos >= 0 else len(pending)
            if pos < 0 and not final:
                for k in range(min(n,len(END)-1),0,-1):
                    if pending.endswith(END[:k]):
                        n -= k
                        break
            if n:
                emit({'content' if state['kind']=='text' else 'reasoning_content':pending[:n]})
            if pos < 0:
                return pending[n:]
        pending = pending[pos+len(END):]
        state['kind'] = ''
    return pending

@torch.inference_mode()
def infer(body, effort, send, cancel):
    global runtime,last_use,active_profile
    last_use=time.monotonic()
    if cancel.is_set(): return
    profile = body['model']
    context,k_bits,v_bits,max_output = PROFILES[profile]
    usable = context - 128
    if runtime is not None and active_profile != profile:
        runtime = None
        gc.collect()
        torch.cuda.empty_cache()
    if runtime is None:
        runtime = load_agent(context,k_bits,v_bits,shared=(profile != MODEL))
        active_profile = profile
    g,tok,tpl = runtime
    tpl.environment.filters['tojson'] = lambda obj, **kw: json.dumps(obj,ensure_ascii=False,**kw)
    def invalid(message): raise ValueError(message)
    tpl.environment.globals['raise_exception'] = invalid
    messages = body['messages']
    for m in messages:
        if m['role']=='developer': m['role']='system'
        for call in m.get('tool_calls') or []:
            f=call['function']
            if isinstance(f.get('arguments'),str): f['arguments']=json.loads(f['arguments'])
    tools = body.get('tools') or []
    names = {v['function']['name'] for v in tools}
    prompt = tpl.render(messages=messages,tools=tools,reasoning_effort=effort)
    ids = tok.encode(prompt,encode_special_tokens=True)
    n = ids.shape[-1]
    if Path('measure-prompt').is_file():
        system = [m for m in messages if m['role']=='system']
        def length(text):
            return tok.encode(text,encode_special_tokens=True).shape[-1]
        system_size = length(tpl.render(messages=system,tools=[],reasoning_effort=effort))
        fixed = length(tpl.render(messages=system,tools=tools,reasoning_effort=effort))
        log.info('context system=%d tools=%d conversation=%d total=%d tool_count=%d',system_size,fixed-system_size,n-fixed,n,len(tools))
    limit = int(body.get('max_completion_tokens') or body.get('max_tokens') or max_output)
    if not 1 <= limit <= max_output:
        raise ValueError(f"Requested output must be between 1 and {max_output} tokens")
    if n >= usable:
        raise ValueError(f'Prompt ({n}) plus output ({limit}) must fit {usable} tokens, with at most {max_output} output')
    limit = min(limit,usable-n)
    temperature = float(body.get('temperature',0.6))
    sampler = TopPSampler(temperature=temperature,top_p=float(body.get('top_p',0.95))) if temperature > 0 else ArgmaxSampler()
    job = Job(input_ids=ids,max_new_tokens=limit,sampler=sampler,stop_conditions=[200006],decode_special_tokens=True)
    state = dict(kind='',name='',count=0)
    pending = ''
    g.enqueue(job)
    send('ready',None)
    try:
        while g.num_remaining_jobs() and not cancel.is_set():
            for event in g.iterate():
                eos = event.get('eos',False)
                pending = parse(pending+event.get('text',''),state,names,lambda delta:send('delta',delta),eos)
                if eos:
                    out = event['new_tokens']
                    finish = 'length' if event['eos_reason']=='max_new_tokens' else ('tool_calls' if state['count'] else 'stop')
                    log.info('effort=%s prompt=%d output=%d tool_calls=%d draft_accepted=%s prefill=%.2fs decode=%.2fs',effort,n,out,state['count'],event.get('accepted_draft_tokens'),event['time_prefill'],event['time_generate'])
                    send('end',(finish,{'prompt_tokens':n,'completion_tokens':out,'total_tokens':n+out}))
    finally:
        if g.num_remaining_jobs(): g.cancel(job)
        last_use=time.monotonic()

@app.post('/v1/chat/completions')
async def chat(request: Request):
    auth(request)
    body = await request.json()
    if body.get('model') not in PROFILES: raise HTTPException(404,'Unknown model')
    effort = request.headers.get('x-inkling-effort') or body.get('reasoning_effort') or 'medium'
    if effort not in EFFORTS: raise HTTPException(400,'Unknown effort')
    loop = asyncio.get_running_loop()
    q = asyncio.Queue()
    cancel = threading.Event()
    def send(kind,value): loop.call_soon_threadsafe(q.put_nowait,(kind,value))
    def run():
        try: infer(body,effort,send,cancel)
        except Exception as e:
            log.exception('Inference failed')
            send('error',str(e))
    task = loop.run_in_executor(worker,run)
    ident,created='chatcmpl-'+uuid.uuid4().hex,int(time.time())
    base=dict(id=ident,created=created,model=body['model'])
    try:
        while not task.done() or not q.empty():
            try: kind,value=await asyncio.wait_for(q.get(),2)
            except asyncio.TimeoutError:
                if await request.is_disconnected(): raise HTTPException(499,'Disconnected')
                continue
            if kind=='error':
                if value.startswith('Prompt ('):
                    return JSONResponse(status_code=400,content={'error':{'message':'Maximum context length exceeded. '+value,'type':'invalid_request_error','code':'context_length_exceeded'}})
                raise HTTPException(400,value)
            if kind=='ready': break
    except BaseException:
        cancel.set()
        raise
    async def events():
        try:
            yield 'delta',{'role':'assistant'}
            while True:
                try: item=await asyncio.wait_for(q.get(),5)
                except asyncio.TimeoutError:
                    yield 'ping',None
                    continue
                yield item
                if item[0] in ('end','error'): break
        finally: cancel.set()
    if body.get('stream'):
        async def stream():
            async for kind,value in events():
                if kind=='ping':
                    yield ': ping\n\n'
                    continue
                if kind=='error': packet={'error':{'message':value,'type':'inference_error'}}
                else:
                    done=kind=='end'
                    packet=dict(**base,object='chat.completion.chunk',choices=[dict(index=0,delta={} if done else value,finish_reason=value[0] if done else None)])
                    if done: packet['usage']=value[1]
                yield 'data: '+json.dumps(packet,ensure_ascii=False)+'\n\n'
            yield 'data: [DONE]\n\n'
        return StreamingResponse(stream(),media_type='text/event-stream')
    message={'role':'assistant','content':''}
    async for kind,value in events():
        if kind=='error': raise HTTPException(500,value)
        if kind=='delta':
            for field,part in value.items():
                if field=='tool_calls':
                    for c in part: c.pop('index',None)
                    message.setdefault(field,[]).extend(part)
                elif field!='role': message[field]=message.get(field,'')+part
        if kind=='end':
            return dict(**base,object='chat.completion',choices=[dict(index=0,message=message,finish_reason=value[0])],usage=value[1])
