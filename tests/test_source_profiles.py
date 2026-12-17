"""Presentation-only source profiles and favicon lookup safety."""
from __future__ import annotations

import base64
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
            self.assertEqual(lookup_mock.call_count,1)
            self.assertTrue(cache.profiles("another",endpoints)["pending"])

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
