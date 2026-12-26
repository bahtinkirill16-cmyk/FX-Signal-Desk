"""Private, one-shot presentation. No trading APIs. Never logs credentials or prices."""
import http.client,json,os,re,sys,uuid
from pathlib import Path
from datetime import datetime,timezone
token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
chat=os.getenv("TELEGRAM_CHAT_ID","").strip()
if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+",token) or not re.fullmatch(r"[1-9][0-9]*",chat):
    sys.exit("[btc-review] blocked: not exactly one positive chat ID or missing token")
target=int(chat)
def api(method,body,content_type):
    conn=http.client.HTTPSConnection("api.telegram.org",timeout=20)
    try:
        conn.request("POST","/bot"+token+"/"+method,body=body,headers={"Content-Type":content_type})
        res=conn.getresponse()
        if res.status!=200:
            print(f"[btc-review] {method} HTTP {res.status}")
            return None
        obj=json.loads(res.read(65536))
        return obj.get("result") if obj.get("ok") is True else None
    except (OSError,ValueError,TypeError,http.client.HTTPException):
        print(f"[btc-review] {method}: network/response failure")
        return None
    finally:
        conn.close()
user=api("getChat",json.dumps({"chat_id":target}).encode(),"application/json")
if not isinstance(user,dict) or user.get("type")!="private" or user.get("id")!=target:
    sys.exit("[btc-review] configured destination not verified private")
d=json.loads(Path("BTCUSDT_live_summary.json").read_text())
if d.get("source","").startswith("Binance spot BTCUSDT") is False:
    sys.exit("[btc-review] wrong source")
stamp=datetime.fromisoformat(d["m15_closed_utc"])
if (datetime.now(timezone.utc)-stamp).total_seconds()>900:
    sys.exit("[btc-review] stale M15 review; no message sent")
from zoneinfo import ZoneInfo
msk=stamp.astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m %H:%M МСК")
p=d["plan"]
short=p.get("short_term",{})
confirmed=(short.get("status")=="HYPOTHESIS" and p.get("vc",{}).get("status")=="PASS"
           and datetime.now(timezone.utc)<datetime.fromisoformat(short["expires_utc"]))
def num(v): return f"{v:,.2f}".replace(","," ")
direction=short.get("side") if confirmed else "WAIT"
lines=[f"#BTCUSDT {direction} | M15",msk+" • Binance Spot",f"Закрытие: {num(d['actual_m15_close'])} USDT",
       f"Narrative: H4 {p.get('narrative',{}).get('H4','NO DATA')} / H1 {p.get('narrative',{}).get('H1','NO DATA')}"]
if confirmed:
    lines += [f"🔶 Entry {num(short['entry'])}",f"🛑 SL {num(short['sl'])}",*[f"🎯 TP{i} {num(short[f'tp{i}'])}" for i in range(1,5)],
              f"VC {p['vc']['m15_relative_volume']}×"]
else:
    lines += ["Trigger/VC: вход не подтверждён.","Entry, SL и TP1–TP4: нет сделки."]
    if p.get("poi"):lines.append(f"POI: {num(p['poi']['low'])}–{num(p['poi']['high'])}")
if Path("BTC_history_review.json").exists():
    h=json.loads(Path("BTC_history_review.json").read_text())
    # Only use a historical analogue if sample matches this exact M15 close.
    if datetime.fromisoformat(h["current"]["time"])==stamp:
        g=h["matched_structure"];b=h["same_poi_side"];group=g if g["n"]>=30 else b
        n=group["n"];hits=group["2h"]["barriers"]
        lines += [f"История {h['bars']} M15: сопоставимых состояний {n}.",
                  f"2ч (±ATR): вверх {hits['up_first']}, вниз {hits['down_first']}, неопределённых/без касания {hits['ambiguous']+hits['neither']}."]
        if g["n"]<30:lines.append(f"Строго совпавших H1/H4: {g['n']}. Выборка мала; это не вероятность сделки.")
    else:lines.append("Исторический срез относится к предыдущей M15; не смешиваем с текущим.")
else:lines.append("Исторические исходы недоступны; вероятности не выдумываем.")
lines.append("Профиль объёма приближённый. Аналитическая гипотеза, не исполненная сделка.")
caption="\n".join(lines)
if len(caption)>1024:sys.exit("[btc-review] message too long; no send")
photo=Path("BTCUSDT_live_chart.png").read_bytes()
boundary="----BTC-"+uuid.uuid4().hex
parts=[]
def add(name,value,filename=None,mime=None):
    head=f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\""
    if filename:head+=f"; filename=\"{filename}\"\r\nContent-Type: {mime}"
    parts.extend([head.encode()+b"\r\n\r\n",value if isinstance(value,bytes) else str(value).encode(),b"\r\n"])
add("chat_id",target);add("caption",caption);add("photo",photo,"BTCUSDT_M15.png","image/png")
parts.append(f"--{boundary}--\r\n".encode())
res=api("sendPhoto",b"".join(parts),"multipart/form-data; boundary="+boundary)
if not isinstance(res,dict) or res.get("chat",{}).get("id")!=target or not res.get("message_id"):
    sys.exit("[btc-review] photo send not confirmed; no retry")
print(f"[btc-review] Telegram accepted exactly one private chart; state={'HYPOTHESIS' if confirmed else 'WAIT'}")
