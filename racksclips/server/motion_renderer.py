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
            layouts=[(125,1240,4,116),(540,900,5,100),(540,1100,5,116),(540,820,5,114),(125,1180,4,107),(540,940,5,100),(540,1080,5,112),(540,960,5,124),(540,1040,5,112),(120,920,4,124)]
            x,y,an,maxsize=layouts[style]
            for gi,group in enumerate(groups):
                g=[w for w in group if w["end"]>s and w["start"]<e]
                if not g:continue
                full=" ".join(w["word"] for w in g)
                mode="single" if style in (0,3,7) else "phrase"
                for k,w in enumerate(g):
                    a,b=w["start"],w["end"]
                    if k+1<len(g) and g[k+1]["start"]-b<=.16:b=g[k+1]["start"]
                    elif k+1==len(g):b=min(e,b+.045)
                    if mode=="single":
                        lines=[[w]]
                        fs=motion.font_size(w["word"],maxsize+25,750)
                    else:
                        lines=[g]
                        fs=motion.font_size(full,maxsize,750)
                        if len(g)>1 and fs<maxsize*.80:
                            cut=(len(g)+1)//2;lines=[g[:cut],g[cut:]]
                            fs=min(motion.font_size(" ".join(v["word"] for v in line),maxsize,750) for line in lines)
                    rendered=[]
                    for line in lines:
                        rendered.append(" ".join(ac(accent if v is w and mode!="single" else white)+safe(v["word"]) for v in line))
                    kick=audio.at(max(0.,a))[0]
                    scale=round(100+kick*9)
                    yy=y+((gi%3)-1)*35 if style in (0,6,9) else y
                    pos=rf"\an{an}\pos({x},{yy})\fs{fs}\bord{4 if style in (2,7,9) else 3}\shad{2 if style==8 else 1}\fscx{scale}\fscy{scale}\t(0,110,\fscx100\fscy100)"
                    if style==6:pos+=r"\frz-2\t(0,100,\frz0)"
                    if style==4:pos+=r"\fsp2"
                    if mode=="single":rendered=[ac(accent)+safe(w["word"])]
                    add(a,b,"{"+pos+"}"+r"\N".join(rendered))
            label=artist.strip()+"  /  "+title.strip() if title.strip() else artist.strip()
            label_size=motion.font_size(label,28,740)
            add(s,e,rf"{{\an7\pos(95,120)\fs{label_size}}}"+safe(label),"Brand")
            add(s,e,r"{\an1\pos(95,1770)\fs24}"+motion.STYLES[style]+f"  /  {i+1:03}","Brand")
            ass.write_text(header+"\n".join(events)+"\n",encoding="utf8")
            local=p/"clip.mp4"
            bg=None if force_motion or not backgrounds else backgrounds[i%len(backgrounds)]
            motion.render_background(master,s,d,style,i,audio,ass,local,resolution,bg)
            if abs(duration(local)-d)>.10:raise RuntimeError(f"Неверная длительность видео: {duration(local):.3f} вместо {d} сек.")
            partial=output.with_suffix(".partial.mp4");shutil.copyfile(local,partial);partial.replace(output)
        return dict(start=s,end=e,style=motion.STYLES[style],seed=i)
    render.audio=audio
    return render
