"""Presentation-only source profiles and favicon lookup safety."""
from __future__ import annotations

import base64
from concurrent.futures import Future
from threading import Event
import time
import unittest
from unittest.mock import patch
import json

from docsrc.acquisition import network
from docsrc.server import source_profiles as profiles


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aA3sAAAAASUVORK5CYII=")


def directory(*endpoints):
    return {"items":[{"endpoints":[{"platform":platform,"locator":locator,"label":label,"status":status}
                                   for platform,locator,label,status in endpoints]}]}


class SourceProfilesTest(unittest.TestCase):
    def test_profile_matches_native_handle_and_retains_optional_description(self):
        response={"code":200,"user":{"screen_name":"MixedCase","name":"Real Display","description":"Public bio\nSecond line"}}
        with patch.object(network,"fetch",return_value=json.dumps(response).encode()) as fetch:
            self.assertEqual(profiles.twitter_profile("https://x.com/MixedCase"),
                {"display_name":"Real Display","description":"Public bio\nSecond line"})
            self.assertEqual(fetch.call_args.args[:3],
                ("https://api.fxtwitter.com/2/profile/MixedCase",profiles.PROFILE_BYTES,"api.fxtwitter.com"))
            response["user"].pop("description")
            fetch.return_value=json.dumps(response).encode()
            self.assertEqual(profiles.twitter_profile("https://x.com/MixedCase"),
                {"display_name":"Real Display","description":""})
            response["user"]["screen_name"]="other"
            fetch.return_value=json.dumps(response).encode()
            with self.assertRaises(ValueError):
                profiles.twitter_profile("https://x.com/MixedCase")
            with self.assertRaises(ValueError):
                profiles.twitter_profile("https://x.com/MixedCase/status/123")

    def test_profile_join_date_is_optional(self):
        user={"screen_name":"Fixture","name":"Fixture"}
        for joined,valid in [("Wed Oct 10 20:19:24 +0000 2018",True),("unknown",False)]:
            with patch.object(network,"fetch",return_value=json.dumps({"code":200,"user":dict(user,joined=joined)}).encode()):
                self.assertEqual("joined_at" in profiles.twitter_profile("https://x.com/Fixture"),valid)

    def test_twitter_status_count_is_optional_and_zero_is_valid(self):
        user={"screen_name":"Fixture","name":"Fixture"}
        with patch.object(network,"fetch") as fetch:
            for value in (0,123456,None,True,-1,1.5,"42",2**53):
                with self.subTest(value=value):
                    fetch.return_value=json.dumps({"code":200,"user":dict(user,statuses=value)}).encode()
                    result=profiles.twitter_profile("https://x.com/fixture")
                    if value in (0,123456):
                        self.assertEqual(result["statuses_count"],value)
                    else:
                        self.assertNotIn("statuses_count",result)
            fetch.return_value=json.dumps({"code":200,"user":dict(user,statuses_count=42)}).encode()
            self.assertEqual(profiles.twitter_profile("https://x.com/fixture")["statuses_count"],42)

    def test_partial_twitter_refresh_keeps_reported_total_until_replaced(self):
        cache=profiles.SourceProfileCache()
        self.addCleanup(cache.close)
        url="https://x.com/fixture"
        entry=profiles._Entry({"statuses_count":42},0)
        cache._entries[("reference","twitter",url)]=entry
        for result,expected in [({"display_name":"Fixture"},42),({"statuses_count":0},0)]:
            entry.pending=Future()
            entry.pending.set_result(result)
            self.assertEqual(cache.twitter_counts("reference"),{url:expected})

    def test_favicon_follows_declared_same_site_raster_and_blocks_unrelated_origins(self):
        def fetch(url,limit,host,**kwargs):
            if url=="https://example.org/":
                return "text/html",b'<link rel="icon" href="http://127.0.0.1/a.png"><link rel="shortcut icon" href="/icons/logo.png">'
            self.assertEqual(url,"https://example.org/icons/logo.png")
            self.assertEqual(host,"example.org")
            self.assertEqual(limit,profiles.ICON_BYTES)
            return "image/png",PNG
        with patch.object(network,"fetch",side_effect=fetch) as transport:
            result=profiles.website_profile("https://example.org/feed")
            self.assertEqual(result["icon"],"data:image/png;base64,"+base64.b64encode(PNG).decode())
            self.assertEqual(transport.call_count,2)
        with patch.object(network,"fetch",side_effect=[
            network.Redirect("https://evil.example/icon"),
            ("image/png",PNG)
        ]) as transport:
            self.assertTrue(profiles.website_profile("https://example.org/feed")["icon"].startswith("data:image/png;"))
            self.assertEqual([call.args[0] for call in transport.call_args_list],
                             ["https://example.org/","https://example.org/favicon.ico"])
        with patch.object(network,"fetch",side_effect=[("text/html",b'<link rel="icon" href="/icon.svg">'),
                ("application/octet-stream",b"<svg>script</svg>"),
                ("application/octet-stream",b"<html>not an icon</html>")]):
            self.assertEqual(profiles.website_profile("https://example.org/feed"),{})
        with patch.object(network,"fetch") as transport:
            with self.assertRaises(ValueError):
                profiles.website_profile("https://127.0.0.1/feed")
            transport.assert_not_called()

    def test_cache_nonblocking_bounded_scoped_and_ignores_removed_or_known_platforms(self):
        cache=profiles.SourceProfileCache()
        release=Event()
        started=Event()
        self.addCleanup(cache.close)
        self.addCleanup(release.set)
        endpoints=directory(("twitter","https://x.com/mixedcase","@MixedCase","paused"),
            ("twitter","https://x.com/removed","https://x.com/removed","removed"),
            ("youtube","https://www.youtube.com/channel/UCfixture","UCfixture","monitoring"),
            ("rss","https://fixture.substack.com/feed","fixture.substack.com","paused"))
        endpoints["items"][0]["endpoints"].append({"platform":"twitter","locator":"https://x.com/locked",
            "label":"@locked","status":"paused","protected":True})
        def lookup(platform,locator):
            started.set()
            release.wait(3)
            return {"display_name":"Fixture","description":"Bio"}
        with patch.object(profiles,"_lookup",side_effect=lookup) as lookup_mock:
            self.assertEqual(cache.profiles("reference",endpoints),{"items":[],"pending":True})
            self.assertTrue(started.wait(2))
            self.assertTrue(cache.profiles("reference",endpoints)["pending"])
            self.assertEqual(lookup_mock.call_count,1)
            self.assertEqual(lookup_mock.call_args.args,("twitter","https://x.com/MixedCase"))
            release.set()
            for _ in range(100):
                data=cache.profiles("reference",endpoints)
                if not data["pending"]:
                    break
                time.sleep(0.01)
            self.assertEqual(data,{"items":[{"platform":"twitter","locator":"https://x.com/mixedcase",
                                            "display_name":"Fixture","description":"Bio"}],"pending":False})
            self.assertEqual(cache.profiles("reference",endpoints),data)
            self.assertEqual(cache.author_names("reference"),{"mixedcase":"Fixture"})
            self.assertEqual(cache.author_names("another"),{})
            self.assertEqual(lookup_mock.call_count,1)
            self.assertTrue(cache.profiles("another",endpoints)["pending"])

    def test_youtube_handles_verified_against_stable_channel_id(self):
        from docsrc.acquisition.media_native import youtube_channel_profile
        from docsrc.core.commands import CoreError
        channel="UC"+"a"*22
        locator="https://www.youtube.com/channel/"+channel
        metadata={"_type":"playlist","channel_id":channel,"channel_url":locator,
                  "uploader_id":"@TraderXO","uploader_url":"https://www.youtube.com/@TraderXO"}
        with patch("docsrc.acquisition.media_native.require"),patch(
                "docsrc.acquisition.media_native.bounded_stdout",return_value=json.dumps(metadata).encode()) as probe:
            expected={"display_name":"@TraderXO","profile_url":"https://www.youtube.com/@TraderXO"}
            self.assertEqual(youtube_channel_profile(locator),expected)
            argv=probe.call_args.args[0]
            self.assertEqual(argv[-1],locator+"/about")
            self.assertEqual(argv[argv.index("--playlist-items")+1],"0")
            self.assertIn("--skip-download",argv)
            probe.return_value=json.dumps({**metadata,"channel_id":"UC"+"b"*22}).encode()
            with self.assertRaises(CoreError):youtube_channel_profile(locator)
            probe.return_value=json.dumps({**metadata,"channel":"Public channel title"}).encode()
            self.assertEqual(youtube_channel_profile(locator),{**expected,"display_name":"Public channel title"})
            probe.return_value=json.dumps({**metadata,"channel":"Public channel title","uploader_url":None,
                                           "uploader_id":None}).encode()
            self.assertEqual(youtube_channel_profile(locator),{"display_name":"Public channel title"})
            probe.return_value=json.dumps({**metadata,"uploader_url":"https://www.youtube.com/@Other"}).encode()
            self.assertEqual(youtube_channel_profile(locator),{})
            probe.return_value=json.dumps({**metadata,"uploader_id":None,"uploader_url":None}).encode()
            self.assertEqual(youtube_channel_profile(locator),{})
            probe.return_value=json.dumps({**metadata,"uploader_url":"https://evil.example/@TraderXO"}).encode()
            self.assertEqual(profiles._lookup("youtube",locator),{})

    def test_youtube_scoped_lookup_only_schedules_youtube(self):
        cache=profiles.SourceProfileCache()
        self.addCleanup(cache.close)
        channel="UC"+"a"*22
        locator="https://www.youtube.com/channel/"+channel
        endpoints=directory(("twitter","https://x.com/fixture","@fixture","monitoring"),
            ("youtube",locator,channel,"paused"))
        expected={"display_name":"@TraderXO","profile_url":"https://www.youtube.com/@TraderXO"}
        with patch.object(profiles,"youtube_channel_profile",return_value=expected) as lookup,patch.object(profiles,"twitter_profile") as x:
            for _ in range(100):
                data=cache.profiles("reference",endpoints,platform="youtube")
                if not data["pending"]:break
                time.sleep(.01)
            self.assertEqual(data,{"items":[{"platform":"youtube","locator":locator,**expected}],"pending":False})
            lookup.assert_called_once_with(locator)
            x.assert_not_called()

    def test_negative_results_are_cached(self):
        cache=profiles.SourceProfileCache()
        self.addCleanup(cache.close)
        endpoints=directory(("twitter","https://x.com/fixture","@fixture","monitoring"))
        with patch.object(profiles,"_lookup",return_value={}) as lookup:
            self.assertTrue(cache.profiles("reference",endpoints)["pending"])
            for _ in range(100):
                data=cache.profiles("reference",endpoints)
                if not data["pending"]:break
                time.sleep(0.01)
            self.assertEqual(data,{"items":[],"pending":False})
            self.assertEqual(cache.profiles("reference",endpoints),data)
            self.assertEqual(lookup.call_count,1)

    def test_queue_budget_and_stale_success_refresh(self):
        cache=profiles.SourceProfileCache()
        release=Event()
        self.addCleanup(cache.close)
        self.addCleanup(release.set)
        entries=directory(*[("twitter",f"https://x.com/fixture{n}",f"@Fixture{n}","monitoring") for n in range(3)])
        def lookup(platform,locator):
            release.wait(3)
            return {"display_name":locator.rsplit("/",1)[-1]}
        with patch.object(profiles,"PENDING_LIMIT",2),patch.object(profiles,"_lookup",side_effect=lookup) as mock:
            self.assertTrue(cache.profiles("reference",entries)["pending"])
            # Both slots are reserved and the third is not enqueued.
            self.assertEqual(sum(entry.pending is not None for entry in cache._entries.values()),2)
            release.set()
            for _ in range(100):
                data=cache.profiles("reference",entries)
                if not data["pending"]:break
                time.sleep(.01)
            self.assertEqual(len(data["items"]),3)
            self.assertEqual(mock.call_count,3)
            # A refresh keeps the last usable name when the provider fails.
            cache._entries[("reference","twitter","https://x.com/fixture0")].ready_at=0
            mock.side_effect=ValueError("temporarily unavailable")
            refreshing=cache.profiles("reference",entries)
            self.assertTrue(refreshing["pending"])
            self.assertEqual(len(refreshing["items"]),3)
            for _ in range(100):
                data=cache.profiles("reference",entries)
                if not data["pending"]:break
                time.sleep(.01)
            self.assertEqual(len(data["items"]),3)
            self.assertEqual(mock.call_count,4)
