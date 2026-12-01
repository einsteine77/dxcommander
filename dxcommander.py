#!/usr/bin/env python3
"""DX Commander - a Discord bot that relays DX cluster spots into Discord channels.

Connects to a DXSpider/AR-Cluster telnet node, parses spots, enriches them with
DXCC/CTY data, distance and bearing, then posts rich embeds to Discord.
Includes per-user alerts, slash commands, a SQLite spot log, and a resilient
cluster connection (idle watchdog, TCP keepalive, failover and fail-back).
"""
import asyncio, contextlib, math, os, re, socket, sqlite3, sys, time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote
import discord
from discord import app_commands
from discord.ext import commands

VERSION="2.1.0"

def need(k):
    v=os.environ.get(k,"").strip()
    if not v:sys.exit(f"[config] {k} is required - see .env.example")
    return v

TOKEN=need("DISCORD_TOKEN")
GUILD_ID=int(need("DISCORD_GUILD_ID"))
SPOTS_CHANNEL_ID=int(need("DISCORD_SPOTS_CHANNEL_ID"))
ALERTS_CHANNEL_ID=int(os.environ.get("DISCORD_ALERTS_CHANNEL_ID") or SPOTS_CHANNEL_ID)
DIGITAL_CHANNEL_ID=int(os.environ.get("DISCORD_DIGITAL_CHANNEL_ID") or SPOTS_CHANNEL_ID)
MYCALL=need("DX_CALLSIGN").upper()
HOME_GRID=os.environ.get("HOME_GRID","").strip().upper()
DB_PATH=os.environ.get("DX_DB","/opt/dxcommander/data/dxcommander.db")
CTY_PATH=os.environ.get("DX_CTY","/opt/dxcommander/data/cty.dat")
DUP_SECONDS=int(os.environ.get("DX_DUP_SECONDS","120"))
MIN_POST_INTERVAL=float(os.environ.get("DX_MIN_POST_INTERVAL","1.0"))
IDLE_SECONDS=int(os.environ.get("DX_IDLE_SECONDS","300"))
FAILBACK_SECONDS=int(os.environ.get("DX_FAILBACK_SECONDS","1800"))
CLUSTERS=[]
for k in ("DX_CLUSTER_1","DX_CLUSTER_2","DX_CLUSTER_3"):
    v=os.environ.get(k,"").strip()
    if v:
        h,p=v.rsplit(":",1); CLUSTERS.append((h,int(p)))
if not CLUSTERS: CLUSTERS=[("dxc.hamserve.uk",7300),("hamqth.com",7300)]

DX_RE=re.compile(r"DX de\s+([A-Z0-9/.-]+)[-:#\s]*\s+(\d+(?:\.\d+)?)\s+([A-Z0-9/.-]+)\s+(.*?)\s+(\d{4})Z",re.I)
GRID_RE=re.compile(r"(?<![A-Z0-9])([A-R]{2}\d{2}(?:[A-X]{2})?)(?![A-Z0-9])",re.I)
CTRL_RE=re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
BANDS=[(1800,2000,"160m"),(3500,4000,"80m"),(5330,5410,"60m"),(7000,7300,"40m"),(10100,10150,"30m"),(14000,14350,"20m"),(18068,18168,"17m"),(21000,21450,"15m"),(24890,24990,"12m"),(28000,29700,"10m"),(50000,54000,"6m"),(70000,71000,"4m"),(144000,148000,"2m"),(222000,225000,"1.25m"),(420000,450000,"70cm")]
CONT={"AF":"Africa","AN":"Antarctica","AS":"Asia","EU":"Europe","NA":"North America","OC":"Oceania","SA":"South America"}
ISO={"United States":"US","Canada":"CA","Alaska":"US","Hawaii":"US","England":"GB","Scotland":"GB","Wales":"GB","Northern Ireland":"GB","Ireland":"IE","France":"FR","Fed. Rep. of Germany":"DE","Spain":"ES","Portugal":"PT","Italy":"IT","Switzerland":"CH","Austria":"AT","Belgium":"BE","Netherlands":"NL","Denmark":"DK","Norway":"NO","Sweden":"SE","Finland":"FI","Poland":"PL","Greece":"GR","Turkey":"TR","Ukraine":"UA","European Russia":"RU","Asiatic Russia":"RU","Japan":"JP","Republic of Korea":"KR","China":"CN","Taiwan":"TW","India":"IN","Australia":"AU","New Zealand":"NZ","Brazil":"BR","Argentina":"AR","Chile":"CL","Mexico":"MX","Cuba":"CU","South Africa":"ZA","Israel":"IL"}

# ---------------------------------------------------------------- CTY / DXCC
@dataclass
class Entity:
    name:str; cq:int; itu:int; cont:str; lat:float; lon:float; prefix:str

class CTY:
    def __init__(self,path):
        self.exact={}; self.prefix=[]; self.entities=0
        if not os.path.exists(path):
            sys.exit(f"[config] CTY file not found at {path} - download cty.dat from https://www.country-files.com/ (see README)")
        self.load(path)
    def clean(self,t): return re.sub(r"[\(\[\{<].*$","",t).strip().lstrip("=")
    def add(self,e,tokens):
        for raw in tokens:
            exact=raw.startswith("="); t=self.clean(raw).upper()
            if not t: continue
            if exact:self.exact[t]=e
            else:self.prefix.append((t,e))
        self.prefix.append((e.prefix.upper(),e)); self.entities+=1
    def load(self,path):
        cur=None; toks=[]
        for raw in open(path,encoding="utf-8",errors="ignore"):
            if not raw.strip(): continue
            if not raw.startswith(" "):
                if cur:self.add(cur,toks)
                a=raw.strip().split(":"); toks=[]; cur=None
                if len(a)>=8:
                    try: cur=Entity(a[0].strip(),int(a[1]),int(a[2]),a[3].strip(),float(a[4]),-float(a[5]),a[7].strip().lstrip("*"))
                    except ValueError: pass
            else:toks += [x.strip() for x in re.split(r"[,;]",raw.strip()) if x.strip()]
        if cur:self.add(cur,toks)
        self.prefix.sort(key=lambda x:len(x[0]),reverse=True)
    def lookup(self,call):
        raw=call.upper(); parts=[x for x in raw.split("/") if x]
        if not parts:return None
        base=max([x for x in parts if x not in {"P","M","MM","AM","QRP"}] or parts,key=len)
        for c in (raw,base):
            if c in self.exact:return self.exact[c]
        for c in parts+[base]:
            for p,e in self.prefix:
                if c.startswith(p):return e
        return None
cty=CTY(CTY_PATH)

# ---------------------------------------------------------------- helpers
def flag(name):
    x=ISO.get(name)
    return "".join(chr(ord(c)+127397) for c in x) if x else "🌐"
def band(f):
    return next((b for lo,hi,b in BANDS if lo<=f<=hi),"Unknown")

DIGITAL_MODES={"FT8","FT4","RTTY","PSK","JT65","JT9","JS8","WSPR","MFSK","OLIVIA","VARA"}
def is_digital_mode(mode_name):
    return (mode_name or "").upper() in DIGITAL_MODES
def mode(f,c):
    c=(c or "").upper()
    for m,h in (("FT8",("FT8",)),("FT4",("FT4",)),("RTTY",("RTTY",)),("PSK",("PSK",)),("JT65",("JT65",)),("JT9",("JT9",)),("JS8",("JS8",)),("WSPR",("WSPR",))):
        if any(x in c for x in h):return m
    if re.search(r"(^|\W)CW($|\W)",c) or "WPM" in c:return "CW"
    if any(x in c for x in ("SSB","USB","LSB","PHONE","VOICE")):return "SSB"
    for m,fs in (("FT8",[1840,3573,5357,7074,10136,14074,18100,21074,24915,28074,50313]),("FT4",[3575,7047.5,10140,14080,18104,21140,24919,28180,50318]),("WSPR",[1836.6,3568.6,7038.6,10138.7,14095.6,18104.6,21094.6,24924.6,28124.6,50293])):
        if any(abs(f-x)<=0.8 for x in fs):return m
    return "Unknown"
def gridll(g):
    try:
        g=g.upper(); lon=(ord(g[0])-65)*20-180+int(g[2])*2; lat=(ord(g[1])-65)*10-90+int(g[3])
        if len(g)>=6:
            lon+=(ord(g[4])-65)*(2/24)+(2/24)/2; lat+=(ord(g[5])-65)*(1/24)+(1/24)/2
        else:lon+=1;lat+=.5
        return lat,lon
    except (IndexError,ValueError):return None
def qrb(a,b,c,d):
    p1,p2=map(math.radians,(a,c)); dl=math.radians(d-b)
    x=math.sin(math.radians(c-a)/2)**2+math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2; x=min(1,max(0,x))
    km=6371.0088*2*math.atan2(math.sqrt(x),math.sqrt(1-x))
    y=math.sin(dl)*math.cos(p2); z=math.cos(p1)*math.sin(p2)-math.sin(p1)*math.cos(p2)*math.cos(dl)
    return km,(math.degrees(math.atan2(y,z))+360)%360
HOME=gridll(HOME_GRID) if HOME_GRID else None

def enrich(s):
    e=cty.lookup(s["dxcall"]); m=GRID_RE.search(s["comment"] or ""); g=m.group(1).upper() if m else None
    ll=gridll(g) if g else None; src="grid" if ll else None
    if not ll and e:ll=(e.lat,e.lon);src="DXCC centroid"
    s.update(entity=e.name if e else None,prefix=e.prefix if e else None,continent=e.cont if e else None,cq=e.cq if e else None,itu=e.itu if e else None,grid=g,km=None,bearing=None,longpath=None,geo_source=src)
    if HOME and ll:
        s["km"],s["bearing"]=qrb(HOME[0],HOME[1],ll[0],ll[1]);s["longpath"]=(s["bearing"]+180)%360
    return s
def parse(line):
    m=DX_RE.search(line)
    if not m:return None
    sp,f,dx,c,u=m.groups(); f=float(f)
    return enrich(dict(ts=int(time.time()),spotter=sp.upper().rstrip("-#:"),freq_khz=f,dxcall=dx.upper(),comment=c.strip(),utc_text=u,band=band(f),mode=mode(f,c),raw=line.strip()))

# ---------------------------------------------------------------- database
os.makedirs(os.path.dirname(DB_PATH) or ".",exist_ok=True)
db=sqlite3.connect(DB_PATH,check_same_thread=False);db.row_factory=sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS spots(id INTEGER PRIMARY KEY AUTOINCREMENT,ts INTEGER,spotter TEXT,freq_khz REAL,dxcall TEXT,comment TEXT,utc_text TEXT,band TEXT,mode TEXT,raw TEXT);
CREATE INDEX IF NOT EXISTS spots_dxcall ON spots(dxcall);
CREATE TABLE IF NOT EXISTS spot_meta(spot_id INTEGER PRIMARY KEY,entity TEXT,prefix TEXT,continent TEXT,cq_zone INTEGER,itu_zone INTEGER,grid TEXT,distance_km REAL,bearing_deg REAL,long_path_deg REAL,source TEXT);
CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER,user_id INTEGER,kind TEXT,value TEXT,created_ts INTEGER);
""")
db.commit()

intents=discord.Intents.default()
bot=commands.Bot(command_prefix="!",intents=intents); guild=discord.Object(id=GUILD_ID)
recent={}; state={"connected":False,"host":None,"last_spot":None,"reconnects":0}; lastpost=0.; task=None

def duplicate(s):
    now=time.time(); key=(s["dxcall"],s["band"],s["mode"],round(s["freq_khz"]/2)*2)
    for k,t in list(recent.items()):
        if now-t>DUP_SECONDS:recent.pop(k,None)
    if key in recent:return True
    recent[key]=now;return False
def save(s):
    cur=db.execute("INSERT INTO spots(ts,spotter,freq_khz,dxcall,comment,utc_text,band,mode,raw) VALUES(?,?,?,?,?,?,?,?,?)",(s["ts"],s["spotter"],s["freq_khz"],s["dxcall"],s["comment"],s["utc_text"],s["band"],s["mode"],s["raw"]))
    db.execute("INSERT OR REPLACE INTO spot_meta VALUES(?,?,?,?,?,?,?,?,?,?,?)",(cur.lastrowid,s["entity"],s["prefix"],s["continent"],s["cq"],s["itu"],s["grid"],s["km"],s["bearing"],s["longpath"],s["geo_source"]));db.commit()

# ---------------------------------------------------------------- discord output
def emb(s):
    e=discord.Embed(title=f"{flag(s['entity'])} {s['dxcall']}",description=f"### {s['freq_khz']/1000:.4f} MHz • {s['band']} • {s['mode']}"+(f"\n{s['comment']}" if s["comment"] else ""),timestamp=datetime.fromtimestamp(s["ts"],tz=timezone.utc))
    if s["entity"]:
        v=f"**{s['entity']}** • {CONT.get(s['continent'],s['continent'])}\nCQ {s['cq']} • ITU {s['itu']}"+(f" • Grid {s['grid']}" if s["grid"] else "")
        e.add_field(name="DXCC",value=v,inline=False)
    e.add_field(name="Spotter",value=s["spotter"],inline=True);e.add_field(name="UTC",value=s["utc_text"]+"Z",inline=True)
    if s["km"] is not None:e.add_field(name=f"From {HOME_GRID}",value=f"**{s['km']*.621371:,.0f} mi / {s['km']:,.0f} km**\nShort path **{s['bearing']:.0f}°** • Long path **{s['longpath']:.0f}°**\n_Calculated using {s['geo_source']}_",inline=False)
    e.add_field(name="Lookups",value=f"[QRZ](https://www.qrz.com/db/{quote(s['dxcall'])}) • [HamQTH](https://www.hamqth.com/{quote(s['dxcall'])}) • [DXHeat](https://dxheat.com/dxc/?a=search&callsign={quote(s['dxcall'])})",inline=False)
    e.set_footer(text=f"DX Commander v{VERSION} • {state['host']}");return e
def alerts(s):
    rows=db.execute("SELECT id,user_id,kind,value FROM alerts WHERE guild_id=?",(GUILD_ID,)).fetchall();out=[]
    for r in rows:
        v=r["value"].upper();k=r["kind"]
        if (k=="call" and s["dxcall"]==v) or (k=="band" and s["band"].upper()==v) or (k=="mode" and s["mode"].upper()==v) or (k=="spotter" and s["spotter"]==v) or (k=="text" and v in s["comment"].upper()) or (k=="entity" and v in (s["entity"] or "").upper()):out.append(r)
    return out
async def post(s):
    global lastpost
    target_id=DIGITAL_CHANNEL_ID if is_digital_mode(s["mode"]) else SPOTS_CHANNEL_ID
    ch=bot.get_channel(target_id) or await bot.fetch_channel(target_id)
    wait=MIN_POST_INTERVAL-(time.time()-lastpost)
    if wait>0:await asyncio.sleep(wait)
    await ch.send(embed=emb(s));lastpost=time.time()
    hits=alerts(s)
    if hits:
        ch=bot.get_channel(ALERTS_CHANNEL_ID) or await bot.fetch_channel(ALERTS_CHANNEL_ID)
        ids=sorted(set(r["user_id"] for r in hits));await ch.send(content="🚨 **DX ALERT** "+" ".join(f"<@{x}>" for x in ids),embed=emb(s),allowed_mentions=discord.AllowedMentions(users=True))

# ---------------------------------------------------------------- cluster connection
class FailBack(Exception):pass

async def session(h,p):
    t0=time.monotonic();backup=(h,p)!=CLUSTERS[0]
    state["host"]=f"{h}:{p}";print(f"[cluster] connecting to {h}:{p}",flush=True)
    r,w=await asyncio.wait_for(asyncio.open_connection(h,p),timeout=20);state["connected"]=True;print(f"[cluster] TCP connected: {h}:{p}",flush=True)
    sock=w.get_extra_info("socket")
    if sock is not None:
        # Detect silently dropped (half-open) links at the TCP level.
        with contextlib.suppress(Exception):
            sock.setsockopt(socket.SOL_SOCKET,socket.SO_KEEPALIVE,1)
            sock.setsockopt(socket.IPPROTO_TCP,socket.TCP_KEEPIDLE,60)
            sock.setsockopt(socket.IPPROTO_TCP,socket.TCP_KEEPINTVL,15)
            sock.setsockopt(socket.IPPROTO_TCP,socket.TCP_KEEPCNT,4)
    try:
        sent=False
        for _ in range(8):
            try:raw=await asyncio.wait_for(r.readline(),timeout=2)
            except asyncio.TimeoutError:raw=b""
            txt=CTRL_RE.sub("",raw.decode(errors="ignore")).strip() if raw else ""
            if txt:print(f"[cluster] {txt}",flush=True)
            if not sent and (not raw or any(x in txt.lower() for x in ("login","callsign","call:"))):
                w.write((MYCALL+"\n").encode());await w.drain();sent=True;break
        w.write(b"unset/skimmer\n");await w.drain()
        while True:
            # Idle watchdog: no data for IDLE_SECONDS -> probe; no reply -> reconnect.
            try:raw=await asyncio.wait_for(r.readline(),timeout=IDLE_SECONDS)
            except asyncio.TimeoutError:
                print(f"[cluster] no data for {IDLE_SECONDS}s - probing {h}:{p}",flush=True)
                w.write(b"\n");await w.drain()
                try:raw=await asyncio.wait_for(r.readline(),timeout=60)
                except asyncio.TimeoutError:raise ConnectionError("no reply to probe - link is dead")
            if not raw:raise ConnectionError("cluster closed")
            line=CTRL_RE.sub("",raw.decode(errors="ignore")).strip()
            if not line:continue
            if backup and time.monotonic()-t0>FAILBACK_SECONDS:raise FailBack(f"{FAILBACK_SECONDS}s on backup {h}:{p}")
            print(f"[cluster] {line}",flush=True);s=parse(line)
            if s:
                state["last_spot"]=s["ts"];save(s)
                if not duplicate(s):
                    try:await asyncio.wait_for(post(s),timeout=60)
                    except Exception as ex:print(f"[discord] post failed: {ex!r}",flush=True)
    finally:
        state["connected"]=False;w.close()
        with contextlib.suppress(Exception):await w.wait_closed()

async def loop():
    i=0;backoff=5
    while not bot.is_closed():
        h,p=CLUSTERS[i%len(CLUSTERS)]
        try:await session(h,p);backoff=5
        except asyncio.CancelledError:raise
        except FailBack as ex:
            print(f"[cluster] failing back to primary {CLUSTERS[0][0]}:{CLUSTERS[0][1]} ({ex})",flush=True);i=0;backoff=5;await asyncio.sleep(2);continue
        except Exception as ex:
            state["connected"]=False;state["reconnects"]+=1;print(f"[cluster] {h}:{p} failed: {ex!r}",flush=True);i+=1;await asyncio.sleep(backoff);backoff=min(backoff*2,60)

@bot.event
async def on_ready():
    global task
    print(f"[discord] logged in as {bot.user} ({bot.user.id})",flush=True);print(f"[discord] spots={SPOTS_CHANNEL_ID} digital={DIGITAL_CHANNEL_ID} alerts={ALERTS_CHANNEL_ID}",flush=True);print(f"[dxcc] loaded {cty.entities} CTY entities",flush=True)
    if task is None or task.done():task=asyncio.create_task(loop())

# ---------------------------------------------------------------- slash commands
@bot.tree.command(name="dx_recent",description="Show recent DX spots",guild=guild)
async def dx_recent(i:discord.Interaction,limit:app_commands.Range[int,1,10]=5):
    rows=db.execute("""SELECT s.*,m.entity,m.distance_km,m.bearing_deg FROM spots s LEFT JOIN spot_meta m ON m.spot_id=s.id ORDER BY s.id DESC LIMIT ?""",(limit,)).fetchall()
    lines=[f"`{r['freq_khz']/1000:8.4f}` **{r['dxcall']}** {r['band']} {r['mode']} — {r['spotter']}"+(f" • {r['entity']}" if r["entity"] else "")+(f" • {r['distance_km']*.621371:,.0f} mi @ {r['bearing_deg']:.0f}°" if r["distance_km"] is not None else "") for r in rows]
    await i.response.send_message("\n".join(lines) or "No spots yet.",ephemeral=True)

@bot.tree.command(name="dx_call",description="Search recent spots for a callsign",guild=guild)
async def dx_call(i:discord.Interaction,callsign:str):
    c=callsign.upper().strip();rows=db.execute("""SELECT s.*,m.entity,m.distance_km,m.bearing_deg FROM spots s LEFT JOIN spot_meta m ON m.spot_id=s.id WHERE s.dxcall=? ORDER BY s.id DESC LIMIT 10""",(c,)).fetchall()
    await i.response.send_message("\n".join(f"`{r['freq_khz']/1000:.4f}` {r['band']} {r['mode']} by **{r['spotter']}**"+(f" • {r['entity']}" if r["entity"] else "") for r in rows) or f"No spots for **{c}**.",ephemeral=True)

@bot.tree.command(name="dx_info",description="Show DXCC, distance and bearing for a callsign",guild=guild)
async def dx_info(i:discord.Interaction,callsign:str):
    s=enrich({"dxcall":callsign.upper().strip(),"comment":""})
    if not s["entity"]:return await i.response.send_message("No CTY/DXCC match found.",ephemeral=True)
    geo=f"\nDistance: **{s['km']*.621371:,.0f} mi / {s['km']:,.0f} km**\nShort path **{s['bearing']:.0f}°** • Long path **{s['longpath']:.0f}°**" if s["km"] is not None else ""
    await i.response.send_message(f"{flag(s['entity'])} **{s['dxcall']} — {s['entity']}**\nPrefix `{s['prefix']}` • {s['continent']} • CQ `{s['cq']}` • ITU `{s['itu']}`{geo}",ephemeral=True)

@bot.tree.command(name="alert_add",description="Add a personal DX alert",guild=guild)
@app_commands.choices(kind=[app_commands.Choice(name="Callsign",value="call"),app_commands.Choice(name="DXCC/entity",value="entity"),app_commands.Choice(name="Band",value="band"),app_commands.Choice(name="Mode",value="mode"),app_commands.Choice(name="Spotter",value="spotter"),app_commands.Choice(name="Comment text",value="text")])
async def alert_add(i:discord.Interaction,kind:app_commands.Choice[str],value:str):
    v=value.upper().strip()
    if db.execute("SELECT id FROM alerts WHERE guild_id=? AND user_id=? AND kind=? AND value=?",(GUILD_ID,i.user.id,kind.value,v)).fetchone():return await i.response.send_message("That alert already exists.",ephemeral=True)
    db.execute("INSERT INTO alerts(guild_id,user_id,kind,value,created_ts) VALUES(?,?,?,?,?)",(GUILD_ID,i.user.id,kind.value,v,int(time.time())));db.commit();await i.response.send_message(f"🚨 Alert added: **{kind.value} = {v}**",ephemeral=True)

@bot.tree.command(name="alert_list",description="List your DX alerts",guild=guild)
async def alert_list(i:discord.Interaction):
    r=db.execute("SELECT id,kind,value FROM alerts WHERE guild_id=? AND user_id=? ORDER BY id",(GUILD_ID,i.user.id)).fetchall();await i.response.send_message("\n".join(f"`#{x['id']}` **{x['kind']}** = {x['value']}" for x in r) or "You have no DX alerts.",ephemeral=True)

@bot.tree.command(name="alert_remove",description="Remove one of your DX alerts",guild=guild)
async def alert_remove(i:discord.Interaction,alert_id:int):
    c=db.execute("DELETE FROM alerts WHERE id=? AND guild_id=? AND user_id=?",(alert_id,GUILD_ID,i.user.id));db.commit();await i.response.send_message("Alert removed." if c.rowcount else "Alert not found.",ephemeral=True)

@bot.tree.command(name="cluster_status",description="Show DX Cluster status",guild=guild)
async def cluster_status(i:discord.Interaction):
    age=f"{int(time.time())-state['last_spot']}s ago" if state["last_spot"] else "none yet";await i.response.send_message(f"{'🟢 Connected' if state['connected'] else '🔴 Disconnected'}\nNode `{state['host']}` • Call `{MYCALL}` • Grid `{HOME_GRID or 'not set'}`\nDXCC entities `{cty.entities}` • Last spot `{age}` • Reconnects `{state['reconnects']}`",ephemeral=True)

@bot.tree.command(name="bot_status",description="Show DX Commander status",guild=guild)
async def bot_status(i:discord.Interaction):
    n=db.execute("SELECT COUNT(*) n FROM spots").fetchone()["n"];await i.response.send_message(f"🤖 **DX Commander v{VERSION}**\nStored spots `{n}` • DXCC entities `{cty.entities}` • Cluster `{'UP' if state['connected'] else 'DOWN'}`",ephemeral=True)

async def setup_hook():
    x=await bot.tree.sync(guild=guild);print(f"[discord] synced {len(x)} guild commands",flush=True)
bot.setup_hook=setup_hook

if __name__=="__main__":
    try:bot.run(TOKEN,log_handler=None)
    finally:
        with contextlib.suppress(Exception):db.close()
