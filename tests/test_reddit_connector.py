"""Arctic Shift fixtures through discovery and the shared durable scheduler."""
from datetime import UTC, datetime, timedelta
from email.message import Message
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from docsrc.acquisition.network import ProviderResponseError
from docsrc.connectors.base import PollContext, PollLimits, ScheduleDefinition
from docsrc.connectors.reddit import HOST, RedditConnector, RedditSettings
from docsrc.connectors.scheduler import Scheduler
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy, DocumentIdentity
from docsrc.core.source_directory import list_sources
from docsrc.core.staging import Staging

START = datetime(2026, 1, 1, tzinfo=UTC)
EPOCH = int(START.timestamp())
END = START + timedelta(minutes=10)


def post(ident="a", second=1, **fields):
    return {"id": ident, "created_utc": EPOCH + second, "subreddit": "fixture",
            "author": "FixtureUser", "title": "Example post", "selftext": "Public text",
            "over_18": False, **fields}


def comment(ident="a", second=2, **fields):
    return {"id": ident, "created_utc": EPOCH + second, "subreddit": "fixture",
            "author": "fixtureUser", "body": "Public comment", "link_id": "t3_a", "parent_id": "t3_a", **fields}


class ArcticShiftFixture:
    def __init__(self, *, posts=(), comments=(), parents=()):
        self.posts = posts
        self.comments = comments
        self.parents = parents
        self.calls = []
        self.error = None

    def __call__(self, url, size, host):
        assert host == HOST and urlsplit(url).hostname == HOST
        path = urlsplit(url).path
        query = {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}
        self.calls.append((path, query))
        if self.error is not None:
            raise self.error
        if path == "/api/posts/ids":
            data = [row for row in self.parents if row["id"] in query["ids"].split(",")]
        else:
            assert path in {"/api/posts/search", "/api/comments/search"}
            assert query["author"] in {"fixtureuser", "another_user"} and query["sort"] == "asc"
            records = self.posts if path == "/api/posts/search" else self.comments
            data = [row for row in records if int(query["after"]) < row["created_utc"] < int(query["before"])]
            data = sorted(data, key=lambda row: row["created_utc"])[:int(query["limit"])]
        # Arctic Shift's selectable-fields option projects the response, so a
        # fixture must not leak restriction metadata omitted by the request.
        if "fields" in query:
            common = {"author", "author_fullname", "author_flair_text", "created_utc", "distinguished",
                      "id", "retrieved_on", "subreddit", "subreddit_id", "score"}
            selectable = ({"body", "link_id", "parent_id"} if path == "/api/comments/search" else
                          {"crosspost_parent", "link_flair_text", "num_comments", "over_18", "post_hint",
                           "selftext", "spoiler", "title", "url"})
            fields = set(query["fields"].split(",")) & (common | selectable)
            data = [{key: value for key, value in row.items() if key in fields} for row in data]
        raw = json.dumps({"data": data}).encode()
        assert len(raw) <= size
        return raw


def poll(get, *, content="posts", page_size=20, cursor=None, begin=START, end=END):
    config = RedditSettings(accounts=[{"author_url": "u/FixtureUser", "content": content}], page_size=page_size)
    return RedditConnector().poll(config, PollContext("reference-reddit", cursor, END, END + timedelta(minutes=1),
                                                      begin, end, "from_now", AdmissionPolicy.STAGE, PollLimits(), get))


class RedditDiscoveryTest(unittest.TestCase):
    def test_posts_and_comments_have_distinct_stable_native_identities(self):
        provider = ArcticShiftFixture(posts=[post(score=4)], comments=[comment()], parents=[post()])
        posts = poll(provider, content="both")
        self.assertEqual(posts.coverage, "continuation")
        comments = poll(provider, content="both", cursor=posts.next_cursor)
        self.assertEqual(comments.coverage, "provider_window")
        first, second = posts.items[0], comments.items[0]
        self.assertEqual(first.identity, DocumentIdentity("reddit_post", "a"))
        self.assertEqual(second.identity, DocumentIdentity("reddit_comment", "a"))
        self.assertEqual((first.provider_item_id, second.provider_item_id), ("t3_a", "t1_a"))
        self.assertEqual(first.metadata.source_url, "https://www.reddit.com/comments/a/")
        self.assertEqual(second.metadata.source_url, "https://www.reddit.com/r/fixture/comments/a/_/a/")
        self.assertEqual(json.loads(second.input.assets[0].data)["parent_id"], "t3_a")
        provider.posts = [post(score=8, retrieved_on=EPOCH + 10)]
        self.assertEqual(poll(provider).items[0].revision_key, first.revision_key)
        provider.posts = [post(selftext="Updated")]
        self.assertNotEqual(poll(provider).items[0].revision_key, first.revision_key)

    def test_unavailable_and_restricted_records_never_emit_documents(self):
        provider = ArcticShiftFixture(posts=[
            post("public"), post("restricted", over_18=True), post("removed", selftext="[removed]"),
            post("deleted", author="[deleted]"), post("unknown", over_18=None),
        ], comments=[
            comment("restricted", link_id="t3_secret", parent_id="t3_secret"),
            comment("orphan", link_id="t3_missing", parent_id="t3_missing"),
            comment("deleted", body="[deleted]"), comment("public", link_id="t3_public", parent_id="t1_parent"),
        ], parents=[post("secret", over_18=True), post("public")])
        self.assertEqual([d.provider_item_id for d in poll(provider).items], ["t3_public"])
        self.assertEqual([d.provider_item_id for d in poll(provider, content="comments").items], ["t1_public"])
        self.assertEqual(provider.calls[-1][1]["ids"], "missing,public,secret")

    def test_restriction_markers_survive_search_and_parent_lookup(self):
        for restriction in (
            {"quarantine": True},
            {"subreddit_type": "private"},
            {"subreddit_type": "premium_only"},
            {"removed_by_category": "moderator"},
        ):
            with self.subTest(restriction=restriction):
                provider = ArcticShiftFixture(
                    posts=[post("public"), post("restricted", **restriction)],
                    comments=[
                        comment("public", link_id="t3_public", parent_id="t3_public"),
                        comment("badcomment", link_id="t3_public", parent_id="t3_public", **restriction),
                        comment("badparent", link_id="t3_restricted", parent_id="t3_restricted"),
                    ],
                    parents=[post("public"), post("restricted", **restriction)],
                )
                self.assertEqual([d.provider_item_id for d in poll(provider).items], ["t3_public"])
                self.assertEqual([d.provider_item_id for d in poll(provider, content="comments").items], ["t1_public"])
                self.assertEqual(provider.calls[-1][1]["ids"], "public,restricted")

    def test_invalid_author_bad_response_and_empty_list_are_distinct(self):
        for payload in (b"not json", b'{"error":"Timeout","data":[]}', b'{"data":{}}'):
            with self.assertRaises(ProviderResponseError):
                poll(lambda *_: payload)
        with self.assertRaises(ProviderResponseError):
            poll(ArcticShiftFixture(posts=[post(author="someoneelse")]))
        self.assertEqual(poll(ArcticShiftFixture()).coverage, "provider_window")

    def test_account_links_strip_tabs_query_and_fragment(self):
        expected = "https://www.reddit.com/user/steve_zissouu2"
        for value in (
            "Steve_Zissouu2",
            "  u/Steve_Zissouu2  ",
            "https://www.reddit.com/user/Steve_Zissouu2/submitted/",
            "https://www.reddit.com/user/Steve_Zissouu2/submitted/?params=values&utm_name=a%2Fb#activity",
            "https://old.reddit.com/u/Steve_Zissouu2/overview?order=asc&foo=bar&foo=baz",
            "https://www.reddit.com:443/USER/Steve_Zissouu2/COMMENTS/?empty=&flag#recent",
            "m.reddit.com/u/Steve%5fZissouu2/posts/?foo=bar",
        ):
            with self.subTest(value=value):
                cfg = RedditSettings(accounts=[{"author_url": value}])
                self.assertEqual(cfg.accounts[0].author_url, expected)
        with self.assertRaisesRegex(ValueError, "duplicate watched Reddit account"):
            RedditSettings(accounts=[{"author_url": "fixtureuser"},
                                     {"author_url": "https://old.reddit.com/u/FIXTUREuser/comments/?foo=bar"}])

    def test_rejects_non_profile_links_and_untrusted_origins(self):
        for value in (
            "https://reddit.com/r/not_a_user",
            "https://www.reddit.com/user/fixtureuser/comments/someid/",
            "https://www.reddit.com/user/fixtureuser/private/",
            "https://www.reddit.com/user/fixtureuser%2fsubmitted/",
            "https://www.reddit.com/user/fixtureuser/../another_user/",
            "https://www.reddit.com.example.com/user/fixtureuser/",
            "https://user@www.reddit.com/user/fixtureuser/",
            "https://www.reddit.com:8443/user/fixtureuser/",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                RedditSettings(accounts=[{"author_url": value}])

    def test_pages_requery_complete_boundary_second_without_id_ordering(self):
        provider = ArcticShiftFixture(posts=[post("z", 1), post("p", 2), post("a", 2), post("b", 3)])
        ids = []
        cursor = None
        for _ in range(4):
            page = poll(provider, page_size=3, cursor=cursor)
            cursor = page.next_cursor
            ids.extend(item.provider_item_id for item in page.items)
            if page.coverage != "continuation":
                break
        self.assertEqual(ids, ["t3_z", "t3_p", "t3_a", "t3_b"])
        self.assertEqual([int(query["after"]) - EPOCH for _, query in provider.calls], [-1, 1, 2])
        provider.posts = [post("a"), post("b"), post("c")]
        with self.assertRaisesRegex(ProviderResponseError, "at a timestamp boundary"):
            poll(provider, page_size=3)

    def test_inclusive_provider_edges_do_not_expand_the_window(self):
        def inclusive(*_):
            return json.dumps({"data":[post("before", -1), post("inside"), post("end", 600)]}).encode()
        result = poll(inclusive, page_size=3)
        self.assertEqual(result.coverage, "provider_window")
        self.assertEqual([d.provider_item_id for d in result.items], ["t3_inside"])

    def test_completed_cursor_retains_initial_cutoff_during_overlap(self):
        provider = ArcticShiftFixture(posts=[post("predates", -1)])
        first = poll(provider)
        provider.posts.append(post("delayed", 30))
        repeated = poll(provider, cursor=first.next_cursor, begin=START - timedelta(hours=48),
                        end=END + timedelta(minutes=15))
        self.assertEqual([d.provider_item_id for d in repeated.items], ["t3_delayed"])


class RedditSchedulerTest(unittest.TestCase):
    def test_schedule_directory_checkpoints_delayed_results_and_rate_limit(self):
        provider = ArcticShiftFixture(posts=[post("first")], comments=[comment("reply")], parents=[post()])
        clock = START
        with TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "state"
            initialize(state, root / "library")
            with open_installation(state) as (installation, db):
                lib = Library(installation, db)
                scheduler = Scheduler(lib, get=provider, clock=lambda: clock)
                configured = scheduler.configure(LOCAL_OWNER, ScheduleDefinition(kind="reddit", interval_seconds=900,
                    settings={"accounts":[{"author_url":"https://www.reddit.com/user/FixtureUser/submitted/?params=values#top",
                                          "content":"both","monitoring_reason":"Fixture"},
                                          {"author_url":"another_user"}]}))
                self.assertFalse(configured["enabled"])
                self.assertFalse(provider.calls)
                self.assertEqual(configured["authors"][0]["content"], "both")
                self.assertEqual(configured["definition"]["settings"]["accounts"][0]["author_url"],
                                 "https://www.reddit.com/user/fixtureuser")
                sources = list_sources(db, LOCAL_OWNER, "reference")
                self.assertIn("u/fixtureuser", {s["name"] for s in sources["items"]})
                clock = END
                author = "https://www.reddit.com/user/fixtureuser"
                cid = "reference-reddit"
                first = scheduler.poll(LOCAL_OWNER, cid, author_url=author)
                self.assertEqual(first["coverage"], "continuation", first.get("error_detail"))
                self.assertEqual(first["counts"]["staged"], 1)
                self.assertIsNone(first["authors"][0]["last_completed_end"])
                scheduler = Scheduler(lib, get=provider, clock=lambda: clock)
                second = scheduler.poll(LOCAL_OWNER, cid, author_url=author)
                self.assertEqual(second["coverage"], "provider_window", second.get("error_detail"))
                staged = Staging(lib).list(LOCAL_OWNER)["items"]
                self.assertEqual(len(staged), 2)
                self.assertTrue(all(item["preference_sources"] == [{
                    "generation": configured["generation"], "kind": "reddit", "author_key": author,
                }] for item in staged))

                provider.posts = [post("first", score=9), post("delayed", 10)]
                clock += timedelta(minutes=15)
                third = scheduler.poll(LOCAL_OWNER, cid, author_url=author)
                self.assertEqual(third["counts"]["staged"], 1)
                self.assertEqual(third["counts"]["replayed"], 1)
                self.assertEqual(len(Staging(lib).list(LOCAL_OWNER)["items"]), 3)

                unfinished = third["authors"][0]["last_completed_end"]
                headers = Message()
                headers["X-RateLimit-Reset"] = "1200"
                provider.error = HTTPError("https://" + HOST + "/api/comments/search", 429, "Limited", headers, None)
                denied = scheduler.poll(LOCAL_OWNER, cid, author_url=author)
                self.assertEqual(denied["error_code"], "rate_limited")
                self.assertEqual(denied["authors"][0]["last_completed_end"], unfinished)
                attempts = len(provider.calls)
                deferred = scheduler.poll(LOCAL_OWNER, cid, author_url="u/another_user")
                self.assertEqual(datetime.fromisoformat(deferred["deferred_until"]), clock + timedelta(seconds=1200))
                self.assertEqual(len(provider.calls), attempts)
                clock += timedelta(seconds=1200)
                provider.error = HTTPError("https://" + HOST + "/api/comments/search", 422, "Timeout", None, None)
                timed_out = scheduler.poll(LOCAL_OWNER, cid, author_url=author)
                self.assertEqual(timed_out["error_code"], "http_422")
                self.assertEqual(timed_out["authors"][0]["last_completed_end"], unfinished)
                provider.error = None
                resumed = scheduler.poll(LOCAL_OWNER, cid, author_url=author)
                self.assertEqual(resumed["coverage"], "provider_window")
                self.assertEqual(resumed["counts"]["replayed"], 1)
