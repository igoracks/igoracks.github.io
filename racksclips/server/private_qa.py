"""One-off real-media regression. Never print or publish private media or transcripts."""
import gc,json,os,statistics,subprocess,tempfile,time
from pathlib import Path
import requests
from faster_whisper import WhisperModel
BASE="https://racksclips-production.up.railway.app/api/internal/qa"
def token():
    r=requests.get(os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"],params={"audience":"racksclips-private-qa-v1"},headers={"Authorization":"Bearer "+os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]},timeout=20)
    if r.status_code!=200:raise RuntimeError("OIDC token unavailable")
    return {"Authorization":"Bearer "+r.json()["value"]}
def run(args):
    p=subprocess.run([str(x) for x in args],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    if p.returncode:raise RuntimeError("Media preprocessing failed")
def fetch(path):
    for attempt in range(40):
        try:
            with requests.get(BASE+"/source",headers=token(),stream=True,timeout=(15,120),allow_redirects=True) as r:
                if r.status_code==409:raise RuntimeError("Test already completed")
                if r.status_code==200:
                    with path.open("wb") as f:
                        for chunk in r.iter_content(1024*1024):f.write(chunk)
                    if path.stat().st_size>1024:return
        except requests.RequestException:pass
        time.sleep(15)
    raise RuntimeError("Private source unavailable")
def transcribe(model,path):
    segments,info=model.transcribe(str(path),language="ru",beam_size=5,word_timestamps=True,condition_on_previous_text=False,vad_filter=False,temperature=0.0)
    words=[]
    for segment in segments:
        for w in segment.words or []:
            if w.end>w.start and w.word.strip():
                words.append(dict(word=w.word.strip(),start=round(w.start,3),end=round(w.end,3),probability=round(float(w.probability),4)))
    if not words:raise RuntimeError("No valid recognized words")
    return dict(words=words,median_probability=statistics.median(w["probability"] for w in words),low_confidence=sum(w["probability"]<.5 for w in words))
def main():
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        video=root/"source.mp4"
        fetch(video)
        print("Private test source retrieved",flush=True)
        run(["ffmpeg","-v","error","-y","-i",video,"-vn","-ar","44100","-ac","2",root/"original.wav"])
        video.unlink()
        run(["python","-m","demucs","--two-stems","vocals","-n","htdemucs","-d","cpu","-j","1","--out",root/"stems",root/"original.wav"])
        vocals=root/"stems"/"htdemucs"/"original"/"vocals.wav"
        if not vocals.exists():raise RuntimeError("Isolated vocal missing")
        print("Vocal separation complete",flush=True)
        gc.collect()
        model=WhisperModel("large-v3",device="cpu",compute_type="int8",cpu_threads=4,num_workers=1)
        results={}
        for name,path in (("original",root/"original.wav"),("vocals",vocals)):
            results[name]=transcribe(model,path)
            print(name+" pass complete; "+str(len(results[name]["words"]))+" words",flush=True)
        response=requests.post(BASE+"/result",headers=token(),json={"engine":"large-v3-int8-dual","passes":results},timeout=60)
        if response.status_code!=200:raise RuntimeError("Private result not accepted: HTTP "+str(response.status_code))
        print("Private result saved; no media artifacts published",flush=True)
if __name__=="__main__":
    try:main()
    except Exception as e:
        # Exceptions from HTTP libraries may contain signed source URLs.
        print("QA failed: "+type(e).__name__,flush=True)
        raise SystemExit(1)
