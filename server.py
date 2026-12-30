"""Bounded direct-file relay for public HTTPS files. Deploy only with egress isolation."""
import http.client, ipaddress, socket, ssl, re, threading, time, json, os, sqlite3, shutil, tempfile
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit, urljoin, unquote, quote
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler, http_exception_handler
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from pydantic import BaseModel, Field, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles
from quotas import SharedQuota, QuotaExceeded
from content import SUPPORTED_MIMES, DANGEROUS_EXTENSIONS, TEXT_MIMES, verify_prefix, stream_verifier
from identity import trusted_networks, client_key
import resolver, ytdlp, shortcuts, observability

ROOT=Path(__file__).parent/'web'
LIMIT=32*1024*1024
MAX_REQUEST_BODY=64*1024
MAX_THUMBNAIL_BYTES=2*1024*1024
THUMBNAIL_DEADLINE=8
THUMBNAIL_MIMES={'image/jpeg','image/png','image/webp','image/gif'}
DEADLINE=45
SOCKET_TIMEOUT=12
DNS_WORKERS=4
QUOTA_DB=os.environ.get('SHARESAVE_QUOTA_DB','/tmp/sharesave-quota.sqlite3')
quotas=SharedQuota(QUOTA_DB)
SHORTCUT_DB=os.environ.get('SHARESAVE_SHORTCUT_DB') or str(Path(QUOTA_DB).with_name('sharesave-shortcuts.sqlite3'))
SHORTCUT_TMP=os.environ.get('SHARESAVE_SHORTCUT_TMP') or shortcuts.DEFAULT_TEMP_ROOT
shortcut_store=shortcuts.ShortcutStore(SHORTCUT_DB,SHORTCUT_TMP)
shortcut_store.recover()
shortcut_pool=ThreadPoolExecutor(max_workers=2,thread_name_prefix='sharesave-shortcut')
shortcut_slots=threading.BoundedSemaphore(2)
TRUSTED_PROXIES=trusted_networks(os.environ.get('SHARESAVE_TRUSTED_PROXY_IPS',''))
TRUSTED_CLIENT_HEADER=os.environ.get('SHARESAVE_TRUSTED_CLIENT_HEADER','').strip().lower()
dns_slots=threading.BoundedSemaphore(DNS_WORKERS)
dns_pool=ThreadPoolExecutor(max_workers=DNS_WORKERS,thread_name_prefix='sharesave-dns')
metrics=observability.Metrics()

class RequestBodyLimit:
    def __init__(self, app, max_bytes=MAX_REQUEST_BODY):
        self.app=app;self.max_bytes=max_bytes
    async def __call__(self, scope, receive, send):
        if scope.get('type')!='http':
            return await self.app(scope,receive,send)
        for name,value in scope.get('headers') or []:
            if name.lower()==b'content-length':
                try:length=int(value)
                except ValueError:length=None
                if length is None or length>self.max_bytes:
                    return await self.reject(send)
        chunks=[];total=0
        while True:
            message=await receive()
            if message.get('type')!='http.request':return
            chunk=message.get('body',b'')
            total+=len(chunk)
            if total>self.max_bytes:return await self.reject(send)
            chunks.append(chunk)
            if not message.get('more_body',False):break
        body=b''.join(chunks);replayed=False
        async def replay():
            nonlocal replayed
            if not replayed:
                replayed=True
                return {'type':'http.request','body':body,'more_body':False}
            return await receive()
        await self.app(scope,replay,send)
    async def reject(self, send):
        body=json.dumps({'ok':False,'status':'failed','error':{'code':'request_too_large','message':'Request body exceeds the 64 KiB limit.'}}).encode()
        await send({'type':'http.response.start','status':413,'headers':[
            (b'content-type',b'application/json'),(b'content-length',str(len(body)).encode()),
            (b'cache-control',b'no-store')]})
        await send({'type':'http.response.body','body':body})

app=FastAPI(title='ShareSave media resolver',docs_url=None,redoc_url=None)
app.add_middleware(RequestBodyLimit,max_bytes=MAX_REQUEST_BODY)
class Input(BaseModel):
    url: str=Field(min_length=8,max_length=4096)

class FileInput(Input):
    expected_name: Optional[str]=Field(default=None,max_length=200)
    expected_mime: Optional[str]=Field(default=None,max_length=100)
    expected_size: Optional[int]=Field(default=None,ge=0,le=LIMIT)
    format_id: Optional[str]=Field(default=None,max_length=160)

class ThumbnailInput(Input):
    url: str=Field(min_length=8,max_length=4096)

class ShortcutInput(Input):
    format_id: Optional[str]=Field(default=None,max_length=160)
    prefer: Optional[str]=Field(default=None,pattern=r'^(best|compact|audio)$')
    resolution: Optional[str]=Field(default=None,pattern=r'^(best|1080|720|480|360|compact|audio)$')
    format: Optional[str]=Field(default=None,pattern=r'^(auto|mp4|webm|m4a|mp3|ogg|oga|mov|wav|flac)$')
    idempotency_key: Optional[str]=Field(default=None,min_length=1,max_length=64,pattern=r'^[A-Za-z0-9._:-]+$')
    async_mode: bool=Field(default=False,alias='async')
    model_config=ConfigDict(populate_by_name=True)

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
    # Prefer IPv4 when a host publishes both families: IPv6 egress is unavailable in
    # some container networks, and a single answer is pinned for the connection.
    ipv4=sorted(i for i in ips if ipaddress.ip_address(i).version==4)
    ipv6=sorted(i for i in ips if ipaddress.ip_address(i).version==6)
    return host,(ipv4 or ipv6)[0]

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

class CleanupStreamingResponse(StreamingResponse):
    """Ensure cleanup runs even if the client disconnects before streaming starts."""
    def __init__(self,content,cleanup,**kwargs):
        super().__init__(content,**kwargs)
        self._cleanup=cleanup
    async def __call__(self,scope,receive,send):
        try:
            await super().__call__(scope,receive,send)
        finally:
            self._cleanup()

def thumbnail_error(status,code,message):
    return HTTPException(status,detail={'code':code,'message':message})

def thumbnail_bytes(raw,deadline):
    if not resolver.safe_thumbnail_url(raw):
        raise thumbnail_error(400,'invalid_url','Use an allowlisted public HTTPS thumbnail link.')
    try:
        host,ip,path=destination(raw,deadline)
    except TimeoutError:
        raise thumbnail_error(504,'timeout','Thumbnail request timed out.')
    try:
        conn=PinnedHTTPS(host,ip,deadline)
    except TimeoutError:
        raise thumbnail_error(504,'timeout','Thumbnail request timed out.')
    try:
        conn.request('GET',path,headers={'User-Agent':'ShareSave/0.1','Accept':'image/*','Accept-Encoding':'identity','Connection':'close'})
        conn.refresh_timeout()
        r=conn.getresponse()
        remaining(deadline)
        if r.status!=200:
            raise thumbnail_error(502,'upstream_error','The thumbnail source did not return an image.')
        if (r.getheader('Content-Encoding','identity') or 'identity').lower()!='identity':
            raise thumbnail_error(422,'invalid_media','Compressed thumbnail transfers are not supported.')
        lengths=r.msg.get_all('Content-Length') if hasattr(r,'msg') else None
        if lengths and len(lengths)!=1:
            raise thumbnail_error(502,'upstream_error','Ambiguous thumbnail response length.')
        rawlen=r.getheader('Content-Length')
        declared=None
        if rawlen is not None:
            if not re.fullmatch(r'[0-9]+',rawlen):
                raise thumbnail_error(502,'upstream_error','Invalid thumbnail response length.')
            declared=int(rawlen)
            if declared<=0:
                raise thumbnail_error(422,'invalid_media','The thumbnail response was empty.')
            if declared>MAX_THUMBNAIL_BYTES:
                raise thumbnail_error(413,'file_too_large','The thumbnail exceeds the 2 MiB limit.')
        chunks=[];total=0
        try:
            if declared is not None:
                left=declared
                while left:
                    if time.monotonic()>=deadline:raise TimeoutError()
                    conn.refresh_timeout()
                    chunk=r.read(min(65536,left))
                    if not chunk:raise thumbnail_error(502,'upstream_error','Incomplete thumbnail response.')
                    chunks.append(chunk);left-=len(chunk)
                total=declared
            else:
                while True:
                    if time.monotonic()>=deadline:raise TimeoutError()
                    conn.refresh_timeout()
                    chunk=r.read(min(65536,MAX_THUMBNAIL_BYTES+1-total))
                    if not chunk:break
                    total+=len(chunk)
                    if total>MAX_THUMBNAIL_BYTES:
                        raise thumbnail_error(413,'file_too_large','The thumbnail exceeds the 2 MiB limit.')
                    chunks.append(chunk)
        except HTTPException:raise
        except TimeoutError:
            if time.monotonic()>=deadline:raise thumbnail_error(504,'timeout','Thumbnail request timed out.')
            raise thumbnail_error(502,'upstream_error','Unable to read the thumbnail.')
        except (OSError,http.client.HTTPException):
            if time.monotonic()>=deadline:raise thumbnail_error(504,'timeout','Thumbnail request timed out.')
            raise thumbnail_error(502,'upstream_error','Unable to read the thumbnail.')
        mime=(r.getheader('Content-Type') or '').split(';')[0].strip().lower()
        if mime not in THUMBNAIL_MIMES:
            raise thumbnail_error(422,'unsupported_container','The thumbnail response is not a supported image.')
        data=b''.join(chunks)
        if not data:
            raise thumbnail_error(422,'invalid_media','The thumbnail response was empty.')
        try:
            verify_prefix(mime,data,True)
            check=stream_verifier(data,mime,len(data))
            if check:
                check(b'',final=True)
        except ValueError:
            raise thumbnail_error(422,'invalid_media','The thumbnail did not pass image validation.')
        return mime,data
    except HTTPException:raise
    except TimeoutError:
        raise thumbnail_error(504,'timeout','Thumbnail request timed out.')
    except (OSError,http.client.HTTPException,ValueError,TypeError):
        if time.monotonic()>=deadline:raise thumbnail_error(504,'timeout','Thumbnail request timed out.')
        raise thumbnail_error(502,'upstream_error','Unable to reach the thumbnail source.')
    finally:
        conn.close()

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
    try:
        if resolver.platform_for(raw)=='youtube':
            raw=resolver.youtube_video_url(raw)
    except resolver.ExtractionError as error:
        raise resolver_error(error)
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

@app.post('/api/thumbnail')
def thumbnail(data:ThumbnailInput,request:Request):
    token=acquire(request)
    deadline=time.monotonic()+THUMBNAIL_DEADLINE
    try:
        mime,image=thumbnail_bytes(data.url,deadline)
    finally:release(token)
    return StreamingResponse(iter([image]),media_type=mime,headers={
        'Content-Length':str(len(image)),'Cache-Control':'no-store',
        'X-Content-Type-Options':'nosniff'})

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
        tempdir=item.get('tempdir') if isinstance(item,dict) else None
        if not isinstance(item,dict) or not isinstance(tempdir,str) or not tempdir or not isinstance(item.get('path'),str):
            raise resolver_error(resolver.ExtractionError('extraction_failed','The extractor did not return a staged media file.'))
        name=item.get('name');mime=item.get('mime');size=item.get('size')
        if not isinstance(name,str) or not isinstance(mime,str) or not isinstance(size,int) or isinstance(size,bool) or size<0:
            raise resolver_error(resolver.ExtractionError('extraction_failed','The extractor returned incomplete media metadata.'))
        try:
            root=Path(tempdir).resolve();raw=Path(item['path']);target=raw.resolve()
            target.relative_to(root)
        except (OSError,ValueError):
            raise resolver_error(resolver.ExtractionError('extraction_failed','The extractor returned an unexpected staged file layout.'))
        if raw.is_symlink() or not target.is_file():
            raise resolver_error(resolver.ExtractionError('extraction_failed','The extractor did not stage a regular media file.'))
        path=target
        try:actual_size=path.stat().st_size
        except OSError:
            raise resolver_error(resolver.ExtractionError('extraction_failed','The staged media file could not be read.'))
        if actual_size>LIMIT:
            raise resolver_error(resolver.ExtractionError('file_too_large','The media exceeds the 32 MiB limit.'))
        if actual_size<=0 or actual_size!=size:
            raise resolver_error(resolver.ExtractionError('extraction_failed','The staged media file did not match its reported size.'))
        meta={'name':name,'host':urlsplit(data.url).hostname or 'media','size':size,'mime':mime}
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
    cleanup_lock=threading.Lock();cleaned=[False]
    def cleanup():
        with cleanup_lock:
            if cleaned[0]:return
            cleaned[0]=True
        if tempdir:shutil.rmtree(tempdir,ignore_errors=True)
        release(token)
    def stream_file():
        try:
            with open(path,'rb') as handle:
                while True:
                    chunk=handle.read(65536)
                    if not chunk:break
                    yield chunk
        finally:
            cleanup()
    headers={'Content-Length':str(meta['size']),'Content-Disposition':"attachment; filename*=UTF-8''"+quote(meta['name']),'X-ShareSave-Name':quote(meta['name'],safe=''),'X-ShareSave-Mime':meta['mime'],'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'}
    try:
        return CleanupStreamingResponse(stream_file(),cleanup,media_type='application/octet-stream',headers=headers)
    except Exception:
        cleanup()
        raise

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
    cleanup_lock=threading.Lock();cleaned=[False]
    def cleanup():
        with cleanup_lock:
            if cleaned[0]:return
            cleaned[0]=True
        try:c.close()
        except OSError:pass
        release(token)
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
        finally:cleanup()
    headers={'Content-Length':str(meta['size']),'Content-Disposition':"attachment; filename*=UTF-8''"+quote(meta['name']),'X-ShareSave-Name':quote(meta['name'],safe=''),'X-ShareSave-Mime':meta['mime'],'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'}
    try:return CleanupStreamingResponse(stream(),cleanup,media_type='application/octet-stream',headers=headers)
    except Exception:cleanup();raise

def shortcut_http_error(error):
    detail=error.detail
    if error.status_code==400:code='invalid_url';message='Use a public HTTPS link without credentials or custom ports.'
    elif error.status_code==409:code='metadata_changed';message='The file changed since inspection. Inspect the link again.'
    elif error.status_code==413:code='file_too_large';message='File exceeds the 32 MiB limit.'
    elif error.status_code==429:code='rate_limited';message='Too many requests. Try again shortly.'
    elif error.status_code==503:code='server_busy';message='The server is busy. Try again shortly.'
    elif error.status_code==504:code='timeout';message='The source request timed out.'
    else:code='request_rejected';message='The request could not be completed.'
    if isinstance(detail,dict):
        code=str(detail.get('code') or code);message=str(detail.get('message') or message)
    elif isinstance(detail,str) and detail:message=detail
    retry=error.headers.get('Retry-After') if error.headers else None
    return shortcuts.ShortcutFailure(error.status_code,code,message,retry)

def normalize_shortcut_error(error):
    if isinstance(error,shortcuts.ShortcutFailure):return error
    if isinstance(error,HTTPException):return shortcut_http_error(error)
    if isinstance(error,resolver.ExtractionError):return shortcuts.ShortcutFailure(error.status,error.code,error.message)
    if isinstance(error,sqlite3.Error):return shortcuts.ShortcutFailure(503,'server_busy','The shortcut job store is unavailable. Try again shortly.',5)
    return shortcuts.ShortcutFailure(500,'server_error','The server could not prepare this download.')

@app.exception_handler(RequestValidationError)
async def shortcut_validation_handler(request,error):
    metrics.record_error('invalid_request')
    if not request.url.path.startswith('/api/shortcut'):
        return await request_validation_exception_handler(request,error)
    errors=error.errors();first=errors[0] if errors else {}
    if first.get('type')=='json_invalid':
        message='Invalid JSON request body.'
    else:
        loc='.'.join(str(part) for part in first.get('loc',()) if part!='body')
        message=f"Invalid request field '{loc}'." if loc else 'Invalid request body.'
    return JSONResponse(status_code=422,headers={'Cache-Control':'no-store'},content={
        'ok':False,'status':'failed','error':{'code':'invalid_request','message':message}})

@app.exception_handler(StarletteHTTPException)
async def observed_http_error(request,error):
    metrics.record_error(observability.http_error_code(error.status_code,error.detail))
    return await http_exception_handler(request,error)

@app.exception_handler(shortcuts.ShortcutFailure)
async def shortcut_failure_handler(request,error):
    metrics.record_error(error.code)
    status='expired' if error.status==410 else 'failed'
    content={'ok':False,'status':status,'error':{'code':error.code,'message':error.message}}
    if error.job_id:content['job_id']=error.job_id
    headers={'Cache-Control':'no-store'}
    if error.retry_after:headers['Retry-After']=str(error.retry_after)
    return JSONResponse(status_code=error.status,content=content,headers=headers)

def shortcut_peer(request):
    try:return peer_of(request)
    except HTTPException as error:raise shortcut_http_error(error)

def shortcut_acquire(request):
    peer=shortcut_peer(request)
    try:token=guarded(lambda:quotas.acquire(peer))
    except HTTPException as error:raise shortcut_http_error(error)
    return token,peer

def shortcut_public_base(request):
    configured=(os.environ.get('SHARESAVE_PUBLIC_BASE_URL') or '').strip()
    if configured:
        try:
            u=urlsplit(configured)
            host=(u.hostname or '').lower()
            if (u.scheme not in ('https','http') or not host or u.username or u.password or
                    u.query or u.fragment or u.path not in ('','/') or
                    any(c.isspace() for c in configured)):
                raise ValueError()
            if u.scheme=='http' and host not in ('localhost','127.0.0.1','::1'):
                raise ValueError()
            return configured.rstrip('/')
        except ValueError:
            raise shortcuts.ShortcutFailure(503,'misconfigured','SHARESAVE_PUBLIC_BASE_URL must be a public HTTPS origin.')
    raw=str(request.base_url);u=urlsplit(raw);host=(u.hostname or '').lower()
    if not host or (u.scheme!='https' and host not in ('localhost','127.0.0.1','::1','testserver')):
        raise shortcuts.ShortcutFailure(503,'misconfigured','Set SHARESAVE_PUBLIC_BASE_URL to this server’s public HTTPS origin.')
    return raw.rstrip('/')

def shortcut_status_url(request,job_id):
    return shortcut_public_base(request)+'/api/shortcut/job/'+quote(job_id,safe='')

def shortcut_ready_json(request,job):
    now=time.time();base=shortcut_public_base(request)
    return {
        'ok':True,'status':'ready','job_id':job['id'],
        'filename':job['name'],'mime_type':job['mime'],'size':job['size'],
        'download_url':base+'/api/shortcut/file/'+quote(job['token'],safe='')+'/'+quote(job['name'],safe=''),
        'expires_at':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(job['expires'])),
        'expires_in':max(0,int(job['expires']-now)),
        'save_to':shortcuts.safe_download_target(job['mime']),
        'kind':job['kind'],'source':job['source'],'platform_label':job['platform_label'],
        'title':job['title'],'format_id':job['format_id'],
        'status_url':shortcut_status_url(request,job['id']),
        'limit_bytes':LIMIT,
        'verification':'file_staged_unverified_save',
        'note':'Download download_url, then save to Photos or Files. ShareSave cannot verify the OS save.',
    }

def shortcut_pending_json(request,job,status='pending'):
    total=job.get('stage_total')
    total=int(total) if isinstance(total,int) and not isinstance(total,bool) and total>=0 else None
    staged=int(job.get('staged_bytes') or 0)
    return {'ok':True,'status':status,'job_id':job['id'],
            'status_url':shortcut_status_url(request,job['id']),'poll_after_ms':2000,
            'progress':{'phase':'staging' if status=='processing' else 'waiting',
                        'staged_bytes':max(0,staged),'total_bytes':total}}

def stage_direct(raw,deadline,job_dir,expected=None,progress=None):
    c,r,meta=source(raw,'GET',deadline)
    handle=None
    try:
        if expected:
            if ((expected.get('name') is not None and expected['name']!=meta['name']) or
                    (expected.get('mime') is not None and expected['mime']!=meta['mime']) or
                    (expected.get('size') is not None and expected['size']!=meta['size'])):
                raise HTTPException(409,'The file changed since inspection. Inspect the link again.')
        prefix=b'';target=min(512,meta['size'])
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
                check_stream(b'',final=True);check_stream=None
        except ValueError as error:raise HTTPException(422,str(error))
        handle=open(os.path.join(job_dir,'payload'),'wb')
        handle.write(prefix);left=meta['size']-len(prefix)
        written=len(prefix);last_report=[0.0]
        def report():
            now=time.monotonic()
            if written>=meta['size'] or now-last_report[0]>=0.25:
                last_report[0]=now
                if progress:progress(written,meta['size'])
        report()
        while left:
            c.refresh_timeout()
            chunk=r.read1(min(65536,left))
            if time.monotonic()>=deadline:raise HTTPException(504,'Source request timed out.')
            if not chunk:raise HTTPException(502,'Incomplete source transfer.')
            if check_stream:
                try:check_stream(chunk)
                except ValueError as error:raise HTTPException(422,str(error))
            handle.write(chunk);written+=len(chunk);left-=len(chunk)
            report()
        if check_stream:
            try:check_stream(b'',final=True)
            except ValueError as error:raise HTTPException(422,str(error))
        handle.close();handle=None
        return meta
    except HTTPException:raise
    except TimeoutError:raise HTTPException(504,'Source request timed out.')
    except (OSError,http.client.HTTPException):
        if time.monotonic()>=deadline:raise HTTPException(504,'Source request timed out.')
        raise HTTPException(502,'Unable to read the source file.')
    finally:
        if handle:
            try:handle.close()
            except OSError:pass
        c.close()

def stage_media(raw,info,format_id,deadline,job_dir,prefer=None,resolution=None,format_pref=None):
    formats=info.get('formats') or []
    if format_id:
        choice=next((f for f in formats if isinstance(f,dict) and f.get('id')==format_id),None)
        selector=format_id
    else:
        choice=resolver.select_preferred_format(formats,prefer=prefer,selected=info.get('selected'),
                                                resolution=resolution,format=format_pref)
        selector=choice.get('id') if isinstance(choice,dict) else info.get('selected')
    if choice is None:
        raise resolver.ExtractionError('invalid_format','Choose one of the listed media formats.')
    try:
        item=ytdlp.download(raw,selector,deadline,resolve_public_proxy,platform=info.get('platform'))
    except resolver.ExtractionError:raise
    tempbase=item.get('tempdir');path=Path(item['path'])
    try:
        if choice.get('name') is not None and choice['name']!=item['name']:
            raise HTTPException(409,'The file changed since inspection. Inspect the link again.')
        if choice.get('mime') is not None and choice['mime']!=item['mime']:
            raise HTTPException(409,'The file changed since inspection. Inspect the link again.')
        if item['mime'] not in SUPPORTED_MIMES:
            raise resolver.ExtractionError('unsupported_container','The extracted media container is not supported.')
        try:verify_local_file(path,item['mime'],item['size'])
        except (ValueError,OSError):
            raise resolver.ExtractionError('invalid_media','The extracted media did not pass content validation.')
        shutil.move(str(path),os.path.join(job_dir,'payload'))
        return {'kind':'media','name':item['name'],'mime':item['mime'],'size':item['size'],
                'source':info.get('platform') or 'media','platform_label':info.get('platform_label') or 'Web media',
                'title':info.get('title') or item['name'],'format_id':selector}
    finally:
        if tempbase:shutil.rmtree(tempbase,ignore_errors=True)

def prepare_shortcut_file(raw,format_id,deadline,job_dir,prefer=None,progress=None,resolution=None,format_pref=None):
    info=resolve_url(raw,deadline)
    kind=info.get('kind')
    if kind=='file':
        meta=stage_direct(raw,deadline,job_dir,expected=info,progress=progress)
        return {'kind':'file','name':meta['name'],'mime':meta['mime'],'size':meta['size'],
                'source':meta['host'],'platform_label':meta['host'],'title':meta['name'],'format_id':None}
    if kind=='choices':
        options=info.get('options') or []
        if not options or not isinstance(options[0],dict) or not options[0].get('url'):
            raise HTTPException(422,'No supported public attachments found on this status.')
        meta=stage_direct(options[0]['url'],deadline,job_dir,progress=progress)
        return {'kind':'file','name':meta['name'],'mime':meta['mime'],'size':meta['size'],
                'source':'mastodon.social','platform_label':'Mastodon','title':meta['name'],'format_id':None}
    if kind=='media':
        return stage_media(raw,info,format_id,deadline,job_dir,prefer=prefer,resolution=resolution,format_pref=format_pref)
    raise HTTPException(502,'The resolver returned an unexpected response.')

def execute_shortcut_job(job_id,peer,lease,raw,format_id,deadline,prefer=None,resolution=None,format_pref=None):
    job_dir=shortcut_store.new_job_dir(job_id)
    def report_progress(written,total):
        try:shortcut_store.set_progress(job_id,written,total)
        except sqlite3.Error:pass
    try:
        result=prepare_shortcut_file(raw,format_id,deadline,job_dir,prefer=prefer,progress=report_progress,
                                     resolution=resolution,format_pref=format_pref)
        try:guarded(lambda:quotas.reserve_bytes(lease,peer,result['size']))
        except HTTPException as error:raise shortcut_http_error(error)
        ready=shortcut_store.set_ready(job_id,tempdir=job_dir,ttl=shortcuts.link_ttl(),**result)
        if not ready:
            raise shortcuts.ShortcutFailure(410,'job_expired','This shortcut job expired before it was ready.')
        return ready
    except Exception:
        shutil.rmtree(job_dir,ignore_errors=True)
        raise

def run_async_shortcut(job_id,peer,lease,raw,format_id,prefer=None,resolution=None,format_pref=None):
    try:
        if not shortcut_store.set_processing(job_id):return
        deadline=time.monotonic()+DEADLINE
        execute_shortcut_job(job_id,peer,lease,raw,format_id,deadline,prefer=prefer,
                             resolution=resolution,format_pref=format_pref)
    except Exception as error:
        failure=normalize_shortcut_error(error)
        metrics.record_error(failure.code)
        try:shortcut_store.set_failed(job_id,failure.status,failure.code,failure.message,failure.retry_after)
        except sqlite3.Error:pass
    finally:
        release(lease);shortcut_slots.release()

@app.post('/api/shortcut/download')
def shortcut_download(data:ShortcutInput,request:Request):
    lease,peer=shortcut_acquire(request);job=None;submitted=False
    try:
        shortcut_public_base(request)
        if data.async_mode and data.idempotency_key:
            try:existing=shortcut_store.find_active_by_key(peer,data.idempotency_key)
            except sqlite3.Error:raise shortcuts.ShortcutFailure(503,'server_busy','The shortcut job store is unavailable. Try again shortly.',5)
            if existing:
                if existing['state']=='ready':
                    return JSONResponse(content=shortcut_ready_json(request,existing),headers={'Cache-Control':'no-store'})
                status='pending' if existing['state']=='queued' else 'processing'
                return JSONResponse(status_code=202,content=shortcut_pending_json(request,existing,status),headers={'Cache-Control':'no-store'})
        if data.async_mode:
            if not shortcut_slots.acquire(blocking=False):
                raise shortcuts.ShortcutFailure(503,'shortcut_busy','The server is busy preparing another shortcut download. Try again shortly.',5)
            try:
                job=shortcut_store.create_job(peer,data.url,data.format_id,state='queued',idempotency_key=data.idempotency_key)
                if job.get('deduplicated'):
                    shortcut_slots.release()
                    if job['state']=='ready':
                        return JSONResponse(content=shortcut_ready_json(request,job),headers={'Cache-Control':'no-store'})
                    status='pending' if job['state']=='queued' else 'processing'
                    return JSONResponse(status_code=202,content=shortcut_pending_json(request,job,status),headers={'Cache-Control':'no-store'})
                shortcut_pool.submit(run_async_shortcut,job['id'],peer,lease,data.url,data.format_id,
                                     data.prefer,data.resolution,data.format)
                submitted=True;lease=None
            except Exception:
                if not job or not job.get('deduplicated'):shortcut_slots.release()
                raise
            return JSONResponse(status_code=202,content=shortcut_pending_json(request,job),headers={'Cache-Control':'no-store'})
        if data.idempotency_key:
            try:existing=shortcut_store.find_active_by_key(peer,data.idempotency_key)
            except sqlite3.Error:raise shortcuts.ShortcutFailure(503,'server_busy','The shortcut job store is unavailable. Try again shortly.',5)
            if existing:
                if existing['state']=='ready':
                    return JSONResponse(content=shortcut_ready_json(request,existing),headers={'Cache-Control':'no-store'})
                raise shortcuts.ShortcutFailure(409,'duplicate_in_progress','An identical download is already being prepared. Use async polling or retry shortly.',2,existing['id'])
        job=shortcut_store.create_job(peer,data.url,data.format_id,state='processing',idempotency_key=data.idempotency_key)
        if job.get('deduplicated'):
            if job['state']=='ready':
                return JSONResponse(content=shortcut_ready_json(request,job),headers={'Cache-Control':'no-store'})
            raise shortcuts.ShortcutFailure(409,'duplicate_in_progress','An identical download is already being prepared. Use async polling or retry shortly.',2,job['id'])
        ready=execute_shortcut_job(job['id'],peer,lease,data.url,data.format_id,time.monotonic()+DEADLINE,
                                   prefer=data.prefer,resolution=data.resolution,format_pref=data.format)
        return JSONResponse(content=shortcut_ready_json(request,ready),headers={'Cache-Control':'no-store'})
    except Exception as error:
        failure=normalize_shortcut_error(error)
        if job and not failure.job_id:failure.job_id=job['id']
        if job and (not data.async_mode or not submitted) and not job.get('deduplicated'):
            try:shortcut_store.set_failed(job['id'],failure.status,failure.code,failure.message,failure.retry_after)
            except sqlite3.Error:pass
        raise failure
    finally:
        if lease is not None:release(lease)

@app.get('/api/shortcut/job/{job_id}')
def shortcut_job(job_id:str,request:Request):
    peer=shortcut_peer(request)
    try:status,row=shortcut_store.get_job(job_id,peer)
    except sqlite3.Error:
        raise shortcuts.ShortcutFailure(503,'server_busy','The shortcut job store is unavailable. Try again shortly.',5)
    if status=='not_found':
        raise shortcuts.ShortcutFailure(404,'job_not_found','This shortcut job was not found.')
    if status=='expired':
        raise shortcuts.ShortcutFailure(410,'job_expired','This shortcut job has expired. Run the shortcut again.')
    if row['state']=='failed':
        headers={'Cache-Control':'no-store'}
        if row['error_retry_after']:headers['Retry-After']=str(row['error_retry_after'])
        return JSONResponse(status_code=row['error_status'] or 422,headers=headers,content={
            'ok':False,'status':'failed','job_id':row['id'],
            'error':{'code':row['error_code'] or 'extraction_failed',
                     'message':row['error_message'] or 'The download could not be prepared.'}})
    try:
        if row['state']=='ready':
            return JSONResponse(content=shortcut_ready_json(request,row),headers={'Cache-Control':'no-store'})
        return JSONResponse(content=shortcut_pending_json(request,row,'pending' if row['state']=='queued' else 'processing'),
                            headers={'Cache-Control':'no-store'})
    except shortcuts.ShortcutFailure as error:
        error.job_id=row['id'];raise

@app.get('/api/shortcut/file/{token}/{filename}')
def shortcut_file(token:str,filename:str,request:Request):
    if request.method=='HEAD':
        raise shortcuts.ShortcutFailure(405,'method_not_allowed','Use GET to download the staged file.')
    lease,peer=shortcut_acquire(request)
    row=None
    try:
        try:status,row=shortcut_store.claim(token,peer)
        except sqlite3.Error:
            raise shortcuts.ShortcutFailure(503,'server_busy','The shortcut job store is unavailable. Try again shortly.',5)
        if status=='not_found':
            raise shortcuts.ShortcutFailure(404,'link_not_found','This download link is not valid.')
        if status!='ok':
            raise shortcuts.ShortcutFailure(410,'link_expired','This download link has expired or was already used. Run the shortcut again.')
        path=Path(str(row.get('tempdir') or ''))/'payload'
        try:handle=open(path,'rb')
        except OSError:
            shortcut_store.mark_delivered(row['id'])
            raise shortcuts.ShortcutFailure(410,'link_expired','This download link has expired or was already used. Run the shortcut again.')
    except Exception:
        release(lease);raise
    size=int(row['size']);name=row['name'];mime=row['mime'];tempdir=row['tempdir'];job_id=row['id']
    def stream():
        try:
            left=size
            while left:
                chunk=handle.read(min(65536,left))
                if not chunk:raise IOError('Incomplete staged file.')
                left-=len(chunk)
                yield chunk
        finally:
            try:handle.close()
            except OSError:pass
            shutil.rmtree(tempdir,ignore_errors=True)
            shortcut_store.mark_delivered(job_id)
            release(lease)
    headers={'Content-Length':str(size),
             'Content-Disposition':"attachment; filename*=UTF-8''"+quote(name,safe=''),
             'X-ShareSave-Name':quote(name,safe=''),'X-ShareSave-Mime':mime,
             'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'}
    try:
        response=StreamingResponse(stream(),media_type=mime,headers=headers)
    except Exception:
        try:handle.close()
        except OSError:pass
        shutil.rmtree(tempdir,ignore_errors=True)
        shortcut_store.mark_delivered(job_id)
        release(lease);raise
    return response

@app.get('/api/ios/config')
def ios_config():
    url,error=shortcuts.ios_shortcut_link()
    return JSONResponse(headers={'Cache-Control':'no-store'},content={
        'configured':bool(url),'shortcut_url':url,'configuration_error':error,
        'api_endpoint':'/api/shortcut/download','method':'POST','async_supported':True,
        'recommended_mode':'async','poll_after_ms':2000,'max_poll_attempts':30,
        'prefer_options':['best','compact','audio'],'format_id_supported':True,
        'resolution_options':['best','1080','720','480','360','compact','audio'],
        'format_options':['auto','mp4','webm','m4a','mp3','ogg'],
        'idempotency_key_supported':True,'staging_progress_supported':True,
        'link_ttl_seconds':shortcuts.link_ttl(),'max_bytes':LIMIT,
        'save_targets':['photos','files'],
        'response_fields':['ok','status','job_id','status_url','filename','mime_type','size',
                           'download_url','expires_at','expires_in','save_to','progress',
                           'verification'],
        'note':'ShareSave stages and validates the file. Saving is performed by the Shortcut and cannot be verified by ShareSave.'})

def ops_error(status,code,message,headers=None):
    response_headers={'Cache-Control':'no-store'}
    if headers:response_headers.update(headers)
    return JSONResponse(status_code=status,headers=response_headers,content={
        'ok':False,'status':'failed','error':{'code':code,'message':message}})

@app.get('/healthz',include_in_schema=False)
def healthz():
    quota_state='ok';shortcut_state='ok';staging_state='ok'
    try:quotas.health()
    except (sqlite3.Error,OSError):quota_state='unavailable'
    db_ok,tmp_ok=shortcut_store.health()
    if not db_ok:shortcut_state='unavailable'
    if not tmp_ok:staging_state='unavailable'
    checks={'quota_store':quota_state,'shortcut_store':shortcut_state,'shortcut_staging':staging_state}
    ok=all(value=='ok' for value in checks.values())
    return JSONResponse(status_code=200 if ok else 503,headers={'Cache-Control':'no-store'},content={
        'ok':ok,'status':'ok' if ok else 'degraded','service':'sharesave','checks':checks})

@app.get('/api/ops/metrics',include_in_schema=False)
def ops_metrics(request:Request):
    token,error=observability.validate_ops_token(os.environ.get('SHARESAVE_OPS_TOKEN'))
    if error:
        metrics.record_error('misconfigured')
        return ops_error(503,'misconfigured','Operations metrics need a valid SHARESAVE_OPS_TOKEN.')
    if not token:
        metrics.record_error('not_found')
        return ops_error(404,'not_found','Not found.')
    auth_headers=request.headers.getlist('authorization')
    supplied=observability.authorization_token(auth_headers[0]) if len(auth_headers)==1 else None
    if not observability.token_matches(supplied,token):
        metrics.record_error('unauthorized')
        return ops_error(401,'unauthorized','Valid operations bearer token required.',{'WWW-Authenticate':'Bearer'})
    snapshot=metrics.snapshot()
    quota_state='ok';shortcut_state='ok';staging_state='ok'
    try:quotas.health()
    except (sqlite3.Error,OSError):quota_state='unavailable'
    db_ok,tmp_ok=shortcut_store.health()
    if not db_ok:shortcut_state='unavailable'
    if not tmp_ok:staging_state='unavailable'
    try:job_counts=shortcut_store.counts()
    except (sqlite3.Error,OSError):job_counts={}
    url,ios_error=shortcuts.ios_shortcut_link()
    snapshot.update({
        'ok':True,
        'service':'sharesave',
        'generated_at':observability.iso_utc(time.time()),
        'checks':{'quota_store':quota_state,'shortcut_store':shortcut_state,'shortcut_staging':staging_state},
        'shortcut_jobs':job_counts,
        'config':{
            'public_base_configured':bool((os.environ.get('SHARESAVE_PUBLIC_BASE_URL') or '').strip()),
            'ios_shortcut_configured':url is not None,
            'ios_shortcut_error':ios_error is not None,
            'trusted_client_header_configured':bool(TRUSTED_CLIENT_HEADER),
            'trusted_proxy_networks_configured':bool(TRUSTED_PROXIES),
            'ops_metrics_enabled':True,
        },
        'limits':{'max_file_bytes':LIMIT,'shortcut_slots':2},
        'retention':'Process counters reset on restart. Shortcut job rows expire after their TTL and tombstones purge after a grace period. No URLs, hosts, clients, filenames or tokens are recorded.',
    })
    return JSONResponse(headers={'Cache-Control':'no-store'},content=snapshot)

@app.get('/ios',include_in_schema=False)
def ios_page():
    return FileResponse(ROOT/'ios.html',media_type='text/html')

@app.middleware('http')
async def headers(request,call_next):
    started=time.perf_counter()
    try:response=await call_next(request)
    except Exception:
        metrics.record_request(request.method,request.url.path,500,(time.perf_counter()-started)*1000)
        metrics.record_error('server_error')
        raise
    response.headers['Referrer-Policy']='no-referrer';response.headers['X-Content-Type-Options']='nosniff';response.headers['X-Frame-Options']='DENY';response.headers['Permissions-Policy']='camera=(), microphone=(), geolocation=(), payment=(), usb=()';response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'";response.headers['Strict-Transport-Security']='max-age=31536000';response.headers['Cross-Origin-Opener-Policy']='same-origin';response.headers['Cross-Origin-Resource-Policy']='same-origin';response.headers['X-Permitted-Cross-Domain-Policies']='none'
    path=request.url.path
    if path=='/ios' or path=='/healthz' or path.startswith('/api/shortcut') or path.startswith('/api/ios') or path.startswith('/api/ops'):
        response.headers.setdefault('Cache-Control','no-store')
    metrics.record_request(request.method,path,response.status_code,(time.perf_counter()-started)*1000)
    return response
@app.get('/share',include_in_schema=False)
def share():return FileResponse(ROOT/'index.html',headers={'Cache-Control':'no-store'})
app.mount('/',StaticFiles(directory=ROOT,html=True),name='web')
