#!/usr/bin/env python3
"""External DocsrcDelivery/v2 → private Git adapter (one event per call).

No vault access, no GPT state, no token persistence. Git credentials and
author identity are supplied by the operator's normal Git configuration.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.request
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

HEX=re.compile(r"[0-9a-f]{32}")
SHA=re.compile(r"[0-9a-f]{64}")
MAX_ARTIFACT=256*1024**2
MAX_EVENT=512*1024**2


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise RuntimeError("redirect refused")


class Client:
    def __init__(self,origin,installation,collection,subscription,token):
        parsed=urlsplit(origin)
        try:
            ip=ipaddress.ip_address(parsed.hostname)
        except ValueError:
            ip=None
        if (parsed.scheme!="http" or parsed.username or parsed.password or parsed.path not in ("","/")
                or parsed.query or parsed.fragment or
                not (parsed.hostname=="localhost" or ip and (ip.is_loopback or ip.version==4 and ip.is_private))):
            raise ValueError("pin a trusted Docsrc localhost/private LAN HTTP origin")
        if not HEX.fullmatch(installation) or not HEX.fullmatch(subscription):
            raise ValueError("invalid pinned identity")
        self.base=origin.rstrip("/")+"/api/v2/delivery/"+subscription
        self.installation=installation
        self.collection=collection
        self.subscription=subscription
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
        with self.opener.open(request,timeout=45) as response:
            data=response.read(limit+1)
        if len(data)>limit:
            raise RuntimeError("bounded response exceeded")
        return data

    def json(self,path,body=None):
        return json.loads(self.get(path,body))

    def pull(self):
        cap=self.json("/capabilities")
        expected={"schema":"DocsrcDelivery/v2","profile":"admitted-artifacts/v2","installation_id":self.installation,
                  "collection":self.collection,"subscription_id":self.subscription,"state":"active"}
        if any(cap.get(key)!=value for key,value in expected.items()):
            raise RuntimeError("unexpected delivery capability or identity")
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
            total=0
            for index,item in enumerate(manifest):
                size=item["size"]
                if type(size) is not int or not 0<=size<=MAX_ARTIFACT or not SHA.fullmatch(item["sha256"]):
                    raise RuntimeError("invalid artifact size or digest")
                total+=size
                if total>MAX_EVENT:
                    raise RuntimeError("artifact budget exceeded")
                data=self.get("/events/"+event["id"]+"/artifacts/"+str(index),lease=lease["lease_id"],limit=size)
                if len(data)!=size or digest(data)!=item["sha256"]:
                    raise RuntimeError("artifact byte verification failed")
                path="document.md" if (item["role"],item["name"])==("markdown","document.md") else "assets/"+item["sha256"]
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
        if self.git("remote","get-url","origin").decode().strip()!=remote_url:
            raise RuntimeError("Git remote identity differs from configured destination")
        # Prevent credential leaks or writes via an alternate push URL.
        if self.git("remote","get-url","--push","origin").decode().strip()!=remote_url:
            raise RuntimeError("Git push origin differs from configured destination")

    def git(self,*args,data=None,env=None,check=True):
        command=["git","-C",str(self.directory),*args]
        settings=dict(os.environ, GIT_TERMINAL_PROMPT="0")
        if env:
            settings.update(env)
        result=subprocess.run(command,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=settings,timeout=90)
        if check and result.returncode:
            raise RuntimeError("Git operation failed: "+args[0])
        return result.stdout if check else result

    def fetch(self):
        self.git("fetch","--no-tags","--no-recurse-submodules","origin",self.ref)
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
        self.git("push","origin",commit+":"+self.ref,check=False)
        authoritative=self.fetch()
        if not self.verify(authoritative,files,removed):
            raise RuntimeError("delivery commit not verified on pinned branch; no ACK")
        return authoritative


def main():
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
    args=p.parse_args()
    client=Client(args.docsrc,args.installation,args.collection,args.subscription,os.getenv(args.token_env))
    repo=Repository(args.repo,args.remote,args.branch)
    lease=client.pull()
    if lease["event"] is None:
        return
    files=client.artifacts(lease)
    head=repo.publish(lease["event"],files)
    client.ack(lease)
    print(json.dumps({"event_id":lease["event"]["id"],"commit":head}))


if __name__=="__main__":
    main()
