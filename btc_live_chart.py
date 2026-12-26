import os,sys,json,math
from pathlib import Path
import pandas as pd
from PIL import Image,ImageDraw,ImageFont

from fxbot import session_desk as d
now=pd.Timestamp.now(tz="UTC")
df=d.clean_bars(d.fetch_btc())
m15=d.resample_closed(df,15,now)
if m15.empty or now-(m15.index[-1]+pd.Timedelta(minutes=15))>pd.Timedelta(minutes=30):
    raise SystemExit("STALE_OR_NO_DATA")
last=m15.index[-1]+pd.Timedelta(minutes=15)
reports=[]
for name,kind,s,e in d.windows(now):
    if kind=="active":
        r,b=d.session_report("BTCUSDT",df,name,kind,s,e,now)
        reports.append(r)
eligible=[r for r in reports if r["plan"]["status"]=="HYPOTHESIS"]
r=eligible[0] if eligible else max(reports,key=lambda z:z["coverage"]*(pd.Timestamp(z["end_utc"])-pd.Timestamp(z["start_utc"])).total_seconds() if z["session"]=="New York" else z["coverage"]*3600)
plan=r["plan"]; sub=plan.get("short_term",{}); profile=r.get("profile")
bars=m15.tail(28)
levels=[]
if sub.get("status")=="HYPOTHESIS":
    levels=[("ENTRY",sub["entry"],"#155e9b"),("SL",sub["sl"],"#b92f4c")]+[(f"TP{i}",sub[f"tp{i}"],"#218047") for i in range(1,5)]
else:
    if plan.get("poi"):
        levels.extend([("POI HIGH",plan["poi"]["high"],"#95611c"),("POI LOW",plan["poi"]["low"],"#95611c")])
    if profile:
        for name,color in [("poc","#6956a9"),("vah","#248466"),("val","#248466")]:
            levels.append((name.upper(),profile[name],color))
minp=min(float(bars.low.min()),*[v for _,v,_ in levels]) if levels else float(bars.low.min())
maxp=max(float(bars.high.max()),*[v for _,v,_ in levels]) if levels else float(bars.high.max())
pad=max((maxp-minp)*.10,25);minp-=pad;maxp+=pad
im=Image.new("RGB",(1080,860),"#f9fafb");dr=ImageDraw.Draw(im)
normal="/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf";bold="/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
def text(x,y,t,n=24,c="#172b3b",b=False):
    dr.text((x,y),str(t),font=ImageFont.truetype(bold if b else normal,n),fill=c,anchor="lt")
def Y(p):return int(720-(p-minp)/(maxp-minp)*555)
title="BTCUSDT  /  M15"
text(45,28,title,42,b=True)
text(45,82,f'BINANCE SPOT • {last.tz_convert("Europe/Moscow"):%d.%m %H:%M} МСК • {r["session"]}',23,"#62748a",True)
dr.rounded_rectangle((45,122,1035,770),radius=18,fill="white",outline="#dbe3eb",width=2)
left=80;right=750
scale=(maxp-minp)/5
for p in [minp+(maxp-minp)*i/6 for i in range(1,6)]:
    yy=Y(p)
    dr.line((left,yy,right,yy),fill="#e8edf0",width=1)
    text(55,yy-9,f"{p:,.0f}".replace(","," "),14,"#78838e")
chart_right=570 if sub.get("status")=="HYPOTHESIS" else right-20
xs=[int(130+(chart_right-140)*i/max(1,len(bars)-1)) for i in range(len(bars))]
if sub.get("status")!="HYPOTHESIS" and profile:
    dr.rectangle((right-90,Y(profile["vah"]),right,Y(profile["val"])),fill="#e6f4ec")
for x,bar in zip(xs,bars.itertuples()):
    o,c=bar.open,bar.close; hi,lo=bar.high,bar.low; color="#edf7f0" if c>=o else "#25333e"
    dr.line((x,Y(hi),x,Y(lo)),fill="#263846",width=2)
    dr.rectangle((x-6,min(Y(o),Y(c)),x+6,max(Y(o),Y(c))+1),fill=color,outline="#263846",width=2)
if sub.get("status")=="HYPOTHESIS":
    bl=chart_right+10
    dr.rectangle((bl,min(Y(sub["tp4"]),Y(sub["entry"])),right,max(Y(sub["tp4"]),Y(sub["entry"]))),fill="#dff1e3")
    dr.rectangle((bl,min(Y(sub["sl"]),Y(sub["entry"])),right,max(Y(sub["sl"]),Y(sub["entry"]))),fill="#f9dfe4")
for i,(label,v,col) in enumerate(levels):
    yy=Y(v)
    dr.line((left,yy,right,yy),fill=col,width=2)
    text(780,185+i*68,label,19,col,True)
    text(780,210+i*68,f"{v:,.2f}".replace(","," "),22,"#172b3b")
    dr.line((right,yy,right+10,yy),fill=col,width=2)
text(780,535,"M15 CLOSE",19,"#48566a",True)
text(780,560,f"{float(m15.close.iloc[-1]):,.2f}".replace(","," "),23,"#172b3b",True)
text(100,735,f"{bars.index[0].tz_convert('Europe/Moscow'):%H:%M}",18,"#74808b")
text(right-115,735,f"{last.tz_convert('Europe/Moscow'):%H:%M} МСК",18,"#74808b")
if sub.get("status")=="HYPOTHESIS":
    foot="ПОДТВЕРЖДЁННАЯ ГИПОТЕЗА • не исполненная сделка"
else:
    foot="WAIT • вход, SL и цели не подтверждены"
text(45,800,foot,27,"#a44617" if "WAIT" in foot else "#218047",True)
im.save("BTCUSDT_live_chart.png")
summary={k:v for k,v in r.items() if k!="profile"}
summary["profile"]={k:round(profile[k],2) for k in ("poc","vah","val")} if profile else None
summary["actual_m15_close"]=float(m15.close.iloc[-1])
summary["m15_closed_utc"]=last.isoformat()
Path("BTCUSDT_live_summary.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2,allow_nan=False))
print("[btc-review] current chart ready")
