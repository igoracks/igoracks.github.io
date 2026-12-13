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
def get_model(name):
    import torch, stable_whisper
    torch.set_num_threads(max(1,min(4,os.cpu_count() or 2)))
    if name not in models:
        models.clear()
        models[name]=stable_whisper.load_model(name,device="cpu")
    return models[name]
@app.middleware("http")
async def auth(req:Request,call_next):
    if req.url.path=="/healthz":return await call_next(req)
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
def health():return {"ok":True}
@app.get("/",response_class=HTMLResponse)
def home():return (Path(__file__).parent/"index.html").read_text(encoding="utf8")
def cmd(args,cwd=None):
    p=subprocess.run([str(x) for x in args],cwd=cwd,capture_output=True,text=True,timeout=900)
    if p.returncode:raise RuntimeError(p.stderr[-2500:])
    return p.stdout
def duration(p):
    return float(cmd(["ffprobe","-v","error","-show_entries","format=duration","-of","default=nw=1:nk=1",p]).strip())
def update(j,**kw):
    with lock: jobs[j].update(kw)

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


def prepare(job_id,master,vocal,text,artist,title,language,model_name,clip_seconds,resolution):
    ROOT=BASE/job_id
    length=duration(master)
    if not 5<=length<=600:raise ValueError("Песня должна длиться от 5 секунд до 10 минут")
    if vocal and abs(duration(vocal)-length)>0.2:raise ValueError("Вокал и мастер должны иметь одинаковое начало и длительность")
    update(job_id,message="AI сопоставляет твой текст с аудио. Это самая тяжёлая операция.")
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
    update(job_id,message="AI анализирует вокал и ищет опорные слова")
    # First get acoustic anchors without imposing the entire lyrics on the audio.
    transcript=m.transcribe(str(audio),language=language,word_timestamps=True,regroup=False,condition_on_previous_text=False,verbose=False)
    raw=timed_tokens(transcript,length)
    initial=match_tokens(src,raw,forced=False)
    update(job_id,message=f"Найдено опорных слов: {len(initial)}/{len(src)}. Уточняю синхронизацию")
    matched,anchors=recover_timing(src,raw,m,audio,length,language,ROOT,lambda msg:update(job_id,message=msg))
    words=build_word_records(src,matched,length)
    # If acoustic anchors are too sparse, try a full forced pass, but accept it
    # only if it covers nearly the entire original, with valid timestamps.
    if len(words)<len(src)*.85:
        update(job_id,message="Дополнительная попытка прямого выравнивания")
        forced=m.align(str(audio),clean,language=language,original_split=True,remove_instant_words=False,verbose=False)
        fw=build_word_records(src,match_tokens(src,timed_tokens(forced,length),forced=True),length)
        if len(fw)>=len(src)*.95 and len(fw)>len(words):
            words=fw
    if not words:raise ValueError("Не удалось получить надёжные таймкоды. Попробуй более точную AI-модель small.")
    estimated=sum(w["method"]=="estimated" for w in words)
    missing=len(src)-len(words)
    report=f"Размечено {len(words)}/{len(src)} слов. Приблизительных: {estimated}. Без таймкодов: {missing}. "
    if missing:report+="Неразмеченные участки исключены из клипов. "
    (ROOT/"sync.json").write_text(json.dumps({"words":words,"total":len(src),"estimated":estimated,"missing":missing,"anchors":anchors},ensure_ascii=False,indent=2),encoding="utf8")
    print("ALIGNMENT:",report,flush=True)
    update(job_id,alignment_report=report)

    import tempfile
    PALETTES=[("#090a0e","#414956","#e2ff79"),("#140607","#77303b","#ff6767"),("#100c05","#806335","#ffcc77"),("#06110b","#315d41","#b7ff99"),("#060c20","#394f80","#b9d6ff"),("#120a1e","#6a4080","#eab9ff"),("#101010","#555555","#ffffff"),("#061415","#306367","#a1ffef"),("#170b04","#80421f","#ffaf65"),("#07121c","#3f657a","#c9f5ff")]
    groups=[]
    for w in words:
        if not groups or groups[-1][-1]["run"]!=w["run"] or groups[-1][-1]["line"]!=w["line"] or len(groups[-1])>=4 or len(" ".join(x["word"] for x in groups[-1])+w["word"])>28:groups.append([])
        groups[-1].append(w)
    run_ends={}
    for w in words:run_ends[w["run"]]=min(length,w["end"]+.10)
    candidates=[]
    for g in groups:
        run=g[0]["run"];s=max(0,g[0]["start"]-.08);e=run_ends[run]
        if e-s>=5:candidates.append((s,e,run))
    if not candidates:raise ValueError(report+"Нет непрерывного размеченного фрагмента от 5 секунд. Попробуй small или чистый вокал.")
    long=[x for x in candidates if x[1]-x[0]>=clip_seconds-2]
    starts=long or candidates
    random.Random(917).shuffle(starts)
    backgrounds=sorted(p for p in (ROOT/"backgrounds").iterdir() if p.suffix.lower() in (".mp4",".mov",".mkv",".webm"))
    def clip_plan(i):
        s,limit,run=starts[i%len(starts)]
        target=min(limit,s+clip_seconds+[-2,0,2,1,-1][i%5])
        ends=[min(limit,g[-1]["end"]+.1) for g in groups if g[0]["run"]==run and s+5<=g[-1]["end"]+.1<=min(limit,target+1.5)]
        e=min(ends,key=lambda a:abs(a-target)) if ends else target
        return dict(start=s,end=e,theme=i%10,mode=["karaoke","word","line"][i%3],run=run)
    def ts(t):
        n=max(0,round(t*100)); h,n=divmod(n,360000); m,n=divmod(n,6000); s,c=divmod(n,100)
        return f"{h}:{m:02}:{s:02}.{c:02}"
    def safe(s):return s.replace("\\","＼").replace("{","｛").replace("}","｝")
    def ac(c):return r"{\1c&H"+c[5:7]+c[3:5]+c[1:3]+"&}"
    def render(i,output):
        plan=clip_plan(i); s,e=plan["start"],plan["end"]; d=e-s
        base,mid,accent=PALETTES[plan["theme"]]
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp); ass=p/"captions.ass"
            header="""[Script Info]
    ScriptType: v4.00+
    PlayResX: 1080
    PlayResY: 1920
    WrapStyle: 0
    ScaledBorderAndShadow: yes
    [V4+ Styles]
    Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
    Style: Main,DejaVu Sans,74,&H00FFFFFF,&H00FFFFFF,&H00111111,&H66000000,-1,0,0,0,100,100,0,0,1,5,1,5,100,140,0,1
    Style: Brand,DejaVu Sans,31,&H00FFFFFF,&H00FFFFFF,&H00111111,&H00000000,0,0,0,0,100,100,1,0,1,2,0,5,100,140,0,1
    [Events]
    Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
    """
            events=[]
            def add(a,b,t,style="Main"):
                a=max(0,a-s);b=min(d,b-s)
                if round(b*100)>round(a*100):events.append(f"Dialogue: 0,{ts(a)},{ts(b)},{style},,0,0,0,,{t}")
            pos=r"{\pos(510,"+str([860,960,1080][i%3])+")}"
            for g in groups:
                if g[0]["run"]!=plan["run"]:continue
                g=[w for w in g if w["end"]>s and w["start"]<e]
                if not g:continue
                if plan["mode"]=="line":
                    add(g[0]["start"],g[-1]["end"],pos+" ".join(safe(w["word"]) for w in g))
                else:
                    for k,w in enumerate(g):
                        if plan["mode"]=="word": t=pos+ac(accent)+r"{\fs92\fscx90\fscy90\t(0,90,\fscx100\fscy100)}"+safe(w["word"])
                        else:t=pos+" ".join((ac(accent) if j==k else ac("#cccccc"))+safe(x["word"]) for j,x in enumerate(g))
                        add(w["start"],w["end"],t)
            add(s,e,r"{\pos(510,220)}"+safe(artist),"Brand")
            add(s,e,r"{\pos(510,1460)}"+safe(title),"Brand")
            ass.write_text("\n".join(line.lstrip() for line in header.splitlines())+"\n"+"\n".join(events)+"\n",encoding="utf8")
            W=resolution;H=round(W*16/9/2)*2
            if backgrounds:
                inputs=["-stream_loop","-1","-i",backgrounds[i%len(backgrounds)]]
                vf=f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps=30,eq=brightness=-0.15"
            else:
                r=random.Random(917+i);im=Image.new("RGB",(540,960),base);draw=ImageDraw.Draw(im)
                cx,cy=r.randint(90,450),r.randint(160,800)
                def rgb(c):return tuple(int(c[j:j+2],16) for j in (1,3,5))
                for rad in range(650,10,-8):
                    f=(1-rad/650)*.85; col=tuple(round(a+(b-a)*f) for a,b in zip(rgb(base),rgb(mid)))
                    draw.ellipse((cx-rad,cy-rad,cx+rad,cy+rad),fill=col)
                im=im.filter(ImageFilter.GaussianBlur(35));draw=ImageDraw.Draw(im,"RGBA")
                for j in range(18):
                    rr=j*33+20
                    if i%2:draw.line((j*50-400,0,j*50,960),fill=(*rgb(accent),24),width=2)
                    else:draw.ellipse((cx-rr,cy-rr,cx+rr,cy+rr),outline=(*rgb(accent),25),width=2)
                im.save(p/"bg.png")
                inputs=["-i",p/"bg.png"]
                vf=f"scale={W*2}:{H*2},zoompan=z='min(1+on*0.0005,1.25)':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d={math.ceil(d*30)+2}:s={W}x{H}:fps=30"
            local=p/"clip.mp4"
            cmd(["ffmpeg","-hide_banner","-loglevel","error","-y","-filter_threads","2",*inputs,"-ss",str(s),"-i",master,"-map","0:v:0","-map","1:a:0","-t",str(d),"-vf",vf+",ass=captions.ass,format=yuv420p","-c:v","libx264","-threads","2","-preset","veryfast","-crf","22","-c:a","aac","-b:a","192k","-movflags","+faststart",local],cwd=p)
            if duration(local)<d-.3:raise RuntimeError("Неполный клип")
            partial=output.with_suffix(".partial.mp4");shutil.copyfile(local,partial);partial.replace(output)
        return plan

    update(job_id,message="Рендер первого ролика")
    render(0,ROOT/"preview.mp4")
    return render
def first(j,master,vocal,text,artist,title,language,model_name,clip_seconds,resolution):
    try:
        with worker_lock:
            r=prepare(j,master,vocal,text,artist,title,language,model_name,clip_seconds,resolution)
            update(j,status="preview",message="Первый ролик готов. "+jobs[j].get("alignment_report","")+"Проверь синхронизацию перед пакетным рендером.",render=r,done=1)
    except Exception as e:update(j,status="error",message=str(e))
def batch(j):
    try:
        with worker_lock:
            ROOT=BASE/j
            r=jobs[j]["render"]
            out=ROOT/"videos";out.mkdir(exist_ok=True)
            for i in range(100):
                file=out/f"clip_{i+1:03}.mp4"
                if not file.exists():r(i,file)
                update(j,done=i+1,message=f"Рендеринг: {i+1}/100")
            update(j,message="Упаковка архива")
            with zipfile.ZipFile(ROOT/"clips.zip","w",compression=zipfile.ZIP_STORED) as z:
                for f in sorted(out.glob("*.mp4")):z.write(f,f.name)
            update(j,status="complete",message="100 роликов готовы. "+jobs[j].get("alignment_report",""),done=100)
    except Exception as e:update(j,status="error",message=str(e))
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
    if not lyrics.strip() or len(lyrics)>30000:raise HTTPException(400,"Добавь авторский текст")
    if len(artist)>80 or len(title)>100 or language not in ("ru","en") or model not in ("base","small") or seconds not in (15,30):raise HTTPException(400,"Некорректные настройки")
    with lock:
        if any(x["status"] in ("working","batch") for x in jobs.values()):raise HTTPException(409,"Уже выполняется задача")
        j=secrets.token_hex(16)
        jobs[j]={"status":"working","message":"Загрузка файлов","done":0}
    root=BASE/j;root.mkdir();(root/"backgrounds").mkdir()
    try:
        m=root/"master.audio";await save(master,m,100*1024**2)
        v=None
        if vocal and vocal.filename:
            v=root/"vocal.audio";await save(vocal,v,100*1024**2)
        if background and background.filename:await save(background,root/"backgrounds"/"background.mp4",250*1024**2)
    except Exception:
        with lock:jobs.pop(j,None)
        shutil.rmtree(root,ignore_errors=True);raise
    threading.Thread(target=first,args=(j,m,v,lyrics,artist,title,language,model,seconds,1080),daemon=True).start()
    return {"id":j}
@app.get("/api/jobs/{j}")
def status(j:str):
    with lock:
        if j not in jobs:raise HTTPException(404,"Задача не найдена")
        return {k:v for k,v in jobs[j].items() if k!="render"}
@app.post("/api/jobs/{j}/batch")
def start_batch(j:str):
    with lock:
        if j not in jobs:raise HTTPException(404)
        if jobs[j]["status"]!="preview":raise HTTPException(409,"Сначала нужен предпросмотр")
        if any(x["status"] in ("working","batch") for x in jobs.values()):raise HTTPException(409,"Уже выполняется задача")
        jobs[j].update(status="batch",done=0,message="Начинаю пакет")
    threading.Thread(target=batch,args=(j,),daemon=True).start()
    return {"ok":True}
@app.get("/api/jobs/{j}/file/{kind}")
def download(j:str,kind:str):
    if j not in jobs or kind not in ("preview","clips","sync"):raise HTTPException(404)
    f=BASE/j/{"preview":"preview.mp4","clips":"clips.zip","sync":"sync.json"}[kind]
    if not f.is_file() or kind=="clips" and jobs[j]["status"]!="complete":raise HTTPException(404)
    return FileResponse(f,media_type={"preview":"video/mp4","clips":"application/zip","sync":"application/json"}[kind],filename=None if kind=="preview" else f.name)
