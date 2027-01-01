"""Real HTTP and private local routing against disposable installations."""
from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import http.client
import json
import os
from pathlib import Path
import stat
import sqlite3
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

from docsrc.core.commands import IntakeRequest, LOCAL_OWNER, WriterActive, CoreError
from docsrc.core.installation import initialize, open_installation, writer_lock
from docsrc.core.intake import acquire
from docsrc.core.library import Library
from docsrc.core.models import AcquisitionRequest, AdmissionPolicy
from docsrc.server.auth import Credentials, Sessions, AuthenticationError
from docsrc.server.capture import submit
from docsrc.server.address import listener_address,allowed_peer,private_ipv4


PNG=base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aA3sAAAAASUVORK5CYII=")


def envelope(text="Synthetic browser text", *, handling="retain", cid=None, **options):
    return {"schema_version":2,"capture_id":cid or str(uuid4()),"source_channel":"firefox",
            "requested_destination":"reference","sensitivity":"unknown",
            "context":{"user_note":"Private review note <script>never()</script>","tags":["fixture"]},
            "items":[{"item_id":"1","kind":"web_capture","text":text,"capture_intent":"content_only",
                      "acquisition_policy":"none","handling_intent":handling,
                      "user_assessment":{"confidence":"low","rationale":"Private rationale"}}],**options}


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.state=self.root/"state"
        self.notes=self.root/"notes"
        self.installation=initialize(self.state,self.notes)
        with open_installation(self.state) as (_,db):
            credentials=Credentials(db)
            self.owner=credentials.create("owner","fixture owner")
            self.capture=credentials.create("capture","fixture capture")
            self.other=credentials.create("capture","another capture")
        self.process=None
        self.addCleanup(self.stop)

    def start(self,lan=None,authentication="required",launcher=None):
        extra=["--lan",lan] if lan is not None else []
        if authentication is not None:
            extra.extend(["--auth",authentication])
        command=([sys.executable,"-m","docsrc","--installation",str(self.state),"serve","--port","0",*extra]
                 if launcher is None else [sys.executable,"-c",launcher,str(self.state)])
        self.process=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            if self.process.poll() is not None:
                _,err=self.process.communicate()
                self.fail("service exited: "+err.decode("utf-8","replace"))
            try:
                self.info=json.loads((self.state/"service.json").read_text())
                # Ensure this is the listening server, not a stale descriptor.
                self.port=urlsplit(self.info["http_origin"]).port
                self.host=urlsplit(self.info["http_origin"]).hostname
                code,_,_=self.http("GET","/")
                if code==200:
                    self.origin=self.info["http_origin"]
                    return
            except (OSError,ValueError,KeyError):
                pass
            time.sleep(0.05)
        self.fail("service did not publish a working endpoint")

    def stop(self, *, kill=False):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.kill() if kill else self.process.terminate()
            try:
                self.process.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.communicate()
            self.process=None

    def cli(self,*args,cwd=None):
        return subprocess.run([sys.executable,"-m","docsrc","--installation",str(self.state),*args],
                              cwd=cwd,capture_output=True,timeout=20,check=False)

    def http(self,method,path,body=None,headers=None):
        hdr=dict(headers or {})
        if isinstance(body,dict):
            body=json.dumps(body,separators=(",",":")).encode()
        if body is not None:
            hdr.setdefault("Content-Type","application/json")
        conn=http.client.HTTPConnection(self.host,self.port,timeout=10)
        try:
            conn.request(method,path,body=body,headers=hdr)
            response=conn.getresponse()
            return response.status,dict(response.getheaders()),response.read()
        finally:
            conn.close()

    def bearer(self,cred=None):
        return {"Authorization":"Bearer "+(cred or self.capture)["token"]}

    def login(self):
        code,headers,body=self.http("POST","/api/v2/session",{},self.bearer(self.owner)|{"Origin":self.origin})
        self.assertEqual(code,200,body)
        self.assertIn("HttpOnly",headers["Set-Cookie"])
        self.assertIn("SameSite=Strict",headers["Set-Cookie"])
        self.cookie=headers["Set-Cookie"].split(";",1)[0]
        self.csrf=json.loads(body)["csrf"]
        return {"Cookie":self.cookie,"Origin":self.origin,"X-CSRF-Token":self.csrf}

    def owner_call(self,method,path,body=None):
        code,headers,raw=self.http(method,path,body,{"Cookie":self.cookie,"Origin":self.origin,"X-CSRF-Token":self.csrf})
        self.assertEqual(code,200,raw)
        return json.loads(raw) if headers["Content-Type"]=="application/json" else raw

    def capture_call(self,value,path="/api/v2/captures",cred=None):
        code,headers,body=self.http("POST",path,value,self.bearer(cred))
        self.assertEqual(code,202,body)
        return json.loads(body)

    def test_git_library_service_owner_fencing_and_slow_push(self):
        from test_git_backup import transport, git
        from test_catalog_exports import packet
        transport(self.root)
        with open_installation(self.state) as (i,db):
            Library(i,db).save(LOCAL_OWNER,IntakeRequest("item","reference",AdmissionPolicy.AUTO_SAVE,
                packet("item","Fixture","Share this",authors=("Alice",))))
        launcher = """
import sys, time
from pathlib import Path
from docsrc.core import git_publish
from docsrc.server.runtime import serve
state=Path(sys.argv[1])
original=git_publish._git
def slow(repo,*args,**kwargs):
    if args[0]=="push":
        (state/"started").touch()
        deadline=time.monotonic()+15
        while not (state/"release").exists() and time.monotonic()<deadline:
            time.sleep(.02)
    return original(repo,*args,**kwargs)
git_publish._git=slow
serve(state,port=0,authentication="required")
"""
        endpoint="/api/v2/settings/git-library"
        with patch.dict(os.environ,PATH=str(self.root)+os.pathsep+os.environ["PATH"]):
            self.start(launcher=launcher)
            self.assertEqual(self.http("GET",endpoint,headers=self.bearer())[0],403)
            headers=self.login()
            change=dict(action="configure",scope="author",value="Alice",collection="reference",
                        remote="git@backup:author.git",interval_minutes=17,revision=0)
            self.assertEqual(self.http("POST",endpoint,change,{"Cookie":self.cookie,"Origin":self.origin})[0],403)
            self.assertEqual(self.http("POST",endpoint,dict(change,value=""),headers)[0],422)
            self.assertEqual(self.owner_call("POST",endpoint,change)["revision"],1)
            self.assertEqual(self.http("POST",endpoint,change,headers)[0],409)
            try:
                for _ in range(150):
                    if (self.state/"started").exists():
                        break
                    time.sleep(.05)
                self.assertTrue((self.state/"started").exists())
                self.capture_call(envelope("unrelated interactive capture"))
                status=self.cli("backup","git","status")
                self.assertEqual(status.returncode,0,status.stderr)
                self.assertTrue(json.loads(status.stdout)["targets"][0]["running"])
                self.assertEqual(self.http("POST",endpoint,dict(change,revision=1,action="remove"),headers)[0],409)
            finally:
                (self.state/"release").touch()
            for _ in range(150):
                result=self.owner_call("GET",endpoint)["targets"][0]
                if not result["running"]:
                    break
                time.sleep(.05)
            self.assertIsNotNone(result["last_push"],result)
            self.assertIn(b"Share this",git(self.root/"author.git","show","main:all.md"))
            self.stop()
            self.start()
            self.login()
            self.assertEqual(self.owner_call("GET",endpoint)["targets"][0]["interval_minutes"],17)
            removed=self.cli("backup","git","remove","--author","Alice")
            self.assertEqual(removed.returncode,0,removed.stderr)
            self.assertEqual(self.owner_call("GET",endpoint)["targets"],[])

    def test_reclassification_history_survives_service_restart(self):
        from docsrc.core import admission_classifier
        from docsrc.core.admission_policy import ClassifierSettings,SourcePolicy,Rubric
        from docsrc.core.staging import Staging
        from test_staging import command,packet
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            admission_classifier.configure(lib,LOCAL_OWNER,"reference",0,ClassifierSettings(
                enabled=True,allow_hosted=True,defaults=SourcePolicy(archive="none",delivery_enabled=False,
                    classifier=Rubric(research_interests="Synthetic evidence"))))
            Staging(lib).stage(LOCAL_OWNER,command("item",packet("item")))
        self.start(launcher="""
import sys
from pathlib import Path
from docsrc.core import admission_classifier as classifier
from docsrc.server.runtime import serve
classifier.infer=lambda *a,**kw: classifier.Inference({"results":[{"slot":0,
    "relevance":{"label":"irrelevant","confidence":.98},"rationale":"Synthetic reason."}]},100,100,None)
serve(Path(sys.argv[1]),0,authentication="required")
""")
        headers=self.login()
        path="/api/v2/collections/reference/staging/classification"
        ids=[str(uuid4()),str(uuid4())]
        for k,run_id in enumerate(ids):
            code,_,body=self.http("POST",path,{"request_id":run_id,"reclassify":bool(k)},headers)
            self.assertEqual(code,202,body)
            deadline=time.monotonic()+10
            while time.monotonic()<deadline:
                run=self.owner_call("GET",path)["run"]
                if run["phase"]!="running":break
                time.sleep(.05)
            self.assertEqual((run["phase"],run["classified"]),("completed",1),run)
            self.assertGreater(run["phase_at"],run["started_at"])
        history=self.owner_call("GET",path+"/results")
        self.assertEqual(history["runs"][0]["phase_at"],run["phase_at"])
        self.assertEqual([r["id"] for r in history["runs"]],ids[::-1])
        self.stop()
        self.start()
        self.login()
        self.assertIsNone(self.owner_call("GET",path)["run"])
        self.assertEqual(self.owner_call("GET",path+"/results"),history)
        for k,run_id in enumerate(ids):
            [item]=self.owner_call("GET",path+"/results?run_id="+run_id)["items"]
            self.assertEqual("previous" in item,bool(k))
            self.assertEqual(item["current"]["rationale"],"Synthetic reason.")
            self.assertEqual(item["action"],"staged")

    def test_prompt_filters_saved_criteria_and_review_only_batches(self):
        from docsrc.core import admission_classifier
        from docsrc.core.admission_policy import ClassifierSettings
        from docsrc.core.collections import create_collection
        from docsrc.core.staging import Staging
        from test_staging import command,packet
        with open_installation(self.state) as (i,db):
            create_collection(db,"other",library=i.library)
            lib=Library(i,db)
            admission_classifier.configure(lib,LOCAL_OWNER,"reference",0,
                ClassifierSettings(enabled=True,allow_hosted=True,batch_size=2))
            for n in range(3):
                lib.save(LOCAL_OWNER,command(f"doc{n}",packet(str(n),"Synthetic case "+str(n)),AdmissionPolicy.AUTO_SAVE))
            staged=Staging(lib).stage(LOCAL_OWNER,command("manual",packet("manual","Synthetic case 2")))
            baseline={t:db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                      for t in ("admission_decisions","delivery_events","admission_audit")}
        self.start(launcher="""
import sys
from pathlib import Path
from docsrc.core import admission_classifier as classifier
from docsrc.server.runtime import serve
def fake(model,system,wire,**kwargs):
    assert wire["criterion"]=="Find even numbers"
    assert "operator_rubrics" not in wire
    return classifier.Inference({"results":[{"slot":i["slot"],"label":"match" if
        i["source"]["text"].strip().endswith(("0","2")) else "other"} for i in reversed(wire["items"])]},80,12,None)
classifier.infer=fake
serve(Path(sys.argv[1]),0,authentication="required")
""")
        headers=self.login()
        base="/api/v2/collections/reference/"
        path=base+"saved-prompts"
        empty=self.owner_call("GET",path)
        change={**empty,"prompts":[{"name":"Even","prompt":"Find even numbers"}]}
        saved=self.owner_call("POST",path,change)
        self.assertEqual(self.http("POST",path,change,headers)[0],409)
        self.assertEqual(self.owner_call("GET",path.replace("reference","other")),empty)
        self.assertEqual(self.http("POST",path,{**saved,"prompts":change["prompts"]*2},headers)[0],422)
        refs=self.owner_call("POST",base+"library/search",{"query":"Synthetic","references_only":True,"limit":1})["refs"]
        self.assertEqual(len(refs),3)
        for area,items,total in [("library",refs,2),("staging",[[staged.candidate_id,staged.revision]],1)]:
            url=base+"prompt-filters/"+area
            req={"request_id":str(uuid4()),"revision":1,"prompt":saved["prompts"][0]["prompt"],"items":items}
            self.assertEqual(self.http("POST",url,req,headers)[0],202)
            deadline=time.monotonic()+12
            while time.monotonic()<deadline:
                run=self.owner_call("GET",url)["run"]
                if run["phase"]!="running":break
                time.sleep(.05)
            self.assertEqual(run["phase"],"completed",run)
            self.assertEqual(run["counts"]["match"],total)
            self.assertEqual(run["processed"],len(items))
            results=self.owner_call("GET",url+"?run_id="+run["id"]+"&label=match")
            self.assertEqual(len(results["items"]),total)
            self.assertTrue(all(i["excerpt"].strip().endswith(("0","2")) for i in results["items"]))
            self.assertEqual(self.http("POST",url,req,headers)[0],202)
            self.assertEqual(self.owner_call("GET",url)["run"],run)
        self.stop()
        with open_installation(self.state) as (i,db):
            self.assertEqual(db.execute("SELECT count(*) FROM admission_runs WHERE state='succeeded'").fetchone()[0],3)
            for table,count in baseline.items():
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0],count)
            self.assertEqual(db.execute("SELECT count(*) FROM documents WHERE visibility='active'").fetchone()[0],3)
            self.assertEqual(Staging(Library(i,db)).list(LOCAL_OWNER)["items"][0]["revision"],staged.revision)
        self.start()
        self.login()
        self.assertEqual(self.owner_call("GET",path),saved)
        self.assertEqual(self.owner_call("POST",path,{**saved,"prompts":[]}),empty)

    def test_saved_searches_are_scoped_fenced_and_survive_restart(self):
        from docsrc.core.collections import create_collection
        with open_installation(self.state) as (i,db):
            create_collection(db,"other",library=i.library)
        self.start()
        headers=self.login()
        path="/api/v2/collections/reference/saved-searches"
        other="/api/v2/collections/other/saved-searches"
        initial=self.owner_call("GET",path)
        view={"name":"Daily","hash":"#collection=reference&page=library-page&library-query=since%3A1d"}
        change={**initial,"views":[view]}
        saved=self.owner_call("POST",path,change)
        self.assertEqual(self.http("POST",path,change,headers)[0],409)
        self.assertEqual(self.http("POST",other,change,headers)[0],422)
        self.assertEqual(self.owner_call("GET",other)["views"],[])
        self.stop()
        self.start()
        self.login()
        self.assertEqual(self.owner_call("GET",path),saved)
        self.assertEqual(self.owner_call("POST",path,{**saved,"views":[]}),initial)

    def test_provider_credentials_owner_only_and_write_only(self):
        from docsrc.acquisition import twex, substack
        endpoint="/api/v2/settings/credentials"
        shared=self.state/"cookies"/"substack.com"/"substack.com.cookie"
        shared.parent.parent.mkdir(mode=0o700)
        shared.parent.mkdir(mode=0o700)
        original=b"substack.sid=synthetic-existing\n"
        shared.write_bytes(original)
        shared.chmod(0o600)
        self.start(launcher="""import sys
from pathlib import Path
from docsrc.acquisition import twex
from docsrc.server.runtime import serve
def fixture(url,*args,**kwargs):
    assert url==twex.BALANCE
    return b'{"data":{"credits":1200}}'
twex.network.fetch=fixture
serve(Path(sys.argv[1]),0,authentication="required")
""")
        headers=self.login()
        def inventory():
            items=self.owner_call("GET",endpoint)["items"]
            self.assertNotIn("synthetic",json.dumps(items))
            return {(row["provider"],row["host"]):row for row in items}
        self.assertNotEqual(inventory()["substack","substack.com"]["revision"],"missing")
        self.assertEqual(shared.read_bytes(),original)
        add={"action":"save","provider":"twexapi","value":"synthetic-1","revision":"missing"}
        for method in ("GET","POST"):
            self.assertEqual(self.http(method,endpoint,add if method=="POST" else None,self.bearer())[0],403)
        self.assertEqual(self.http("POST",endpoint,add,{**headers,"X-CSRF-Token":"invalid"})[0],403)
        self.assertFalse((self.state/"api-keys").exists())
        self.assertEqual(self.owner_call("POST",endpoint,add),{"ok":True})
        path=self.state/"api-keys"/"twexapi.key"
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777,0o700)
        self.assertEqual(twex.key(self.state),"synthetic-1")
        balance="/api/v2/settings/twexapi/balance"
        self.assertEqual(self.http("POST",balance,{},self.bearer())[0],403)
        result=self.owner_call("POST",balance,{})
        self.assertEqual(result["forecast"]["remaining"],1200)
        self.assertEqual(self.owner_call("GET",endpoint)["twexapi"]["credits"],1200)
        self.assertFalse((self.state/"cookies"/"twexapi.io").exists())
        rev=inventory()["twexapi",""]["revision"]
        self.assertEqual(self.http("POST",endpoint,add,headers)[0],409)
        self.owner_call("POST",endpoint,{**add,"value":"synthetic-2","revision":rev})
        for invalid in ({"value":"synthetic invalid"},{"host":"../secrets"},{"path":"synthetic"},
                        {"provider":"substack","host":"../example.org"},{"provider":"youtube"},
                        {"provider":"substack","host":"fixture.substack.com"}):
            code,_,raw=self.http("POST",endpoint,{**add,**invalid},headers)
            self.assertEqual(code,422,raw)
            self.assertNotIn(b"synthetic",raw)
        self.assertEqual(twex.key(self.state),"synthetic-2")
        self.owner_call("POST",endpoint,{**add,"provider":"substack","host":"fixture.substack.com",
                                      "value":"connect.sid=synthetic-new"})
        self.assertEqual(substack.session_cookie("fixture.substack.com",installation_state=self.state),
                         "connect.sid=synthetic-new")
        self.stop()
        self.start()
        self.login()
        current=inventory()
        self.assertEqual(twex.key(self.state),"synthetic-2")
        for pair in (("twexapi",""),("substack","fixture.substack.com")):
            self.owner_call("POST",endpoint,{"provider":pair[0],"host":pair[1],
                                             "revision":current[pair]["revision"],"action":"remove"})
        self.assertFalse(path.exists())
        self.assertEqual(shared.read_bytes(),original)
        self.assertEqual(substack.session_cookie("fixture.substack.com",installation_state=self.state),
                         "substack.sid=synthetic-existing")

    def test_semantic_worker_commands_while_service_runs(self):
        from docsrc.cli import parser
        from docsrc.core.semantic_provider import Inference
        from docsrc.semantic_cli import run
        self.start(authentication="required")
        first=self.root/"semantic-first.md"
        first.write_text("Funding analysis.")
        saved=self.cli("add",str(first))
        self.assertEqual(saved.returncode,0,saved.stderr)
        args=parser().parse_args(["--installation",str(self.state),"index","run","--model","openai:fixture",
                                  "--allow-hosted","--max-batches","1"])
        calls=[]
        def provider(model,system,payload,*,max_output_tokens):
            # The child prepares via the private service socket. During the
            # external inference step an ordinary capture can still complete.
            second=self.root/"semantic-second.md"
            second.write_text("New document during semantic inference.")
            added=self.cli("add",str(second))
            self.assertEqual(added.returncode,0,added.stderr)
            status=self.cli("index","status")
            self.assertEqual(status.returncode,0,status.stderr)
            self.assertIsNotNone(json.loads(status.stdout)["running_job"])
            calls.append(1)
            return Inference({"new_topics":[{"path":"funding","label":"Funding","description":"Funding markets","aliases":[]}],
                "documents":[{"version_id":d["version_id"],"topics":["funding"],"summary":"Funding analysis."}
                             for d in payload["documents"]]},100,30,None)
        with patch.dict(os.environ,{"OPENAI_API_KEY":"fixture-key"}):
            result=run(args,provider=provider)
        self.assertEqual(calls,[1])
        self.assertEqual(result["batches"][0]["indexed"],1)
        self.assertEqual(result["batches"][0]["publication"]["published"],1)
        status=json.loads(self.cli("index","status").stdout)
        self.assertEqual(status["active_sources"],2)
        self.assertEqual(status["indexed"],1)
        self.assertEqual(status["unindexed"],1)
        self.assertEqual(status["current_projections"],1)

    def test_dashboard_semantic_jobs_and_research_controls(self):
        from docsrc.core.models import Artifact,DocumentMetadata,DocumentPacket,Provenance,DocumentIdentity
        with open_installation(self.state) as (i,db):
            body=b"Original funding analysis."
            packet=DocumentPacket(DocumentIdentity("file","funding"),DocumentMetadata("Fixture funding",authors=("HF",)),
                body,(Artifact("original","funding.txt","text/plain",body),),"full_text",
                Provenance("supplied-document",datetime.now(timezone.utc)))
            first=Library(i,db).save(LOCAL_OWNER,IntakeRequest("first","reference",AdmissionPolicy.AUTO_SAVE,packet))
            reader=Credentials(db).create("reader","research only")
        launcher = """
import os,sys,time
from pathlib import Path
from docsrc.core import semantic_schedule as schedules
from docsrc.core.semantic_provider import Inference
from docsrc.server.runtime import serve
state=Path(sys.argv[1])
os.environ["OPENAI_API_KEY"]="fixture-key"
original=schedules.Scheduler
def provider(model,system,payload,*,max_output_tokens):
    if "documents" not in payload:
        topics=payload["topics"]
        return Inference({"merges":[{"source_id":topics[1]["id"],"target_id":topics[0]["id"],"reason":"Same funding scope."}]},25,10,None)
    if "topic" in payload:
        return Inference({"overview":[{"text":"<script>fixture_synthesis()</script> Funding pressure.",
            "versions":[payload["documents"][0]["version_id"]]}],"arguments":[],"development":[],"contradictions":[]},200,50,0.02)
    (state/"semantic-started").touch()
    deadline=time.monotonic()+8
    while not (state/"semantic-release").exists() and time.monotonic()<deadline:
        time.sleep(.02)
    new=[{"path":"funding","label":"Funding","description":"Dollar funding","aliases":[]},
         {"path":"liquidity","label":"Liquidity","description":"Dollar funding","aliases":[]}] if not payload["topics"] else []
    return Inference({"new_topics":new,"documents":[
        {"version_id":d["version_id"],"topics":["funding","liquidity"] if new else ["funding"],
         "summary":"Funding fixture."} for d in payload["documents"]]},100,20,0.01)
class FixtureScheduler(original):
    def __init__(self,library):
        super().__init__(library,provider=provider)
schedules.Scheduler=FixtureScheduler
serve(state,0,authentication="required")
"""
        self.start(launcher=launcher)
        auth=self.login()
        base="/api/v2/collections/reference/index/"
        for token in (self.bearer(),self.bearer(reader)):
            self.assertEqual(self.http("GET",base+"status",headers=token)[0],403)
            self.assertEqual(self.http("GET",base+"reviews",headers=token)[0],403)
            self.assertEqual(self.http("POST",base+"review-documents",{},token)[0],403)
            self.assertEqual(self.http("POST",base+"seed-topics",{},token)[0],403)
            self.assertEqual(self.http("POST",base+"build",{},token)[0],403)
        self.assertEqual(self.http("POST",base+"build",{},{"Cookie":self.cookie,"Origin":self.origin})[0],403)
        initial=self.owner_call("GET",base+"status")
        self.assertEqual(initial["indexed"],0)
        self.assertEqual(initial["active_sources"],1)
        self.assertIsNone(initial["schedule"])
        self.assertEqual(initial["review_mode"],"review-new")
        mode=self.owner_call("POST",base+"review-mode",{"revision":initial["taxonomy_revision"],"mode":"review-new"})
        self.assertEqual(mode["review_mode"],"review-new")
        self.assertEqual(self.http("POST",base+"review-mode",{"revision":0,"mode":"review-all"},auth)[0],409)
        options={"author":["HF"],"model":"openai:fixture","max_input_tokens":4000,"max_output_tokens":1024,"max_documents":4}
        self.assertEqual(self.http("POST",base+"build",options,auth)[0],422)
        scoped=self.owner_call("POST",base+"scope",{"author":["HF"]})
        self.assertEqual((scoped["matched"],scoped["unindexed"]),(1,1))
        missing=self.owner_call("POST",base+"build",options|{"author":["missing"],"allow_hosted":True})
        self.assertEqual(missing["reason"],"no_matching_sources")
        cfg=self.owner_call("POST",base+"schedule",options|{"revision":0,"max_batches_per_day":1})
        self.assertFalse(cfg["enabled"])
        self.assertEqual(self.http("POST",base+"control",{"action":"resume","revision":1},auth)[0],422)
        self.assertEqual(self.http("POST",base+"schedule",options|{"revision":0},auth)[0],409)
        self.assertTrue(self.owner_call("POST",base+"views",{})["enabled"])
        started=self.owner_call("POST",base+"build",options|{"allow_hosted":True})
        self.assertEqual(started["state"],"running")
        self.assertNotIn("payload",started)
        release=self.state/"semantic-release"
        self.addCleanup(release.touch)
        def until(condition):
            deadline=time.monotonic()+12
            while time.monotonic()<deadline:
                result=condition()
                if result:return result
                time.sleep(.1)
            self.fail("semantic job did not reach expected state")
        until(lambda:(self.state/"semantic-started").exists())
        running=self.owner_call("GET",base+"status")
        self.assertEqual(running["running_job"]["id"],started["job_id"])
        self.assertEqual(self.http("POST",base+"build",options|{"allow_hosted":True},auth)[0],409)
        second=self.root/"second.txt"
        second.write_text("Captured while indexing.")
        saved=self.cli("add",str(second))
        self.assertEqual(saved.returncode,0,saved.stderr)
        release.touch()
        def settled():
            status=self.owner_call("GET",base+"status")
            run=status.get("manual_run")
            return status if status["running_job"] is None and (not run or run["state"] not in {"running","stopping"}) else None
        done=until(settled)
        self.assertEqual(done["indexed"],1)
        self.assertEqual(done["manual_run"]["state"],"completed")
        self.assertEqual(done["manual_run"]["indexed"],1)
        self.assertGreater(done["manual_run"]["elapsed_seconds"],0)
        self.assertGreaterEqual(done["manual_run"]["documents_per_minute"],0)
        job=next(j for j in done["recent_jobs"] if j["id"]==done["manual_run"]["last_job_id"])
        self.assertEqual(job["indexed_count"],1)
        self.assertGreaterEqual(job["elapsed_seconds"],0)
        self.assertEqual(done["manual_run"]["input_tokens"],job["input_tokens"])
        exhausted=self.owner_call("POST",base+"build",options|{"allow_hosted":True})
        self.assertEqual(exhausted["reason"],"already_indexed")
        self.assertEqual(done["current_projections"],1)
        self.assertEqual(done["unindexed"],1)
        self.assertEqual(done["usage"]["input_tokens"],100)
        self.assertAlmostEqual(done["usage"]["reported_cost"],0.01)
        authors=self.owner_call("GET",base+"authors")["items"]
        self.assertEqual(authors[0]["indexed"],1)
        self.assertEqual(authors[0]["display"],"HF")
        topics=self.owner_call("GET",base+"topics")["items"]
        self.assertEqual([t["path"] for t in topics],["funding","liquidity"])
        self.assertEqual(topics[0]["direct_sources"],0)
        self.assertTrue(all(t["provisional"] for t in topics))
        self.assertEqual(done["pending_review_documents"],1)
        self.assertEqual(self.http("POST",base+"consolidate",{"model":"openai:fixture","allow_hosted":True},auth)[0],409)
        queue=self.owner_call("GET",base+"reviews?pending=1&limit=20&offset=0&query=HF")
        self.assertEqual(queue["items"][0]["pending"],["funding","liquidity"])
        self.assertEqual(queue["items"][0]["approved"],[])
        self.assertEqual(queue["items"][0]["model"],"openai:fixture")
        approved=self.owner_call("POST",base+"review-topic",{"revision":queue["revision"],
            "topic_id":topics[0]["id"],"action":"approve"})
        self.assertEqual(approved["changed_sources"],1)
        queue=self.owner_call("GET",base+"reviews")
        item=queue["items"][0]
        self.assertEqual(item["approved"],["funding"])
        self.assertEqual(item["pending"],["liquidity"])
        preview_path="/api/v2/collections/reference/library/"+item["source_id"]+"/versions/"+item["version_id"]+"/body-preview"
        preview=self.owner_call("GET",preview_path)
        self.assertEqual(preview["text"].strip(),"Original funding analysis.")
        cards=self.owner_call("POST","/api/v2/library/search",{"dashboard_previews":True})["items"]
        card=next(row for row in cards if row["source_id"]==item["source_id"])
        self.assertIn("Original funding analysis.",json.dumps(card["preview"]["nodes"]))
        self.assertFalse(card["preview"]["truncated"])
        self.assertFalse(preview["truncated"])
        self.assertEqual(self.http("GET",preview_path)[0],401)
        self.assertEqual(self.http("GET",preview_path,headers=self.bearer(reader))[0],403)
        edit={k:item[k] for k in ("source_id","version_id","job_id")}
        result=self.owner_call("POST",base+"review-documents",{"revision":queue["revision"],
            "edits":[{**edit,"tags":["funding","liquidity"]}]})
        self.assertEqual(result["pending_review_documents"],0)
        self.assertEqual(result["provisional_topics"],0)
        self.assertEqual(self.owner_call("GET",base+"reviews")["items"],[])
        self.assertEqual(self.http("POST",base+"review-documents",{"revision":queue["revision"],
            "edits":[{**edit,"tags":[]}]},auth)[0],409)
        self.owner_call("POST",base+"consolidate",{"model":"openai:fixture","allow_hosted":True})
        until(settled)
        proposal=self.owner_call("GET",base+"proposals")["items"][0]
        self.owner_call("POST",base+"proposal",{"proposal_id":proposal["proposal_id"],"digest":proposal["digest"],"action":"apply"})
        self.owner_call("POST",base+"publish",{"limit":10})
        self.assertEqual(len(self.owner_call("GET",base+"topics")["items"]),1)
        research="/api/v2/collections/reference/research/"
        result=self.owner_call("POST",research+"export",{"author":["HF"],"topics":["funding"],"tokens":4000})["result"]
        self.assertIn("Original funding analysis.",result["markdown"])
        self.assertNotIn("Captured while indexing",result["markdown"])
        self.assertIn(first.version_id,result["markdown"])
        dossier={"topic":"funding","author":"HF","model":"openai:fixture","allow_hosted":True}
        self.assertEqual(self.owner_call("POST",base+"dossier",dossier)["state"],"running")
        until(settled)
        cached=self.owner_call("GET",base+"dossiers")["items"][0]
        self.assertEqual(cached["state"],"fresh")
        detail=self.owner_call("GET",base+"dossiers/"+cached["job_id"])
        self.assertIn("fixture_synthesis()",detail["synthesis"]["overview"][0]["text"])
        self.assertEqual(detail["sources"][0]["version_id"],first.version_id)
        reused=self.owner_call("POST",base+"dossier",dossier)
        self.assertEqual(reused["state"],"cached")
        self.assertEqual(reused["cache"]["job_id"],cached["job_id"])
        self.assertNotIn("payload",reused)
        self.assertEqual(self.owner_call("GET",base+"status")["jobs"]["succeeded"],3)
        self.owner_call("POST","/api/v2/collections/reference/library/"+first.document_id+"/withdraw",{"version_id":first.version_id})
        self.assertEqual(self.owner_call("GET",base+"dossiers")["total"],0)
        self.assertEqual(self.http("GET",base+"dossiers/"+cached["job_id"],headers=auth)[0],422)

    def test_semantic_job_diagnostic_survives_restart_and_is_owner_only(self):
        self.start(authentication="required")
        auth=self.login()
        self.capture_call(envelope())
        prepared=self.cli("index","prepare","--model","codex","--max-documents","1")
        self.assertEqual(prepared.returncode,0,prepared.stderr)
        batch=json.loads(prepared.stdout)
        job_id=batch["batch"]["id"]
        result=self.cli("index","fail",job_id,"--expect-installation",batch["installation_id"],
            "--code","provider_error","--diagnostic",json.dumps({
                "provider_detail":"codex_cli_configuration","provider_cli_issue":"unknown_feature",
                "provider_cli_setting":"fixture-secret","provider_hint":"fixture-secret"}))
        self.assertEqual(result.returncode,0,result.stderr)
        base="/api/v2/collections/reference/index/status"
        before=self.owner_call("GET",base)["recent_jobs"][0]
        self.assertEqual(before["id"],job_id)
        self.assertEqual(before["provider_detail"],"codex_cli_configuration")
        self.assertEqual(before["provider_cli_issue"],"unknown_feature")
        self.assertNotIn("provider_cli_setting",before)
        self.assertNotIn("fixture-secret",json.dumps(before))
        self.assertEqual(self.http("GET",base,headers=self.bearer())[0],403)
        self.stop();self.start(authentication="required");self.login()
        self.assertEqual(self.owner_call("GET",base)["recent_jobs"][0],before)

    def test_bulk_seed_http_normalizes_and_reports_invalid_line(self):
        self.start(authentication="required")
        auth=self.login()
        base="/api/v2/collections/reference/index/"
        result=self.owner_call("POST",base+"seed-topics",{"revision":0,
            "paths":[" ",*[f" finance/market-{n} \t" for n in range(150)],"finance/market-0"]})
        self.assertEqual(result["created"],151)
        revision=result["revision"]
        code,_,raw=self.http("POST",base+"seed-topics",{"revision":revision,
            "paths":["valid-new-root","", "Not valid"]},auth)
        self.assertEqual(code,422)
        self.assertIn("line 3",json.loads(raw)["detail"])
        data=self.owner_call("GET",base+"topics")
        self.assertEqual(data["revision"],revision)
        self.assertEqual(len(data["items"]),151)
        self.assertTrue(all(not t["provisional"] and not t["direct_sources"] for t in data["items"]))

    def test_git_adapter_drains_old_video_offer_and_next_document(self):
        from docsrc.core import delivery
        from docsrc.core.models import Artifact
        from test_delivery import command, start

        with open_installation(self.state) as (installation, db):
            lib = Library(installation, db)
            feed = start(lib, LOCAL_OWNER, "reference", "git-fixture")["id"]
            video = Artifact("media", "fixture.mp4", "video/mp4", b"v" * (1024**2 + 1))
            capture = command("reference", "video", "Verified transcript")
            lib.save(LOCAL_OWNER, replace(capture, input=replace(capture.input, assets=(video,))))
            lib.save(LOCAL_OWNER, command("reference", "after-video", "Next document"))
            with patch.dict(os.environ, {"DOCSRC_MAX_FORWARD_VIDEO_MIB": "2"}):
                old_lease = delivery.pull(lib, feed)
            self.assertIn(video.name, [entry["name"] for entry in old_lease["artifacts"]])

        remote = self.root / "feed.git"
        clone = self.root / "consumer"

        def git(*args):
            return subprocess.run(["git", *map(str, args)], check=True, capture_output=True).stdout

        git("init", "--bare", remote)
        git("clone", remote, clone)
        git("-C", clone, "config", "user.name", "Fixture")
        git("-C", clone, "config", "user.email", "fixture@example.invalid")
        git("-C", clone, "commit", "--allow-empty", "-m", "init")
        git("-C", clone, "push", "origin", "HEAD:refs/heads/main")
        with patch.dict(os.environ, {"DOCSRC_MAX_FORWARD_VIDEO_MIB": "1"}):
            self.start(authentication=None)
        adapter = Path(__file__).resolve().parents[1] / "clients/git-delivery/consume.py"
        args = [sys.executable, str(adapter), "--docsrc", self.origin, "--installation", self.installation.id,
                "--collection", "reference", "--subscription", feed, "--repo", str(clone),
                "--remote", str(remote), "--branch", "main", "--max-artifact-mib", "1",
                "--token-env", "DOCSRC_TEST_UNUSED_CONSUMER_TOKEN", "--confirm-private-destination", "--once"]
        first = subprocess.run(args, check=True, capture_output=True, timeout=20)
        event = json.loads(first.stdout)["event_id"]
        self.assertEqual(event, old_lease["event"]["id"])
        self.assertIn(b"excluded 1 oversized video", first.stderr)
        self.assertIn(b"Verified transcript", git("-C", remote, "show", f"main:events/{event}/document.md"))
        manifest = json.loads(git("-C", remote, "show", f"main:events/{event}/manifest.json"))
        self.assertEqual([entry["name"] for entry in manifest], ["document.md"])
        second = subprocess.run(args, check=True, capture_output=True, timeout=20)
        following = json.loads(second.stdout)["event_id"]
        self.assertNotEqual(following, event)
        self.assertIn(b"Next document", git("-C", remote, "show", f"main:events/{following}/document.md"))
        self.stop()
        with open_installation(self.state) as (_, db):
            self.assertEqual(db.execute(
                "SELECT count(*) FROM consumer_deliveries WHERE subscription_id=? AND state='acked'", (feed,)
            ).fetchone()[0], 2)

    def test_consumer_http_independent_grants_and_acks(self):
        self.start(authentication="required")
        self.login()
        def cli_json(*args):
            result=self.cli(*args)
            self.assertEqual(result.returncode,0,result.stderr)
            return json.loads(result.stdout)
        one=self.owner_call("POST","/api/v2/consumers",{"name":"research","backfill":"from_now"})
        two=cli_json("consumers","create","independent","--backfill","from_now")
        self.assertEqual(one["state"],"active")
        self.assertEqual(one["filter"],"all_admitted")
        self.assertEqual(two["state"],"active")
        self.assertIn(self.http("POST","/api/v2/consumers/"+one["id"]+"/token",{},self.bearer())[0],(401,403))
        token1=self.owner_call("POST","/api/v2/consumers/"+one["id"]+"/token",{})["token"]
        self.assertNotIn(token1,json.dumps(self.owner_call("GET","/api/v2/consumers")))
        token2=cli_json("consumers","token",two["id"])["token"]
        base1="/api/v2/delivery/"+one["id"]
        base2="/api/v2/delivery/"+two["id"]
        auth1={"Authorization":"Bearer "+token1}
        auth2={"Authorization":"Bearer "+token2}
        self.assertEqual(self.http("GET",base1+"/capabilities",headers=auth2)[0],401)
        self.assertEqual(self.http("GET",base1+"/capabilities",headers=self.bearer())[0],401)
        self.assertEqual(self.http("GET",base1+"/capabilities",headers={"X-Docsrc-Client":"1"})[0],401)
        code,_,raw=self.http("GET",base1+"/capabilities",headers=auth1)
        self.assertEqual(code,200,raw)
        caps=json.loads(raw)
        self.assertEqual(caps["collection"],"reference")
        self.assertEqual(caps["schema"],"DocsrcDelivery/v2")
        self.assertEqual(caps["profile"],"admitted-artifacts/v2")
        self.assertEqual(caps["subscription_id"],one["id"])
        self.assertNotIn("source_directory",caps)
        source_headers={"X-Docsrc-Source-Context":"1","X-Docsrc-Installation":caps["installation_id"]}
        def directory_status(base,auth):
            return self.http("GET",base+"/source-directory",headers=source_headers|auth)[0]
        self.assertEqual(directory_status(base1,auth1),200)
        setting="/api/v2/consumers/"+one["id"]+"/settings"
        updated=self.owner_call("POST",setting,{"revision":one["revision"],"filter":one["filter"],"share_source_metadata":False})
        self.assertFalse(updated["share_source_metadata"])
        self.assertEqual(directory_status(base1,auth1),404)
        self.assertEqual(directory_status(base2,auth2),200)
        self.owner_call("POST",setting,{"revision":updated["revision"],"filter":one["filter"],"share_source_metadata":True})
        self.assertEqual(directory_status(base1,auth1),200)
        pin={"X-Docsrc-Installation":caps["installation_id"]}
        self.assertEqual(self.http("POST",base1+"/pull",{},auth1)[0],409)
        unauthorized=envelope(context={"user_context":"This would disclose private context"})
        self.assertEqual(self.http("POST","/api/v2/captures",unauthorized,self.bearer())[0],422)
        capture=envelope("Synthetic consumer reference")
        received=self.capture_call(capture)
        self.assertEqual(received["items"][0]["reference_state"],"saved")
        self.assertEqual(received["items"][0]["delivery_state"],"not_released")
        self.assertEqual(self.capture_call(capture),received)
        for base,auth in ((base1,auth1),(base2,auth2)):
            code,_,raw=self.http("POST",base+"/pull",{},auth|pin)
            self.assertEqual(code,200,raw)
            self.assertIsNone(json.loads(raw)["event"])
        backfill=self.owner_call("POST","/api/v2/consumers",{"name":"library-backfill","backfill":"current","filter":"relevant"})
        self.assertEqual(backfill["counts"].get("pending",0),0)
        row,=self.owner_call("GET","/api/v2/library")["items"]
        forwarded=self.owner_call("POST","/api/v2/library/forward",{
            "items":[{key:row[key] for key in ("source_id","version_id")}],
        })
        self.assertEqual(forwarded["queued"],2)
        self.assertEqual(forwarded["filtered"],1)
        self.assertEqual(forwarded["waiting_for_consumer"],0)
        code,_,raw=self.http("POST",base1+"/pull",{},auth1|pin)
        self.assertEqual(code,200,raw)
        lease=json.loads(raw)
        self.assertNotIn("user_context",{artifact["role"] for artifact in lease["artifacts"]})
        code,_,raw=self.http("POST",base2+"/pull",{},auth2|pin)
        self.assertEqual(code,200,raw)
        other=json.loads(raw)
        self.assertEqual(other["event"],lease["event"])
        event=lease["event"]
        event_route=base1+"/events/"+event["id"]
        index=next(i for i,a in enumerate(lease["artifacts"]) if a["role"]=="markdown")
        code,_,data=self.http("GET",event_route+"/artifacts/"+str(index),headers=auth1|pin|{"X-Docsrc-Lease":lease["lease_id"]})
        self.assertEqual(code,200,data)
        self.assertIn(b"Synthetic consumer reference",data)
        self.assertNotIn(b"Private rationale",data)
        self.assertNotIn(b"Private review note",data)
        body={"lease_id":lease["lease_id"],"ack_id":uuid4().hex,"event_digest":event["event_digest"],
              "manifest_digest":event["manifest_digest"]}
        code,_,raw=self.http("POST",event_route+"/ack",body,auth1|pin)
        self.assertEqual(code,200,raw)
        self.assertEqual(self.http("POST",event_route+"/ack",body,auth1|pin)[2],raw)
        code,_,raw=self.http("GET",event_route,headers=auth1|pin)
        self.assertEqual(code,200,raw)
        self.assertEqual(json.loads(raw)["access_state"],"available")
        self.assertEqual(json.loads(raw)["delivery_state"],"acked")
        self.assertEqual(json.loads(self.http("GET","/api/v2/captures/"+capture["capture_id"],headers=self.bearer())[2])["items"][0]["delivery_state"],"pending")
        body={**body,"lease_id":other["lease_id"],"ack_id":uuid4().hex}
        code,_,raw=self.http("POST",base2+"/events/"+event["id"]+"/ack",body,auth2|pin)
        self.assertEqual(code,200,raw)
        self.assertEqual(json.loads(self.http("GET","/api/v2/captures/"+capture["capture_id"],headers=self.bearer())[2])["items"][0]["delivery_state"],"acknowledged")
        self.login()
        self.assertEqual(len(self.owner_call("GET","/api/v2/consumers")["items"]),3)
        self.stop()
        self.start(authentication=None)
        native={"X-Docsrc-Client":"1"}
        base1="/api/v2/delivery/"+one["id"]
        self.assertEqual(self.http("GET",base1+"/capabilities",headers=native)[0],200)
        self.assertEqual(self.http("POST",base1+"/pull",{},native|pin)[0],200)
        self.assertEqual(self.http("GET",base1+"/capabilities",headers=native|{"Origin":"https://evil.example"})[0],403)
        self.assertEqual(self.http("GET",base1+"/capabilities",headers=native|{"Authorization":"Bearer invalid"})[0],401)

    def test_shared_dashboard_ui_assets_served_without_socket(self):
        from types import SimpleNamespace
        from email.message import Message
        from docsrc.server.http import DASHBOARD_UI,Handler,STATIC,snapshot_route
        from docsrc.core.io_steps import run_inline
        handler=object.__new__(Handler)
        handler.server=SimpleNamespace(app=SimpleNamespace(library=None),authorities={"127.0.0.1:8765"})
        handler.command="GET"
        handler.headers=Message()
        handler.headers["Host"]="127.0.0.1:8765"
        response=[]
        handler._send=lambda status,body,media:response.append((status,body,media))
        for name,media in (("ui.css","text/css; charset=utf-8"),("dashboard.css","text/css; charset=utf-8"),
                           ("dashboard.js","text/javascript; charset=utf-8"),("ibm-plex-mono-regular.woff2","font/woff2")):
            with self.subTest(asset=name):
                handler.path="/"+name
                self.assertTrue(snapshot_route(handler.command,handler.path))
                run_inline(handler._route())
                self.assertEqual(response.pop(),(200,(DASHBOARD_UI/name).read_bytes(),media))
        html=(STATIC/"capture.html").read_bytes()
        self.assertLess(html.index(b'href="/ui.css"'),html.index(b'href="/dashboard.css"'))
        self.assertLess(html.index(b'href="/dashboard.css"'),html.index(b'href="/capture.css"'))
        self.assertLess(html.index(b'src="/dashboard.js"'),html.index(b'src="/workbench.js"'))
        self.assertLess(html.index(b'src="/workbench.js"'),html.index(b'src="/capture.js"'))
        handler.path="/workbench.js"
        self.assertTrue(snapshot_route(handler.command,handler.path))
        run_inline(handler._route())
        self.assertEqual(response.pop(),(200,(STATIC/"workbench.js").read_bytes(),"text/javascript; charset=utf-8"))

    def test_extension_tag_suggestions_are_collection_scoped(self):
        from types import SimpleNamespace
        from email.message import Message
        from docsrc.server.http import Handler, snapshot_route
        from docsrc.server.auth import AuthorizationError
        from docsrc.core.catalog import Catalog
        from docsrc.core.collections import create_collection, local_collection_actor
        from docsrc.core.models import Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity
        from docsrc.core.semantic import Taxonomy, Topic
        from docsrc.core.semantic_registry import SemanticRegistry
        from docsrc.core.io_steps import run_inline
        from docsrc.server.capture import Context
        from pydantic import ValidationError
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            create_collection(db,"private",library=i.library)
            catalog=Catalog(lib)
            catalog.configure_vocabulary(LOCAL_OWNER,("research/ai",))
            catalog.configure_vocabulary(local_collection_actor(db,"private"),("secret/tag",),collection="private")
            packet=DocumentPacket(DocumentIdentity("file","tagfixture"),DocumentMetadata("Tagged",tags=("manual/finance",)),
                b"Fixture text",(Artifact("original","fixture.txt","text/plain",b"Fixture text"),),
                "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
            lib.save(LOCAL_OWNER,IntakeRequest("tagfixture","reference",AdmissionPolicy.AUTO_SAVE,packet))
            SemanticRegistry(db).replace_taxonomy(LOCAL_OWNER,"reference",0,Taxonomy((Topic("a"*32,"economics","Economics","Markets"),)))
            app=SimpleNamespace(library=lib,credentials=Credentials(db),authentication="trusted")
            route="/api/v2/collections/reference/capture-tags"
            self.assertTrue(snapshot_route("GET",route))
            def request(path,headers):
                h=object.__new__(Handler)
                h.server=SimpleNamespace(app=app,authorities={"127.0.0.1:8765"})
                h.command="GET";h.path=path;h.headers=Message()
                for k,v in {"Host":"127.0.0.1:8765",**headers}.items():h.headers[k]=v
                response=[]
                h._json=lambda status,value:response.append((status,value))
                run_inline(h._route())
                return response[0]
            trusted={"X-Docsrc-Client":"1","X-Docsrc-Installation":i.id,"X-Docsrc-Principal":"trusted-capture"}
            code,value=request(route,trusted)
            self.assertEqual(code,200)
            self.assertEqual(value,{"collection":"reference","tags":["economics","manual","manual/finance","research","research/ai"],"truncated":False})
            bearer={**self.bearer(),"X-Docsrc-Installation":i.id,"X-Docsrc-Principal":"capture-"+self.capture["credential_id"]}
            self.assertEqual(request(route,bearer)[1]["tags"],["research","research/ai"])
            for bad in ("/api/v2/capture-tags",route+"?q=research"):
                with self.assertRaises(AuthorizationError):
                    request(bad,trusted)
            with self.assertRaises(AuthorizationError):
                request(route,{"X-Docsrc-Client":"1"})
            with self.assertRaises(AuthorizationError):
                request("/api/v2/collections/private/capture-tags",bearer)
            self.assertEqual(Context(tags=["research/ai","macro/énergie"]).tags,["research/ai","macro/énergie"])
            for bad_tag in ("a//b","/a","a, b","a b","a"*513):
                with self.assertRaises(ValidationError):
                    Context(tags=[bad_tag])

    def test_extension_monitoring_route_without_socket(self):
        from types import SimpleNamespace
        from email.message import Message
        from docsrc.server.http import Handler, snapshot_route
        from docsrc.server.runtime import Application
        from docsrc.server.auth import Sessions
        from docsrc.server.auth import AuthorizationError
        from docsrc.connectors.scheduler import Scheduler
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.core.io_steps import run_inline
        from docsrc.core.commands import Conflict
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            credentials=Credentials(db)
            Scheduler(lib).configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",
                settings={"accounts":[{"author_url":"https://x.com/OfflineFixture"}]}))
            app=Application(lib,credentials,Sessions(credentials,trusted=True),"fixture-service","fixture-nonce","trusted")
            route="/api/v2/collections/reference/monitoring/twitter/Example"
            pins={"X-Docsrc-Installation":i.id,"X-Docsrc-Principal":"trusted-capture"}
            def request(method,path,extra,body=None):
                h=object.__new__(Handler)
                h.server=SimpleNamespace(app=app,authorities={"127.0.0.1:8765"})
                h.command=method
                h.path=path
                h.headers=Message()
                for key,value in {"Host":"127.0.0.1:8765",**extra}.items():
                    h.headers[key]=value
                h._buffered_body=json.dumps(body).encode() if body is not None else None
                response=[]
                h._json=lambda status,value:response.append((status,value))
                self.assertEqual(snapshot_route(method,path),method=="GET")
                if method=="GET":
                    with patch("docsrc.core.source_directory.project_definition",
                               side_effect=AssertionError("lookup projected every watched source")):
                        self.assertTrue(h._read_snapshot())
                else:
                    run_inline(h._route())
                return response[0]
            headers={"X-Docsrc-Client":"1",**pins}
            status,view=request("GET",route,headers)
            self.assertEqual(status,200)
            self.assertFalse(view["monitored"])
            self.assertFalse(view["classifier_enabled"])
            view["account"].update(initial_mode="backfill",backfill_days=365)
            body={"revision":view["revision"],"generation":view["generation"],"account":view["account"]}
            status,saved=request("POST",route,headers,body)
            self.assertEqual(status,200)
            self.assertTrue(saved["monitored"])
            self.assertFalse(saved["connector_enabled"])
            self.assertEqual(saved["account"]["backfill_days"],365)
            self.assertEqual(request("GET",route,headers)[1],saved)
            with self.assertRaises(Conflict):
                request("POST",route,headers,body)
            with self.assertRaises(AuthorizationError):
                request("GET",route,{"X-Docsrc-Client":"1"})
            with self.assertRaises(AuthorizationError):
                request("GET",route,self.bearer())
            with self.assertRaises(AuthorizationError):
                request("GET",route,{**headers,"Origin":"https://example.com"})

    def test_extension_youtube_monitoring(self):
        from docsrc.connectors.scheduler import Scheduler
        from docsrc.connectors.base import ScheduleDefinition
        first="UC"+"a"*22
        second="UC"+"A"*22
        with open_installation(self.state) as (i,db):
            Scheduler(Library(i,db)).configure(LOCAL_OWNER,ScheduleDefinition(kind="youtube",
                settings={"channels":[{"channel_id":first,"initial_mode":"available","backfill_uploads":5}],
                          "language":"es"}))
        launcher="""
from pathlib import Path
import sys
from docsrc.acquisition import media_native
from docsrc.server.runtime import serve
def resolve(url):
    if url=="UC"+"a"*22:
        return {"channel_id":url,"channel":"First creator"}
    assert url == "https://www.youtube.com/@Creator"
    return {"channel_id":"UC"+"A"*22,"channel":"Test creator","uploader_id":"@Creator"}
media_native._youtube_channel_metadata=resolve
serve(Path(sys.argv[1]),0)
"""
        self.start(launcher=launcher)
        trusted={"X-Docsrc-Client":"1"}
        caps=json.loads(self.http("GET","/api/v2/capabilities",headers=trusted)[2])
        headers=trusted|{"X-Docsrc-Installation":caps["installation_id"],"X-Docsrc-Principal":caps["principal_id"]}
        path="/api/v2/collections/reference/monitoring/youtube"
        request={"locator":"https://www.youtube.com/@Creator","edit":None}
        self.assertEqual(self.http("POST",path,request,trusted)[0],403)
        self.assertEqual(self.http("POST",path,request,self.bearer())[0],403)
        self.assertTrue(caps["youtube_monitoring"])
        for invalid in ("https://example.com/@Creator","https://youtube.com/watch?v=abcdefghijk"):
            self.assertEqual(self.http("POST",path,dict(request,locator=invalid),headers)[0],422)
        code,_,raw=self.http("POST",path,request,headers)
        self.assertEqual(code,200,raw)
        view=json.loads(raw)
        self.assertEqual(view["account"]["channel_id"],second)
        self.assertEqual(view["default_language"],"es")
        self.assertFalse(view["monitored"])
        edit={k:view[k] for k in ("generation","revision","account")}
        edit["account"].update(monitoring_reason="Watch for new uploads",language="fr")
        save=dict(request,edit=edit)
        self.assertEqual(self.http("POST",path,dict(save,locator=first),headers)[0],422)
        code,_,raw=self.http("POST",path,save,headers)
        self.assertEqual(code,200,raw)
        saved=json.loads(raw)
        self.assertTrue(saved["monitored"])
        self.assertFalse(saved["connector_enabled"])
        self.assertEqual(self.http("POST",path,save,headers)[0],409)
        self.stop()
        self.start(launcher=launcher)
        def inspect(sid):
            code,_,raw=self.http("POST",path,dict(request,locator="https://www.youtube.com/channel/"+sid),headers)
            self.assertEqual(code,200,raw)
            return json.loads(raw)["account"]
        self.assertEqual(inspect(first)["backfill_uploads"],5)
        self.assertEqual(inspect(second),saved["account"])
        self.assertEqual(saved["account"]["monitoring_reason"],"Watch for new uploads")
        self.assertEqual(saved["account"]["language"],"fr")
        self.assertEqual(saved["account"]["initial_mode"],"from_now")

    def test_extension_monitoring_requires_trusted_pinned_scope(self):
        # Keep the disposable connector paused: no real provider traffic.
        from docsrc.connectors.scheduler import Scheduler
        from docsrc.connectors.base import ScheduleDefinition
        with open_installation(self.state) as (i,db):
            Scheduler(Library(i,db)).configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",
                settings={"accounts":[{"author_url":"https://x.com/OfflineFixture"}]}))
        self.start(authentication="trusted")
        trusted={"X-Docsrc-Client":"1"}
        caps=json.loads(self.http("GET","/api/v2/capabilities",headers=trusted)[2])
        self.assertTrue(caps["author_monitoring"])
        pin={"X-Docsrc-Installation":caps["installation_id"],"X-Docsrc-Principal":caps["principal_id"]}
        route="/api/v2/collections/reference/monitoring/twitter/Fixture"
        code,_,raw=self.http("GET",route,headers=trusted|pin)
        self.assertEqual(code,200,raw)
        view=json.loads(raw)
        self.assertFalse(view["monitored"])
        self.assertEqual(self.http("GET",route,headers=trusted)[0],403)
        self.assertEqual(self.http("GET",route,headers=trusted|pin|{"Origin":"https://example.com"})[0],403)
        bearer=self.bearer()
        self.assertFalse(json.loads(self.http("GET","/api/v2/capabilities",headers=bearer)[2])["author_monitoring"])
        self.assertEqual(self.http("GET",route,headers=bearer)[0],403)
        body={"generation":view["generation"],"revision":view["revision"],"account":view["account"]}
        body["account"]["monitoring_reason"]="Fixture"
        for invalid in ({"unknown_setting":True},{"poll_interval_seconds":1}):
            bad={**body,"account":{**body["account"],**invalid}}
            self.assertEqual(self.http("POST",route,bad,trusted|pin)[0],422)
        code,_,raw=self.http("POST",route,body,trusted|pin)
        self.assertEqual(code,200,raw)
        saved=json.loads(raw)
        self.assertTrue(saved["monitored"])
        self.assertEqual(self.http("POST",route,body,trusted|pin)[0],409)
        # Firefox also echoes the full account when editing an existing source.
        edit={key:saved[key] for key in ("generation","revision","account")}
        edit["account"]["reply_criteria"]="normal"
        code,_,raw=self.http("POST",route,edit,trusted|pin)
        self.assertEqual(code,200,raw)
        self.assertEqual(json.loads(raw)["account"]["reply_criteria"],"normal")
        self.assertEqual(self.http("GET","/api/v2/connectors",headers=trusted)[0],403)

    def test_default_localhost_trusted_access_and_browser_fences(self):
        self.start(authentication=None)
        code,_,raw=self.http("GET","/api/v2/access")
        self.assertEqual((code,json.loads(raw)),(200,{"authentication":"trusted"}))
        self.assertEqual(self.http("GET","/api/v2/capabilities")[0],401)
        native={"X-Docsrc-Client":"1"}
        code,_,raw=self.http("GET","/api/v2/capabilities",headers=native)
        self.assertEqual(code,200)
        caps=json.loads(raw)
        self.assertTrue(caps["capture_only"])
        self.assertEqual(caps["principal_id"],"trusted-capture")
        self.assertEqual(caps["installation_id"],self.installation.id)
        pinned=native|{"X-Docsrc-Installation":self.installation.id,"X-Docsrc-Principal":"trusted-capture"}
        value=envelope("Credential-free fixture")
        self.assertEqual(self.http("POST","/api/v2/captures",value,native|{"Origin":"https://evil.example"})[0],403)
        self.assertEqual(self.http("POST","/api/v2/captures",value,pinned|{"X-Docsrc-Installation":"wrong"})[0],409)
        code,_,raw=self.http("POST","/api/v2/captures",value,pinned)
        self.assertEqual(code,202,raw)
        self.assertEqual(self.http("GET","/api/v2/captures/"+value["capture_id"],headers=pinned)[0],200)
        self.assertEqual(self.http("GET","/api/v2/library",headers=pinned)[0],403)
        self.assertEqual(self.http("POST","/api/v2/session",{},{"Origin":"https://evil.example"})[0],403)
        self.assertEqual(self.http("POST","/api/v2/session",{})[0],403)
        code,headers,raw=self.http("POST","/api/v2/session",{},{"Origin":self.origin})
        self.assertEqual(code,200,raw)
        self.cookie=headers["Set-Cookie"].split(";",1)[0]
        self.csrf=json.loads(raw)["csrf"]
        self.assertEqual(len(self.owner_call("GET","/api/v2/library")["items"]),1)
        self.assertEqual(self.http("POST","/api/v2/collections",{"display_name":"Biology"},{"Cookie":self.cookie,"Origin":self.origin})[0],403)
        create={"display_name":"Biology","request_id":str(uuid4())}
        biology=self.owner_call("POST","/api/v2/collections",create)["id"]
        self.assertEqual(biology,create["request_id"])
        self.assertEqual(self.owner_call("POST","/api/v2/collections",create),{"id":biology})
        self.assertEqual(self.owner_call("GET","/api/v2/collections"),
                         {"items":sorted([biology,"reference"]),"collection_names":{biology:"Biology"}})
        caps=json.loads(self.http("GET","/api/v2/capabilities",headers=pinned)[2])
        self.assertEqual({d["id"]:d["display_name"] for d in caps["destination_profiles"]},
                         {biology:"Biology","reference":"reference"})
        body=envelope("Biology fixture",requested_destination=biology)
        capture_path=f"/api/v2/collections/{biology}/captures"
        self.assertEqual(self.http("POST",capture_path,body,pinned)[0],202)
        self.assertEqual(self.http("GET",capture_path+"/"+body["capture_id"],headers=pinned)[0],200)
        self.assertTrue((self.installation.library/"biology").is_dir())
        self.assertEqual(self.http("GET","/api/v2/collections/reference/captures/"+body["capture_id"],headers=pinned)[0],404)
        self.assertEqual(self.http("GET","/api/v2/capabilities",headers=native|{"Host":"evil.example"})[0],400)

    def test_remote_cli_profiles_and_persistent_outbox(self):
        self.start(authentication=None)
        client_state=self.root/"remote-client"
        def remote(*args,success=True,env=None):
            result=subprocess.run([sys.executable,"-m","docsrc","--installation",str(client_state),*args],
                                  capture_output=True,text=True,env=env,timeout=40)
            self.assertEqual(result.returncode==0,success,result.stderr)
            return json.loads(result.stdout) if success else result.stderr
        original=remote("destinations","connect","primary",self.origin)
        self.assertEqual(original["collection"],"reference")
        self.assertEqual(original["principal"],"trusted-capture")
        receipt=remote("--destination","primary","add","--bookmark","https://example.org/paper")
        key=receipt["capture_id"]
        self.assertEqual(receipt["destination"],"reference")
        self.assertEqual(remote("--destination","primary","capture-status",key),receipt)
        with open(self.notes/"unmanaged-marker","w") as file:
            file.write("fixture")
        # Create a second collection using the existing local CLI socket.
        self.assertEqual(self.cli("collections","create","biology").returncode,0)
        remote("--collection","biology","destinations","connect","biology",self.origin)
        remote("--destination","biology","capture-status",key,success=False)
        second=remote("--destination","biology","stage","--bookmark","https://example.org/staged")
        self.assertEqual(second["destination"],"biology")
        self.assertEqual(len(remote("destinations","list")["items"]),2)
        self.assertFalse((client_state/"registry.sqlite3").exists())
        self.assertEqual(stat.S_IMODE((client_state/"remote-clients.json").stat().st_mode),0o600)
        # Stop the service before submitting. The exact bytes and original
        # identity remain pending across CLI invocations, without a local DB.
        self.stop()
        error=remote("--destination","primary","add","--bookmark","https://example.org/uncertain",success=False)
        self.assertIn("no local fallback",error)
        pending=remote("destinations","list")["pending"]
        self.assertEqual(pending["name"],"primary")
        self.assertEqual(remote("destinations","list")["pending"],pending)
        remote("destinations","remove","primary",success=False)
        remote("--destination","biology","retry-remote",success=False)
        remote("--destination","primary","discard-remote","--confirm",pending["request_id"])
        self.assertIsNone(remote("destinations","list")["pending"])

    def test_remote_cli_capture_credentials_are_optional_and_not_stored(self):
        self.start(authentication="required")
        client_state=self.root/"remote-credentials"
        def remote(*args,success=True,env=None):
            result=subprocess.run([sys.executable,"-m","docsrc","--installation",str(client_state),*args],
                                  capture_output=True,text=True,env=env,timeout=40)
            self.assertEqual(result.returncode==0,success,result.stderr)
            return json.loads(result.stdout) if success else result.stderr
        remote("destinations","connect","auth",self.origin,success=False)
        env={**os.environ,"DOCSRC_TEST_CAPTURE":self.capture["token"]}
        profile=remote("destinations","connect","auth",self.origin,"--token-env","DOCSRC_TEST_CAPTURE",env=env)
        self.assertEqual(profile["principal"],"capture-"+self.capture["credential_id"])
        remote("--destination","auth","add","--bookmark","https://example.org/authorized",env=env)
        self.assertNotIn(self.capture["token"],(client_state/"remote-clients.json").read_text())
        self.assertFalse((client_state/"registry.sqlite3").exists())

    def test_remote_research_is_collection_scoped_and_read_only(self):
        from docsrc.core.collections import create_collection,local_collection_actor
        from docsrc.core.models import Artifact,DocumentMetadata,DocumentPacket,Provenance,DocumentIdentity
        from docsrc.core.semantic import Taxonomy,Topic
        from docsrc.core.semantic_registry import SemanticRegistry
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            create_collection(db,"private",library=i.library)
            def saved(collection,key,body):
                packet=DocumentPacket(DocumentIdentity("file",key),DocumentMetadata(key,authors=("HF",)),
                    body.encode(),(Artifact("original",key+".txt","text/plain",body.encode()),),
                    "full_text",Provenance("supplied-document",datetime.now(timezone.utc)))
                return lib.save(local_collection_actor(db,collection),IntakeRequest(key,collection,AdmissionPolicy.AUTO_SAVE,packet))
            first=saved("reference","funding","Banks struggle to roll offshore liabilities.")
            saved("private","secret","Private collection dollar liquidity material.")
            reader=Credentials(db).create("reader","research fixture",collection="reference")
            other_reader=Credentials(db).create("reader","other principal",collection="reference")
            reg=SemanticRegistry(db)
            topic=Topic("a"*32,"liquidity","Dollar liquidity","Funding markets")
            revision=reg.replace_taxonomy(LOCAL_OWNER,"reference",0,Taxonomy((topic,)))
            job=reg.claim(LOCAL_OWNER,"reference",revision,(first.version_id,),"mock")
            reg.complete(LOCAL_OWNER,"reference",job.id,{"documents":[
                {"version_id":first.version_id,"topic_ids":[topic.id],"summary":"Funding constraints."}]})
        self.start()
        client=self.root/"reader-client"
        env={**os.environ,"DOCSRC_RESEARCH_TEST":reader["token"]}
        def remote(*args,success=True,environment=env):
            result=subprocess.run([sys.executable,"-m","docsrc","--installation",str(client),*args],
                capture_output=True,text=True,env=environment,timeout=40)
            self.assertEqual(result.returncode==0,success,result.stderr)
            return result
        profile=json.loads(remote("destinations","connect","research",self.origin,"--read-only",
                                  "--token-env","DOCSRC_RESEARCH_TEST").stdout)
        self.assertEqual(profile["principal"],"reader-"+reader["credential_id"])
        self.assertEqual(profile["collection"],"reference")
        self.assertNotIn(reader["token"],(client/"remote-clients.json").read_text())
        self.assertFalse((client/"registry.sqlite3").exists())
        search=json.loads(remote("--destination","research","search","dollar liquidity","--author","HF").stdout)
        self.assertEqual([r["source_id"] for r in search["items"]],[first.document_id])
        local=self.cli("--collection","reference","search","dollar liquidity","--author","HF")
        self.assertEqual(local.returncode,0,local.stderr)
        self.assertEqual(search,json.loads(local.stdout))
        export=remote("--destination","research","get","--author","HF","--topic","liquidity","--tokens","5000")
        local=self.cli("--collection","reference","get","--author","HF","--topic","liquidity","--tokens","5000")
        self.assertEqual(local.returncode,0,local.stderr)
        self.assertEqual(export.stdout,local.stdout.decode())
        self.assertIn("Banks struggle",export.stdout)
        self.assertIn(first.version_id,export.stdout)
        self.assertNotIn("Private collection",export.stdout)
        self.assertEqual(json.loads(export.stderr)["sources"],1)
        remote("--destination","research","add","--bookmark","https://example.org/a",success=False)
        remote("--destination","research","get","--checkpoint","bad",success=False)
        remote("--destination","research","get","--output",str(client/"bad.md"),success=False)
        remote("--collection","private","--destination","research","search","secret",success=False)
        remote("--destination","research","search","funding",success=False,
               environment={**env,"DOCSRC_RESEARCH_TEST":other_reader["token"]})
        token=self.bearer(reader)
        pin=token|{"X-Docsrc-Installation":self.installation.id,"X-Docsrc-Principal":profile["principal"]}
        base="/api/v2/collections/reference/research/"
        self.assertEqual(self.http("POST",base+"search",{"query":"liquidity"},pin)[0],200)
        self.assertEqual(self.http("POST",base+"export",{"tokens":5000},pin)[0],200)
        self.assertEqual(self.http("POST",base+"export",{"checkpoint":"bad"},pin)[0],422)
        self.assertEqual(self.http("POST",base+"export",{"output_path":"/tmp/bad"},pin)[0],422)
        self.assertEqual(self.http("POST",base+"search",{},token)[0],403)
        self.assertEqual(self.http("POST",base+"search",{},pin|{"X-Docsrc-Installation":"wrong"})[0],409)
        self.assertEqual(self.http("POST","/api/v2/collections/private/research/search",{},pin)[0],403)
        self.assertEqual(self.http("GET","/api/v2/research/capabilities",headers=self.bearer())[0],403)
        self.assertEqual(self.http("POST",base+"export",{},self.bearer())[0],403)
        for path in ("/api/v2/capabilities","/api/v2/library","/api/v2/staging","/api/v2/operations","/api/v2/consumers"):
            self.assertEqual(self.http("GET",path,headers=token)[0],403)
        self.assertEqual(self.http("POST","/api/v2/captures",envelope("not allowed"),token)[0],403)
        self.assertEqual(self.http("POST","/api/v2/session",{},token|{"Origin":self.origin})[0],403)
        self.login()
        owner=self.owner_call("POST",base+"export",{"topics":["liquidity"],"tokens":5000})
        self.assertIn("Banks struggle",owner["result"]["markdown"])
        self.assertEqual(self.cli("auth","revoke",reader["credential_id"]).returncode,0)
        self.assertEqual(self.http("POST",base+"search",{},pin)[0],401)
        remote("--destination","research","get",success=False)
        self.stop()
        with open_installation(self.state) as (_,db):
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events").fetchone()[0],2)
            self.assertEqual(db.execute("SELECT count(*) FROM export_checkpoints").fetchone()[0],0)

    def test_cli_metadata_reads_committed_wal_during_offline_writer(self):
        from docsrc.core.installation import open_read_snapshot
        from docsrc.core.collections import create_collection
        with open_installation(self.state) as (i,db):
            create_collection(db,"committed",library=self.notes)
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO collections VALUES ('uncommitted')")
            with open_read_snapshot(self.state) as (_,reader):
                self.assertEqual([r[0] for r in reader.execute("SELECT id FROM collections ORDER BY id")],
                                 ["committed","reference"])
                with self.assertRaises(sqlite3.OperationalError):
                    reader.execute("INSERT INTO collections VALUES ('illegal')")
            result=self.cli("collections","list")
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(json.loads(result.stdout)["items"],["committed","reference"])
            result=self.cli("--collection","reference","status")
            self.assertEqual(result.returncode,0,result.stderr)
            result=self.cli("--collection","reference","library","list")
            self.assertEqual(result.returncode,0,result.stderr)
            result=self.cli("--collection","reference","operations")
            self.assertEqual(result.returncode,0,result.stderr)
            for command in (("review","list"),("get",)):
                result=self.cli("--collection","reference",*command)
                self.assertEqual(result.returncode,0,result.stderr)
            self.assertNotEqual(self.cli("collections","create","second-writer").returncode,0)
            db.rollback()

    def test_http_and_cli_reads_during_blocked_service_writer(self):
        from concurrent.futures import ThreadPoolExecutor
        # Block an actual scheduler operation on the writer thread, keeping
        # an uncommitted SQLite write open. Reads must not queue behind it.
        launcher = """
import sys,time
from pathlib import Path
from docsrc.connectors.scheduler import Scheduler
from docsrc.server.runtime import serve
state=Path(sys.argv[1])
original=Scheduler.run_due_steps
def blocking(self,*args,**kwargs):
    trigger=state/"test-trigger"
    if trigger.exists():
        trigger.unlink()
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("INSERT INTO collections VALUES ('uncommitted')")
        (state/"test-started").touch()
        try:
            deadline=time.monotonic()+12
            while not (state/"test-release").exists() and time.monotonic()<deadline:
                time.sleep(.02)
        finally:
            self.db.rollback()
    return (yield from original(self,*args,**kwargs))
Scheduler.run_due_steps=blocking
serve(state,0,authentication="required")
"""
        self.start(launcher=launcher)
        self.login()
        # Keep the scheduler active with a configured connector that makes no network requests.
        self.owner_call("POST","/api/v2/connectors/configure",{"definition":{
            "kind":"rss","settings":{"endpoint":"https://example.org/feed"},
        }})
        (self.state/"test-trigger").touch()
        release=self.state/"test-release"
        self.addCleanup(release.touch)
        deadline=time.monotonic()+5
        while not (self.state/"test-started").exists() and time.monotonic()<deadline:
            time.sleep(.02)
        self.assertTrue((self.state/"test-started").exists())
        try:
            began=time.monotonic()
            self.assertEqual(self.owner_call("GET","/api/v2/collections")["items"],["reference"])
            self.assertEqual(self.owner_call("GET","/api/v2/overview")["documents"],0)
            for path in ("staging/classification","staging/classification/results","captures","connectors","connectors/activity?days=all",
                         "sources","consumers","settings","operations","index/status"):
                with self.subTest(path=path):
                    self.owner_call("GET","/api/v2/"+path)
            self.assertEqual(self.owner_call("POST","/api/v2/library/search",{"query":"fixture"})["items"],[])
            self.assertEqual(self.owner_call("GET","/api/v2/sources/library-authors")["items"],[])
            # The session store is synchronized and authentication is based
            # on committed metadata, even during a blocked writer transaction.
            self.login()
            self.assertEqual(self.owner_call("GET","/api/v2/staging")["items"],[])
            self.assertEqual(self.owner_call("GET","/api/v2/index/reviews")["items"],[])
            self.assertEqual(self.http("GET","/api/v2/collections",headers=self.bearer())[0],403)
            self.assertEqual(self.http("GET","/api/v2/collections")[0],401)
            cli=self.cli("collections","list")
            self.assertEqual(cli.returncode,0,cli.stderr)
            self.assertEqual(json.loads(cli.stdout)["items"],["reference"])
            self.assertLess(time.monotonic()-began,6)
            with ThreadPoolExecutor(max_workers=1) as pool:
                queued=pool.submit(self.owner_call,"POST","/api/v2/collections",{"display_name":"New collection"})
                try:
                    time.sleep(.25)
                    self.assertFalse(queued.done())
                    self.assertEqual(self.owner_call("GET","/api/v2/collections")["items"],["reference"])
                finally:
                    release.touch()
                created=queued.result(timeout=10)["id"]
            self.assertEqual(UUID(created).version,4)
            self.assertEqual(self.owner_call("GET","/api/v2/collections")["items"],sorted([created,"reference"]))
        finally:
            release.touch()

    def test_independent_http_cli_and_staged_acquisitions_overlap(self):
        from concurrent.futures import ThreadPoolExecutor
        launcher="""
import json,os,sys,time
from pathlib import Path
from docsrc.acquisition import tweet
from docsrc.server.runtime import serve
state=Path(sys.argv[1])
os.environ["DOCSRC_CAPTURE_WORKERS"]="2"
def transport(url,**kwargs):
    sid=url.split("/thread/")[1]
    if sid in {"41","43","45"}:
        (state/sid).touch()
        deadline=time.monotonic()+15
        while not (state/"release").exists():
            if time.monotonic()>deadline:
                raise AssertionError("unrelated work blocked on fixture")
            time.sleep(.02)
    node={"id":sid,"url":"https://x.com/fixture/status/"+sid,"text":"Fixture "+sid,
          "author":{"screen_name":"fixture"},"lang":"en"}
    return json.dumps({"code":200,"status":node,"thread":[node]}).encode()
tweet.live_http=transport
serve(state,0,authentication="required")
"""
        self.start(launcher=launcher)
        self.login()
        def capture(sid,handling="retain"):
            return self.capture_call(envelope(sensitivity="public",items=[{
                "item_id":"1","locator":"https://x.com/fixture/status/"+sid,"profile_hint":"tweet",
                "capture_intent":"link_only","acquisition_policy":"server_if_allowed",
                "handling_intent":handling,"metadata":{"status_id":sid,"tweet_media":"none"}}]))
        def wait_until(check):
            deadline=time.monotonic()+5
            while not check():
                self.assertLess(time.monotonic(),deadline,"unrelated operation blocked")
                time.sleep(.03)
        with ThreadPoolExecutor(4) as pool:
            try:
                browser=pool.submit(capture,"41")
                wait_until((self.state/"41").exists)
                cli=pool.submit(self.cli,"add","https://x.com/fixture/status/43")
                wait_until((self.state/"43").exists)
                capture("45","stage")
                wait_until((self.state/"45").exists)
                fast=pool.submit(capture,"42")
                self.assertEqual(fast.result(timeout=4)["items"][0]["processing_state"],"registered")
                (self.root/"parallel.txt").write_text("Separate CLI fixture")
                other=pool.submit(self.cli,"add","parallel.txt",cwd=self.root).result(timeout=4)
                self.assertEqual(other.returncode,0,other.stderr)
                self.assertEqual(json.loads(other.stdout)["status"],"saved")
                capture("46","stage")
                def staged():
                    return sorted(item["retrieval"] for item in self.owner_call("GET","/api/v2/staging")["items"])
                wait_until(lambda:staged()==["acquiring","ready"])
                self.assertFalse(browser.done())
                self.assertFalse(cli.done())
            finally:
                (self.state/"release").touch()
            self.assertEqual(browser.result(timeout=4)["items"][0]["processing_state"],"registered")
            result=cli.result(timeout=4)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"],"saved")
            wait_until(lambda:staged()==["ready","ready"])

    def test_model_preparation_leaves_writer_available(self):
        from concurrent.futures import ThreadPoolExecutor
        self.start(launcher="""
import sys,time
from pathlib import Path
from docsrc.acquisition import dispatch
from docsrc.core.commands import CoreError
from docsrc.server.runtime import serve
state=Path(sys.argv[1])
def model(*args):
    (state/"checking").touch()
    deadline=time.monotonic()+12
    while not (state/"release").exists() and time.monotonic()<deadline:
        time.sleep(.02)
    raise CoreError("fixture model unavailable")
dispatch.local_model=model
serve(state,0,authentication="required")
""")
        (self.root/"input.wav").write_bytes(b"synthetic audio")
        (self.root/"other.txt").write_text("Independent document")
        with ThreadPoolExecutor(2) as pool:
            slow=pool.submit(self.cli,"add","--profile","audio","input.wav",cwd=self.root)
            try:
                deadline=time.monotonic()+5
                while not (self.state/"checking").exists():
                    if slow.done():
                        self.fail(slow.result())
                    self.assertLess(time.monotonic(),deadline)
                    time.sleep(.03)
                result=pool.submit(self.cli,"add","other.txt",cwd=self.root).result(timeout=4)
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertEqual(json.loads(result.stdout)["status"],"saved")
                self.assertFalse(slow.done())
            finally:
                (self.state/"release").touch()
            self.assertIn(b"fixture model unavailable",slow.result(timeout=4).stdout)

    def test_incomplete_http_and_local_frames_do_not_occupy_writer(self):
        self.start()
        headers=self.login()
        body=json.dumps({"display_name":"Later rename","revision":0}).encode()
        headers.update({"Content-Type":"application/json","Content-Length":str(len(body))})
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as local:
            local.connect(str(self.state/"service.sock"))
            local.sendall(b"\x00")
            pending=http.client.HTTPConnection(self.host,self.port,timeout=5)
            try:
                pending.request("POST","/api/v2/collections/reference/name",body[:-1],headers)
                time.sleep(.2)
                started=time.monotonic()
                self.assertEqual(self.capture_call(envelope())["items"][0]["processing_state"],"registered")
                created=self.cli("collections","create","parallel")
                self.assertEqual(created.returncode,0,created.stderr)
                self.assertLess(time.monotonic()-started,4)
                pending.send(body[-1:])
                self.assertEqual(pending.getresponse().status,200)
            finally:
                pending.close()

    def test_saved_client_defaults_route_to_explicit_service(self):
        self.assertEqual(self.cli("collections","create","finance").returncode,0)
        self.start()
        env=dict(os.environ,XDG_CONFIG_HOME=str(self.root/"client-config"))
        env.pop("DOCSRC_INSTALLATION",None)
        def run(*args):
            result=subprocess.run([sys.executable,"-m","docsrc",*args],env=env,
                                  capture_output=True,text=True,timeout=20)
            self.assertEqual(result.returncode,0,result.stderr)
            return json.loads(result.stdout)
        run("--installation",str(self.state),"--collection","finance","config","use")
        paper=self.root/"paper.md"
        paper.write_text("A routed paper")
        run("add",str(paper))
        self.assertEqual(len(run("library","list")),1)
        self.assertEqual(run("--collection","reference","library","list"),[])

    def test_real_service_cli_parity_and_writer_fence(self):
        before=self.root/"before.txt"
        before.write_bytes(b"Offline fixture")
        old=self.cli("add",str(before),"--request-id","offline")
        self.assertEqual(old.returncode,0,old.stderr)
        self.start()
        self.assertEqual(stat.S_IMODE((self.state/"service.json").stat().st_mode),0o600)
        self.assertEqual(stat.S_IMODE((self.state/"service.sock").stat().st_mode),0o600)
        with self.assertRaises(WriterActive):
            with open_installation(self.state):
                pass
        after=self.root/"after.txt"
        after.write_bytes(b"Online fixture")
        result=self.cli("add","after.txt","--request-id","online",cwd=self.root)
        self.assertEqual(result.returncode,0,result.stderr)
        saved=json.loads(result.stdout)
        self.assertIn(b"Online fixture",self.cli("library","show",saved["source_id"]).stdout)
        self.assertEqual(len(json.loads(self.cli("library","list").stdout)),2)
        self.assertIn(b"Offline fixture",self.cli("get").stdout)
        self.login()
        rows=self.owner_call("GET","/api/v2/library")["items"]
        self.assertEqual(len(rows),2)
        self.assertEqual(self.owner_call("GET","/api/v2/overview")["installation_id"],self.installation.id)
        # A held lock without a working descriptor is an uncertain outcome,
        # not permission to fall back to a second local writer.
        descriptor=self.state/"service.json"
        data=descriptor.read_bytes()
        descriptor.unlink()
        blocked=self.cli("add",str(after),"--request-id","must-not-write")
        self.assertNotEqual(blocked.returncode,0)
        self.assertIn(b"no local fallback",blocked.stderr)
        descriptor.write_bytes(data)
        descriptor.chmod(0o600)
        self.assertEqual(len(json.loads(self.cli("library","list").stdout)),2)
        self.stop()
        self.assertFalse(descriptor.exists())
        self.assertEqual(len(json.loads(self.cli("library","list").stdout)),2)

    def test_local_and_lan_listener_policy(self):
        self.assertEqual(listener_address(),"127.0.0.1")
        for ip in ("10.1.2.3","172.16.0.2","172.31.1.2","192.168.1.50"):
            self.assertEqual(listener_address(ip),ip)
            self.assertTrue(allowed_peer(ip,"192.168.2.3"))
            self.assertFalse(allowed_peer(ip,"8.8.8.8"))
        for ip in ("0.0.0.0","127.0.0.1","8.8.8.8","172.32.0.1","192.169.0.1","169.254.1.2","::","server.local"):
            with self.assertRaises(ValueError):
                listener_address(ip)
        self.start()
        alias="localhost:"+str(self.port)
        origin="http://"+alias
        self.assertEqual(self.http("GET","/",headers={"Host":alias})[0],200)
        self.assertEqual(self.http("POST","/api/v2/session",{},self.bearer(self.owner)|{"Host":alias,"Origin":origin})[0],200)
        self.assertEqual(self.http("POST","/api/v2/session",{},self.bearer(self.owner)|{"Host":alias,"Origin":self.origin})[0],403)

    def test_private_lan_capture_and_owner_session(self):
        # CI fixture only: choose a local RFC1918 interface, without probing
        # any external host or enabling an unrestricted wildcard listener.
        try:
            addresses=socket.gethostbyname_ex(socket.gethostname())[2]
        except OSError:
            addresses=[]
        address=next((ip for ip in addresses if private_ipv4(ip)),None)
        if not address:
            self.skipTest("no private IPv4 fixture interface")
        self.start(lan=address)
        self.assertEqual(self.host,address)
        self.assertEqual(self.http("GET","/",headers={"Host":"untrusted.example"})[0],400)
        self.assertEqual(self.capture_call(envelope())["items"][0]["processing_state"],"registered")
        self.login()
        data=self.owner_call("GET","/api/v2/settings")
        self.assertTrue(data["lan_http"])
        self.assertEqual(data["origin"],self.origin)
        self.assertEqual(len(json.loads(self.cli("library","list").stdout)),1)

    def test_connector_configuration_is_owner_only_and_paused_by_default(self):
        self.start()
        self.assertEqual(self.http("GET","/api/v2/connectors",headers=self.bearer())[0],403)
        self.login()
        catalogue=self.owner_call("GET","/api/v2/connectors")
        self.assertEqual({k["kind"] for k in catalogue["kinds"]},{"rss","pubmed","twitter","youtube","substack","reddit"})
        reddit=next(k for k in catalogue["kinds"] if k["kind"]=="reddit")
        self.assertEqual(reddit["start_modes"],["from_now","backfill"])
        self.assertFalse(reddit["historical_archive"])
        self.assertIn("accounts",reddit["settings_schema"]["properties"])
        heartbeat=self.owner_call("GET","/api/v2/connectors/status")["scheduler"]
        self.assertEqual(set(heartbeat),{"last_check","last_completed_check","checking","delayed","error_code","paused"})
        self.assertTrue(heartbeat["paused"])
        self.assertIsNone(heartbeat["last_check"])
        self.assertFalse(heartbeat["delayed"])
        definition={"kind":"rss","settings":{"endpoint":"https://example.org/feed"}}
        created=self.owner_call("POST","/api/v2/connectors/configure",{"definition":definition})
        self.assertFalse(created["enabled"])
        self.assertEqual(created["revision"],1)
        # A new unspecified connector inherits the collection's review
        # default; it no longer hard-codes the legacy Stage admission.
        self.assertIsNone(created["definition"]["admission_default"])
        self.assertEqual(catalogue["classifier"]["config"]["defaults"]["admission"],"review")
        self.assertFalse(catalogue["classifier"]["config"]["enabled"])
        self.assertEqual(self.owner_call("GET","/api/v2/overview")["scheduler"],"idle")
        self.assertEqual(created["id"],"reference-rss")
        self.assertEqual(json.loads(self.cli("connectors","list").stdout)["items"][0]["id"],"reference-rss")
        self.assertNotIn("id",created["definition"])
        self.assertNotIn("label",created["definition"])
        self.assertEqual(self.owner_call("GET","/api/v2/connectors")["items"][0]["last_attempt"],None)
        until = time.monotonic() + 5
        while time.monotonic() < until:
            heartbeat = self.owner_call("GET","/api/v2/connectors/status")["scheduler"]
            if not heartbeat["paused"] and heartbeat["last_completed_check"]:
                break
            time.sleep(.1)
        self.assertFalse(heartbeat["paused"])
        self.assertIsNotNone(heartbeat["last_completed_check"])
        configured=self.owner_call("POST","/api/v2/connectors/classifier",{
            "revision":catalogue["classifier"]["revision"],
            "config":{**catalogue["classifier"]["config"],"enabled":True,"allow_hosted":True}})
        self.owner_call("POST","/api/v2/connectors/"+created["id"]+"/actions",{
            "revision":created["revision"],"generation":created["generation"],
            "action":"remove_source","author_url":"https://example.org/feed"})
        status=self.owner_call("GET","/api/v2/connectors/status")
        self.assertEqual(status["items"],[])
        self.assertEqual(status["classifier"]["revision"],configured["revision"])
        self.assertTrue(status["classifier"]["config"]["enabled"])
        self.assertIsNone(status["classifier"]["last_run"])
        snapshot=status["scheduler"]
        self.assertTrue(snapshot["paused"])
        self.assertFalse(snapshot["checking"])
        time.sleep(1.1)
        self.assertEqual(self.owner_call("GET","/api/v2/connectors/status")["scheduler"], snapshot)
        recreated=self.owner_call("POST","/api/v2/connectors/configure",{"definition":definition})
        self.assertEqual(recreated["id"],created["id"])
        self.assertNotEqual(recreated["generation"],created["generation"])

    def test_browser_youtube_audio_fallback_is_scoped_to_public_video_lookup(self):
        from docsrc.server.capture import Capture, _prepare

        url="https://youtu.be/abcdefghijk"
        item={"item_id":"1","kind":"web_capture","locator":url,"capture_intent":"link_only",
              "acquisition_policy":"server_if_allowed","profile_hint":"youtube","youtube_audio_fallback":True}
        received=datetime.now(timezone.utc).isoformat()

        def prepare(value, sensitivity="public"):
            model=Capture.model_validate(envelope(items=[value],sensitivity=sensitivity))
            return _prepare(model,LOCAL_OWNER,received_at=received)[0].input

        request=prepare(item)
        self.assertTrue(request.youtube_audio_fallback)
        self.assertEqual(request.locator,url)
        self.assertEqual(json.loads(request.observation_assets[0].data)["locator"],url)
        self.assertFalse(prepare({k:v for k,v in item.items() if k!="youtube_audio_fallback"}).youtube_audio_fallback)
        with self.assertRaisesRegex(ValueError,"public YouTube video"):
            prepare(item,"restricted")
        with self.assertRaisesRegex(ValueError,"public YouTube video"):
            prepare({**item,"locator":"https://example.org/article","profile_hint":"article"})
        with self.assertRaisesRegex(ValueError,"public YouTube video"):
            prepare({**item,"capture_intent":"bookmark","acquisition_policy":"none"})

        large={k:v for k,v in item.items() if k!="youtube_audio_fallback"} | {"large_media_override":True}
        request=prepare(large)
        self.assertTrue(request.large_media_override)
        self.assertTrue(request.youtube_audio_fallback)
        with self.assertRaisesRegex(ValueError,"media size override"):
            prepare(large,"restricted")
        with self.assertRaisesRegex(ValueError,"media size override"):
            prepare({**large,"locator":"https://example.org/article","profile_hint":"article"})

    def test_x_article_capture_saves_visible_body_and_images_instead_of_native_teaser(self):
        from docsrc.core.models import DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance
        url="https://x.com/fixture/status/42"
        image="https://pbs.twimg.com/media/fixture.png"
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            teaser=DocumentPacket(DocumentIdentity("tweet_status","42"),DocumentMetadata("Tweet teaser",source_url=url),
                b"Teaser only",(),"partial",Provenance("fixture",datetime.now(timezone.utc)))
            lib.save(LOCAL_OWNER,IntakeRequest("prior-teaser","reference",AdmissionPolicy.AUTO_SAVE,teaser))
        launcher=f"""
import sys
from pathlib import Path
from docsrc.acquisition import x_article
from docsrc.core import intake
from docsrc.server.runtime import serve
PNG={PNG!r}
state=Path(sys.argv[1])
def media(url, limit, *, transport):
    assert url == "https://pbs.twimg.com/media/fixture.png"
    with (state/"fixture-image-requests").open("a") as f:
        f.write("image\\n")
    return url,"image/png",PNG
def unrequested(*args, **kwargs):
    raise AssertionError("Article capture must not retrieve the native tweet")
x_article.fetch_staged_tweet_image=media
intake.produce=unrequested
serve(state,0,authentication="required")
"""
        self.start(launcher=launcher)
        self.login()
        item={"item_id":"1","kind":"web_capture","locator":url,"capture_intent":"page",
              "acquisition_policy":"server_if_allowed","profile_hint":"tweet",
              "metadata":{"title":"Fixture X Article","author":"@fixture","status_id":"42"},
              "snapshot":{"scope":"article_extract","format":"markdown","extractor":"x_article_dom",
                          "extractor_version":"1","content":f"First paragraph\n\n![Article image](<{image}>)\n\n"
                          "Last paragraph\n<script>literal text</script>\n"
                          "![Article image](<https://pbs.twimg.com/media/untrusted?token=fixture>)"}}
        text_only={**item,"acquisition_policy":"none",
                   "snapshot":{**item["snapshot"],"content":"First paragraph\n\nLast paragraph"}}
        prior=self.capture_call(envelope(items=[text_only],sensitivity="public"))["items"][0]
        value=envelope(items=[item],sensitivity="public")
        saved=self.capture_call(value)
        self.assertEqual(self.capture_call(value),saved)
        self.assertEqual(saved["items"][0]["accepted_scope"],"article_extract")
        rows={str(UUID(r["version_id"])):r for r in self.owner_call("GET","/api/v2/library")["items"]}
        self.assertIn(prior["source_version_id"],rows)
        self.assertNotEqual(prior["source_version_id"],saved["items"][0]["source_version_id"])
        row=rows[saved["items"][0]["source_version_id"]]
        base=f"/api/v2/library/{row['source_id']}/versions/{row['version_id']}"
        markdown=self.owner_call("GET",base+"/markdown").decode()
        self.assertIn("First paragraph",markdown)
        self.assertIn("Last paragraph",markdown)
        self.assertIn("![Article image](",markdown)
        self.assertNotIn("<script>",markdown)
        self.assertNotIn("Teaser only",markdown)
        assets=self.owner_call("GET",base+"/artifacts")["items"]
        media=next(asset for asset in assets if asset["role"]=="media")
        self.assertEqual(self.owner_call("GET",base+"/image?"+urlencode(dict(role="media",name=media["name"]))),PNG)
        preview=self.owner_call("GET",base+"/preview")
        self.assertEqual(preview["images"],[{"role":"media","name":media["name"]}])
        inline_image=["p",[["img",[],{"image":0,"alt":"Article image"}]]]
        self.assertIn(inline_image,preview["nodes"])
        cards=self.owner_call("POST","/api/v2/library/search",{"dashboard_previews":True})["items"]
        article_card=next(card for card in cards if card["version_id"]==row["version_id"])
        self.assertIn(inline_image,article_card["preview"]["nodes"])
        stage={**item,"handling_intent":"stage","snapshot":{**item["snapshot"],
               "content":item["snapshot"]["content"]+"\nMore article text."}}
        staged=self.capture_call(envelope(items=[stage],sensitivity="public"))
        self.assertEqual(staged["items"][0]["reference_state"],"staged")
        restricted={**item,"acquisition_policy":"none","metadata":{**item["metadata"],"title":"Restricted article"},
                    "snapshot":{**item["snapshot"],"content":item["snapshot"]["content"]+"\nRestricted copy.\n\n"
                                "![Article image](<https://x.com/fixture/article/42/media/101>)"}}
        self.capture_call(envelope(items=[restricted],sensitivity="restricted"))
        linked=next(r for r in self.owner_call("GET","/api/v2/library")["items"] if r["metadata"]["title"]=="Restricted article")
        linked_preview=self.owner_call("GET",f"/api/v2/library/{linked['source_id']}/versions/{linked['version_id']}/preview")
        self.assertEqual(linked_preview["images"],[])
        self.assertIn("View image on X",json.dumps(linked_preview["nodes"]))
        self.assertIn("https://x.com/fixture/article/42/media/101",json.dumps(linked_preview["nodes"]))
        self.assertEqual((self.state/"fixture-image-requests").read_text(),"image\nimage\n")
        direct={**restricted,"locator":"https://x.com/i/article/137","profile_hint":"article",
                "metadata":{"title":"Direct X Article","article_id":"137"}}
        self.assertEqual(self.capture_call(envelope(items=[direct],sensitivity="restricted"))["items"][0]["accepted_scope"],
                         "article_extract")
        bad={**direct,"metadata":{**direct["metadata"],"article_id":"138"}}
        self.assertEqual(self.http("POST","/api/v2/captures",envelope(items=[bad],sensitivity="restricted"),self.bearer())[0],422)
        named={**direct,"locator":"https://x.com/fixture/article/137"}
        self.assertEqual(self.capture_call(envelope(items=[named],sensitivity="restricted"))["items"][0]["accepted_scope"],
                         "article_extract")

    def test_public_x_article_recovery_upgrades_an_existing_text_only_capture(self):
        url="https://x.com/fixture/status/42"
        text="Opening paragraph.\n\nChart caption.\n\nClosing paragraph."
        launcher=f"""
import json
from pathlib import Path
from sys import argv
from docsrc.acquisition import x_article
from docsrc.server.runtime import serve

state=Path(argv[1])
png={PNG!r}
def entry(media_id, slug):
    return {{"media_id":media_id,"media_info":{{"__typename":"ApiImage",
            "original_img_url":f"https://pbs.twimg.com/media/{{slug}}.png"}}}}
article={{"cover_media":entry("100","cover"),"media_entities":[entry("102","extra"),entry("101","chart")],
         "content":{{"blocks":[{{"type":"unstyled","text":"Opening paragraph."}},
                    {{"type":"atomic","text":" ","entityRanges":[{{"key":0}}]}},
                    {{"type":"unstyled","text":"Chart caption."}}],
                    "entityMap":[{{"key":"0","value":{{"type":"MEDIA","data":{{"mediaItems":[{{"mediaId":"101"}}]}}}}}}]}}}}
bounded_transport=x_article._bounded_transport
def response(url, *, media, retries, limit):
    with (state/"article-recovery-requests").open("a") as out:
        out.write(url.split("?",1)[0]+"\\n")
    if media:
        assert url.startswith("https://pbs.twimg.com/media/")
        return png
    assert url=="https://api.fxtwitter.com/i/status/42"
    return json.dumps({{"code":200,"tweet":{{"id":"42","url":{url!r},"text":"Provider teaser",
        "author":{{"screen_name":"fixture"}},"created_at":"2026-11-01T10:00:00Z","article":article}}}}).encode()
x_article._bounded_transport=lambda budget: bounded_transport(budget,request_transport=response)
serve(state,0,authentication="required")
"""
        self.start(launcher=launcher)
        self.login()
        item={"item_id":"1","kind":"web_capture","locator":url,"capture_intent":"page",
              "acquisition_policy":"none","profile_hint":"tweet","metadata":{"status_id":"42","title":"Article"},
              "snapshot":{"scope":"article_extract","format":"markdown","extractor":"x_article_dom",
                          "extractor_version":"1","content":text}}
        prior=self.capture_call(envelope(items=[item],sensitivity="public"))["items"][0]
        row=self.owner_call("GET","/api/v2/library")["items"][0]
        requests=self.state/"article-recovery-requests"
        self.assertFalse(requests.exists())
        value=envelope(items=[{**item,"acquisition_policy":"server_if_allowed"}],sensitivity="public")
        result=self.capture_call(value)
        self.assertEqual(self.capture_call(value),result)
        rows=self.owner_call("GET","/api/v2/library")["items"]
        self.assertEqual([r["source_id"] for r in rows],[row["source_id"]])
        self.assertNotEqual(result["items"][0]["source_version_id"],prior["source_version_id"])
        base=f"/api/v2/library/{rows[0]['source_id']}/versions/{rows[0]['version_id']}"
        markdown=self.owner_call("GET",base+"/markdown").decode()
        before,between,after,_=markdown.split("![Article image]")
        self.assertNotIn("Opening paragraph",before)
        self.assertIn("Opening paragraph",between)
        self.assertIn("Chart caption",after)
        self.assertIn("Closing paragraph",after)
        self.assertNotIn("Provider teaser",markdown)
        self.assertEqual(len(self.owner_call("GET",base+"/preview")["images"]),1)
        self.assertEqual(requests.read_text().splitlines(),[
            "https://api.fxtwitter.com/i/status/42",
            "https://pbs.twimg.com/media/cover.png",
            "https://pbs.twimg.com/media/chart.png",
            "https://pbs.twimg.com/media/extra.png",
        ])

    def test_archive_control_and_quota_are_owner_only(self):
        self.start()
        response_route="/api/v2/connectors/errors/"+"1"*32
        self.assertEqual(self.http("GET",response_route,headers=self.bearer())[0],403)
        quota={"provider":"substack","requests_per_hour":120,"share_percent":15}
        self.assertEqual(self.http("POST","/api/v2/connectors/archive-quota",quota,headers=self.bearer())[0],403)
        self.login()
        self.assertEqual(self.http("GET",response_route,headers={"Cookie":self.cookie})[0],404)
        value=self.owner_call("POST","/api/v2/connectors/archive-quota",quota)
        self.assertEqual(value["archive_limit"],18)
        item=self.owner_call("POST","/api/v2/connectors/configure",{"definition":{
            "kind":"substack","settings":{"feeds":[{"endpoint":"https://fixture.substack.com"}]}}})
        route="/api/v2/connectors/"+item["id"]+"/actions"
        body={"revision":item["revision"],"generation":item["generation"],
              "author_url":"https://fixture.substack.com/feed","action":"archive_start"}
        started=self.owner_call("POST",route,body)
        job=started["authors"][0]["archive"]
        self.assertEqual(job["status"],"running")
        self.assertFalse(started["enabled"])  # No network while connector is paused.
        body.update(action="archive_pause",archive_revision=job["revision"],archive_job_id=job["job_id"])
        paused=self.owner_call("POST",route,body)["authors"][0]["archive"]
        self.assertEqual(paused["status"],"paused")
        self.assertEqual(self.owner_call("GET","/api/v2/connectors/status")["archive_quotas"][0]["share_percent"],15)

    def start_poll_fixture(self, wire, mode=""):
        from test_provider_reads import CHILD
        self.start(launcher=f"""import sys
from pathlib import Path
from docsrc.acquisition import provider_read
from docsrc.server.runtime import serve
provider_read._WORKER=[sys.executable,"-P","-c",{CHILD!r},sys.argv[1],{wire.hex()!r},{mode!r}]
serve(Path(sys.argv[1]),0,authentication="required")
""")
        self.login()

    def test_resume_date_split_archive_with_full_staging(self):
        """An old capacity wait must drain via the service without a manual poll."""
        from datetime import timedelta
        from docsrc.connectors.archive import stamp
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.connectors.scheduler import Scheduler
        from docsrc.core.staging import Staging
        from test_staging import command,packet
        from test_twex import tweet
        from test_twitter_timeline import node
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            stage=Staging(lib)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=1048576,overflow="oldest-first")
            existing=stage.stage(LOCAL_OWNER,command("inbox",packet("inbox")))
            scheduler=Scheduler(lib)
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={
                "backend":"twexapi","hybrid_threads":True,"accounts":[{"author_url":"https://x.com/Fixture",
                "media":"none","include_thread":True,"initial_archive":{},
                "policy":{"admission":"automatic","archive":"all","delivery_enabled":False}}]}))
            scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            now=scheduler.clock()
            date=now.replace(microsecond=0)-timedelta(days=10)
            later=stamp(now+timedelta(hours=1))
            counts=json.loads(db.execute("SELECT counts FROM connector_runtime").fetchone()[0])
            member,=counts["author_schedule"].values()
            member.update(due_at=later,last_completed_end=stamp(now))
            state=json.loads(db.execute("SELECT state FROM connector_archives").fetchone()[0])
            state.update(joined=True,shared_backfill={"begin":stamp(now-timedelta(days=180)),"end":stamp(now)},
                pages=290,cursor="twexapi:resume",waiting_for_staging=1,resumed_from=stamp(now-timedelta(days=9)),
                selected_backend="twexapi",last_backend="twexapi",balance_checked=True)
            with db:
                db.execute("UPDATE connector_runtime SET counts=?,due_at=?",(json.dumps(counts),later))
                db.execute("UPDATE connector_archives SET state=?,due_at=?",(json.dumps(state),stamp(now)))
        page=json.dumps({"data":[dict(tweet(),created_at=date.isoformat())],"has_next_page":False}).encode()
        thread=json.dumps({"code":200,"status":node(42,date=date),"thread":[node(42,date=date)]}).encode()
        self.start(launcher=f"""import sys
from pathlib import Path
from docsrc.server import runtime
from docsrc.acquisition import twex
root=Path(sys.argv[1])
twex.key=lambda state:"synthetic"
def fetch(url,size,host,**kw):
    assert url==twex.PAGE and kw["json_body"]["next_cursor"]=="resume"
    with (root/"calls").open("a") as f: f.write("page\\n")
    return {page!r}
def fx(url,size,host):
    assert host==twex.FX and "/2/thread/42" in url
    with (root/"calls").open("a") as f: f.write("lookup\\n")
    return {thread!r}
twex.network.fetch=fetch
scheduler=runtime.Scheduler
runtime.Scheduler=lambda lib:scheduler(lib,get=fx)
runtime.serve(root,0,authentication="required")""")
        self.login()
        deadline=time.monotonic()+12
        while True:
            item,=self.owner_call("GET","/api/v2/collections/reference/connectors/status")["items"]
            job=item["authors"][0]["archive"]
            if job["status"]!="running" or ((job["wait"] or {}).get("reason")=="staging_capacity"
                    and datetime.fromisoformat(job["due_at"])>now+timedelta(seconds=10)):
                break
            self.assertLess(time.monotonic(),deadline,job)
            time.sleep(.1)
        self.assertEqual(job["status"],"completed",job)
        self.assertEqual((job["pages"],job["counts"]["saved"]),(291,1))
        self.assertEqual(item["authors"][0]["intake_progress"]["settled"],1)
        self.assertEqual(item["acceptance"]["saved_only"],1)
        self.assertEqual(datetime.fromisoformat(job["oldest_at"]),date)
        self.assertEqual((self.state/"calls").read_text().splitlines(),["page","lookup"])
        self.stop()
        with open_installation(self.state) as (i,db):
            self.assertEqual(db.execute("SELECT disposition FROM connector_items").fetchone()[0],"saved")
            stage=Staging(Library(i,db))
            self.assertEqual(stage.show(LOCAL_OWNER,existing.candidate_id)["state"],"inbox")
            self.assertEqual(stage.capacity(LOCAL_OWNER)["evicted_count"],0)

    def test_backend_parallelism_reaches_service_workers(self):
        from docsrc.connectors import archive
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.connectors.scheduler import Scheduler
        from test_connectors import FEED
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db))
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",settings={"feeds":[
                {"endpoint":"https://example.org/a"},{"endpoint":"https://example.org/b"}]}))
            scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
            archive.set_quota(db,"rss",scheduler.clock(),None,0,concurrency=2)
        path="/api/v2/collections/reference/connectors/status"
        self.start_poll_fixture(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"+FEED,"hold")
        try:
            deadline=time.monotonic()+5
            while True:
                item,=self.owner_call("GET",path)["items"]
                if item["backend_telemetry"][0]["rate"]["attempts"]==2:
                    break
                self.assertLess(time.monotonic(),deadline)
                time.sleep(.05)
            self.assertEqual(len({p["source_ref"] for p in item["live_polls"] if p["origin"]=="scheduled"}),2)
        finally:
            (self.state/"release").touch()
        deadline=time.monotonic()+5
        while True:
            item,=self.owner_call("GET",path)["items"]
            if not item["lease_until"]:
                break
            self.assertLess(time.monotonic(),deadline)
            time.sleep(.05)
        self.assertTrue(all(a["last_success"] for a in item["authors"]))

    def test_restart_automatically_resumes_due_poll_before_abandoned_deadline(self):
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.connectors.scheduler import Scheduler
        from test_connectors import FEED
        with open_installation(self.state) as (i,db):
            scheduler=Scheduler(Library(i,db))
            item=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="rss",initial_mode="available",
                settings={"endpoint":"https://example.org/feed"}))
            enabled=scheduler.control(LOCAL_OWNER,item["id"],item["revision"],enabled=True)
        path="/api/v2/collections/reference/connectors/status"
        wire=b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"+FEED
        # Stop normally mid-request, then kill the replacement service while
        # it is retrying that same window. Neither attempt sees a response.
        attempts=[]
        for kill in (False,True):
            (self.state/"waiting").unlink(missing_ok=True)
            (self.state/"release").unlink(missing_ok=True)
            self.start_poll_fixture(wire,"hold")
            try:
                until=time.monotonic()+5
                while not (self.state/"waiting").exists() and time.monotonic()<until:
                    time.sleep(.02)
                self.assertTrue((self.state/"waiting").exists())
                before,=self.owner_call("GET",path)["items"]
                self.assertEqual(before["live_polls"][0]["origin"],"scheduled")
                self.assertGreater(before["lease_until"],before["status_at"])
                attempts.append(before)
                self.stop(kill=kill)
            finally:
                (self.state/"release").touch()
        # The new service receives only status reads. No resume or manual poll.
        self.start_poll_fixture(wire)
        until=time.monotonic()+5
        while True:
            after,=self.owner_call("GET",path)["items"]
            if after["last_success"] or time.monotonic()>=until:
                break
            time.sleep(.05)
        self.assertIsNotNone(after["last_success"],after["lease_until"])
        for attempt in attempts:
            self.assertLess(after["last_success"],attempt["lease_until"])
            self.assertEqual(after["last_completed_end"],attempt["window_end"])
        self.assertEqual(after["revision"],enabled["revision"])
        self.assertEqual(after["intake_totals"],{"staged":2})
        complete,interrupted,stopped=after["live_polls"]
        self.assertEqual((complete["origin"],complete["outcome"]),("scheduled","complete"))
        self.assertEqual(stopped["id"],attempts[0]["live_polls"][0]["id"])
        self.assertEqual(stopped["outcome"],"interrupted")
        self.assertEqual(interrupted["id"],attempts[1]["live_polls"][0]["id"])
        self.assertTrue(interrupted["restart"])

    def test_live_poll_visible_during_request_then_preserves_fast_steps(self):
        from concurrent.futures import ThreadPoolExecutor
        from test_connectors import FEED
        # Block the real worker before sending headers. Both status
        # endpoints must remain readable throughout.
        self.start_poll_fixture(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"+FEED,"hold")
        base="/api/v2/collections/reference/connectors"
        item=self.owner_call("POST",base+"/configure",{"definition":{"kind":"rss","initial_mode":"available",
            "settings":{"endpoint":"https://example.org/feed"}}})
        with ThreadPoolExecutor(max_workers=1) as workers:
            poll=workers.submit(self.owner_call,"POST",base+"/"+item["id"]+"/actions",
                {"action":"poll","revision":item["revision"],"generation":item["generation"]})
            try:
                until=time.monotonic()+5
                while not (self.state/"waiting").exists() and not poll.done() and time.monotonic()<until:
                    time.sleep(.01)
                self.assertTrue((self.state/"waiting").exists())
                for path in (base,base+"/status"):
                    current,=self.owner_call("GET",path)["items"][0]["live_polls"]
                    self.assertEqual(current["origin"],"manual")
                    self.assertNotIn("outcome",current)
                    request=current["steps"][-1]
                    self.assertEqual(request["host"],"example.org")
                    self.assertGreater(request["seconds"],0)
                    self.assertNotIn("ended_at",request)
                self.assertFalse(poll.done())
            finally:
                (self.state/"release").touch()
            finished,=poll.result(timeout=5)["live_polls"]
        self.assertEqual(finished["id"],current["id"])
        self.assertEqual(finished["outcome"],"complete")
        self.assertEqual(finished["counts"]["staged"],2)
        steps={s["phase"]:s for s in finished["steps"]}
        self.assertEqual(steps["feed"]["status"],200)
        self.assertEqual(steps["page"]["total"],2)
        self.assertEqual(steps["intake"]["counts"]["staged"],2)
        self.assertEqual(self.owner_call("GET",base+"/status")["items"][0]["live_polls"],[finished])
        self.assertNotIn("/feed",json.dumps(finished))

        # Kill the entire writer mid-GET. There is no shutdown callback.
        (self.state/"waiting").unlink()
        (self.state/"release").unlink()
        with ThreadPoolExecutor(max_workers=1) as workers:
            interrupted=workers.submit(self.owner_call,"POST",base+"/"+item["id"]+"/actions",
                {"action":"poll","revision":item["revision"],"generation":item["generation"]})
            try:
                until=time.monotonic()+5
                while not (self.state/"waiting").exists() and not interrupted.done() and time.monotonic()<until:
                    time.sleep(.01)
                self.assertTrue((self.state/"waiting").exists())
                pending,previous=self.owner_call("GET",base+"/status")["items"][0]["live_polls"]
                self.assertEqual(previous,finished)
                self.stop(kill=True)
            finally:
                (self.state/"release").touch()
            self.assertIsNotNone(interrupted.exception(timeout=5))
        self.start()
        self.login()
        paused,=self.owner_call("GET",base+"/status")["items"]
        self.assertFalse(paused["enabled"])
        self.assertIsNone(paused["lease_until"])
        recovered,prior=paused["live_polls"]
        self.assertEqual(prior,finished)
        self.assertEqual(recovered,{**pending,"outcome":"interrupted","restart":True,"finished_at":pending["updated_at"]})
        self.assertEqual(recovered["steps"][-1]["host"],"example.org")
        self.assertNotIn("ended_at",recovered["steps"][-1])

    def test_substack_external_cookie_location_is_explicit_and_checked_by_service(self):
        from docsrc.acquisition.substack import COOKIES_ENV
        folder=self.state.parent/"cookies"/"substack.com"
        folder.mkdir(parents=True,mode=0o700)
        shared=folder/"substack.com.cookie"
        shared.write_bytes(b"substack.sid=synthetic-subscriber;\n")
        shared.chmod(0o600)
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.connectors.scheduler import Scheduler
        endpoint="https://fixture.substack.com/feed"
        with open_installation(self.state) as (installation,db):
            Scheduler(Library(installation,db)).configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",
                settings={"feeds":[{"endpoint":endpoint,"acquisition":"subscriber","enabled":False}]}))
        url="/api/v2/collections/reference/connectors/substack/session-check?"+urlencode({"source":endpoint})
        with patch.dict(os.environ,{}):
            os.environ.pop(COOKIES_ENV,None)
            self.start()
            self.login()
            missing=self.owner_call("GET",url)
            self.assertEqual(missing["status"],"unreadable")
            self.assertIn(COOKIES_ENV,missing["detail"])
            self.stop()
            os.environ[COOKIES_ENV]=str(folder)
            self.start()
            self.login()
            check=self.owner_call("GET",url)
            self.assertEqual(check["status"],"readable")
            inventory=self.owner_call("GET","/api/v2/settings/credentials")["items"]
            shared_status=next(row for row in inventory if row["provider"]=="substack" and row["host"]=="substack.com")
            self.assertEqual(shared_status["status"],"readable")
            for private in ("synthetic-subscriber",str(folder)):
                self.assertNotIn(private,json.dumps([inventory,missing,check]))

    def test_fixed_substack_cookie_removes_recorded_lookup_failure_from_status(self):
        from docsrc.acquisition.substack import COOKIES_ENV
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.connectors.scheduler import Scheduler
        from docsrc.core.installation import open_read_snapshot

        endpoint="https://fixture.substack.com/feed"
        now=datetime.now(timezone.utc)
        failure={"at":now.isoformat(),"code":"substack_access_unverified","phase":"request",
                 "detail":"The state cookies/ directory is missing. Check the selected installation and any path override."}
        with open_installation(self.state) as (installation,db):
            scheduler=Scheduler(Library(installation,db),clock=lambda:now)
            connector=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",
                settings={"feeds":[{"endpoint":endpoint,"acquisition":"subscriber","enabled":False}]}))
            job=scheduler.archives.control(LOCAL_OWNER,connector["id"],endpoint,"archive_start",
                connector["revision"],connector["generation"],None,None)["authors"][0]["archive"]
            row=scheduler._row(connector["id"])
            _,_,schedules,_=scheduler._watch_state(row)
            poll_failure={**failure,"author_url":endpoint}
            schedules[endpoint].update(error_code=failure["code"],failure_count=1,last_poll_error=poll_failure)
            counts={**json.loads(row["counts"]),"author_schedule":schedules,"last_poll_error":poll_failure}
            with db:
                db.execute("UPDATE connector_runtime SET counts=?,error_code=?,failure_count=1 WHERE instance_id=?",
                           (json.dumps(counts),failure["code"],connector["id"]))
                db.execute("""UPDATE connector_archives SET status='paused',state=json_set(state,'$.last_error',json(?))
                              WHERE job_id=?""",(json.dumps(failure),job["job_id"]))
                scheduler.record_archive_failure(connector["id"],endpoint,job["job_id"],failure,None,now)

        with patch.dict(os.environ,{"DOCSRC_INSTALLATION":str(self.root/"other-installation")}):
            os.environ.pop(COOKIES_ENV,None)
            self.start()
        self.login()
        base="/api/v2/collections/reference/connectors"
        route=base+"/substack/session-check?"+urlencode({"source":endpoint})
        self.assertEqual(self.http("GET",route,headers=self.bearer())[0],403)
        missing=self.owner_call("GET",route)
        self.assertEqual(missing["status"],"unreadable")
        self.assertIn("No request was sent to Substack",missing["detail"])
        def current():
            return self.owner_call("GET",base+"/status")["items"][0]
        blocked=current()["authors"][0]
        self.assertEqual(blocked["archive"]["last_error"]["phase"],"credentials")
        self.assertEqual(blocked["error_code"],"substack_cookie_lookup_failed")

        parent=self.state/"cookies"
        parent.mkdir(mode=0o700)
        directory=parent/"substack.com"
        directory.mkdir(mode=0o700)
        cookie=directory/"substack.com.cookie"
        cookie.write_text("substack.sid=fixture-private-value")
        cookie.chmod(0o600)
        checked=self.owner_call("GET",route)
        self.assertEqual(checked["status"],"readable")
        self.assertNotIn("fixture-private-value",json.dumps(checked))
        self.assertNotIn(str(self.state),json.dumps(checked))
        status=current()
        archive=status["authors"][0]["archive"]
        self.assertEqual((archive["job_id"],archive["status"],archive["last_error"]),
                         (job["job_id"],"paused",None))
        self.assertIsNone(status["authors"][0]["error_code"])
        self.assertFalse(any(bucket["errors"] for bucket in status["poll_activity"]["buckets"]))
        operations=self.owner_call("GET","/api/v2/operations")["operations"]
        self.assertEqual(operations["archive_failures"],[])
        self.assertIsNone(operations["connectors"][0]["error_code"])
        with open_read_snapshot(self.state) as (_,db):
            recorded=db.execute("SELECT json_extract(state,'$.last_error') FROM connector_archives WHERE job_id=?",
                                (job["job_id"],)).fetchone()[0]
        self.assertEqual(json.loads(recorded),failure)

    def test_author_request_count_while_live_transport_is_blocked(self):
        from concurrent.futures import ThreadPoolExecutor
        self.start_poll_fixture(b'HTTP/1.1 429 Too Many Requests\r\nConnection: close\r\n\r\n',"hold")
        base="/api/v2/collections/reference/connectors"
        item=self.owner_call("POST",base+"/configure",{"definition":{"kind":"twitter",
            "settings":{"accounts":[{"author_url":"https://x.com/Fixture"},{"author_url":"https://x.com/Other"}]}}})
        with ThreadPoolExecutor(max_workers=1) as workers:
            poll=workers.submit(self.owner_call,"POST",base+"/"+item["id"]+"/actions",
                {"action":"poll","revision":item["revision"],"generation":item["generation"],
                 "author_url":"https://x.com/Fixture"})
            try:
                deadline=time.monotonic()+5
                while not (self.state/"waiting").exists() and not poll.done() and time.monotonic()<deadline:
                    time.sleep(.01)
                self.assertFalse(poll.done())
                active,other=self.owner_call("GET",base+"/status")["items"][0]["authors"]
                self.assertEqual(active["live_requests"]["in_flight"],{"twitter":1})
                self.assertEqual(other["live_requests"]["in_flight"],{})
            finally:
                (self.state/"release").touch()
            poll.result(timeout=5)
        done=self.owner_call("GET",base+"/status")["items"][0]["authors"][0]["live_requests"]
        self.assertEqual((done["in_flight"],done["peak_60s"]),({},1))

    def test_fxtwitter_api_failure_has_one_redacted_record_across_restart(self):
        self.start_poll_fixture(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n'
            b'{"code":500,"message":"Upstream timeline lookup failed","error":{"token":"private-token"},'
            b'"results":[{"text":"private post"}],"cursor":"private-cursor"}')
        base="/api/v2/collections/reference/connectors"
        item=self.owner_call("POST",base+"/configure",{"definition":{"kind":"twitter",
            "settings":{"accounts":[{"author_url":"https://x.com/Fixture"}]}}})
        result=self.owner_call("POST",base+"/"+item["id"]+"/actions",
            {"action":"poll","revision":item["revision"],"generation":item["generation"]})
        failed,=result["live_polls"]
        self.assertEqual(failed["code"],"http_500")
        response_id=failed["response_id"]
        self.assertEqual(response_id,result["last_poll_error"]["response_id"])
        step=failed["steps"][-1]
        self.assertEqual((step["status"],step["api_status"],step["response_id"]),(200,500,response_id))
        self.assertNotIn("Upstream timeline",json.dumps(result))
        self.stop()
        self.start()
        self.login()
        self.assertEqual(self.owner_call("GET",base+"/status")["items"][0]["live_polls"],[failed])
        record=self.owner_call("GET",base+"/errors/"+response_id)
        self.assertEqual((record["http_status"],record["api_status"]),(200,500))
        self.assertEqual(record["endpoint"],"/2/profile/{handle}/statuses")
        self.assertIn("Upstream timeline lookup failed",record["body_json"])
        self.assertNotIn("private",json.dumps(record))
        self.assertEqual(self.owner_call("GET","/api/v2/operations")["operations"]["http_failures"],[record])

    def test_youtube_backfill_runs_without_opening_the_dashboard(self):
        from docsrc.connectors.base import ScheduleDefinition
        from docsrc.connectors.scheduler import Scheduler
        from docsrc.core.commands import LOCAL_OWNER
        from docsrc.core.library import Library

        with open_installation(self.state) as (installation, db):
            scheduler = Scheduler(Library(installation, db))
            scheduler.configure(LOCAL_OWNER, ScheduleDefinition(kind="youtube", settings={
                "channels": [{"channel_id": "UC" + str(i).zfill(22)} for i in range(40)]}))
            scheduler.configure(LOCAL_OWNER, ScheduleDefinition(kind="twitter", settings={
                "accounts": [{"author_url": f"https://x.com/Writer{i:02}"} for i in range(40)]}))
        self.start(launcher="""import sys
from pathlib import Path
from docsrc.server import source_profiles
from docsrc.server.runtime import serve
source_profiles._lookup=lambda kind, locator: {"display_name":kind + " " + locator[-2:]}
serve(Path(sys.argv[1]), port=0, authentication="required")
""")
        self.login()
        # The status route only reads the registry. More channels than the
        # worker queue can accept at once must finish without a profile GET.
        for _ in range(100):
            records = self.owner_call("GET", "/api/v2/connectors/status")["profiles"]
            if len(records) == 80:
                break
            time.sleep(.1)
        expected = [f"{kind} {i:02}" for kind in ("twitter", "youtube") for i in range(40)]
        self.assertEqual(sorted(p["display_name"] for p in records), expected)
        self.assertEqual(sorted(s["name"] for s in self.owner_call("GET", "/api/v2/sources")["items"]), expected)

    def test_connector_channel_url_resolution_runs_on_io_worker(self):
        launcher="""import sys, threading
from pathlib import Path
from docsrc.connectors import youtube
from docsrc.server.runtime import serve
def resolve(locator):
    assert threading.current_thread().name.startswith("docsrc-io")
    assert locator=="https://www.youtube.com/@TraderXO"
    return "UC"+"a"*22, {"display_name":"Fixture Channel"}
youtube.resolve_youtube_channel=resolve
serve(Path(sys.argv[1]),0,authentication="required")
"""
        self.start(launcher=launcher)
        self.login()
        definition={"kind":"youtube","settings":{"channels":[
            {"channel_id":"https://www.youtube.com/@TraderXO/streams?si=x#top"}]}}
        saved=self.owner_call("POST","/api/v2/connectors/configure",{"definition":definition})
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["definition"]["settings"]["channels"][0]["channel_id"],"UC"+"a"*22)
        self.assertEqual(self.owner_call("GET","/api/v2/connectors")["items"][0]["definition"],saved["definition"])
        self.stop()
        self.start()
        self.login()
        for route in ("connectors", "connectors/status", "sources"):
            profiles = self.owner_call("GET","/api/v2/"+route)["profiles"]
            self.assertEqual(profiles[0]["display_name"], "Fixture Channel")

    def test_server_transfer_expiry_settings_are_installation_wide_and_owner_only(self):
        self.start()
        path="/api/v2/settings/server-transfers"
        self.assertEqual(self.http("GET",path,headers=self.bearer())[0],403)
        headers=self.login()
        self.assertEqual(self.owner_call("GET",path),{
            "revision":0,"retention_days":14,"total_bytes":0,"workspaces":[],
        })
        for invalid in (0,366,True,"30"):
            self.assertEqual(self.http("POST",path,{"revision":0,"retention_days":invalid},headers)[0],422)
        self.assertEqual(self.owner_call("POST",path,{"revision":0,"retention_days":30}),
                         {"revision":1,"retention_days":30})
        self.assertEqual(self.http("POST",path,{"revision":0,"retention_days":None},headers)[0],409)
        self.assertEqual(self.owner_call("POST",path,{"revision":1,"retention_days":None}),
                         {"revision":2,"retention_days":None})
        self.stop()
        self.start()
        self.login()
        self.assertIsNone(self.owner_call("GET",path)["retention_days"])

    def test_tool_checks_are_owner_only_and_include_model_remedy(self):
        with patch.dict(os.environ,{"DOCSRC_WHISPER_MODEL":str(self.root/"private-missing")}):
            self.start()
        path="/api/v2/tool-health"
        self.assertEqual(self.http("GET",path,headers=self.bearer())[0],403)
        self.assertEqual(self.http("POST",path,{},self.bearer())[0],403)
        self.login()
        self.assertTrue(self.owner_call("POST",path,{})["checking"])
        deadline=time.monotonic()+30
        while time.monotonic()<deadline:
            check=self.owner_call("GET",path)
            if not check["checking"]:
                break
            time.sleep(.1)
        self.assertFalse(check["checking"])
        self.assertEqual(check,self.owner_call("GET","/api/v2/overview")["tool_health"])
        self.assertIn("doc model prepare",str(check))
        self.assertNotIn("private-missing",str(check))

    def test_manual_media_settings_persist_and_report_effective_capture_limits(self):
        from docsrc.core.filesystem import manual_media_limits
        from docsrc.core.manual_media import manual_audio_seconds
        mib=1024**2
        path="/api/v2/settings/manual-media"
        with patch.dict(os.environ,{"DOCSRC_MAX_MANUAL_MEDIA_MIB":"300","DOCSRC_MAX_MANUAL_AUDIO_MINUTES":"121",
                                   "DOCSRC_MAX_PACKET_MIB":"350","DOCSRC_MAX_ARTIFACT_MIB":"320"}):
            self.start()
            headers=self.login()
            initial=self.owner_call("GET","/api/v2/settings")["manual_media"]
            self.assertEqual(initial["effective"]["download_bytes"],292*mib)
            self.assertEqual(initial["audio_minutes"],121)
            self.assertEqual(initial["tweet_title_chars"],100)
            update={"media_mib":500,"audio_minutes":180,"tweet_title_chars":80}
            self.assertEqual(self.http("POST",path,update,self.bearer())[0],403)
            for invalid in ({"tweet_title_chars":0},{"media_mib":0},{"audio_minutes":1.5},{"audio_minutes":False}):
                self.assertEqual(self.http("POST",path,update|invalid,headers)[0],422)
            saved=self.owner_call("POST",path,update)
            self.assertEqual(self.owner_call("POST",path,{"media_mib":500,"audio_minutes":180})["tweet_title_chars"],80)
            self.assertEqual(saved["effective"],{"artifact_bytes":320*mib,"packet_bytes":350*mib,
                                                 "download_bytes":320*mib,"audio_minutes":180})
            code,_,raw=self.http("GET","/api/v2/capabilities",headers=self.bearer())
            self.assertEqual(code,200)
            self.assertEqual(json.loads(raw)["manual_media_limits"],saved["effective"])
            self.stop()
            with open_installation(self.state):
                self.assertEqual(manual_media_limits(),(320*mib,350*mib))
                self.assertEqual(manual_audio_seconds(),180*60)
                from docsrc.core.storage_layout import tweet_title
                self.assertEqual(tweet_title("word "*30,"@test"),("word "*16).strip())
            self.start()
            self.login()
            self.assertEqual(self.owner_call("GET","/api/v2/settings")["manual_media"],saved)

    def test_video_purge_runs_without_connectors_and_keeps_the_transcript(self):
        from test_video_retention import save_video
        with open_installation(self.state) as (inst,db):
            library=Library(inst,db)
            receipt=save_video(library,"12345")
            save_video(library,"12346",transcribed=False,media=b"keep")
            path=inst.library/db.execute("SELECT path FROM observation_artifacts WHERE role='temporary_video'").fetchone()[0]
        self.start()
        self.login()
        base="/api/v2/settings/videos"
        inventory=self.owner_call("GET",base)
        self.assertEqual((inventory["retained"],inventory["archived"],inventory["bytes"]),(1,1,17))
        plan=self.owner_call("POST","/api/v2/settings/video-purge/plan",{})
        self.assertTrue(path.exists())
        self.assertEqual(plan["files"],1)
        self.assertTrue(self.owner_call("POST","/api/v2/settings/video-purge",{"digest":plan["digest"]})["queued"])
        deadline=time.monotonic()+10
        while time.monotonic()<deadline and path.exists():
            time.sleep(.1)
        self.assertFalse(path.exists())
        self.assertEqual(self.owner_call("GET",base)["bytes"],4)
        self.stop()
        with open_installation(self.state) as (inst,db):
            lib=Library(inst,db)
            self.assertIn(b"Verified transcript",lib.read_markdown(LOCAL_OWNER,receipt.document_id))
            self.assertEqual(lib.receipt(LOCAL_OWNER,"reference","video-12345"),receipt)

    def test_owner_settings_metadata_and_recovery_controls(self):
        self.start()
        for path in ("/api/v2/settings","/api/v2/settings/videos","/api/v2/operations"):
            self.assertEqual(self.http("GET",path,headers=self.bearer())[0],403)
        self.login()
        settings=self.owner_call("GET","/api/v2/settings")
        self.assertEqual(settings["state_directory"],str(self.state.resolve()))
        self.assertNotIn("token_digest",json.dumps(settings))
        self.assertNotIn(self.capture["token"],json.dumps(settings))
        self.assertFalse(settings["lan_http"])
        video=settings["video_retention"]
        self.assertIsNone(video["days"])
        changed=self.owner_call("POST","/api/v2/settings/video-retention",{"days":7,"revision":video["revision"]})
        self.assertEqual(changed["days"],7)
        self.assertEqual(self.owner_call("GET","/api/v2/settings")["video_retention"]["days"],7)
        self.assertEqual(self.owner_call("GET","/api/v2/settings/videos")["files"],0)
        purge=self.owner_call("POST","/api/v2/settings/video-purge/plan",{})
        self.assertFalse(self.owner_call("POST","/api/v2/settings/video-purge",{"digest":purge["digest"]})["queued"])
        self.owner_call("POST","/api/v2/settings/staging-limits",{"max_items":7,"max_bytes":1048576})
        self.owner_call("POST","/api/v2/settings/tag-vocabulary",{"tags":["History/WW1"]})
        self.assertEqual(self.owner_call("GET","/api/v2/settings")["tag_vocabulary"],["history/ww1"])
        self.assertEqual(json.loads(self.cli("review","capacity").stdout)["max_items"],7)
        self.capture_call(envelope())
        row=self.owner_call("GET","/api/v2/library")["items"][0]
        edit={"version_id":row["version_id"],"request_id":"metadata-fixture","title":"Corrected title","tags":["history/ww1"]}
        url="/api/v2/library/"+row["source_id"]+"/metadata"
        saved=self.owner_call("POST",url,edit)
        self.assertNotEqual(saved["version_id"],row["version_id"])
        self.assertEqual(self.owner_call("POST",url,edit),saved)
        self.assertEqual(self.owner_call("GET","/api/v2/library")["items"][0]["metadata"]["title"],"Corrected title")
        self.assertEqual(self.owner_call("POST","/api/v2/library/reconcile",{})["indexed"],1)
        self.assertFalse(self.owner_call("POST","/api/v2/operations/recover",{})["recovery_required"])
        self.assertIn("operations",json.loads(self.cli("operations").stdout))
        self.owner_call("POST","/api/v2/settings/credentials/"+self.other["credential_id"]+"/revoke",{})
        self.assertEqual(self.http("GET","/api/v2/capabilities",headers=self.bearer(self.other))[0],401)

    def test_collection_display_name_uses_owner_scope_and_revision(self):
        self.start()
        owner = self.login()
        path = "/api/v2/collections/reference/name"
        initial = {"id": "reference", "display_name": "reference", "revision": 0}
        body = {"display_name": "Research Library", "revision": 0}
        self.assertEqual(self.owner_call("GET", path), initial)
        self.assertEqual(self.http("POST", path, body, self.bearer())[0], 403)
        self.assertEqual(self.http("POST", path, body, {"Cookie": self.cookie, "Origin": self.origin})[0], 403)
        updated = {"id": "reference", "display_name": "Research Library", "revision": 1}
        self.assertEqual(self.owner_call("POST", path, body), updated)
        self.assertEqual(self.http("POST", path, body, owner)[0], 409)
        self.assertEqual(self.owner_call("GET", "/api/v2/collections"),
                         {"items": ["reference"], "collection_names": {"reference": "Research Library"}})
        self.assertEqual(self.owner_call("GET", "/api/v2/session")["collection_names"], {"reference": "Research Library"})
        result = self.cli("--collection", "reference", "collections", "rename", "Renamed through CLI")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.owner_call("GET", path),
                         {"id": "reference", "display_name": "Renamed through CLI", "revision": 2})
        self.owner_call("POST", "/api/v2/collections", {"display_name":"Health Library"})
        status, _, raw = self.http("GET", "/api/v2/capabilities", headers=self.bearer())
        self.assertEqual(status, 200)
        capabilities = json.loads(raw)
        self.assertEqual(capabilities["destinations"], ["reference"])
        self.assertEqual([(profile["id"],profile["display_name"]) for profile in capabilities["destination_profiles"]],
                         [("reference","Renamed through CLI")])

    def test_multiple_collections_and_implicit_scoped_capture(self):
        self.start()
        self.assertEqual(self.cli("collections","create","biology").returncode,0)
        self.assertEqual(self.cli("collections","create","finance").returncode,0)
        bio=json.loads(self.cli("--collection","biology","auth","create","--role","capture","--label","biology").stdout)
        fin=json.loads(self.cli("--collection","finance","auth","create","--role","capture","--label","finance").stdout)
        code,_,raw=self.http("GET","/api/v2/capabilities",headers=self.bearer(bio))
        self.assertEqual(code,200)
        self.assertEqual(json.loads(raw)["destinations"],["biology"])
        value=envelope("Protein fixture")
        value.pop("requested_destination")
        code,_,raw=self.http("POST","/api/v2/captures",value,self.bearer(bio))
        self.assertEqual(code,202,raw)
        receipt=json.loads(raw)
        self.assertEqual(receipt["destination"],"biology")
        cid=value["capture_id"]
        self.assertEqual(self.http("GET","/api/v2/captures/"+cid,headers=self.bearer(bio))[0],200)
        self.assertEqual(self.http("GET","/api/v2/captures/"+cid,headers=self.bearer(fin))[0],404)
        self.assertEqual(self.http("GET","/api/v2/collections/biology/captures/"+cid,headers=self.bearer(fin))[0],403)
        rejected={**value,"requested_destination":"finance"}
        self.assertEqual(self.http("POST","/api/v2/captures",rejected,self.bearer(bio))[0],403)
        self.assertEqual(self.http("GET","/api/v2/collections/biology/library",headers=self.bearer(bio))[0],403)
        self.login()
        self.assertEqual(self.owner_call("GET","/api/v2/collections")["items"],["biology","finance","reference"])
        self.assertEqual(self.http("GET","/api/v2/library",headers={"Cookie":self.cookie})[0],422)
        data=self.owner_call("GET","/api/v2/collections/biology/library")
        self.assertEqual(len(data["items"]),1)
        self.assertEqual(self.owner_call("GET","/api/v2/collections/finance/library")["items"],[])
        self.assertEqual(self.owner_call("GET","/api/v2/collections/biology/overview")["documents"],1)
        self.assertEqual(self.owner_call("GET","/api/v2/collections/finance/overview")["documents"],0)
        for days,n in [(1,24),(7,7),(30,30)]:
            pulse=self.owner_call("GET",f"/api/v2/collections/biology/overview?days={days}")
            self.assertEqual(len(pulse["activity"]["buckets"]),n)
            self.assertEqual(pulse["index"]["active_sources"],1)
            self.assertEqual(pulse["activity"]["days"],days)
            self.assertEqual(pulse["activity"]["connectors"],[])
            self.assertIn("last_check",pulse["scheduler_status"])
        for query in ("days=2","days=1&days=7","other=1","days=bad"):
            self.assertEqual(self.http("GET","/api/v2/collections/biology/overview?"+query,headers={"Cookie":self.cookie})[0],422)
        # The local socket uses the requesting CLI's actual working directory.
        note=self.notes/data["items"][0]["markdown_path"]
        result=self.cli("library","list",cwd=note.parent)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(len(json.loads(result.stdout)),1)
        self.assertNotEqual(self.cli("library","list",cwd=self.notes).returncode,0)

    def test_collection_inventory_and_empty_deletion(self):
        self.start()
        headers = self.login()
        inventory = "/api/v2/collections?view=inventory"
        self.assertEqual(self.http("GET", inventory, headers=self.bearer())[0], 403)
        self.assertTrue(self.owner_call("GET", inventory)["items"][0]["delete_blocker"])
        ident = self.owner_call("POST", "/api/v2/collections", {"display_name":"Empty fixture"})["id"]
        delete = f"/api/v2/collections/{ident}/delete"
        row = next(row for row in self.owner_call("GET", inventory)["items"] if row["id"] == ident)
        self.assertEqual((row["display_name"],row["vault_folder"],row["library"],row["staging"]),
                         ("Empty fixture","empty-fixture",0,0))
        self.assertIsNone(row["delete_blocker"])
        self.assertEqual(self.http("POST", delete, {"revision":1},
                         {"Cookie":self.cookie,"Origin":self.origin})[0], 403)
        self.assertEqual(self.http("POST", delete, {"revision":0}, headers)[0], 409)
        extra = self.installation.library / row["vault_folder"] / "external.txt"
        extra.write_text("Unregistered fixture")
        code, _, raw = self.http("POST", delete, {"revision":1}, headers)
        self.assertEqual(code, 409)
        self.assertIn("vault folder",json.loads(raw)["detail"])
        self.assertEqual(extra.read_text(),"Unregistered fixture")
        extra.unlink()
        self.assertEqual(self.owner_call("POST", delete, {"revision":1})["status"],"deleted")
        self.assertFalse(extra.parent.exists())
        self.assertEqual(self.owner_call("GET", "/api/v2/collections")["items"],["reference"])
        self.assertEqual(self.http("POST","/api/v2/collections/reference/delete",{"revision":0},headers)[0],409)

        retained = self.owner_call("POST", "/api/v2/collections", {"display_name":"Retained fixture"})["id"]
        note = self.root/"retained.txt"
        note.write_text("Retained library fixture")
        result = self.cli("--collection",retained,"add",str(note),"--profile","document")
        self.assertEqual(result.returncode,0,result.stderr)
        row = next(row for row in self.owner_call("GET", inventory)["items"] if row["id"] == retained)
        self.assertEqual(row["library"],1)
        self.assertIn("saved or withdrawn",row["delete_blocker"])
        self.assertEqual(self.http("POST",f"/api/v2/collections/{retained}/delete",{"revision":1},headers)[0],409)

    def test_scope_sessions_csrf_and_token_revocation(self):
        self.start()
        code,headers,raw=self.http("GET","/api/v2/overview")
        self.assertEqual(code,401)
        self.assertEqual(headers["Cache-Control"],"no-store")
        self.assertEqual(self.http("GET","/",headers={"Host":"evil.example"})[0],400)
        self.assertEqual(self.http("POST","/api/v2/session",{},self.bearer()|{"Origin":self.origin})[0],403)
        self.assertEqual(self.http("POST","/api/v2/session",{},self.bearer(self.owner)|{"Origin":"http://evil.example"})[0],403)
        code,_,raw=self.http("GET","/api/v2/capabilities",headers=self.bearer())
        self.assertEqual(code,200)
        caps=json.loads(raw)
        self.assertTrue(caps["capture_only"])
        self.assertEqual(caps["protocol_versions"],[2])
        for path in ("/api/v2/library","/api/v2/staging","/api/v2/operations","/api/v2/captures"):
            self.assertEqual(self.http("GET",path,headers=self.bearer())[0],403)
        self.assertEqual(self.http("POST","/api/v2/staging/"+"a"*32+"/actions",{},self.bearer())[0],403)
        auth=self.login()
        self.assertEqual(self.http("POST","/api/v2/library/search",{},{"Cookie":self.cookie,"Origin":self.origin})[0],403)
        self.assertEqual(self.http("POST","/api/v2/library/search",{},auth|{"Origin":"http://evil.example"})[0],403)
        self.assertEqual(self.http("POST","/api/v2/library/search",{},auth)[0],200)
        self.assertEqual(self.http("GET","/api/v2/overview",headers=self.bearer(self.owner))[0],403)
        listing=json.loads(self.cli("auth","list").stdout)
        self.assertEqual(len(listing),3)
        self.assertNotIn("token_digest",json.dumps(listing))
        self.assertNotIn(self.owner["token"],json.dumps(listing))
        revoked=self.cli("auth","revoke",self.capture["credential_id"])
        self.assertEqual(revoked.returncode,0,revoked.stderr)
        self.assertEqual(self.http("GET","/api/v2/capabilities",headers=self.bearer())[0],401)
        self.assertEqual(self.cli("auth","revoke",self.owner["credential_id"]).returncode,0)
        self.assertEqual(self.http("GET","/api/v2/session",headers={"Cookie":self.cookie})[0],401)
        self.stop()
        with open_installation(self.state) as (_,db):
            row=db.execute("SELECT token_digest FROM service_credentials WHERE id=?",(self.owner["credential_id"],)).fetchone()
            self.assertNotEqual(row["token_digest"],self.owner["token"])

    def test_owner_session_renews_cookie_and_rejects_changed_installation(self):
        from docsrc.server.auth import SESSION_SECONDS
        self.start()
        auth=self.login()
        code,headers,raw=self.http("GET","/api/v2/session",headers=auth)
        self.assertEqual(code,200,raw)
        session=json.loads(raw)
        self.assertEqual(session["session_mode"],"credential")
        self.assertEqual(session["csrf"],self.csrf)
        self.assertEqual(headers["Set-Cookie"].split(";",1)[0],self.cookie)
        self.assertIn("Max-Age="+str(SESSION_SECONDS),headers["Set-Cookie"])
        self.assertGreater(session["expires_in"],SESSION_SECONDS-10)
        self.assertEqual(self.http("GET","/api/v2/session",
            headers=auth|{"X-Docsrc-Installation":"f"*32})[0],409)
        self.assertEqual(self.http("POST","/api/v2/session",{},
            headers=auth|{"Authorization":"Bearer "+self.owner["token"],"X-Docsrc-Installation":"f"*32})[0],409)
        # A refreshed cookie is not a new credential or a new CSRF token.
        self.assertEqual(self.http("GET","/api/v2/overview",headers=auth)[0],200)
        code,headers,raw=self.http("POST","/api/v2/session/logout",{},auth)
        self.assertEqual(code,200,raw)
        self.assertIn("Max-Age=0",headers["Set-Cookie"])
        self.assertEqual(self.http("GET","/api/v2/session",headers=auth)[0],401)

    def test_trusted_owner_can_reconnect_after_cookie_loss_but_not_across_installations(self):
        self.start(authentication="trusted")
        origin={"Origin":self.origin}
        code,headers,raw=self.http("POST","/api/v2/session",{},origin)
        self.assertEqual(code,200,raw)
        session=json.loads(raw)
        self.assertEqual(session["session_mode"],"trusted")
        self.assertEqual(self.http("GET","/api/v2/session")[0],401)
        self.assertEqual(json.loads(self.http("GET","/api/v2/access")[2]),{"authentication":"trusted"})
        self.assertEqual(self.http("POST","/api/v2/session",{},origin|{"X-Docsrc-Installation":"f"*32})[0],409)
        code,headers,raw=self.http("POST","/api/v2/session",{},
            origin|{"X-Docsrc-Installation":session["installation_id"]})
        self.assertEqual(code,200,raw)
        self.assertEqual(json.loads(raw)["session_mode"],"trusted")
        self.assertEqual(self.http("GET","/api/v2/collections/reference/overview",
            headers={"Cookie":headers["Set-Cookie"].split(";",1)[0]})[0],200)
        # An explicit credential session on a trusted listener is still
        # credential-backed; its revocation does not authorize renewal.
        auth=self.login()
        code,_,raw=self.http("GET","/api/v2/session",headers=auth)
        self.assertEqual(code,200,raw)
        self.assertEqual(json.loads(raw)["session_mode"],"credential")
        self.assertEqual(self.cli("auth","revoke",self.owner["credential_id"]).returncode,0)
        self.assertEqual(self.http("GET","/api/v2/session",headers=auth)[0],401)

    def test_codex_catalog_is_installation_wide_owner_only(self):
        launcher = """
import sys
from dardatech_platform import codex_catalog
from docsrc.server.runtime import serve
from pathlib import Path
codex_catalog.model_catalog = lambda: {
    "source":"cache", "configured_model":"fixture-sol", "configured_reasoning_effort":"low",
    "fetched_at":None, "models":[{"id":"fixture-sol","value":"codex:fixture-sol",
        "display_name":"Fixture Sol","default_reasoning_effort":"low","reasoning_efforts":["low","high"]}]}
serve(Path(sys.argv[1]),port=0,authentication="required")
"""
        self.start(launcher=launcher)
        path="/api/v2/models/codex"
        self.assertEqual(self.http("GET",path)[0],401)
        self.assertEqual(self.http("GET",path,headers=self.bearer())[0],403)
        self.login()
        result=self.owner_call("GET",path)
        self.assertEqual(result["configured_model"],"fixture-sol")
        self.assertEqual(result["models"][0]["value"],"codex:fixture-sol")
        self.assertEqual(self.http("GET",path+"?unexpected=1",headers={"Cookie":self.cookie})[0],404)

    def test_source_directory_owner_and_cli_share_revision_fenced_state(self):
        self.start(launcher="""import sys
from pathlib import Path
from docsrc.server import source_profiles
from docsrc.server.runtime import serve
source_profiles._lookup=lambda kind, locator: {"display_name":"Fixture profile","description":"Public bio"} if kind=="twitter" else {}
serve(Path(sys.argv[1]),port=0,authentication="required")
""")
        self.assertEqual(self.http("GET","/api/v2/sources",headers=self.bearer())[0],403)
        self.login()
        for definition in (
            {"kind":"rss","settings":{"endpoint":"https://example.org/feed"}},
            {"kind":"twitter","settings":{"accounts":[{"author_url":"https://x.com/fixture",
                                                        "monitoring_reason":"Fixture rates"}]}},
        ):
            self.owner_call("POST","/api/v2/connectors/configure",{"definition":definition})
        path="/api/v2/collections/reference/sources"
        result=self.owner_call("GET",path)
        self.assertEqual(result,json.loads(self.cli("sources","list").stdout))
        self.assertEqual(self.http("GET",path+"/profiles",headers=self.bearer())[0],403)
        self.assertEqual(self.http("GET","/api/v2/collections/other/sources/profiles",headers={"Cookie":self.cookie})[0],403)
        # Local recovery, public fallback and the writer commit run on separate service ticks.
        for _ in range(100):
            profiles=self.owner_call("GET",path+"/profiles")
            if not profiles["pending"]:
                break
            time.sleep(.1)
        self.assertEqual(profiles,{"items":[{"platform":"twitter","locator":"https://x.com/fixture",
            "display_name":"Fixture profile","description":"Public bio"}],"pending":False})
        self.assertEqual(self.owner_call("GET",path+"/profiles?platform=youtube"),{"items":[],"pending":False})
        self.assertEqual(self.owner_call("GET",path+"/profiles?platform=twitter"),profiles)
        self.assertEqual(self.http("GET",path+"/profiles?platform=invalid",headers={"Cookie":self.cookie})[0],400)
        self.stop()
        self.start()
        self.login()
        self.assertEqual(self.owner_call("GET",path)["profiles"], [
            {"platform":"twitter","locator":"https://x.com/fixture","display_name":"Fixture profile"}])
        result=self.owner_call("GET",path)
        self.assertEqual(result,json.loads(self.cli("sources","list").stdout))
        x,rss=sorted(result["items"],key=lambda s:s["endpoints"][0]["platform"],reverse=True)
        self.assertEqual(x["name"], "Fixture profile")
        body={"id":x["id"],"revision":x["revision"],"name":"Fixture analyst","kind":"person",
              "aliases":["Alternate name"],"categories":["Macro"],"monitoring_reason":"Shared rates"}
        self.assertEqual(self.http("POST",path+"/edit",body,headers=self.bearer())[0],403)
        self.owner_call("POST",path+"/edit",body)
        self.assertEqual(self.http("POST",path+"/edit",body,
            {"Cookie":self.cookie,"Origin":self.origin,"X-CSRF-Token":self.csrf})[0],409)
        merged=self.cli("sources","merge",x["id"],rss["id"],"--target-revision",str(x["revision"]+1),"--other-revision","1")
        self.assertEqual(merged.returncode,0,merged.stderr)
        items=self.owner_call("GET",path)["items"]
        self.assertEqual(len(items),1)
        self.assertEqual(items[0]["name"],"Fixture analyst")
        self.assertEqual(items[0]["aliases"],["Alternate name","example.org"])
        self.assertEqual({e["platform"] for e in items[0]["endpoints"]},{"rss","twitter"})
        self.assertEqual({e["monitoring_reason"] for e in items[0]["endpoints"]},{"Shared rates"})
        data=self.owner_call("GET",path)
        renamed=self.owner_call("POST",path+"/rename-category",{"key":"macro","name":"Global Macro","revision":data["category_revisions"]["macro"]})
        self.assertEqual(renamed["items"][0]["categories"],["Global Macro"])
        self.assertEqual(self.http("GET","/api/v2/collections/other/sources",
            headers={"Cookie":self.cookie})[0],403)

    def test_author_review_endpoint_requires_owner(self):
        self.start()
        self.assertEqual(self.http("GET","/api/v2/index/author-review",headers=self.bearer())[0],403)
        self.login()
        result=self.owner_call("GET","/api/v2/index/author-review?view=all")
        self.assertEqual(result,{"items":[],"total":0,"next_offset":None,"unresolved":0,"mapped":0,"known_accounts":0})

    def test_capture_eviction_receipt_and_owner_configuration(self):
        self.start()
        self.login()
        limits=self.owner_call("POST","/api/v2/settings/staging-limits",
                               {"max_items":1,"max_bytes":1048576,"overflow_policy":"oldest-first"})
        self.assertEqual(limits["overflow_policy"],"oldest-first")
        first=envelope("old private staged fixture",handling="stage")
        second=envelope("new private staged fixture",handling="stage")
        self.capture_call(first)
        first_view=self.owner_call("GET","/api/v2/staging?state=inbox")
        before=self.owner_call("POST","/api/v2/navigation-counts",{"staging_view":"inbox"})
        self.assertEqual(before["staging_snapshot"],first_view["staging_snapshot"])
        self.capture_call(second)
        second_view=self.owner_call("GET","/api/v2/staging?state=inbox")
        after=self.owner_call("POST","/api/v2/navigation-counts",{"staging_view":"inbox"})
        self.assertEqual(before["staging"],after["staging"])
        self.assertNotEqual(before["staging_snapshot"],after["staging_snapshot"])
        self.assertEqual(after["staging_snapshot"],second_view["staging_snapshot"])
        response=self.capture_call(first)
        self.assertEqual(response["items"][0]["reason_code"],"capacity_evicted")
        self.assertEqual(response["items"][0]["reference_state"],"not_saved")
        self.assertEqual(response["items"][0]["retention"],"deleted")
        rows=self.owner_call("GET","/api/v2/staging?state=all")
        self.assertEqual(rows["capacity"]["evicted_count"],1)
        self.assertEqual(len(rows["items"]),2)
        self.assertEqual(sum(r.get("reason_code")=="capacity_evicted" for r in rows["items"]),1)
        self.assertEqual(self.owner_call("GET","/api/v2/library")["items"],[])

    def test_library_batch_delete_uses_scoped_confirmed_plan(self):
        self.start()
        self.login()
        for text in ("Batch first synthetic source","Batch second synthetic source","Unselected fixture"):
            self.capture_call(envelope(text))
        rows=self.owner_call("GET","/api/v2/library")["items"]
        self.assertEqual(len(rows),3)
        selected=[{k:r[k] for k in ("source_id","version_id")} for r in rows[:2]]
        for row in reversed(rows):
            self.owner_call("POST","/api/v2/library/"+row["source_id"]+"/bookmark",{"bookmarked":True})
        self.assertEqual([b["source_id"] for b in self.owner_call("GET","/api/v2/overview")["bookmarks"]],
                         [row["source_id"] for row in rows])
        body={"items":selected}
        plan_path="/api/v2/library/batch-delete-plan"
        delete_path="/api/v2/library/batch-delete"
        self.assertNotEqual(self.http("POST",plan_path,body,self.bearer())[0],200)
        plan=self.owner_call("POST",plan_path,body)
        self.assertTrue(plan["can_delete"],plan["items"])
        self.assertEqual(len(plan["items"]),2)
        self.assertEqual(self.owner_call("GET","/api/v2/navigation-counts")["library"],3)
        headers={"Cookie":self.cookie,"Origin":self.origin,"X-CSRF-Token":self.csrf}
        self.assertEqual(self.http("POST",delete_path,{**body,"digest":"0"*64},headers)[0],409)
        result=self.owner_call("POST",delete_path,{**body,"digest":plan["digest"]})
        self.assertEqual(result["status"],"completed")
        self.assertEqual(result["completed"],2)
        self.assertEqual([r["source_id"] for r in self.owner_call("GET","/api/v2/library")["items"]],[rows[2]["source_id"]])
        bookmarks=self.owner_call("POST","/api/v2/library/search",{"bookmarked":True,"dashboard_previews":True})
        self.assertEqual([row["source_id"] for row in bookmarks["items"]],[rows[2]["source_id"]])
        self.assertTrue(bookmarks["items"][0]["bookmarked"])
        self.assertEqual(self.owner_call("GET","/api/v2/navigation-counts")["library"],1)

    def test_library_notes_follow_saved_documents_and_promotion(self):
        from docsrc.core.catalog import Catalog
        from docsrc.core.commands import ReviewCommand
        from docsrc.core.staging import Staging
        from docsrc.server.markdown_preview import library_preview

        def capture(text,context,handling="retain"):
            value=envelope(text,context=context,handling=handling)
            submit(library,LOCAL_OWNER,json.dumps(value).encode())

        with open_installation(self.state) as (installed,db):
            library=Library(installed,db)
            catalog=Catalog(library)
            def notes(**filters):
                return catalog.search(LOCAL_OWNER,noted=True,dashboard_preview=library_preview,**filters)

            capture("Plain",{"user_note":"   "})
            capture("Alpha",{"user_note":"First <script>note</script>"})
            capture("Alpha",{"user_note":"Second"})
            capture("Beta",{"user_note":"Review first"},"stage")
            self.assertEqual(notes()["total"],1)
            alpha,=notes()["items"]
            self.assertEqual({n["text"] for n in alpha["notes"]},{"First <script>note</script>","Second"})
            self.assertNotIn("notes",catalog.search(LOCAL_OWNER)["items"][0])
            staging=Staging(library)
            candidate,=staging.list(LOCAL_OWNER)["items"]
            staging.review(LOCAL_OWNER,ReviewCommand("save-noted",candidate["candidate_id"],candidate["revision"],"promote"))
            self.assertEqual(notes(query="Beta")["items"][0]["notes"][0]["text"],"Review first")
            capture("Gamma",{"user_context":"Investigate"},"save_and_forward")
            gamma,=notes(query="Gamma")["items"]
            self.assertEqual([(n["kind"],n["text"]) for n in gamma["notes"]],[("forward","Investigate")])
            self.assertEqual(notes(limit=1)["total"],3)
            self.assertEqual(notes(limit=1,offset=1)["next_offset"],2)
            self.assertEqual(notes(query="Plain")["items"],[])
            from docsrc.core.deletion import withdraw
            withdraw(library,LOCAL_OWNER,alpha["document_id"],alpha["version_id"])
            self.assertEqual(notes()["total"],2)

    def test_capture_bookmark_applies_on_save_and_exact_retry_respects_removal(self):
        self.start()
        self.login()
        draft=envelope("Bookmark from the Firefox popup")
        draft["items"][0]["bookmark_on_save"]=True
        receipt=self.capture_call(draft)
        document,=self.owner_call("POST","/api/v2/library/search",{"bookmarked":True})["items"]
        self.assertEqual(str(UUID(document["version_id"])),receipt["items"][0]["source_version_id"])
        self.owner_call("POST","/api/v2/library/"+document["source_id"]+"/bookmark",{"bookmarked":False})
        self.assertEqual(self.capture_call(draft),receipt)
        self.assertEqual(self.owner_call("POST","/api/v2/library/search",{"bookmarked":True})["items"],[])

        # A new capture of the same content can mark the existing document.
        draft["capture_id"]=str(uuid4())
        duplicate=self.capture_call(draft)
        self.assertTrue(duplicate["items"][0]["already_saved"])
        bookmarked,=self.owner_call("POST","/api/v2/library/search",{"bookmarked":True})["items"]
        self.assertEqual(bookmarked["source_id"],document["source_id"])

    def test_capture_bookmark_recovers_with_a_cached_save_receipt(self):
        from docsrc.core.models import DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance

        url="https://x.com/fixture/status/42"
        draft=envelope(sensitivity="public")
        draft["items"]=[{"item_id":"1","locator":url,"profile_hint":"tweet","capture_intent":"link_only",
                         "acquisition_policy":"server_if_allowed","handling_intent":"retain"}]

        def produced(request, **options):
            return DocumentPacket(DocumentIdentity("tweet_status","42"),DocumentMetadata("Fixture",source_url=url),
                                  b"Verified fixture.\n",(),"partial",Provenance("fixture",datetime.now(timezone.utc)),
                                  observation_assets=request.observation_assets)

        with open_installation(self.state) as (installed,db):
            library=Library(installed,db)
            with patch("docsrc.core.intake.produce",side_effect=produced):
                previous=submit(library,LOCAL_OWNER,json.dumps(draft).encode())
            draft["capture_id"]=str(uuid4())
            draft["items"][0]["bookmark_on_save"]=True
            raw=json.dumps(draft).encode()
            with patch("docsrc.core.intake.produce",side_effect=AssertionError("must reuse cached acquisition")), \
                 patch.object(library,"_finish",side_effect=OSError("interrupted before commit")):
                with self.assertRaisesRegex(OSError,"interrupted"):
                    submit(library,LOCAL_OWNER,raw)
            self.assertEqual(db.execute("SELECT count(*) FROM library_bookmarks").fetchone()[0],0)
        with open_installation(self.state) as (installed,db):
            library=Library(installed,db)
            library.recover()
            current=submit(library,LOCAL_OWNER,raw)
            self.assertTrue(current["items"][0]["already_saved"])
            self.assertEqual(current["items"][0]["source_version_id"],previous["items"][0]["source_version_id"])
            self.assertEqual(db.execute("SELECT count(*) FROM library_bookmarks").fetchone()[0],1)

    def test_staged_bookmark_intent_settles_on_save_and_is_discarded_on_forward(self):
        from docsrc.core import transient

        def stage(text):
            draft=envelope(text,handling="stage")
            draft["items"][0]["bookmark_on_save"]=True
            return self.capture_call(draft)

        self.start()
        self.login()
        stage("Stage this and bookmark it when saved")
        self.assertEqual(self.owner_call("POST","/api/v2/library/search",{"bookmarked":True})["items"],[])
        candidate,=self.owner_call("GET","/api/v2/staging")["items"]
        route="/api/v2/staging/"+candidate["candidate_id"]+"/actions"
        self.owner_call("POST",route,{"request_id":"save-staged-bookmark","revision":candidate["revision"],
                                     "action":"archive_only"})
        saved,=self.owner_call("POST","/api/v2/library/search",{"bookmarked":True})["items"]

        stage("Stage a second item and forward it")
        candidate,=self.owner_call("GET","/api/v2/staging")["items"]
        route="/api/v2/staging/"+candidate["candidate_id"]+"/actions"
        forwarded=self.owner_call("POST",route,{"request_id":"forward-staged-bookmark","revision":candidate["revision"],
                                               "action":"deliver"})
        self.assertEqual(forwarded["status"],"delivery_approved")
        direct=envelope("Ignore the bookmark flag on direct Forward",handling="forward")
        direct["items"][0]["bookmark_on_save"]=True
        self.capture_call(direct)
        self.stop()
        with open_installation(self.state) as (installed,db):
            library=Library(installed,db)
            versions=db.execute("SELECT version_id FROM delivery_ext_transients").fetchall()
            self.assertEqual(len(versions),2)
            for version, in versions:
                transient.promote(library,LOCAL_OWNER,"reference",version,"save-forward-"+version)
            rows=db.execute("SELECT document_id FROM library_bookmarks").fetchall()
            self.assertEqual([r["document_id"] for r in rows],[saved["source_id"]])

    def test_capture_replay_exact_bytes_download_and_deletion(self):
        self.start()
        value=envelope("Literal <script>fixture()</script> browser text")
        saved=self.capture_call(value)
        item=saved["items"][0]
        self.assertEqual(item["processing_state"],"registered")
        self.assertTrue(item["native_commit_verified"])
        self.assertEqual(item["assessment"]["confidence"],"low")
        self.assertEqual(self.capture_call(value),saved)
        cid=value["capture_id"]
        self.assertEqual(json.loads(self.http("GET","/api/v2/captures/by-request/"+cid,headers=self.bearer())[2]),saved)
        self.assertEqual(self.http("GET","/api/v2/captures/"+cid,headers=self.bearer(self.other))[0],404)
        changed=json.loads(json.dumps(value))
        changed["items"][0]["text"]="Changed"
        code,headers,raw=self.http("POST","/api/v2/captures",changed,self.bearer())
        self.assertEqual(code,409,raw)
        self.assertEqual(headers["X-Docsrc-Error"],"capture_id_conflict")
        binding=sha256(json.dumps(value,separators=(",",":")).encode()).hexdigest()
        by_request="/api/v2/captures/by-request/"+cid
        code,headers,raw=self.http("GET",by_request,headers=self.bearer()|{"X-Docsrc-Capture-Binding":binding})
        self.assertEqual(code,200,raw)
        self.assertEqual(headers["X-Docsrc-Capture-Binding"],binding)
        self.assertEqual(json.loads(raw),saved)
        code,headers,raw=self.http("GET",by_request,headers=self.bearer()|{"X-Docsrc-Capture-Binding":"0"*64})
        self.assertEqual(code,409,raw)
        self.assertEqual(headers["X-Docsrc-Error"],"capture_id_conflict")
        self.login()
        row=self.owner_call("GET","/api/v2/library")["items"][0]
        self.assertEqual(str(UUID(row["version_id"])),item["source_version_id"])
        base="/api/v2/library/"+row["source_id"]+"/versions/"+row["version_id"]
        preview=self.owner_call("GET",base+"/preview")
        history=self.owner_call("GET","/api/v2/captures")
        receipt=next(r for r in history["items"] if r["capture_id"]==value["capture_id"])
        self.assertEqual(receipt["dashboard"]["source_id"],row["source_id"])
        self.assertEqual(receipt["dashboard"]["version_id"],row["version_id"])
        self.assertTrue(receipt["dashboard"]["title"])
        self.assertIn("browser text",preview["text"])
        self.assertIn("browser text",json.dumps(preview["nodes"]))
        self.assertNotIn("Private review note",preview["text"])
        self.assertNotIn("<script>",preview["text"])
        code,headers,raw=self.http("GET",base+"/artifact?"+urlencode({"role":"original","name":"browser.txt"}),
                                  headers={"Cookie":self.cookie})
        self.assertEqual(code,200)
        self.assertEqual(headers["Content-Type"],"application/octet-stream")
        self.assertIn("attachment",headers["Content-Disposition"])
        self.assertEqual(raw,value["items"][0]["text"].encode())
        base="/api/v2/library/"+row["source_id"]
        plan=self.owner_call("GET",base+"/delete-plan")
        self.assertTrue(plan["can_delete"],plan["blockers"])
        self.assertEqual(self.owner_call("POST",base+"/delete",{"digest":plan["digest"]})["status"],"completed")
        status=json.loads(self.http("GET","/api/v2/captures/"+cid,headers=self.bearer())[2])
        self.assertEqual(status["items"][0]["retention"],"deleted")
        self.assertFalse(status["items"][0]["native_commit_verified"])
        self.assertEqual(self.capture_call(value)["items"][0]["retention"],"deleted")
        self.stop()
        with open_installation(self.state) as (_,db):
            record=db.execute("SELECT note,rationale,confidence FROM capture_requests WHERE capture_id=?",(cid,)).fetchone()
            self.assertEqual(tuple(record),(None,None,"unassessed"))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_new_capture_save_readmits_a_deleted_item_but_earlier_capture_does_not(self):
        self.start()
        path="/api/v2/captures"
        original=envelope("Synthetic document to save again")
        first=self.capture_call(original)
        self.login()
        old,=self.owner_call("GET","/api/v2/library")["items"]
        base="/api/v2/library/"+old["source_id"]
        earlier={**original,"capture_id":str(uuid4()),"submitted_at":first["received_at"]}
        plan=self.owner_call("GET",base+"/delete-plan")
        self.assertEqual(self.owner_call("POST",base+"/delete",{"digest":plan["digest"]})["status"],"completed")

        code,headers,raw=self.http("POST",path,earlier,self.bearer())
        self.assertEqual((code,headers["X-Docsrc-Error"]),(409,"capture_rejected"),raw)
        self.assertIn("deleted from the Library",json.loads(raw)["detail"])
        for handling in ("stage","forward"):
            code,_,raw=self.http("POST",path,envelope(original["items"][0]["text"],handling=handling),self.bearer())
            self.assertEqual(code,409,raw)
        self.assertEqual(self.owner_call("GET","/api/v2/library")["items"],[])

        second={**original,"capture_id":str(uuid4()),"submitted_at":datetime.now(timezone.utc).isoformat()}
        new=self.capture_call(second)["items"][0]
        self.assertEqual(new["reference_state"],"saved")
        self.assertNotEqual(new["source_version_id"],first["items"][0]["source_version_id"])
        active,=self.owner_call("GET","/api/v2/library")["items"]
        self.assertNotEqual(active["source_id"],old["source_id"])
        self.assertEqual(self.capture_call(original)["items"][0]["retention"],"deleted")
        self.assertEqual(self.capture_call(second)["items"][0],new)

    def test_staged_image_and_snapshot_review_without_retrieval(self):
        self.start()
        image={"capture_id":str(uuid4()),"requested_destination":"reference","sensitivity":"unknown",
               "filename":"fixture.png","media_type":"image/png","content_base64":base64.b64encode(PNG).decode(),
               "handling_intent":"stage","profile":"image"}
        result=self.capture_call(image,"/api/v2/images")
        self.assertEqual(result["items"][0]["reference_state"],"staged")
        invalid=dict(image,capture_id=str(uuid4()),content_base64=base64.b64encode(b"not an image").decode())
        self.assertEqual(self.http("POST","/api/v2/images",invalid,self.bearer())[0],422)
        changed=dict(image,filename="changed.png")
        self.assertEqual(self.http("POST","/api/v2/images",changed,self.bearer())[0],409)
        value=envelope(handling="stage")
        item=value["items"][0]
        del item["text"]
        item.update(locator="https://example.org/article",capture_intent="selection",
                    snapshot={"scope":"selection","format":"text","content":"Exact selected text",
                              "extractor":"firefox","extractor_version":"1","truncated":False,"warnings":[]})
        snapshot=self.capture_call(value)
        self.assertEqual(snapshot["items"][0]["reference_state"],"staged")
        self.login()
        staged=self.owner_call("GET","/api/v2/staging")["items"]
        self.assertEqual(len(staged),2)
        pic=next(r for r in staged if r.get("input",{}).get("file"))
        txt=next(r for r in staged if r["candidate_id"]!=pic["candidate_id"])
        self.assertEqual(self.owner_call("GET","/api/v2/library")["items"],[])
        base="/api/v2/staging/"+pic["candidate_id"]
        raw=self.owner_call("GET",base+"/artifact?"+urlencode({"revision":pic["revision"],"role":"original","name":"fixture.png"}))
        self.assertEqual(raw,PNG)
        preview,=self.owner_call("GET",base)["images"]
        self.assertTrue(preview["ready"])
        selector={"revision":pic["revision"],"image":preview["id"]}
        image_url=base+"/image?"+urlencode(selector)
        code,headers,body=self.http("GET",image_url,headers={"Cookie":self.cookie})
        self.assertEqual((code,headers["Content-Type"],body),(200,"image/png",PNG))
        self.assertEqual(headers["X-Content-Type-Options"],"nosniff")
        self.assertEqual(self.http("POST",base+"/image",selector,{"Cookie":self.cookie,"Origin":self.origin})[0],403)
        self.assertEqual(self.owner_call("POST",base+"/image",selector),{"ready":True})
        self.assertEqual(self.owner_call("POST",base+"/actions",{"request_id":"discard-image","revision":pic["revision"],"action":"discard"})["status"],"discarded")
        self.assertEqual(self.http("GET",image_url,headers={"Cookie":self.cookie})[0],409)
        detail=self.owner_call("GET","/api/v2/staging/"+txt["candidate_id"])
        self.assertEqual(detail["capture_annotations"][0]["note"],value["context"]["user_note"])
        self.assertEqual(detail["outputs"][0]["preview"],"Exact selected text\n")
        promoted=self.owner_call("POST","/api/v2/staging/"+txt["candidate_id"]+"/actions",
                                 {"request_id":"promote-snapshot","revision":txt["revision"],"action":"promote"})
        self.assertEqual(promoted["status"],"promoted")
        status=json.loads(self.http("GET","/api/v2/captures/"+value["capture_id"],headers=self.bearer())[2])
        self.assertEqual(status["items"][0]["processing_state"],"registered")
        self.assertEqual(status["items"][0]["coverage"],"excerpt")
        self.assertEqual(json.loads(self.http("GET","/api/v2/captures/"+image["capture_id"],headers=self.bearer())[2])["items"][0]["retention"],"deleted")

    def test_bounded_contract_and_no_arbitrary_local_access(self):
        self.start()
        value=envelope(requested_destination="clinical")
        self.assertEqual(self.http("POST","/api/v2/captures",value,self.bearer())[0],403)
        value=envelope()
        value["items"][0]["file"]={"path":"/etc/passwd"}
        self.assertEqual(self.http("POST","/api/v2/captures",value,self.bearer())[0],422)
        value=envelope()
        value["items"][0].update(locator="http://127.0.0.1/private",capture_intent="url_only",acquisition_policy="server_if_allowed")
        del value["items"][0]["text"]
        self.assertEqual(self.http("POST","/api/v2/captures",value,self.bearer())[0],422)
        # Check size before allocating or reading body.
        self.assertEqual(self.http("POST","/api/v2/captures",b"",self.bearer()|{"Content-Length":str(3*1024**2)})[0],413)
        self.assertEqual(self.http("POST","/api/v2/local",{},self.bearer())[0],403)
        self.login()
        self.assertEqual(self.http("POST","/api/v2/local",{},{"Cookie":self.cookie,"Origin":self.origin,"X-CSRF-Token":self.csrf})[0],404)
        self.assertEqual(self.http("GET","/../../etc/passwd",headers={"Cookie":self.cookie})[0],404)

    def test_staged_timeline_preview_uses_retained_evidence(self):
        from docsrc.acquisition.tweet_timeline import fetch_page
        from docsrc.core.staging import Staging
        from datetime import timedelta
        now=datetime.now(timezone.utc)
        def node(sid,text,handle):
            return {"id":sid,"url":f"https://x.com/{handle}/status/{sid}","text":text,
                    "created_at":(now-timedelta(hours=1)).isoformat(),
                    "author":{"id":"123","name":"Fixture Writer","screen_name":handle}}
        text="Literal <script>fixture()</script>\nTweet evidence"
        focal=node("42",text,"Fixture")
        focal["quote"]=node("41","Quoted evidence","Other")
        data=json.dumps({"code":200,"results":[focal]}).encode()
        item=fetch_page("https://x.com/Fixture",begin=now-timedelta(days=1),end=now,
                        include_thread=False,media="none",get=lambda *_:data).items[0]
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            receipt=Staging(lib).stage(LOCAL_OWNER,IntakeRequest("timeline-preview","reference",AdmissionPolicy.STAGE,item.request))
        self.start()
        auth=self.login()
        staged=self.owner_call("GET","/api/v2/staging")["items"][0]
        self.assertEqual(staged["retrieval"],"unacquired")
        self.assertEqual(staged["tweet_preview"]["text"],text)
        self.assertEqual(staged["tweet_preview"]["quote"]["text"],"Quoted evidence")
        self.assertEqual(staged["tweet_preview"]["handle"],"fixture")
        self.assertEqual(staged["candidate_id"],receipt.candidate_id)
        detail=self.owner_call("GET","/api/v2/staging/"+receipt.candidate_id)
        self.assertEqual(detail["tweet_preview"],staged["tweet_preview"])
        self.assertEqual(detail["revision"],staged["revision"])
        self.assertEqual(detail["tweet_preview"]["media_mode"],"none")
        self.assertFalse(detail["tweet_preview"]["include_thread"])
        self.assertEqual(self.owner_call("GET","/api/v2/navigation-counts"),{"staging":1,"library":0})
        pending={"pending_discards":[receipt.candidate_id,"f"*32,receipt.candidate_id]}
        self.assertEqual(self.owner_call("POST","/api/v2/navigation-counts",pending),
                         {"staging":1,"library":0,"pending_inbox":[receipt.candidate_id]})
        self.assertNotEqual(self.http("POST","/api/v2/navigation-counts",pending,headers=self.bearer())[0],200)
        self.assertNotEqual(self.http("GET","/api/v2/navigation-counts",headers=self.bearer())[0],200)
        self.assertEqual(self.http("GET","/api/v2/navigation-counts")[0],401)
        self.assertEqual(self.owner_call("GET","/api/v2/library")["items"],[])
        self.assertNotEqual(self.http("GET","/api/v2/staging",headers=self.bearer())[0],200)
        action={"request_id":str(uuid4()),"revision":staged["revision"],"action":"save_tweet"}
        endpoint="/api/v2/staging/"+receipt.candidate_id+"/actions"
        saved=self.owner_call("POST",endpoint,action)
        self.assertEqual(saved["status"],"promoted")
        self.assertEqual(self.owner_call("POST",endpoint,action),saved)
        code,headers,raw=self.http("POST",endpoint,{**action,"request_id":str(uuid4()),"action":"discard"},auth)
        self.assertEqual((code,headers["X-Docsrc-Error"]),(409,"action_conflict"))
        self.assertIn("This item changed after the review action was requested",json.loads(raw)["detail"])
        code,headers,raw=self.http("POST","/api/v2/staging/classifier-audit/correct",
            {"actor":"fixture","request_id":"expired","action":"withdraw_ephemeral","binding":"0"*64},auth)
        self.assertEqual((code,headers["X-Docsrc-Error"]),(409,"action_conflict"))
        self.assertIn("This classifier audit entry expired or is no longer available",json.loads(raw)["detail"])
        self.assertEqual(self.owner_call("GET","/api/v2/staging")["items"],[])
        self.assertEqual(self.owner_call("GET","/api/v2/navigation-counts"),{"staging":0,"library":1})
        self.assertEqual(self.owner_call("POST","/api/v2/navigation-counts",pending),
                         {"staging":0,"library":1,"pending_inbox":[]})
        row=self.owner_call("GET","/api/v2/library")["items"][0]
        self.assertEqual(saved["outputs"],[{k:row[k] for k in ("source_id","version_id")}])
        inline=self.owner_call("POST","/api/v2/library/search",{"dashboard_previews":True})["items"][0]
        self.assertEqual(inline["version_count"],1)
        self.assertIn("Quoted evidence",json.dumps(inline["preview"]["nodes"]))

    def test_forward_unacquired_timeline_through_http_service(self):
        from docsrc.acquisition.tweet_timeline import fetch_page
        from docsrc.core import delivery
        from docsrc.core.staging import Staging
        from test_twitter_timeline import BEGIN,NOW,node,page
        request=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,
            include_thread=False,media="none",get=lambda *_:page(node(42))).items[0].request
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            delivery.create_subscription(lib,LOCAL_OWNER,"reference","forward","from_now")
            candidate=Staging(lib).stage(LOCAL_OWNER,IntakeRequest("timeline-forward","reference",AdmissionPolicy.STAGE,request))
        self.start()
        self.login()
        url="/api/v2/staging/"+candidate.candidate_id
        action={"request_id":str(uuid4()),"revision":candidate.revision,"action":"deliver"}
        result=self.owner_call("POST",url+"/actions",action)
        self.assertEqual(result["status"],"delivery_approved")
        self.assertEqual(result["matched_subscriptions"],1)
        self.assertEqual(self.owner_call("POST",url+"/actions",action),result)
        current=self.owner_call("GET",url)
        self.assertEqual(current["state"],"forwarded")
        self.assertEqual(current["retrieval"],"none")
        self.assertTrue(result["resolved"])
        self.assertEqual(self.owner_call("GET","/api/v2/library")["items"],[])
        self.assertEqual(self.owner_call("GET","/api/v2/operations")["pending_independent_reviews"],0)

    def test_staging_forward_reuses_the_slot_and_bytes_at_capacity(self):
        from docsrc.core.staging import Staging
        from test_staging import packet

        with open_installation(self.state) as (installation,db):
            stage=Staging(Library(installation,db))
            item=stage.stage(LOCAL_OWNER,IntakeRequest("forward-capacity","reference",AdmissionPolicy.STAGE,
                packet("forward-capacity","Synthetic forward.")))
            capacity=stage.capacity(LOCAL_OWNER)
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=capacity["bytes"])
        self.start()
        auth=self.login()
        url="/api/v2/collections/reference/staging/"+item.candidate_id
        action={"request_id":str(uuid4()),"revision":item.revision,"action":"deliver"}
        code,_,raw=self.http("POST",url+"/actions",{**action,"revision":"private fixture content"},auth)
        self.assertEqual(code,422)
        self.assertRegex(json.loads(raw)["detail"],r"Staging action rejected \(error [a-f0-9]{12}\)")
        self.assertNotIn(b"private fixture content",raw)

        result=self.owner_call("POST",url+"/actions",action)
        self.assertEqual((result["status"],result["waiting_for_consumer"]),("delivery_approved",1))
        self.assertEqual(self.owner_call("POST",url+"/actions",action),result)
        current=self.owner_call("GET",url)
        self.assertEqual((current["state"],current["revision"],current["retrieval"]),("forwarded",item.revision+1,"none"))
        usage=self.owner_call("GET","/api/v2/staging")["capacity"]
        self.assertEqual((usage["items"],usage["inbox_items"],usage["transient_items"],usage["bytes"]),
                         (1,0,1,capacity["bytes"]))

    def test_staging_forward_reports_acquisition_failure_without_provider_details(self):
        from docsrc.acquisition.tweet_timeline import fetch_page
        from docsrc.core.staging import Staging
        from test_twitter_timeline import ARTICLE, BEGIN, NOW, node, page

        with open_installation(self.state) as (installation,db):
            stage=Staging(Library(installation,db))
            items=[]
            for post in (node(42,article=ARTICLE),node(43)):
                request=fetch_page("https://x.com/fixture",begin=BEGIN,end=NOW,include_thread=False,
                    media="none",get=lambda *_:page(post)).items[0].request
                items.append(stage.stage(LOCAL_OWNER,IntakeRequest("forward-"+str(post["id"]),
                    "reference",AdmissionPolicy.STAGE,request)))
        self.start(launcher="""import sys
from pathlib import Path
from docsrc.acquisition.x_article import ArticleBodyUnavailable
from docsrc.core import staging
from docsrc.server.runtime import serve
def fail(request, **kwargs):
    if request.locator.endswith("/42"):
        raise ArticleBodyUnavailable()
    raise ValueError("private fixture provider response")
staging.produce=fail
serve(Path(sys.argv[1]),0,authentication="required")
""")
        auth=self.login()
        for item,error,detail in zip(items,("article_body_unavailable","staged_acquisition_failed"),
                ("X Article body unavailable","Docsrc could not acquire the content needed for this action")):
            with self.subTest(error=error):
                url="/api/v2/staging/"+item.candidate_id
                code,headers,raw=self.http("POST",url+"/actions",
                    {"request_id":str(uuid4()),"revision":item.revision,"action":"deliver"},auth)
                self.assertEqual((code,headers.get("X-Docsrc-Error")),(422,error),raw)
                self.assertIn(detail,json.loads(raw)["detail"])
                self.assertNotIn(b"private fixture provider response",raw)
                current=self.owner_call("GET",url)
                self.assertEqual((current["state"],current["retrieval"]),("inbox","failed"))
                self.assertFalse(current.get("forwarding_approved"))

    def test_capture_lookup_pins_destination_and_finds_saved_page(self):
        locator="https://example.org/story?id=1"
        value=envelope()
        item=value["items"][0]
        item.pop("text")
        item.update(locator=locator,capture_intent="page",snapshot={"scope":"article_extract","format":"text",
            "content":"A page already saved by the owner.", "extractor":"fixture","extractor_version":"1"})
        with open_installation(self.state) as (installed,db):
            submit(Library(installed,db),LOCAL_OWNER,json.dumps(value).encode())
        self.start()
        code,_,data=self.http("GET","/api/v2/capabilities",headers=self.bearer())
        self.assertEqual(code,200,data)
        caps=json.loads(data)
        self.assertTrue(caps["capture_lookup"])
        headers=self.bearer()|{"X-Docsrc-Installation":caps["installation_id"],"X-Docsrc-Principal":caps["principal_id"]}
        path="/api/v2/collections/reference/capture-lookup"
        body={"locator":locator+"&utm_source=fixture#section"}
        code,_,data=self.http("POST",path,body,headers)
        self.assertEqual(code,200,data)
        self.assertEqual(json.loads(data),{"collection":"reference","saved":True,"forwarding":"none","seen":True})
        self.assertEqual(self.http("POST",path,body,self.bearer())[0],403)
        self.assertEqual(self.http("POST",path.replace("/reference/","/another/"),body,headers)[0],403)
        code,_,data=self.http("POST",path,{"locator":"https://example.org/story?id=2"},headers)
        self.assertEqual(code,200,data)
        self.assertFalse(json.loads(data)["saved"])

    def test_capture_contract_reports_installed_build_and_rejects_mismatched_client(self):
        from docsrc.server.capture import CAPTURE_CONTRACT_REVISION
        from docsrc.version import version_text

        self.start()
        grant=self.bearer()
        status,_,raw=self.http("GET","/api/v2/capabilities",headers=grant)
        self.assertEqual(status,200)
        caps=json.loads(raw)
        revision=caps["capture_contract_revision"]
        self.assertEqual(revision,CAPTURE_CONTRACT_REVISION)
        self.assertEqual(caps["server_version"],version_text())
        path="/api/v2/collections/reference/captures"
        headers=grant|{"X-Docsrc-Installation":caps["installation_id"],"X-Docsrc-Principal":caps["principal_id"]}
        value=envelope("Synthetic capture contract check",handling="stage")
        for other in (revision-1,revision+1):
            status,response,raw=self.http("POST",path,value,headers|{"X-Docsrc-Capture-Contract":str(other)})
            self.assertEqual(status,409,raw)
            self.assertEqual(response["X-Docsrc-Error"],"capture_contract_mismatch")
            detail=json.loads(raw)
            self.assertEqual(detail["server_version"],caps["server_version"])
            self.assertEqual(detail["capture_contract_revision"],revision)
        status,_,_=self.http("GET",path+"/by-request/"+value["capture_id"],headers=headers)
        self.assertEqual(status,404)

        current=headers|{"X-Docsrc-Capture-Contract":str(revision)}
        status,response,raw=self.http("POST",path,{**value,"unknown_field":"private fixture content"},current)
        self.assertEqual(status,422)
        self.assertEqual(response["X-Docsrc-Error"],"capture_contract_rejected")
        self.assertNotIn(b"private fixture content",raw)
        status,_,raw=self.http("POST",path,value,current)
        self.assertEqual(status,202,raw)
        self.assertEqual(self.capture_call(value),json.loads(raw))

    def test_capture_forward_only_replays_and_preserves_library(self):
        from docsrc.core import delivery
        with open_installation(self.state) as (installed,db):
            lib=Library(installed,db)
            sub=delivery.create_subscription(lib,LOCAL_OWNER,"reference","capture-forward","from_now")
            archive=delivery.create_subscription(lib,LOCAL_OWNER,"reference","archive-feed","from_now",filter="archived")
            token=delivery.issue_token(lib,LOCAL_OWNER,"reference",sub["id"])["token"]
            other_token=delivery.issue_token(lib,LOCAL_OWNER,"reference",archive["id"])["token"]
        self.start()
        self.login()
        value=envelope("Forwarded browser text",handling="forward")
        note="Please analyze this company."
        value["context"]["user_context"]=note
        sent=self.capture_call(value)
        self.assertNotIn(note,json.dumps(sent))
        item=sent["items"][0]
        self.assertEqual((item["handling_intent"],item["disposition"],item["delivery_state"]),("forward","forwarded","pending"))
        self.assertFalse(item["native_commit_verified"])
        self.assertEqual(self.capture_call(value),sent)
        self.assertEqual(self.owner_call("GET","/api/v2/library")["items"],[])
        self.assertEqual(self.owner_call("GET","/api/v2/staging")["items"],[])
        base="/api/v2/delivery/"+sub["id"]
        headers={"Authorization":"Bearer "+token,"X-Docsrc-Installation":self.info["installation_id"]}
        code,_,raw=self.http("POST",base+"/pull",{},headers)
        self.assertEqual(code,200,raw)
        leased=json.loads(raw)
        event=leased["event"]
        self.assertEqual(event["version_id"],item["source_version_id"].replace("-",""))
        self.assertNotIn("Private review note",json.dumps(leased))
        self.assertNotIn(note,json.dumps(leased))
        context_index=next(index for index,a in enumerate(leased["artifacts"]) if a["role"]=="user_context")
        self.assertEqual(leased["artifacts"][context_index]["name"],"user-context.md")
        route=f"/events/{event['id']}/artifacts/{context_index}"
        lease_header={"X-Docsrc-Lease":leased["lease_id"]}
        code,_,artifact=self.http("GET",base+route,headers=headers|lease_header)
        self.assertEqual((code,artifact),(200,delivery.context_bytes(note)))
        code,_,forbidden=self.http("GET","/api/v2/delivery/"+archive["id"]+route,
                                    headers=headers|lease_header|{"Authorization":"Bearer "+other_token})
        self.assertEqual(code,422,forbidden)
        self.assertNotIn(note.encode(),forbidden)
        changed={**value,"capture_id":str(uuid4()),"context":{**value["context"],"user_context":"Different note"}}
        code,_,raw=self.http("POST","/api/v2/captures",changed,self.bearer())
        self.assertEqual(code,409,raw)
        self.assertIn(b"Existing events keep their original context",raw)
        self.assertEqual(json.loads(self.http("POST",base+"/pull",{},headers)[2]),leased)
        ack={"ack_id":"b"*32,"lease_id":leased["lease_id"],"event_digest":event["event_digest"],
             "manifest_digest":event["manifest_digest"]}
        self.assertEqual(self.http("POST",base+"/events/"+event["id"]+"/ack",ack,headers)[0],200)
        self.assertEqual(self.capture_call(value)["items"][0]["delivery_state"],"acknowledged")
        self.assertIsNone(json.loads(self.http("POST",base+"/pull",{},headers)[2])["event"])
        feeds=self.owner_call("GET","/api/v2/consumers")["items"]
        self.assertEqual(next(row for row in feeds if row["name"]=="archive-feed")["counts"].get("pending",0),0)

    def test_direct_capture_forward_queues_with_full_staging(self):
        from docsrc.core import delivery
        from docsrc.core.staging import Staging
        from test_staging import packet

        with open_installation(self.state) as (i,db):
            library=Library(i,db)
            stage=Staging(library)
            staged=stage.stage(LOCAL_OWNER,IntakeRequest("staged-item", "reference", AdmissionPolicy.STAGE,
                packet("staged-item","Protect this staged payload.")))
            size=stage.capacity(LOCAL_OWNER)["bytes"]
            stage.configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=size,overflow="reject")
            delivery.create_subscription(library,LOCAL_OWNER,"reference","fixture-feed","from_now")
        self.start()
        self.login()
        value=envelope(sensitivity="public",items=[{"item_id":"1","locator":"https://x.com/fixture/status/42",
            "profile_hint":"tweet","capture_intent":"page","acquisition_policy":"none","handling_intent":"forward",
            "snapshot":{"scope":"visible_post","format":"text","content":"Queue this post directly.",
                        "extractor":"bounded_semantic_dom","extractor_version":"1"}}])
        sent=self.capture_call(value)
        self.assertEqual(sent["items"][0]["delivery_state"],"pending")
        self.assertEqual(self.capture_call(value),sent)
        audit,=self.owner_call("GET","/api/v2/consumers/audit")["items"]
        self.assertEqual(audit["version_id"],sent["items"][0]["source_version_id"].replace("-",""))
        self.assertEqual(self.owner_call("GET","/api/v2/library")["items"],[])

        self.stop()
        self.start()
        self.login()
        staging=self.owner_call("GET","/api/v2/staging")
        self.assertEqual([row["candidate_id"] for row in staging["items"]],[staged.candidate_id])
        usage=staging["capacity"]
        self.assertEqual((usage["items"],usage["bytes"],usage["installation_bytes"],usage["transient_items"]),
                         (1,size,size,0))
        self.assertEqual(self.http("POST","/api/v2/captures",envelope("Another staging candidate",handling="stage"),
                                   self.bearer())[0],422)
        self.assertEqual(self.capture_call(value),sent)

    def test_direct_capture_forward_retry_after_low_disk_space(self):
        from types import SimpleNamespace
        from docsrc.core import delivery
        from docsrc.core.staging import FREE_RESERVE, StagingCapacityExceeded

        raw=json.dumps(envelope("Retain these bytes for delivery",handling="forward")).encode()
        with open_installation(self.state) as (i,db):
            library=Library(i,db)
            delivery.create_subscription(library,LOCAL_OWNER,"reference","fixture-feed","from_now")
            with patch("docsrc.core.transient.shutil.disk_usage",return_value=SimpleNamespace(free=FREE_RESERVE)):
                with self.assertRaisesRegex(StagingCapacityExceeded,"more free disk space"):
                    submit(library,LOCAL_OWNER,raw)
            from docsrc.core.capture_diagnostics import recent
            issue,=recent(self.state,"reference")
            self.assertIn("more free disk space",issue["detail"])
            self.assertFalse(db.execute("SELECT 1 FROM delivery_ext_transients").fetchone())
            result=submit(library,LOCAL_OWNER,raw)
            self.assertEqual(result["items"][0]["delivery_state"],"pending")
            self.assertEqual(submit(library,LOCAL_OWNER,raw),result)
            self.assertEqual(db.execute("SELECT count(*) FROM consumer_deliveries").fetchone()[0],1)

    def test_capture_forward_waiting_and_full_waiting_queue_have_distinct_outcomes(self):
        from docsrc.core import delivery
        from docsrc.core.staging import Staging
        from test_staging import packet

        with open_installation(self.state) as (i,db):
            library=Library(i,db)
            staging=Staging(library)
            staging.stage(LOCAL_OWNER,IntakeRequest("fill-stage","reference",AdmissionPolicy.STAGE,packet("stage")))
            staging.configure_limits(LOCAL_OWNER,"reference",max_items=1,max_bytes=staging.capacity(LOCAL_OWNER)["bytes"])
            delivery.configure_waiting(library,LOCAL_OWNER,"reference",0,1)
        self.start()
        self.login()
        first=self.capture_call(envelope("Waiting for a matching consumer",handling="forward"))
        self.assertEqual(first["items"][0]["delivery_state"],"waiting")
        self.assertEqual(self.owner_call("GET","/api/v2/consumers/waiting")["total"],1)
        self.assertEqual(self.owner_call("GET","/api/v2/consumers/audit")["items"],[])

        value=envelope("Cannot enter the full waiting queue",handling="forward")
        raw=json.dumps(value).encode()
        route="/api/v2/collections/reference/captures"
        code,headers,body=self.http("POST",route,raw,self.bearer())
        self.assertEqual((code,headers.get("X-Docsrc-Error")),(429,"waiting_capacity_exceeded"),body)
        self.assertIn("Waiting for consumer is full",json.loads(body)["detail"])
        url=route+"/by-request/"+value["capture_id"]
        bound=self.bearer()|{"X-Docsrc-Capture-Binding":sha256(raw).hexdigest()}
        code,_,body=self.http("GET",url,headers=bound)
        self.assertEqual(code,200,body)
        item,=json.loads(body)["items"]
        self.assertEqual((item["processing_state"],item["reason_code"],item["retryable"]),
                         ("needs_reconciliation","not_finalized",True))
        self.assertEqual(self.owner_call("GET","/api/v2/consumers/waiting")["total"],1)
        self.assertEqual(self.owner_call("GET","/api/v2/consumers/audit")["items"],[])

        self.owner_call("POST","/api/v2/consumers",{"name":"fixture-feed","backfill":"from_now"})
        code,_,body=self.http("POST",route,raw,self.bearer())
        self.assertEqual(code,202,body)
        sent=json.loads(body)
        self.assertEqual(sent["items"][0]["delivery_state"],"pending")
        self.assertEqual(json.loads(self.http("POST",route,raw,self.bearer())[2]),sent)
        audit,=self.owner_call("GET","/api/v2/consumers/audit")["items"]
        self.assertEqual(audit["version_id"],sent["items"][0]["source_version_id"].replace("-",""))

    def test_capture_forward_distinguishes_active_retrieval_from_retryable_failure(self):
        from concurrent.futures import ThreadPoolExecutor
        from textwrap import dedent

        launcher=dedent("""
            from pathlib import Path
            import sys, time
            from docsrc.acquisition.tweet_fetch import TweetUnavailable
            from docsrc.cli import main
            from docsrc.server import capture
            state=Path(sys.argv[1])
            def produce(*args,**kwargs):
                (state/"retrieving").touch()
                deadline=time.monotonic()+8
                while not (state/"finish-retrieval").exists() and time.monotonic()<deadline:
                    time.sleep(0.02)
                raise TweetUnavailable("synthetic private provider details")
            capture.produce=produce
            main(["--installation",str(state),"serve","--port","0","--auth","required"])
        """)
        self.start(launcher=launcher)
        value=envelope(sensitivity="public",items=[{"item_id":"1","locator":"https://x.com/fixture/status/42",
            "profile_hint":"tweet","capture_intent":"link_only","acquisition_policy":"server_if_allowed","handling_intent":"forward"}])
        raw=json.dumps(value).encode()
        base="/api/v2/collections/reference/captures"
        by_request=base+"/by-request/"+value["capture_id"]
        bound=self.bearer()|{"X-Docsrc-Capture-Binding":sha256(raw).hexdigest()}
        with ThreadPoolExecutor(max_workers=1) as executor:
            response=executor.submit(self.http,"POST",base,raw,self.bearer())
            try:
                deadline=time.monotonic()+4
                while not (self.state/"retrieving").exists() and time.monotonic()<deadline:
                    time.sleep(0.02)
                code,_,data=self.http("GET",by_request,headers=bound)
                self.assertEqual(code,200,data)
                item,=json.loads(data)["items"]
                self.assertEqual((item["reason_code"],item["retryable"]),("capture_in_progress",False))
            finally:
                (self.state/"finish-retrieval").touch()
            code,headers,data=response.result(timeout=4)
        self.assertEqual((code,headers.get("X-Docsrc-Error")),(422,"capture_source_unavailable"),data)
        self.assertIn(b"could not retrieve this X post",data)
        self.assertNotIn(b"private provider details",data)
        self.assertEqual(self.http("GET","/api/v2/operations",headers=self.bearer())[0],403)
        self.login()
        issue,=self.owner_call("GET","/api/v2/operations")["operations"]["capture_diagnostics"]
        self.assertEqual((issue["capture_id"],issue["action"]),(value["capture_id"],"forward"))
        self.assertIn("X post unavailable",issue["detail"])
        self.assertNotIn("private provider details",str(issue))
        item,=json.loads(self.http("GET",by_request,headers=bound)[2])["items"]
        self.assertEqual((item["reason_code"],item["retryable"]),("not_finalized",True))
        self.assertFalse(json.loads(self.http("GET",by_request,headers=self.bearer())[2])["items"][0]["retryable"])
        self.assertEqual(self.http("GET",by_request,headers=self.bearer()|{"X-Docsrc-Capture-Binding":"0"*64})[0],409)

    def test_capture_save_and_forward_registers_one_archived_delivery(self):
        from docsrc.core import delivery
        with open_installation(self.state) as (installed,db):
            lib=Library(installed,db)
            sub=delivery.create_subscription(lib,LOCAL_OWNER,"reference","archive-feed","from_now",filter="archived")["id"]
            token=delivery.issue_token(lib,LOCAL_OWNER,"reference",sub)["token"]
        self.start()
        self.login()
        note="Analyze this synthetic example."
        value=envelope("Library copy with one consumer delivery",handling="save_and_forward")
        value["context"]["user_context"]=note
        value["items"][0]["bookmark_on_save"]=True
        sent=self.capture_call(value)
        item,=sent["items"]
        self.assertEqual((item["handling_intent"],item["reference_state"],item["delivery_state"]),
                         ("save_and_forward","saved","pending"))
        self.assertTrue(item["native_commit_verified"])
        self.assertNotIn(note,json.dumps(sent))
        self.assertEqual(self.capture_call(value),sent)
        row,=self.owner_call("GET","/api/v2/library")["items"]
        self.assertEqual(item["source_version_id"].replace("-",""),row["version_id"])
        self.assertEqual(self.owner_call("GET","/api/v2/staging")["items"],[])
        base="/api/v2/delivery/"+sub
        headers={"Authorization":"Bearer "+token,"X-Docsrc-Installation":self.info["installation_id"]}
        code,_,raw=self.http("POST",base+"/pull",{},headers)
        self.assertEqual(code,200,raw)
        lease=json.loads(raw)
        event=lease["event"]
        self.assertEqual(event["version_id"],row["version_id"])
        self.assertNotIn(note,json.dumps(lease))
        index=next(n for n,a in enumerate(lease["artifacts"]) if a["role"]=="user_context")
        code,_,content=self.http("GET",f"{base}/events/{event['id']}/artifacts/{index}",
                                 headers=headers|{"X-Docsrc-Lease":lease["lease_id"]})
        self.assertEqual((code,content),(200,delivery.context_bytes(note)))
        ack={"ack_id":"c"*32,"lease_id":lease["lease_id"],"event_digest":event["event_digest"],
             "manifest_digest":event["manifest_digest"]}
        self.assertEqual(self.http("POST",base+"/events/"+event["id"]+"/ack",ack,headers)[0],200)
        self.assertEqual(self.capture_call(value)["items"][0]["delivery_state"],"acknowledged")
        self.assertIsNone(json.loads(self.http("POST",base+"/pull",{},headers)[2])["event"])

    def test_capture_save_and_forward_reuses_cached_bookmark_and_waits(self):
        self.start()
        def capture(handling):
            value=envelope(handling=handling)
            item,=value["items"]
            item.pop("text")
            item.update(capture_intent="bookmark",locator="https://example.org/cached")
            return self.capture_call(value)["items"][0]
        saved=capture("retain")
        combined=capture("save_and_forward")
        self.assertEqual(combined["source_version_id"],saved["source_version_id"])
        self.assertTrue(combined["already_saved"])
        self.assertEqual(combined["delivery_state"],"waiting")

    def test_capture_save_and_forward_recovers_the_delivery_with_the_library_save(self):
        from docsrc.core import delivery
        from docsrc.server.capture import capture_status

        value=envelope("Combined capture interrupted at publication",handling="save_and_forward")
        value["context"]["user_context"]="Context from the interrupted submission."
        raw=json.dumps(value).encode()
        with open_installation(self.state) as (i, db):
            lib=Library(i,db)
            with patch.object(delivery,"record_archive_forward",side_effect=OSError("fixture interruption")):
                with self.assertRaisesRegex(OSError,"fixture interruption"):
                    submit(lib,LOCAL_OWNER,raw)
            self.assertEqual(lib.list(LOCAL_OWNER),[])
            self.assertFalse(db.execute("SELECT 1 FROM delivery_events").fetchone())
        with open_installation(self.state) as (i,db):
            lib=Library(i,db)
            lib.recover()
            status=capture_status(lib,LOCAL_OWNER,value["capture_id"])
            self.assertEqual(status["items"][0]["delivery_state"],"waiting")
            event,=db.execute("SELECT id FROM delivery_events").fetchone()
            self.assertEqual(delivery.context_for(db,"reference",event)["text"],value["context"]["user_context"])
            self.assertEqual(submit(lib,LOCAL_OWNER,raw),status)
            self.assertFalse(db.execute("SELECT 1 FROM save_intents").fetchone())

    def test_library_dashboard_observes_updates_at_the_same_document_count(self):
        self.start()
        self.login()
        def counts():
            return self.owner_call("POST","/api/v2/navigation-counts",{"include_library_sequence":True})
        def search():
            return self.owner_call("POST","/api/v2/library/search",{"dashboard_previews":True})

        self.assertEqual(counts()["library_sequence"],search()["library_sequence"])
        self.capture_call(envelope())
        first_counts,first_page=counts(),search()
        self.assertEqual(first_counts["library"],1)
        self.assertEqual(first_counts["library_sequence"],first_page["library_sequence"])

        row=first_page["items"][0]
        self.owner_call("POST","/api/v2/library/"+row["source_id"]+"/metadata",
            {"version_id":row["version_id"],"request_id":"edit-live-document","title":"Revised document"})
        next_counts,next_page=counts(),search()
        self.assertEqual(next_counts["library"],1)
        self.assertGreater(next_counts["library_sequence"],first_counts["library_sequence"])
        self.assertEqual(next_counts["library_sequence"],next_page["library_sequence"])
        self.assertEqual(first_page["items"][0]["source_id"],next_page["items"][0]["source_id"])
        self.assertNotEqual(first_page["items"][0]["version_id"],next_page["items"][0]["version_id"])

    def test_library_website_filter_uses_existing_collection_evidence(self):
        from docsrc.core.collections import create_collection, local_collection_actor
        from docsrc.core.models import DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance

        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            other=create_collection(db,"other",library=self.notes)
            def save(key, namespace, url, coverage, producer, collection="reference"):
                packet=DocumentPacket(DocumentIdentity(namespace,key),
                    DocumentMetadata(key,source_url=url,authors=("Fixture Writer",),tags=("economics/credit",)),
                    b"A rates fixture.\n",(),coverage,Provenance(producer,datetime.now(timezone.utc)))
                return lib.save(local_collection_actor(db,collection),IntakeRequest(key,collection,AdmissionPolicy.AUTO_SAVE,packet))

            save("native-video","youtube_video","https://www.youtube.com/watch?v=abcdefghijk","transcript","native-youtube-captions")
            save("browser-bookmark","bookmark","https://youtu.be/bbbbbbbbbbb","bookmark","bookmark")
            save("feed-entry","feed_item","https://fixture.substack.com/p/entry","feed_item_only","rss_atom")
            save("custom-article","feed_item","https://letters.example.net/p/article","partial","substack-subscriber")
            alias=save("archived-entry","feed_item","https://archive.example.net/p/old","feed_item_only","rss_atom")
            lib.add_alias(LOCAL_OWNER,alias.document_id,DocumentIdentity("substack_post_url","https://archive.example.net/p/old"),
                          "Verified Substack canonical post URL")
            save("generic-article","web","https://www.youtube.com.example.org/article","full_text","browser-supplied")
            save("other-collection","web","https://separate.example.org/article","full_text","browser-supplied",other)

        self.start()
        self.login()
        suggestions=self.owner_call("GET","/api/v2/collections/reference/library/suggestions")
        from docsrc.core.search_query import parse
        self.assertEqual(suggestions["platforms"]["youtube"],"youtube.com")
        for platform, host in suggestions["platforms"].items():
            self.assertEqual(parse("platform:"+platform)["site"],[host])
        self.assertEqual(parse("platform:twitter"),parse("platform:x"))
        sites={website["value"]:website for website in suggestions["websites"]}
        self.assertEqual(set(sites),{"youtube.com","substack.com","youtube.com.example.org"})
        self.assertIn("youtu.be",sites["youtube.com"]["aliases"])
        self.assertEqual(sites["substack.com"]["aliases"],["archive.example.net","fixture.substack.com","letters.example.net"])
        other_suggestions=self.owner_call("GET","/api/v2/collections/other/library/suggestions")
        self.assertEqual([site["value"] for site in other_suggestions["websites"]],["separate.example.org"])

        endpoint="/api/v2/collections/reference/library/search"
        ordered={"website":"youtube.com","limit":1,"sort":"title","indexed":False}
        first=self.owner_call("POST",endpoint,ordered)
        self.assertEqual((first["total"],first["items"][0]["metadata"]["title"]),(2,"browser-bookmark"))
        second=self.owner_call("POST",endpoint,{**ordered,"offset":1})
        self.assertEqual(second["items"][0]["metadata"]["title"],"native-video")
        self.assertEqual(self.owner_call("POST",endpoint,{**ordered,"indexed":True})["total"],0)
        page=self.owner_call("POST",endpoint,{"website":"youtube.com","limit":1})
        self.assertEqual((page["total"],page["next_offset"],page["semantic_coverage"]["sources"]),(2,1,2))
        later=self.owner_call("POST",endpoint,{"website":"youtube.com","limit":1,"offset":1})
        self.assertEqual({r["metadata"]["title"] for r in page["items"]+later["items"]},{"native-video","browser-bookmark"})
        narrowed=self.owner_call("POST",endpoint,{"website":"youtube.com","kind":["transcript"],
            "author":["Fixture Writer"],"tags":["economics"],"query":"rates"})
        self.assertEqual([r["metadata"]["title"] for r in narrowed["items"]],["native-video"])
        substack=self.owner_call("POST",endpoint,{"website":"substack.com"})
        self.assertEqual({r["metadata"]["title"] for r in substack["items"]},{"feed-entry","custom-article","archived-entry"})

    def test_library_search_rejection_has_private_diagnostic(self):
        self.start()
        self.login()
        headers={"Cookie":self.cookie,"Origin":self.origin,"X-CSRF-Token":self.csrf}
        query=" ".join(f"tag:private{i}" for i in range(33))
        code,_,raw=self.http("POST","/api/v2/library/search",{"query":query},headers)
        self.assertEqual(code,422)
        detail=json.loads(raw)["detail"]
        self.assertRegex(detail,r"Library search rejected \(error [a-f0-9]{12}\)")
        self.assertNotIn("private0",detail)

    def test_library_search_pasted_tweet_and_status_identity(self):
        from docsrc.acquisition.tweet import tweet
        from docsrc.core.models import Artifact
        from test_twitter_timeline import node

        body = " ".join(f"word{i}" for i in range(40))
        post = node(1234567890123456789, text=body+" 🔥")
        with open_installation(self.state) as (installation, db):
            lib = Library(installation, db)
            for entry in (post, node(1234567890123456790, text=body.replace("word39","other"))):
                record = Artifact("tweet_record","timeline-content.json","application/json",json.dumps(entry).encode())
                packet = tweet(entry["url"],record=record,include_thread=False,media_mode="none")
                lib.save(LOCAL_OWNER,IntakeRequest(entry["id"],"reference",AdmissionPolicy.AUTO_SAVE,packet))
        self.start()
        self.login()

        def search(query):
            result = self.owner_call("POST","/api/v2/library/search",{"query":query,"dashboard_previews":True})
            return [item["external_id"] for item in result["items"]]

        for query in (body, '"'+body+'"', post["text"], "🔥", post["id"],
                      post["url"]+"?s=20", "type:tweet https://twitter.com/i/web/status/"+post["id"]):
            with self.subTest(query=query):
                self.assertEqual(search(query),[post["id"]])
        self.assertEqual(search("from:other "+post["url"]),[])
        self.assertEqual(search(body+" missing"),[])
        self.assertEqual(search("word39 💧"),[])

    def test_library_inline_preview_retains_deep_reply_chain(self):
        from datetime import timedelta
        from docsrc.acquisition.tweet_timeline import fetch_page
        from docsrc.core.commands import ReviewCommand
        from docsrc.core.staging import Staging
        now=datetime.now(timezone.utc)
        thread=[]
        for index in range(1,13):
            handle="Fixture" if index in {5,12} else "Other"
            thread.append({"id":str(index),"url":f"https://x.com/{handle}/status/{index}",
                "text":f"Reply chain post {index}.","created_at":(now-timedelta(minutes=20-index)).isoformat(),
                "author":{"id":"1" if handle=="Fixture" else "2","name":handle,"screen_name":handle}})
        focal=thread[-1]
        timeline=json.dumps({"code":200,"results":[focal]}).encode()
        request=fetch_page("https://x.com/Fixture",begin=now-timedelta(days=1),end=now,
            include_thread=True,media="none",get=lambda *_:timeline).items[0].request
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db);staging=Staging(lib)
            staged=staging.stage(LOCAL_OWNER,IntakeRequest("thread-preview","reference",AdmissionPolicy.STAGE,request))
            with patch("docsrc.acquisition.tweet.live_http",return_value=json.dumps(
                    {"code":200,"status":focal,"thread":thread}).encode()) as transport:
                ready=staging.review(LOCAL_OWNER,ReviewCommand("prepare-thread",staged.candidate_id,staged.revision,"acquire"))
                transport.assert_called_once()
        self.start()
        self.login()
        staged_path="/api/v2/staging/"+ready.candidate_id
        prepared=self.owner_call("GET",staged_path+"/preview?"+urlencode({"revision":ready.revision,"output":1}))
        self.assertIn("Reply chain post 1.",json.dumps(prepared["nodes"]))
        self.assertIn("Reply chain post 12.",json.dumps(prepared["nodes"]))
        saved=self.owner_call("POST",staged_path+"/actions",
            {"request_id":str(uuid4()),"revision":ready.revision,"action":"save_tweet"})
        self.assertEqual(saved["status"],"promoted")
        item=self.owner_call("POST","/api/v2/library/search",{"dashboard_previews":True})["items"][0]
        self.assertEqual(item["version_count"],1)
        self.assertEqual(saved["outputs"],[{k:item[k] for k in ("source_id","version_id")}])
        nodes=item["preview"]["nodes"]
        self.assertFalse(item["preview"]["truncated"])
        for index in range(1,13):
            self.assertIn(f"Reply chain post {index}.",json.dumps(nodes))
        self.assertTrue(any(node[0]=="blockquote" for node in nodes if isinstance(node,list)))
        exact=self.owner_call("GET","/api/v2/library/"+item["source_id"]+"/versions/"+item["version_id"]+"/preview")
        self.assertEqual(exact["nodes"],nodes)
        self.assertNotIn("docsrc_source_id",json.dumps(nodes))

    def test_tweet_media_upgrade_and_duplicate_stage_leave_one_library_document(self):
        launcher = f"""
import base64,json,sys
from pathlib import Path
from docsrc.acquisition import tweet
from docsrc.server.runtime import serve

def live_http(url,*args,**kwargs):
    if kwargs.get("media"):
        return base64.b64decode({base64.b64encode(PNG).decode()!r})
    node={{"id":"42","url":"https://x.com/fixture/status/42","text":"Synthetic media update",
          "author":{{"screen_name":"fixture"}},"lang":"en",
          "media":{{"photos":[{{"url":"https://pbs.twimg.com/media/fixture.png"}}]}}}}
    return json.dumps({{"code":200,"status":node,"thread":[node]}}).encode()

tweet.live_http=live_http
serve(Path(sys.argv[1]),0,authentication="required")
"""
        self.start(launcher=launcher)
        self.login()

        def tweet_capture(media,handling="retain"):
            value=envelope(sensitivity="public")
            value["items"]=[{"item_id":"1","locator":"https://twitter.com/fixture/status/42?s=20",
                             "profile_hint":"tweet","capture_intent":"link_only","acquisition_policy":"server_if_allowed",
                             "handling_intent":handling,"metadata":{"status_id":"42","tweet_media":media}}]
            return value

        self.capture_call(tweet_capture("none"))
        first=self.owner_call("GET","/api/v2/library")["items"][0]
        base="/api/v2/library/"+first["source_id"]
        old=self.owner_call("GET",base+"/versions/"+first["version_id"]+"/artifacts")["items"]
        self.assertFalse(any(item["role"]=="media" for item in old))
        occupied=(self.notes/first["markdown_path"]).with_name(".version-"+first["version_id"]+".md")
        occupied.write_bytes(b"An unrelated vault file occupying the history path.")
        code,headers,raw=self.http("POST","/api/v2/captures",tweet_capture("all"),self.bearer())
        self.assertEqual(code,409,raw)
        self.assertEqual(headers["X-Docsrc-Error"],"capture_rejected")
        self.assertIn("version history location is occupied",json.loads(raw)["detail"])
        self.assertNotIn(first["markdown_path"],json.loads(raw)["detail"])
        current_before_retry=self.owner_call("GET","/api/v2/library")["items"][0]
        self.assertEqual(current_before_retry["version_id"],first["version_id"])
        self.assertEqual(occupied.read_bytes(),b"An unrelated vault file occupying the history path.")
        occupied.unlink()
        self.capture_call(tweet_capture("all"))
        rows=self.owner_call("GET","/api/v2/library")["items"]
        self.assertEqual([row["source_id"] for row in rows],[first["source_id"]])
        current=rows[0]
        self.assertNotEqual(current["version_id"],first["version_id"])
        version=base+"/versions/"+current["version_id"]
        assets=self.owner_call("GET",version+"/artifacts")["items"]
        media,=(item for item in assets if item["role"]=="media")
        expected=[{"role":"media","name":media["name"]}]
        dashboard=self.owner_call("POST","/api/v2/library/search",{"dashboard_previews":True})
        self.assertEqual(dashboard["items"][0]["preview"]["images"],expected)
        self.assertEqual(self.owner_call("GET",version+"/preview")["images"],expected)
        query=urlencode(expected[0])
        code,headers,data=self.http("GET",version+"/image?"+query,headers={"Cookie":self.cookie})
        self.assertEqual((code,headers["Content-Type"],data),(200,"image/png",PNG))
        self.assertEqual(headers["X-Content-Type-Options"],"nosniff")
        old_version=base+"/versions/"+first["version_id"]
        self.assertEqual(self.owner_call("GET",old_version+"/preview")["images"],[])
        self.assertEqual(self.http("GET",old_version+"/image?"+query,headers={"Cookie":self.cookie})[0],422)

        self.assertEqual(self.capture_call(tweet_capture("none","forward"))["items"][0]["disposition"],"forwarded")
        self.assertEqual(self.owner_call("GET","/api/v2/library")["items"][0]["version_id"],current["version_id"])
        plan=self.owner_call("GET",base+"/delete-plan")
        code,headers,raw=self.http("POST","/api/v2/captures",tweet_capture("none","stage"),self.bearer())
        self.assertEqual(code,409,raw)
        self.assertEqual(headers["X-Docsrc-Error"],"already_saved_for_staging")
        self.assertEqual(self.owner_call("GET","/api/v2/staging")["items"],[])
        self.assertEqual(self.owner_call("GET",base+"/delete-plan")["digest"],plan["digest"])
        self.assertEqual(self.owner_call("POST",base+"/delete",{"digest":plan["digest"]})["status"],"completed")
        self.capture_call(tweet_capture("all"))
        fresh,=self.owner_call("GET","/api/v2/library")["items"]
        self.assertNotEqual(fresh["source_id"],first["source_id"])
        fresh_version="/api/v2/library/"+fresh["source_id"]+"/versions/"+fresh["version_id"]
        self.assertEqual(self.owner_call("GET",fresh_version+"/preview")["images"],expected)
        self.assertEqual(self.owner_call("GET",fresh_version+"/image?"+query),PNG)

    def test_tweet_media_upgrade_repairs_missing_index_for_exact_saved_status(self):
        from docsrc.core.models import DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance

        url="https://x.com/fixture/status/42"
        with open_installation(self.state) as (installation,db):
            library=Library(installation,db)
            earlier=DocumentPacket(DocumentIdentity("tweet_status","42"),
                DocumentMetadata("Earlier capture",source_url=url,tags=("retained",)),
                b"An earlier saved copy.\n",(),"partial",Provenance("imported",datetime.now(timezone.utc)))
            first=library.save(LOCAL_OWNER,IntakeRequest("earlier","reference",AdmissionPolicy.AUTO_SAVE,earlier))
            original=library.read_markdown(LOCAL_OWNER,first.document_id,version_id=first.version_id)
            self.assertIsNone(db.execute("SELECT 1 FROM tweet_match_index WHERE document_id=?",
                                         (first.document_id,)).fetchone())
            value=envelope(sensitivity="public")
            value["items"]=[{"item_id":"1","locator":url,"profile_hint":"tweet","capture_intent":"link_only",
                "acquisition_policy":"server_if_allowed","handling_intent":"retain","metadata":{"tweet_media":"all"}}]
            node={"id":"42","url":url,"text":"Verified source","lang":"en","author":{"screen_name":"fixture"},
                  "media":{"photos":[{"url":"https://pbs.twimg.com/media/fixture.png"}]}}
            with patch("docsrc.acquisition.tweet.live_http",side_effect=lambda _,**kwargs:
                       PNG if kwargs.get("media") else json.dumps({"code":200,"status":node,"thread":[node]}).encode()):
                result=submit(library,LOCAL_OWNER,json.dumps(value).encode())
            current,=library.list(LOCAL_OWNER)
            self.assertEqual((current["document_id"],result["items"][0]["reference_state"]),
                             (first.document_id,"saved"))
            self.assertNotEqual(current["version_id"],first.version_id)
            self.assertEqual(library.read_markdown(LOCAL_OWNER,first.document_id,version_id=first.version_id),original)
            self.assertIn("retained",current["metadata"]["tags"])
            self.assertTrue(any(asset["role"]=="media" for asset in library._artifacts(current["version_id"])))
            self.assertEqual(db.execute("SELECT status_id FROM tweet_match_index WHERE document_id=?",
                                        (first.document_id,)).fetchone()[0],"42")

    def test_library_image_previews_are_version_scoped_and_raster_only(self):
        from docsrc.core.models import Artifact, DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance

        with open_installation(self.state) as (installation,db):
            library=Library(installation,db)
            identity=DocumentIdentity("fixture","inline-preview")
            metadata=DocumentMetadata("Inline preview fixture")
            provenance=Provenance("fixture",datetime.now(timezone.utc))
            polygon=b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>'
            images=(Artifact("original","photo.png","image/png",PNG),
                    Artifact("media","drawing.svg","image/svg+xml",polygon),
                    Artifact("media","mislabelled.png","image/png",polygon))
            earlier=library.save(LOCAL_OWNER,IntakeRequest("earlier","reference",AdmissionPolicy.AUTO_SAVE,
                DocumentPacket(identity,metadata,b"Earlier version\n",images,"full_text",provenance)))
            latest=library.save(LOCAL_OWNER,IntakeRequest("latest","reference",AdmissionPolicy.AUTO_SAVE,
                DocumentPacket(identity,metadata,b"Latest version\n",(),"full_text",provenance)))
        self.start()
        self.login()
        base="/api/v2/library/"+earlier.document_id+"/versions/"
        version=base+earlier.version_id
        preview=self.owner_call("GET",version+"/preview")
        self.assertEqual({entry["name"] for entry in preview["images"]},{"photo.png","mislabelled.png"})
        headers={"Cookie":self.cookie}
        image_route=version+"/image?"
        code,response_headers,data=self.http("GET",image_route+urlencode({"role":"original","name":"photo.png"}),headers=headers)
        self.assertEqual((code,response_headers["Content-Type"],data),(200,"image/png",PNG))
        for name in ("drawing.svg","mislabelled.png"):
            query=urlencode({"role":"media","name":name})
            self.assertEqual(self.http("GET",image_route+query,headers=headers)[0],422)
        self.assertEqual(self.owner_call("GET",base+latest.version_id+"/preview")["images"],[])
        self.assertEqual(self.http("GET",image_route+urlencode({"role":"original","name":"photo.png"}),headers=self.bearer())[0],403)

    def test_capture_progress_is_live_scoped_and_cleared_after_receipt(self):
        from concurrent.futures import ThreadPoolExecutor

        launcher="""
from datetime import datetime, timezone
from pathlib import Path
import sys, time
from docsrc.cli import main
from docsrc.core import intake
from docsrc.core.models import DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance
from docsrc.acquisition.progress import report
state=Path(sys.argv[1])
def produce(request, **kwargs):
    for phase in ('captions','transcribing'):
        if phase=='transcribing':
            report('media')
            report('preparing_audio')
        report(phase)
        (state/phase).touch()
        deadline=time.monotonic()+8
        while not (state/(phase+'-done')).exists() and time.monotonic()<deadline:
            time.sleep(0.02)
    return DocumentPacket(DocumentIdentity('tweet_status','42'),DocumentMetadata('Fixture',source_url=request.locator),
                          b'Fixture transcript',(),'full_text',Provenance('fixture',datetime.now(timezone.utc)))
intake.produce=produce
main(['--installation',str(state),'serve','--port','0','--auth','required'])
"""
        self.start(launcher=launcher)
        value=envelope(sensitivity="public")
        value["items"]=[{"item_id":"1","locator":"https://x.com/fixture/status/42","profile_hint":"tweet",
                         "capture_intent":"link_only","acquisition_policy":"server_if_allowed","handling_intent":"retain"}]
        body=json.dumps(value).encode()
        base="/api/v2/collections/reference/captures"
        route=base+"/by-request/"+value["capture_id"]+"?progress=1"
        binding_key="X-Docsrc-Capture-Binding"
        binding=sha256(body).hexdigest()
        def progress(credential=None, digest=binding):
            code,headers,raw=self.http("GET",route,headers=self.bearer(credential)|{binding_key:digest})
            self.assertEqual(code,200,raw)
            self.assertEqual(headers[binding_key],digest)
            return json.loads(raw)

        self.assertEqual(progress(),{"phase":None,"phases":[]})
        self.assertEqual(self.http("GET",route,headers=self.bearer())[0],400)
        with ThreadPoolExecutor(max_workers=1) as executor:
            response=executor.submit(self.http,"POST",base,body,self.bearer())
            try:
                for expected in ("captions","transcribing"):
                    deadline=time.monotonic()+4
                    while not (self.state/expected).exists() and time.monotonic()<deadline:
                        time.sleep(0.02)
                    snapshot=progress()
                    self.assertEqual(snapshot["phase"],expected)
                    if expected=="transcribing":
                        self.assertEqual(snapshot["phases"][-4:],["captions","media","preparing_audio","transcribing"])
                        # A transcription worker must leave the writer available.
                        self.login()
                        changed=self.owner_call("POST","/api/v2/collections/reference/name",
                                                {"display_name":"While transcribing","revision":0})
                        self.assertEqual(changed["display_name"],"While transcribing")
                    self.assertFalse(response.done())
                    self.assertEqual(progress(self.other),{"phase":None,"phases":[]})
                    self.assertEqual(progress(digest="0"*64),{"phase":None,"phases":[]})
                    (self.state/(expected+"-done")).touch()
                code,_,raw=response.result(timeout=4)
                self.assertEqual(code,202,raw)
                self.assertEqual(json.loads(raw)["items"][0]["processing_state"],"registered")
                self.assertEqual(progress(),{"phase":None,"phases":[]})
            finally:
                for expected in ("captions","transcribing"):
                    (self.state/(expected+"-done")).touch()

    def test_concurrent_exact_capture_replays_committed_receipt_when_provider_content_changes(self):
        from docsrc.core.models import DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance
        from docsrc.server.capture import submit_steps

        url="https://x.com/fixture/status/42"
        value=envelope(sensitivity="public")
        value["items"]=[{"item_id":"1","locator":url,"profile_hint":"tweet","capture_intent":"link_only",
            "acquisition_policy":"server_if_allowed","handling_intent":"retain","metadata":{"tweet_media":"all"}}]
        raw=json.dumps(value).encode()
        with open_installation(self.state) as (installation,db):
            library=Library(installation,db)
            first=submit_steps(library,LOCAL_OWNER,raw)
            retry=submit_steps(library,LOCAL_OWNER,raw)
            next(first)
            next(retry)
            provenance=Provenance("fixture",datetime.now(timezone.utc))
            for run,text in ((first,b"First provider response.\n"),(retry,b"Changed on overlapping retry.\n")):
                packet=DocumentPacket(DocumentIdentity("tweet_status","42"),
                    DocumentMetadata("Fixture",source_url=url),text,(),"partial",provenance)
                with self.assertRaises(StopIteration) as capture:
                    run.send(packet)
                if run is first:
                    result=capture.exception.value
                else:
                    self.assertEqual(capture.exception.value,result)
            self.assertEqual(result["items"][0]["processing_state"],"registered")
            self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT note FROM capture_requests").fetchone()[0],
                             value["context"]["user_note"])

    def test_capture_retrieval_started_before_delete_cannot_commit_or_retry_after_it(self):
        from docsrc.core.deletion import delete, plan_delete
        from docsrc.core.models import DocumentIdentity, DocumentMetadata, DocumentPacket, Provenance
        from docsrc.server.capture import CaptureConflict, submit_steps

        url="https://x.com/fixture/status/42"
        value=envelope(sensitivity="public")
        value["items"]=[{"item_id":"1","locator":url,"profile_hint":"tweet","capture_intent":"link_only",
            "acquisition_policy":"server_if_allowed","handling_intent":"retain"}]
        raw=json.dumps(value).encode()
        packet=DocumentPacket(DocumentIdentity("tweet_status","42"),DocumentMetadata("Fixture",source_url=url),
                              b"Fixture response.\n",(),"partial",Provenance("fixture",datetime.now(timezone.utc)))
        with open_installation(self.state) as (installation,db):
            library=Library(installation,db)
            old=library.save(LOCAL_OWNER,IntakeRequest("previous","reference",AdmissionPolicy.AUTO_SAVE,packet))
            pending=submit_steps(library,LOCAL_OWNER,raw)
            next(pending)
            plan=plan_delete(library,LOCAL_OWNER,old.document_id)
            self.assertTrue(plan["can_delete"],plan["blockers"])
            delete(library,LOCAL_OWNER,old.document_id,plan["digest"])
            with self.assertRaises(CaptureConflict) as inflight:
                pending.send(packet)
            self.assertEqual(inflight.exception.code,"capture_rejected")
            with self.assertRaises(CaptureConflict) as replay:
                next(submit_steps(library,LOCAL_OWNER,raw))
            self.assertEqual(replay.exception.code,"capture_rejected")
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],0)

    def test_url_stage_and_explicit_bookmark_use_shared_core(self):
        # A blocked synthetic native acquisition proves that staging is
        # readable while the writer is working, then becomes ready, not saved.
        launcher = """
import sys,time,json
from pathlib import Path
from docsrc.acquisition import tweet
from docsrc.server.runtime import serve
state=Path(sys.argv[1])
def live_http(*args,**kwargs):
    (state/"capture-started").touch()
    deadline=time.monotonic()+12
    while not (state/"capture-release").exists() and time.monotonic()<deadline:
        time.sleep(.02)
    node={"id":"42","url":"https://x.com/fixture/status/42","text":"Native staged fixture","author":{"screen_name":"fixture"},"lang":"en"}
    return json.dumps({"code":200,"status":node,"thread":[node]}).encode()
tweet.live_http=live_http
serve(state,0,authentication="required")
"""
        self.start(launcher=launcher)
        self.login()
        release=self.state/"capture-release"
        self.addCleanup(release.touch)
        url="https://example.org/reference"
        bookmark=envelope(sensitivity="public")
        bookmark["items"]=[{"item_id":"1","kind":"web_capture","locator":url,
                            "capture_intent":"link_only","acquisition_policy":"none",
                            "handling_intent":"retain"}]
        saved=self.capture_call(bookmark)
        self.assertEqual(saved["items"][0]["coverage"],"bookmark")
        self.assertEqual(saved["items"][0]["retrieval_state"],"not_requested")
        stage=envelope(sensitivity="public")
        stage["items"]=[{"item_id":"1","kind":"web_capture","locator":"https://x.com/fixture/status/42",
                         "capture_intent":"link_only","acquisition_policy":"server_if_allowed",
                         "handling_intent":"stage","profile_hint":"tweet","metadata":{"status_id":"42","tweet_media":"none"}}]
        result=self.capture_call(stage)
        self.assertEqual(result["items"][0]["reference_state"],"staged")
        self.assertEqual(result["items"][0]["retrieval_state"],"requested")
        deadline=time.monotonic()+6
        try:
            while not (self.state/"capture-started").exists() and time.monotonic()<deadline:
                time.sleep(.02)
            self.assertTrue((self.state/"capture-started").exists())
            item=self.owner_call("GET","/api/v2/staging")["items"][0]
            self.assertTrue(item["auto_acquire"])
            self.assertEqual(item["retrieval"],"acquiring")
            self.assertEqual(len(self.owner_call("GET","/api/v2/library")["items"]),1)
            began=time.monotonic()
            self.login()
            detail=self.owner_call("GET","/api/v2/staging/"+item["candidate_id"])
            self.assertEqual(detail["retrieval"],"acquiring")
            # Neither the worker's live reservation nor a provider wait may
            # block a local mutation or turn acquisition into crash recovery.
            self.assertEqual(self.owner_call("POST","/api/v2/collections/reference/name",
                             {"display_name":"Reference collection","revision":0})["id"],"reference")
            self.owner_call("POST","/api/v2/collections/reference/operations/recover",{})
            current=self.owner_call("GET","/api/v2/collections/reference/staging/"+item["candidate_id"])
            self.assertEqual(current["retrieval"],"acquiring")
            row=self.owner_call("GET","/api/v2/library")["items"][0]
            selection={"items":[{"source_id":row["source_id"],"version_id":row["version_id"]}]}
            plan=self.owner_call("POST","/api/v2/library/batch-delete-plan",selection)
            self.assertTrue(plan["can_delete"],plan)
            deletion=self.owner_call("POST","/api/v2/library/batch-delete",{**selection,"digest":plan["digest"]})
            self.assertEqual(deletion["status"],"completed")
            self.assertLess(time.monotonic()-began,4)
            self.assertFalse(release.exists())
            self.assertEqual(self.http("GET","/api/v2/staging",headers=self.bearer())[0],403)
        finally:
            release.touch()
        deadline=time.monotonic()+10
        while time.monotonic()<deadline:
            item=self.owner_call("GET","/api/v2/staging")["items"][0]
            if item["retrieval"]!="acquiring":
                break
            time.sleep(.05)
        self.assertEqual(item["retrieval"],"ready")
        base="/api/v2/staging/"+item["candidate_id"]
        detail=self.owner_call("GET",base)
        self.assertIn("Native staged fixture",detail["outputs"][0]["preview"])
        self.assertIn("Native staged fixture",json.dumps(detail["outputs"][0]["preview_nodes"]))
        preview=base+"/preview?"+urlencode({"revision":item["revision"],"output":1})
        self.assertIn("Native staged fixture",json.dumps(self.owner_call("GET",preview)["nodes"]))
        self.assertEqual(self.owner_call("GET","/api/v2/library")["items"],[])
        replay=self.capture_call(stage)
        self.assertEqual(replay["items"][0]["retrieval_state"],"complete")

    def test_pending_capture_failure_does_not_auto_retry_or_fetch_manual_stage(self):
        from docsrc.server.capture import acquire_pending_capture
        from docsrc.core.staging import Staging
        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            actor=Credentials(db).authenticate(self.capture["token"]).actor
            manual=acquire(lib,LOCAL_OWNER,IntakeRequest("manual-stage","reference",AdmissionPolicy.STAGE,
                                                        AcquisitionRequest("https://example.org/manual")))
            with patch("docsrc.core.staging.produce",side_effect=CoreError("fixture failure")) as produce:
                self.assertFalse(acquire_pending_capture(lib))
                value=envelope(sensitivity="public")
                value["items"]=[{"item_id":"1","kind":"web_capture","locator":"https://example.org/automatic",
                                  "capture_intent":"url_only","acquisition_policy":"server_if_allowed",
                                  "handling_intent":"stage"}]
                raw=json.dumps(value).encode()
                self.assertEqual(submit(lib,actor,raw)["items"][0]["retrieval_state"],"requested")
                self.assertTrue(acquire_pending_capture(lib))
                self.assertFalse(acquire_pending_capture(lib))
                produce.assert_called_once()
                self.assertEqual(submit(lib,actor,raw)["items"][0]["retrieval_state"],"failed")
            self.assertEqual(Staging(lib).show(LOCAL_OWNER,manual.candidate_id)["retrieval"],"unacquired")
            self.assertEqual(lib.list(LOCAL_OWNER),[])

    def test_quoted_article_expands_inside_saved_thread_despite_failed_video(self):
        from test_twitter_timeline import ARTICLE,ARTICLE_URL,PHOTO,IMAGE,VIDEO,node
        quote=node(41,author="writer",text=ARTICLE_URL)
        focal=node(42,quote=quote)
        followup=node(43,quote=node(40,media={"videos":[{"url":VIDEO}]}))
        thread=json.dumps({"code":200,"status":focal,"thread":[focal,followup]}).encode()
        status=json.dumps({"code":200,"tweet":{**quote,"article":ARTICLE}},indent=2).encode()
        calls=[]
        def transport(url,**kwargs):
            calls.append(url)
            if url==VIDEO:
                raise OSError("video failed")
            return {"https://api.fxtwitter.com/2/thread/42":thread,
                    "https://api.fxtwitter.com/i/status/41":status,
                    PHOTO+"?name=medium":IMAGE}[url]
        with open_installation(self.state) as (i,db),patch("docsrc.acquisition.tweet.live_http",transport):
            lib=Library(i,db)
            actor=Credentials(db).authenticate(self.capture["token"]).actor
            request=envelope(sensitivity="public",items=[{
                "item_id":"1","locator":focal["url"],"profile_hint":"tweet","capture_intent":"auto",
                "acquisition_policy":"server_if_allowed","tweet_snapshot_fallback":True,
                "handling_intent":"retain","metadata":{"status_id":"42","title":"Visible fixture post"},
                "snapshot":{"scope":"visible_post","format":"text","extractor":"bounded_semantic_dom",
                            "extractor_version":"1","content":"Browser focal text"}}])
            result=submit(lib,actor,json.dumps(request).encode())["items"][0]
            self.assertEqual(result["accepted_scope"],"retrieved")
            saved,=lib.list(LOCAL_OWNER)
            body=lib.read_markdown(LOCAL_OWNER,saved["document_id"]).decode()
            self.assertIn("> [!quote] Quoting @writer\n> **Quarterly outlook**",body)
            self.assertIn("> ## Demand outlook",body)
            self.assertIn("> ![[../assets/",body)
            self.assertIn("> 📊 [Data](<https://fixture.example/data>)",body)
            self.assertLess(body.index(ARTICLE_URL),body.index("Synthetic post 43"))
            self.assertIn("Media archive incomplete",body)
            self.assertIn("[View source]("+focal["url"]+")",body)
            self.assertEqual(saved["external_id"],"42")
            self.assertEqual(lib.read_artifact(LOCAL_OWNER,saved["document_id"],saved["version_id"],
                "provider_response","response-001.json"),status)
            self.assertEqual(len(calls),4)

    def test_x_post_capture_falls_back_without_replacing_or_caching_as_native(self):
        from docsrc.acquisition.tweet_fetch import LiveTweetFetcher
        from docsrc.server.capture import acquire_pending_capture, capture_status

        def value(status_id, handling="retain"):
            return envelope(sensitivity="public",items=[{
                "item_id":"1","locator":f"https://x.com/example/status/{status_id}","profile_hint":"tweet",
                "capture_intent":"auto","acquisition_policy":"server_if_allowed","tweet_snapshot_fallback":True,
                "handling_intent":handling,"metadata":{"status_id":status_id,"title":"Visible fixture post"},
                "snapshot":{"scope":"visible_post","format":"text","extractor":"bounded_semantic_dom",
                            "extractor_version":"1","content":"Browser focal text"},
            }])

        with open_installation(self.state) as (installation,db):
            lib=Library(installation,db)
            actor=Credentials(db).authenticate(self.capture["token"]).actor

            def capture(body):
                return submit(lib,actor,json.dumps(body).encode())["items"][0]

            first=value("42")
            with patch.object(LiveTweetFetcher,"fx_data",side_effect=ValueError("fixture unavailable")) as fx, \
                 patch.object(LiveTweetFetcher,"oembed_data",side_effect=ValueError("fixture unavailable")) as oembed:
                visible=capture(first)
                self.assertEqual((visible["reference_state"],visible["accepted_scope"],visible["coverage"],
                                  visible["retrieval_state"]),("partially_saved","visible_post_fallback","partial","failed"))
                self.assertEqual(capture(first),visible)
                fx.assert_called_once()
                oembed.assert_called_once()
                row=lib.list(actor)[0]
                self.assertEqual(row["namespace"],"browser_snapshot")
                self.assertEqual(row["metadata"]["source_url"],first["items"][0]["locator"])
                self.assertIn("Browser focal text",lib._path(row["markdown_path"]).read_text())
                stage=value("43","stage")
                self.assertEqual(capture(stage)["retrieval_state"],"requested")
                self.assertTrue(acquire_pending_capture(lib))
                staged=capture_status(lib,actor,stage["capture_id"],"reference")["items"][0]
                self.assertEqual((staged["reference_state"],staged["accepted_scope"]),("staged","visible_post_fallback"))
                forward=capture(value("44","forward"))
                self.assertEqual((forward["delivery_state"],forward["accepted_scope"]),("waiting","visible_post_fallback"))
                self.assertEqual(len(lib.list(actor)),1)

            # Exercise the real renderer so the thread text and its evidence come
            # from the same nodes, including the reply's link to the focal post.
            focal={"id":"42","author":{"screen_name":"example"},"lang":"en","text":"Native focal text"}
            reply={**focal,"id":"142","text":"Native author reply","replying_to_status":"42","replying_to":"example"}
            response=json.dumps({"code":200,"status":focal,"thread":[focal,reply]}).encode()
            with patch("docsrc.acquisition.tweet.live_http",return_value=response) as fx:
                def url_only():
                    body=value("42")
                    item=body["items"][0]
                    item["capture_intent"]="link_only"
                    del item["tweet_snapshot_fallback"],item["snapshot"]
                    return body

                thread=capture(url_only())
                self.assertEqual((thread["reference_state"],thread["accepted_scope"]),("saved","retrieved"))
                self.assertNotEqual(thread["source_version_id"],visible["source_version_id"])
                self.assertEqual(capture(url_only())["source_version_id"],thread["source_version_id"])
                fx.assert_called_once()
                self.assertEqual(fx.call_args.args[0],"https://api.fxtwitter.com/2/thread/42")
                row=next(r for r in lib.list(actor) if r["namespace"]=="tweet_status")
                markdown=lib._path(row["markdown_path"]).read_text()
                self.assertIn("Native author reply",markdown)
                self.assertNotIn("Browser focal text",markdown)
                evidence=json.loads(lib.read_artifact(actor,row["document_id"],row["version_id"],
                                                      "provenance","observation.json"))
                self.assertEqual(evidence["thread"]["focal_id"],"42")
                self.assertEqual([(post["id"],post["reply_to"]) for post in evidence["thread"]["posts"]],
                                 [("42",None),("142","42")])

            oembed={"url":"https://x.com/example/status/45","author_screen_name":"example",
                    "tweet_text":"Native oEmbed result","thread_texts":["Native oEmbed result"]}
            with patch.object(LiveTweetFetcher,"fx_data",side_effect=ValueError("fixture unavailable")), \
                 patch.object(LiveTweetFetcher,"oembed_data",return_value=oembed):
                self.assertEqual(capture(value("45"))["accepted_scope"],"retrieved")

            with patch("docsrc.acquisition.dispatch.tweet",side_effect=CoreError("fixture processing failure")):
                with self.assertRaisesRegex(CoreError,"fixture processing failure"):
                    capture(value("46"))
            invalid=value("47")
            invalid["items"][0]["snapshot"]["scope"]="article_extract"
            with self.assertRaisesRegex(ValueError,"matched visible post"):
                capture(invalid)

    def test_restart_stale_descriptor_and_session_expiry(self):
        self.start()
        saved=self.capture_call(envelope())
        self.login()
        old_cookie=self.cookie
        old_service=self.info["service_id"]
        self.stop(kill=True)
        self.assertTrue((self.state/"service.json").exists())
        # With no held writer lock the stale descriptor is not consulted.
        self.assertEqual(len(json.loads(self.cli("library","list").stdout)),1)
        self.start()
        self.assertNotEqual(self.info["service_id"],old_service)
        self.assertEqual(self.http("GET","/api/v2/session",headers={"Cookie":old_cookie})[0],401)
        recovered=json.loads(self.http("GET","/api/v2/captures/"+saved["capture_id"],headers=self.bearer())[2])
        self.assertEqual(recovered,saved)


class CaptureCoreTest(unittest.TestCase):
    def test_settings_state_directory_is_owner_only(self):
        from email.message import Message
        from types import SimpleNamespace
        from docsrc.core.io_steps import run_inline
        from docsrc.server.auth import AuthorizationError
        from docsrc.server.http import Handler, snapshot_route
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            state=root/"custom-state"
            initialize(state,root/"notes")
            with open_installation(state) as (i,db):
                handler=object.__new__(Handler)
                handler.command="GET"
                handler.path="/api/v2/collections/reference/settings"
                handler.headers=Message()
                handler.headers["Host"]="localhost:12345"
                handler.server=SimpleNamespace(authorities={"localhost:12345"},bind="127.0.0.1",
                    app=SimpleNamespace(library=Library(i,db),authentication="required",credentials=Credentials(db)))
                handler._auth=lambda:SimpleNamespace(actor=LOCAL_OWNER,role="owner")
                results=[]
                handler._json=lambda code,value:results.append((code,value))
                self.assertTrue(snapshot_route(handler.command,handler.path))
                run_inline(handler._route())
                self.assertEqual(results[0][0],200)
                self.assertEqual(results[0][1]["state_directory"],str(state.resolve()))
                handler._auth=lambda:SimpleNamespace(actor=LOCAL_OWNER,role="capture")
                with self.assertRaises(AuthorizationError):
                    run_inline(handler._route())
                self.assertEqual(len(results),1)

    def test_connector_configuration_uses_io_lane_only_for_channel_lookup(self):
        from docsrc.server.http import Handler
        for path in ("/api/v2/connectors/configure",
                     "/api/v2/collections/reference/connectors/configure"):
            for locator,expected in (("https://www.youtube.com/@TraderXO/streams?si=x",True),
                                     ("UC"+"a"*22,False),
                                     ("https://www.youtube.com/channel/UC"+"a"*22,False),
                                     ("https://example.com/not-youtube",False)):
                with self.subTest(path=path,locator=locator):
                    handler=object.__new__(Handler)
                    handler.command="POST"
                    handler.path=path
                    body=json.dumps({"definition":{"kind":"youtube","settings":{
                        "channels":[{"channel_id":locator}]}}}).encode()
                    handler._body=lambda:body
                    self.assertIs(handler._network_mutation(),expected)
                    self.assertEqual(handler._buffered_body,body)

    def test_service_failure_logs_safe_reference_without_private_exception_text(self):
        from docsrc.server.http import Handler
        handler=object.__new__(Handler)
        responses=[]
        handler._json=lambda code,value:responses.append((code,value))
        with self.assertLogs("docsrc.server.http","ERROR") as captured:
            try:raise RuntimeError("private fixture credential and content")
            except RuntimeError as exc:handler._service_failure(500,exc,"Internal service error")
        line=captured.output[0]
        self.assertEqual(responses[0][0],500)
        self.assertIn("See Operations",responses[0][1]["detail"])
        import re
        reference=re.search(r"error ([a-f0-9]{12})",responses[0][1]["detail"])[1]
        self.assertIn(reference,line)
        self.assertIn("RuntimeError",line)
        self.assertNotIn("private fixture credential",line+str(responses))

    def test_note_markdown_preserves_context_and_renders_blocks(self):
        from docsrc.server.markdown_preview import note_previews

        text="**Summary**\nNext line\n\n- First\n- Second\n\n1. Follow up\n\n<script>unsafe()</script>"
        for field in ("text","note"):
            preview,=note_previews([{field:text}],field)
            self.assertEqual(preview[field],text)
            paragraph,bullets,ordered,literal=preview["nodes"]
            self.assertEqual(paragraph,["p",[["strong",["Summary"]],["br",[]],"Next line"]])
            self.assertEqual(bullets,["ul",[["li",["First"]],["li",["Second"]]]])
            self.assertEqual(ordered,["ol",[["li",["Follow up"]]]])
            self.assertEqual(literal,["p",["<script>unsafe()</script>"]])

    def test_source_markdown_nodes_are_structured_and_inert(self):
        from docsrc.server.markdown_preview import markdown_nodes
        text=("# Heading\n\n**Bold** and *italic* ~~strike~~\n\n"
              "> Quoted\n\n3. First\n4. Second\n\n"
              "[safe](https://example.org) [bad](javascript:alert(1)) [relative](/api/v2/overview)\n\n"
              "![remote](https://example.org/tracker.png)\n\n"
              "<script>alert(1)</script>\n\n"
              "| A | B |\n| --- | --- |\n| C | D |\n\n"
              "~~~html\n<img src=x onerror=alert(1)>\n~~~")
        nodes=markdown_nodes(text)
        def flatten(values):
            for value in values:
                if isinstance(value,list):
                    yield value
                    yield from flatten(value[1])
        elements=list(flatten(nodes))
        tags={n[0] for n in elements}
        self.assertTrue({"h1","strong","em","s","blockquote","ol","li","a","table","pre","code"} <= tags)
        self.assertFalse({"script","img","iframe"} & tags)
        links=[n[2]["href"] for n in elements if n[0]=="a"]
        self.assertEqual(links,["https://example.org"])
        self.assertTrue(any(n[0]=="ol" and n[2]["start"]==3 for n in elements))
        self.assertIn("<script>alert(1)</script>",json.dumps(nodes))
        self.assertNotIn("tracker.png",json.dumps(nodes))
        self.assertIn("remote",json.dumps(nodes))

    def test_tweet_preview_hides_generated_media_references_only(self):
        from docsrc.server.markdown_preview import markdown_nodes, _tweet_preview_text
        digest="a"*64
        embed="![[reference/tweets/raw/"+digest+".png]]"
        text=("Focal text.\n\n> [!quote] Quoting @fixture\n> Quote text.\n"
              "> > Nested quote.\n> **Media:** A substantive description.\n\n"
              "> [!info]+ Source screenshot\n> **Source:** [[reference/tweets/raw/"+digest+".png|capture.png]]\n"
              "> "+embed+"\n\n![[reference/tweets/assets/video.mp4|600]]\n\n"
              "> [!info] Attached media\n> - OCR description retained.\n\n"
              "[Ordinary link](https://example.org)\n\n"
              "<!-- docsrc:screenshot-evidence -->\n## Screenshot evidence\n\n"
              "![[docsrc-asset:"+digest+"]]\n")
        clean=_tweet_preview_text(text)
        self.assertNotIn(digest,clean)
        self.assertNotIn("video.mp4",clean)
        self.assertNotIn("Source screenshot",clean)
        self.assertNotIn("## Screenshot evidence",clean)
        for phrase in ("Focal text.","> Quote text.","> > Nested quote.","A substantive description.",
                       "OCR description retained.","[Ordinary link](https://example.org)"):
            self.assertIn(phrase,clean)
        self.assertNotIn(digest,json.dumps(markdown_nodes(text,tweet=True)))
        self.assertIn(digest,json.dumps(markdown_nodes(text)))
        code="~~~md\n> [!info]+ Source screenshot\n"+embed+"\n~~~\n"
        self.assertEqual(_tweet_preview_text(code),code)

    def test_body_preview_hides_header_before_applying_byte_limit(self):
        from docsrc.server.semantic import body_preview
        data=("\ufeff---\r\nprivate: "+("m"*70000)+"\r\n---not-a-delimiter\r\n---\r\n\r\nBody <script> is literal.\n").encode()
        self.assertEqual(body_preview(data),{"text":"Body <script> is literal.\n","truncated":False})
        self.assertEqual(body_preview(b"Plain body"),{"text":"Plain body","truncated":False})
        with self.assertRaises(ValueError):
            body_preview(b"---\nprivate: hidden")
        bounded=body_preview(("---\nkey: x\n---\n"+"\u20ac"*30000).encode())
        self.assertTrue(bounded["truncated"])
        self.assertLessEqual(len(bounded["text"].encode()),65536)


    def test_browser_observations_reuse_native_tweet_without_download(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);state=root/"state";notes=root/"notes"
            initialize(state,notes)
            url="https://x.com/fixture/status/42"
            node={"id":"42","url":url,"text":"Native focal text","author":{"screen_name":"fixture"},"lang":"en"}
            raw=json.dumps({"code":200,"status":node,"thread":[node]}).encode()
            with open_installation(state) as (i,db):
                lib=Library(i,db)
                credentials=Credentials(db)
                actor=credentials.authenticate(credentials.create("capture","fixture")["token"]).actor
                with patch("docsrc.acquisition.tweet.live_http",return_value=raw) as transport:
                    saved=acquire(lib,LOCAL_OWNER,IntakeRequest("cli","reference",AdmissionPolicy.AUTO_SAVE,AcquisitionRequest(url)))
                    first=envelope(sensitivity="public")
                    first["context"]["tags"]=[]  # identical processor/metadata options as CLI
                    first["items"]=[{"item_id":"1","kind":"web_capture","locator":url,
                                     "capture_intent":"link_only","acquisition_policy":"server_if_allowed",
                                     "profile_hint":"tweet","metadata":{"status_id":"42"},
                                     "observed_at":"2026-01-01T00:00:00Z"}]
                    a=submit(lib,actor,json.dumps(first).encode())
                    second=json.loads(json.dumps(first));second["capture_id"]=str(uuid4())
                    second["items"][0]["observed_at"]="2026-01-02T00:00:00Z"
                    second["items"][0]["locator"]=url.replace("x.com","twitter.com")
                    b=submit(lib,actor,json.dumps(second).encode())
                    transport.assert_called_once()
                self.assertEqual(a["items"][0]["source_version_id"],str(UUID(saved.version_id)))
                self.assertEqual(b["items"][0]["source_version_id"],str(UUID(saved.version_id)))
                self.assertTrue(a["items"][0]["already_saved"])
                self.assertEqual(len(lib.list(LOCAL_OWNER)),1)
                self.assertEqual(db.execute("SELECT count(*) FROM observation_artifacts WHERE role='capture_observation'").fetchone()[0],2)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(),[])

    def test_sessions_renew_without_persistent_token_and_expire_after_inactivity(self):
        from docsrc.server.auth import SESSION_SECONDS
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);state=root/"state";notes=root/"notes"
            initialize(state,notes)
            with open_installation(state) as (_,db):
                creds=Credentials(db)
                credential=creds.create("owner","fixture")
                principal=creds.authenticate(credential["token"])
                sessions=Sessions(creds)
                with patch("docsrc.server.auth.time.monotonic",return_value=100):
                    token,session=sessions.start(principal)
                    self.assertEqual(sessions.authenticate(token)[0],principal)
                # Previously the same valid session expired at fifteen minutes.
                with patch("docsrc.server.auth.time.monotonic",return_value=100+901):
                    renewed_principal,renewed=sessions.authenticate(token,renew=True)
                    self.assertEqual(renewed_principal,principal)
                    self.assertEqual(renewed.csrf,session.csrf)
                    self.assertEqual(renewed.expires,100+901+SESSION_SECONDS)
                with patch("docsrc.server.auth.time.monotonic",return_value=100+SESSION_SECONDS+1):
                    self.assertEqual(sessions.authenticate(token)[0],principal)
                with patch("docsrc.server.auth.time.monotonic",return_value=renewed.expires+1):
                    with self.assertRaises(AuthenticationError):
                        sessions.authenticate(token,renew=True)
                    expired,_=sessions.start(principal)
                    sessions.logout(expired)
                    with self.assertRaises(AuthenticationError):
                        sessions.authenticate(expired,renew=True)
                    revoked,_=sessions.start(principal)
                    creds.revoke(credential["credential_id"])
                    with self.assertRaises(AuthenticationError):
                        sessions.authenticate(revoked,renew=True)


if __name__=="__main__":
    unittest.main()
