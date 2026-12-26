"""Driver diagnostics and optional MCP stdio client for the authenticated local API."""
from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import sys
from urllib.parse import quote


def tool(name, description, required=(), **fields):
    return dict(name=name,description=description,inputSchema=dict(type='object',properties=fields,
                required=list(required),additionalProperties=False))


TEXT = {'type':'string','minLength':1}
TOOLS = [
    tool('bridge_health','Check Task driver readiness and native fallback.'),
    tool('bridge_list_models','List available Task models and effort levels.'),
    tool('bridge_submit_task','Submit a text Task. Named bindings use Gemini Desktop.', ['message'],
         message=TEXT,model=TEXT,effort=TEXT,binding_id=TEXT,idempotency_key=TEXT,mode={'const':'task'}),
    tool('bridge_get_result','Read a turn belonging to this API client.', ['task_id'],task_id=TEXT),
    tool('bridge_list_conversations','List named bindings used by this MCP process.',
         limit={'type':'integer','minimum':1,'maximum':100}),
]


class Client:
    def __init__(self, port, key):
        self.port, self.key = port, key
        self.bindings = {}

    def request(self, path, body=None, key=None):
        conn = http.client.HTTPConnection('127.0.0.1',self.port,timeout=310)
        try:
            headers = {'Content-Type':'application/json','Authorization':'Bearer '+self.key}
            if key:
                headers['Idempotency-Key'] = key
            conn.request('GET' if body is None else 'POST',path,None if body is None else json.dumps(body),headers)
            with conn.getresponse() as resp:
                result = json.loads(resp.read())
                if resp.status>=400 and not (path=='/ready' and 'ready' in result):
                    raise ValueError('Bridge HTTP %d (%s)'%(resp.status,result.get('error',{}).get('code','error')))
                if resp.getheader('X-Bridge-Driver'):
                    result['driver'] = resp.getheader('X-Bridge-Driver')
                return result
        finally:
            conn.close()

    def call(self, name, args):
        spec = next((t['inputSchema'] for t in TOOLS if t['name']==name),None)
        if (not spec or not isinstance(args,dict) or args.keys()-spec['properties'].keys()
                or not set(spec['required'])<=args.keys() or args.get('mode','task')!='task'):
            raise ValueError('Invalid Task tool or parameters')
        for field,value in args.items():
            if field=='limit':
                if type(value)!=int or not 1<=value<=100:
                    raise ValueError('Invalid limit')
            elif not isinstance(value,str) or not value.strip():
                raise ValueError('Expected a non-empty string')
        if name=='bridge_health':
            return self.request('/ready')
        if name=='bridge_list_models':
            return {'models':self.request('/v1/models')['data']}
        if name=='bridge_get_result':
            return self.request('/v1/turns/'+quote(args['task_id'],safe=''))
        if name=='bridge_list_conversations':
            return {'conversations':list(self.bindings.values())[::-1][:args.get('limit',20)]}
        binding = args.get('binding_id')
        body = dict(messages=[dict(role='user',content=args['message'])],model=args.get('model'),
                    session_id=binding,effort=args.get('effort'))
        if binding:
            result = self.request('/v1/turns',body,args.get('idempotency_key'))
            result['task_id'] = result['turn_id']
            self.bindings.pop(binding,None)
            self.bindings[binding] = dict(binding_id=binding,task_id=result['turn_id'])
            if len(self.bindings)>100:
                self.bindings.pop(next(iter(self.bindings)))
            return result
        result = self.request('/v1/chat/completions',body,args.get('idempotency_key'))
        return dict(task_id=result['id'],status='completed',driver=result.get('driver'),
                    reply=result['choices'][0]['message']['content'],model=result['model'])

    def rpc(self, request):
        if not isinstance(request,dict):
            raise ValueError('Invalid JSON-RPC request')
        if 'id' not in request:
            return None
        method = request.get('method')
        if method=='initialize':
            result = dict(protocolVersion='2025-03-26',capabilities={'tools':{}},
                          serverInfo=dict(name='gemini-bridge',version='0.3.0'))
        elif method=='ping':
            result = {}
        elif method=='tools/list':
            result = {'tools':TOOLS}
        elif method=='tools/call':
            params = request.get('params') or {}
            try:
                value = self.call(params.get('name'),params.get('arguments',{}))
                result = dict(content=[dict(type='text',text=json.dumps(value,ensure_ascii=False))],structuredContent=value)
            except (ValueError,OSError,http.client.HTTPException,TypeError,AttributeError,KeyError) as exc:
                result = dict(isError=True,content=[dict(type='text',text=str(exc) if type(exc)==ValueError else 'Bridge request failed')])
        else:
            return dict(jsonrpc='2.0',id=request['id'],error=dict(code=-32601,message='Unknown method'))
        return dict(jsonrpc='2.0',id=request['id'],result=result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=('models','doctor','mcp'))
    opts = parser.parse_args()
    root = Path.home()/'Library/Application Support/Gemini Desktop Bridge/api-v3'
    token = os.environ.get('GEMINI_BRIDGE_API_KEY')
    if not token:
        parser.error('Set GEMINI_BRIDGE_API_KEY to an existing local Task client key.')
    client = Client(json.loads((root/'config.json').read_text()).get('port',8787),token)
    if opts.command!='mcp':
        data = client.call('bridge_health' if opts.command=='doctor' else 'bridge_list_models',{})
        print(json.dumps(data,ensure_ascii=False))
        return 1 if data.get('ready') is False else 0
    for line in sys.stdin:
        try:
            reply = client.rpc(json.loads(line))
        except ValueError:
            reply = dict(jsonrpc='2.0',id=None,error=dict(code=-32700,message='Invalid JSON'))
        if reply is not None:
            print(json.dumps(reply,ensure_ascii=False),flush=True)
    return 0


if __name__=='__main__':
    sys.exit(main())
