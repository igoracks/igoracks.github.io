import os, re, json, math, random, hashlib, unicodedata, subprocess, shutil, tempfile, secrets, threading, time, zipfile
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, FileResponse, Response, JSONResponse
import base64
app=FastAPI()
BASE=Path(os.getenv("RACKS_DATA","/tmp/racksclips"))
BASE.mkdir(parents=True,exist_ok=True)
jobs={}
lock=threading.Lock()
models={}
worker_lock=threading.Lock()

# Durable object storage is the source of truth. No permanent output on the VM.
from fastapi.responses import RedirectResponse
S3=None
BUCKET=os.getenv("RACKS_S3_BUCKET","")
STORAGE_OK=False
RESTORING=True
STORAGE_ERROR="Хранилище ещё не проверено"
STORE_LOCK=threading.RLock()
def s3():
    global S3
    if S3 is None:
        import boto3
        from botocore.config import Config
        if not all(os.getenv("RACKS_S3_"+k) for k in ("BUCKET","ENDPOINT","KEY","SECRET")):
            raise RuntimeError("Постоянное хранилище не подключено")
        S3=boto3.client("s3",endpoint_url=os.environ["RACKS_S3_ENDPOINT"],region_name=os.getenv("RACKS_S3_REGION","auto"),aws_access_key_id=os.environ["RACKS_S3_KEY"],aws_secret_access_key=os.environ["RACKS_S3_SECRET"],config=Config(signature_version="s3v4",s3={"addressing_style":os.getenv("RACKS_S3_STYLE","virtual") .replace("virtual-host","virtual")},connect_timeout=10,read_timeout=60,retries={"max_attempts":5,"mode":"standard"},request_checksum_calculation="when_required",response_checksum_validation="when_required"))
    return S3
def obj(j,name):return "jobs/"+j+"/"+name
def put_json(j,name,value):
    s3().put_object(Bucket=BUCKET,Key=obj(j,name),Body=json.dumps(value,ensure_ascii=False).encode("utf8"),ContentType="application/json")
def get_json(j,name):
    body=s3().get_object(Bucket=BUCKET,Key=obj(j,name))["Body"]
    try:return json.loads(body.read())
    finally:body.close()
def exists(j,name):
    from botocore.exceptions import ClientError
    try:s3().head_object(Bucket=BUCKET,Key=obj(j,name));return True
    except ClientError as e:
        if str(e.response["Error"]["Code"]) in ("404","NoSuchKey","NotFound"):return False
        raise
def upload_obj(j,name,path,ctype="application/octet-stream"):
    from boto3.s3.transfer import TransferConfig
    s3().upload_file(str(path),BUCKET,obj(j,name),ExtraArgs={"ContentType":ctype},Config=TransferConfig(multipart_threshold=8*1024**2,multipart_chunksize=8*1024**2,max_concurrency=1,use_threads=False))
    if s3().head_object(Bucket=BUCKET,Key=obj(j,name))["ContentLength"]!=path.stat().st_size:raise RuntimeError("Хранилище не подтвердило размер файла")
def fetch_obj(j,name,path):
    from boto3.s3.transfer import TransferConfig
    path.parent.mkdir(parents=True,exist_ok=True)
    if not path.is_file():
        s3().download_file(BUCKET,obj(j,name),str(path),Config=TransferConfig(max_concurrency=1,use_threads=False))
def signed(j,name,filename=None):
    params=dict(Bucket=BUCKET,Key=obj(j,name))
    if filename:params["ResponseContentDisposition"]='attachment; filename="'+filename+'"'
    return s3().generate_presigned_url("get_object",Params=params,ExpiresIn=3600)
def keys(prefix):
    for page in s3().get_paginator("list_objects_v2").paginate(Bucket=BUCKET,Prefix=prefix):
        for x in page.get("Contents",[]):yield x["Key"]
def save_state(j):
    with STORE_LOCK:
        with lock:state={k:v for k,v in jobs[j].items() if k!="render"}
        put_json(j,"state.json",state)
def require_storage():
    if not STORAGE_OK or RESTORING:raise HTTPException(503,"Постоянное хранилище ещё не готово. Генерация остановлена для защиты файлов.")
def verify_storage():
    global STORAGE_OK,STORAGE_ERROR
    try:
        key="health/"+secrets.token_hex(8)
        s3().put_object(Bucket=BUCKET,Key=key,Body=b"racks-storage-v1")
        body=s3().get_object(Bucket=BUCKET,Key=key)["Body"]
        try:assert body.read()==b"racks-storage-v1"
        finally:body.close()
        s3().delete_object(Bucket=BUCKET,Key=key)
        import io, urllib.request
        test="health-"+secrets.token_hex(8)
        name="videos/clip_001.mp4"
        try:
            s3().put_object(Bucket=BUCKET,Key=obj(test,name),Body=b"racks-zip-test")
            archive_remote(test,1)
            with urllib.request.urlopen(signed(test,"clips.zip","clips.zip"),timeout=30) as response:
                data=response.read()
            with zipfile.ZipFile(io.BytesIO(data)) as z:assert z.read("clip_001.mp4")==b"racks-zip-test"
            print("DURABLE ZIP VERIFIED: multipart archive and signed download",flush=True)
        finally:
            for name in ("videos/clip_001.mp4","clips.zip"):
                s3().delete_object(Bucket=BUCKET,Key=obj(test,name))
        STORAGE_OK=True;STORAGE_ERROR=""
        print("DURABLE STORAGE VERIFIED: write/read/delete",flush=True)
    except Exception as e:
        STORAGE_OK=False;STORAGE_ERROR=type(e).__name__
        print("DURABLE STORAGE FAILED:",type(e).__name__,flush=True)
    return STORAGE_OK
class MultipartZip:
    def __init__(self,j,name):
        self.key=obj(j,name);self.buf=bytearray();self.parts=[];self.pos=0;self.finished=False
        self.uid=s3().create_multipart_upload(Bucket=BUCKET,Key=self.key,ContentType="application/zip")["UploadId"]
    def tell(self):return self.pos
    def seek(self,*a):raise OSError("stream")
    def flush(self):pass
    def _part(self,data):
        n=len(self.parts)+1
        r=s3().upload_part(Bucket=BUCKET,Key=self.key,UploadId=self.uid,PartNumber=n,Body=data)
        self.parts.append({"PartNumber":n,"ETag":r["ETag"]})
    def write(self,b):
        self.buf.extend(b);self.pos+=len(b)
        while len(self.buf)>=8*1024**2:
            self._part(bytes(self.buf[:8*1024**2]));del self.buf[:8*1024**2]
        return len(b)
    def finish(self):
        if self.buf:self._part(bytes(self.buf));self.buf.clear()
        s3().complete_multipart_upload(Bucket=BUCKET,Key=self.key,UploadId=self.uid,MultipartUpload={"Parts":self.parts})
        self.finished=True
    def abort(self):
        if not self.finished:s3().abort_multipart_upload(Bucket=BUCKET,Key=self.key,UploadId=self.uid)
def archive_remote(j,count,archive_name="clips.zip"):
    sink=MultipartZip(j,archive_name)
    try:
        with zipfile.ZipFile(sink,"w",compression=zipfile.ZIP_STORED,allowZip64=True) as z:
            for i in range(1,count+1):
                name=f"clip_{i:03}.mp4"
                body=s3().get_object(Bucket=BUCKET,Key=obj(j,"videos/"+name))["Body"]
                try:
                    with z.open(name,"w",force_zip64=True) as out:
                        for block in body.iter_chunks(chunk_size=1024*1024):out.write(block)
                finally:body.close()
        sink.finish()
    except BaseException:
        sink.abort();raise
def restore_local(j,cfg):
    root=BASE/j;root.mkdir(exist_ok=True);(root/"backgrounds").mkdir(exist_ok=True)
    source=cfg.get("source_id",j)
    fetch_obj(source,"master.audio",root/"master.audio")
    if cfg.get("vocal"):fetch_obj(source,"vocal.audio",root/"vocal.audio")
    if cfg.get("background"):fetch_obj(source,"background.mp4",root/"backgrounds"/"background.mp4")
    return root
def migrate_rejected_project(j,state):
    if j!="2854cbce90430263714f9cf708418381" or state.get("engine") in ("motion-v2","motion-v3"):return state
    if state.get("status") not in ("complete","working") or (state.get("status")=="working" and not state.get("replacing_rejected")):return state
    if not exists(j,"master.audio") or not exists(j,"alignment-result.json") or not exists(j,"config.json"):raise RuntimeError("Исходник или таймкоды отсутствуют: удаление отменено")
    state.update(status="working",message="Обновление визуального движка: удаляю отклонённые ролики",done=0,replacing_rejected=True)
    put_json(j,"state.json",state)
    doomed=[k for k in keys(obj(j,"videos/")) if re.fullmatch(r"clip_\d{3}\.mp4",Path(k).name)]
    doomed.extend([obj(j,"clips.zip"),obj(j,"preview.mp4")])
    for key in doomed:s3().delete_object(Bucket=BUCKET,Key=key)
    if any(keys(obj(j,"videos/"))) or exists(j,"clips.zip"):raise RuntimeError("Удаление старых видео не подтверждено")
    state.update(engine="motion-v2",replacing_rejected=False,samples_ready=False,message="Старые ролики удалены. Создаю новые превью из сохранённых таймкодов")
    put_json(j,"state.json",state)
    print("REJECTED OUTPUTS DELETED:",len(doomed)-2,"MP4; archive removed; master and timing retained",flush=True)
    return state

def motion_preview_key(j,name):
    return "motion3/"+name if jobs.get(j,{}).get("engine")=="motion-v3" else name

def refresh_rejected_visuals(j,state):
    # Refresh only the reviewed project and never overwrite a saved batch.
    if j!="2854cbce90430263714f9cf708418381" or state.get("engine")!="motion-v2":return state
    if state.get("status") not in ("preview","error","working") or any(keys(obj(j,"videos/"))):return state
    if not exists(j,"alignment-result.json") or not exists(j,"master.audio"):return state
    state.update(engine="motion-v3",status="working",samples_ready=False,done=0,message="Новый визуальный движок: готовлю превью из сохранённой синхронизации")
    put_json(j,"state.json",state)
    print("VISUAL REFRESH QUEUED: existing song and alignment retained; old files untouched",flush=True)
    return state

def recover_jobs():
    global STORAGE_OK,RESTORING
    if not verify_storage():
        RESTORING=False;return
    active=[]
    try:
        for key in keys("jobs/"):
            if not re.fullmatch(r"jobs/(?:cap-)?[0-9a-f]{32}/state\.json",key):continue
            j=key.split("/")[1]
            state=get_json(j,"state.json")
            if not j.startswith("cap-"):continue
            with lock:jobs[j]=state
            if state.get("status")=="working":active.append(j)
        print("RESTORED JOBS:",len(jobs),flush=True)
    except Exception as e:
        STORAGE_OK=False;RESTORING=False;print("RESTORE FAILED:",type(e).__name__,flush=True);return
    RESTORING=False
    for j in active:
        try:
            cfg=get_json(j,"config.json")
            if j.startswith("cap-"):
                root=BASE/j;root.mkdir(exist_ok=True)
                fetch_obj(j,"input.video",root/"input.video")
                cap_process(j,root,cfg)
            elif jobs[j]["status"]=="batch":batch(j)
            else:first(j,None,None,cfg["lyrics"],cfg["artist"],cfg["title"],cfg["language"],cfg["model"],cfg["seconds"],1080)
        except Exception as e:
            update(j,status="error",message="Восстановление: "+str(e))
@app.on_event("startup")
def startup_storage():
    threading.Thread(target=recover_jobs,daemon=True).start()

def get_model(name):
    import torch, stable_whisper
    torch.set_num_threads(2)
    if name not in models:
        models.clear()
        models[name]=stable_whisper.load_model(name,device="cpu")
    return models[name]
@app.middleware("http")
async def auth(req:Request,call_next):
    if req.url.path in ("/healthz","/api/internal/qa/source","/api/internal/qa/result","/api/internal/qa/migrate"):return await call_next(req)
    if req.url.path.startswith("/api/jobs"):return JSONResponse({"detail":"Генератор клипов остановлен"},status_code=410)
    password=os.getenv("RACKS_PASSWORD","")
    if not password:return Response("Server configuration required",status_code=503)
    try:
        kind,value=req.headers.get("authorization","").split(" ",1)
        user,pw=base64.b64decode(value).decode().split(":",1)
        valid=kind.lower()=="basic" and secrets.compare_digest(user,"igoracks") and secrets.compare_digest(pw,password)
    except Exception:valid=False
    if not valid:return Response("Login required",status_code=401,headers={"WWW-Authenticate":'Basic realm="RACKSCLIPS", charset="UTF-8"'})
    return await call_next(req)
@app.get("/healthz")
def health():return {"ok":True,"version":"captions-1.1-chunked","storage":STORAGE_OK and not RESTORING}
@app.get("/",response_class=HTMLResponse)
def home():return (Path(__file__).parent/"captions.html").read_text(encoding="utf8")
def cmd(args,cwd=None):
    p=subprocess.run([str(x) for x in args],cwd=cwd,capture_output=True,text=True,timeout=900)
    if p.returncode:raise RuntimeError(p.stderr[-2500:])
    return p.stdout
def duration(p):
    return float(cmd(["ffprobe","-v","error","-show_entries","format=duration","-of","default=nw=1:nk=1",p]).strip())
def update(j,**kw):
    with lock: jobs[j].update(kw)
    if STORAGE_OK and ("status" in kw or "done" in kw or "alignment_report" in kw):save_state(j)

def lyric_norm(x):
    return "".join(c for c in unicodedata.normalize("NFKC",x).casefold().replace("ё","е") if c.isalnum())

def timed_tokens(result,length):
    out=[]
    for s in (result.segments if result is not None else []):
        for w in (s.words or []):
            k=lyric_norm(w.word)
            try:a=max(0.,float(w.start)); b=min(length,float(w.end))
            except (TypeError,ValueError):continue
            if k and math.isfinite(a+b) and b-a>=0.025 and b-a<=3.0:
                out.append((k,a,b))
    return out

def match_tokens(src,raw,forced=False):
    from difflib import SequenceMatcher
    keys=[lyric_norm(w) for _,w in src]
    other=[w[0] for w in raw]
    matched={}
    if forced:
        # Character equivalence handles differences in tokenization, e.g. Head Hunter.
        chars=[]; ends=[]
        for k,a,b in raw:
            for i in range(len(k)):
                chars.append(a+(b-a)*i/len(k))
                ends.append(a+(b-a)*(i+1)/len(k))
        if "".join(keys)=="".join(other):
            p=0
            for i,k in enumerate(keys):
                q=p+len(k)
                if q>p:matched[i]=(chars[p],ends[q-1],"forced")
                p=q
            return matched
    for a,b,n in SequenceMatcher(None,keys,other,autojunk=False).get_matching_blocks():
        for i in range(n):
            # A lone short word is a weak anchor in a repeated chorus.
            if not forced and n==1 and (len(keys[a+i])<5 or keys.count(keys[a+i])>1):continue
            _,start,end=raw[b+i]
            if not matched or start>=list(matched.values())[-1][1]-.08:
                matched[a+i]=(start,end,"forced" if forced else "anchor")
    return matched

def recover_timing(src,raw,model,audio,length,language,work,notify):
    matched=match_tokens(src,raw,forced=False)
    anchors=len(matched)
    if not anchors:return matched,anchors
    pairs=sorted(matched)
    # Fill bounded gaps only, never extrapolate a missing verse over the whole song.
    work=Path(work)
    attempts=0
    for left,right in zip([-1]+pairs,pairs+[len(src)]):
        n=right-left-1
        if not n:continue
        a=matched[left][1] if left>=0 else 0.
        b=matched[right][0] if right<len(src) else length
        if b-a<max(.06*n,.08) or b-a>min(12.,max(2.5,n*1.0)) or n>24:continue
        if n<=3 and b-a<=2.5 and left>=0 and right<len(src):
            weights=[max(2,len(lyric_norm(src[i][1]))) for i in range(left+1,right)]
            total=sum(weights); t=a
            for i,w in zip(range(left+1,right),weights):
                e=t+(b-a)*w/total;matched[i]=(t,e,"estimated");t=e
            continue
        if attempts>=24:continue
        attempts+=1
        notify("Уточняю таймкоды между опорными словами · "+str(attempts))
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            wav=Path(tmp)/"part.wav"
            cmd(["ffmpeg","-hide_banner","-loglevel","error","-y","-ss",str(a),"-i",audio,"-t",str(b-a),"-vn","-ac","1","-ar","16000",wav])
            sub=src[left+1:right]
            guide=" ".join(w for _,w in sub)
            try:
                res=model.align(str(wav),guide,language=language,original_split=True,remove_instant_words=False,verbose=False)
                found=match_tokens(sub,timed_tokens(res,b-a),forced=True)
            except Exception as e:
                print("Local alignment failed:",str(e)[:250],flush=True);continue
            # Only accept a local alignment if most words fit in the known time window.
            if len(found)<math.ceil(n*.8):continue
            for i,(s,e,_) in found.items():
                matched[left+1+i]=(a+s,a+e,"local")
    return matched,anchors

def build_word_records(src,matched,length):
    words=[];run=-1;prev=-2;last=-1.
    for i,(line,w) in enumerate(src):
        if i not in matched:continue
        a,b,method=matched[i]
        a=max(0.,a);b=min(length,b)
        if a<last-.12 or b-a<.025:continue
        a=max(a,last) if i==prev+1 else a
        if b-a<.025:continue
        if i!=prev+1:run+=1
        words.append(dict(word=w,line=line,start=a,end=b,run=run,index=i,method=method))
        last=b;prev=i
    return words

def alignment_selftest():
    src=[(0,"Привет"),(0,"HeadHunter’е"),(1,"мир!")]
    x=match_tokens(src,[("привет",0,.4),("head",.4,.7),("hunterе",.7,1.1),("мир",1.1,1.4)],forced=True)
    assert len(x)==3 and build_word_records(src,x,2)[1]["word"]=="HeadHunter’е"
    src=[(0,"слово"),(0,"пропуск"),(0,"здесь"),(1,"ещё")]
    x=match_tokens(src,[("слово",0,.4),("здесь",1,1.4),("ещё",1.4,1.8)])
    assert 1 not in x and build_word_records(src,x,2)[-1]["run"]==1



def exact_windows(words,length,seconds):
    if length+0.001<seconds:
        raise ValueError(f"Песня короче {seconds} секунд. Выбери меньшую длительность.")
    last=max(0.,length-seconds)
    starts={0.,last}
    for w in words:
        starts.add(round(max(0.,min(last,w["start"]-.08)),3))
    def score(s):
        return sum(min(s+seconds,w["end"])-max(s,w["start"]) for w in words if w["end"]>s and w["start"]<s+seconds)
    ranked=sorted(((s,score(s)) for s in starts),key=lambda x:(-x[1],x[0]))
    if not ranked or ranked[0][1]<=0:raise ValueError("Нет размеченных слов")
    # First preview uses the densest region. Other clips use other useful windows.
    useful=[s for s,c in ranked if c>=ranked[0][1]*.55]
    first=useful[0]; rest=useful[1:];random.Random(917).shuffle(rest)
    return [first]+rest

def popart_events(duration,seed):
    rng=random.Random(9921+seed)
    palettes=[
      ("#16131F","#F6C744","#F04D77","#79E3DB"),
      ("#171626","#FA6E38","#F9D85D","#8EA7FF"),
      ("#121B23","#70E0B0","#F7CB4D","#F56D83"),
      ("#191626","#BA9AFF","#FF6F8D","#F6E24C"),
      ("#121B24","#5AC6FF","#FCE15C","#FD7859"),
      ("#181717","#F4DB5C","#E9EFE9","#F65052")]
    def asscolor(c):return "&H"+c[5:7]+c[3:5]+c[1:3]+"&"
    def stamp(t):
        n=round(t*100);h,n=divmod(n,360000);m,n=divmod(n,6000);s,c=divmod(n,100)
        return f"{h}:{m:02}:{s:02}.{c:02}"
    events=[]
    def vector(a,b,layer,path,fill,outline="#13121A",border=0,x=0,y=0,x2=None,y2=None,extra=""):
        pos=rf"\an7\pos({x},{y})" if x2 is None else rf"\an7\move({x},{y},{x2},{y2})"
        tags=pos+rf"\p1\bord{border}\shad0\1c{asscolor(fill)}\3c{asscolor(outline)}"+extra
        events.append(f"Dialogue: {layer},{stamp(a)},{stamp(b)},Art,,0,0,0,,{{{tags}}}{path}")
    def rect(w,h):return f"m 0 0 l {w} 0 {w} {h} 0 {h}"
    def ellipse(w,h):
        x=w//2;y=h//2;kx=round(x*.5523);ky=round(y*.5523)
        return f"m {x} 0 b {x+kx} 0 {w} {y-ky} {w} {y} b {w} {y+ky} {x+kx} {h} {x} {h} b {x-kx} {h} 0 {y+ky} 0 {y} b 0 {y-ky} {x-kx} 0 {x} 0"
    def burst(size,n=12):
        pts=[]
        for j in range(n*2):
            t=j*math.pi/n;radius=size/2*(1 if j%2==0 else .54)
            pts.append(f"{round(size/2+math.cos(t)*radius)} {round(size/2+math.sin(t)*radius)}")
        return "m "+pts[0]+" l "+" ".join(pts[1:])
    def motif(kind,a,b,x,y,dx,dy,c1,c2,c3):
        def part(path,fill,ox=0,oy=0,border=8,layer=2):
            vector(a,b,layer,path,fill,border=border,x=x+ox,y=y+oy,x2=x+ox+dx,y2=y+oy+dy)
        if kind==0: # vinyl record
            part(ellipse(380,380),"#191820")
            part(ellipse(310,310),"#393744",35,35,4)
            part(ellipse(240,240),"#191820",70,70,4)
            part(ellipse(130,130),c1,125,125,5)
            part(ellipse(28,28),"#F9EDCD",176,176,4)
            part("m 0 0 l 98 0 98 12 0 12",c3,51,92,0)
        elif kind==1: # boombox
            part(rect(430,220),c2)
            part(rect(190,40),"#191820",120,-34,5)
            part(ellipse(140,140),"#22212A",22,58)
            part(ellipse(140,140),"#22212A",268,58)
            part(ellipse(73,73),c1,55,92,4)
            part(ellipse(73,73),c1,302,92,4)
            part(rect(90,61),"#F9EDCD",169,76,5)
            part(rect(70,14),c3,180,94,0)
            part(rect(370,22),"#191820",30,18,2)
        elif kind==2: # crown
            part("m 0 0 l 84 85 165 0 250 85 330 0 300 200 30 200",c1)
            part(rect(270,41),c2,30,158,6)
            for ox,oy in [(0,0),(156,0),(318,0)]:part(ellipse(28,28),c3,ox-8,oy-14,4)
            part(ellipse(39,39),c3,146,118,4)
        elif kind==3: # cash stack
            part(rect(410,190),"#448B72",0,35)
            part(rect(410,190),"#75D7A6",0,17)
            part(rect(410,190),"#D6EFA6")
            part(rect(370,150),"#72B68C",20,20,4)
            part(ellipse(115,115),"#DAF2AA",148,37,5)
            part("m 20 0 l 50 0 50 12 28 12 28 23 50 23 50 58 20 58 20 47 39 47 39 35 17 35 17 12 20 12", "#205941",181,64,0)
            part(rect(74,190),c1,278,0,5)
        else: # studio microphone
            part(rect(120,240),c2,125,0)
            for k in range(7):part(rect(96,10),"#1C1A24",137,22+25*k,0)
            part("m 0 0 l 17 0 17 102 42 135 110 135 135 102 135 0 152 0 152 108 121 153 31 153 0 108",c1,109,122,5)
            part(rect(22,87),c1,174,273,5)
            part(rect(158,24),c1,106,351,5)
    # Different comic panels every three seconds; all motifs actually move on screen.
    for scene in range(math.ceil(duration/3.0)):
        a=scene*3.;b=min(duration,a+3.)
        dark,c1,c2,c3=palettes[(seed+scene)%len(palettes)]
        vector(a,b,0,rect(1080,1920),dark)
        vector(a,b,0,"m 0 0 l 1080 0 1080 505 0 810",c1)
        vector(a,b,0,"m 0 0 l 1080 0 1080 690 0 390",c2,x=0,y=1230)
        # Ben-Day dots, visible outside the central caption strip.
        dots=[]
        for row in range(8):
            for col in range(13):
                xx=col*90+(row%2)*42;yy=row*77
                dots.append(f"m {xx} {yy} l {xx+14} {yy} {xx+14} {yy+14} {xx} {yy+14}")
        pattern=" ".join(dots)
        vector(a,b,1,pattern,dark,x=-90,y=-80,x2=0,y2=-3)
        vector(a,b,1,pattern,dark,x=0,y=1350,x2=-90,y2=1280)
        vector(a,b,1,burst(560,14),c3,border=11,x=-120,y=170,x2=130,y2=40,extra=r"\frz-9\t(\frz12)")
        vector(a,b,1,burst(490,12),c1,border=11,x=705,y=1410,x2=510,y2=1300,extra=r"\frz12\t(\frz-12)")
        motif((seed+scene)%5,a,b,100,330,340,-150,c1,c2,c3)
        motif((seed+scene+2)%5,a,b,620,1360,-370,115,c3,c1,c2)
        # Small moving comic sparks; layered black outlines and strong accent colors.
        for k in range(6):
            x=rng.randrange(50,980); y=rng.choice([rng.randrange(70,270),rng.randrange(1590,1800)])
            size=rng.randrange(48,125)
            vector(a,b,2,burst(size,4),c3,border=5,x=x,y=y,x2=x+rng.randrange(-120,120),y2=y+rng.randrange(-85,85),extra=r"\fscx80\fscy80\t(0,900,\fscx120\fscy120)\t(900,2400,\fscx80\fscy80)")
        # A dark central panel keeps the lyric text readable above moving graphics.
        vector(a,b,3,rect(1080,450),dark,x=0,y=735)
        vector(a,b,3,rect(1080,12),c3,x=0,y=735)
        vector(a,b,3,rect(1080,12),c3,x=0,y=1173)
    return events

def video_selftest():
    assert Path("clips.zip").name=="clips.zip"
    assert Path("sync.json").name=="sync.json"
    assert Path("videos/clip_001.mp4").name=="clip_001.mp4"
    words=[{"start":1.0,"end":2.0},{"start":7.0,"end":8.0},{"start":42.0,"end":43.0}]
    for d in (15,30):
        for s in exact_windows(words,50.,d):
            assert s>=0 and abs((s+d)-s-d)<1e-6 and s+d<=50.001
    events=popart_events(30,0)
    assert any(r"\move(" in x for x in events)
    assert any("0:00:27.00,0:00:30.00" in x for x in events)


def align_job(ROOT,master,vocal,text,language,model_name,length,notify):
    section=re.compile(r"^\s*\[?\s*(intro|outro|verse|chorus|hook|bridge|куплет|припев|интро|аутро)(?:\s+\d+)?\s*\]?\s*:?\s*$",re.I)
    lines=[x.strip() for x in text.splitlines() if x.strip() and not section.fullmatch(x)]
    clean="\n".join(lines)
    src=[]
    for i,line in enumerate(lines):
        for w in line.split():
            if lyric_norm(w):src.append((i,w))
            elif src and src[-1][0]==i:src[-1]=(i,src[-1][1]+" "+w)
    if not src:raise ValueError("Нет слов")
    audio=vocal or master
    m=get_model(model_name)
    notify("AI анализирует вокал и ищет опорные слова")
    # First get acoustic anchors without imposing the entire lyrics on the audio.
    transcript=m.transcribe(str(audio),language=language,word_timestamps=True,regroup=False,condition_on_previous_text=False,verbose=False)
    raw=timed_tokens(transcript,length)
    initial=match_tokens(src,raw,forced=False)
    notify(f"Найдено опорных слов: {len(initial)}/{len(src)}. Уточняю синхронизацию")
    matched,anchors=recover_timing(src,raw,m,audio,length,language,ROOT,notify)
    words=build_word_records(src,matched,length)
    # If acoustic anchors are too sparse, try a full forced pass, but accept it
    # only if it covers nearly the entire original, with valid timestamps.
    if len(words)<len(src)*.85:
        notify("Дополнительная попытка прямого выравнивания")
        forced=m.align(str(audio),clean,language=language,original_split=True,remove_instant_words=False,verbose=False)
        fw=build_word_records(src,match_tokens(src,timed_tokens(forced,length),forced=True),length)
        if len(fw)>=len(src)*.95 and len(fw)>len(words):
            words=fw
    if not words:raise ValueError("Не удалось получить надёжные таймкоды. Попробуй более точную AI-модель small.")
    estimated=sum(w["method"]=="estimated" for w in words)
    missing=len(src)-len(words)
    report=f"Размечено {len(words)}/{len(src)} слов. Приблизительных: {estimated}. Без таймкодов: {missing}. "
    if missing:report+="На участках без таймкодов субтитры пропущены, музыка и анимация продолжаются. "
    (ROOT/"sync.json").write_text(json.dumps({"words":words,"total":len(src),"estimated":estimated,"missing":missing,"anchors":anchors},ensure_ascii=False,indent=2),encoding="utf8")
    print("ALIGNMENT:",report,flush=True)
    return {"words":words,"report":report}


def align_child(root):
    root=Path(root)
    def notify(message):
        (root/"progress.tmp").write_text(message,encoding="utf8")
        (root/"progress.tmp").replace(root/"progress.txt")
    try:
        cfg=json.loads((root/"alignment-input.json").read_text(encoding="utf8"))
        result=align_job(root,Path(cfg["master"]),Path(cfg["vocal"]) if cfg["vocal"] else None,cfg["text"],cfg["language"],cfg["model_name"],cfg["length"],notify)
        (root/"alignment-result.json").write_text(json.dumps(result,ensure_ascii=False),encoding="utf8")
    except Exception as e:
        (root/"alignment-error.txt").write_text(str(e),encoding="utf8")
        raise

def prepare(job_id,master,vocal,text,artist,title,language,model_name,clip_seconds,resolution):
    ROOT=BASE/job_id
    length=duration(master)
    if not 5<=length<=600:raise ValueError("Песня должна длиться от 5 секунд до 10 минут")
    if length+.001<clip_seconds:raise ValueError(f"Песня короче выбранных {clip_seconds} секунд.")
    if vocal and abs(duration(vocal)-length)>0.2:raise ValueError("Вокал и мастер должны иметь одинаковое начало и длительность")
    update(job_id,message="AI сопоставляет твой текст с аудио. Это самая тяжёлая операция.")
    import sys
    config=dict(master=str(master),vocal=str(vocal) if vocal else None,text=text,language=language,model_name=model_name,length=length)
    (ROOT/"alignment-input.json").write_text(json.dumps(config,ensure_ascii=False),encoding="utf8")
    env=dict(os.environ,OMP_NUM_THREADS="2",MKL_NUM_THREADS="2",OPENBLAS_NUM_THREADS="1",MALLOC_ARENA_MAX="2")
    proc=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),"--align-worker",str(ROOT)],env=env)
    started=time.monotonic()
    try:
        while proc.poll() is None:
            progress=ROOT/"progress.txt"
            if progress.exists():update(job_id,message=progress.read_text(encoding="utf8"))
            if time.monotonic()-started>900:raise RuntimeError("AI превысил лимит времени")
            time.sleep(.8)
    finally:
        if proc.poll() is None:proc.kill();proc.wait()
    if proc.returncode:
        err=ROOT/"alignment-error.txt"
        raise RuntimeError(err.read_text(encoding="utf8") if err.exists() else f"Процесс AI завершился с кодом {proc.returncode}. Возможна нехватка памяти.")
    result=json.loads((ROOT/"alignment-result.json").read_text(encoding="utf8"))
    upload_obj(job_id,"alignment-result.json",ROOT/"alignment-result.json","application/json")
    if (ROOT/"sync.json").exists():upload_obj(job_id,"sync.json",ROOT/"sync.json","application/json")
    update(job_id,alignment_report=result["report"],message="AI завершён. Таймкоды сохранены. Рендер первого ролика.")
    print("ALIGNMENT WORKER EXITED; rendering without model in memory",flush=True)
    r=make_renderer(ROOT,master,result["words"],artist,title,clip_seconds,resolution,length)
    r(0,ROOT/"preview.mp4")
    return r

def make_renderer(ROOT,master,words,artist,title,clip_seconds,resolution,length,**kwargs):
    from motion_renderer import make_renderer as renderer
    return renderer(ROOT,master,words,artist,title,clip_seconds,resolution,length,exact_windows,duration,**kwargs)

def create_style_samples(j,root,cfg,result,audio):
    import motion
    master=root/"master.audio";length=duration(master);d=min(8.,length)
    fixed=exact_windows(result["words"],length,d)[0]
    r=make_renderer(root,master,result["words"],cfg["artist"],cfg["title"],d,720,length,audio=audio,fixed_start=fixed,force_motion=True)
    for i,style in enumerate(motion.STYLES):
        name=motion_preview_key(j,f"samples/style_{i+1:02}.mp4")
        if not exists(j,name):
            update(j,message=f"Превью стилей {i+1}/10 · {style}")
            file=root/"style.mp4";r(i,file);upload_obj(j,name,file,"video/mp4");file.unlink(missing_ok=True)
    update(j,samples_ready=True)
    save_state(j)

def first(j,master,vocal,text,artist,title,language,model_name,clip_seconds,resolution):
    try:
        with worker_lock:
            cfg=get_json(j,"config.json")
            root=restore_local(j,cfg)
            if exists(j,"alignment-result.json"):
                fetch_obj(j,"alignment-result.json",root/"alignment-result.json")
                result=json.loads((root/"alignment-result.json").read_text(encoding="utf8"))
                update(j,alignment_report=result["report"],message="Использую сохранённые таймкоды")
                r=make_renderer(root,root/"master.audio",result["words"],artist,title,clip_seconds,resolution,duration(root/"master.audio"))
                if not exists(j,motion_preview_key(j,"preview.mp4")):r(0,root/"preview.mp4")
            else:
                r=prepare(j,root/"master.audio",root/"vocal.audio" if cfg.get("vocal") else None,text,artist,title,language,model_name,clip_seconds,resolution)
            if not exists(j,motion_preview_key(j,"preview.mp4")):upload_obj(j,motion_preview_key(j,"preview.mp4"),root/"preview.mp4","video/mp4")
            result=get_json(j,"alignment-result.json")
            create_style_samples(j,root,cfg,result,r.audio)
            update(j,status="preview",message="Первый ролик и 10 разных визуальных стилей сохранены. "+jobs[j].get("alignment_report","")+"Проверь превью перед пакетной генерацией.",done=0,engine=jobs[j].get("engine","motion-v3"),samples_ready=True)
            shutil.rmtree(root,ignore_errors=True)
    except Exception as e:
        update(j,status="error",message=str(e))
def batch(j):
    try:
        with worker_lock:
            cfg=get_json(j,"config.json")
            root=restore_local(j,cfg)
            result=get_json(j,"alignment-result.json")
            r=make_renderer(root,root/"master.audio",result["words"],cfg["artist"],cfg["title"],cfg["seconds"],1080,duration(root/"master.audio"))
            target=jobs[j].get("target",100)
            if target not in (10,100):raise ValueError("Некорректное количество роликов")
            existing=set(keys(obj(j,"videos/")))
            for i in range(target):
                name=f"videos/clip_{i+1:03}.mp4"
                if obj(j,name) not in existing:
                    file=root/"clip.mp4"
                    update(j,message=f"Рендеринг {i+1}/{target}")
                    r(i,file)
                    upload_obj(j,name,file,"video/mp4")
                    file.unlink(missing_ok=True)
                update(j,done=i+1,message=f"Сохранено в хранилище: {i+1}/{target}")
            update(j,message="Собираю ZIP в постоянном хранилище")
            archive_name=f"clips-{target}.zip"
            if not exists(j,archive_name):archive_remote(j,target,archive_name)
            update(j,status="complete",message=f"{target} роликов сохранены. Архив доступен повторно.",done=target,target=target,archive_name=archive_name)
            shutil.rmtree(root,ignore_errors=True)
    except Exception as e:
        update(j,status="error",message=str(e))
async def save(upload,path,limit):
    n=0
    with path.open("wb") as f:
        while chunk:=await upload.read(1024*1024):
            n+=len(chunk)
            if n>limit:raise HTTPException(413,"Файл слишком большой")
            f.write(chunk)
    if not n:raise HTTPException(400,"Пустой файл")
@app.post("/api/jobs")
async def create(master:UploadFile=File(...),vocal:UploadFile|None=File(None),background:UploadFile|None=File(None),lyrics:str=Form(...),artist:str=Form("IgoRacks"),title:str=Form(""),language:str=Form("ru"),model:str=Form("base"),seconds:int=Form(15)):
    require_storage()
    if not lyrics.strip() or len(lyrics)>30000:raise HTTPException(400,"Добавь авторский текст")
    if len(artist)>80 or len(title)>100 or language not in ("ru","en") or model not in ("base","small") or seconds not in (0,15,30,45,60):raise HTTPException(400,"Некорректные настройки")
    with lock:
        if any(x["status"] in ("working","batch") for x in jobs.values()):raise HTTPException(409,"Уже выполняется задача")
        j=secrets.token_hex(16)
        jobs[j]={"status":"working","message":"Загрузка файлов","done":0,"title":title or "Без названия","artist":artist,"created":time.time(),"seconds":seconds,"kind":"clips"}
    root=BASE/j;root.mkdir();(root/"backgrounds").mkdir()
    try:
        m=root/"master.audio";await save(master,m,100*1024**2)
        v=None
        if vocal and vocal.filename:
            v=root/"vocal.audio";await save(vocal,v,100*1024**2)
        if background and background.filename:await save(background,root/"backgrounds"/"background.mp4",250*1024**2)
        length=duration(m)
        if not 5<=length<=600:raise HTTPException(400,"Песня должна длиться от 5 секунд до 10 минут")
        if seconds==0:seconds=length
        if seconds>length+.001:raise HTTPException(400,"Песня короче выбранной длительности")
        with lock:jobs[j].update(seconds=seconds,engine="motion-v3")
        cfg=dict(artist=artist,title=title,lyrics=lyrics,language=language,model=model,seconds=seconds,length=length,vocal=bool(v),background=bool(background and background.filename))
        upload_obj(j,"master.audio",m)
        if v:upload_obj(j,"vocal.audio",v)
        if cfg["background"]:upload_obj(j,"background.mp4",root/"backgrounds"/"background.mp4","video/mp4")
        put_json(j,"config.json",cfg)
        save_state(j)
    except Exception:
        with lock:jobs.pop(j,None)
        shutil.rmtree(root,ignore_errors=True);raise
    threading.Thread(target=first,args=(j,m,v,lyrics,artist,title,language,model,seconds,1080),daemon=True).start()
    return {"id":j}
@app.get("/api/jobs")
def history():
    require_storage()
    with lock:return [{"id":j,**{k:v for k,v in x.items() if k!="render"}} for j,x in sorted(jobs.items(),key=lambda p:p[1].get("created",0),reverse=True)]
@app.get("/api/jobs/{j}")
def status(j:str):
    with lock:
        if j not in jobs:raise HTTPException(404,"Задача не найдена")
        return {k:v for k,v in jobs[j].items() if k!="render"}
def resolve_seconds(requested,current,length):
    if requested==-1:return current
    if requested not in (0,15,30,45,60):raise HTTPException(400,"Некорректная длительность")
    value=length if requested==0 else requested
    if value>length+.001:raise HTTPException(400,"Песня короче выбранной длительности")
    return value

@app.post("/api/jobs/{j}/batch")
def start_batch(j:str,count:int=Form(10),seconds:int=Form(-1)):
    require_storage()
    if count not in (10,100):raise HTTPException(400,"Выбери 10 или 100 видео")
    with lock:
        if j not in jobs or j.startswith("cap-"):raise HTTPException(404)
        old=dict(jobs[j])
        if old["status"] not in ("preview","error","complete"):raise HTTPException(409,"Сначала нужен предпросмотр")
        if any(x["status"] in ("working","batch") for x in jobs.values()):raise HTTPException(409,"Уже выполняется задача")
    cfg=get_json(j,"config.json")
    length=cfg.get("length")
    if length is None:
        root=restore_local(j,cfg);length=duration(root/"master.audio")
        cfg["length"]=length;put_json(j,"config.json",cfg)
    selected=resolve_seconds(seconds,cfg["seconds"],length)
    if not exists(j,"alignment-result.json") or not old.get("samples_ready"):
        if old["status"]!="error":raise HTTPException(409,"Дождись готовности превью")
        with lock:
            if any(x["status"] in ("working","batch") for x in jobs.values()):raise HTTPException(409,"Уже выполняется задача")
            jobs[j].update(status="working",message="Возобновляю подготовку")
        save_state(j)
        threading.Thread(target=first,args=(j,None,None,cfg["lyrics"],cfg["artist"],cfg["title"],cfg["language"],cfg["model"],cfg["seconds"],1080),daemon=True).start()
        return {"ok":True,"id":j}
    variant=abs(selected-cfg["seconds"])>.001
    if not variant and old["status"]=="complete" and old.get("done",0)>=count:return {"ok":True,"id":j}
    if not variant and old.get("done",0)>count:raise HTTPException(409,"Этот пакет уже больше выбранного количества")
    dest=secrets.token_hex(16) if variant else j
    with lock:
        if any(x["status"] in ("working","batch") for x in jobs.values()):raise HTTPException(409,"Уже выполняется задача")
        if variant:
            jobs[dest]=dict(status="batch",message="Использую сохранённую синхронизацию",done=0,target=count,title=old.get("title","Без названия"),artist=cfg["artist"],created=time.time(),seconds=selected,kind="clips",engine="motion-v3",samples_ready=True,alignment_report=old.get("alignment_report",""))
        else:jobs[j].update(status="batch",target=count,message=f"Генерация {count} роликов")
    try:
        if variant:
            child=dict(cfg,source_id=cfg.get("source_id",j),seconds=selected,length=length)
            put_json(dest,"config.json",child)
            put_json(dest,"alignment-result.json",get_json(j,"alignment-result.json"))
            if exists(j,"sync.json"):put_json(dest,"sync.json",get_json(j,"sync.json"))
        save_state(dest)
    except Exception:
        with lock:
            if variant:jobs.pop(dest,None)
            else:jobs[j]=old
        raise
    threading.Thread(target=batch,args=(dest,),daemon=True).start()
    return {"ok":True,"id":dest}

@app.get("/api/jobs/{j}/files")
def files_list(j:str):
    require_storage()
    if j not in jobs or j.startswith("cap-"):raise HTTPException(404)
    return [k.rsplit("/",1)[1] for k in keys(obj(j,"videos/")) if re.fullmatch(r"clip_\d{3}\.mp4",k.rsplit("/",1)[1])]
@app.get("/api/jobs/{j}/file/{kind}")
def download(j:str,kind:str):
    require_storage()
    if j not in jobs or j.startswith("cap-"):raise HTTPException(404)
    mapping={"preview":"preview.mp4","clips":jobs[j].get("archive_name","clips.zip"),"sync":"sync.json"}
    if kind in ("clips-10.zip","clips-100.zip"):mapping[kind]=kind
    name=mapping.get(kind)
    if re.fullmatch(r"clip_\d{3}\.mp4",kind):name="videos/"+kind
    if re.fullmatch(r"style_(?:0[1-9]|10)\.mp4",kind):name="samples/"+kind
    if name and (kind=="preview" or kind.startswith("style_")):name=motion_preview_key(j,name)
    if not name or not exists(j,name):raise HTTPException(404)
    return RedirectResponse(signed(j,name,None if kind=="preview" or kind.startswith("style_") else Path(name).name),status_code=302,headers={"Cache-Control":"no-store"})
video_selftest()

def render_smoke():
    assert resolve_seconds(0,30,112.35)==112.35
    assert resolve_seconds(60,30,112.35)==60
    assert resolve_seconds(-1,30,112.35)==30
    import motion
    motion.draw_spectrum_test()
    with tempfile.TemporaryDirectory() as d:
        root=Path(d);(root/"backgrounds").mkdir()
        audio=root/"test.wav"
        cmd(["ffmpeg","-v","error","-y","-f","lavfi","-i","sine=frequency=220:sample_rate=44100","-t","31",audio])
        words=[dict(start=1.,end=1.7,word="ТЕСТ",line=0,run=0),dict(start=2.,end=2.8,word="RACKS",line=0,run=0)]
        out=root/"smoke.mp4"
        make_renderer(root,audio,words,"RACKS","TEST",30,1080,31.)(0,out)
        result=json.loads(cmd(["ffprobe","-v","error","-show_streams","-of","json",out]))
        v=next(x for x in result["streams"] if x["codec_type"]=="video")
        assert v["width"]==1080 and v["height"]==1920 and abs(duration(out)-30)<.1
        assert any(x["codec_type"]=="audio" for x in result["streams"])
        frames=[cmd(["ffmpeg","-v","error","-ss",str(t),"-i",out,"-frames:v","1","-an","-threads","1","-f","md5","-"]) for t in (0.2,1.2,4.2)]
        assert len(set(frames))==3,"Animation frames are identical"
        short=make_renderer(root,audio,words,"RACKS","TEST",2,360,31.,fixed_start=.5)
        hashes=set()
        for i in range(10):
            sample=root/f"style{i}.mp4";short(i,sample)
            hashes.add(cmd(["ffmpeg","-v","error","-ss","0.5","-i",sample,"-frames:v","1","-an","-threads","1","-f","md5","-"]))
        assert len(hashes)==10
        print("RENDER SMOKE PASSED: 30s, 1080x1920, audio and 10 distinct style MP4s",flush=True)

if __name__=="__main__":
    import sys
    if len(sys.argv)>2 and sys.argv[1]=="--align-worker":align_child(sys.argv[2])
    elif len(sys.argv)>1 and sys.argv[1]=="--render-test":render_smoke()
elif __name__=="app" and not os.getenv("RACKS_PASSWORD") and not os.getenv("RACKS_CAPTIONS_ONLY"):
    render_smoke()


# RACKS CAPTIONS — independent speech-to-video workflow, shared authenticated host.
@app.get("/captions",response_class=HTMLResponse)
@app.get("/captions/",response_class=HTMLResponse)
def captions_home():
    return (Path(__file__).parent/"captions.html").read_text(encoding="utf8")

@app.get("/caption-font.ttf")
def caption_font():
    return FileResponse("/usr/local/share/fonts/racks/Montserrat-ExtraBold.ttf",media_type="font/ttf",headers={"Cache-Control":"private, max-age=86400"})

def cap_stamp(t,srt=False):
    n=max(0,round(t*(1000 if srt else 100)))
    unit=1000 if srt else 100
    h,n=divmod(n,3600*unit); m,n=divmod(n,60*unit); s,f=divmod(n,unit)
    return f"{h:02}:{m:02}:{s:02},{f:03}" if srt else f"{h}:{m:02}:{s:02}.{f:02}"

def cap_groups(words):
    groups=[]
    for w in words:
        if not groups or len(groups[-1])>=4 or len(" ".join(x["word"] for x in groups[-1])+ " "+w["word"])>27 or w["start"]-groups[-1][-1]["end"]>.30 or groups[-1][-1]["word"].endswith((".","!","?","…")):
            groups.append([])
        groups[-1].append(w)
    return groups

def cap_dimensions(info):
    v=next(s for s in info["streams"] if s["codec_type"]=="video" and not s.get("disposition",{}).get("attached_pic"))
    w,h=int(v["width"]),int(v["height"])
    rotation=next((x.get("rotation",0) for x in v.get("side_data_list",[]) if "rotation" in x),v.get("tags",{}).get("rotate",0))
    if abs(int(float(rotation)))%180==90:w,h=h,w
    # Stay within 1080p pixel budget, preserving aspect and rotation.
    scale=min(1.,1080/min(w,h),1920/max(w,h))
    return max(2,int(w*scale)//2*2),max(2,int(h*scale)//2*2)

def cap_write_subs(root,words,cfg):
    from PIL import ImageFont
    from functools import lru_cache
    W,H=cfg.get("dimensions",(1080,1920))
    # Virtual subtitle canvas has a constant short side; scales across portrait/landscape.
    factor=1080/min(W,H);W,H=round(W*factor),round(H*factor)
    y=round(H*{"lower":.72,"center":.50,"upper":.32}[cfg["position"]])
    size=cfg["size"]
    font_path="/usr/local/share/fonts/racks/Montserrat-ExtraBold.ttf"
    @lru_cache(maxsize=64)
    def font(n):return ImageFont.truetype(font_path,n)
    def safe(s):return s.replace("\\","＼").replace("{","｛").replace("}","｝").replace("\n"," ")
    maxwidth=W*.78
    def fit(text):
        n=size
        while n>16 and font(n).getlength(text)>maxwidth:n=max(16,n-2)
        return n
    groups=cap_groups(words)
    header=f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,Montserrat ExtraBold,{size},&H00FFFFFF,&H00FFFFFF,&H00101010,&H70000000,0,0,0,0,100,100,0,0,1,2,0,5,80,80,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events=[];subs=[]
    def add(a,b,items):
        if round(b*100)<=round(a*100):return
        phrase=" ".join(safe(w["word"]) for w in items)
        lines=[phrase]
        if len(items)>1 and font(size).getlength(phrase)>maxwidth:
            split=min(range(1,len(items)),key=lambda i:max(font(size).getlength(" ".join(w["word"] for w in items[:i])),font(size).getlength(" ".join(w["word"] for w in items[i:]))))
            lines=[" ".join(safe(w["word"]) for w in part) for part in (items[:split],items[split:])]
        fs=min(fit(line) for line in lines)
        text=r"\N".join(lines)
        pos=rf"\an5\pos({W//2},{y})\fs{fs}"
        shadow=rf"\an5\pos({W//2},{y+5})\fs{fs}\1c&H000000&\3c&H000000&\bord8\blur7\shad0\alpha&H38&"
        events.append(f"Dialogue: 0,{cap_stamp(a)},{cap_stamp(b)},Main,,0,0,0,,{{{shadow}}}{text}")
        events.append(f"Dialogue: 1,{cap_stamp(a)},{cap_stamp(b)},Main,,0,0,0,,{{{pos}\\bord2\\blur0.4\\shad0}}{text}")
    for idx,g in enumerate(groups,1):
        a,b=g[0]["start"],g[-1]["end"]
        subs.append(f"{idx}\n{cap_stamp(a,True)} --> {cap_stamp(b,True)}\n"+" ".join(x["word"] for x in g))
        if cfg["style"] in ("plain","karaoke"):add(a,b,g)
        else:
            for i,w in enumerate(g):
                end=w["end"]
                if i+1<len(g) and 0<=g[i+1]["start"]-end<=.15:end=g[i+1]["start"]
                add(w["start"],end,[w])
    if not events:raise ValueError("Нет субтитров с пригодными таймкодами")
    (root/"captions.ass").write_text(header+"\n".join(events)+"\n",encoding="utf8")
    (root/"captions.srt").write_text("\n\n".join(subs)+"\n",encoding="utf8")

def cap_render(root):
    cfg=json.loads((root/"config.json").read_text(encoding="utf8"))
    w,h=cfg["dimensions"]
    vf=f"scale={w}:{h}:flags=lanczos,setsar=1,ass=captions.ass:fontsdir=/usr/local/share/fonts/racks,format=yuv420p"
    cmd(["ffmpeg","-hide_banner","-loglevel","error","-y","-threads","1","-filter_threads","1","-i",root/"input.video","-map","0:v:0","-map","0:a:0","-vf",vf,"-c:v","libx264","-threads","1","-preset","veryfast","-crf","19","-fps_mode","passthrough","-c:a","aac","-b:a","192k","-movflags","+faststart",root/"partial.mp4"],cwd=root)
    (root/"partial.mp4").replace(root/"output.mp4")

def cap_cpp_words(root,cfg):
    import urllib.request
    model_name={"small":"small-q5_1","base":"base-q5_1"}[cfg["model"]]
    cache=Path("/tmp/racks-whisper-models");cache.mkdir(exist_ok=True)
    model=cache/("ggml-"+model_name+".bin")
    if not model.exists():
        tmp=model.with_suffix(".download")
        try:
            url="https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"+model.name
            with urllib.request.urlopen(url,timeout=120) as r,tmp.open("wb") as f:
                shutil.copyfileobj(r,f)
            if tmp.stat().st_size<10000000:raise ValueError("Incomplete Whisper model")
            tmp.replace(model)
        finally:tmp.unlink(missing_ok=True)
    args=["whisper-cli","-m",model,"-f",root/"speech.wav","-l",cfg["language"],"-t","2","-bs","3","-bo","3","-ml","1","-sow","-oj","-of",root/"transcript","-ng","-np"]
    cmd(args)
    data=json.loads((root/"transcript.json").read_text(encoding="utf8"))
    words=[];last=0.;length=duration(root/"speech.wav")
    for seg in data["transcription"]:
        text=seg["text"].strip()
        if not text or (text.startswith("[") and text.endswith("]")) or (text.startswith("(") and text.endswith(")")):continue
        a=max(last,seg["offsets"]["from"]/1000,0.)
        b=min(length,seg["offsets"]["to"]/1000)
        if b-a<.015:
            if words and not any(ch.isalnum() for ch in text):words[-1]["word"]+=text
            continue
        words.append(dict(word=text,start=a,end=b));last=b
    if not words:raise ValueError("Whisper.cpp не распознал речь")
    return words

def cap_child(root):
    root=Path(root)
    try:
        cfg=json.loads((root/"config.json").read_text(encoding="utf8"))
        if cfg.get("mode")=="rap" and cfg.get("lyrics","").strip():
            result=align_job(root,root/"speech.wav",None,cfg["lyrics"],"ru" if cfg["language"]=="auto" else cfg["language"],cfg["model"],duration(root/"speech.wav"),lambda msg: (root/"caption-progress.txt").write_text(msg,encoding="utf8"))
            words=result["words"]
            cap_write_subs(root,words,cfg)
            (root/"words.json").write_text(json.dumps(words,ensure_ascii=False),encoding="utf8")
            (root/"caption-report.txt").write_text(result["report"],encoding="utf8")
            return
        try:
            (root/"caption-progress.txt").write_text("Whisper.cpp: распознавание речи моделью "+cfg["model"],encoding="utf8")
            words=cap_cpp_words(root,cfg)
            cap_write_subs(root,words,cfg)
            (root/"words.json").write_text(json.dumps(words,ensure_ascii=False),encoding="utf8")
            (root/"caption-report.txt").write_text("Whisper.cpp "+cfg["model"],encoding="utf8")
            return
        except Exception as exc:
            print("Whisper.cpp failed, falling back to Base:",str(exc)[:300],flush=True)
            (root/"caption-progress.txt").write_text("Резервный режим Whisper Base",encoding="utf8")
        m=get_model("base")
        lang=None if cfg["language"]=="auto" else cfg["language"]
        result=m.transcribe(str(root/"speech.wav"),language=lang,word_timestamps=True,regroup=False,condition_on_previous_text=False,verbose=False,fp16=False,beam_size=3)
        length=duration(root/"speech.wav")
        words=[]; last=0.
        for seg in result.segments:
            for w in seg.words or []:
                t=str(w.word).strip()
                try:a=max(last,float(w.start),0.);b=min(length,float(w.end))
                except (ValueError,TypeError):continue
                if not t or not math.isfinite(a+b) or b-a<.015:continue
                words.append(dict(word=t,start=a,end=b));last=b
        if not words:raise ValueError("AI не обнаружил разборчивой речи. Проверь звуковую дорожку.")
        cap_write_subs(root,words,cfg)
        (root/"words.json").write_text(json.dumps(words,ensure_ascii=False),encoding="utf8")
        (root/"caption-report.txt").write_text("Whisper Base (резервный режим)",encoding="utf8")
    except Exception as e:
        (root/"caption-error.txt").write_text(str(e),encoding="utf8")
        raise

def cap_process(j,root,cfg):
    try:
        with worker_lock:
            info=json.loads(cmd(["ffprobe","-v","error","-show_streams","-show_format","-of","json",root/"input.video"]))
            if not any(s["codec_type"]=="video" and not s.get("disposition",{}).get("attached_pic") for s in info["streams"]):raise ValueError("В файле нет видеодорожки")
            if not any(s["codec_type"]=="audio" for s in info["streams"]):raise ValueError("В файле нет звуковой дорожки")
            length=float(info["format"]["duration"])
            if not 0<length<=300:raise ValueError("Максимальная длительность видео — 5 минут")
            cfg["dimensions"]=cap_dimensions(info)
            (root/"config.json").write_text(json.dumps(cfg),encoding="utf8")
            if exists(j,"words.json"):
                fetch_obj(j,"words.json",root/"words.json")
                if exists(j,"caption-report.txt"):fetch_obj(j,"caption-report.txt",root/"caption-report.txt")
                cap_write_subs(root,[w for w in json.loads((root/"words.json").read_text(encoding="utf8")) if w["word"]],cfg)
            else:
                update(j,message="Извлекаю звук из видео")
                cmd(["ffmpeg","-hide_banner","-loglevel","error","-y","-i",root/"input.video","-map","0:a:0","-vn","-af","aresample=async=1:first_pts=0","-ac","1","-ar","16000",root/"speech.wav"])
                (root/"config.json").write_text(json.dumps(cfg),encoding="utf8")
                update(j,message="AI распознает речь и определяет таймкод каждого слова. При первом запуске модель может скачиваться.")
                import sys
                env=dict(os.environ,OMP_NUM_THREADS="2",MKL_NUM_THREADS="2",OPENBLAS_NUM_THREADS="1",MALLOC_ARENA_MAX="2")
                p=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),"--caption-worker",str(root)],env=env)
                try:
                    started=time.monotonic()
                    while p.poll() is None:
                        progress=root/"caption-progress.txt"
                        if progress.exists():update(j,message=progress.read_text(encoding="utf8"))
                        if time.monotonic()-started>900:raise RuntimeError("AI превысил лимит времени")
                        time.sleep(1)
                finally:
                    if p.poll() is None:p.kill();p.wait()
                if p.returncode:
                    error=root/"caption-error.txt"
                    raise RuntimeError(error.read_text(encoding="utf8") if error.exists() else f"AI завершился с кодом {p.returncode}. Попробуй модель Base.")
                upload_obj(j,"words.json",root/"words.json","application/json")
                if (root/"caption-report.txt").exists():upload_obj(j,"caption-report.txt",root/"caption-report.txt","text/plain")
            update(j,message="Таймкоды готовы. Накладываю субтитры на исходное видео")
            cap_render(root)
            n=len(json.loads((root/"words.json").read_text(encoding="utf8")))
            for name in ("input.video","speech.wav"):
                (root/name).unlink(missing_ok=True)
            upload_obj(j,"output.mp4",root/"output.mp4","video/mp4")
            upload_obj(j,"captions.srt",root/"captions.srt","application/x-subrip")
            report=(root/"caption-report.txt").read_text(encoding="utf8") if (root/"caption-report.txt").exists() else ""
            update(j,status="caption_ready",message=f"Готово · {n} слов. Видео сохранено. "+report,done=1,finished=time.time())
            shutil.rmtree(root,ignore_errors=True)
    except Exception as e:
        update(j,status="error",message=str(e),finished=time.time())
        for name in ("input.video","speech.wav","partial.mp4"):
            (root/name).unlink(missing_ok=True)

def cap_cleanup():
    return  # No automatic deletion of durable results.
    now=time.time()
    with lock:
        for p in BASE.glob("cap-*"):
            j=p.name
            if jobs.get(j,{}).get("status")=="working":continue
            if now-p.stat().st_mtime>6*3600:
                jobs.pop(j,None);shutil.rmtree(p,ignore_errors=True)


# Small, retryable requests avoid the proxy's five-minute limit on slow uploads.
CAP_UPLOAD_LOCK=threading.Lock()
CAP_CHUNK=1024*1024

# One-off, authenticated CI quality test for a single rejected export.
# No passwords, source bytes or recognized words are committed to GitHub.
QA_JOB_HASH="71aaad570790c33522e9a3c868d9efc2ee3a798873daaa4583923b76c198c48e"
def qa_authorize(request,migration=False):
    import jwt
    try:
        scheme,token=request.headers.get("authorization","").split(" ",1)
        if scheme.lower()!="bearer":raise ValueError()
        jwks=jwt.PyJWKClient("https://token.actions.githubusercontent.com/.well-known/jwks",timeout=8)
        claims=jwt.decode(token,jwks.get_signing_key_from_jwt(token).key,algorithms=["RS256"],audience="racksclips-private-qa-v1",issuer="https://token.actions.githubusercontent.com",options={"require":["exp","iat","sub","aud","iss"]})
        wanted={"repository_id":"1381959784","repository":"igoracks/igoracks.github.io","ref":"refs/heads/typeflow-premium","workflow_ref":"igoracks/igoracks.github.io/.github/workflows/typeflow-private-qa.yml@refs/heads/typeflow-premium","event_name":"push","runner_environment":"github-hosted"}
        if migration:
            wanted={"repository_id":"1499361948","repository":"igoracks/racksmusic","repository_visibility":"private","ref":"refs/heads/main","workflow_ref":"igoracks/racksmusic/.github/workflows/recover-source.yml@refs/heads/main","event_name":"push","runner_environment":"self-hosted"}
        if any(str(claims.get(k,""))!=v for k,v in wanted.items()):raise ValueError()
    except Exception:
        raise HTTPException(401,"Unauthorized QA runner")
    require_storage()
    with lock:
        j=next((k for k,v in jobs.items() if hashlib.sha256(k.encode()).hexdigest()==QA_JOB_HASH and v.get("status")=="caption_ready"),None)
    if not j:raise HTTPException(404,"QA source unavailable")
    return j

@app.get("/api/internal/qa/source")
def qa_source(request:Request):
    j=qa_authorize(request)
    if exists(j,"qa/recognition-v2.json"):raise HTTPException(409,"QA already complete")
    if not exists(j,"input.video"):raise HTTPException(404,"QA source unavailable")
    return RedirectResponse(signed(j,"input.video"),status_code=302,headers={"Cache-Control":"no-store"})

@app.get("/api/internal/qa/migrate")
def qa_migrate(request:Request):
    j=qa_authorize(request,migration=True)
    if not exists(j,"input.video"):raise HTTPException(404,"Source unavailable")
    return RedirectResponse(signed(j,"input.video"),status_code=302,headers={"Cache-Control":"no-store"})

@app.post("/api/internal/qa/result")
async def qa_result(request:Request):
    j=qa_authorize(request)
    raw=bytearray()
    async for part in request.stream():
        if len(raw)+len(part)>2*1024*1024:raise HTTPException(413)
        raw.extend(part)
    try:
        payload=json.loads(raw)
        if payload.get("engine")!="large-v3-int8-dual" or not isinstance(payload.get("passes"),dict) or set(payload["passes"])!={"original","vocals"}:raise ValueError()
        for result in payload["passes"].values():
            words=result["words"]
            if not isinstance(words,list) or not 0<len(words)<=10000:raise ValueError()
            for w in words:
                if not isinstance(w["word"],str) or len(w["word"])>150 or not 0<=float(w["start"])<float(w["end"])<=300 or not 0<=float(w["probability"])<=1:raise ValueError()
    except Exception:raise HTTPException(400,"Invalid QA result")
    with CAP_UPLOAD_LOCK:
        if exists(j,"qa/recognition-v2.json"):return {"ok":True,"existing":True}
        put_json(j,"qa/recognition-v2.json",payload)
    print("PRIVATE QA RESULT SAVED: dual recognition, original export untouched",flush=True)
    return {"ok":True}

@app.post("/api/caption-upload")
def cap_upload_init(payload:dict):
    require_storage()
    cfg={k:payload.get(k,v) for k,v in dict(language="auto",model="small",style="plain",accent="white",size=80,position="lower",mode="speech",lyrics="").items()}
    if cfg["language"] not in ("auto","ru","en","th","uk") or cfg["model"] not in ("base","small") or cfg["style"] not in ("karaoke","word","plain") or cfg["size"] not in (52,64,80,96) or cfg["position"] not in ("lower","center","upper") or cfg["mode"] not in ("speech","rap") or not isinstance(cfg["lyrics"],str) or len(cfg["lyrics"])>30000:
        raise HTTPException(400,"Некорректные настройки")
    cfg["accent"]="white"
    total=payload.get("bytes")
    if type(total) is not int or not 0<total<=250*1024**2:raise HTTPException(413,"Размер видео недопустим")
    title=str(payload.get("filename","Видео"))[:255]
    fingerprint=hashlib.sha256(json.dumps([title,total,payload.get("modified"),cfg],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    with CAP_UPLOAD_LOCK:
        with lock:
            if any(x["status"] in ("working","batch") for x in jobs.values()):raise HTTPException(409,"Сервер уже обрабатывает видео")
            for j,x in list(jobs.items()):
                if x.get("status")!="uploading":continue
                if x.get("fingerprint")==fingerprint and (BASE/j/"input.video").exists():
                    return {"id":j,"offset":(BASE/j/"input.video").stat().st_size}
                if time.time()-x.get("created",0)>21600:
                    jobs.pop(j);shutil.rmtree(BASE/j,ignore_errors=True)
            if sum(x.get("status")=="uploading" for x in jobs.values())>=3:raise HTTPException(409,"Слишком много незавершённых загрузок")
            j="cap-"+secrets.token_hex(16)
            root=BASE/j;root.mkdir();(root/"input.video").touch()
            (root/"config.json").write_text(json.dumps(cfg,ensure_ascii=False),encoding="utf8")
            jobs[j]=dict(status="uploading",message="Загрузка частями",done=0,kind="captions",title=title,created=time.time(),total=total,fingerprint=fingerprint)
    return {"id":j,"offset":0}

@app.post("/api/caption-upload/{j}/chunk")
async def cap_upload_chunk(j:str,request:Request,offset:int):
    if not re.fullmatch(r"cap-[0-9a-f]{32}",j):raise HTTPException(404)
    require_storage()
    data=bytearray()
    async for part in request.stream():
        if len(data)+len(part)>CAP_CHUNK:raise HTTPException(413,"Часть слишком большая")
        data.extend(part)
    if not data or offset<0:raise HTTPException(400,"Пустая часть")
    with CAP_UPLOAD_LOCK:
        with lock:
            state=jobs.get(j)
            if not state or state.get("status")!="uploading":raise HTTPException(409,"Загрузка недоступна")
            total=state["total"]
        path=BASE/j/"input.video"
        current=path.stat().st_size
        if offset<current and offset+len(data)<=current:
            with path.open("rb") as f:
                f.seek(offset)
                if f.read(len(data))!=data:raise HTTPException(409,"Содержимое повторной части отличается")
            return {"offset":current}
        if offset!=current or current+len(data)>total:raise HTTPException(409,"Неверная позиция загрузки")
        with path.open("ab") as f:f.write(data)
        return {"offset":current+len(data)}

def cap_upload_store(j,root,cfg):
    try:
        upload_obj(j,"input.video",root/"input.video")
        put_json(j,"config.json",cfg)
        save_state(j)
    except Exception as e:
        print("CAPTION UPLOAD STORAGE FAILED:",type(e).__name__,flush=True)
        with lock:jobs[j].update(status="uploading",message="Хранилище не подтвердило файл. Выбери тот же файл для повторного сохранения.")
        return
    cap_process(j,root,cfg)

@app.post("/api/caption-upload/{j}/finish")
def cap_upload_finish(j:str):
    require_storage()
    if not re.fullmatch(r"cap-[0-9a-f]{32}",j):raise HTTPException(404)
    with CAP_UPLOAD_LOCK:
        with lock:
            state=jobs.get(j)
            if not state:raise HTTPException(404)
            if state["status"] in ("working","caption_ready"):return {"id":j}
            if state["status"]!="uploading":raise HTTPException(409,"Загрузка недоступна")
            if any(k!=j and x["status"] in ("working","batch") for k,x in jobs.items()):raise HTTPException(409,"Сервер занят")
            root=BASE/j
            if (root/"input.video").stat().st_size!=state["total"]:raise HTTPException(409,"Загрузка ещё не завершена")
            cfg=json.loads((root/"config.json").read_text(encoding="utf8"))
            state.update(status="working",message="Видео получено. Сохраняю в постоянное хранилище")
        threading.Thread(target=cap_upload_store,args=(j,root,cfg),daemon=True).start()
    return {"id":j}

@app.post("/api/captions")
async def cap_create(video:UploadFile=File(...),language:str=Form("auto"),model:str=Form("small"),style:str=Form("plain"),accent:str=Form("white"),size:int=Form(80),position:str=Form("lower"),mode:str=Form("speech"),lyrics:str=Form("")):
    if language not in ("auto","ru","en","th","uk") or model not in ("base","small") or style not in ("karaoke","word","plain") or accent not in ("lime","yellow","white") or size not in (52,64,80,96) or position not in ("lower","center","upper") or mode not in ("speech","rap") or len(lyrics)>30000:
        raise HTTPException(400,"Некорректные настройки")
    require_storage()
    with lock:
        if any(x["status"] in ("working","batch") for x in jobs.values()):raise HTTPException(409,"Сервер уже обрабатывает видео или рэп. Дождись окончания задачи.")
        j="cap-"+secrets.token_hex(16)
        jobs[j]=dict(status="working",message="Загрузка файла",done=0,kind="captions",title=video.filename or "Видео",created=time.time())
    root=BASE/j
    try:
        root.mkdir()
        await save(video,root/"input.video",250*1024**2)
    except Exception:
        with lock:jobs.pop(j,None)
        shutil.rmtree(root,ignore_errors=True)
        raise
    cfg=dict(language=language,model=model,style=style,accent="white",size=size,position=position,mode=mode,lyrics=lyrics)
    try:
        upload_obj(j,"input.video",root/"input.video")
        put_json(j,"config.json",cfg)
        save_state(j)
    except Exception:
        with lock:jobs.pop(j,None)
        shutil.rmtree(root,ignore_errors=True)
        raise
    threading.Thread(target=cap_process,args=(j,root,cfg),daemon=True).start()
    return {"id":j}

@app.get("/api/captions")
def cap_history():
    require_storage()
    with lock:return [{"id":j,**x} for j,x in sorted(jobs.items(),key=lambda v:v[1].get("created",0),reverse=True) if j.startswith("cap-")]

@app.post("/api/captions/{j}/retry")
def cap_retry(j:str):
    require_storage()
    with lock:
        if not j.startswith("cap-") or j not in jobs:raise HTTPException(404)
        if jobs[j]["status"]!="error":raise HTTPException(409,"Задача не в состоянии ошибки")
        if any(x["status"]=="working" for x in jobs.values()):raise HTTPException(409,"Уже выполняется задача")
        jobs[j].update(status="working",message="Восстанавливаю исходное видео")
    try:
        root=BASE/j;root.mkdir(exist_ok=True)
        fetch_obj(j,"input.video",root/"input.video")
        cfg=get_json(j,"config.json");save_state(j)
    except Exception as e:
        update(j,status="error",message=str(e));raise HTTPException(503,"Не удалось восстановить исходное видео")
    threading.Thread(target=cap_process,args=(j,root,cfg),daemon=True).start()
    return {"id":j}

@app.get("/api/captions/{j}")
def cap_status(j:str):
    with lock:
        if not j.startswith("cap-") or j not in jobs:raise HTTPException(404,"Задача не найдена или сервер перезапущен")
        return dict(jobs[j])

@app.get("/api/captions/{j}/words")
def cap_get_words(j:str):
    with lock:
        if not j.startswith("cap-") or jobs.get(j,{}).get("status")!="caption_ready":raise HTTPException(404,"Видео не готово")
    require_storage()
    return {"words":get_json(j,"words.json")}

@app.post("/api/captions/{j}/edit")
def cap_edit(j:str,payload:dict):
    require_storage()
    with lock:
        if not j.startswith("cap-") or jobs.get(j,{}).get("status")!="caption_ready":raise HTTPException(404,"Видео не готово")
        if any(x["status"] in ("working","batch") for x in jobs.values()):raise HTTPException(409,"Сервер занят")
        jobs[j].update(status="working",message="Подготавливаю исправленный текст")
    root=BASE/j
    try:
        words=get_json(j,"words.json")
        replacements=payload.get("words")
        if not isinstance(replacements,list) or len(replacements)!=len(words) or not all(isinstance(w,str) and len(w)<=100 for w in replacements) or not any(w.strip() for w in replacements):raise HTTPException(400,"Некорректный текст")
        for word,new in zip(words,replacements):word["word"]=new.strip().replace("\n"," ").replace("\r"," ")
        root.mkdir(exist_ok=True)
        fetch_obj(j,"input.video",root/"input.video")
        cfg=get_json(j,"config.json")
        put_json(j,"words.json",words)
        save_state(j)
    except Exception as e:
        update(j,status="caption_ready",message="Не удалось применить исправления: "+str(e))
        if isinstance(e,HTTPException):raise
        raise HTTPException(503,"Не удалось подготовить видео")
    threading.Thread(target=cap_process,args=(j,root,cfg),daemon=True).start()
    return {"ok":True}

@app.get("/api/captions/{j}/{kind}")
def cap_download(j:str,kind:str,download:bool=False):
    with lock:
        if not j.startswith("cap-") or jobs.get(j,{}).get("status")!="caption_ready" or kind not in ("video","srt"):raise HTTPException(404)
    name="output.mp4" if kind=="video" else "captions.srt"
    require_storage()
    if not exists(j,name):raise HTTPException(404)
    return RedirectResponse(signed(j,name,("racks-captions.mp4" if download else None) if kind=="video" else "racks-captions.srt"),status_code=302,headers={"Cache-Control":"no-store"})

def cap_smoke():
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        cfg=dict(accent="white",size=80,position="lower",style="plain",dimensions=(360,640))
        (root/"config.json").write_text(json.dumps(cfg),encoding="utf8")
        assert Path("/usr/local/share/fonts/racks/Montserrat-ExtraBold.ttf").is_file()
        assert "Montserrat" in cmd(["fc-match","-f","%{family} %{style}","Montserrat ExtraBold"])
        words=[dict(word="Привет",start=.3,end=.7),dict(word="мир!",start=1.1,end=1.5)]
        cap_write_subs(root,words,cfg)
        assert "00:00:00,300" in (root/"captions.srt").read_text()
        assert "Montserrat ExtraBold" in (root/"captions.ass").read_text()
        cmd(["ffmpeg","-v","error","-y","-f","lavfi","-i","color=c=black:s=360x640:r=24","-f","lavfi","-i","sine=frequency=220","-t","2","-c:v","libx264","-threads","1","-c:a","aac","-f","mp4",root/"input.video"])
        cap_render(root)
        info=json.loads(cmd(["ffprobe","-v","error","-show_streams","-of","json",root/"output.mp4"]))
        v=next(x for x in info["streams"] if x["codec_type"]=="video")
        assert (v["width"],v["height"],v["r_frame_rate"])==(360,640,"24/1")
        assert any(x["codec_type"]=="audio" for x in info["streams"])
        frames=[cmd(["ffmpeg","-v","error","-ss",str(t),"-i",root/"output.mp4","-frames:v","1","-an","-threads","1","-f","md5","-"]) for t in (.1,.5,1.2)]
        assert len(set(frames))==3,"Caption frames did not change"
        print("CAPTION SMOKE PASSED: Montserrat white, soft shadow, Cyrillic, original dimensions/FPS and audio",flush=True)

if __name__=="__main__":
    import sys
    if len(sys.argv)>2 and sys.argv[1]=="--caption-worker":cap_child(sys.argv[2])
    elif len(sys.argv)>1 and sys.argv[1]=="--caption-test":cap_smoke()
elif __name__=="app" and not os.getenv("RACKS_PASSWORD"):
    cap_smoke()
