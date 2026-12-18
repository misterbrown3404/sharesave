import unittest, time, tempfile, sqlite3, asyncio, json, io, struct, zipfile, gzip, random, tarfile, zlib
from unittest.mock import patch,MagicMock
from urllib.parse import quote
from fastapi.testclient import TestClient
from fastapi import HTTPException
import server
from quotas import SharedQuota, CLIENT_REQUESTS, GLOBAL_ACTIVE

def make_zip(entries, compression=zipfile.ZIP_STORED, comment=b''):
    buffer=io.BytesIO()
    with zipfile.ZipFile(buffer,'w',compression=compression) as archive:
        for name,data in entries:archive.writestr(name,data)
        if comment:archive.comment=comment
    return buffer.getvalue()

def make_tar(entries):
    buffer=io.BytesIO()
    with tarfile.open(fileobj=buffer,mode='w',format=tarfile.USTAR_FORMAT) as archive:
        for name,data in entries:
            info=tarfile.TarInfo(name);info.mtime=0;info.mode=0o644;info.size=len(data)
            archive.addfile(info,io.BytesIO(data))
    doc=buffer.getvalue();last=0
    for offset in range(0,len(doc),512):
        if any(doc[offset:offset+512]):last=offset+512
    return doc[:last+1024]
def make_png(idat=b'fake'):
    def chunk(ctype,data):return struct.pack('>I',len(data))+ctype+data+struct.pack('>I',zlib.crc32(ctype+data)&0xffffffff)
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',2,2,8,2,0,0,0))+chunk(b'IDAT',idat)+chunk(b'IEND',b'')
def make_gif(payload=b'abc'):
    blocks=b''
    for i in range(0,len(payload),255):
        part=payload[i:i+255];blocks+=bytes([len(part)])+part
    return (b'GIF89a'+struct.pack('<HHBBB',2,2,0x80,0,0)+b'\x00'*6+
            b'\x2c'+struct.pack('<HHHHB',0,0,2,2,0)+b'\x02'+blocks+b'\x00\x3b')
def make_jpeg(payload=b'abc'):
    def seg(marker,data):return b'\xff'+bytes([marker])+struct.pack('>H',len(data)+2)+data
    dqt=seg(0xdb,b'\x00'+bytes(range(1,65)))
    dht=seg(0xc4,b'\x00'+bytes([1])+bytes(15)+b'\x00')
    sof=seg(0xc0,b'\x08\x00\x02\x00\x02\x01\x01\x11\x00')
    sos=seg(0xda,b'\x01\x01\x00\x00\x3f\x00')
    return b'\xff\xd8'+dqt+dht+sof+sos+payload+b'\xff\xd9'
def make_webp(payload=b'abc'):
    vp8=(0x10).to_bytes(3,'little')+b'\x9d\x01\x2a'+struct.pack('<HH',2,2)+payload
    chunk=b'VP8 '+struct.pack('<I',len(vp8))+vp8+(b'\x00' if len(vp8)&1 else b'')
    body=b'WEBP'+chunk
    return b'RIFF'+struct.pack('<I',len(body))+body
def make_bmp(width=2,height=1,bpp=24,clr_used=0,palette=None,payload=None):
    stride=((width*bpp+31)//32)*4;required=stride*abs(height)
    if payload is None:payload=b'\x00'*required
    entries=clr_used or ((1<<bpp) if bpp<=8 else 0)
    if palette is None:palette=b'\x00'*(entries*4)
    dib=struct.pack('<IiiHHIIiiII',40,width,height,1,bpp,0,required,2835,2835,clr_used,0)
    off=14+len(dib)+len(palette);total=off+len(payload)
    return b'BM'+struct.pack('<IHHI',total,0,0,off)+dib+palette+payload
def make_tiff(width=2,height=1,compression=1,extra=()):
    block=b'\x00'*(width*height)
    entries=[(256,3,[width]),(257,3,[height]),(258,3,[8]),(259,3,[compression]),
             (262,3,[1]),(273,4,[0]),(277,3,[1]),(279,4,[width*height])]
    entries.extend(extra);entries.sort(key=lambda entry:entry[0])
    count=len(entries);block_offset=8+2+count*12+4
    entries=[(tag,typ,[block_offset] if tag==273 else values) for tag,typ,values in entries]
    out=bytearray(block_offset)
    out[:8]=b'II*\x00'+struct.pack('<I',8)
    struct.pack_into('<H',out,8,count)
    for index,(tag,typ,values) in enumerate(entries):
        if typ==3:raw=struct.pack('<'+'H'*len(values),*values);unit=2
        elif typ==4:raw=struct.pack('<'+'I'*len(values),*values);unit=4
        else:raw=bytes(values);unit=1
        pos=10+index*12
        struct.pack_into('<HHI',out,pos,tag,typ,len(raw)//unit)
        out[pos+8:pos+12]=raw+b'\x00'*(4-len(raw))
    return bytes(out)+block
class Tests(unittest.TestCase):
    def setUp(self):
        self.tempdir=tempfile.TemporaryDirectory()
        self.previous_quotas=server.quotas
        server.quotas=SharedQuota(self.tempdir.name+'/quotas.sqlite3')
    def tearDown(self):
        server.quotas=self.previous_quotas
        self.tempdir.cleanup()
    def mastodon_response(self,payload,headers=None,get_all=None,status=200):
        con=MagicMock();response=con.getresponse.return_value;response.status=status
        values={'Content-Type':'application/json','Content-Length':str(len(payload))}
        if headers:values.update(headers)
        response.getheader.side_effect=lambda key,default=None:values.get(key,default)
        all_values={key:[value] for key,value in values.items()}
        if get_all:all_values.update(get_all)
        response.msg.get_all.side_effect=lambda key:all_values.get(key)
        response.read.side_effect=lambda amount:payload[:amount]
        return con,response
    def test_private_and_invalid(self):
        for u in ['http://example.com/a','https://user:pw@example.com/a','https://example.com:444/a','https://localhost/a']:
            with self.assertRaises(HTTPException):server.destination(u)
        with patch('server.socket.getaddrinfo',return_value=[(2,1,6,'',('127.0.0.1',443))]):
            with self.assertRaises(HTTPException):server.destination('https://example.com/a')
    def test_public_pin(self):
        with patch('server.socket.getaddrinfo',return_value=[(2,1,6,'',('93.184.216.34',443))]):
            self.assertEqual(server.destination('https://example.com/a%20b?q=1'),('example.com','93.184.216.34','/a%20b?q=1'))
    def test_shell_and_share(self):
        c=TestClient(server.app);self.assertEqual(c.get('/').status_code,200);self.assertIn('ShareSave',c.get('/share?url=https://example.com/a').text);self.assertEqual(c.get('/manifest.json').json()['share_target']['action'],'/share')
    def test_transfer(self):
        con=MagicMock();r=MagicMock();r.read1.side_effect=[b'abc'];meta={'name':'a.txt','size':3,'host':'example.com','mime':'text/plain'}
        with patch('server.source',return_value=(con,r,meta)):
            c=TestClient(server.app);self.assertEqual(c.post('/api/inspect',json={'url':'https://example.com/a.txt'}).json(),meta);res=c.post('/api/file',json={'url':'https://example.com/a.txt'});self.assertEqual(res.content,b'abc');self.assertEqual(res.headers['content-length'],'3')
    def test_mismatched_content_fails_before_streaming(self):
        con=MagicMock();r=MagicMock();r.read1.return_value=b'<html>'
        meta={'name':'image.png','size':6,'host':'example.com','mime':'image/png'}
        with patch('server.source',return_value=(con,r,meta)):
            response=TestClient(server.app).post('/api/file',json={'url':'https://example.com/image.png'})
        self.assertEqual(response.status_code,422)
        self.assertIn('contents',response.json()['detail'])
        con.close.assert_called()
    def test_incomplete_prefix_fails_before_streaming(self):
        con=MagicMock();r=MagicMock();r.read1.side_effect=[b'ab',b'']
        meta={'name':'a.txt','size':5,'host':'example.com','mime':'text/plain'}
        with patch('server.source',return_value=(con,r,meta)):
            response=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.txt'})
        self.assertEqual(response.status_code,502)
        con.close.assert_called()
    def test_incomplete_body_releases_transfer_slot(self):
        con=MagicMock();r=MagicMock();r.read1.side_effect=[b'a'*512,b'']
        meta={'name':'a.txt','size':514,'host':'example.com','mime':'text/plain'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):
                TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.txt'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_client_disconnect_releases_transfer_slot(self):
        con=MagicMock();r=MagicMock();r.read1.side_effect=[b'a'*512,b'b'*512]
        meta={'name':'a.txt','size':1024,'host':'example.com','mime':'text/plain'}
        body=json.dumps({'url':'https://example.com/a.txt'}).encode()
        scope={'type':'http','asgi':{'version':'3.0','spec_version':'2.4'},'http_version':'1.1',
               'method':'POST','scheme':'http','path':'/api/file','raw_path':b'/api/file',
               'query_string':b'','root_path':'','headers':[(b'content-type',b'application/json')],
               'client':('203.0.113.5',1234),'server':('testserver',80)}
        async def run_request():
            sent=False
            async def receive():
                nonlocal sent
                if not sent:
                    sent=True
                    return {'type':'http.request','body':body,'more_body':False}
                await asyncio.sleep(10)
            async def send(message):
                if message['type']=='http.response.body' and message.get('body'):
                    raise OSError('client disconnected')
            await asyncio.wait_for(server.app(scope,receive,send),timeout=2)
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):asyncio.run(run_request())
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_page_rejected(self):
        con=MagicMock();r=con.getresponse.return_value;r.status=200;r.getheader.side_effect=lambda k,*args: {'Content-Type':'text/html'}.get(k,args[0] if args else None)
        with patch('server.destination',return_value=('example.com','93.184.216.34','/')),patch('server.PinnedHTTPS',return_value=con):
            with self.assertRaises(HTTPException):server.source('https://example.com/','HEAD')
    def test_active_filename_rejected(self):
        con=MagicMock();r=con.getresponse.return_value;r.status=200
        r.getheader.side_effect=lambda key,*args:{'Content-Type':'text/plain','Content-Length':'4'}.get(key,args[0] if args else None)
        with patch('server.destination',return_value=('example.com','93.184.216.34','/file.html')),patch('server.PinnedHTTPS',return_value=con):
            with self.assertRaises(HTTPException) as ctx:server.source('https://example.com/file.html','HEAD')
        self.assertEqual(ctx.exception.status_code,422)
    def test_quota_and_capacity(self):
        request=MagicMock();request.client.host='test-client'
        for _ in range(CLIENT_REQUESTS):server.release(server.acquire(request))
        with self.assertRaises(HTTPException) as ctx:server.acquire(request)
        self.assertEqual(ctx.exception.status_code,429)
        tokens=[]
        for index in range(GLOBAL_ACTIVE):
            request.client.host=f'client-{index}'
            tokens.append(server.acquire(request))
        try:
            request.client.host='extra-client'
            with self.assertRaises(HTTPException) as ctx:server.acquire(request)
            self.assertEqual(ctx.exception.status_code,503)
        finally:
            for token in tokens:server.release(token)
    def test_quota_store_failure_fails_closed(self):
        request=MagicMock();request.client.host='test-client'
        with patch.object(server.quotas,'acquire',side_effect=sqlite3.OperationalError('unavailable')):
            with self.assertRaises(HTTPException) as ctx:server.acquire(request)
        self.assertEqual(ctx.exception.status_code,503)
        self.assertEqual(ctx.exception.detail,'Download quota store is unavailable.')
    def test_mastodon_adapter_public_only(self):
        payload=b'{"visibility":"public","media_attachments":[{"url":"https://files.example.org/a.jpg","type":"image","description":"Photo"},{"url":"https://files.example.org/a.jpg","type":"image"}]}'
        con,response=self.mastodon_response(payload)
        with patch('server.destination',return_value=('mastodon.social','93.184.216.34','/')),patch('server.PinnedHTTPS',return_value=con):
            result=server.mastodon_attachments('https://mastodon.social/@someone/123')
        self.assertEqual(result['options'][0]['url'],'https://files.example.org/a.jpg')
        self.assertEqual(len(result['options']),1)
        with patch('server.destination',return_value=('mastodon.social','93.184.216.34','/')),patch('server.PinnedHTTPS',return_value=con):
            self.assertEqual(server.mastodon_attachments('https://mastodon.social/@someone/123/')['options'][0]['url'],'https://files.example.org/a.jpg')
        con,response=self.mastodon_response(b'{"visibility":"private","media_attachments":[]}')
        with patch('server.destination',return_value=('mastodon.social','93.184.216.34','/')),patch('server.PinnedHTTPS',return_value=con):
            with self.assertRaises(HTTPException):server.mastodon_attachments('https://mastodon.social/@someone/123')
        with self.assertRaises(HTTPException):server.mastodon_id('https://other.example/@someone/123')
    def test_mastodon_response_hardening(self):
        good=b'{"visibility":"public","media_attachments":[{"url":"https://files.example.org/a.jpg","type":"image"}]}'
        cases=[
            ({'Content-Length':None},None),
            ({'Transfer-Encoding':'chunked'},None),
            ({'Content-Encoding':'gzip'},None),
            ({'Content-Length':'262145'},None),
            ({'Content-Length':str(len(good)+5)},None),
            ({}, {'Content-Length':['1','2']}),
        ]
        for headers,get_all in cases:
            with self.subTest(headers=headers,get_all=get_all):
                con,response=self.mastodon_response(good,headers,get_all)
                if headers.get('Content-Length',0) is None:response.getheader.side_effect=lambda key,default=None:{'Content-Type':'application/json'}.get(key,default)
                with patch('server.destination',return_value=('mastodon.social','93.184.216.34','/')),patch('server.PinnedHTTPS',return_value=con):
                    with self.assertRaises(HTTPException) as ctx:server.mastodon_attachments('https://mastodon.social/@someone/123')
                self.assertEqual(ctx.exception.status_code,502)
        con,response=self.mastodon_response(b'[]')
        with patch('server.destination',return_value=('mastodon.social','93.184.216.34','/')),patch('server.PinnedHTTPS',return_value=con):
            with self.assertRaises(HTTPException) as ctx:server.mastodon_attachments('https://mastodon.social/@someone/123')
        self.assertEqual(ctx.exception.status_code,502)
    def test_text_stream_validates_split_utf8_and_returns_metadata(self):
        con=MagicMock();r=MagicMock()
        prefix=b'a'*511+b'\xc3'
        r.read1.side_effect=[prefix,b'\xa9']
        meta={'name':'café.txt','size':513,'host':'example.com','mime':'text/plain'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.txt'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,b'a'*511+'é'.encode())
        self.assertEqual(res.headers['x-sharesave-name'],quote('café.txt',safe=''))
        self.assertEqual(res.headers['x-sharesave-mime'],'text/plain')
        self.assertEqual(res.headers['content-length'],'513')
    def test_streamed_text_failure_aborts_and_releases(self):
        for chunk in [b'\x00',b'\xff',b'<script>alert(1)</script>']:
            with self.subTest(chunk=chunk):
                con=MagicMock();r=MagicMock();r.read1.side_effect=[b'a'*512,chunk]
                meta={'name':'a.txt','size':512+len(chunk),'host':'example.com','mime':'text/plain'}
                with patch('server.source',return_value=(con,r,meta)):
                    with self.assertRaises(Exception):TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.txt'})
                con.close.assert_called()
                with server.quotas.transaction() as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_truncated_final_text_sequence_aborts(self):
        con=MagicMock();r=MagicMock();r.read1.side_effect=[b'a'*512,b'\xc3']
        meta={'name':'a.txt','size':513,'host':'example.com','mime':'text/plain'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.txt'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_incomplete_text_prefix_rejected_before_headers(self):
        con=MagicMock();r=MagicMock();r.read1.return_value=b'a'*511+b'\xc3'
        meta={'name':'a.txt','size':512,'host':'example.com','mime':'text/plain'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.txt'})
        self.assertEqual(res.status_code,422)
        con.close.assert_called()
    def test_active_markup_in_text_prefix_rejected_before_headers(self):
        con=MagicMock();r=MagicMock();r.read1.return_value=b'a'*100+b'<html>'+b'a'*406
        meta={'name':'a.txt','size':600,'host':'example.com','mime':'text/plain'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.txt'})
        self.assertEqual(res.status_code,422)
        self.assertIn('Active web content',res.json()['detail'])
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_invalid_json_prefix_rejected_before_headers(self):
        con=MagicMock();r=MagicMock();r.read1.return_value=b'{"a":1,}'
        meta={'name':'a.json','size':8,'host':'example.com','mime':'application/json'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.json'})
        self.assertEqual(res.status_code,422)
        self.assertIn('not valid JSON',res.json()['detail'])
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_valid_json_transfers_with_mime_header(self):
        body=b'{"a":[1,true,null]}'
        con=MagicMock();r=MagicMock();r.read1.return_value=body
        meta={'name':'a.json','size':len(body),'host':'example.com','mime':'application/json'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.json'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['x-sharesave-mime'],'application/json')
        con.close.assert_called()
    def test_streamed_json_failure_aborts_and_releases(self):
        prefix=b'{"data":"'+b'a'*502+b'"'
        chunk=b'x}'
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'a.json','size':len(prefix)+len(chunk),'host':'example.com','mime':'application/json'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.json'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_json_split_across_prefix_transfers(self):
        body=b'{"data":"'+b'a'*502+b'"}'
        prefix=body[:512];chunk=body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'a.json','size':len(body),'host':'example.com','mime':'application/json'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.json'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
    def test_invalid_csv_prefix_rejected_before_headers(self):
        con=MagicMock();r=MagicMock();r.read1.return_value=b'a,b\n1\n'
        meta={'name':'a.csv','size':6,'host':'example.com','mime':'text/csv'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.csv'})
        self.assertEqual(res.status_code,422)
        self.assertIn('different numbers of fields',res.json()['detail'])
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_valid_csv_transfers_with_mime_header(self):
        body=b'name,note\r\nAda,"hello, world"\r\nGrace,"line 1\nline 2"\r\n'
        con=MagicMock();r=MagicMock();r.read1.return_value=body
        meta={'name':'a.csv','size':len(body),'host':'example.com','mime':'text/csv'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.csv'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['x-sharesave-mime'],'text/csv')
        con.close.assert_called()
    def test_streamed_csv_failure_aborts_and_releases(self):
        prefix=b'a,b\n'+b'1,2\n'*126+b'3,45'
        chunk=b'\n5\n'
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'a.csv','size':len(prefix)+len(chunk),'host':'example.com','mime':'text/csv'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.csv'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_csv_split_across_prefix_transfers(self):
        body=b'a,b\n'+b'1,2\n'*126+b'3,45\n'
        prefix=body[:512];chunk=body[512:]
        self.assertEqual(len(prefix),512)
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'a.csv','size':len(body),'host':'example.com','mime':'text/csv'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.csv'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
    def test_valid_ooxml_and_zip_transfer_with_mime_headers(self):
        docx_mime='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        cases=[
            ('a.zip','application/zip',make_zip([('a.txt',b'hello')])),
            ('a.docx',docx_mime,make_zip([
                ('[Content_Types].xml',b'<Types/>'),('word/document.xml',b'<document/>'),
            ])),
        ]
        for name,mime,body in cases:
            with self.subTest(mime=mime):
                self.assertLessEqual(len(body),512)
                con=MagicMock();r=MagicMock();r.read1.return_value=body
                meta={'name':name,'size':len(body),'host':'example.com','mime':mime}
                with patch('server.source',return_value=(con,r,meta)):
                    res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/'+name})
                self.assertEqual(res.status_code,200)
                self.assertEqual(res.content,body)
                self.assertEqual(res.headers['x-sharesave-mime'],mime)
                self.assertEqual(res.headers['content-length'],str(len(body)))
                con.close.assert_called()
    def test_invalid_zip_prefix_rejected_before_headers(self):
        docx_mime='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        cases=[
            ('a.zip','application/zip',make_zip([('../evil.txt',b'x')])),
            ('a.zip','application/zip',make_zip([('a.txt',b'hello')])[:-1]),
            ('a.docx',docx_mime,make_zip([('[Content_Types].xml',b'<Types/>')])),
        ]
        for name,mime,body in cases:
            with self.subTest(name=name,mime=mime,length=len(body)):
                con=MagicMock();r=MagicMock();r.read1.return_value=body
                meta={'name':name,'size':len(body),'host':'example.com','mime':mime}
                with patch('server.source',return_value=(con,r,meta)):
                    res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/'+name})
                self.assertEqual(res.status_code,422)
                con.close.assert_called()
                with server.quotas.transaction() as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_zip_split_across_prefix_transfers(self):
        body=make_zip([('data.bin',bytes(range(256))*8)])
        self.assertGreater(len(body),512)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'a.zip','size':len(body),'host':'example.com','mime':'application/zip'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.zip'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['x-sharesave-mime'],'application/zip')
        con.close.assert_called()
    def test_streamed_zip_failure_aborts_and_releases(self):
        payload=bytes(range(256))*6
        body=make_zip([('data.bin',payload)])
        name_len,extra_len=struct.unpack_from('<HH',body,26)
        payload_start=30+name_len+extra_len
        corrupted=bytearray(body)
        corrupted[payload_start+700]^=0xff
        corrupted=bytes(corrupted)
        self.assertGreater(len(corrupted),512)
        prefix,chunk=corrupted[:512],corrupted[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'a.zip','size':len(corrupted),'host':'example.com','mime':'application/zip'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):
                TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.zip'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_valid_gzip_transfer_including_split_prefix(self):
        small=gzip.compress(b'hello world\n')
        con=MagicMock();r=MagicMock();r.read1.return_value=small
        meta={'name':'a.gz','size':len(small),'host':'example.com','mime':'application/gzip'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.gz'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,small)
        self.assertEqual(res.headers['x-sharesave-mime'],'application/gzip')
        rng=random.Random(7)
        payload=bytes(rng.getrandbits(8) for _ in range(2048))
        body=gzip.compress(payload)
        self.assertGreater(len(body),512)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.gz','size':len(body),'host':'example.com','mime':'application/gzip'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.gz'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['content-length'],str(len(body)))
        con.close.assert_called()
    def test_invalid_gzip_prefix_rejected_before_headers(self):
        body=gzip.compress(b'hello world')[:-1]
        con=MagicMock();r=MagicMock();r.read1.return_value=body
        meta={'name':'a.gz','size':len(body),'host':'example.com','mime':'application/gzip'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.gz'})
        self.assertEqual(res.status_code,422)
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_streamed_gzip_failure_aborts_and_releases(self):
        rng=random.Random(11)
        payload=bytes(rng.getrandbits(8) for _ in range(2048))
        body=bytearray(gzip.compress(payload))
        self.assertGreater(len(body),512)
        body[-5]^=1
        body=bytes(body)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.gz','size':len(body),'host':'example.com','mime':'application/gzip'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):
                TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.gz'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_valid_tar_transfer_with_split_prefix(self):
        rng=random.Random(13)
        payload=bytes(rng.getrandbits(8) for _ in range(2048))
        body=make_tar([('data.bin',payload)])
        self.assertGreater(len(body),512)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'a.tar','size':len(body),'host':'example.com','mime':'application/x-tar'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.tar'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['x-sharesave-mime'],'application/x-tar')
        self.assertEqual(res.headers['content-length'],str(len(body)))
        con.close.assert_called()
    def test_invalid_tar_prefix_rejected_before_headers(self):
        body=make_tar([('a.txt',b'hello')])[:512]
        con=MagicMock();r=MagicMock();r.read1.return_value=body
        meta={'name':'a.tar','size':len(body),'host':'example.com','mime':'application/x-tar'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.tar'})
        self.assertEqual(res.status_code,422)
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_streamed_tar_failure_aborts_and_releases(self):
        rng=random.Random(15)
        payload=bytes(rng.getrandbits(8) for _ in range(700))
        body=bytearray(make_tar([('data.bin',payload)]))
        self.assertGreater(len(body),512)
        body[512+len(payload)]^=1
        body=bytes(body)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'a.tar','size':len(body),'host':'example.com','mime':'application/x-tar'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):
                TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.tar'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_valid_png_transfer_including_split_prefix(self):
        small=make_png()
        con=MagicMock();r=MagicMock();r.read1.return_value=small
        meta={'name':'a.png','size':len(small),'host':'example.com','mime':'image/png'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.png'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,small)
        self.assertEqual(res.headers['x-sharesave-mime'],'image/png')
        body=make_png(bytes(range(256))*2)
        self.assertGreater(len(body),512)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.png','size':len(body),'host':'example.com','mime':'image/png'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.png'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['content-length'],str(len(body)))
        con.close.assert_called()
    def test_invalid_png_prefix_rejected_before_headers(self):
        body=bytearray(make_png());body[-1]^=1;body=bytes(body)
        con=MagicMock();r=MagicMock();r.read1.return_value=body
        meta={'name':'a.png','size':len(body),'host':'example.com','mime':'image/png'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.png'})
        self.assertEqual(res.status_code,422)
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_streamed_png_failure_aborts_and_releases(self):
        body=bytearray(make_png(bytes(range(256))*2))
        self.assertGreater(len(body),512)
        body[-1]^=1
        body=bytes(body)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.png','size':len(body),'host':'example.com','mime':'image/png'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):
                TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.png'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_valid_gif_transfer_including_split_prefix(self):
        small=make_gif()
        con=MagicMock();r=MagicMock();r.read1.return_value=small
        meta={'name':'a.gif','size':len(small),'host':'example.com','mime':'image/gif'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.gif'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,small)
        self.assertEqual(res.headers['x-sharesave-mime'],'image/gif')
        body=make_gif(bytes(range(256))*3)
        self.assertGreater(len(body),512)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.gif','size':len(body),'host':'example.com','mime':'image/gif'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.gif'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['content-length'],str(len(body)))
        con.close.assert_called()
    def test_invalid_gif_prefix_rejected_before_headers(self):
        body=make_gif()[:-1]+b'X'
        con=MagicMock();r=MagicMock();r.read1.return_value=body
        meta={'name':'a.gif','size':len(body),'host':'example.com','mime':'image/gif'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.gif'})
        self.assertEqual(res.status_code,422)
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_streamed_gif_failure_aborts_and_releases(self):
        body=make_gif(bytes(range(256))*3)
        self.assertGreater(len(body),512)
        body=body[:-1]+b'X'
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.gif','size':len(body),'host':'example.com','mime':'image/gif'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):
                TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.gif'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_valid_jpeg_transfer_including_split_prefix(self):
        small=make_jpeg()
        con=MagicMock();r=MagicMock();r.read1.return_value=small
        meta={'name':'a.jpg','size':len(small),'host':'example.com','mime':'image/jpeg'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.jpg'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,small)
        self.assertEqual(res.headers['x-sharesave-mime'],'image/jpeg')
        body=make_jpeg(bytes(range(200))*4)
        self.assertGreater(len(body),512)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.jpg','size':len(body),'host':'example.com','mime':'image/jpeg'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.jpg'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['content-length'],str(len(body)))
        con.close.assert_called()
    def test_invalid_jpeg_prefix_rejected_before_headers(self):
        body=make_jpeg()[:-1]
        con=MagicMock();r=MagicMock();r.read1.return_value=body
        meta={'name':'a.jpg','size':len(body),'host':'example.com','mime':'image/jpeg'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.jpg'})
        self.assertEqual(res.status_code,422)
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_streamed_jpeg_failure_aborts_and_releases(self):
        body=make_jpeg(bytes(range(200))*4)
        self.assertGreater(len(body),512)
        body=body[:-2]+b'\xff\xd8'
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.jpg','size':len(body),'host':'example.com','mime':'image/jpeg'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):
                TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.jpg'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_valid_webp_transfer_including_split_prefix(self):
        small=make_webp()
        con=MagicMock();r=MagicMock();r.read1.return_value=small
        meta={'name':'a.webp','size':len(small),'host':'example.com','mime':'image/webp'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.webp'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,small)
        self.assertEqual(res.headers['x-sharesave-mime'],'image/webp')
        body=make_webp(bytes(range(256))*3)
        self.assertGreater(len(body),512)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.webp','size':len(body),'host':'example.com','mime':'image/webp'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.webp'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['content-length'],str(len(body)))
        con.close.assert_called()
    def test_invalid_webp_prefix_rejected_before_headers(self):
        body=make_webp()[:-1]
        con=MagicMock();r=MagicMock();r.read1.return_value=body
        meta={'name':'a.webp','size':len(body),'host':'example.com','mime':'image/webp'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.webp'})
        self.assertEqual(res.status_code,422)
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_streamed_webp_failure_aborts_and_releases(self):
        body=make_webp(bytes(range(256))*3+b'x')
        self.assertGreater(len(body),512)
        body=body[:-1]+b'X'
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.webp','size':len(body),'host':'example.com','mime':'image/webp'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):
                TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.webp'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_valid_bmp_transfer_including_split_prefix(self):
        small=make_bmp()
        con=MagicMock();r=MagicMock();r.read1.return_value=small
        meta={'name':'a.bmp','size':len(small),'host':'example.com','mime':'image/bmp'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.bmp'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,small)
        self.assertEqual(res.headers['x-sharesave-mime'],'image/bmp')
        body=make_bmp(width=40,height=8)
        self.assertGreater(len(body),512)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.bmp','size':len(body),'host':'example.com','mime':'image/bmp'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.bmp'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['content-length'],str(len(body)))
        con.close.assert_called()
    def test_invalid_bmp_prefix_rejected_before_headers(self):
        body=make_bmp()[:-1]
        con=MagicMock();r=MagicMock();r.read1.return_value=body
        meta={'name':'a.bmp','size':len(body),'host':'example.com','mime':'image/bmp'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.bmp'})
        self.assertEqual(res.status_code,422)
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_streamed_bmp_failure_aborts_and_releases(self):
        body=bytearray(make_bmp(width=2,height=1,bpp=8))
        self.assertGreater(len(body),512)
        body[54+200*4+3]=1
        body=bytes(body)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.bmp','size':len(body),'host':'example.com','mime':'image/bmp'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):
                TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.bmp'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_valid_tiff_transfer_including_split_prefix(self):
        small=make_tiff()
        con=MagicMock();r=MagicMock();r.read1.return_value=small
        meta={'name':'a.tiff','size':len(small),'host':'example.com','mime':'image/tiff'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.tiff'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,small)
        self.assertEqual(res.headers['x-sharesave-mime'],'image/tiff')
        body=make_tiff(width=512,extra=[(50000+i,1,[0]) for i in range(45)])
        self.assertGreater(len(body),512)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.tiff','size':len(body),'host':'example.com','mime':'image/tiff'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.tiff'})
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.content,body)
        self.assertEqual(res.headers['content-length'],str(len(body)))
        con.close.assert_called()
    def test_invalid_tiff_prefix_rejected_before_headers(self):
        body=make_tiff(compression=6)
        con=MagicMock();r=MagicMock();r.read1.return_value=body
        meta={'name':'a.tiff','size':len(body),'host':'example.com','mime':'image/tiff'}
        with patch('server.source',return_value=(con,r,meta)):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.tiff'})
        self.assertEqual(res.status_code,422)
        self.assertIn('compression',res.json()['detail'])
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_streamed_tiff_failure_aborts_and_releases(self):
        body=bytearray(make_tiff(width=512,extra=[(50000+i,1,[0]) for i in range(45)]))
        count=struct.unpack_from('<H',body,8)[0]
        for index in range(count):
            pos=10+index*12
            if struct.unpack_from('<H',body,pos)[0]==50044:
                self.assertGreater(pos+2,512)
                struct.pack_into('<H',body,pos+2,99)
                break
        else:
            self.fail('extra TIFF tag not found')
        body=bytes(body)
        prefix,chunk=body[:512],body[512:]
        con=MagicMock();r=MagicMock();r.read1.side_effect=[prefix,chunk]
        meta={'name':'b.tiff','size':len(body),'host':'example.com','mime':'image/tiff'}
        with patch('server.source',return_value=(con,r,meta)):
            with self.assertRaises(Exception):
                TestClient(server.app).post('/api/file',json={'url':'https://example.com/b.tiff'})
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_changed_get_metadata_rejected_before_streaming(self):
        base={'url':'https://example.com/a.txt','expected_name':'a.txt','expected_mime':'text/plain','expected_size':3}
        meta={'name':'a.txt','size':3,'host':'example.com','mime':'text/plain'}
        for field,value in [('expected_name','other.txt'),('expected_mime','text/csv'),('expected_size',4)]:
            with self.subTest(field=field):
                con=MagicMock();r=MagicMock()
                payload=dict(base);payload[field]=value
                with patch('server.source',return_value=(con,r,meta)):
                    res=TestClient(server.app).post('/api/file',json=payload)
                self.assertEqual(res.status_code,409)
                self.assertIn('changed since inspection',res.json()['detail'])
                con.close.assert_called()
                r.read1.assert_not_called()
                with server.quotas.transaction() as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_matching_or_omitted_expected_metadata_transfers(self):
        meta={'name':'a.txt','size':3,'host':'example.com','mime':'text/plain'}
        for payload in [
            {'url':'https://example.com/a.txt','expected_name':'a.txt','expected_mime':'text/plain','expected_size':3},
            {'url':'https://example.com/a.txt'},
        ]:
            with self.subTest(payload=payload):
                con=MagicMock();r=MagicMock();r.read1.return_value=b'abc'
                with patch('server.source',return_value=(con,r,meta)):
                    res=TestClient(server.app).post('/api/file',json=payload)
                self.assertEqual(res.status_code,200)
                self.assertEqual(res.content,b'abc')
                con.close.assert_called()
                with server.quotas.transaction() as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_byte_quota_failure_releases_lease(self):
        con=MagicMock();r=MagicMock();r.read1.return_value=b'abc'
        meta={'name':'a.txt','size':3,'host':'example.com','mime':'text/plain'}
        with patch('server.source',return_value=(con,r,meta)),patch('quotas.CLIENT_BYTES',2):
            res=TestClient(server.app).post('/api/file',json={'url':'https://example.com/a.txt'})
        self.assertEqual(res.status_code,429)
        self.assertIn('allowance',res.json()['detail'])
        con.close.assert_called()
        with server.quotas.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM leases').fetchone()[0],0)
    def test_dns_deadline_is_bounded(self):
        def slow_dns(*args,**kwargs):
            time.sleep(.06)
            return [(2,1,6,'',('93.184.216.34',443))]
        with patch('server.socket.getaddrinfo',side_effect=slow_dns):
            with self.assertRaises(TimeoutError):server.destination('https://example.com/a',time.monotonic()+.01)
        time.sleep(.07)  # Let the bounded resolver worker release its slot.
    def test_source_deadline_and_redirect(self):
        con=MagicMock();response=con.getresponse.return_value;response.status=302
        with patch('server.destination',return_value=('example.com','93.184.216.34','/a')),patch('server.PinnedHTTPS',return_value=con):
            with self.assertRaises(HTTPException) as ctx:server.source('https://example.com/a','HEAD')
            self.assertEqual(ctx.exception.status_code,422)
            response.status=200
            with self.assertRaises(HTTPException) as ctx:server.source('https://example.com/a','HEAD',time.monotonic()-1)
            self.assertEqual(ctx.exception.status_code,504)
if __name__=='__main__':unittest.main()
