"""Bounded direct-file relay for public HTTPS files. Deploy only with egress isolation."""
import http.client, ipaddress, socket, ssl, re, threading, time, json, os, sqlite3
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit, unquote, quote
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.staticfiles import StaticFiles
from quotas import SharedQuota, QuotaExceeded
from content import SUPPORTED_MIMES, DANGEROUS_EXTENSIONS, TEXT_MIMES, verify_prefix, text_stream_verifier
from identity import trusted_networks, client_key

ROOT=Path(__file__).parent/'web'
LIMIT=32*1024*1024
DEADLINE=45
SOCKET_TIMEOUT=12
DNS_WORKERS=4
quotas=SharedQuota(os.environ.get('SHARESAVE_QUOTA_DB','/tmp/sharesave-quota.sqlite3'))
TRUSTED_PROXIES=trusted_networks(os.environ.get('SHARESAVE_TRUSTED_PROXY_IPS',''))
dns_slots=threading.BoundedSemaphore(DNS_WORKERS)
dns_pool=ThreadPoolExecutor(max_workers=DNS_WORKERS,thread_name_prefix='sharesave-dns')
app=FastAPI(title='ShareSave direct-file MVP',docs_url=None,redoc_url=None)
class Input(BaseModel):
    url: str=Field(min_length=8,max_length=4096)

class FileInput(Input):
    expected_name: Optional[str]=Field(default=None,max_length=200)
    expected_mime: Optional[str]=Field(default=None,max_length=100)
    expected_size: Optional[int]=Field(default=None,ge=0,le=LIMIT)

def mastodon_id(raw):
    u=urlsplit(raw)
    if u.scheme!='https' or u.netloc!='mastodon.social' or u.query or u.fragment:raise HTTPException(422,'Only public mastodon.social status links are supported.')
    match=re.fullmatch(r'/@[A-Za-z0-9_]+/([0-9]+)/?',u.path)
    if not match:raise HTTPException(422,'Use a public mastodon.social status link.')
    return match.group(1)
def remaining(deadline):
    left=deadline-time.monotonic()
    if left<=0:raise TimeoutError('Source request deadline exceeded')
    return min(SOCKET_TIMEOUT,left)

def resolve_host(host,deadline):
    # getaddrinfo has no timeout. Bound the background resolver work even after a caller times out.
    if not dns_slots.acquire(blocking=False):raise HTTPException(503,'DNS resolver is busy. Retry shortly.',headers={'Retry-After':'5'})
    def lookup():
        try:return socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)
        finally:dns_slots.release()
    try:
        result=dns_pool.submit(lookup)
    except Exception:
        dns_slots.release();raise
    try:return result.result(timeout=remaining(deadline))
    except FutureTimeout:raise TimeoutError('DNS deadline exceeded')

class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, ip, deadline=None):
        self.deadline=deadline or time.monotonic()+DEADLINE
        super().__init__(host,443,timeout=remaining(self.deadline),context=ssl.create_default_context()); self.ip=ip
        self.watchdog=threading.Timer(max(0,self.deadline-time.monotonic()),self.abort)
        self.watchdog.daemon=True
        self.watchdog.start()
    def abort(self):
        sock=self.sock
        if sock:
            try:sock.shutdown(socket.SHUT_RDWR)
            except OSError:pass
        super().close()
    def close(self):
        self.watchdog.cancel()
        super().close()
    def connect(self):
        sock=socket.create_connection((self.ip,443),remaining(self.deadline))
        try:
            sock.settimeout(remaining(self.deadline))
            self.sock=self._context.wrap_socket(sock,server_hostname=self.host)
        except Exception:sock.close();raise
    def refresh_timeout(self):
        if self.sock:self.sock.settimeout(remaining(self.deadline))

def destination(raw,deadline=None):
    if deadline is None:deadline=time.monotonic()+DEADLINE
    try:
        u=urlsplit(raw)
        if u.scheme!='https' or not u.hostname or u.username or u.password or u.port not in (None,443) or '\\' in raw or u.fragment or any(ord(c)<32 or ord(c)==127 for c in raw):raise ValueError()
        host=u.hostname.encode('idna').decode('ascii').rstrip('.')
        if not re.fullmatch(r'[A-Za-z0-9.-]+',host) or '.' not in host or len(host)>253 or any(not label or len(label)>63 for label in host.split('.')):raise ValueError()
        ips={r[4][0] for r in resolve_host(host,deadline)}
        if not ips or any(not ipaddress.ip_address(i).is_global or ipaddress.ip_address(i).is_multicast for i in ips):raise ValueError()
        path=quote(u.path or '/',safe="/%:@!$&'()*+,;=-._~")+('?' + quote(u.query,safe="/%?:@!$&'()*+,;=-._~") if u.query else '')
        return host,sorted(ips)[0],path
    except TimeoutError:raise
    except (ValueError,OSError,UnicodeError):raise HTTPException(400,'Use a public HTTPS direct-file link without credentials or custom ports.')

def source(raw,method,deadline=None):
    if deadline is None:deadline=time.monotonic()+DEADLINE
    try:host,ip,path=destination(raw,deadline)
    except TimeoutError:raise HTTPException(504,'Source request timed out.')
    try:conn=PinnedHTTPS(host,ip,deadline)
    except TimeoutError:raise HTTPException(504,'Source request timed out.')
    try:
        conn.request(method,path,headers={'User-Agent':'ShareSave/0.1','Accept-Encoding':'identity','Accept':'*/*','Connection':'close'})
        conn.refresh_timeout()
        r=conn.getresponse()
        remaining(deadline)
        if r.status!=200:raise HTTPException(422,'Source did not return a direct file. Redirects and protected pages are not supported yet.')
        ct=(r.getheader('Content-Type') or '').split(';')[0].strip().lower()
        if ct not in SUPPORTED_MIMES:raise HTTPException(422,'Unsupported file type or active web content.')
        lengths=r.msg.get_all('Content-Length') if hasattr(r,'msg') else None
        if lengths and len(lengths)!=1:raise HTTPException(422,'Ambiguous file size.')
        rawlen=r.getheader('Content-Length'); size=int(rawlen) if rawlen is not None and re.fullmatch(r'[0-9]+',rawlen) else None
        if size is None or size<0:raise HTTPException(422,'This build requires the source to provide a valid file size.')
        if size>LIMIT:raise HTTPException(413,'File exceeds the 32 MiB limit of this starter.')
        if r.getheader('Transfer-Encoding') or r.getheader('Content-Range'):raise HTTPException(422,'Chunked and partial upstream responses are not supported.')
        if r.getheader('Content-Encoding','identity').lower()!='identity':raise HTTPException(422,'Compressed HTTP transfer is not supported.')
        name=unquote(urlsplit(raw).path.rsplit('/',1)[-1]) or 'download'
        name=re.sub(r'[^\w.() -]','_',name).strip('. ')[:120] or 'download'
        if Path(name).suffix.lower() in DANGEROUS_EXTENSIONS:raise HTTPException(422,'Executable and active web file names are not supported.')
        return conn,r,{'name':name,'host':host,'size':size,'mime':ct}
    except HTTPException:conn.close();raise
    except TimeoutError:conn.close();raise HTTPException(504,'Source request timed out.')
    except (OSError,http.client.HTTPException,ValueError,TypeError):
        conn.close()
        if time.monotonic()>=deadline:raise HTTPException(504,'Source request timed out.')
        raise HTTPException(502,'Unable to reach the source or read its file information.')

def peer_of(request):
    return client_key(request,TRUSTED_PROXIES)

def guarded(operation):
    try:return operation()
    except QuotaExceeded as error:
        raise HTTPException(error.status,error.detail,headers={'Retry-After':str(error.retry_after)})
    except sqlite3.Error:
        raise HTTPException(503,'Download quota store is unavailable.',headers={'Retry-After':'5'})

def acquire(request):
    return guarded(lambda:quotas.acquire(peer_of(request)))

def release(token):
    try:quotas.release(token)
    except sqlite3.Error:pass  # A stale lease expires; new operations fail closed while the store is unavailable.

def mastodon_attachments(raw,deadline=None):
    if deadline is None:deadline=time.monotonic()+DEADLINE
    status_id=mastodon_id(raw)
    # Fixed API host and path; no user-controlled API destination or redirects.
    try:host,ip,_=destination('https://mastodon.social/',deadline)
    except TimeoutError:raise HTTPException(504,'Source request timed out.')
    try:conn=PinnedHTTPS(host,ip,deadline)
    except TimeoutError:raise HTTPException(504,'Source request timed out.')
    try:
        conn.request('GET','/api/v1/statuses/'+status_id,headers={'User-Agent':'ShareSave/0.1','Accept':'application/json','Accept-Encoding':'identity','Connection':'close'})
        conn.refresh_timeout()
        response=conn.getresponse()
        remaining(deadline)
        if response.status!=200:raise HTTPException(422,'Public status unavailable.')
        if (response.getheader('Content-Type') or '').split(';')[0].lower()!='application/json':raise HTTPException(502,'Unexpected status response.')
        if (response.getheader('Content-Encoding','identity') or 'identity').lower()!='identity':raise HTTPException(502,'Unexpected status response encoding.')
        if response.getheader('Transfer-Encoding'):raise HTTPException(502,'Unexpected status response transfer encoding.')
        lengths=response.msg.get_all('Content-Length') if hasattr(response,'msg') else None
        if lengths and len(lengths)!=1:raise HTTPException(502,'Ambiguous status response length.')
        rawlen=response.getheader('Content-Length')
        if rawlen is None or not re.fullmatch(r'[0-9]+',rawlen):raise HTTPException(502,'Status response length is required.')
        size=int(rawlen)
        if size>262144:raise HTTPException(502,'Status response too large.')
        conn.refresh_timeout()
        payload=response.read(size)
        remaining(deadline)
        if len(payload)!=size:raise HTTPException(502,'Incomplete status response.')
        data=json.loads(payload)
        if not isinstance(data,dict) or not isinstance(data.get('media_attachments',[]),list):raise HTTPException(502,'Unexpected status response.')
        if data.get('visibility')!='public':raise HTTPException(422,'Only public statuses are supported.')
        options=[];seen=set()
        for attachment in data.get('media_attachments',[])[:4]:
            if not isinstance(attachment,dict):continue
            url=attachment.get('url')
            if not isinstance(url,str) or url in seen:continue
            try:destination(url,deadline)
            except HTTPException:continue
            seen.add(url)
            options.append({'url':url,'type':str(attachment.get('type') or 'file')[:24], 'description':str(attachment.get('description') or '')[:160]})
        if not options:raise HTTPException(422,'No supported direct media attachments found on this public status.')
        return {'source':'mastodon.social','options':options}
    except HTTPException:raise
    except TimeoutError:raise HTTPException(504,'Source request timed out.')
    except (OSError,http.client.HTTPException,ValueError,TypeError,KeyError):
        if time.monotonic()>=deadline:raise HTTPException(504,'Source request timed out.')
        raise HTTPException(502,'Unable to read the public status.')
    finally:conn.close()

@app.post('/api/mastodon')
def mastodon(data:Input,request:Request):
    token=acquire(request)
    deadline=time.monotonic()+DEADLINE
    try:return mastodon_attachments(data.url,deadline)
    finally:release(token)

@app.post('/api/inspect')
def inspect(data:Input,request:Request):
    token=acquire(request)
    deadline=time.monotonic()+DEADLINE
    try:
        c,r,meta=source(data.url,'HEAD',deadline);c.close();return meta
    finally:release(token)

@app.post('/api/file')
def file(data:FileInput,request:Request):
    token=acquire(request)
    deadline=time.monotonic()+DEADLINE
    try:
        c,r,meta=source(data.url,'GET',deadline)
        if ((data.expected_name is not None and data.expected_name!=meta['name']) or
            (data.expected_mime is not None and data.expected_mime!=meta['mime']) or
            (data.expected_size is not None and data.expected_size!=meta['size'])):
            c.close()
            raise HTTPException(409,'The file changed since inspection. Inspect the link again.')
        check_text=None
        try:
            prefix=b''
            target=min(512,meta['size'])
            while len(prefix)<target:
                c.refresh_timeout()
                chunk=r.read1(target-len(prefix))
                if time.monotonic()>=deadline:raise HTTPException(504,'Source request timed out.')
                if not chunk:raise HTTPException(502,'Incomplete source transfer.')
                prefix+=chunk
            try:
                verify_prefix(meta['mime'],prefix,len(prefix)==meta['size'])
                check_text=text_stream_verifier(prefix,meta['mime']) if meta['mime'] in TEXT_MIMES else None
                if check_text and meta['mime']=='application/json' and len(prefix)==meta['size']:
                    # A JSON file fully contained in the prefix is validated before any headers are sent.
                    check_text(b'',final=True)
                    check_text=None
            except ValueError as error:raise HTTPException(422,str(error))
            guarded(lambda:quotas.reserve_bytes(token,peer_of(request),meta['size']))
        except TimeoutError:c.close();raise HTTPException(504,'Source request timed out.')
        except (OSError,http.client.HTTPException):
            c.close()
            if time.monotonic()>=deadline:raise HTTPException(504,'Source request timed out.')
            raise HTTPException(502,'Unable to read the source file.')
        except Exception:c.close();raise
    except Exception:release(token);raise
    def stream():
        held=b''
        try:
            left=meta['size']-len(prefix)
            if prefix:yield prefix
            while left:
                c.refresh_timeout()
                chunk=r.read1(min(65536,left))
                if time.monotonic()>=deadline:raise TimeoutError('Transfer deadline exceeded')
                if not chunk:raise IOError('Incomplete source transfer')
                if check_text:
                    try:check_text(chunk)
                    except ValueError as error:raise IOError(str(error))
                left-=len(chunk)
                if check_text:
                    # Hold the final bytes until UTF-8 validation finishes so a truncated tail is a broken transfer.
                    held+=chunk
                    if len(held)>4:yield held[:-4];held=held[-4:]
                else:yield chunk
            if check_text:
                try:check_text(b'',final=True)
                except ValueError as error:raise IOError(str(error))
                if held:yield held
        finally:c.close();release(token)
    try:return StreamingResponse(stream(),media_type='application/octet-stream',headers={'Content-Length':str(meta['size']),'Content-Disposition':"attachment; filename*=UTF-8''"+quote(meta['name']),'X-ShareSave-Name':quote(meta['name'],safe=''),'X-ShareSave-Mime':meta['mime'],'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
    except Exception:c.close();release(token);raise

@app.middleware('http')
async def headers(request,call_next):
    response=await call_next(request);response.headers['Referrer-Policy']='no-referrer';response.headers['X-Content-Type-Options']='nosniff';response.headers['X-Frame-Options']='DENY';response.headers['Permissions-Policy']='camera=(), microphone=(), geolocation=()';response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'";return response
@app.get('/share',include_in_schema=False)
def share():return FileResponse(ROOT/'index.html',headers={'Cache-Control':'no-store'})
app.mount('/',StaticFiles(directory=ROOT,html=True),name='web')
