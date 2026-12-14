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
# Cinematic lighting and continuous fields, rather than flat UI graphics.
from PIL import ImageFilter
from functools import lru_cache
STYLES=("SUBWOOFER","SPECTRUM","LIQUID","VORTEX","SMOKE","WAVEFORM","SIGNAL","PRISM","CHROME","AFTERGLOW")
COLORS=[("#08060e","#b36dff","#f6d4ff"),("#050d13","#15f0ca","#4c85ff"),("#0e0513","#ff408f","#f6b640"),("#0a0616","#a17aff","#38bdf8"),("#09090b","#e4e2db","#9c9d9f"),("#040c12","#32e8ff","#6b63ff"),("#0d0509","#ff285b","#54b3ff"),("#0a0612","#df63ff","#32eaf0"),("#080b11","#b7daef","#ffe9c9"),("#0b0807","#ff8b38","#ffe1ad")]
def palette(style,seed):
    base,a,b=map(rgb,COLORS[style])
    if seed>=10 and style not in (4,8):
        import colorsys
        rng=random.Random(seed+718);h,s,v=colorsys.rgb_to_hsv(*(x/255 for x in a))
        a=tuple(int(255*x) for x in colorsys.hsv_to_rgb((h+rng.uniform(-.12,.12))%1,s,v))
    return base,a,b
GX,GY=np.meshgrid(np.linspace(-1,1,216,dtype=np.float32),np.linspace(-16/9,16/9,384,dtype=np.float32))
RAD=np.sqrt(GX*GX+GY*GY);ANG=np.arctan2(GY,GX)
VIGN=np.clip(1-RAD*.24,.3,1)
@lru_cache(maxsize=12)
def particles(seed):
    rng=np.random.default_rng(seed+193)
    return rng.uniform(-1,1,(100,4)).astype(np.float32)
@lru_cache(maxsize=12)
def texture(seed):
    rng=np.random.default_rng(seed+921)
    n=rng.random((96,54),dtype=np.float32)
    return np.asarray(Image.fromarray(np.uint8(n*255)).resize((216,384),Image.Resampling.BICUBIC),dtype=np.float32)/255
def field_image(base,a,b,light,glow,seed):
    # Filmic tone mapping of two light sources, slight grain, corner falloff.
    light=np.clip(light,0,2.4);glow=np.clip(glow,0,2.4)
    rgbv=np.array(base,dtype=np.float32)[None,None,:]/255 + light[:,:,None]*np.array(a,dtype=np.float32)[None,None,:]/255 + glow[:,:,None]*np.array(b,dtype=np.float32)[None,None,:]/255
    rgbv=(1-np.exp(-rgbv*1.2))*VIGN[:,:,None]
    rgbv+=((texture(seed)-.5)*.026)[:,:,None]
    return Image.fromarray(np.uint8(gain(rgbv)*255)).resize((W,H),Image.Resampling.BICUBIC)
def frame(style,seed,t,feat):
    kick,bass,mid,high,spec,wave=feat
    base,a,b=palette(style,seed);phase=(seed*.6180339887)%6.28
    x=GX;y=GY
    r=RAD/(1+.09*kick)
    angle=ANG+t*.16+phase
    n=texture(seed)-.5
    if style==0: # a shaded speaker cone, with metallic rings and bass displacement
        rr=r*(1+.035*np.sin(angle*5+t))
        radius=.70+.035*bass
        mask=gain((radius-rr)*60)
        # spherical center cap and concentric ridges, directional specular highlights
        cap=np.sqrt(gain(1-(rr/.33)**2))
        cone=gain(1-np.abs(rr-.48)/.23)
        bevel=np.exp(-((rr-radius+.027)/.022)**2)
        ridges=(.5+.5*np.cos(rr*115))**12
        light=mask*(.12+.42*cone*(.5+.5*np.cos(angle-.8))+.26*cap)+bevel*(.85+.7*kick)
        light+=mask*ridges*.13+np.exp(-((rr-.34)/.014)**2)*.32
        glow=np.exp(-((rr-radius)/.085)**2)*(.14+.38*kick)+cap**6*.48
        light+=np.exp(-((y+.95+x*.62)/.25)**2)*(.055+.09*high)
    elif style==1: # electric nebula, live spectrum is drawn over it
        clouds=np.sin(x*5.2+np.sin(y*3.2+t*.33)*2.6)+np.cos(y*5+x*3-t*.43)+np.sin((x*x+y*y)*5-t*.73)
        light=gain((clouds-1.1)*.44)*(.42+.3*bass)
        glow=np.exp(-((r-.76-.05*kick)/.09)**2)*(.25+.4*kick)+np.exp(-((y-.9)/.22)**2)*.12
    elif style==2: # flowing reflective liquid with curved highlights
        u=x*5.1+2.7*np.sin(y*3.1+t*.66+phase)
        v=y*4.2+2.2*np.cos(x*4.4-t*.42)
        z=np.sin(u)+np.cos(v)+np.sin(u*.57+v*.71+t*.57)
        folds=.5+.5*np.sin(z*4.4+t*.30)
        light=(folds**7)*(.50+.55*kick)+gain(z*.26)*.19
        glow=(.5+.5*np.cos(z*3.2-1))**8*(.22+.28*bass)
        light*=.5+.5*gain(r)
    elif style==3: # perspective spiral through a luminous tunnel
        z=1/(r+.12)
        spiral=angle*3+z*4.5-t*4.0-bass*.7
        light=(.5+.5*np.cos(spiral))**18*(.40+.70*kick)*gain(r*1.5)
        glow=(.5+.5*np.sin(z*9-t*3.8))**14*gain(r*2)*.22
        light*=gain(1.45-r*.34)
    elif style==4: # monochrome smoke under a narrow moving spotlight
        q=np.sin(x*3.8+np.sin(y*4.7+t*.23)*1.8)+np.sin(y*6.3+np.cos(x*4.3-t*.27)*2.2)+np.sin(x*9+y*7+t*.14)*.37
        smoke=gain((q+.25)*.40)
        beam=np.exp(-((x+.32*y+math.sin(t*.25+phase)*.26)/.46)**2)
        light=smoke*beam*(.62+.30*kick)+smoke*.12
        glow=np.exp(-((r-.7)/.25)**2)*smoke*.18
    elif style==5: # fiber-optic waves and floating depth
        f=np.sin(x*7.7+t*1.3+np.sin(y*1.9)*2)
        center=.64*f
        light=np.exp(-((y-center)/.038)**2)*(.42+.62*kick)
        light+=np.exp(-((y-center)/.20)**2)*.12
        glow=np.exp(-((y+.8-.27*np.cos(x*6.5+t))/ .06)**2)*(.22+.30*mid)
    elif style==6: # CRT interference; thin spectral streaks, not opaque blocks
        v=np.sin(y*57+x*3+np.sin(x*7+t*3)*4+phase)
        q=np.sin(y*8+t*.8+np.cos(x*6-t)*2.7)
        light=gain(q*.8)**3*(.23+.54*kick)+gain(v)**16*(.12+.15*high)
        glow=np.exp(-((x-.25*np.sin(y*5+t*1.8))/.10)**2)*(.12+.24*kick)
    elif style==7: # faceted diffraction / mirrored crystal
        sectors=5+seed%4
        mirror=np.abs(np.sin(angle*sectors*.5))
        z=mirror*5.8+r*6.3-t*.64
        light=(.5+.5*np.cos(z*2.3))**9*(.3+.52*kick)*gain(r+.18)
        glow=(.5+.5*np.sin(mirror*9-r*5+t*.5))**12*.36
        light+=np.exp(-((r-.62)/.036)**2)*.32
    elif style==8: # shaded metal sphere with reflected studio strip lights
        rr=(x*x+(y*.98)**2)/(.73+.04*kick)**2
        mask=gain((1-rr)*65)
        nz=np.sqrt(gain(1-rr));nx=x/(.73+.04*kick);ny=y/(.73+.04*kick)
        refl=nx*.86+ny*.32+nz*.28
        stripes=(.5+.5*np.cos(refl*12+t*.9+np.sin(ny*5+phase)))**11
        specular=gain(nx*(-.4)+ny*(-.55)+nz*.73)**16
        light=mask*(.11+.76*stripes+.72*specular+.26*nz)
        glow=mask*(.15+.3*(.5+.5*np.cos(refl*5-t*.6)))+np.exp(-((r-.74)/.085)**2)*(.18+.20*bass)
    else: # ember cloud / warped ribbons, warm film lighting
        curl=np.sin(x*5+y*2+t*.68)+np.sin(y*5-x*2.5+np.cos(x*5+t*.3))
        band=np.sin(y*9+curl*3.4-t*1.3)
        light=gain((curl-.2)*.6)*(.21+.3*bass)+gain(band)**19*(.24+.55*kick)*gain(curl+.4)
        glow=np.exp(-((r-.85)/.33)**2)*gain(curl+.6)*(.13+.25*kick)
    im=field_image(base,a,b,light,glow,seed)
    # Sparse depth particles and actual frequency/audio traces, with optical bloom.
    overlay=Image.new("RGB",(W,H));d=ImageDraw.Draw(overlay)
    for px,py,z,sz in particles(seed):
        xx=(px+.15*math.sin(t*.22+z*6))*W*.61+W/2
        yy=((py+1+t*(.022+.024*abs(z)))%2-1)*H*.55+H/2
        v=.18+.65*float(spec[int(abs(z)*47)]) 
        radius=max(1,int((sz+1)*1.1+kick*.8))
        c=blend((0,0,0),b if z>0 else a,v)
        d.ellipse((xx-radius,yy-radius,xx+radius,yy+radius),fill=c)
    # Leave a clean central text region. The waveform/spectrum has no decorative labels or frame.
    if style in (0,3,7,8):
        cx,cy=W/2,H/2;rad=W*(.365+.019*kick)
        for i,value in enumerate(spec):
            th=i*math.tau/48+t*.065
            h=4+float(value)*(22+25*kick)
            c=blend(a,b,i/47)
            d.line((cx+math.cos(th)*rad,cy+math.sin(th)*rad,cx+math.cos(th)*(rad+h),cy+math.sin(th)*(rad+h)),fill=c,width=2)
    elif style in (1,6,9):
        for i,value in enumerate(spec):
            xx=25+i*(W-50)/48;h=2+float(value)*(110+40*kick)
            d.line((xx,H*.82,xx,H*.82-h),fill=blend(a,b,i/47),width=4)
    else:
        pts=[(22+i*(W-44)/(len(wave)-1),H*.76+float(v)*90*(1+kick*.55)) for i,v in enumerate(wave)]
        d.line(pts,fill=a,width=2)
    from PIL import ImageChops
    im=ImageChops.add(im,overlay.filter(ImageFilter.GaussianBlur(9)),scale=1.0)
    im=ImageChops.add(im,overlay,scale=1.0)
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
