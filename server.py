from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Condition, Lock
from urllib.parse import parse_qs, unquote, urlsplit
import argparse, functools, hashlib, json, mimetypes, os, re, shutil, sys, webbrowser

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT/".deps"))
from quality import analyze, run
from script_match import parse_script

EXTENSIONS={".mp4",".mov",".m4v",".webm",".mkv"}
JOBS={}
FILES={}
SCRIPTS={}
LOCK=Lock()
PAUSE=Condition(LOCK)
PAUSED_BATCHES=set()
POOL=ThreadPoolExecutor(max_workers=5)
RUNTIME=TemporaryDirectory(prefix="film-qc-")
DATA=Path(RUNTIME.name)
SCRIPT_LIBRARY=(ROOT.parent.parent/"work"/"script-library") if (ROOT.parent.parent/"work").is_dir() else ROOT/".scripts"

def saved_script(key):
    if not isinstance(key,str) or not re.fullmatch(r"[a-f0-9]{24}",key):
        return None
    with LOCK:
        if key not in SCRIPTS:
            try:
                SCRIPTS[key]=json.loads((SCRIPT_LIBRARY/f"{key}.json").read_text(encoding="utf-8"))
            except (FileNotFoundError,ValueError):
                return None
        return SCRIPTS[key]

def script_metadata(key,record):
    episodes=record["data"]
    return {"id":key,"name":record["name"],"episodes":len(episodes),
            "numbered":sum(e["number"] is not None for e in episodes),"lines":sum(len(e["lines"]) for e in episodes)}

def scan(key, path, config, batch):
    def checkpoint():
        with PAUSE:
            if batch in PAUSED_BATCHES:
                JOBS[key]["paused"]=True
                PAUSE.wait_for(lambda: batch not in PAUSED_BATCHES)
                JOBS[key].pop("paused",None)

    def progress(value, message):
        with LOCK:
            JOBS[key].update(progress=value, message=message)
        checkpoint()
    try:
        folder=DATA/key
        folder.mkdir()
        reference=saved_script(config["script"])
        result=analyze(path,folder,reference["data"] if reference else None,config["subtitles"],config["band"],progress,
                       speech_review=config["speech_review"],checkpoint=checkpoint)
        checkpoint()
        with LOCK:
            JOBS[key].update(state="done", progress=100, message="检查完成", result=result)
    except Exception as e:
        with LOCK:
            JOBS[key].update(state="error",message=str(e))

class Handler(SimpleHTTPRequestHandler):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,directory=str(ROOT/"web"),**kwargs)

    def response(self,status,body,mime="application/json; charset=utf-8"):
        if isinstance(body,dict):
            body=json.dumps(body,ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type",mime)
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.end_headers()
        if self.command!="HEAD":
            self.wfile.write(body)

    def do_GET(self):
        route=urlsplit(self.path)
        parts=route.path.strip("/").split("/")
        if len(parts)==3 and parts[:2]==["api","jobs"]:
            with LOCK:
                item=JOBS.get(parts[2],{}).copy()
            return self.response(200 if item else 404,item)
        if len(parts)==3 and parts[:2]==["api","scripts"]:
            script=saved_script(parts[2])
            return self.response(200,script_metadata(parts[2],script)) if script else self.response(404,{"error":"未找到已导入剧本"})
        if len(parts)==3 and parts[:2]==["api","media"]:
            return self.media(FILES.get(parts[2]))
        if len(parts)==4 and parts[:2]==["api","frame"]:
            path=FILES.get(parts[2])
            if not path or not parts[3].isdigit():
                return self.response(404,{"error":"找不到画面"})
            index=int(parts[3])
            still=DATA/f"{parts[2]}-{index}.jpg"
            try:
                if not still.exists():
                    data,_=run("-loglevel","error","-i",path,"-map","0:v:0","-an","-vf",
                        f"select=eq(n\\,{index}),scale=-2:540","-frames:v","1","-c:v","mjpeg","-q:v","3","-f","image2pipe","-")
                    if not data:
                        return self.response(404,{"error":"找不到画面"})
                    still.write_bytes(data)
                return self.response(200,still.read_bytes(),"image/jpeg")
            except Exception:
                return self.response(500,{"error":"画面提取失败"})
        if route.path in ("/","/index.html","/app.js","/style.css"):
            return super().do_GET()
        return self.response(404,{"error":"页面不存在"})

    def media(self,path):
        if not path or not path.is_file():
            return self.response(404,{"error":"找不到视频"})
        size=path.stat().st_size
        start,end=0,size-1
        raw=self.headers.get("Range")
        if raw:
            match=re.fullmatch(r"bytes=(\d*)-(\d*)",raw)
            if not match or not any(match.groups()):
                return self.invalid_range(size)
            if match[1]:
                start=int(match[1])
                if match[2]:
                    end=min(end,int(match[2]))
            else:
                start=max(0,size-int(match[2]))
            if start>end or start>=size:
                return self.invalid_range(size)
        self.send_response(206 if raw else 200)
        self.send_header("Content-Type",mimetypes.guess_type(path.name)[0] or "video/mp4")
        self.send_header("Accept-Ranges","bytes")
        self.send_header("Content-Length",str(end-start+1))
        if raw:
            self.send_header("Content-Range",f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command=="HEAD":
            return
        try:
            with path.open("rb") as stream:
                stream.seek(start)
                remaining=end-start+1
                while remaining and (block:=stream.read(min(remaining,1024*256))):
                    self.wfile.write(block)
                    remaining-=len(block)
        except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError):
            pass

    def invalid_range(self,size):
        self.send_response(416)
        self.send_header("Content-Range",f"bytes */{size}")
        self.send_header("Content-Length","0")
        self.end_headers()

    def do_HEAD(self):
        parts=urlsplit(self.path).path.strip("/").split("/")
        if len(parts)==3 and parts[:2]==["api","media"]:
            return self.media(FILES.get(parts[2]))
        return self.response(404,{})

    def do_POST(self):
        if self.headers.get("Sec-Fetch-Site") not in (None,"same-origin","none"):
            return self.response(403,{"error":"仅允许本机页面发起检查"})
        control=re.fullmatch(r"/api/batches/([a-f0-9]{32})/(pause|resume)",self.path)
        if control:
            batch, action=control.groups()
            with PAUSE:
                if action=="pause":
                    PAUSED_BATCHES.add(batch)
                else:
                    PAUSED_BATCHES.discard(batch)
                    PAUSE.notify_all()
            return self.response(200,{"paused":action=="pause"})
        try:
            length=int(self.headers.get("Content-Length",0))
            if self.path=="/api/videos":
                return self.upload(length)
            if self.path=="/api/scripts":
                return self.upload_script(length)
            if self.path!="/api/jobs" or not (0<length<=32_000):
                return self.response(400,{"error":"检测请求无效"})
            obj=json.loads(self.rfile.read(length))
            batch=obj.get("batch")
            if batch is not None and (not isinstance(batch,str) or not re.fullmatch(r"[a-f0-9]{32}",batch)):
                return self.response(400,{"error":"检测批次无效"})
            file_id=obj.get("id")
            path=FILES.get(file_id)
            if not path:
                return self.response(404,{"error":"请先选择成片"})
            band=list(map(float,obj.get("band",[.55,.99])))
            if len(band)!=2 or not (.05<=band[0]<=.80 and band[0]+.10<=band[1]<=1):
                return self.response(400,{"error":"字幕区域超出范围"})
            script_id=obj.get("scriptId")
            if script_id is not None and not saved_script(script_id):
                return self.response(404,{"error":"剧本已失效，请重新导入"})
            config={"script":script_id,"band":band,"subtitles":bool(obj.get("subtitles",True)),
                    "speech_review":bool(obj.get("speechReview",False))}
            fingerprint={"id":file_id,"last":path.stat().st_mtime_ns,**config}
            if batch is not None:
                fingerprint["batch"]=batch
            key=hashlib.sha256(json.dumps(fingerprint,sort_keys=True).encode()).hexdigest()[:20]
            with LOCK:
                if key not in JOBS or JOBS[key]["state"]=="error":
                    JOBS[key]={"state":"running","progress":0,"message":"等待检测"}
                    if (DATA/key).exists():
                        shutil.rmtree(DATA/key)
                    POOL.submit(scan,key,path,config,batch)
            return self.response(202,{"id":key})
        except (ValueError,TypeError,OSError,AttributeError) as e:
            return self.response(400,{"error":str(e)})

    def upload_script(self,length):
        name=unquote(self.headers.get("X-Filename",""))
        if not 0<length<=5_000_000:
            return self.response(400,{"error":"请选择 5 MB 以内的剧本"})
        data=self.rfile.read(length)
        if len(data)!=length:
            return self.response(400,{"error":"剧本读取中断，请重新导入"})
        episodes=parse_script(name,data)
        key=hashlib.sha256(Path(name).suffix.lower().encode()+data).hexdigest()[:24]
        record={"name":Path(name).name,"data":episodes}
        SCRIPT_LIBRARY.mkdir(parents=True,exist_ok=True)
        with NamedTemporaryFile(mode="w",encoding="utf-8",dir=SCRIPT_LIBRARY,delete=False) as stream:
            temporary=Path(stream.name)
            json.dump(record,stream,ensure_ascii=False)
        try:
            os.replace(temporary,SCRIPT_LIBRARY/f"{key}.json")
        finally:
            temporary.unlink(missing_ok=True)
        with LOCK:
            SCRIPTS[key]=record
        return self.response(201,script_metadata(key,record))

    def upload(self,length):
        from uuid import uuid4
        name=unquote(self.headers.get("X-Filename",""))
        suffix=Path(name).suffix.lower()
        if not 0<length<=4*1024**3 or suffix not in EXTENSIONS:
            return self.response(400,{"error":"请选择 4 GB 以内的 MP4、MOV、M4V、WebM 或 MKV"})
        key=uuid4().hex
        path=DATA/f"{key}{suffix}"
        try:
            with path.open("wb") as stream:
                while length:
                    block=self.rfile.read(min(length,1024*1024))
                    if not block:
                        raise OSError("视频传输中断")
                    stream.write(block)
                    length-=len(block)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        FILES[key]=path
        return self.response(201,{"id":key,"name":name})

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--port",type=int,default=8765)
    parser.add_argument("--open",action="store_true")
    args=parser.parse_args()
    url=f"http://127.0.0.1:{args.port}/"
    try:
        server=ThreadingHTTPServer(("127.0.0.1",args.port),Handler)
    except OSError:
        if args.open:
            import urllib.request
            with urllib.request.urlopen(url,timeout=2) as reply:
                if b"film-qc-local" in reply.read():
                    webbrowser.open(url)
                    return
        raise
    with server:
        print(f"Local: {url}",flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            with PAUSE:
                PAUSED_BATCHES.clear()
                PAUSE.notify_all()
            POOL.shutdown(cancel_futures=True)

if __name__=="__main__":
    main()
