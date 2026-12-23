"""Image service integration against HTTP fixtures; no live credentials or billable calls."""
import base64
import json
import struct
import zlib
from http.server import BaseHTTPRequestHandler


def solid_png(width=128, height=64, color=b'\xff\0\0', rest=None):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    raw = (b'\0' + color + (rest or color) * (width-1)) * height
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6 if len(color)==4 else 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')

def rgba_png_pixels(encoded):
    data=base64.b64decode(encoded);offset=8;compressed=b''
    while offset<len(data):
        length=struct.unpack('>I',data[offset:offset+4])[0];kind=data[offset+4:offset+8];chunk=data[offset+8:offset+8+length];offset+=12+length
        if kind==b'IHDR':width,height,depth,typ,*_=struct.unpack('>IIBBBBB',chunk);assert (depth,typ)==(8,6)
        if kind==b'IDAT':compressed+=chunk
    raw=zlib.decompress(compressed);stride=width*4;previous=[0]*stride;rows=[]
    for y in range(height):
        f=raw[y*(stride+1)];row=list(raw[y*(stride+1)+1:(y+1)*(stride+1)])
        for x in range(stride):
            a=row[x-4] if x>=4 else 0;b=previous[x];c=previous[x-4] if x>=4 else 0
            p=a+b-c;dist=[abs(p-a),abs(p-b),abs(p-c)];paeth=[a,b,c][dist.index(min(dist))]
            row[x]=(row[x]+[0,a,b,(a+b)//2,paeth][f])%256
        rows.append(row);previous=row
    return width,height,rows

PNG = solid_png()
B64 = base64.b64encode(PNG).decode()

class ImageUpstream(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def reply(self, value, status=200):
        data=json.dumps(value).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    def do_GET(self):
        self.server.seen.append(('GET',self.path,dict(self.headers),None))
        base=f'http://127.0.0.1:{self.server.server_port}'
        if self.path.startswith('/wan-asset/'):
            data=solid_png(color=bytes([int(self.path.rsplit('/',1)[1]),80,120]))
            self.send_response(200);self.send_header('Content-Type','image/png');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        elif self.path=='/asset':
            self.send_response(200);self.send_header('Content-Type','image/png');self.send_header('Content-Length',str(len(PNG)));self.end_headers();self.wfile.write(PNG)
        elif '/bfl/' in self.path:
            failures=getattr(self.server,'bfl_query_failures',[])
            if failures:
                status=failures.pop(0)
                if status==0:
                    self.close_connection=True;return
                self.reply({'error':'synthetic query interruption'},status);return
            self.reply({'status':'Ready','result':{'sample':base+'/asset'}})
        elif '/fal/' in self.path and self.path.endswith('/status'):self.reply({'status':'COMPLETED','response_url':base+'/fal/result'})
        elif '/fal/' in self.path:self.reply({'images':[{'url':base+'/asset'}]})
        else:self.reply({'status':'succeeded','output':[base+'/asset']})
    def do_POST(self):
        raw=self.rfile.read(int(self.headers.get('Content-Length',0)))
        body=None if 'multipart' in self.headers.get('Content-Type','') else json.loads(raw)
        self.server.seen.append(('POST',self.path,dict(self.headers),body or raw.decode(errors='replace')))
        base=f'http://127.0.0.1:{self.server.server_port}'
        if isinstance(body,dict) and body.get('model')=='rejected-image-alias':
            self.reply({'error':{'message':'model unavailable for this account'}},400);return
        if self.path=='/driver':
            done=any(m.get('role')=='tool' for m in body['messages'])
            message={'role':'assistant','content':'done'} if done else {'role':'assistant','content':None,'tool_calls':[{'id':'image-call','type':'function','function':{'name':'image_generate','arguments':json.dumps({'prompt':'a direct tool image','provider':'openai_images'})}}]}
            self.reply({'id':'mock','object':'chat.completion','created':1,'model':'driver','choices':[{'index':0,'message':message,'finish_reason':'stop' if done else 'tool_calls'}],'usage':{'prompt_tokens':1,'completion_tokens':1,'total_tokens':2}})
        elif self.path.startswith('/fail/'):self.reply({'error':{'message':'deliberate failure'}},502)
        elif self.path.startswith('/gemini/'):self.reply({'candidates':[{'content':{'parts':[{'thought':True,'inlineData':{'mimeType':'image/png','data':'intermediate-not-final'}},{'inlineData':{'mimeType':'image/png','data':B64}}]}}]})
        elif self.path.startswith('/interactions/'):
            if body.get('model')=='gemini-nano-banana-3' and body['input'][0]['text']=='zero-tier':
                self.reply({'error':{'code':'too_many_requests','message':'Rate limit exceeded for model gemini-nano-banana-3 (limit: 0 input tokens per minute on Free Tier). sensitive mock upstream detail'}},429);return
            if body.get('model')=='throttled-interactions':
                self.reply({'error':{'code':'too_many_requests','message':'sensitive mock upstream detail'}},429);return
            if body.get('model')=='invalid-interactions':
                self.reply({'error':{'code':'invalid_request','message':'sensitive mock upstream detail'}},400);return
            if body.get('model')=='rejected-interactions':
                self.reply({'error':{'status':'INVALID_ARGUMENT','message':'sensitive mock upstream detail'}},400);return
            if body.get('model')=='uncertain-interactions':
                self.reply({'error':{'status':'INTERNAL'}},500);return
            references=[item for item in body['input'] if item['type']=='image']
            if not references:
                self.reply({'outputs':[{'type':'image','mime_type':'image/png','data':B64}]})
            else:
                value={'steps':[{'type':'user_input','content':[{'type':'image','data':'input-is-not-output'}]},
                    {'type':'tool_result','content':[{'type':'image','data':'tool-is-not-output'}]},
                    {'type':'model_output','content':[{'type':'image','mime_type':'image/png','data':B64}]}]}
                if len(references)==14:value['output_image']={'data':B64,'mime_type':'image/png'}
                self.reply(value)
        elif self.path.startswith('/runninghub_images/'):
            if self.path.endswith('/media/upload/binary'):
                if getattr(self.server,'rh_upload_failure',False):
                    self.reply({'code':500,'message':'synthetic upload failure'});return
                self.server.rh_uploads=getattr(self.server,'rh_uploads',[])+[raw]
                self.reply({'code':200,'data':{'download_url':'https://example.com/uploaded-'+str(len(self.server.rh_uploads))+'.png'}})
            elif self.path.endswith('/query'):
                if getattr(self.server,'rh_query_failures',0):
                    self.server.rh_query_failures-=1
                    self.reply({'error':'synthetic status failure'},503);return
                if getattr(self.server,'rh_failed',False):
                    self.reply({'status':'FAILED','errorMessage':'synthetic task failure'});return
                self.reply({'status':'SUCCESS','results':[{'url':base+'/must-not-download-video','outputType':'mp4'},{'url':base+'/asset','outputType':'png'}]})
            else:self.reply({'taskId':'rh-image-task','status':'RUNNING'})
        elif self.path.startswith('/bfl/'):self.reply({'id':'job','polling_url':base+'/bfl/result'})
        elif self.path.startswith('/evil/'):self.reply({'id':'job','polling_url':'http://localhost:1/steal'})
        elif self.path.startswith('/fal/'):self.reply({'request_id':'job','status_url':base+'/fal/status','response_url':base+'/fal/result'})
        elif self.path.startswith('/replicate/'):self.reply({'status':'starting','urls':{'get':base+'/replicate/result'}})
        elif self.path.startswith('/jimeng_images/'):
            import hashlib
            if not self.headers.get('Authorization','').startswith('HMAC-SHA256 Credential=visual-ak/') or self.headers.get('X-Content-Sha256')!=hashlib.sha256(raw).hexdigest():
                self.reply({'error':'invalid signed request'},401);return
            if 'CVSync2AsyncSubmitTask' in self.path:self.reply({'code':10000,'data':{'task_id':'jimeng-task'}})
            elif 'CVSync2AsyncGetResult' in self.path:self.reply({'code':10000,'data':{'status':'done','image_urls':[base+'/asset']}})
            else:self.reply({'error':'missing action'},400)
        elif self.path.startswith('/novelai_images/'):
            self.reply({'images':[{'image':B64,'index':0,'seed':42}]},201)
        elif self.path.startswith('/xai_images/') and body.get('prompt')=='xai-counted':
            self.reply({'data':[{'url':base+'/wan-asset/'+str(i)} for i in range(body.get('n',1))]})
        elif self.path.startswith('/stability/'):self.reply({'image':B64,'finish_reason':'SUCCESS'})
        elif self.path.startswith('/wan_images_'):
            if body['input']['messages'][0]['content'][-1]['text']=='wan-counted-set':
                count=getattr(self.server,'wan_output_count',body['parameters'].get('n',1))
                content=[{'image':base+'/wan-asset/'+str(i)} for i in range(count)]
            else:content=[{'image':base+'/asset'}]
            self.reply({'output':{'choices':[{'message':{'content':content}}]}})
        elif self.path.startswith('/siliconflow/'):self.reply({'images':[{'url':base+'/asset'}]})
        else:self.reply({'data':[{'b64_json':B64}]})
