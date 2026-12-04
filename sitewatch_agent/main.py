import platform
import os, time, threading, requests, base64, socket, uuid, sys, concurrent.futures
from datetime import datetime, timezone
from . import __version__
from .checks import run_device, capture_snapshot
from .rtsp_confirmation import confirmation_delay
from .storage import Storage
from .discovery import scan_network
from .onvif import probe_onvif
from .snmp import run_snmp_walk
from .remote_tunnel import remote_tunnel_loop
from .nvr_streams import nvr_stream_loop
from .beta_features import plugin_capabilities, resolve_ai_detection_beta
from .ai_model_manager import ensure_managed_model, ensure_wildlife_model

SERVER = os.environ["SITEWATCH_SERVER_URL"].rstrip("/")
TOKEN = os.environ["SITEWATCH_AGENT_TOKEN"]
DB_PATH = os.getenv("SITEWATCH_DB", "/data/queue.db")
SNAPSHOT_INTERVAL = int(os.getenv("SITEWATCH_SNAPSHOT_INTERVAL_SECONDS", "300"))
DISCOVERY_INTERVAL = int(os.getenv("SITEWATCH_DISCOVERY_INTERVAL_SECONDS", "900"))
MONITOR_WORKERS = max(2, min(32, int(os.getenv("SITEWATCH_MONITOR_WORKERS", "8"))))
SNAPSHOT_WORKERS = max(1, min(4, int(os.getenv("SITEWATCH_SNAPSHOT_WORKERS", "2"))))
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}

storage = Storage(DB_PATH)
config = {"devices": [], "defaults": {"heartbeatSeconds": 30, "configRefreshSeconds": 120}}
next_due = {}; last_snapshot = {}; preview_last_sent = {}; last_discovery_request = None
started_workers = set(); worker_start_lock = threading.Lock()
INSTANCE_ID = uuid.uuid4().hex[:8]
LOCK_FILE = os.getenv("SITEWATCH_LOCK_FILE", "/data/sitewatch-agent.lock")

def start_worker(name, target):
    with worker_start_lock:
        if name in started_workers:
            print(f"[startup] worker {name} already started; skipping duplicate", flush=True); return
        started_workers.add(name)
    threading.Thread(target=target, name=f"sitewatch-{name}", daemon=True).start()
    print(f"[startup] worker {name} started", flush=True)

def acquire_single_instance_lock():
    os.makedirs(os.path.dirname(LOCK_FILE) or ".", exist_ok=True)
    handle = open(LOCK_FILE, "a+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0: handle.write("\0"); handle.flush()
            handle.seek(0)
            try: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                handle.seek(1); owner = handle.read().strip("\0\r\n ")
                print(f"[startup] another NodeVyu agent already owns {LOCK_FILE}: {owner or 'unknown owner'}", flush=True)
                handle.close(); sys.exit(2)
        else:
            import fcntl
            try: fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.seek(0); owner = handle.read().strip("\0\r\n ")
                print(f"[startup] another NodeVyu agent already owns {LOCK_FILE}: {owner or 'unknown owner'}", flush=True)
                handle.close(); sys.exit(2)
        handle.seek(1 if os.name == "nt" else 0); handle.truncate()
        handle.write(f"instance={INSTANCE_ID} pid={os.getpid()} host={socket.gethostname()} started={datetime.now(timezone.utc).isoformat()}\n"); handle.flush()
        return handle
    except SystemExit: raise
    except Exception as exc:
        try: handle.close()
        except Exception: pass
        raise RuntimeError(f"Unable to acquire NodeVyu single-instance lock: {exc}") from exc

def api(method, path, **kwargs): return requests.request(method, SERVER + path, headers=HEADERS, timeout=20, **kwargs)

def fetch_config():
    global config, last_discovery_request
    r = api("GET", "/api/agent/config"); r.raise_for_status()
    previous_request = config.get("discoveryRequestedAt"); config = r.json()
    for d in config.get("devices", []): next_due.setdefault(d["id"], 0)
    current_request = config.get("discoveryRequestedAt")
    if current_request and current_request != previous_request and current_request != last_discovery_request: print(f"[discovery] manual refresh requested at {current_request}", flush=True)
    ai_enabled, ai_source = resolve_ai_detection_beta(config)
    print(f"[config] version={config.get('configVersion')} devices={len(config.get('devices', []))} ai_detection_beta={'enabled' if ai_enabled else 'disabled'} source={ai_source}", flush=True)

def ai_model_provision_loop():
    time.sleep(2)
    last_enabled = None
    last_ready = None
    while True:
        try:
            enabled, source = resolve_ai_detection_beta(config)
            if enabled:
                if last_enabled is not True:
                    print(f"[ai-model] beta enabled source={source}; checking managed model", flush=True)
                status = ensure_managed_model()
                wildlife_status = ensure_wildlife_model()
                ready = bool(status.get("present") and status.get("managed") and status.get("verified") is not False and wildlife_status.get("present") and wildlife_status.get("verified") is not False)
                if ready and last_ready is not True:
                    print(f"[ai-model] models ready general={status.get('version')} wildlife={wildlife_status.get('version')}", flush=True)
                last_ready = ready
            else:
                last_ready = None
            last_enabled = enabled
        except Exception as e:
            print(f"[ai-model] worker error: {e}", flush=True)
        time.sleep(60)

def heartbeat():
    while True:
        try:
            capabilities = plugin_capabilities(config)
            capabilities["platform"] = {"os": "windows" if os.name == "nt" else "linux", "system": platform.system(), "release": platform.release(), "machine": platform.machine()}
            r = api("POST", "/api/agent/heartbeat", json={"version": __version__, "capabilities": capabilities})
            if r.ok: fetch_config()
            else: print(f"[heartbeat] HTTP {r.status_code}", flush=True)
        except Exception as e: print(f"[heartbeat] {e}", flush=True)
        time.sleep(int(config.get("defaults", {}).get("heartbeatSeconds", 30)))

def flush_queue():
    batch = storage.batches(25)
    if not batch: return
    ids=[x[0] for x in batch]; results=[x[1] for x in batch]
    r=api("POST","/api/agent/results",json={"results":results,"version":__version__}); r.raise_for_status(); storage.delete(ids)
    response=r.json()
    confirmations=response.get("confirmations") or {}
    confirmation_delays=response.get("confirmationDelays") or {}
    devices={d["id"]:d for d in config.get("devices",[])}
    for device_id,pending in confirmations.items():
        device=devices.get(device_id)
        if device is None:continue
        delay=confirmation_delay(device, confirmation_delays.get(device_id)) if pending is True else max(5,int(device.get("checkIntervalSeconds",60)))
        if delay is not None:next_due[device_id]=time.time()+delay
    print(f"[upload] sent {len(ids)} results", flush=True)

def upload_snapshot(device,result):
    try:
        snapshot=capture_snapshot(device)
        if not snapshot:return
        jpeg=snapshot["jpeg"]
        payload={"deviceId":device["id"],"capturedAt":datetime.now(timezone.utc).isoformat(),"contentType":"image/jpeg","imageBase64":base64.b64encode(jpeg).decode("ascii"),"width":snapshot.get("width"),"height":snapshot.get("height")}
        r=api("POST","/api/agent/snapshot",json=payload);r.raise_for_status();print(f"[snapshot] {device['name']}: uploaded {len(jpeg)//1024} KB JPEG",flush=True)
    except Exception as e:print(f"[snapshot] {device['name']}: {e}",flush=True)

def snapshot_is_eligible(device,result,now):
    if device.get("type")!="camera" or not result.get("overallOk"):return False
    rr=next((c for c in result.get("checks",[]) if c.get("type")=="rtsp"),None)
    return bool(rr and rr.get("ok") and now-last_snapshot.get(device["id"],0)>=SNAPSHOT_INTERVAL)

def preview_loop():
    time.sleep(3)
    while True:
        try:
            r=api("GET","/api/agent/previews")
            if not r.ok:
                if r.status_code!=404:print(f"[preview] server HTTP {r.status_code}: {r.text[:300]}",flush=True)
                time.sleep(2);continue
            sessions=r.json().get("sessions",[]);now=time.time()
            for session in sessions:
                sid=session.get("id")
                if not sid or now-preview_last_sent.get(sid,0)<2:continue
                device={"id":f"preview-{sid}","name":f"Preview {session.get('host')}","type":"camera","host":session.get("host"),"timeoutSeconds":8,"checks":[{"type":"rtsp","url":session.get("url"),"username":session.get("username"),"password":session.get("password")}]} 
                try:
                    snapshot=capture_snapshot(device)
                    if not snapshot:raise RuntimeError("No preview frame returned")
                    jpeg=snapshot["jpeg"];post=api("POST","/api/agent/previews",json={"sessionId":sid,"contentType":"image/jpeg","imageBase64":base64.b64encode(jpeg).decode("ascii"),"width":snapshot.get("width"),"height":snapshot.get("height")});post.raise_for_status();preview_last_sent[sid]=time.time();print(f"[preview] {session.get('host')}: sent {len(jpeg)//1024} KB frame",flush=True)
                except Exception as e:
                    print(f"[preview] {session.get('host')}: {e}",flush=True)
                    try:api("POST","/api/agent/previews",json={"sessionId":sid,"error":str(e)})
                    except Exception:pass
                    preview_last_sent[sid]=time.time()
        except Exception as e:print(f"[preview] poll error: {e}",flush=True)
        time.sleep(1)

def run_discovery(reason="scheduled"):
    global last_discovery_request
    networks,devices,elapsed=scan_network();network_text=", ".join(str(n) for n in networks)
    print(f"[discovery] {reason}: scanned {network_text} in {elapsed:.1f}s; found {len(devices)} candidates",flush=True)
    r=api("POST","/api/agent/discovery",json={"devices":devices,"network":network_text,"networks":[str(n) for n in networks],"version":__version__})
    if not r.ok:print(f"[discovery] server HTTP {r.status_code}: {r.text[:300]}",flush=True);return False
    print(f"[discovery] reported {r.json().get('accepted',0)} candidates",flush=True)
    if reason=="manual":last_discovery_request=config.get("discoveryRequestedAt")
    return True

def discovery_loop():
    time.sleep(10);last_scheduled=0.0
    while True:
        try:
            now=time.time();request_id=config.get("discoveryRequestedAt")
            if request_id and request_id!=last_discovery_request:
                run_discovery("manual")
                if request_id!=last_discovery_request:time.sleep(10)
            if now-last_scheduled>=max(60,DISCOVERY_INTERVAL):
                if run_discovery("scheduled"):last_scheduled=time.time()
        except Exception as e:print(f"[discovery] {e}",flush=True)
        time.sleep(2)

def monitor_retry_loop():
    time.sleep(5)
    while True:
        try:
            r=api("GET","/api/agent/retries")
            if not r.ok:
                if r.status_code!=404:print(f"[retry] server HTTP {r.status_code}: {r.text[:300]}",flush=True)
                time.sleep(3);continue
            retry=r.json().get("retry")
            if not retry:time.sleep(2);continue
            rid=retry.get("id");device=retry.get("device")
            if not rid or not device:time.sleep(2);continue
            print(f"[retry] {device.get('name')}: running requested monitor check",flush=True)
            try:
                result=run_device(device);result["manualRetry"]=True;post=api("POST","/api/agent/retries",json={"retryId":rid,"result":result});post.raise_for_status();print(f"[retry] {device.get('name')}: {'PASS' if result.get('overallOk') else 'FAIL'} - {result.get('message')}",flush=True)
            except Exception as e:print(f"[retry] {device.get('name')}: ERROR - {e}",flush=True)
        except Exception as e:print(f"[retry] poll error: {e}",flush=True)
        time.sleep(2)

def onvif_loop():
    time.sleep(4)
    while True:
        try:
            r=api("GET","/api/agent/onvif")
            if not r.ok:
                if r.status_code!=404:print(f"[onvif] server HTTP {r.status_code}: {r.text[:300]}",flush=True)
                time.sleep(3);continue
            body=r.json() if r.content else {};probe=body.get("probe") or body.get("request") or body.get("job")
            if probe is None and isinstance(body,dict) and (body.get("id") or body.get("probeId")):probe=body
            if not probe:time.sleep(2);continue
            pid=probe.get("id") or probe.get("probeId");host=probe.get("host") or probe.get("ip") or probe.get("cameraIp") or probe.get("camera_ip");port=int(probe.get("port") or probe.get("onvifPort") or probe.get("onvif_port") or 8000);credentials=probe.get("credentials") if isinstance(probe.get("credentials"),dict) else {};username=probe.get("username") or credentials.get("username");password=probe.get("password") if "password" in probe else credentials.get("password")
            if not pid or not host:print("[onvif] received malformed probe without id/host",flush=True);time.sleep(2);continue
            print(f"[onvif] {host}:{port}: probing device service",flush=True);outcome=probe_onvif(str(host),port,username,password);status=outcome.get("status","error");message=outcome.get("message") or status;report={"probeId":pid,"status":status,"message":message,"result":outcome.get("result"),"completedAt":datetime.now(timezone.utc).isoformat(),"version":__version__};api("POST","/api/agent/onvif",json=report).raise_for_status();print(f"[onvif] {host}:{port}: {status} - {message}",flush=True)
        except Exception as e:print(f"[onvif] worker error: {e}",flush=True)
        time.sleep(2)

def snmp_monitoring_enabled():
    for device in config.get("devices", []):
        for check in device.get("checks", []):
            if str(check.get("type") or "").lower() == "snmp":
                return True
    return False

def snmp_walk_loop():
    time.sleep(4)
    last_enabled = None
    while True:
        enabled = snmp_monitoring_enabled()
        if not enabled:
            if last_enabled is not False:
                print("[snmp] no SNMP monitoring configured; worker idle", flush=True)
            last_enabled = False
            time.sleep(10)
            continue
        if last_enabled is not True:
            print("[snmp] SNMP monitoring configured; polling enabled", flush=True)
        last_enabled = True
        try:
            r=api("GET","/api/agent/snmp-walk")
            if not r.ok:
                if r.status_code!=404:print(f"[snmp] server HTTP {r.status_code}: {r.text[:300]}",flush=True)
                time.sleep(3);continue
            walk=(r.json() if r.content else {}).get("walk")
            if not walk:time.sleep(2);continue
            wid=walk.get("id");host=walk.get("host");community=walk.get("community")
            if not wid or not host or community is None:
                print("[snmp] malformed walk request",flush=True);time.sleep(2);continue
            root_oid=str(walk.get("root_oid") or "1.3.6.1.2.1")
            print(f"[snmp] {host}: walking {root_oid}",flush=True)
            outcome=run_snmp_walk(host=str(host),community=str(community),root_oid=root_oid,port=int(walk.get("port") or 161),version=str(walk.get("snmp_version") or "2c"),timeout_seconds=float(walk.get("timeout_seconds") or 3),retries=int(walk.get("retries") or 1),max_rows=int(walk.get("max_rows") or 500))
            payload={"walkId":wid,"status":outcome.get("status"),"message":outcome.get("message"),"rows":outcome.get("rows") or [],"completedAt":datetime.now(timezone.utc).isoformat(),"version":__version__}
            api("POST","/api/agent/snmp-walk",json=payload).raise_for_status()
            print(f"[snmp] {host}: {outcome.get('status')} - {outcome.get('message')}",flush=True)
        except Exception as e:print(f"[snmp] worker error: {e}",flush=True)
        time.sleep(2)

def scheduled_check(device):
    try:return run_device(device)
    except Exception as e:return {"deviceId":device["id"],"deviceName":device["name"],"observedAt":datetime.now(timezone.utc).isoformat(),"overallOk":False,"latencyMs":None,"message":f"Agent check error: {e}","checks":[]}

def main():
    lock_handle=acquire_single_instance_lock()
    print(f"[startup] NodeVyu agent v{__version__} instance={INSTANCE_ID} pid={os.getpid()} host={socket.gethostname()}",flush=True)
    print(f"[startup] monitoring scheduler workers={MONITOR_WORKERS} snapshot_workers={SNAPSHOT_WORKERS}",flush=True)
    while True:
        try:fetch_config();break
        except Exception as e:print(f"[startup] waiting for server: {e}",flush=True);time.sleep(10)
    start_worker("heartbeat",heartbeat);start_worker("ai-model",ai_model_provision_loop);start_worker("discovery",discovery_loop);start_worker("preview",preview_loop);start_worker("retry",monitor_retry_loop);start_worker("onvif",onvif_loop);start_worker("snmp-walk",snmp_walk_loop);start_worker("nvr-streams",nvr_stream_loop);start_worker("remote-tunnel",lambda:remote_tunnel_loop(SERVER,TOKEN))
    monitor_pool=concurrent.futures.ThreadPoolExecutor(max_workers=MONITOR_WORKERS,thread_name_prefix="sitewatch-check");snapshot_pool=concurrent.futures.ThreadPoolExecutor(max_workers=SNAPSHOT_WORKERS,thread_name_prefix="sitewatch-snapshot");in_flight={};snapshot_in_flight={};last_config=time.time()
    while True:
        now=time.time()
        if now-last_config>=int(config.get("defaults",{}).get("configRefreshSeconds",120)):
            try:fetch_config()
            except Exception as e:print(f"[config] {e}",flush=True)
            last_config=now
        for device_id,item in list(in_flight.items()):
            future,device=item
            if not future.done():continue
            del in_flight[device_id]
            try:result=future.result()
            except Exception as e:result={"deviceId":device["id"],"deviceName":device["name"],"observedAt":datetime.now(timezone.utc).isoformat(),"overallOk":False,"latencyMs":None,"message":f"Agent check worker error: {e}","checks":[]}
            storage.enqueue(result);print(f"[check] {device['name']}: {'UP' if result['overallOk'] else 'DOWN'} - {result['message']}",flush=True)
            sf=snapshot_in_flight.get(device_id)
            if sf and sf.done():snapshot_in_flight.pop(device_id,None)
            if device_id not in snapshot_in_flight and snapshot_is_eligible(device,result,now):last_snapshot[device_id]=now;snapshot_in_flight[device_id]=snapshot_pool.submit(upload_snapshot,dict(device),result)
        for device_id,future in list(snapshot_in_flight.items()):
            if future.done():
                snapshot_in_flight.pop(device_id,None)
                try:future.result()
                except Exception as e:print(f"[snapshot] worker error for {device_id}: {e}",flush=True)
        for device in list(config.get("devices",[])):
            device_id=device["id"]
            if device_id in in_flight or now<next_due.get(device_id,0):continue
            next_due[device_id]=now+max(5,int(device.get("checkIntervalSeconds",60)));in_flight[device_id]=(monitor_pool.submit(scheduled_check,dict(device)),dict(device))
        try:flush_queue()
        except Exception as e:print(f"[upload] queued locally: {e}",flush=True)
        time.sleep(0.5)

if __name__=="__main__":main()
