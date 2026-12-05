#!/usr/bin/env python3
"""ath10k spectral waterfall; Python 3 standard library + Linux iw.
Power is an uncalibrated estimate using noise + RSSI and normalized FFT power.
No claim of calibrated dBm or identification of WiSA is made.
"""
import argparse
import collections
import datetime as dt
import errno
import http.server
import json
import math
import os
from pathlib import Path
import random
import re
import signal
import struct
import subprocess
import threading
import time
from urllib.parse import urlsplit, parse_qs

HEADER = struct.Struct('>BHHhHHHQbBBBB')
TLV = struct.Struct('>BH')
assert HEADER.size == 26
STOP = threading.Event()
LOCK = threading.Lock()
GRID_STEP = 0.5


def records(data):
    pos = 0
    while pos + TLV.size <= len(data):
        kind, length = TLV.unpack_from(data, pos)
        end = pos + 3 + length
        if end > len(data):
            break
        if kind == 3 and length - HEADER.size in (64, 128, 256):
            fields = HEADER.unpack_from(data, pos + 3)
            if fields[0] in (20, 22, 40, 44, 80, 88) and not fields[2]:
                yield fields, data[pos + 3 + HEADER.size:end]
        pos = end


def db(v):
    return 10 * math.log10(max(v, 1e-30))


def summarize(data, low, high, grid_step=GRID_STEP, expected=None):
    # Average within each center/width separately in linear power; then stitch.
    # Normalize to 1 MHz so different FFT spacings are roughly comparable.
    groups = {}
    for h, bins in records(data):
        width, center, _, noise, *_ = h
        rssi = h[9]
        if expected is not None and (center != expected[0] or width not in (expected[1], round(expected[1]*1.1))):
            continue
        if not (4900 <= center <= 5900 and -150 <= noise <= -20 and rssi <= 100):
            continue
        key = center, width, len(bins)
        if key not in groups:
            groups[key] = [0, [0.0]*len(bins), [0.0]*len(bins)]
        g = groups[key]
        squares = [b*b for b in bins]
        total = sum(squares)
        if not total:
            continue
        factor = 10 ** ((noise+rssi)/10) / total / (width/len(bins))
        g[0] += 1
        for i, mag in enumerate(squares):
            p = mag*factor
            g[1][i] += p
            g[2][i] = max(g[2][i], p)
    n = round((high-low)/grid_step)+1
    mean, peak = [None]*n, [None]*n
    counts = []
    for (center,width,k), (count,sums,maxes) in sorted(groups.items()):
        if not count:
            continue
        counts.append({'frequency':center,'width':width,'bins':k,'count':count})
        step = width/k
        # Crop the extra 10% spectral span to avoid edge artifacts/overlap.
        nominal = width / 1.1 if width in (22,44,88) else width
        for j in range(max(0, math.ceil((center-nominal/2-low)/grid_step)),
                       min(n, math.floor((center+nominal/2-low)/grid_step)+1)):
            f = low+j*grid_step
            idx = min(k-1,max(0,int((f-center+width/2)/step)))
            a,b = round(db(sums[idx]/count),1),round(db(maxes[idx]),1)
            # Keep stronger value if two sampled spans overlap; no weighting by count.
            mean[j] = a if mean[j] is None else max(a,mean[j])
            peak[j] = b if peak[j] is None else max(b,peak[j])
    return mean, peak, counts


def wlan_spans(primary, vht, ht):
    """Advertised 5 GHz channel spans (not measured RF emissions)."""
    def val(text, pattern):
        m = re.search(pattern, text, re.M | re.I)
        return int(m.group(1)) if m else None
    def center(ch):
        return 5000 + 5*ch if ch and 30 <= ch <= 180 else None
    def span(c, w):
        return [c-w/2, c+w/2]
    def contains(c, w):
        return c is not None and abs(primary-c) <= w/2-9
    code = val(vht, r'^\s*\* channel width:\s*(\d+)')
    seg1 = val(vht, r'^\s*\* center freq segment (?:1|0):\s*(\d+)')
    seg2 = val(vht, r'^\s*\* center freq segment 2:\s*(\d+)')
    # iw calls the two VHT fields segment 1 and segment 2.
    c1, c2 = center(seg1), center(seg2)
    if code == 1 and c1 and c2 and abs(c1-c2) == 40 and contains(c2,160):
        return [span(c2,160)], '160 MHz', True
    if code in (1,3) and c1 and c2 and abs(c1-c2) > 80 and (contains(c1,80) or contains(c2,80)):
        return [span(c1,80),span(c2,80)], '80+80 MHz', True
    if code == 2 and contains(c1,160):
        return [span(c1,160)], '160 MHz', True
    if code == 1 and not c2:
        if contains(c1,80):
            return [span(c1,80)], '80 MHz', True
        if not c1:
            for ch in (42,58,106,122,138,155,171):
                c = center(ch)
                if contains(c,80):
                    return [span(c,80)], '80 MHz (inferred center)', False
    if code not in (None,0):
        return [span(primary,20)], 'Unknown width (primary 20 MHz shown)', False
    m = re.search(r'^\s*\* secondary channel offset:\s*(.*)$',ht,re.M|re.I)
    off = m.group(1).lower() if m else ''
    if 'above' in off or off.strip() == '1':
        return [span(primary+10,40)], '40 MHz', True
    if 'below' in off or off.strip() == '3':
        return [span(primary-10,40)], '40 MHz', True
    if ht and ('no secondary' in off or 'none' in off or off.strip() == '0'):
        return [span(primary,20)], '20 MHz', True
    return [span(primary,20)], '20 MHz (primary only)', False


def parse_iw(text, scan_duration=None):
    result=[]
    for block in re.split(r'^BSS ', text, flags=re.M)[1:]:
        def field(pattern, default=''):
            m=re.search(pattern,block,re.M)
            return m.group(1).strip() if m else default
        def section(name):
            lines=block.splitlines()
            for i,line in enumerate(lines):
                if line.strip().lower()==name.lower()+' operation:':
                    children=[]
                    for child in lines[i+1:]:
                        if not child.strip().startswith('*'):
                            break
                        children.append(child)
                    return '\n'.join(children)
            return ''
        freq=field(r'^\s*freq:\s*(\d+(?:\.\d+)?)')
        if not freq or not 4900 <= float(freq) <= 5900: continue
        freq=float(freq)
        spans,width,known=wlan_spans(freq,section('VHT'),section('HT'))
        age=field(r'^\s*last seen:\s*(\d+(?:\.\d+)?)\s*ms ago')
        age=float(age) if age else None
        fresh=None if age is None or scan_duration is None else age <= 1000*(scan_duration+.25)
        result.append({'bssid':block.split('(',1)[0].strip().lower(),
                       'ssid':field(r'^\s*SSID:[ \t]*(.*)$') or '(hidden)',
                       'frequency':freq,'signal':field(r'^\s*signal:\s*(.*)$'),
                       'width':width,'spans':spans,'width_known':known,
                       'age_ms':age,'fresh':fresh})
    return result


def run_iw(*args):
    return subprocess.run(['iw',*args],capture_output=True,text=True,timeout=15,check=True).stdout


def available(interface):
    info=run_iw('dev',interface,'info')
    phy=re.search(r'^\s*wiphy\s+(\d+)',info,re.M)
    if not phy: raise RuntimeError('Cannot find wiphy for '+interface)
    name='phy'+phy.group(1)
    text=run_iw('phy',name,'info')
    return name, parse_frequencies(text)


def parse_frequencies(text):
    freqs = set()
    for value, flags in re.findall(r'^\s*\*\s+(\d+(?:\.\d+)?)\s+MHz\b([^\n]*)', text, re.M):
        f = float(value)
        if 5150 <= f <= 5895 and f.is_integer() and 'disabled' not in flags.lower():
            freqs.add(int(f))
    return sorted(freqs)


def drain(fd, limit=32*1024*1024):
    chunks=[]; total=0
    while total<limit:
        try: chunk=os.read(fd,65536)
        except BlockingIOError: break
        except OSError as e:
            if e.errno in (errno.EAGAIN,errno.EWOULDBLOCK): break
            raise
        if not chunk: break
        chunks.append(chunk); total+=len(chunk)
    return b''.join(chunks)


def capture(interface, base, freqs, bins):
    ctl=base/'spectral_scan_ctl'
    def write(value): ctl.write_text(value+'\n')
    fd=os.open(base/'spectral_scan0',os.O_RDONLY|os.O_NONBLOCK)
    proc=None; chunks=[]
    try:
        write('disable'); drain(fd)
        (base/'spectral_bins').write_text(str(bins)+'\n')
        write('background'); write('trigger')
        # A temporary file avoids a pipe deadlock with a long BSS listing.
        import tempfile
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            scan_start=time.monotonic()
            proc=subprocess.Popen(['iw','dev',interface,'scan','freq',*map(str,freqs),'passive'],stdout=out,stderr=err)
            deadline=time.monotonic()+25
            while proc.poll() is None and not STOP.is_set() and time.monotonic()<deadline:
                chunks.append(drain(fd,2*1024*1024)); STOP.wait(.05)
            if proc.poll() is None:
                proc.terminate(); proc.wait(timeout=3)
            write('disable')
            chunks.append(drain(fd)); time.sleep(.05); chunks.append(drain(fd))
            out.seek(0); err.seek(0)
            scan=out.read().decode(errors='replace'); error=err.read().decode(errors='replace').strip()
            if proc.returncode and not STOP.is_set():
                raise RuntimeError(error or f'iw scan failed ({proc.returncode})')
        return b''.join(chunks),parse_iw(scan,time.monotonic()-scan_start)
    finally:
        if proc and proc.poll() is None:
            proc.kill(); proc.wait()
        try: write('disable')
        finally: os.close(fd)


# Standard contiguous 5 GHz channel blocks. The kernel still validates tuning.
CHANNEL_BLOCKS = {40: (5190,5230,5270,5310,5510,5550,5590,5630,5670,5710,5755,5795,5835),
                  80: (5210,5290,5530,5610,5690,5775,5855)}
DEMO_FREQS = list(range(5180,5321,20))+list(range(5500,5721,20))+list(range(5745,5886,20))


def frequency_range(value):
    try:
        lo, hi = map(float, value.split(':'))
        if not (4900 <= lo < hi <= 5900): raise ValueError()
        return lo, hi
    except (ValueError, AttributeError):
        raise argparse.ArgumentTypeError('use LOW:HIGH in MHz, with 4900 <= LOW < HIGH <= 5900')


def tune_plan(freqs, width, supported):
    plan=[]; seen=set()
    for f in freqs:
        if width == 20: center=f
        else:
            centers=[c for c in CHANNEL_BLOCKS[width] if abs(f-c) <= width/2-10 and (f-(c-width/2+10))%20==0]
            if not centers: raise ValueError(f'No standard {width} MHz block for {f} MHz; use --width 20')
            center=centers[0]
            required=set(range(center-width//2+10,center+width//2,20))
            if not required.issubset(supported): raise ValueError(f'{width} MHz block at {center} MHz includes disabled/unsupported channels')
        if center not in seen:
            plan.append((f,center,width)); seen.add(center)
    return plan


def complete_tlvs(data):
    """Return complete relay records and trailing partial record separately."""
    pos=0
    while pos+TLV.size<=len(data):
        _, length=TLV.unpack_from(data,pos)
        end=pos+TLV.size+length
        if end>len(data): break
        pos=end
    return data[:pos],data[pos:]


def dedicated_windows(interface, base, plan, args, window):
    """Monitor mode only. Yield host-time FFT windows; no Wi-Fi discovery scans."""
    ctl=base/'spectral_scan_ctl'
    def write(v): ctl.write_text(v+'\n')
    fd=os.open(base/'spectral_scan0',os.O_RDONLY|os.O_NONBLOCK)
    try:
        write('disable'); drain(fd)
        (base/'spectral_bins').write_text(str(args.bins)+'\n')
        while not STOP.is_set():
            for primary,center,width in plan:
                if STOP.is_set(): break
                write('disable'); drain(fd)
                tuning=[str(primary),'HT20'] if width==20 else [str(primary),str(width),str(center)]
                run_iw('dev',interface,'set','freq',*tuning)
                if STOP.wait(.05): break
                write('background'); write('trigger')
                # Discard stale relay samples by checking FFT center/width in summarize.
                pending=b''
                end_dwell=math.inf if args.mode=='fixed' else time.monotonic()+args.dwell
                while not STOP.is_set() and time.monotonic()<end_dwell:
                    start=time.monotonic(); deadline=min(start+window,end_dwell)
                    if deadline-start < .001: break
                    chunks=[]
                    while not STOP.is_set() and time.monotonic()<deadline:
                        chunks.append(drain(fd,2*1024*1024))
                        STOP.wait(min(.01,max(0,deadline-time.monotonic())))
                    chunks.append(drain(fd,2*1024*1024))
                    data,pending=complete_tlvs(pending+b''.join(chunks))
                    if not STOP.is_set():
                        yield data, [], (center,width), time.time(), primary
                write('disable')
            if STOP.wait(args.interval): break
    finally:
        try: write('disable')
        finally: os.close(fd)


HTML=r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>WiSA RF monitor</title><style>
:root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;background:#101721;color:#e5edf6;font:15px system-ui}main{max-width:1450px;margin:auto;padding:24px}h1{font-size:26px;margin:0 0 6px}h2{font-size:16px;margin:0 0 10px}.muted{color:#9eafc2;font-size:13px}section{border:1px solid #344255;background:#16212f;border-radius:10px;padding:15px;margin-top:16px}.controls{display:flex;flex-wrap:wrap;gap:12px;align-items:center}button,select,input{font:inherit;background:#253548;color:#edf4fc;border:1px solid #4a6078;border-radius:6px;padding:7px 10px}button{cursor:pointer}canvas{width:100%;display:block;background:#0d1520;border-radius:5px}#spec{height:240px}#water,#wlanwater{height:420px}.wlan-key{display:flex;flex-wrap:wrap;gap:6px 16px;margin:10px 0}.wlan-key label{display:inline-flex;align-items:center;gap:6px;font-size:12px;padding:4px 7px;background:#1e2b3a;border-radius:4px}.wlan-key input{accent-color:#51d7b6}.wlan-key{max-height:180px;overflow:auto}.wlan-tools select,.wlan-tools input[type=number]{font-size:13px}.timeline-scroll{max-height:480px;overflow:auto}#wlanhistory{min-height:100px}#wlanevents{max-height:220px;overflow:auto;line-height:1.6}.rssi-legend{background:linear-gradient(90deg,#243548,#285c80,#408f9e,#e2bd65,#dc6940)}.swatch{display:inline-block;width:12px;height:12px;border-radius:2px;flex-shrink:0}.wlan-tools{display:flex;gap:16px;flex-wrap:wrap;align-items:center;margin:10px 0}.wlan-tools input{accent-color:#51d7b6}.legend{display:inline-block;width:180px;height:12px;background:linear-gradient(90deg,#17263e,#235a85,#20a0a0,#f1d05a,#ed623b);margin:0 8px}table{width:100%;border-collapse:collapse;font-size:13px}td,th{text-align:left;padding:7px;border-bottom:1px solid #344255}#status{white-space:pre-wrap}#tip{min-height:22px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}@media(max-width:850px){.grid{grid-template-columns:1fr}main{padding:12px}}
</style></head><body><main><h1>WiSA RF spectrum monitor</h1><div id="status" class="muted">Connecting...</div><div id="modeinfo" class="muted"></div><section class="controls"><label>Metric <select id="metric"><option value="mean">Mean estimated spectral level</option><option value="peak">Peak estimated spectral level</option><option value="delta">Mean minus baseline</option></select></label><button id="baseline">Set baseline (last 5 rows)</button><button id="clear">Clear baseline</button><button id="mark">Mark event</button><button id="export">Export JSON</button><span id="baseinfo" class="muted">No baseline</span></section><section><h2>Latest spectrum</h2><canvas id="spec"></canvas><div id="tip" class="muted"></div></section><section><h2>Waterfall <span class="muted">— newest row at top, grey = not sampled</span></h2><canvas id="water"></canvas><p class="muted"><span id="minlabel">-120</span><span class="legend"></span><span id="maxlabel">-45 dB estimate</span> &nbsp; <label>Low <input id="lo" type="number" value="-120" style="width:75px"></label> <label>High <input id="hi" type="number" value="-45" style="width:75px"></label></p></section><section><h2>WLAN waterfall <span class="muted">— aligned with RF waterfall</span></h2><div class="wlan-tools"><label>View <select id="wlanmode"><option value="rssi">Strongest signal (RSSI)</option><option value="blocks">WLAN coverage blocks</option><option value="selected">Selected WLANs (coverage)</option></select></label><label>Min RSSI <input id="minrssi" type="number" min="-120" max="0" value="-85" style="width:75px"> dBm</label><label>Expire after <input id="persistence" type="number" min="1" max="20" value="3" style="width:58px"> missed sweeps</label><label><input id="group" type="checkbox" checked> Group likely virtual BSSIDs</label><label><input id="hidden" type="checkbox" checked> Hide standalone hidden SSIDs</label><label><input id="cached" type="checkbox"> Include older cached detections</label><label><input id="labels" type="checkbox" checked> SSID labels</label><label><input id="automarkers" type="checkbox" checked> Channel change markers</label></div><div class="wlan-tools"><button id="allnets">Select all</button><button id="nonets">Clear selection</button><span id="selectioninfo" class="muted"></span></div><div id="wlankey" class="wlan-key"></div><canvas id="wlanwater"></canvas><div id="wlanlegend" class="muted" style="margin-top:8px"></div><p class="muted">Bands indicate advertised coverage, not airtime. Dimmed = held from earlier sweeps or uncertain freshness; dashed edges = inferred width. RSSI and coverage views show the strongest selected detection; selected WLAN view layers translucent blocks. Hover to inspect all overlapping WLANs. A missing beacon is not proof that an AP is off.</p><div id="watertip" class="muted" aria-live="off">Hover either waterfall to inspect a time and frequency.</div></section><section><h2>WLAN channel history <span class="muted">— oldest to newest, selected radios</span></h2><div class="timeline-scroll"><canvas id="wlanhistory"></canvas></div><div id="historytip" class="muted">Hover a segment to inspect channel and signal.</div><p class="muted">Solid = detected; dimmed = held or freshness unknown; blank = not detected. Channel changes are observed at sweep times, not necessarily when they happened.</p></section><section><h2>WLAN changes <span class="muted">— within retained sweeps</span></h2><div id="wlanevents" class="muted"></div></section><div class="grid"><section><h2>FFT coverage — latest row</h2><table><thead><tr><th>Center MHz</th><th>Width MHz</th><th>Bins</th><th>Samples</th></tr></thead><tbody id="counts"></tbody></table></section><section><h2>Nearby WLANs <span class="muted">(scan cache may include older results)</span></h2><table><thead><tr><th>SSID / BSSID</th><th>MHz</th><th>Signal</th><th>Width</th><th>Seen</th></tr></thead><tbody id="networks"></tbody></table></section></div><section><h2>Event markers</h2><div id="events" class="muted"></div></section><p class="muted">Uncalibrated FFT-derived level normalized per MHz; not channel occupancy or proof of WiSA. Passive rows are sequential scans; dedicated rows are single-channel host-time FFT windows. Neither is a simultaneous wideband measurement. Grey means not sampled. Time bands use actual timestamps; relay buffering can delay samples. Scan results can miss APs or be cached. Baseline and markers are local to this browser tab.</p></main><script>
let state=null,base=null,markers=[],busy=false,waterLayout=null,wlanModel=null,timelineLayout=null;const $=id=>document.getElementById(id);const palette=[[23,38,62],[35,90,133],[32,160,160],[241,208,90],[237,98,59]];
function plotLeft(){return state?.fft_window!=null&&state.fft_window<1?106:82}
function timeLabel(seconds){let options={hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false};if(state?.fft_window!=null&&state.fft_window<1)options.fractionalSecondDigits=3;return new Date(seconds*1000).toLocaleTimeString([],options)}
function range(){let a=+$('lo').value,b=+$('hi').value;return b>a?[a,b]:[-120,-45]}
function values(row){let m=$('metric').value;if(m!=='delta')return row[m];return row.mean.map((v,i)=>v===null||!base||base[i]===null?null:v-base[i]);}
function color(v,a,b){if(v===null)return [49,54,64];let t=Math.max(0,Math.min(3.9999,4*(v-a)/(b-a))),i=Math.floor(t),u=t-i;return palette[i].map((x,j)=>Math.round(x+(palette[i+1][j]-x)*u));}
function setup(c){let w=Math.max(1,c.clientWidth),h=c.clientHeight,d=window.devicePixelRatio||1;c.width=Math.round(w*d);c.height=Math.round(h*d);let x=c.getContext('2d');x.scale(d,d);return[x,w,h];}
function table(id,rows){let el=$(id);el.replaceChildren();for(let row of rows){let tr=document.createElement('tr');for(let v of row){let td=document.createElement('td');td.textContent=v;tr.append(td)}el.append(tr)}}
function axes(ctx,w,h,left,top,bottom){ctx.fillStyle='#9eafc2';ctx.font='11px system-ui';ctx.textAlign='center';let span=state.high-state.low,step=span>350?50:span>100?20:span>40?10:span>15?5:span>5?2:span>2?1:.5;for(let f=Math.ceil(state.low/step)*step;f<=state.high;f+=step){let x=left+(f-state.low)/span*(w-left-12);ctx.strokeStyle='#344255';ctx.beginPath();ctx.moveTo(x,top);ctx.lineTo(x,h-bottom);ctx.stroke();ctx.fillText(Number(f.toFixed(2)),x,h-7)}}
function draw(){if(!state)return;let rows=state.rows,last=rows.at(-1),[a,b]=range(),left=plotLeft(),top=10,bottom=24;$('minlabel').textContent=a;$('maxlabel').textContent=b+($('metric').value==='delta'?' dB difference':' dB estimate');let [s,w,h]=setup($('spec'));axes(s,w,h,left,top,bottom);for(let i=0;i<=4;i++){let y=top+i*(h-top-bottom)/4;s.fillStyle='#9eafc2';s.textAlign='right';s.fillText((b-i*(b-a)/4).toFixed(0),left-7,y+4);s.strokeStyle='#344255';s.beginPath();s.moveTo(left,y);s.lineTo(w-12,y);s.stroke()}if(last){let vals=values(last);s.strokeStyle='#51d7b6';s.lineWidth=1.5;s.beginPath();let started=false;vals.forEach((v,i)=>{if(v===null){started=false;return}let x=left+i*state.step/(state.high-state.low)*(w-left-12),y=top+(b-Math.min(b,Math.max(a,v)))/(b-a)*(h-top-bottom);if(started)s.lineTo(x,y);else s.moveTo(x,y);started=true});s.stroke()}
wlanModel=buildWlanModel(rows);drawSelector();drawWaterfalls(rows,a,b,left,top,bottom);drawTimeline();drawWlanEvents();
if(last){table('counts',last.counts.map(g=>[g.frequency,g.width,g.bins,g.count.toLocaleString()]));table('networks',last.networks.map(n=>[n.ssid+' / '+n.bssid,n.frequency,n.signal,n.width,n.age_ms==null?'Unknown':Math.round(n.age_ms)+' ms'+(n.fresh===false?' (cached)':'')]));}$('events').textContent=markers.map(m=>new Date(m.time).toLocaleTimeString()+' — '+m.label).join(' | ')||'None';}
// Build a historical WLAN model separately from raw RF measurement data.
const networkColors=new Map(), selection=new Map();let defaultSelected=true;
const spansOf=n=>n.spans||[[n.frequency-10,n.frequency+10]];
const rssi=n=>{let m=String(n.signal||'').match(/-?\d+(?:\.\d+)?/);return m?Number(m[0]):null};
const hidden=n=>!n.ssid||n.ssid==='(hidden)';
const signature=n=>JSON.stringify([n.frequency,spansOf(n),n.width]);
const coverageSignature=n=>JSON.stringify([n.frequency,spansOf(n)]);
const chan=n=>Math.round((n.frequency-5000)/5);
const label=n=>hidden(n)?'Hidden '+n.bssid:n.ssid;
function wlanColor(id){if(!networkColors.has(id)){let i=networkColors.size;networkColors.set(id,`hsl(${Math.round((i*137.508+165)%360)} 62% ${i%2?66:54}%)`)}return networkColors.get(id)}
function isSelected(id){return selection.has(id)?selection.get(id):defaultSelected}
function clampInput(id,min,max,fallback){let raw=$(id).value,v=Number(raw);return raw!==''&&Number.isFinite(v)?Math.max(min,Math.min(max,v)):fallback}
function eligible(row){return (row.networks||[]).filter(n=>n.fresh!==false||$('cached').checked)}
// Conservative heuristic: identical last five MAC octets, local-admin variant,
// identical advertised coverage in the same sweep, unique visible match.
// This does not claim that different SSIDs/radios are certainly related.
function virtualMatch(a,b){let x=a.bssid.split(':'),y=b.bssid.split(':');return x.length===6&&y.length===6&&x.slice(1).join(':')===y.slice(1).join(':')&&((parseInt(x[0],16)|parseInt(y[0],16))&2)!==0&&coverageSignature(a)===coverageSignature(b)}
function buildWlanModel(rows){
 let aliases=new Map(), ambiguous=new Set();
 if($('group').checked){for(let row of rows){let nets=eligible(row);for(let n of nets.filter(hidden)){let hits=nets.filter(m=>!hidden(m)&&virtualMatch(n,m));if(hits.length!==1){if(hits.length>1)ambiguous.add(n.bssid);continue}let id=hits[0].bssid;if(aliases.has(n.bssid)&&aliases.get(n.bssid)!==id)ambiguous.add(n.bssid);else aliases.set(n.bssid,id)}}for(let id of ambiguous)aliases.delete(id)}
 let tracks=new Map(), byTime=new Map(), events=[], catalog=new Map(), expire=Math.round(clampInput('persistence',1,20,3));
 for(let [index,row] of rows.entries()){
  let nets=eligible(row), groups=new Map(), names=new Map(nets.filter(n=>!hidden(n)).map(n=>[n.bssid,n]));
  for(let n of nets){let id=aliases.get(n.bssid)||n.bssid,anchor=names.get(id);if(anchor&&coverageSignature(anchor)!==coverageSignature(n))id=n.bssid;if(!groups.has(id))groups.set(id,[]);groups.get(id).push(n)}
  let current=new Map();
  for(let [id,members] of groups){let named=members.find(n=>n.bssid===id&&!hidden(n))||members.find(n=>!hidden(n));let old=tracks.get(id)?.n;
   if(!named&&$('hidden').checked&&!old?.ssidKnown)continue;
   let best=[...members].sort((a,b)=>(b.fresh===true)-(a.fresh===true)||(a.fresh===false)-(b.fresh===false)||(rssi(b)??-Infinity)-(rssi(a)??-Infinity))[0];
   let chosen=named||best, strength=Math.max(...members.filter(n=>n.fresh!==false||best.fresh===false).map(n=>rssi(n)??-Infinity));
   let n={...chosen,id,ssid:named?.ssid||old?.ssid||chosen.ssid,ssidKnown:!!named||!!old?.ssidKnown,level:Number.isFinite(strength)?strength:null,members:members.map(m=>m.bssid),fresh:best.fresh,held:false,missed:0};
   // Do not let old cached entries renew the persistence counter or create changes.
   if(n.fresh===false){if(!tracks.has(id)){catalog.set(id,n);current.set(id,n)}continue}
   let prev=tracks.get(id);let changed=prev&&signature(prev.n)!==signature(n);
   if(prev&&prev.expired)events.push({time:row.time,id,label:label(n)+': detected again',type:'return'});
   if(changed)events.push({time:row.time,id,label:label(n)+': CH '+chan(prev.n)+' / '+prev.n.width+' -> CH '+chan(n)+' / '+n.width,type:'change'});
   if(!prev&&index>0)events.push({time:row.time,id,label:label(n)+': first detected',type:'new'});
   tracks.set(id,{n,missed:0,expired:false});current.set(id,n);catalog.set(id,n);
  }
  for(let [id,t] of tracks){if(current.has(id))continue;t.missed++;if(t.missed<expire){current.set(id,{...t.n,held:true,missed:t.missed});}else if(!t.expired){t.expired=true;events.push({time:row.time,id,label:label(t.n)+': not detected for '+expire+' sweeps',type:'missing'})}}
  byTime.set(row.time,[...current.values()]);
 }
 return {byTime,catalog,events};
}
function visibleNetworks(row){let min=clampInput('minrssi',-120,0,-85);return (wlanModel?.byTime.get(row.time)||[]).filter(n=>isSelected(n.id)&&(n.level===null||n.level>=min))}
function drawSelector(){let el=$('wlankey');el.replaceChildren();let all=[...wlanModel.catalog.values()].sort((a,b)=>(b.level??-999)-(a.level??-999)||label(a).localeCompare(label(b)));for(let n of all){let l=document.createElement('label'),cb=document.createElement('input'),sw=document.createElement('i');cb.type='checkbox';cb.checked=isSelected(n.id);cb.onchange=()=>{selection.set(n.id,cb.checked);draw()};sw.className='swatch';sw.style.background=wlanColor(n.id);l.title=n.members.join(', ');l.append(cb,sw,document.createTextNode(label(n)+' · '+(n.level==null?'RSSI ?':n.level+' dBm')+(n.members.length>1?' · '+n.members.length+' BSSIDs':'')));el.append(l)}$('selectioninfo').textContent=all.filter(n=>isSelected(n.id)).length+' / '+all.length+' selected';if(!all.length)el.textContent=state.wlan_available===false?'WLAN discovery paused in dedicated capture mode. Use passive mode for WLAN history.':'No WLAN detections in retained sweeps.'}
function autoMarkers(){return $('automarkers').checked?(wlanModel?.events||[]).filter(e=>e.type==='change'&&isSelected(e.id)).map(e=>({...e,time:e.time*1000,automatic:true})):[]}
function drawWlanEvents(){let el=$('wlanevents');el.replaceChildren();let events=(wlanModel?.events||[]).filter(e=>isSelected(e.id)).slice().reverse();for(let e of events){let d=document.createElement('div');d.textContent=new Date(e.time*1000).toLocaleTimeString()+' — '+e.label;if(e.type==='change')d.style.color='#e4b56d';el.append(d)}if(!events.length)el.textContent='No observed changes in retained sweeps.'}
function rssiColor(level){if(level===null)return '#596674';let stops=[[36,53,72],[40,92,128],[64,143,158],[226,189,101],[220,105,64]],t=Math.max(0,Math.min(3.9999,(level+90)/60*4)),i=Math.floor(t),u=t-i;return 'rgb('+stops[i].map((x,j)=>Math.round(x+(stops[i+1][j]-x)*u)).join(',')+')'}
function confidence(n){return n.held?.45:n.fresh===true?1:.6}
function geometry(rows,h,top,bottom){let v=rows.slice().reverse(),ph=h-top-bottom;if(!v.length)return {v,bands:[],ph};let newest=v[0].time,oldest=v.at(-1).time;let dt=v.length>1?Math.max(.001,(newest-oldest)/(v.length-1)):1;let upper=newest+dt/2,lower=oldest-dt/2;let y=t=>top+(upper-t)/(upper-lower)*ph;let bands=v.map((row,i)=>({row,y0:y(i===0?upper:(v[i-1].time+row.time)/2),y1:y(i===v.length-1?lower:(v[i+1].time+row.time)/2)}));return {v,bands,ph,upper,lower,y}}
function timeAxes(c,w,h,left,top,bottom,g){axes(c,w,h,left,top,bottom);if(!g.bands.length)return;c.font='11px system-ui';c.textAlign='right';c.fillStyle='#9eafc2';for(let i=0;i<8;i++){let f=i/8,t=g.upper-f*(g.upper-g.lower),y=top+f*g.ph;c.fillText(timeLabel(t),left-5,y+10)}for(let m of [...markers,...autoMarkers()]){let t=m.time/1000;if(t<g.lower||t>g.upper)continue;let y=g.y(t);c.save();c.strokeStyle=m.automatic?'#e4b56d':'#fff';c.setLineDash([4,3]);c.beginPath();c.moveTo(left,y);c.lineTo(w-12,y);c.stroke();c.setLineDash([]);c.fillStyle=m.automatic?'#e4b56d':'#fff';c.textAlign='right';c.fillText(m.label.slice(0,55),w-16,Math.max(top+10,y-3));c.restore()}}

function drawWaterfalls(rows,a,b,left,top,bottom){
 let [c,w,h]=setup($('water')),[q,ww,hh]=setup($('wlanwater')),g=geometry(rows,h,top,bottom),pw=w-left-12,span=state.high-state.low,xf=f=>left+(f-state.low)/span*pw,xw=f=>left+(f-state.low)/span*(ww-left-12);waterLayout={g,left,top,bottom};
 let mode=$('wlanmode').value,isRSSI=mode==='rssi',individual=mode==='selected',runs=new Map(),finished=[];
 $('wlanlegend').replaceChildren();if(isRSSI){let bar=document.createElement('span');bar.className='legend rssi-legend';$('wlanlegend').append('Strongest detected RSSI: -90 dBm',bar,'-30 dBm');}else $('wlanlegend').textContent=individual?'Selected radios are drawn as translucent overlapping blocks with separate outlines.':'Color = strongest tracked radio; select individual WLANs to isolate them.';
 c.fillStyle='#313640';c.fillRect(left,top,pw,g.ph);q.fillStyle='#17212e';q.fillRect(left,top,ww-left-12,g.ph);
 for(let band of g.bands){let {row,y0,y1}=band,rh=y1-y0;values(row).forEach((v,i)=>{if(v===null)return;let f=state.low+i*state.step,x0=xf(Math.max(state.low,f-state.step/2)),x1=xf(Math.min(state.high,f+state.step/2));c.fillStyle=`rgb(${color(v,a,b).join(',')})`;c.fillRect(x0,y0,Math.max(0,x1-x0)+.25,rh+.15)});
  let intervals=[];for(let n of visibleNetworks(row))for(let [lo,hi] of spansOf(n)){lo=Math.max(state.low,lo);hi=Math.min(state.high,hi);if(hi>lo)intervals.push({lo,hi,n})}
  let cuts=[...new Set(intervals.flatMap(o=>[o.lo,o.hi]))].sort((a,b)=>a-b), segments=[];
  for(let i=0;i<cuts.length-1;i++){let lo=cuts[i],hi=cuts[i+1],active=intervals.filter(o=>o.lo<hi&&o.hi>lo).sort((a,b)=>(b.n.level??-999)-(a.n.level??-999)||confidence(b.n)-confidence(a.n)||a.n.id.localeCompare(b.n.id));if(!active.length)continue;let n=active[0].n,prior=segments.at(-1);if(prior&&prior.hi===lo&&prior.n.id===n.id)prior.hi=hi;else segments.push({lo,hi,n})}
  let keys=new Set();for(let {lo,hi,n} of (individual?intervals:segments)){let key=JSON.stringify([lo,hi,n.id]),style=isRSSI?rssiColor(n.level):wlanColor(n.id),alpha=confidence(n)*(isRSSI?1:individual?.22:.82);keys.add(key);q.fillStyle=style;q.globalAlpha=alpha;q.fillRect(xw(lo),y0,xw(hi)-xw(lo),rh+.15);q.globalAlpha=1;let prev=runs.get(key);if(prev&&Math.abs(prev.y1-y0)<.1){prev.y1=y1;prev.estimated ||= n.width_known===false}else{if(prev)finished.push(prev);runs.set(key,{lo,hi,n,y0,y1,estimated:n.width_known===false})}}
  for(let [key,run] of runs)if(!keys.has(key)){finished.push(run);runs.delete(key)}
 }
 finished.push(...runs.values());
 for(let run of finished){let x=xw(run.lo),width=xw(run.hi)-x,height=run.y1-run.y0;if(!isRSSI||run.estimated){q.strokeStyle=run.estimated?'#aab7c6':wlanColor(run.n.id);q.globalAlpha=.6;if(run.estimated)q.setLineDash([4,3]);q.strokeRect(x+.5,run.y0+.5,Math.max(0,width-1),Math.max(0,height-1));q.setLineDash([]);q.globalAlpha=1}if($('labels').checked&&!isRSSI&&width>17&&height>32){q.save();q.beginPath();q.rect(x,run.y0,width,height);q.clip();q.translate(x+width/2,(run.y0+run.y1)/2);q.font='600 11px system-ui';q.textAlign='center';q.textBaseline='middle';if(width<q.measureText(label(run.n)).width+10&&height>width)q.rotate(-Math.PI/2);q.fillStyle='#101721';q.strokeStyle='#101721';q.lineWidth=3;q.strokeText(label(run.n),0,0);q.fillStyle='#fff';q.fillText(label(run.n),0,0);q.restore()}}
 timeAxes(c,w,h,left,top,bottom,g);timeAxes(q,ww,hh,left,top,bottom,g);
}
function hoverWater(e){if(!state||!waterLayout)return;let r=e.currentTarget.getBoundingClientRect(),{g,left}=waterLayout,x=e.clientX-r.left,y=e.clientY-r.top,f=state.low+(x-left)/(r.width-left-12)*(state.high-state.low),band=g.bands.find(b=>y>=b.y0&&y<b.y1);if(!band||f<state.low||f>state.high)return;let row=band.row,idx=Math.round((f-state.low)/state.step),v=values(row)[idx],nets=visibleNetworks(row).filter(n=>spansOf(n).some(([lo,hi])=>f>=lo&&f<hi));$('watertip').textContent=timeLabel(row.time)+' | '+f.toFixed(2)+' MHz | RF: '+(v==null?'not sampled':v.toFixed(1)+' dB (estimate)')+' | WLAN: '+(nets.map(n=>label(n)+' / '+n.members.join(', ')+' (CH '+chan(n)+', '+n.width+', '+(n.level??'?')+' dBm'+(n.held?', held '+n.missed+' sweeps':n.fresh!==true?', freshness uncertain':'')+')').join('; ')||(state.wlan_available===false?'WLAN discovery unavailable in dedicated mode':'none selected/detected'))}
function drawTimeline(){let el=$('wlanhistory'),g=waterLayout.g,ids=[...new Set(g.v.flatMap(row=>visibleNetworks(row).map(n=>n.id)))].sort((a,b)=>label(wlanModel.catalog.get(a)).localeCompare(label(wlanModel.catalog.get(b))));el.style.height=Math.max(100,38+ids.length*34)+'px';let [c,w,h]=setup(el),left=Math.min(210,Math.max(105,w*.25)),right=12,pw=w-left-right;timelineLayout={g,ids,left,pw};if(!g.bands.length||!ids.length){c.fillStyle='#9eafc2';c.fillText(state.wlan_available===false?'WLAN discovery unavailable in dedicated mode':'No selected WLAN history',12,25);return}let x=t=>left+(t-g.lower)/(g.upper-g.lower)*pw;
 for(let [i,id] of ids.entries()){let y=8+i*34,n=wlanModel.catalog.get(id);c.fillStyle='#9eafc2';c.font='12px system-ui';c.textAlign='right';c.fillText(label(n),left-8,y+18,left-15);c.fillStyle='#17212e';c.fillRect(left,y,pw,26);let runs=[];for(let band of [...g.bands].reverse()){let item=visibleNetworks(band.row).find(n=>n.id===id);if(!item)continue;let lo=g.upper-(band.y1-10)/g.ph*(g.upper-g.lower),hi=g.upper-(band.y0-10)/g.ph*(g.upper-g.lower),last=runs.at(-1),key=signature(item)+'|'+confidence(item);if(last&&last.key===key&&Math.abs(last.hi-lo)<.01)last.hi=hi;else runs.push({lo,hi,item,key})}for(let run of runs){let {lo,hi,item}=run,X=x(lo),W=x(hi)-X;c.fillStyle=wlanColor(id);c.globalAlpha=.8*confidence(item);c.fillRect(X,y,W,26);c.globalAlpha=1;if(W>42){c.save();c.beginPath();c.rect(X,y,W,26);c.clip();c.textAlign='center';c.fillStyle='#101721';c.font='600 11px system-ui';c.fillText('CH '+chan(item)+' · '+item.width,X+W/2,y+17,W-4);c.restore()}}}
 c.fillStyle='#9eafc2';c.font='11px system-ui';for(let i=0;i<=6;i++){let t=g.lower+i/6*(g.upper-g.lower),X=x(t);c.textAlign=i===0?'left':i===6?'right':'center';c.fillText(timeLabel(t),X,h-8)}
}
$('wlanhistory').onmousemove=e=>{if(!timelineLayout)return;let {g,ids,left,pw}=timelineLayout,r=e.currentTarget.getBoundingClientRect(),x=e.clientX-r.left,y=e.clientY-r.top,id=ids[Math.floor((y-8)/34)];if(!id||x<left||x>left+pw)return;let t=g.lower+(x-left)/pw*(g.upper-g.lower),band=g.bands.find(b=>g.y(t)>=b.y0&&g.y(t)<b.y1),n=band&&visibleNetworks(band.row).find(n=>n.id===id);$('historytip').textContent=timeLabel(t)+' | '+label(wlanModel.catalog.get(id))+' | '+(n?'CH '+chan(n)+' · '+n.width+' · '+(n.level??'?')+' dBm'+(n.held?' (held)':''):'not detected')};
$('water').onmousemove=hoverWater;$('wlanwater').onmousemove=hoverWater;
for(let id of ['cached','group','hidden','minrssi','persistence','labels','automarkers','wlanmode'])$(id).onchange=draw;
$('allnets').onclick=()=>{defaultSelected=true;selection.clear();draw()};$('nonets').onclick=()=>{defaultSelected=false;selection.clear();draw()};
let refreshDelay=__REFRESH_MS__;async function refresh(){if(busy)return;busy=true;try{let after=state?.rows.at(-1)?.seq??0,r=await fetch('/state?after='+after+'&session='+encodeURIComponent(state?.session??''),{cache:'no-store'});if(!r.ok)throw Error(r.status);let next=await r.json(),changed=!state||next.rows.length>0||next.session!==state.session;if(state&&next.session===state.session&&!next.reset)next.rows=state.rows.filter(x=>x.seq>=next.first_seq).concat(next.rows).slice(-next.history);else if(state&&next.session!==state.session){base=null;markers=[];$('baseinfo').textContent='No baseline';}state=next;$('status').textContent=state.status+' | '+state.rows.length+' retained rows | '+state.mode+' | grid '+state.step+' MHz | '+state.scan_freqs.join(', ')+' MHz';$('modeinfo').textContent=state.wlan_available===false?'Dedicated capture: '+state.fft_window+' s nominal host-time FFT windows; WLAN discovery paused. Grey is not sampled.':'Passive scanning: one row per scan; connected WLAN may also contribute FFT data.';if(changed)draw()}catch(e){$('status').textContent='Connection error: '+e}finally{busy=false}}setInterval(refresh,refreshDelay);refresh();window.addEventListener('resize',draw);
$('metric').onchange=()=>{let delta=$('metric').value==='delta';$('lo').value=delta?-10:-120;$('hi').value=delta?30:-45;draw()};$('lo').onchange=draw;$('hi').onchange=draw;
$('baseline').onclick=()=>{if(!state||!state.rows.length)return;let r=state.rows.slice(-5);base=r.at(-1).mean.map((_,i)=>{let v=r.map(x=>x.mean[i]).filter(x=>x!==null);return v.length?10*Math.log10(v.reduce((a,b)=>a+10**(b/10),0)/v.length):null});$('baseinfo').textContent='Baseline: '+r.length+' rows';$('metric').value='delta';$('metric').onchange()};$('clear').onclick=()=>{base=null;$('baseinfo').textContent='No baseline';$('metric').value='mean';$('metric').onchange()};$('mark').onclick=()=>{let label=prompt('Event (e.g. WiSA on / dropout)');if(label){markers.push({time:Date.now(),label});draw()}};$('export').onclick=()=>{if(!state)return;let a=document.createElement('a');let url=URL.createObjectURL(new Blob([JSON.stringify({state,base,markers,wlanEvents:wlanModel?.events||[]})],{type:'application/json'}));a.href=url;a.download='wisa-spectrum.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)};
$('spec').onmousemove=e=>{if(!state||!state.rows.length)return;let r=e.currentTarget.getBoundingClientRect(),t=(e.clientX-r.left-plotLeft())/(r.width-plotLeft()-12),v=values(state.rows.at(-1));let i=Math.round(t*(state.high-state.low)/state.step);if(i<0||i>=v.length)return;$('tip').textContent=(state.low+i*state.step).toFixed(1)+' MHz: '+(v[i]===null?'no sample':v[i].toFixed(1)+' dB (estimate)')};
</script></body></html>'''


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--interface',default='wlp58s0')
    select=p.add_mutually_exclusive_group()
    select.add_argument('--freqs',help='Comma-separated primary frequencies in MHz; default all enabled 5 GHz channels')
    select.add_argument('--freq-range','--scan-range',type=frequency_range,metavar='LOW:HIGH',help='Select enabled primary frequencies within inclusive MHz bounds')
    p.add_argument('--mode',choices=('passive','fixed','sweep'),default='passive',help='passive: stay connected; fixed/sweep: dedicated monitor interface required')
    p.add_argument('--bins',type=int,choices=(128,256),default=128)
    p.add_argument('--interval',type=float,help='Seconds between passive scans or complete dedicated sweeps (default 2 passive, 0 dedicated)')
    p.add_argument('--dwell',type=float,help='Seconds per tuned channel in sweep mode (default 0.5)')
    p.add_argument('--width',type=int,choices=(20,40,80),help='Dedicated mode channel width in MHz (default 20)')
    p.add_argument('--fft-window',type=float,help='Host-time aggregation seconds per dedicated waterfall row (fixed default 0.1; sweep default dwell)')
    p.add_argument('--grid-step',type=float,default=GRID_STEP,help='Display frequency grid in MHz (default 0.5)')
    p.add_argument('--view-range',type=frequency_range,metavar='LOW:HIGH',help='Display-only frequency bounds in MHz')
    p.add_argument('--refresh',type=float,default=2,help='Browser polling interval in seconds (default 2)')
    p.add_argument('--history',type=int,default=120,help='Retained waterfall rows (default 120)')
    p.add_argument('--port',type=int,default=8766)
    p.add_argument('--demo',action='store_true'); p.add_argument('--replay',type=Path,help='Show a saved capture as one aggregated row')
    p.add_argument('--record-dir',type=Path,help='Save binary FFT capture and WLAN metadata per row (can use substantial disk space)')
    args=p.parse_args()
    if args.demo and args.replay: p.error('choose demo or replay')
    if args.replay and args.mode!='passive': p.error('replay is independent of dedicated capture modes')
    dedicated=args.mode!='passive'
    if not dedicated and any(x is not None for x in (args.width,args.dwell,args.fft_window)):
        p.error('--width, --dwell and --fft-window require --mode fixed or sweep (dwell is sweep only)')
    if args.mode!='sweep' and args.dwell is not None: p.error('--dwell is for sweep mode only; use --fft-window in fixed mode')
    args.interval=args.interval if args.interval is not None else (0 if dedicated else 2)
    args.width=args.width or 20
    args.dwell=args.dwell if args.dwell is not None else .5
    window=args.fft_window if args.fft_window is not None else (.1 if args.mode=='fixed' else args.dwell)
    for name,value,lo,hi in [('interval',args.interval,0,3600),('dwell',args.dwell,.05,60),('fft-window',window,.05,60),('grid-step',args.grid_step,.05,10),('refresh',args.refresh,.1,60)]:
        if not math.isfinite(value) or not lo<=value<=hi: p.error(f'--{name} must be between {lo} and {hi}')
    if args.mode=='fixed' and args.interval!=0: p.error('fixed mode captures continuously; --interval must be 0')
    if args.mode=='sweep' and window>args.dwell: p.error('--fft-window must be <= --dwell in sweep mode')
    if not 1<=args.history<=3000 or not 1<=args.port<=65535: p.error('history must be 1..3000; port 1..65535')
    source='demo' if args.demo else 'replay' if args.replay else 'live'
    original_bins=None; base=None
    if source=='live':
        if os.geteuid()!=0: p.error('live mode needs sudo for debugfs and iw')
        try:
            phy,supported=available(args.interface); base=Path('/sys/kernel/debug/ieee80211')/phy/'ath10k'
            if not (base/'spectral_scan0').exists(): p.error(f'No spectral relay at {base}')
            original_bins=(base/'spectral_bins').read_text().strip()
            if dedicated:
                info=run_iw('dev',args.interface,'info')
                if not re.search(r'^\s*type\s+monitor\s*$',info,re.M): p.error('Dedicated mode requires an UP monitor interface. Disconnect Wi-Fi and configure it manually first.')
                flags=int((Path('/sys/class/net')/args.interface/'flags').read_text().strip(),16)
                if not flags&1: p.error('Monitor interface is down; run sudo ip link set INTERFACE up')
                devs=run_iw('dev')
                section=re.search(r'^phy#'+re.escape(phy[3:])+r'\s*\n(.*?)(?=^phy#|\Z)',devs,re.M|re.S)
                if section and re.search(r'^\s*ssid\s+.+$',section.group(1),re.M):
                    p.error('Another interface on this radio is associated with Wi-Fi. Disconnect it before dedicated capture.')
            if not supported: p.error(f'No enabled 5 GHz frequencies discovered. Check: iw phy {phy} info')
        except (OSError,RuntimeError,subprocess.SubprocessError) as e: p.error(str(e))
    else: supported=DEMO_FREQS
    try:
        if args.freqs: freqs=sorted(set(map(int,args.freqs.split(','))))
        elif args.freq_range: freqs=[f for f in supported if args.freq_range[0]<=f<=args.freq_range[1]]
        elif args.mode=='fixed': p.error('fixed mode needs exactly one --freqs frequency or a range selecting one primary frequency')
        elif source=='demo': freqs=[5500,5640,5765]
        else: freqs=supported
    except ValueError: p.error('--freqs must be comma-separated integer frequencies in MHz')
    if not freqs or any(f<4900 or f>5900 for f in freqs): p.error('no valid 5 GHz frequencies selected')
    if source=='live' and set(freqs)-set(supported): p.error('disabled or unsupported frequencies: '+str(sorted(set(freqs)-set(supported))))
    if args.mode=='fixed' and len(freqs)!=1: p.error('fixed mode requires exactly one primary frequency')
    try: plan=tune_plan(freqs,args.width,set(supported)) if dedicated else []
    except ValueError as e: p.error(str(e))
    if dedicated:
        low=min(c-w/2 for _,c,w in plan)-2; high=max(c+w/2 for _,c,w in plan)+2
    else:
        low=min(5150,min(freqs)-20); high=max(5350,max(freqs)+20)
    if source=='replay': low,high=5150,5870
    if args.view_range: low,high=args.view_range
    # Grid includes low and points at exact step spacing; snap upper end outward by < one step.
    points=math.ceil((high-low)/args.grid_step-1e-9)+1
    high=round(low+(points-1)*args.grid_step,9)
    if points*args.history>6_000_000: p.error('grid x history exceeds 6 million cells; narrow --view-range, increase --grid-step or reduce --history')
    mode=f'{source} / {args.mode}' if source!='replay' else 'replay'
    print('Selected primary frequencies (MHz): '+', '.join(map(str,freqs)),flush=True)
    if dedicated:
        print('Tuning plan (primary, center, width MHz): '+str(plan),flush=True)
        print('Dedicated mode: WLAN discovery unavailable; FFT windows use host receipt time.',flush=True)
    print(f'Display {low:g}–{high:g} MHz; grid {args.grid_step:g} MHz; refresh {args.refresh:g}s',flush=True)
    history=collections.deque(maxlen=args.history); status=['Starting']; seq=0; session=str(time.time_ns())
    if args.record_dir: args.record_dir.mkdir(parents=True,exist_ok=True)
    def publish(data,networks,expected=None,timestamp=None,primary=None):
        nonlocal seq
        mean,peak,counts=summarize(data,low,high,args.grid_step,expected)
        ts=timestamp if timestamp is not None else time.time()
        if args.record_dir and source!='replay':
            path=args.record_dir/f'{time.time_ns()}.bin'; path.write_bytes(data)
            path.with_suffix('.wlan.json').write_text(json.dumps(networks))
            path.with_suffix('.meta.json').write_text(json.dumps(dict(time=ts,expected=expected,primary=primary,mode=mode)))
        with LOCK:
            seq+=1
            history.append(dict(seq=seq,time=ts,mean=mean,peak=peak,counts=counts,networks=networks,primary=primary))
            status[0]=f'{sum(x["count"] for x in counts):,} FFT samples; {len(counts)} sampled center/width combinations' if counts else 'No usable FFT samples this row (not proof of quiet RF)'
            if primary is not None: status[0]+=f' | tuned primary {primary} MHz'
    def demo_data(items,sweep):
        parts=[]
        for center,width in items:
            for _ in range(25):
                hot=center==items[(sweep//8)%len(items)][0]
                k=args.bins; arr=bytes(min(255,random.randint(1,8)+(int(65*math.exp(-((i-k/2)/(k*.09))**2)) if hot else 0)) for i in range(k))
                payload=HEADER.pack(round(width*1.1),center,0,-98,80,0,0,0,0,45 if hot else 12,0,0,0)+arr
                parts.append(TLV.pack(3,len(payload))+payload)
        return b''.join(parts)
    def demo_networks(sweep):
        def net(ssid,bssid,primary,center,width,signal):
            return dict(ssid=ssid,bssid=bssid,frequency=primary,signal=signal,width=f'{width} MHz',spans=[[center-width/2,center+width/2]],width_known=True,fresh=True,age_ms=25)
        result=[net('Demo home','02:00:00:00:00:01',5200,5210,80,'-60 dBm'),net('Demo neighbor','02:00:00:00:00:02',5500 if sweep%24<12 else 5640,5530 if sweep%24<12 else 5650,80 if sweep%24<12 else 40,'-58 dBm'),net('(hidden)','06:00:00:00:00:01',5200,5210,80,'-62 dBm')]
        if sweep%16<10 and sweep%7!=4: result.append(net('Demo overlapping','02:00:00:00:00:03',5520,5510,40,'-73 dBm'))
        if sweep%20<17: result.append(net('Demo weak','02:00:00:00:00:04',5280,5290,80,'-82 dBm'))
        return result
    def worker():
        try:
            if source=='replay':
                sidecar=args.replay.with_suffix('.wlan.json'); meta=args.replay.with_suffix('.meta.json')
                m=json.loads(meta.read_text()) if meta.exists() else {}
                publish(args.replay.read_bytes(),json.loads(sidecar.read_text()) if sidecar.exists() else [],m.get('expected'),m.get('time'),m.get('primary')); return
            if dedicated and source=='live':
                while not STOP.is_set():
                    try:
                        for measurement in dedicated_windows(args.interface,base,plan,args,window): publish(*measurement)
                    except Exception as e:
                        with LOCK: status[0]=f'Dedicated capture failed: {e}; retrying in 2s'
                        print(status[0],flush=True); STOP.wait(2)
                return
            sweep=0
            while not STOP.is_set():
                try:
                    if source=='demo' and dedicated:
                        for primary,center,width in plan:
                            remaining=window if args.mode=='fixed' else args.dwell
                            while remaining>1e-6 and not STOP.is_set():
                                elapsed=min(remaining,window)
                                if STOP.wait(elapsed): break
                                publish(demo_data([(center,width)],sweep),[],(center,width),primary=primary)
                                remaining-=elapsed
                    else:
                        if source=='demo': data,net=demo_data([(f,20) for f in freqs],sweep),demo_networks(sweep)
                        else:
                            k=sweep%len(freqs); order=freqs[k:]+freqs[:k]
                            data,net=capture(args.interface,base,order,args.bins)
                        publish(data,net)
                    sweep+=1
                except Exception as e:
                    with LOCK: status[0]=f'Scan error: {e}; retrying'
                    print(status[0],flush=True); STOP.wait(1)
                STOP.wait(args.interval if dedicated or source=='live' else max(.05,args.interval))
        except Exception as e:
            with LOCK: status[0]=f'Capture failed: {e}'
            print(status[0],flush=True)
        finally:
            if base:
                try:
                    (base/'spectral_scan_ctl').write_text('disable\n')
                    (base/'spectral_bins').write_text(original_bins+'\n')
                except OSError as e: print('Cleanup error:',e,flush=True)
    html=HTML.replace('__REFRESH_MS__',str(round(args.refresh*1000))).encode()
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            url=urlsplit(self.path)
            if url.path=='/': body=html; typ='text/html; charset=utf-8'
            elif url.path=='/state':
                try: after=int(parse_qs(url.query).get('after',['0'])[0])
                except ValueError: self.send_error(400); return
                with LOCK:
                    rows=list(history); first=rows[0]['seq'] if rows else 0
                    reset=parse_qs(url.query).get('session',[''])[0]!=session or after>seq or (first and after<first-1)
                    payload=dict(rows=rows if reset else [r for r in rows if r['seq']>after],status=status[0],mode=mode,low=low,high=high,step=args.grid_step,first_seq=first,history=args.history,session=session,reset=bool(reset),scan_freqs=freqs,wlan_available=not dedicated,fft_window=window if dedicated else None)
                body=json.dumps(payload,separators=(',',':'),allow_nan=False).encode(); typ='application/json'
            else: self.send_error(404); return
            self.send_response(200); self.send_header('Content-Type',typ); self.send_header('Content-Length',str(len(body))); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(body)
        def log_message(self,*a): pass
    server=http.server.ThreadingHTTPServer(('127.0.0.1',args.port),Handler); server.timeout=.25
    def stop(*_): STOP.set()
    signal.signal(signal.SIGTERM,stop); signal.signal(signal.SIGINT,stop)
    t=threading.Thread(target=worker,daemon=True); t.start()
    print(f'Open http://localhost:{args.port} ({mode}); Ctrl+C to stop',flush=True)
    try:
        while not STOP.is_set(): server.handle_request()
    finally:
        STOP.set(); server.server_close(); t.join(timeout=35)

if __name__=='__main__': main()
