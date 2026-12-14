"""RACKS motion engine. All graphics are computed from the actual soundtrack."""
import math, random, subprocess, hashlib, os
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw, ImageFont
W,H,FPS=540,960,24
FONT="/usr/local/share/fonts/racks/Montserrat-ExtraBold.ttf"
STYLES=("INK","SPECTRUM","ACID","TUNNEL","NOIR","OSCILLOSCOPE","GLITCH","KALEIDOSCOPE","CHROME","BRUTAL")
COLORS=[("#0b0d12","#bdfb37","#e5e9e4"),("#0c1119","#00e5c8","#606cff"),("#130a20","#ff40c8","#b0ff24"),("#090912","#fc7342","#f7d99d"),("#080809","#e4e4df","#777777"),("#071417","#50facb","#e7f3ed"),("#100910","#ff334f","#72dcff"),("#120d21","#8c5bff","#ffcb59"),("#111316","#a9f2ff","#d9d2ca"),("#14130d","#f5e4c4","#ff4b26")]
def rgb(h):return tuple(int(h[i:i+2],16) for i in (1,3,5))
def blend(a,b,x):
    x=max(0.,min(1.,float(x)))
    return tuple(int(u+(v-u)*x) for u,v in zip(a,b))
def gain(x):
    return np.clip(x,0,1)
class Audio:
    def __init__(self,master):
        sr=16000
        raw=subprocess.run(["ffmpeg","-v","error","-i",str(master),"-vn","-ac","1","-ar",str(sr),"-f","f32le","-"],capture_output=True,check=True,timeout=120).stdout
        x=np.frombuffer(raw,np.float32)
        if not x.size:raise ValueError("Пустая звуковая дорожка")
        self.sr=sr;self.x=x;self.fps=30
        n=int(math.ceil(len(x)/sr*self.fps))+1; win=2048; half=win//2
        f=np.fft.rfftfreq(win,1/sr)
        edges=np.geomspace(35,7800,49)
        self.spec=np.zeros((n,48),np.float32)
        self.low=np.zeros(n,np.float32);self.high=np.zeros(n,np.float32);self.mid=np.zeros(n,np.float32)
        pad=np.pad(x,(half,half+win));window=np.hanning(win)
        ranges=[(np.searchsorted(f,a),max(np.searchsorted(f,a)+1,np.searchsorted(f,b))) for a,b in zip(edges[:-1],edges[1:])]
        for i in range(n):
            k=int(i*sr/self.fps);v=np.abs(np.fft.rfft(pad[k:k+win]*window))
            self.spec[i]=[np.max(v[a:b]) for a,b in ranges]
            self.low[i]=np.sqrt(np.sum(v[(f>=30)&(f<130)]**2))
            self.mid[i]=np.sqrt(np.sum(v[(f>=150)&(f<2200)]**2))
            self.high[i]=np.sqrt(np.sum(v[(f>=3500)&(f<7800)]**2))
        for v in (self.low,self.mid,self.high):
            v[:]=gain(v/max(float(np.percentile(v,95)),1e-5))
        ref=np.maximum(np.percentile(self.spec,95,axis=0),.08)
        self.spec=gain((self.spec/ref)**.65)
        prev=np.r_[self.low[0],self.low[:-1]]
        onset=gain((self.low-prev)*4.5)
        self.kick=np.maximum(onset,self.low*.38)
        for i in range(1,n):self.kick[i]=max(self.kick[i],self.kick[i-1]*.72)
    def at(self,t):
        i=max(0,min(len(self.low)-1,int(t*self.fps)))
        p=max(0,int(t*self.sr)-256)
        w=self.x[p:p+512]
        if len(w)<512:w=np.pad(w,(0,512-len(w)))
        return float(self.kick[i]),float(self.low[i]),float(self.mid[i]),float(self.high[i]),self.spec[i],w[::4]
def palette(style,seed):
    base,a,b=map(rgb,COLORS[style])
    r=random.Random(10007+seed)
    # Variations are in palettes and geometry, not just palette swaps.
    if seed>=10 and style not in (4,8):
        hue=r.random()
        import colorsys
        a=tuple(int(255*x) for x in colorsys.hsv_to_rgb(hue,.73,.99))
        b=tuple(int(255*x) for x in colorsys.hsv_to_rgb((hue+.38)%1,.50,.97))
    return base,a,b
GX,GY=np.meshgrid(np.linspace(-1,1,135),np.linspace(-1.78,1.78,240))
def frame(style,seed,t,feat):
    kick,bass,mid,high,spec,wave=feat
    base,a,b=palette(style,seed);r=random.Random(1977+seed)
    phase=r.uniform(0,math.tau);sign=r.choice((-1,1));cx=W/2+math.sin(t*.64+phase)*36;cy=H/2
    im=Image.new("RGB",(W,H),base);d=ImageDraw.Draw(im)
    pulse=1+kick*.18
    if style==0: # type-led editorial: diagonal slabs, margins, sharp contrast
        shift=int(160*math.sin(t*.7+phase)+kick*70)
        d.polygon([(0,0),(W,0),(W,230+shift),(0,410+shift)],fill=blend(base,a,.85))
        d.polygon([(0,760-shift),(W,600-shift),(W,H),(0,H)],fill=blend(base,b,.18))
        for k in range(6):
            y=70+k*24+int(10*high);d.rectangle((30,y,30+int((150+80*k)*float(spec[k*6])),y+3),fill=base)
        d.line((30,30,30,H-30),fill=b,width=2);d.line((W-30,30,W-30,H-30),fill=b,width=2)
        d.rectangle((40,680,40+int((W-80)*bass),694),fill=a)
    elif style==1: # actual logarithmic FFT spectrum
        for y in range(100,H,80):d.line((25,y,W-25,y),fill=blend(base,a,.13))
        for i,v in enumerate(spec):
            x=24+i*10;h=8+float(v)*260
            col=blend(a,b,i/47)
            d.rounded_rectangle((x,H*.75-h,x+7,H*.75),radius=3,fill=col)
            d.rectangle((x,H*.25,x+7,H*.25+float(v)*100),fill=blend(base,col,.32))
            d.line((x,H*.75-h-10,x+7,H*.75-h-10),fill=b,width=2)
        rad=int(110+100*kick);d.ellipse((cx-rad,cy-rad,cx+rad,cy+rad),outline=blend(base,a,.35),width=3)
    elif style==2: # liquid interference field, smoothly morphing
        xx=GX*pulse;yy=GY*pulse
        z=np.sin(xx*5.8+np.sin(yy*3.7+t*.8+phase)*2.8+t*.55)+np.sin(yy*6.3+np.cos(xx*4.6-t*.63)*2.2)+np.cos((xx*xx+yy*yy)*(3.5+bass*2.8)-t*1.9)
        val=gain((np.sin(z*1.65+phase+t*.31)+1)*.5)
        edge=gain(np.abs(np.sin(z*3.2))*1.1)
        pix=np.zeros((240,135,3),np.uint8)
        for k in range(3):pix[:,:,k]=np.clip(base[k]+(a[k]-base[k])*val*.76+(b[k]-base[k])*edge*.20,0,255)
        im=Image.fromarray(pix).resize((W,H),Image.Resampling.BICUBIC);d=ImageDraw.Draw(im)
    elif style==3: # perspective tunnel, actual changing vanishing point
        vx=cx+45*math.sin(t*.5);vy=cy+70*math.cos(t*.33+phase)
        n=7+seed%4;rot=t*.24*sign+phase
        rings=[]
        for k in range(13):
            z=((k/13+t*.32+bass*.09)%1)**2;rad=20+z*720
            pts=[(vx+math.cos(rot+q*math.tau/n)*rad,vy+math.sin(rot+q*math.tau/n)*rad*1.25) for q in range(n)]
            rings.append((rad,pts))
        rings.sort()
        for k,(rad,pts) in enumerate(rings):
            col=blend(base,a,.25+.6*k/12)
            d.line(pts+[pts[0]],fill=col,width=1+int(kick*3))
        for q in range(n):d.line((rings[0][1][q],rings[-1][1][q]),fill=blend(base,b,.45),width=2)
    elif style==4: # monochrome grain / moving film-light
        rad=np.sqrt((GX-.3*math.sin(t*.5+phase))**2+(GY-.55*math.cos(t*.32))**2)
        field=gain(1-rad*.68)*(.52+.18*kick)
        grain=np.random.default_rng(seed*100000+int(t*12)).normal(0,.022,field.shape)
        mono=np.uint8(gain(field+grain)*255)
        im=Image.fromarray(mono).convert("RGB").resize((W,H),Image.Resampling.BILINEAR);d=ImageDraw.Draw(im)
        for y in range(0,H,9):d.line((0,y,W,y),fill=(18,18,18),width=1)
        for k in range(5):
            rr=100+k*75+int(bass*50);d.ellipse((cx-rr,cy-rr,cx+rr,cy+rr),outline=(80+k*15,)*3,width=1)
        d.rectangle((25,25,W-25,H-25),outline=(143,143,143),width=1)
    elif style==5: # real PCM oscilloscope traces
        for k in range(9):d.line((0,k*120,W,k*120),fill=blend(base,a,.10))
        for k in range(6):d.line((k*108,0,k*108,H),fill=blend(base,a,.10))
        for y,amp,c in [(H*.26,125,a),(H*.74,145,b),(H*.50,70,blend(base,a,.6))]:
            vals=wave if y!=H*.74 else wave[::-1]
            points=[(20+i*(W-40)/(len(vals)-1),y+float(v)*amp*2.5*pulse) for i,v in enumerate(vals)]
            d.line(points,fill=blend(base,c,.25),width=11);d.line(points,fill=c,width=3)
        for i,v in enumerate(spec[::2]):
            d.rectangle((30+i*20,895-float(v)*100,42+i*20,895),fill=blend(a,b,i/24))
    elif style==6: # animated digital glitch bands and spectral chromatic splits
        rr=random.Random(seed*1234+int(t*(7+high*5)))
        for k in range(24):
            y=rr.randrange(H);h=rr.randrange(2,18+int(kick*80));x=rr.randrange(-W//3,W);w=rr.randrange(30,W)
            col=blend(base,a if k%2 else b,.15+.65*float(spec[k*2]))
            d.rectangle((x,y,x+w,y+h),fill=col)
        for k in range(4):
            y=int((t*120+k*223)%H);d.line((0,y,W,y+int(60*kick)),fill=a if k%2 else b,width=2+int(high*3))
        off=int(10+kick*40)
        d.rectangle((65+off,100,475+off,855),outline=b,width=3)
        d.rectangle((65-off,100,475-off,855),outline=a,width=3)
    elif style==7: # rotational kaleidoscope; mirrored angular geometry
        n=6+2*(seed%4);rot=t*.21*sign+phase
        for k in range(4):
            rr=(150+k*160)*pulse
            for j in range(n):
                ang=rot+j*math.tau/n+k*.3
                p=[(cx+math.cos(ang+o)*rad,cy+math.sin(ang+o)*rad) for o,rad in [(0,rr*.28),(.24,rr),(.49,rr*.56),(.75,rr)]]
                col=blend(base,a if (j+k)%2 else b,.25+.55*float(spec[(j*3+k*6)%48]))
                d.polygon(p,fill=col,outline=base,width=2)
        d.ellipse((cx-65*pulse,cy-65*pulse,cx+65*pulse,cy+65*pulse),fill=base,outline=b,width=2)
    elif style==8: # chrome orbital sculpture, shaded field and projected orbits
        rad=np.sqrt((GX*.9)**2+(GY*.9)**2)
        q=gain(1-rad/(.72+.08*bass));gloss=gain(.5+.5*np.sin(GX*11+GY*6+t*1.1+phase))
        field=gain(q*(.38+.62*gloss))
        pix=np.stack([np.uint8(base[k]+(a[k]-base[k])*field) for k in range(3)],axis=-1)
        im=Image.fromarray(pix).resize((W,H),Image.Resampling.BICUBIC);d=ImageDraw.Draw(im)
        for k in range(7):
            rr=120+k*39+kick*35;angle=t*.36+k*.48+phase
            pts=[]
            for j in range(81):
                u=j*math.tau/80;x=math.cos(u)*rr;y=math.sin(u)*rr*.35
                pts.append((cx+x*math.cos(angle)-y*math.sin(angle),cy+x*math.sin(angle)+y*math.cos(angle)))
            d.line(pts,fill=blend(base,b,.45+k*.065),width=2)
    else: # brutal grid, moving cutouts and negative space
        step=100+seed%5*18
        for y in range(-step,H+step,step):
            for x in range(-step,W+step,step):
                idx=(x//step+y//step*3)%48
                v=float(spec[idx]);ox=int(math.sin(t*.9+idx)*16+kick*20)
                if (idx+seed)%3==0:d.rectangle((x+ox,y,x+step*.78+ox,y+step*.78),fill=blend(base,a,.28+.7*v))
                elif (idx+seed)%3==1:d.line((x,y,x+step,y+step),fill=blend(base,b,.5),width=2)
        d.polygon([(0,270+kick*70),(W,330+kick*70),(W,560),(0,510)],fill=base)
        d.line((0,270+kick*70,W,330+kick*70),fill=b,width=5)
    return im
def draw_spectrum_test():
    silent=(0.,0.,0.,0.,np.zeros(48),np.zeros(128))
    loud=(1.,1.,.8,.9,np.linspace(.2,1,48),np.sin(np.linspace(0,20,128))*.8)
    hashes=set()
    for i in range(len(STYLES)):
        a=frame(i,i,.4,silent);b=frame(i,i,.4,loud)
        assert a.size==(W,H) and a.tobytes()!=b.tobytes(),STYLES[i]+" ignores audio"
        hashes.add(hashlib.sha256(b.tobytes()).hexdigest())
    assert len(hashes)==len(STYLES)
    assert Path(FONT).is_file(),"Montserrat unavailable"
    print("MOTION VERIFIED: 10 distinct audio-reactive engines, Montserrat present",flush=True)
def color(c):return "&H%02X%02X%02X&"%(c[2],c[1],c[0])
def font_size(text,maxsize,width=790):
    size=maxsize
    for _ in range(12):
        font=ImageFont.truetype(FONT,size)
        actual=font.getlength(text)
        if actual<=width:return size
        size=max(12,int(size*width/max(actual,1)*.96))
    return size
def render_background(master,start,duration,style,seed,audio,ass,output,resolution,background=None):
    Wout=resolution;Hout=round(Wout*16/9/2)*2
    # Use one encoder/filter thread; stream frames rather than materializing a movie.
    if background:
        args=["ffmpeg","-hide_banner","-loglevel","error","-y","-filter_threads","1","-stream_loop","-1","-i",str(background)]
        vf=f"scale={Wout}:{Hout}:force_original_aspect_ratio=increase,crop={Wout}:{Hout},fps=30,eq=brightness=-0.16"
    else:
        args=["ffmpeg","-hide_banner","-loglevel","error","-y","-filter_threads","1","-f","rawvideo","-pix_fmt","rgb24","-s",f"{W}x{H}","-r",str(FPS),"-i","pipe:0"]
        vf=f"scale={Wout}:{Hout}:flags=bicubic,fps=30"
    args+=["-ss",str(start),"-i",str(master),"-map","0:v:0","-map","1:a:0","-t",str(duration),"-vf",vf+",ass="+ass.name+",format=yuv420p","-c:v","libx264","-threads","1","-preset","veryfast","-crf","23","-x264-params","ref=1:rc-lookahead=4","-c:a","aac","-b:a","192k","-movflags","+faststart",str(output)]
    with open(ass.parent/"ffmpeg.log","w+b") as err:
        p=subprocess.Popen(args,cwd=ass.parent,stdin=subprocess.DEVNULL if background else subprocess.PIPE,stderr=err)
        try:
            if not background:
                for k in range(math.ceil(duration*FPS)+2):
                    t=k/FPS
                    p.stdin.write(frame(style,seed,t,audio.at(start+t)).tobytes())
                p.stdin.close()
            p.wait(timeout=1800)
        except BrokenPipeError:
            p.wait(timeout=30)
        except BaseException:
            p.kill();p.wait();raise
        finally:
            if p.stdin and not p.stdin.closed:p.stdin.close()
        if p.returncode:
            err.seek(0);raise RuntimeError(err.read().decode(errors="replace")[-1800:])
