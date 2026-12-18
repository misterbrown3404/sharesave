"""Bounded direct-file relay for public HTTPS files. Deploy only with egress isolation."""
import http.client, ipaddress, socket, ssl, re, threading, time, json, os, sqlite3, shutil, tempfile
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit, urljoin, unquote, quote
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.staticfiles import StaticFiles
from quotas import SharedQuota, QuotaExceeded
from content import SUPPORTED_MIMES, DANGEROUS_EXTENSIONS, TEXT_MIMES, verify_prefix, stream_verifier
from identity import trusted_networks, client_key
import resolver, ytdlp

ROOT=Path(__file__).parent/'web'
LIMIT=32*1024*1024
DEADLINE=45
SOCKET_TIMEOUT=12
DNS_WORKERS=4
quotas=SharedQuota(os.environ.get('SHARESAVE_QUOTA_DB','/tmp/sharesave-quota.sqlite3'))
TRUSTED_PROXIES=trusted_networks(os.environ.get('SHARESAVE_TRUSTED_PROXY_IPS',''))
TRUSTED_CLIENT_HEADER=os.environ.get('SHARESAVE_TRUSTED_CLIENT_HEADER','').strip().lower()
dns_slots=threading.BoundedSemaphore(DNS_WORKERS)
dns_pool=ThreadPoolExecutor(max_workers=DNS_WORKERS,thread_name_prefix='sharesave-dns')
app=FastAPI(title='ShareSave media resolver',docs_url=None,redoc_url=None)
class Input(BaseModel):
    url: str=Field(min_length=8,max_length=4096)

class FileInput(Input):
    expected_name: Optional[str]=Field(default=None,max_length=200)
    expected_mime: Optional[str]=Field(default=None,max_length=100)
    expected_size: Optional[int]=Field(default=None,ge=0,le=LIMIT)
    format_id: Optional[str]=Field(default=None,max_length=160)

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

def _validated_public_host(host,deadline):
    host=host.encode('idna').decode('ascii').rstrip('.')
    if not re.fullmatch(r'[A-Za-z0-9.-]+',host) or '.' not in host or len(host)>253 or any(not label or len(label)>63 for label in host.split('.')):
        raise ValueError()
    ips={r[4][0] for r in resolve_host(host,deadline)}
    if not ips or any(not ipaddress.ip_address(i).is_global or ipaddress.ip_address(i).is_multicast for i in ips):
        raise ValueError()
    return host,sorted(ips)[0]

def resolve_public_proxy(host,deadline):
    return _validated_public_host(host,deadline)[1]

def destination(raw,deadline=None):
    if deadline is None:deadline=time.monotonic()+DEADLINE
    try:
        u=urlsplit(raw)
        if u.scheme!='https' or not u.hostname or u.username or u.password or u.port not in (None,443) or '\\' in raw or u.fragment or any(ord(c)<32 or ord(c)==127 for c in raw):raise ValueError()
        host,ip=_validated_public_host(u.hostname,deadline)
        path=quote(u.path or '/',safe="/%:@!$&'()*+,;=-._~")+('?' + quote(u.query,safe="/%?:@!$&'()*+,;=-._~") if u.query else '')
        return host,ip,path
    except TimeoutError:raise
    except (ValueError,OSError,UnicodeError):raise HTTPException(400,'Use a public HTTPS direct-file link without credentials or custom ports.')

def _source_error(status,detail,final_url=None):
    error=HTTPException(status,detail)
    error.final_url=final_url
    return error

def source(raw,method,deadline=None,max_redirects=5):
    if deadline is None:deadline=time.monotonic()+DEADLINE
    current=raw; seen={raw}; hops=0
    while True:
        try:host,ip,path=destination(current,deadline)
        except TimeoutError:raise HTTPException(504,'Source request timed out.')
        try:conn=PinnedHTTPS(host,ip,deadline)
        except TimeoutError:raise HTTPException(504,'Source request timed out.')
        try:
            conn.request(method,path,headers={'User-Agent':'ShareSave/0.1','Accept-Encoding':'identity','Accept':'*/*','Connection':'close'})
            conn.refresh_timeout()
            r=conn.getresponse()
            remaining(deadline)
            if r.status in (301,302,303,307,308):
                location=r.getheader('Location')
                conn.close()
                if not isinstance(location,str) or not location or len(location)>4096 or any(ord(c)<32 or ord(c)==127 for c in location):
                    raise HTTPException(422,'Source redirect is invalid or missing.')
                if hops>=max_redirects:
                    raise HTTPException(422,'Source redirected too many times.')
                try:nxt=urljoin(current,location.strip())
                except ValueError:raise HTTPException(422,'Source redirect is invalid or missing.')
                if nxt in seen:
                    raise HTTPException(422,'Source redirect loop detected.')
                seen.add(nxt);current=nxt;hops+=1
                continue
            if r.status!=200:raise _source_error(422,'Source did not return a direct file. Protected pages and unsupported responses are not downloadable.',current)
            ct=(r.getheader('Content-Type') or '').split(';')[0].strip().lower()
            if ct not in SUPPORTED_MIMES:raise _source_error(422,'Unsupported file type or active web content.',current)
            lengths=r.msg.get_all('Content-Length') if hasattr(r,'msg') else None
            if lengths and len(lengths)!=1:raise _source_error(422,'Ambiguous file size.',current)
            rawlen=r.getheader('Content-Length'); size=int(rawlen) if rawlen is not None and re.fullmatch(r'[0-9]+',rawlen) else None
            if size is None or size<0:raise _source_error(422,'This build requires the source to provide a valid file size.',current)
            if size>LIMIT:raise _source_error(413,'File exceeds the 32 MiB limit of this starter.',current)
            if r.getheader('Transfer-Encoding') or r.getheader('Content-Range'):raise _source_error(422,'Chunked and partial upstream responses are not supported.',current)
            if r.getheader('Content-Encoding','identity').lower()!='identity':raise _source_error(422,'Compressed HTTP transfer is not supported.',current)
            name=unquote(urlsplit(current).path.rsplit('/',1)[-1]) or 'download'
            name=re.sub(r'[^\w.() -]','_',name).strip('. ')[:120] or 'download'
            if Path(name).suffix.lower() in DANGEROUS_EXTENSIONS:raise _source_error(422,'Executable and active web file names are not supported.',current)
            return conn,r,{'name':name,'host':host,'size':size,'mime':ct}
        except HTTPException:conn.close();raise
        except TimeoutError:conn.close();raise HTTPException(504,'Source request timed out.')
        except (OSError,http.client.HTTPException,ValueError,TypeError):
            conn.close()
            if time.monotonic()>=deadline:raise HTTPException(504,'Source request timed out.')
            raise HTTPException(502,'Unable to reach the source or read its file information.')

def peer_of(request):
    return client_key(request,TRUSTED_PROXIES,TRUSTED_CLIENT_HEADER)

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

def resolver_error(error):
    return HTTPException(error.status,detail={'code':error.code,'message':error.message})

def resolve_media_page(raw,deadline):
    binary=ytdlp.find_ytdlp()
    if not binary:
        raise resolver_error(resolver.ExtractionError('extractor_unavailable','Media extraction from web pages requires the yt-dlp extractor, which is not installed on this server.'))
    try:
        return ytdlp.metadata(raw,deadline,resolve_public_proxy,ytdlp_bin=binary)
    except resolver.ExtractionError as error:
        raise resolver_error(error)

def resolve_url(raw,deadline):
    try:destination(raw,deadline)
    except TimeoutError:raise HTTPException(504,'Source request timed out.')
    if resolver.is_mastodon_status(raw):
        return {'kind':'choices',**mastodon_attachments(raw,deadline)}
    if resolver.is_shared_or_media_page(raw):
        return resolve_media_page(raw,deadline)
    try:
        c,r,meta=source(raw,'HEAD',deadline);c.close()
        return {'kind':'file',**meta}
    except HTTPException as error:
        if error.status_code in (413,503,504):
            raise
        target=getattr(error,'final_url',None) or raw
        return resolve_media_page(target,deadline)

@app.post('/api/resolve')
def resolve(data:Input,request:Request):
    token=acquire(request)
    deadline=time.monotonic()+DEADLINE
    try:return resolve_url(data.url,deadline)
    finally:release(token)

@app.post('/api/inspect')
def inspect(data:Input,request:Request):
    token=acquire(request)
    deadline=time.monotonic()+DEADLINE
    try:
        c,r,meta=source(data.url,'HEAD',deadline);c.close();return meta
    finally:release(token)

def verify_local_file(path,mime,size):
    with open(path,'rb') as handle:
        prefix=handle.read(min(512,size))
        if len(prefix)!=min(512,size):raise ValueError('Incomplete media file.')
        verify_prefix(mime,prefix,len(prefix)==size)
        check=stream_verifier(prefix,mime,size)
        if check:
            left=size-len(prefix)
            while left:
                chunk=handle.read(min(65536,left))
                if not chunk:raise ValueError('Incomplete media file.')
                check(chunk);left-=len(chunk)
            check(b'',final=True)

def media_file(data,request,token,deadline):
    tempdir=None;path=None
    try:
        try:
            info=ytdlp.metadata(data.url,deadline,resolve_public_proxy)
            choice=next((f for f in info['formats'] if f['id']==data.format_id),None)
            if choice is None:
                raise resolver.ExtractionError('invalid_format','Choose one of the listed media formats.')
            item=ytdlp.download(data.url,data.format_id,deadline,resolve_public_proxy,platform=info['platform'])
        except resolver.ExtractionError as error:
            raise resolver_error(error)
        tempdir=item['tempdir'];path=Path(item['path'])
        meta={'name':item['name'],'host':urlsplit(data.url).hostname or 'media','size':item['size'],'mime':item['mime']}
        # Extractor sizes are advisory (HLS/merged output size can differ after remux).
        if ((data.expected_name is not None and data.expected_name!=meta['name']) or
            (data.expected_mime is not None and data.expected_mime!=meta['mime'])):
            raise HTTPException(409,'The file changed since inspection. Inspect the link again.')
        if meta['mime'] not in SUPPORTED_MIMES:
            raise HTTPException(422,detail={'code':'unsupported_container','message':'The extracted media container is not supported.'})
        try:verify_local_file(path,meta['mime'],meta['size'])
        except (ValueError,OSError):
            raise HTTPException(422,detail={'code':'invalid_media','message':'The extracted media did not pass content validation.'})
        guarded(lambda:quotas.reserve_bytes(token,peer_of(request),meta['size']))
    except Exception:
        if tempdir:shutil.rmtree(tempdir,ignore_errors=True)
        release(token)
        raise
    def stream_file():
        try:
            with open(path,'rb') as handle:
                while True:
                    chunk=handle.read(65536)
                    if not chunk:break
                    yield chunk
        finally:
            shutil.rmtree(tempdir,ignore_errors=True)
            release(token)
    return StreamingResponse(stream_file(),media_type='application/octet-stream',headers={'Content-Length':str(meta['size']),'Content-Disposition':"attachment; filename*=UTF-8''"+quote(meta['name']),'X-ShareSave-Name':quote(meta['name'],safe=''),'X-ShareSave-Mime':meta['mime'],'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

@app.post('/api/file')
def file(data:FileInput,request:Request):
    token=acquire(request)
    deadline=time.monotonic()+DEADLINE
    if data.format_id is not None:
        return media_file(data,request,token,deadline)
    try:
        c,r,meta=source(data.url,'GET',deadline)
        if ((data.expected_name is not None and data.expected_name!=meta['name']) or
            (data.expected_mime is not None and data.expected_mime!=meta['mime']) or
            (data.expected_size is not None and data.expected_size!=meta['size'])):
            c.close()
            raise HTTPException(409,'The file changed since inspection. Inspect the link again.')
        check_stream=None
        hold_tail=meta['mime'] in TEXT_MIMES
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
                check_stream=stream_verifier(prefix,meta['mime'],meta['size'])
                if check_stream and len(prefix)==meta['size']:
                    # A complete response is finalized before headers are sent.
                    check_stream(b'',final=True)
                    check_stream=None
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
                if check_stream:
                    try:check_stream(chunk)
                    except ValueError as error:raise IOError(str(error))
                left-=len(chunk)
                if check_stream and hold_tail:
                    # Hold the final bytes until UTF-8 validation finishes so a truncated tail is a broken transfer.
                    held+=chunk
                    if len(held)>4:yield held[:-4];held=held[-4:]
                else:yield chunk
            if check_stream:
                try:check_stream(b'',final=True)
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
