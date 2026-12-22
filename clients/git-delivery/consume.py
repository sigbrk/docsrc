#!/usr/bin/env python3
"""External DocsrcDelivery/v2 → private Git consumer.

No vault access, no GPT state, no token persistence. Git credentials and
author identity are supplied by the operator's normal Git configuration.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

HEX=re.compile(r"[0-9a-f]{32}")
SHA=re.compile(r"[0-9a-f]{64}")
MIB = 1024**2
# GitHub rejects ordinary Git blobs over 100 MiB, including via SSH aliases.
DEFAULT_MAX_ARTIFACT_MIB = 100
DEFAULT_MAX_EVENT_MIB = 512
DEFAULT_POLL_INTERVAL=5
IDLE_HEARTBEAT_SECONDS=60


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


class RetryableError(RuntimeError):
    """Operational failure; retry only after rechecking the pinned destination."""


class DeliverySizeError(RuntimeError):
    """A verified manifest exceeds this consumer's configured byte budget."""


def positive_mib(value: str) -> int:
    try:
        size = int(value)
    except ValueError:
        size = 0
    if size < 1:
        raise argparse.ArgumentTypeError("enter a positive whole number of MiB")
    return size


def report(message):
    print(datetime.now().astimezone().isoformat(timespec="seconds")+" "+message,file=sys.stderr,flush=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise RuntimeError("redirect refused")


class Client:
    def __init__(self,origin,installation,collection,subscription,token,*,
                 max_artifact_mib=DEFAULT_MAX_ARTIFACT_MIB,max_event_mib=DEFAULT_MAX_EVENT_MIB):
        parsed=urlsplit(origin)
        try:
            port=parsed.port
        except ValueError:
            raise ValueError("invalid port in --docsrc; use an HTTP origin such as http://127.0.0.1:8766") from None
        try:
            ip=ipaddress.ip_address(parsed.hostname)
        except ValueError:
            ip=None
        if (parsed.scheme!="http" or port==0 or parsed.username or parsed.password or parsed.path not in ("","/")
                or parsed.query or parsed.fragment or
                not (parsed.hostname=="localhost" or ip and (ip.is_loopback or ip.version==4 and ip.is_private))):
            raise ValueError("pin a trusted Docsrc localhost/private LAN HTTP origin")
        if not HEX.fullmatch(installation) or not HEX.fullmatch(subscription):
            raise ValueError("invalid pinned identity")
        self.base=origin.rstrip("/")+"/api/v2/delivery/"+subscription
        self.installation=installation
        self.collection=collection
        self.subscription=subscription
        self.max_artifact_bytes = max_artifact_mib * MIB
        self.max_event_bytes = max_event_mib * MIB
        self.headers={"X-Docsrc-Client":"1","X-Docsrc-Installation":installation}
        if token:
            self.headers["Authorization"]="Bearer "+token
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())

    def get(self,path,body=None,lease=None,limit=1024**2):
        headers=dict(self.headers)
        if body is not None:
            headers["Content-Type"]="application/json"
        if lease:
            headers["X-Docsrc-Lease"]=lease
        request=urllib.request.Request(self.base+path, None if body is None else canonical(body),headers)
        try:
            with self.opener.open(request,timeout=45) as response:
                data=response.read(limit+1)
        except HTTPError as exc:
            code=exc.code
            exc.close()
            if code in (401,403):
                raise RuntimeError(f"Docsrc authorization rejected (HTTP {code}); check the subscription and consumer token.") from None
            if code in (429,500,502,503,504) or code==409 and path!="/capabilities":
                raise RetryableError(f"Docsrc request did not complete (HTTP {code}); rechecking the subscription.") from None
            raise RuntimeError(f"Docsrc request rejected (HTTP {code}); check the configured endpoint and subscription.") from None
        except (URLError,TimeoutError,ConnectionError,http.client.HTTPException):
            raise RetryableError("Docsrc connection unavailable or interrupted; check the service and endpoint.") from None
        if len(data)>limit:
            raise RuntimeError("bounded response exceeded")
        return data

    def json(self,path,body=None):
        return json.loads(self.get(path,body))

    def pull(self):
        cap=self.json("/capabilities")
        expected={"schema":"DocsrcDelivery/v2","profile":"admitted-artifacts/v2","installation_id":self.installation,
                  "collection":self.collection,"subscription_id":self.subscription}
        if any(cap.get(key)!=value for key,value in expected.items()):
            raise RuntimeError("unexpected delivery capability or identity")
        if cap.get("state")=="paused":
            return {"schema":expected["schema"],"event":None,"paused":True,"next_due_at":None}
        if cap.get("state")!="active":
            raise RuntimeError("subscription is not active or paused")
        value=self.json("/pull",{})
        if value.get("schema")!=expected["schema"]:
            raise RuntimeError("delivery schema changed")
        return value

    def artifacts(self,lease):
        event=lease["event"]
        if event["collection"]!=self.collection or not HEX.fullmatch(event["id"]) or not HEX.fullmatch(event["origin_installation"]):
            raise RuntimeError("invalid event identity")
        if digest(canonical({k:v for k,v in event.items() if k!="event_digest"}))!=event["event_digest"]:
            raise RuntimeError("invalid event digest")
        if not HEX.fullmatch(lease["lease_id"]):
            raise RuntimeError("invalid lease identity")
        manifest=lease["artifacts"]
        if event["kind"] not in ("accepted","withdraw","delete"):
            raise RuntimeError("unknown event kind")
        files={}
        if event["kind"]=="accepted":
            if digest(canonical(manifest))!=event["manifest_digest"] or not 1<=len(manifest)<=4096:
                raise RuntimeError("invalid artifact manifest")
            total = 0
            oversized = None
            for index,item in enumerate(manifest):
                size, checksum = item.get("size"), item.get("sha256")
                if type(size) is not int or size < 0:
                    raise RuntimeError(f"event {event['id']} artifact {index + 1} has an invalid size in its manifest")
                if not isinstance(checksum, str) or not SHA.fullmatch(checksum):
                    raise RuntimeError(f"event {event['id']} artifact {index + 1} has an invalid SHA-256 in its manifest")
                if size > self.max_artifact_bytes and oversized is None:
                    oversized = index, size
                total += size
            if oversized is not None:
                index, size = oversized
                remedy = (
                    " Update the Docsrc service and pull a fresh offer so oversized videos stay in private custody."
                    if manifest[index]["media_type"].startswith("video/")
                    else " Adjust --max-artifact-mib only if the destination supports larger files."
                )
                raise DeliverySizeError(
                    f"Event {event['id']} artifact {index + 1} is {size / MIB:.1f} MiB "
                    f"({size} bytes). The Git consumer file limit is {self.max_artifact_bytes // MIB} MiB."
                    + remedy
                )
            if total > self.max_event_bytes:
                raise DeliverySizeError(
                    f"Event {event['id']} totals {total / MIB:.1f} MiB "
                    f"({total} bytes). The Git consumer event limit is {self.max_event_bytes // MIB} MiB. "
                    "Set --max-event-mib if the host can handle the larger download."
                )
            for index,item in enumerate(manifest):
                size = item["size"]
                data=self.get("/events/"+event["id"]+"/artifacts/"+str(index),lease=lease["lease_id"],limit=size)
                if len(data)!=size or digest(data)!=item["sha256"]:
                    raise RuntimeError(f"event {event['id']} artifact {index + 1} byte verification failed")
                role_name=(item["role"],item["name"])
                if role_name==("markdown","document.md"):
                    path="document.md"
                elif role_name==("user_context","user-context.md"):
                    if item["media_type"]!="text/markdown":
                        raise RuntimeError("invalid user context media type")
                    path="user-context.md"
                else:
                    path="assets/"+item["sha256"]
                if path in files and files[path]!=data:
                    raise RuntimeError("conflicting artifact path")
                files[path]=data
            if "document.md" not in files:
                raise RuntimeError("missing Markdown")
            files["manifest.json"]=canonical(manifest)
        elif manifest or not HEX.fullmatch(event.get("accepted_event_id") or ""):
            raise RuntimeError("invalid revocation")
        files["event.json"]=canonical(event)
        return files

    def ack(self,lease):
        event=lease["event"]
        ack=uuid5(NAMESPACE_URL,"docsrc:"+self.subscription+":"+event["origin_installation"]+":"+event["id"]).hex
        result=self.json("/events/"+event["id"]+"/ack",{"lease_id":lease["lease_id"],"ack_id":ack,
                         "event_digest":event["event_digest"],"manifest_digest":event["manifest_digest"]})
        if result.get("status")!="acked" or result.get("ack_id")!=ack:
            raise RuntimeError("acknowledgment not confirmed")


class Repository:
    """Build commits with a temporary index: never touch a worktree/vault."""
    def __init__(self,directory,remote_url,branch):
        self.directory=Path(directory).resolve(strict=True)
        self.branch=branch
        self.ref="refs/heads/"+branch
        self.remote=remote_url
        self.git("check-ref-format",self.ref)
        self.verify_destination()

    def verify_destination(self):
        # Revalidate on every remote operation: a long-lived consumer must
        # never silently follow a changed origin or an additional push URL.
        if self.git("remote","get-url","--all","origin").decode().splitlines()!=[self.remote]:
            raise RuntimeError("Git remote identity differs from configured destination")
        if self.git("remote","get-url","--push","--all","origin").decode().splitlines()!=[self.remote]:
            raise RuntimeError("Git push origin differs from configured destination")

    def git(self,*args,data=None,env=None,check=True):
        command=["git","-C",str(self.directory),*args]
        settings=dict(os.environ, GIT_TERMINAL_PROMPT="0")
        if env:
            settings.update(env)
        try:
            result=subprocess.run(command,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=settings,timeout=90)
        except subprocess.TimeoutExpired:
            if args[0] in ("fetch","push"):
                raise RetryableError("Git "+args[0]+" timed out; remote commit not yet confirmed.") from None
            raise RuntimeError("Git operation timed out: "+args[0]) from None
        if check and result.returncode:
            raise RuntimeError("Git operation failed: "+args[0])
        return result.stdout if check else result

    def fetch(self):
        self.verify_destination()
        if self.git("fetch","--no-tags","--no-recurse-submodules","origin",self.ref,check=False).returncode:
            raise RetryableError("Git fetch failed; check the configured remote branch, connectivity and Git credentials.")
        head=self.git("rev-parse","FETCH_HEAD").decode().strip()
        if not re.fullmatch(r"[0-9a-f]{40,64}",head):
            raise RuntimeError("invalid fetched commit")
        return head

    def paths(self,head,prefix):
        return [p.decode() for p in self.git("ls-tree","-r","--name-only","-z",head,"--",prefix).split(b"\0") if p]

    def verify(self,head,files,removed):
        prefix="/".join(next(iter(files)).split("/")[:2])+"/"
        if set(self.paths(head,prefix))!=set(files):
            return False
        for path,data in files.items():
            blob=self.git("show",head+":"+path,check=False)
            if blob.returncode or blob.stdout!=data:
                return False
        return not any(self.paths(head,path) for path in removed)

    def publish(self,event,files):
        prefix="events/"+event["id"]+"/"
        files={prefix+path:data for path,data in files.items()}
        removed=["events/"+event["accepted_event_id"]+"/"] if event["kind"]!="accepted" else []
        head=self.fetch()
        # An uncertain previous push can already have committed the same
        # content. Do not duplicate the event or rewrite history.
        if self.verify(head,files,removed):
            return head
        if self.paths(head,prefix):
            raise RuntimeError("existing Git event differs from immutable delivery")
        with tempfile.TemporaryDirectory(prefix="docsrc-git-index-") as tmp:
            env={"GIT_INDEX_FILE":str(Path(tmp)/"index")}
            self.git("read-tree",head,env=env)
            for old in removed:
                for path in self.paths(head,old):
                    self.git("update-index","--force-remove","--",path,env=env)
            for path,data in sorted(files.items()):
                oid=self.git("hash-object","-w","--stdin",data=data).decode().strip()
                self.git("update-index","--add","--cacheinfo","100644",oid,path,env=env)
            tree=self.git("write-tree",env=env).decode().strip()
            commit=self.git("commit-tree",tree,"-p",head,"-m","Docsrc "+event["kind"]+" "+event["id"]).decode().strip()
        # Always verify the remote branch, including uncertain push outcomes.
        self.verify_destination()
        self.git("push","origin",commit+":"+self.ref,check=False)
        authoritative=self.fetch()
        if not self.verify(authoritative,files,removed):
            raise RetryableError("Delivery commit not verified on pinned branch; no ACK.")
        return authoritative


def run(client,repo,*,once=False,poll_interval=DEFAULT_POLL_INTERVAL):
    """Drain available events immediately, then poll while idle.

    Only acknowledged, remotely verified commits are printed to stdout.
    Human-readable lifecycle and error diagnostics are written to stderr.
    """
    if not once:
        report(f"Watching Docsrc; checking every {poll_interval}s while idle. Ctrl-C to stop.")
    last_idle=None
    last_report=0.0
    delay=poll_interval
    try:
        while True:
            try:
                lease=client.pull()
                if lease["event"] is None:
                    state=("paused" if lease.get("paused") else
                           "backoff" if lease.get("next_due_at") else "empty")
                    now=time.monotonic()
                    if once or state!=last_idle or now-last_report>=IDLE_HEARTBEAT_SECONDS:
                        message={"paused":"Subscription paused.","backoff":"No event due yet.","empty":"Queue empty."}[state]
                        if not once:
                            message+=(" Waiting for resume." if state=="paused" else " Waiting for new deliveries.")
                        report(message)
                        last_idle,last_report=state,now
                    delay=poll_interval
                    if once:
                        return 0
                    time.sleep(poll_interval)
                    continue
                last_idle=None
                files=client.artifacts(lease)
                event=lease["event"]
                omitted = event.get("assessment", {}).get("extensions", {}).get(
                    "delivery_media/v1", {}
                ).get("omitted_large_videos")
                if type(omitted) is int and omitted > 0:
                    video_label = "video" if omitted == 1 else "videos"
                    report(f"Event {event['id']}: Docsrc excluded {omitted} oversized {video_label}.")
                report("Publishing "+event["kind"]+" event "+event["id"]+" to Git.")
                head=repo.publish(event,files)
                client.ack(lease)
                print(json.dumps({"event_id":event["id"],"commit":head}),flush=True)
                delay=poll_interval
                if once:
                    return 0
            except RetryableError as exc:
                last_idle=None
                if once:
                    report(str(exc))
                    return 1
                report(f"{exc} Retrying in {delay}s.")
                time.sleep(delay)
                delay=min(300,2*delay)
    except KeyboardInterrupt:
        report("Stopped.")
        return 0


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--docsrc",required=True)
    p.add_argument("--installation",required=True)
    p.add_argument("--collection",required=True)
    p.add_argument("--subscription",required=True)
    p.add_argument("--repo",type=Path,required=True,help="dedicated private Git clone, not the archive")
    p.add_argument("--remote",required=True,help="exact configured private repository URL")
    p.add_argument("--branch",required=True)
    p.add_argument("--token-env",default="DOCSRC_CONSUMER_TOKEN")
    p.add_argument("--confirm-private-destination",action="store_true",required=True,
                   help="operator confirms private repository and authorization to publish")
    p.add_argument("--once",action="store_true",help="process at most one event and exit (for scheduled runs)")
    p.add_argument("--poll-interval",type=int,default=DEFAULT_POLL_INTERVAL,metavar="SECONDS",
                   help="delay when no event is ready, 1–300 seconds (default: %(default)s)")
    p.add_argument("--max-artifact-mib",type=positive_mib,default=DEFAULT_MAX_ARTIFACT_MIB,metavar="MIB",
                   help="maximum verified bytes per Git file in MiB (default: %(default)s for GitHub)")
    p.add_argument("--max-event-mib",type=positive_mib,default=DEFAULT_MAX_EVENT_MIB,metavar="MIB",
                   help="maximum verified bytes per delivery in MiB (default: %(default)s)")
    args=p.parse_args(argv)
    if not 1<=args.poll_interval<=300:
        p.error("--poll-interval must be between 1 and 300 seconds")
    try:
        client=Client(args.docsrc,args.installation,args.collection,args.subscription,os.getenv(args.token_env),
                      max_artifact_mib=args.max_artifact_mib,max_event_mib=args.max_event_mib)
        repo=Repository(args.repo,args.remote,args.branch)
        return run(client,repo,once=args.once,poll_interval=args.poll_interval)
    except KeyboardInterrupt:
        report("Stopped.")
        return 0
    except (RuntimeError,ValueError,OSError) as exc:
        report("Stopped: "+str(exc))
        return 1


if __name__=="__main__":
    raise SystemExit(main())
