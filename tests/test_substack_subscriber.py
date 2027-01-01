"""Host-local credentials, subscriber coverage and bounded connector custody."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from docsrc.acquisition.substack import (
    COOKIES_ENV, SubstackAccessError, SubstackCookieError, fetch_post, parse_post, post_endpoint, probe, session_cookie, verify_body)
from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.rss import RSSSettings
from docsrc.connectors.scheduler import Scheduler
from docsrc.connectors.substack import SubstackSettings
from docsrc.core.catalog import Catalog
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from test_substack import HOME, A, POST, preview_feed
from test_connectors import NOW

HOST = "study.substack.com"
API = HOME + "/api/v1/posts/example"
PREVIEW = "The beginning of the article."
BODY = PREVIEW + " The remaining discussion ends with an important conclusion."
RAW = preview_feed(f'<p>{PREVIEW}</p><a href="{POST}">Read more</a>')


def response(body=BODY, **changes):
    return json.dumps({"id": 42, "slug": "example", "canonical_url": POST,
        "audience": "only_paid", "wordcount": len(BODY.split()),
        "body_html": f"<p>{body}</p>" if body else None,
        "personalized": "must-not-persist", **changes}).encode()


class SubscriberTest(unittest.TestCase):
    def test_private_credentials_and_transport(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {COOKIES_ENV: tmp}):
            directory = Path(tmp)
            cookie = directory / (HOST + ".cookie")
            with self.assertRaises(SubstackAccessError):
                session_cookie(HOST)
            cookie.write_text("substack.sid=example%20session")
            cookie.chmod(0o644)
            with self.assertRaises(SubstackAccessError):
                session_cookie(HOST)
            cookie.chmod(0o600)
            self.assertEqual(session_cookie(HOST), "substack.sid=example%20session")
            with patch("docsrc.acquisition.substack.fetch", return_value=b"{}") as fetch:
                fetch_post(API, 1234, HOST)
                self.assertEqual(fetch.call_args.kwargs["cookie_header"], "substack.sid=example%20session")
                fetch_post(API, 1234, HOST, authenticated=False)
                self.assertIsNone(fetch.call_args.kwargs["cookie_header"])
                for url, host in [(POST, HOST), (API+"?a=1", HOST),
                                  (API.replace(HOST,"other.substack.com"),HOST),
                                  ("https://example.org/api/v1/posts/example","example.org")]:
                    with self.assertRaises(SubstackAccessError):
                        fetch_post(url,1234,host)
                self.assertEqual(fetch.call_count,2)
            for value in ("substack.sid=x\nInjected: y", "other=x", "substack.sid=x; substack.sid=y",
                          "substack.sid=x; unrelated=y", "substack.sid="):
                cookie.write_text(value)
                with self.assertRaises(SubstackAccessError):
                    session_cookie(HOST)
            cookie.unlink()
            (directory/"other").write_text("substack.sid=x")
            cookie.symlink_to(directory/"other")
            with self.assertRaises(SubstackAccessError):
                session_cookie(HOST)

    def test_selected_installation_cookie_default_and_override(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"DOCSRC_INSTALLATION":str(Path(tmp)/"wrong-state")}):
            os.environ.pop(COOKIES_ENV,None)
            state,notes=Path(tmp)/"selected-state",Path(tmp)/"notes"
            initialize(state,notes)
            root=state/"cookies"
            root.mkdir(mode=0o700)
            directory=root/"substack.com"
            directory.mkdir(mode=0o700)
            shared=directory/"substack.com.cookie"
            shared.write_text("substack.sid=installation-session")
            shared.chmod(0o600)
            self.assertEqual(session_cookie(HOST,installation_state=state),"substack.sid=installation-session")
            custom="newsletter.example.org"
            with self.assertRaises(SubstackAccessError):
                session_cookie(custom,installation_state=state)
            with patch("docsrc.acquisition.substack.fetch",return_value=response()) as transport, open_installation(state) as (i,db):
                lib=Library(i,db)
                scheduler=Scheduler(lib,clock=lambda:NOW,get=lambda *_:RAW)
                config=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",initial_mode="available",
                    settings={"endpoint":HOME,"acquisition":"subscriber","admission":"auto_save"}))
                result=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(result["error_code"],result)
                self.assertEqual(transport.call_args.kwargs["cookie_header"],"substack.sid=installation-session")
                self.assertNotIn("installation-session",json.dumps(result))
            # An unsafe default directory or explicit missing override fails closed.
            root.chmod(0o755)
            with self.assertRaises(SubstackAccessError):
                session_cookie(HOST,installation_state=state)
            root.chmod(0o700)
            with patch.dict(os.environ,{COOKIES_ENV:str(state/"missing")}):
                with self.assertRaises(SubstackAccessError):
                    session_cookie(HOST,installation_state=state)
            with patch.dict(os.environ,{COOKIES_ENV:""}):
                with self.assertRaises(SubstackAccessError):
                    session_cookie(HOST,installation_state=state)

    def test_sibling_cookie_requires_explicit_directory_and_allows_final_separator(self):
        from docsrc.acquisition.substack import check_session_cookie
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{}):
            os.environ.pop(COOKIES_ENV,None)
            state=Path(tmp)/"state"
            state.mkdir(mode=0o700)
            sibling=state.parent/"cookies"/"substack.com"
            sibling.mkdir(mode=0o700,parents=True)
            cookie=sibling/"substack.com.cookie"
            cookie.write_text("substack.sid=example; \n")
            cookie.chmod(0o600)
            result=check_session_cookie(HOST,installation_state=state)
            self.assertEqual(result["status"],"unreadable")
            self.assertIn("inside",result["detail"])
            self.assertIn(COOKIES_ENV,result["detail"])
            self.assertNotIn(tmp,result["detail"])
            with patch.dict(os.environ,{COOKIES_ENV:str(sibling)}):
                self.assertEqual(session_cookie(HOST,installation_state=state),"substack.sid=example")
                self.assertEqual(check_session_cookie(HOST,installation_state=state)["status"],"readable")
                cookie.write_text("substack.sid=example;;")
                with self.assertRaises(SubstackCookieError):
                    session_cookie(HOST,installation_state=state)

    def test_credential_diagnostics_are_specific_safe_and_actionable(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{}):
            os.environ.pop(COOKIES_ENV,None)
            state,notes=Path(tmp)/"selected-state",Path(tmp)/"notes"
            initialize(state,notes)
            root=state/"cookies"
            directory=root/"substack.com"
            shared=directory/"substack.com.cookie"
            secret="private-test-cookie"
            def check(pattern,host=HOST):
                with self.assertRaisesRegex(SubstackCookieError,pattern) as error:
                    session_cookie(host,installation_state=state)
                self.assertNotIn(str(state),str(error.exception))
                self.assertNotIn(secret,str(error.exception))
            check(r"state cookies/ directory is missing")
            root.mkdir()
            root.chmod(0o755)
            check(r"state cookies/ directory.*chmod 700")
            root.chmod(0o700)
            check(r"cookies/substack.com/ directory is missing")
            directory.mkdir()
            directory.chmod(0o755)
            check(r"cookies/substack.com/ directory.*chmod 700")
            directory.chmod(0o700)
            check(r"cookie file is missing.*substack.com.cookie")
            check(r"newsletter.example.org.cookie","newsletter.example.org")
            shared.write_text(secret)
            shared.chmod(0o644)
            check(r"cookie file.*chmod 600")
            shared.chmod(0o600)
            check(r"Invalid format.*substack.sid=VALUE")
            shared.write_text("")
            check(r"cookie file is empty")
            shared.write_text("x"*8193)
            check(r"8,192-byte limit")
            shared.write_bytes(f"substack.sid={secret}\r\n".encode())
            self.assertEqual(session_cookie(HOST,installation_state=state),f"substack.sid={secret}")
            with patch.dict(os.environ,{COOKIES_ENV:""}):
                check(r"lookup is disabled.*Unset it")
            with patch.dict(os.environ,{COOKIES_ENV:"relative"}):
                check(r"override must be an absolute filesystem path")
            exact=directory/(HOST+".cookie")
            exact.symlink_to(shared)
            check(r"not a symbolic link")
            exact.unlink()
            with patch("docsrc.acquisition.substack.fetch",side_effect=HTTPError(API,403,secret,None,None)):
                with self.assertRaisesRegex(SubstackAccessError,r"rejected the authenticated request \(HTTP 403\)") as error:
                    fetch_post(API,1024,HOST,installation_state=state)
                self.assertNotIn(secret,str(error.exception))

    def test_poll_reports_permissions_and_retries_after_fix_without_restart(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{}):
            os.environ.pop(COOKIES_ENV,None)
            state,notes=Path(tmp)/"state",Path(tmp)/"notes"
            initialize(state,notes)
            root=state/"cookies"
            root.mkdir(mode=0o700)
            directory=root/"substack.com"
            directory.mkdir(mode=0o700)
            cookie=directory/"substack.com.cookie"
            cookie.write_text("substack.sid=private-cookie-fixture")
            cookie.chmod(0o644)
            with open_installation(state) as (i,db), patch("docsrc.acquisition.substack.fetch",return_value=response()) as transport:
                scheduler=Scheduler(Library(i,db),clock=lambda:NOW,get=lambda *_:RAW)
                config=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",initial_mode="available",
                    settings={"endpoint":HOME,"acquisition":"subscriber","admission":"auto_save"}))
                failed=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertEqual(failed["error_code"],"substack_cookie_lookup_failed")
                self.assertEqual(failed["last_poll_error"]["phase"],"credentials")
                self.assertIn("chmod 600",failed["error_detail"])
                self.assertNotIn(str(cookie),json.dumps(failed))
                self.assertNotIn("private-cookie-fixture",json.dumps(failed))
                transport.assert_not_called()
                cookie.chmod(0o600)
                recovered=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(recovered["error_code"],recovered)
                transport.assert_called_once()

    def test_subscriber_response_budget_is_configurable(self):
        from docsrc.acquisition.substack import default_post_bytes
        with patch.dict(os.environ,{"DOCSRC_SUBSTACK_MAX_POST_MIB":"4"}):
            self.assertEqual(default_post_bytes(),4*1024*1024)
            self.assertEqual(SubstackSettings(endpoint=HOME).feeds[0].max_article_bytes,4*1024*1024)
            self.assertEqual(SubstackSettings(endpoint=HOME,max_article_bytes=7).feeds[0].max_article_bytes,7)
            with patch("docsrc.acquisition.substack.fetch_post",side_effect=[response(PREVIEW),response()]) as get:
                self.assertTrue(probe(POST)["subscriber_body_distinguished"])
                self.assertTrue(all(call.args[1]==4*1024*1024 for call in get.call_args_list))
        with patch("docsrc.acquisition.substack.session_cookie",return_value="substack.sid=local"), \
                patch("docsrc.acquisition.substack.fetch",return_value=b"{}") as get:
            fetch_post(API,5*1024*1024,HOST)
            self.assertEqual(get.call_args.args[1],5*1024*1024)

    def test_identity_and_length_verification(self):
        self.assertEqual(post_endpoint(POST+"?utm_source=rss",HOST),(POST,API))
        for url in (HOME+"/about", "https://other.substack.com/p/example", HOME+"/p/../secret"):
            with self.assertRaises(SubstackAccessError):
                post_endpoint(url,HOST)
        post=parse_post(response(),POST)
        verify_body(post,PREVIEW)
        # Equivalent references can differ in the provider response without
        # changing article identity. A different origin never qualifies.
        for url in (POST+"/", POST+"?utm_source=rss", POST+"/#comments",
                    POST.replace(HOST,HOST.upper()+":443")):
            self.assertEqual(parse_post(response(canonical_url=url),POST),post)
        for audience in ("only_free", "only_subscribers"):
            self.assertEqual(parse_post(response(audience=audience),POST).audience,audience)
        for changes in ({"canonical_url": HOME+"/p/other"},{"id":True},{"audience":"unknown"},
                        {"wordcount": None},{"slug":"different"}):
            with self.assertRaises(SubstackAccessError):
                parse_post(response(**changes),POST)
        for body in ("", PREVIEW):
            with self.assertRaises(SubstackAccessError):
                verify_body(parse_post(response(body),POST),PREVIEW)
        with self.assertRaisesRegex(SubstackAccessError,"indistinguishable from the public preview"):
            verify_body(parse_post(response(PREVIEW),POST),PREVIEW)
        with self.assertRaisesRegex(SubstackAccessError,r"returned \d+ visible words but reported 100"):
            verify_body(parse_post(response(wordcount=100),POST),PREVIEW)
        with self.assertRaises(SubstackAccessError):
            verify_body(post,BODY)
        with patch("docsrc.acquisition.substack.fetch_post",side_effect=[response(PREVIEW),response()]):
            report=probe(POST,ending="an important conclusion.")
        self.assertTrue(report["subscriber_body_distinguished"])
        self.assertTrue(report["ending_matches"])
        self.assertNotIn("must-not-persist", json.dumps(report))
        denied=HTTPError(API,401,"denied",None,None)
        with patch("docsrc.acquisition.substack.fetch_post",side_effect=[denied,response()]):
            report=probe(POST)
        self.assertTrue(report["subscriber_body_distinguished"])
        self.assertEqual(report["public_status"],401)

    def test_post_validation_diagnostics_are_specific_and_safe(self):
        private="private-response-value"
        cases=(
            (b"not valid JSON "+private.encode(),"valid JSON"),
            (json.dumps([private]).encode(),"JSON structure"),
            (response(id=private),"post ID"),
            (response(slug=private),"post slug"),
            (response(canonical_url=None),"canonical_url"),
            (response(canonical_url=f"https://other.substack.com/p/{private}"),"canonical_url"),
            (response(canonical_url=f"{HOME}/p/{private}"),"different post"),
            (response(canonical_url=POST+f"?token={private}"),"canonical_url"),
            (response(audience=[private]),"audience field"),
            (response(audience=None),"no audience field value"),
            (response(audience=private),"unrecognized audience field value"),
            (response(wordcount=None),"wordcount"),
            (response(body_html={"secret":private}),"body_html"),
            (response(body_html=False),"body_html"),
        )
        for raw, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(SubstackAccessError,reason) as error:
                parse_post(raw,POST)
            self.assertIn("Post: example",str(error.exception))
            self.assertNotIn(private,str(error.exception))

    def test_only_substack_connector_supports_subscriber(self):
        for url in (HOME,"https://custom.example","https://custom.example/feed"):
            self.assertEqual(SubstackSettings(endpoint=url,acquisition="subscriber").feeds[0].acquisition,"subscriber")
        with self.assertRaises(ValueError):
            RSSSettings(endpoint=A,acquisition="subscriber")

    def test_shared_session_and_custom_domain_isolation(self):
        custom="newsletter.example.org"
        custom_post=f"https://{custom}/p/example"
        custom_api=f"https://{custom}/api/v1/posts/example"
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {COOKIES_ENV: tmp}):
            directory=Path(tmp)
            shared=directory/"substack.com.cookie"
            shared.write_text("substack.sid=shared")
            shared.chmod(0o600)
            self.assertEqual(session_cookie(HOST),"substack.sid=shared")
            self.assertEqual(session_cookie("another.substack.com"),"substack.sid=shared")
            for host in (custom,"substack.com","www.substack.com","substack.com.evil.example"):
                with self.assertRaises(SubstackAccessError):
                    session_cookie(host)
            override=directory/(HOST+".cookie")
            override.write_text("connect.sid=override")
            override.chmod(0o600)
            self.assertEqual(session_cookie(HOST),"connect.sid=override")
            # Unsafe overrides never silently fall back to the shared file.
            override.chmod(0o644)
            with self.assertRaises(SubstackAccessError):
                session_cookie(HOST)
            cookie=directory/(custom+".cookie")
            cookie.write_text("substack.sid=custom")
            cookie.chmod(0o600)
            self.assertEqual(post_endpoint(custom_post,custom),(custom_post,custom_api))
            with patch("docsrc.acquisition.substack.fetch",return_value=b"{}") as fetch:
                fetch_post(custom_api,100,custom)
                self.assertEqual(fetch.call_args.kwargs["cookie_header"],"substack.sid=custom")
                with self.assertRaises(SubstackAccessError):
                    fetch_post(custom_api,100,HOST)
                self.assertEqual(fetch.call_count,1)
            self.assertEqual(session_cookie("another.substack.com"),"substack.sid=shared")


    def test_preview_upgrades_same_document_and_replays_without_session(self):
        with TemporaryDirectory() as tmp:
            state,notes=Path(tmp)/"state",Path(tmp)/"notes"
            initialize(state,notes)
            calls=[]
            def provider(url,*_):
                self.assertEqual(url,A)
                return RAW
            def subscriber(url,*_):
                calls.append(url)
                self.assertEqual(url,API)
                return response(body_html=f"<h2>Discussion</h2><p>{PREVIEW}</p><p>{BODY[len(PREVIEW):]}</p>",wordcount=len(BODY.split())+1)
            with open_installation(state) as (i,db):
                lib=Library(i,db)
                scheduler=Scheduler(lib,clock=lambda:NOW,get=provider,subscriber_get=subscriber)
                definition=ScheduleDefinition(kind="substack",initial_mode="available",
                    settings={"endpoint":HOME,"admission":"auto_save"})
                config=scheduler.configure(LOCAL_OWNER,definition)
                first=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(first["error_code"],first)
                before=Catalog(lib).search(LOCAL_OWNER)
                self.assertEqual(before["total"],1)
                self.assertEqual(before["items"][0]["metadata"]["tags"],["substack/likely-paid-preview"])
                self.assertEqual(before["items"][0]["metadata"]["automated_tags"],["substack/likely-paid-preview"])
                self.assertFalse(calls)
                new=definition.model_copy(update={"settings":{"endpoint":HOME,"admission":"auto_save","acquisition":"subscriber"}})
                scheduler.configure(LOCAL_OWNER,new,expected_revision=config["revision"])
                upgraded=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(upgraded["error_code"],upgraded)
                after=Catalog(lib).search(LOCAL_OWNER)
                self.assertEqual(after["total"],1)
                saved=(notes / after["items"][0]["markdown_path"]).read_text()
                self.assertIn("## Discussion\n\nThe beginning of the article\\.\n\nThe remaining discussion",saved)
                self.assertEqual(after["items"][0]["metadata"]["tags"],["substack/paid","substack/subscriber-acquired"])
                self.assertEqual(Catalog(lib).tags(LOCAL_OWNER,tag_origin="automated")["items"],
                                 [{"tag":"substack/paid","sources":1},{"tag":"substack/subscriber-acquired","sources":1}])
                self.assertEqual(Catalog(lib).tags(LOCAL_OWNER,tag_origin="manual")["items"],[])
                self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],2)
                self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0],1)
                self.assertEqual(calls,[API])
                self.assertNotIn(b"must-not-persist", b"".join(p.read_bytes() for p in notes.rglob("*") if p.is_file()))
                replay=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(replay["error_code"],replay)
                self.assertEqual(replay["counts"],{"replayed":1})
                self.assertEqual(calls,[API])
                current=scheduler.configure(LOCAL_OWNER,new,expected_revision=upgraded["revision"])
                scheduler.configure(LOCAL_OWNER,definition,expected_revision=current["revision"])
                result=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(result["error_code"],result)
                self.assertEqual(db.execute("SELECT count(*) FROM versions").fetchone()[0],2)

    def test_custom_domain_subscriber_poll(self):
        custom="https://newsletter.example.org"
        raw=RAW.replace(HOME.encode(),custom.encode())
        with TemporaryDirectory() as tmp:
            state,notes=Path(tmp)/"state",Path(tmp)/"notes"
            initialize(state,notes)
            with open_installation(state) as (i,db):
                lib=Library(i,db)
                def get(url,*_):
                    self.assertEqual(url,custom+"/feed")
                    return raw
                def subscriber(url,*_):
                    self.assertEqual(url,custom+"/api/v1/posts/example")
                    return response(canonical_url=custom+"/p/example")
                scheduler=Scheduler(lib,clock=lambda:NOW,get=get,subscriber_get=subscriber)
                config=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",initial_mode="available",
                    settings={"endpoint":custom,"acquisition":"subscriber","admission":"auto_save"}))
                result=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(result["error_code"],result)
                self.assertEqual(Catalog(lib).search(LOCAL_OWNER)["total"],1)

    def test_free_subscriber_gate_requires_verified_body_without_paid_tag(self):
        for audience in ("only_subscribers", "only_free"):
            with self.subTest(audience=audience), TemporaryDirectory() as tmp:
                state,notes=Path(tmp)/"state",Path(tmp)/"notes"
                initialize(state,notes)
                with open_installation(state) as (i,db):
                    lib=Library(i,db)
                    scheduler=Scheduler(lib,clock=lambda:NOW,get=lambda *_:RAW,
                        subscriber_get=lambda *_:response(PREVIEW,audience=audience,wordcount=len(PREVIEW.split())))
                    config=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",initial_mode="available",
                        settings={"endpoint":HOME,"acquisition":"subscriber","admission":"auto_save"}))
                    # Even a preview consistent with its reported length must not be saved.
                    failed=scheduler.poll(LOCAL_OWNER,config["id"])
                    self.assertEqual(failed["error_code"],"substack_access_unverified",failed)
                    self.assertIn("public preview",failed["error_detail"])
                    self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],0)
                    scheduler.subscriber_get=lambda *_:response(audience=audience,
                        body_html=f'<p>{BODY}</p><a href="{POST}">Read more</a>',wordcount=len(BODY.split())+2)
                    failed=scheduler.poll(LOCAL_OWNER,config["id"])
                    self.assertEqual(failed["error_code"],"substack_access_unverified",failed)
                    self.assertIn("public preview marker",failed["error_detail"])
                    self.assertEqual(Catalog(lib).search(LOCAL_OWNER)["total"],0)
                    scheduler.subscriber_get=lambda *_:response(audience=audience)
                    result=scheduler.poll(LOCAL_OWNER,config["id"])
                    self.assertIsNone(result["error_code"],result)
                    self.assertEqual(Catalog(lib).search(LOCAL_OWNER)["items"][0]["metadata"]["tags"],
                        ["substack/subscriber-acquired"])
                with patch("docsrc.acquisition.substack.fetch_post",side_effect=[
                        response(PREVIEW,audience=audience),response(audience=audience)]):
                    self.assertTrue(probe(POST)["subscriber_body_distinguished"])

    def test_denial_does_not_checkpoint_or_save_preview_as_subscriber(self):
        with TemporaryDirectory() as tmp:
            state,notes=Path(tmp)/"state",Path(tmp)/"notes"
            initialize(state,notes)
            with open_installation(state) as (i,db):
                lib=Library(i,db)
                scheduler=Scheduler(lib,clock=lambda:NOW,get=lambda *_:RAW,
                    subscriber_get=lambda *_:response(wordcount=None))
                config=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",initial_mode="available",
                    settings={"endpoint":HOME,"acquisition":"subscriber","admission":"auto_save"}))
                result=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertEqual(result["error_code"],"substack_access_unverified",result)
                self.assertIn("wordcount",result["error_detail"])
                self.assertIn("Post: example",result["error_detail"])
                self.assertNotIn("must-not-persist",json.dumps(result))
                self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],0)
                scheduler.subscriber_get=lambda *_:response(PREVIEW)
                result=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertEqual(result["error_code"],"substack_access_unverified",result)
                self.assertEqual(db.execute("SELECT count(*) FROM connector_items").fetchone()[0],0)
                self.assertEqual(Catalog(lib).search(LOCAL_OWNER)["total"],0)
                scheduler.subscriber_get=lambda *_:response()
                ok=scheduler.poll(LOCAL_OWNER,config["id"])
                self.assertIsNone(ok["error_code"],ok)
                self.assertEqual(Catalog(lib).search(LOCAL_OWNER)["total"],1)

    def test_from_now_does_not_access_existing_posts(self):
        with TemporaryDirectory() as tmp:
            state,notes=Path(tmp)/"state",Path(tmp)/"notes"
            initialize(state,notes)
            with open_installation(state) as (i,db):
                scheduler=Scheduler(Library(i,db),clock=lambda:NOW,get=lambda *_:RAW,
                    subscriber_get=lambda *_:self.fail("baseline must not retrieve articles"))
                config=scheduler.configure(LOCAL_OWNER,ScheduleDefinition(kind="substack",
                    settings={"endpoint":HOME,"acquisition":"subscriber"}))
                for _ in range(2):
                    result=scheduler.poll(LOCAL_OWNER,config["id"])
                    self.assertIsNone(result["error_code"],result)

if __name__ == "__main__":
    unittest.main()
