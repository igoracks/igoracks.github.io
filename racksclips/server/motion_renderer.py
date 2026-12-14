"""Lyric layout and motion rendering, with source words preserved."""
import math, tempfile, shutil
from pathlib import Path
import motion

def make_renderer(ROOT,master,words,artist,title,clip_seconds,resolution,length,exact_windows,duration,audio=None,fixed_start=None,force_motion=False):
    audio=audio if audio is not None else motion.Audio(master)
    groups=[]
    for w in words:
        if not groups or groups[-1][-1]["run"]!=w["run"] or groups[-1][-1]["line"]!=w["line"] or len(groups[-1])>=3:
            groups.append([])
        groups[-1].append(w)
    starts=exact_windows(words,length,clip_seconds)
    backgrounds=sorted(p for p in (ROOT/"backgrounds").iterdir() if p.suffix.lower() in (".mp4",".mov",".mkv",".webm"))
    def ts(t):
        n=max(0,round(t*100));h,n=divmod(n,360000);m,n=divmod(n,6000);s,c=divmod(n,100)
        return f"{h}:{m:02}:{s:02}.{c:02}"
    def safe(s):return s.replace("\\","＼").replace("{","｛").replace("}","｝")
    def ac(c):return r"{\1c"+motion.color(c)+"}"
    def render(i,output):
        style=i%len(motion.STYLES);s=starts[i%len(starts)] if fixed_start is None else max(0.,min(fixed_start,length-clip_seconds))
        e=s+clip_seconds;d=clip_seconds
        base,accent,other=motion.palette(style,i)
        white=(249,248,242)
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);ass=p/"captions.ass"
            header="""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,Montserrat ExtraBold,92,&H00FFFFFF,&H00FFFFFF,&H00090909,&H55000000,0,0,0,0,100,100,0,0,1,3,1,5,90,120,0,1
Style: Brand,Montserrat ExtraBold,28,&H00FFFFFF,&H00FFFFFF,&H00090909,&H00000000,0,0,0,0,100,100,2,0,1,2,0,5,90,120,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
            events=[]
            def add(a,b,t,sty="Main",layer=1):
                a=max(0,a-s);b=min(d,b-s)
                if round(b*100)>round(a*100):events.append(f"Dialogue: {layer},{ts(a)},{ts(b)},{sty},,0,0,0,,{t}")
            layouts=[(540,960,5,202),(540,835,5,174),(540,1030,5,190),(540,960,5,198),(540,930,5,182),(540,850,5,174),(540,1010,5,196),(540,960,5,202),(540,1020,5,192),(540,900,5,190)]
            x,y,an,maxsize=layouts[style]
            for gi,group in enumerate(groups):
                g=[w for w in group if w["end"]>s and w["start"]<e]
                if not g:continue
                full=" ".join(w["word"] for w in g)
                mode="single" if style in (3,6,7) else "phrase"
                for k,w in enumerate(g):
                    a,b=w["start"],w["end"]
                    if k+1<len(g) and g[k+1]["start"]-b<=.16:b=g[k+1]["start"]
                    elif k+1==len(g):b=min(e,b+.045)
                    if mode=="single":
                        lines=[[w]]
                        fs=motion.font_size(w["word"],maxsize+34,760)
                    else:
                        lines=[g]
                        fs=motion.font_size(full,maxsize,760)
                        if len(g)>1 and fs<maxsize*.88:
                            # Stack words into a compact poster-like composition; never shrink a phrase into a caption strip.
                            lines=[[v] for v in g] if len(g)==2 else [g[:1],g[1:]]
                            fs=min(motion.font_size(" ".join(v["word"] for v in line),maxsize,760) for line in lines)
                            if fs<maxsize*.68:
                                lines=[[v] for v in g]
                                fs=min(motion.font_size(v["word"],maxsize,760) for v in g)
                    rendered=[]
                    for line in lines:
                        rendered.append(" ".join(ac(accent if v is w and mode!="single" else white)+safe(v["word"]) for v in line))
                    # Bass punches are applied at word onset and during sustained words.
                    kick=audio.at(max(0.,a))[0]
                    scale=round(100+kick*12)
                    yy=y+((gi%3)-1)*24 if style in (0,6,9) else y
                    span=max(1,round((b-a)*1000))
                    move=rf"\an{an}\pos({x},{yy})\fs{fs}\fscx{scale}\fscy{scale}\t(0,{min(110,span)},\fscx100\fscy100)"
                    for m in range(120,span-80,70):
                        now=audio.at(max(0.,a+m/1000))[0]
                        before=audio.at(max(0.,a+(m-70)/1000))[0]
                        if now>.52 and now-before>.10:
                            peak=round(100+now*12)
                            move+=rf"\t({m},{m+25},\fscx{peak}\fscy{peak})\t({m+25},{min(span,m+105)},\fscx100\fscy100)"
                    if style==6:move+=r"\frz-2\t(0,90,\frz0)"
                    if mode=="single":rendered=[ac(white)+safe(w["word"])]
                    content=r"\N".join(rendered)
                    # Two layers: dark soft separation from the light field, then crisp Montserrat.
                    plain=r"\N".join(" ".join(safe(v["word"]) for v in line) for line in lines)
                    add(a,b,"{"+move+r"\1c&H000000&\3c&H000000&\bord12\blur8\shad0\alpha&H45&}"+plain,layer=0)
                    add(a,b,"{"+move+r"\3c&H101010&\bord3\shad0\blur0.4}"+content,layer=2)
            # No diagnostic style names, clip numbers, frames or UI marks in exported videos.
            ass.write_text(header+"\n".join(events)+"\n",encoding="utf8")
            local=p/"clip.mp4"
            bg=None if force_motion or not backgrounds else backgrounds[i%len(backgrounds)]
            motion.render_background(master,s,d,style,i,audio,ass,local,resolution,bg)
            if abs(duration(local)-d)>.10:raise RuntimeError(f"Неверная длительность видео: {duration(local):.3f} вместо {d} сек.")
            partial=output.with_suffix(".partial.mp4");shutil.copyfile(local,partial);partial.replace(output)
        return dict(start=s,end=e,style=motion.STYLES[style],seed=i)
    render.audio=audio
    return render
