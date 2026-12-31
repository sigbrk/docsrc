"""End-to-end workbench checks against an isolated installation, without providers."""
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from playwright.sync_api import sync_playwright, expect

from docsrc.connectors.base import ScheduleDefinition
from docsrc.connectors.scheduler import Scheduler
from docsrc.core import server_transfer,source_directory
from docsrc.core.collection_split import preview
from docsrc.core.commands import LOCAL_OWNER
from docsrc.core.installation import initialize, open_installation
from docsrc.core.library import Library
from docsrc.core.models import AdmissionPolicy
from docsrc.core.staging import Staging
from test_service import envelope
from test_staging import command, packet


def check_dialog_rows(page):
    dialog = page.locator("#desk-dialog")
    for width in (375, 1280):
        page.set_viewport_size({"width":width,"height":850})
        assert dialog.evaluate("""dialog => {
          const close=dialog.querySelector(".dialog-close").getBoundingClientRect();
          const rows=dialog.querySelectorAll(".shortcut-line");
          return rows.length>1 && [...rows].every(row=>{
            const rect=row.getBoundingClientRect();
            return rect.top>=close.bottom && Math.abs(rect.right-close.right)<1;
          });
        }""")


def check_original(page, path):
    before = page.url
    with page.context.expect_page(timeout=5000) as opened:
        page.keyboard.press("o")
    tab = opened.value
    expect(tab).to_have_url("https://reader.example.org/"+path)
    assert tab.evaluate("window.opener===null && !document.referrer")
    tab.close()
    expect(page).to_have_url(before)


def check_column_alignment(table):
    # Compare the actual label starts, including button and badge padding.
    offsets = table.evaluate("""grid => {
      const left = node => {
        const range = document.createRange();
        range.selectNodeContents(node.firstChild);
        return range.getBoundingClientRect().left;
      };
      const values = grid.tBodies[0].rows[0].cells;
      return [...grid.querySelectorAll("th .table-sort")].map(button => {
        const cell = values[button.closest("th").cellIndex];
        return left(cell.querySelector("button,.state-pill") || cell) - left(button);
      });
    }""")
    assert offsets and all(abs(offset) <= 1 for offset in offsets), offsets


def check(page):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(6000)
    find = page.locator
    nav = lambda page_id: find(f'#dashboard-nav [data-panel="{page_id}-page"]').click()
    press = page.keyboard.press
    expect(find("html")).to_have_attribute("data-terminal-palette", "hackerman")
    find("#activity").click()
    expect(find("#desk-content")).to_contain_text("Pending deliveries 0")
    press("Escape")
    press("?")
    expect(find("#desk-content")).to_contain_text("Undo latest available action")
    expect(find(".shortcut-line").filter(has_text="Set aside in Staging").locator("kbd")).to_have_text("d")
    expect(find(".shortcut-line").filter(has_text="Open original").locator("kbd")).to_have_text("o")
    check_dialog_rows(page)
    press("Escape")
    nav("staging")
    row = find("#staging-page .desk-row")
    heading = find("#results .current-item h3").first
    expect(row).to_have_count(25)
    expect(heading).to_have_text("Entry 34")
    check_original(page,"post/34")
    toolbar = find("#staging-page .desk-bar")
    toggle = toolbar.locator("button").last
    expect(toggle).to_have_accessible_name("Enter fullscreen")
    right = toggle.evaluate("el=>el.getBoundingClientRect().right")
    toggle.click()
    expect(toggle).to_have_accessible_name("Exit fullscreen")
    assert toggle.evaluate("el=>el.getBoundingClientRect().right")==right
    expect(toolbar).not_to_contain_text("Back")
    toggle.click()
    expect(toggle).to_have_accessible_name("Enter fullscreen")
    expect(row.first.locator("strong")).to_have_css("font-weight", "400")
    expect(row.nth(1).locator("strong")).to_have_css("font-weight", "600")
    row.nth(2).click(position={"x": 3, "y": 3})
    expect(heading).to_have_text("Entry 32")
    row.first.click(position={"x": 3, "y": 3})
    expect(heading).to_have_text("Entry 34")
    press("ArrowDown")
    expect(heading).to_have_text("Entry 33")
    # Unlinked documents and invalid locators must not open embedded links.
    assert page.evaluate("""() => {
      const item=document.querySelector("#results .current-item").documentItem;
      const input=item.input;
      try {
        return [null,"javascript:alert(1)","file:///notes","https://user:pass@reader.example.org/"].every(locator=>{
          item.input={locator};
          return document.body.dispatchEvent(new KeyboardEvent("keydown",{key:"o",bubbles:true,cancelable:true}));
        });
      } finally {item.input=input;}
    }""")
    expect(row.nth(1).locator("strong")).to_have_css("font-weight", "400")
    press("ArrowUp")
    expect(heading).to_have_text("Entry 34")
    press("x")
    expect(find("#bulk")).to_be_visible()
    press("x")
    expect(find("#bulk")).to_be_hidden()
    press("Enter")
    expect(find("#staging-page")).to_have_attribute("data-reading", "focus")
    expect(toggle).to_be_focused()
    # Prefer the focal post over a quoted post, reply, or secondary output.
    page.evaluate("""() => {
      document.querySelector("#results .current-item").documentItem.tweet_preview={
        url:"https://reader.example.org/focal", quote:{url:"https://reader.example.org/quote"}
      };
    }""")
    check_original(page,"focal")
    page.evaluate('delete document.querySelector("#results .current-item").documentItem.tweet_preview')
    reader = find("#results")
    reader.evaluate("el=>{el.scrollTop=180}")
    nav("overview")
    nav("staging")
    expect(reader).not_to_have_attribute("aria-busy","true")
    expect(find("#staging-page")).to_have_attribute("data-reading","focus")
    expect(heading).to_have_text("Entry 34")
    expect(reader).to_have_js_property("scrollTop",180)
    press("Escape")
    expect(find("#staging-page")).to_have_attribute("data-reading","split")
    press("/")
    expect(find("#stage-keyword")).to_be_focused()
    page.keyboard.type("jsfucdo")
    expect(find("#stage-keyword")).to_have_value("jsfucdo")
    expect(find("#site-navigation")).to_be_hidden()
    expect(heading).to_have_text("Entry 34")
    press("Escape")
    aside = find("#results .current-item footer").get_by_role("button",name="Set aside",exact=True)
    expect(aside).to_have_attribute("aria-keyshortcuts","d")
    expect(aside.locator("kbd")).to_be_visible()
    # Browser shortcuts and key repeat must never act on a new item.
    assert page.evaluate("""() => ["d","o"].every(key=>["ctrlKey","metaKey","altKey","shiftKey","repeat"].every(flag=>
      document.body.dispatchEvent(new KeyboardEvent("keydown",
        {key,bubbles:true,cancelable:true,[flag]:true}))))""")
    press("?")
    press("d")
    expect(find("#desk-dialog")).to_be_visible()
    press("Escape")
    count = find("#undo-count")
    history = find("#undo-actions .undo-action")
    expect(find("#undo-home #undo-latest")).to_be_disabled()
    top = toolbar.bounding_box()
    # Hold the first acknowledgement. The reader can move again, and
    # returning receipts in reverse order must leave Undo in input order.
    page.evaluate("""() => {
        const review = reviewAction;
        const hold = new Promise(resolve=>window.releaseFirst=resolve);
        reviewAction = async (...args)=>{
            reviewAction=review;
            const result=await review(...args);
            await hold;
            return result;
        };
    }""")
    for title in ["Entry 33","Entry 32","Entry 31"]:
        press("d")
        expect(heading).to_have_text(title)
        expect(find("#notification-dock")).to_be_hidden()
    expect(count).to_have_text("2")
    page.evaluate("releaseFirst()")
    expect(count).to_have_text("3")
    assert toolbar.bounding_box() == top
    expect(find("#undo-dialog")).to_be_hidden()
    count.click()
    expect(history.locator("strong")).to_have_text(["Entry 32","Entry 33","Entry 34"])
    expect(history.first).to_contain_text("Fixture Author")
    expect(history.first.locator("small").last).to_contain_text("expires in")
    history.nth(1).get_by_role("button",name="Undo").click()
    expect(find("#undo-dialog")).to_be_hidden()
    expect(heading).to_have_text("Entry 33")
    expect(count).to_have_text("2")
    # A slower earlier Undo must not reclaim the reader on completion.
    page.evaluate("""() => {
        const execute = executePendingAction;
        const hold = new Promise(resolve=>window.releaseUndo=resolve);
        executePendingAction = async job=>{
            executePendingAction=execute;
            await hold;
            await execute(job);
        };
    }""")
    press("u")
    press("u")
    expect(heading).to_have_text("Entry 34")
    page.evaluate("releaseUndo()")
    expect(row.filter(has_text="Entry 32")).to_have_count(1)
    expect(heading).to_have_text("Entry 34")
    expect(history).to_have_count(0)
    expect(count).to_be_disabled()
    expect(find("#notification-dock")).to_be_hidden()
    # Save keeps the link available in Activity, out of the reading pane.
    # Restoration changes the server sort key. Save advances by position.
    selected = find('#staging-page .desk-row[aria-current="true"]')
    next_title = selected.locator("xpath=following-sibling::*[1]").locator(".open-item strong").inner_text()
    press("s")
    expect(heading).to_have_text(next_title)
    expect(find("#routine-status")).to_contain_text("Saved")
    expect(find("#notification-dock")).to_be_hidden()
    find("#staging-page .desk-list").evaluate("list=>list.scrollTop=list.scrollHeight")
    expect(row).to_have_count(29)
    row.last.locator("button").click()
    expect(heading).to_have_text("Entry 05")
    nav("library")
    library = find("#library-page .desk-row")
    expect(library).to_have_count(6)
    master = find("#library-select-page")
    heading_actions = find("#library-page .reader-heading")
    expect(heading_actions.get_by_role("button", name="Select", exact=True)).to_have_count(0)
    expect(master).to_be_visible()
    expect(find("#library-bulk")).to_be_hidden()
    assert master.evaluate("box=>!!box.closest('.desk-list')")
    library.first.get_by_role("checkbox").check()
    assert master.evaluate("box=>box.indeterminate")
    master.check()
    expect(find("#library-selected-count")).to_have_text("6 selected")
    find("#library-clear-selection").click()
    expect(master).not_to_be_checked()
    expect(find("#library-bulk")).to_be_hidden()
    expect(library.first.locator("strong")).to_have_css("font-weight", "400")
    expect(library.nth(2).locator("strong")).to_have_css("font-weight", "600")
    library.nth(1).click(position={"x": 3, "y": 3})
    expect(library.nth(1)).to_have_attribute("aria-current", "true")
    library.first.get_by_role("checkbox").check()
    expect(library.nth(1)).to_have_attribute("aria-current", "true")
    library.first.get_by_role("checkbox").uncheck()
    nav("staging")
    expect(heading).to_have_text("Entry 05")
    nav("library")
    search = find("#library-keyword")
    search.fill('author:"Fixture Author" indexed:false')
    search.press("Enter")
    expect(find("#library-match-count")).to_contain_text("6 matching")
    expect(find("#library-facets")).to_contain_text("Fixture Author")
    expect(page).to_have_url(re.compile(r"library-query=[^&]*indexed%3Afalse"))
    find("#library-filter-toggle").click()
    find("#library-sort").select_option("title")
    expect(find("#library-page .desk-row").first).to_contain_text("Entry 00")
    expect(find("#library-filter-options")).to_be_visible()
    find("#library-filter-toggle").click()
    expect(find("#library-filter-options")).to_be_hidden()
    find("#library-page .reader-heading select").select_option("list")
    find("#library-page .desk-row").first.locator("button").click()
    expect(find("#library-page")).to_have_attribute("data-reading","focus")
    check_original(page,"post/0")
    expect(find("#undo-home #undo-count")).to_have_text("0")
    forward_status = find("#library-results .current-item .library-forward-status")
    forward_notice = find("#status")
    forward = find("#library-results .current-item").get_by_role("button",name="Forward",exact=True)
    requests = []
    page.route("**/library/forward",lambda route: requests.append(route))
    with page.expect_request("**/library/forward"):
        press("Shift+f")
    expect(forward_status).to_have_text("Forwarding…")
    expect(forward).to_have_attribute("aria-busy","true")
    forward.click()
    press("Shift+f")
    assert len(requests)==1
    requests[0].continue_()
    page.unroute("**/library/forward")
    expect(forward_status).to_have_text("Waiting for consumer")
    expect(forward).to_have_attribute("aria-busy","false")
    expect(forward_notice).to_have_text("1 held in Consumers → Waiting for consumer.")
    find("#dismiss-status").click()
    with page.expect_response(lambda response: response.url.endswith("/library/forward")) as repeated:
        forward.click()
    assert repeated.value.json()["waiting_for_consumer"] == 1
    expect(forward_notice).to_be_visible()
    expect(forward_notice).to_have_text("1 held in Consumers → Waiting for consumer.")
    find("#dismiss-status").click()
    expect(page.get_by_role("dialog",name="Forward to consumers")).to_be_hidden()
    press("d")
    expect(find("#undo-home #undo-count")).to_have_text("1")
    expect(find("#undo-home #undo-latest")).to_be_in_viewport(ratio=1)
    expect(find("#library-results .current-item h3")).to_have_text("Entry 01")
    press("u")
    expect(find("#library-results .current-item h3")).to_have_text("Entry 00")
    expect(find("#undo-home #undo-count")).to_have_text("0")
    press("b")
    expect(find(".current-item .library-bookmark")).to_have_attribute("aria-pressed","true")
    press("Escape")
    expect(find("#undo-home #undo-controls")).to_be_attached()
    find('#library-page [title="Save search"]').click()
    find("#desk-content input").fill("To index")
    find("#desk-content button.primary").click()
    nav("overview")
    # Leave browser search to Firefox, including on macOS.
    assert page.evaluate("""() => ["ctrlKey","metaKey"].every(modifier=>
        document.body.dispatchEvent(new KeyboardEvent("keydown",
            {key:"k",bubbles:true,cancelable:true,[modifier]:true})))""")
    expect(find("#site-navigation")).to_be_hidden()
    press("c")
    navigator = find("#site-navigation-list")
    expect(navigator).to_be_focused()
    choose_directory_row(page, "Saved views")
    press("l")
    expect(navigator).to_have_attribute("aria-label","Saved views")
    expect(navigator.get_by_role("option",selected=True)).to_have_text("To index")
    press("Enter")
    expect(find("#library-page")).to_be_visible()
    expect(find("#library-page .reader-heading select")).to_have_value("list")
    expect(find("#library-indexed")).to_have_value("false")
    expect(find("#library-sort")).to_have_value("title")
    find("#rail").click()
    assert find(".sidebar").bounding_box()["width"] <= 62
    find("#rail").click()
    nav("sources")
    directory = find(".directory-table")
    expect(directory.locator("tbody tr")).to_have_count(3)
    expect(directory.locator("tbody tr").first.locator("td button").first).to_have_css("color","rgb(156, 188, 215)")
    for width in (1280, 390):
        page.set_viewport_size({"width":width,"height":850})
        layout = directory.evaluate("""grid => {
          const textLeft = el => {
            const range = document.createRange();
            range.selectNodeContents(el.firstChild);
            return range.getBoundingClientRect().left;
          };
          return [...grid.querySelectorAll("th")].map((header,index) => {
            const button = header.querySelector("button");
            const offsets = Array.from(grid.querySelector("tbody").rows).flatMap(row => {
              const cell = row.cells[index];
              const controls = [...cell.querySelectorAll("button")];
              const firstOnLine = controls.filter((control,i) => !i ||
                control.getBoundingClientRect().top > controls[i-1].getBoundingClientRect().top+1);
              return (controls.length ? firstOnLine : [cell]).map(element => textLeft(element)-textLeft(button));
            });
            return {offsets,
                    extra:header.offsetWidth-button.offsetWidth};
          });
        }""")
        assert all(abs(offset) <= 1 for column in layout for offset in column["offsets"]), (width,layout)
        assert layout[3]["extra"] <= 18, (width,layout)
    page.set_viewport_size({"width":1280,"height":850})
    original = directory.locator("tbody td:first-child").all_text_contents()
    for title in ("Source","Priority","Platforms","Endpoints","Category"):
        header = directory.get_by_role("columnheader",name=title,exact=True)
        control = header.get_by_role("button")
        control.click()
        expect(header).to_have_attribute("aria-sort","descending")
        if title == "Source":
            assert directory.locator("tbody td:first-child").all_text_contents() == sorted(original,reverse=True)
        if title == "Priority":
            assert directory.locator("tbody td:nth-child(2)").all_text_contents() == ["High","Standard","Experimental"]
        control.click()
        expect(header).to_have_attribute("aria-sort","ascending")
        control.click()
        expect(directory.locator("th[aria-sort]")).to_have_count(0)
        assert directory.locator("tbody td:first-child").all_text_contents() == original
    nav("connectors")
    page.get_by_role("tab",name="X / Twitter").click()
    group = find(".connector-group:visible")
    expect(group.locator(".monitor-table tbody tr")).to_have_count(3)
    check_column_alignment(group.locator(".monitor-table table"))
    group.get_by_role("button",name="Columns",exact=True).click()
    check_dialog_rows(page)
    press("Escape")
    tier = group.get_by_role("columnheader",name="Tier",exact=True).get_by_role("button")
    column = tier.evaluate("el => el.closest('th').cellIndex + 1")
    tiers = group.locator(f".monitor-table tbody td:nth-child({column})")
    original = tiers.all_text_contents()
    tier.click()
    assert tiers.all_text_contents() == ["high","standard","low"]
    page.evaluate("renderConnectors(connectorItems,true)")
    assert tiers.all_text_contents() == ["high","standard","low"]
    tier.click()
    assert tiers.all_text_contents() == ["low","standard","high"]
    tier.click()
    assert tiers.all_text_contents() == original
    group.locator(".monitor-table th").get_by_text("Source",exact=True).click()
    group.locator(".monitor-table th").get_by_text("Status",exact=True).click(modifiers=["Shift"])
    expect(group.locator(".monitor-table thead")).to_contain_text("↓2")
    group.locator("tbody input").first.check()
    group.get_by_text("Pause selected",exact=True).click()
    expect(find("#routine-status")).to_contain_text("saved")
    assert page.evaluate("connectorItems[0].authors.filter(a=>!a.enabled).length") == 1
    finder = find("#connector-source-finder")
    finder.fill("connector:x status:paused")
    expect(find("#connector-source-options [role=option]")).to_have_count(3)
    finder.press("Enter")
    expect(group.locator(".author-filter-bar button[aria-pressed=true]")).to_contain_text("Paused")
    tabs = group.locator(".provider-tabs")
    page.evaluate("window.scrollTo(0,0)")
    top = tabs.bounding_box()["y"]
    for name in ("telemetry","details","sources","telemetry"):
        group.locator(f'[data-provider-view="{name}"]').click()
        expect(group.locator(".connector-header-card p").filter(has_text="watched")).to_be_visible()
        assert abs(tabs.bounding_box()["y"]-top) < 1
    expect(group.locator(".connector-live-polls")).to_be_visible()
    expect(group.locator(".connector-poll-status")).to_be_visible()
    expect(group.locator(".connector-collection-metrics").first).to_be_visible()
    expect(page).to_have_url(re.compile("section=telemetry"))
    page.reload()
    expect(group.locator(".connector-poll-status")).to_be_visible()
    group.locator('[data-provider-view="sources"]').click()
    first = group.locator(".monitor-table tbody button").first
    panel = group.locator("dialog.source-inspector")
    url = page.url
    assert page.evaluate("""() => [
        watchSiteUrl("twitter",{author_url:"https://x.com/Fixture"}),
        watchSiteUrl("reddit",{author_url:"https://www.reddit.com/user/fixture"}),
        watchSiteUrl("youtube",{channel_id:"UCfixture"}),
        watchSiteUrl("rss",{endpoint:"https://fixture.example.org/feed.xml"}),
        watchSiteUrl("substack",{endpoint:"https://fixture.substack.com/feed"})
    ]""")==["https://x.com/Fixture","https://www.reddit.com/user/fixture",
        "https://www.youtube.com/channel/UCfixture","https://fixture.example.org/","https://fixture.substack.com/"]
    for close in ("keyboard", "button", "backdrop"):
        first.click()
        expect(panel).to_be_visible()
        expect(group.locator(".watched-author:visible")).to_have_count(1)
        sites=panel.locator("a.watch-site")
        expect(sites.first).to_be_visible()
        for site in sites.all():
            expect(site).to_have_attribute("href",first.get_attribute("title"))
            expect(site).to_have_attribute("target","_blank")
            expect(site).to_have_attribute("rel","noopener noreferrer")
        assert page.url == url
        if close == "keyboard":
            page.set_viewport_size({"width":390,"height":620})
            assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth")
            panel.evaluate("el=>el.scrollTop=100")
            before = panel.evaluate("el=>el.scrollTop")
            assert before > 0
            page.evaluate("renderConnectors(connectorItems,true)")
            expect(panel).to_be_visible()
            assert panel.evaluate("el=>el.scrollTop") == before
            press("Escape")
        elif close == "button":
            panel.get_by_role("button",name="Close",exact=True).click()
        else:
            page.mouse.click(3,3)
        expect(panel).to_have_count(0)
        expect(first).to_be_focused()
        expect(group.locator(".monitor-table")).to_be_visible()
        page.set_viewport_size({"width":1280,"height":850})
    first.click()
    panel.get_by_role("button",name="Edit",exact=True).click()
    expect(panel.locator(".connector-inline-editor")).to_be_visible()
    press("Escape")
    expect(panel).to_have_count(0)
    group.get_by_role("button",name=re.compile("Resume edit")).click()
    panel.get_by_role("button",name="Cancel",exact=True).click()
    expect(panel.locator(".connector-inline-editor")).to_have_count(0)
    press("Escape")
    expect(panel).to_have_count(0)
    expect(group.locator(".resume-source")).to_have_count(0)
    page.reload()
    expect(group.locator(".monitor-table")).to_be_visible()
    nav("index")
    find("#index-tab-review").click()
    expect(find("#semantic-review-documents")).to_contain_text("No documents")
    for width in (320,390,835,1120,1280):
        page.set_viewport_size({"width":width,"height":850})
        layout = page.evaluate("""() => {
          const approve = field("semantic-review-approve-reindex");
          approve.hidden = false;
          const result = {
            tabs: new Set([...document.querySelectorAll("[data-index-tab]")].map(b=>b.offsetTop)).size,
            search: field("semantic-review-query").offsetWidth,
            overflow: document.documentElement.scrollWidth - window.innerWidth,
          };
          approve.hidden = true;
          return result;
        }""")
        assert layout["tabs"] == 1 and layout["search"] >= 150 and layout["overflow"] <= 1, (width,layout)
    find("#index-tab-taxonomy").click()
    expect(find("#index-topics")).to_contain_text("No matching topics")
    page.evaluate("""() => {
        indexTopics=Array.from({length:105},(_,i)=>({id:String(i),path:"topic-"+i,
          label:"Topic "+i,description:"Example",aliases:[],provisional:false,
          direct_sources:i,pending_sources:105-i}));
        const root=indexTopics[0];
        indexTopics.push(
          {...root,id:"a",path:"topic-0/bonds",description:"Operator-defined topic: topic-0/bonds"},
          {...root,id:"b",path:"topic-0/bonds/treasuries",aliases:["UST"],provisional:true,direct_sources:111},
          {...root,id:"c",path:"topic-0/stocks",description:"Company shares"},
          {...root,id:"d",path:"topic-1/bonds",description:"Operator-defined topic: sovereign debt"});
        renderIndexTopics();
    }""")
    topics = find("#index-topics")
    expect(topics.locator("tbody tr")).to_have_count(109)
    expect(find("#taxonomy-count")).to_have_text("109 topics")
    expect(topics.locator(".tree-label").nth(1)).to_have_text("bonds")
    expect(topics.locator(".tree-guide.forks")).to_have_count(1)
    expect(topics.locator(".tree-guide.continues")).to_have_count(1)
    expect(topics).to_contain_text("Company shares")
    expect(topics).to_contain_text("Operator-defined topic: sovereign debt")
    for width in (390,1280):
        page.set_viewport_size({"width":width,"height":850})
        expect(find("#index-tab-taxonomy")).to_be_in_viewport(ratio=0.99)
        check_column_alignment(topics.locator("table"))
    topics.get_by_role("button",name="Edit topic topic-0/bonds",exact=True).click()
    editor = find("#taxonomy-editor")
    expect(editor.get_by_label("Tag path",exact=True)).to_have_value("topic-0/bonds")
    editor.get_by_role("button",name="Cancel").click()
    assigned = topics.get_by_role("button",name="Assigned",exact=True)
    assigned.click()
    expect(topics.locator("tbody tr").first).to_have_attribute("data-topic-id","104")
    # The highest count belongs to a grandchild. It stays with its parent.
    expect(topics.locator('[data-topic-id="a"] + tr')).to_have_attribute("data-topic-id","b")
    assert topics.locator("th").evaluate_all("cells=>cells.every(th=>th.scrollWidth<=th.clientWidth)")
    assigned.click()
    assigned.click()
    expect(topics.locator("tbody tr").first).to_have_attribute("data-topic-id","0")
    find("#index-topic-filter").fill("UST")
    expect(find("#taxonomy-count")).to_have_text("1 of 109 topics")
    expect(topics.locator(".tree-context")).to_have_text(["topic-0","bonds"])
    expect(topics.locator(".tag-edit-link")).to_have_text(["treasuries"])
    find("#index-topic-filter").fill("")
    find("#taxonomy-filter").select_option("provisional")
    expect(topics.locator(".tag-edit-link")).to_have_text(["treasuries"])
    find("#taxonomy-filter").select_option("all")
    expect(topics.locator("tbody tr")).to_have_count(109)
    nav("staging")
    page.set_viewport_size({"width":390,"height":844})
    expect(find("#staging-page")).to_have_attribute("data-reading","list")
    expect(row.first.locator("strong")).to_have_css("font-weight", "400")
    expect(row.nth(3).locator("strong")).to_have_css("font-weight", "600")
    assert page.evaluate("""document.body.dispatchEvent(new KeyboardEvent("keydown",
      {key:"d",bubbles:true,cancelable:true}))""")
    row.nth(3).locator("button").click()
    expect(find("#staging-page")).to_have_attribute("data-reading","focus")
    expect(find("#results .current-item footer").get_by_text("Save",exact=True)).to_be_in_viewport()
    expect(find("#dashboard-shortcuts")).to_be_hidden()
    title = heading.inner_text()
    for width in (390, 320):
        page.set_viewport_size({"width":width,"height":844})
        before = toolbar.bounding_box()
        press("d")
        expect(count).to_have_text("1")
        assert toolbar.bounding_box()==before and before["height"]<60
        expect(count).to_be_in_viewport()
        assert toolbar.locator(".reader-count").evaluate("n=>n.scrollWidth<=n.clientWidth")
        count.click()
        expect(history.first.locator("strong")).to_have_text(title)
        assert find("#undo-dialog").evaluate("el=>el.scrollWidth<=el.clientWidth")
        press("Escape")
        find("#undo-latest").click()
        expect(heading).to_have_text(title)
        expect(find("#notification-dock")).to_be_hidden()
    expect(find("#results .current-item footer")).to_have_js_property("inert",False)
    # The reader already advanced when a failed move is reported. The
    # failure must remain visible and the original document must survive.
    page.evaluate("""() => {
        reviewAction=async()=>{throw Error("Fixture request failure")};
    }""")
    press("d")
    expect(find("#notice.error")).to_contain_text("Fixture request failure")
    expect(count).to_have_text("0")
    find("#dismiss-status").click()
    expect(find("#notification-dock")).to_be_hidden()
    expect(toolbar).not_to_contain_text("Back")
    toolbar.get_by_role("button",name="Exit fullscreen").click()
    expect(row.filter(has_text=title)).to_have_count(1)
    expect(row.first).to_be_visible()
    expect(row.nth(3).locator("strong")).to_have_css("font-weight", "400")
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    assert not errors, errors


def check_queue_ranges(page, origin):
    for name, prefix in (("staging", "stage"), ("library", "library")):
        page.goto(f"{origin}/#collection=reference&page={name}-page")
        root = page.locator(f"#{name}-page")
        layout = root.locator(".reader-heading select")
        rows = root.locator(".desk-row .reader-checkbox")
        cards = root.locator(f".{prefix}-select input")
        count = root.locator("#bulk strong" if prefix == "stage" else "#library-selected-count")
        clear = root.locator(f"#{prefix}-clear-selection")
        for mode in ("split", "list", "feed"):
            layout.select_option(mode)
            boxes = cards if mode == "feed" else rows
            boxes.nth(3).click()
            boxes.first.click(modifiers=["Shift"])
            expect(count).to_have_text("4 selected")
            expect(root.locator(f".{prefix}-select input:checked")).to_have_count(4)
            expect(root.locator(".desk-row .reader-checkbox:checked")).to_have_count(4)
            boxes.nth(1).click()
            boxes.nth(3).click(modifiers=["Shift"])
            expect(count).to_have_text("1 selected")
            expect(boxes.first).to_be_checked()
            clear.click()
            boxes.nth(4).click(modifiers=["Shift"])
            expect(count).to_have_text("1 selected")
            clear.click()


def check_queue_search(page, origin):
    for name, prefix in (("staging", "stage"), ("library", "library")):
        page.set_viewport_size({"width": 1280, "height": 850})
        page.goto(f"{origin}/#collection=reference&page={name}-page")
        root = page.locator(f"#{name}-page")
        search = root.get_by_role("combobox", name=f"Search {name}", exact=True)
        facets = root.locator(f"#{prefix}-facets")
        clear = root.locator(f"#{prefix}-clear-filters")
        token = "sort:captured-newest"
        search.fill(token)
        search.press("Enter")
        expect(facets).to_contain_text(token)
        expect(root.locator(f"#{prefix}-sort")).to_have_value("captured-newest")
        expect(clear).to_be_visible()
        chips, field = facets.bounding_box(), search.bounding_box()
        assert chips["x"] + chips["width"] <= field["x"] and abs(chips["y"] - field["y"]) < 1, name
        tools = root.locator(".queue-tools")
        expect(tools.locator(f"#{prefix}-match-count")).to_contain_text("matching")
        assert tools.bounding_box()["y"] >= field["y"] + field["height"]
        search.press("Backspace")
        expect(search).to_have_value(token)
        search.press("Escape")
        expect(search).to_have_value("")
        page.set_viewport_size({"width": 320, "height": 760})
        chips = facets.bounding_box()
        assert chips["y"] + chips["height"] <= search.bounding_box()["y"], name
        assert root.locator(".queue-search").evaluate("row => row.scrollWidth <= row.clientWidth")
        clear.click()
        expect(facets).to_be_hidden()
        expect(clear).to_be_hidden()
        expect(root.locator(f"#{prefix}-sort")).not_to_have_value("captured-newest")


def check_reader_swipes(page, origin):
    session = page.context.new_cdp_session(page)
    for name, selector, tab in (("staging", "#results", "stage=inbox"), ("library", "#library-results", "library=sources")):
        page.goto(f"{origin}/#collection=reference&page={name}-page&{tab}")
        root = page.locator(f"#{name}-page")
        root.locator(".desk-row .open-item").first.click()
        panel = root.locator(selector)
        expect(root).to_have_attribute("data-reading", "focus")
        count = root.locator(".reader-count")
        expect(count).to_have_text(re.compile(r"^1 / "))
        for step, index in ((1, 2), (-1, 1)):
            panel.evaluate("(el, step) => el.scrollTop = step > 0 ? el.scrollHeight : 0", step)
            box = panel.bounding_box()
            for n in range(7):
                point = {"x": box["x"] + 6, "y": box["y"] + box["height"]/2 + step*(3-n)*20}
                session.send("Input.dispatchTouchEvent", {
                    "type": "touchStart" if n == 0 else "touchMove", "touchPoints": [point]})
            session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            expect(count).to_have_text(re.compile(f"^{index} / "))
            expect(panel).to_have_js_property("scrollTop", 0)
        page.keyboard.press("Escape")


def check_library_selection(page, origin):
    page.goto(origin)
    find = page.locator
    find('#dashboard-nav [data-panel="library-page"]').click()
    layout = find("#library-page .reader-heading select")
    selection = find("#library-selection")
    for mode in ("list", "feed"):
        layout.select_option(mode)
        expect(selection).to_be_visible()
        target = "#library-results" if mode == "feed" else ".reader-rows"
        assert selection.evaluate("(el,target)=>el.nextElementSibling.matches(target)", target)

    for width in (1280,390):
        page.set_viewport_size({"width":width,"height":680})
        card=find("#library-results .library-card").nth(3)
        card.get_by_role("button",name="Delete",exact=True).click()
        expect(card).to_be_hidden()
        expect(find("#undo-latest")).to_be_enabled()
        expect(find("#undo-latest")).to_be_in_viewport(ratio=1)
        expect(find("#undo-count")).to_be_in_viewport(ratio=1)
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        find("#undo-latest").click()
        expect(card).to_be_visible()
        expect(find("#undo-count")).to_have_text("0")
    page.set_viewport_size({"width":1280,"height":850})
    for mode in ("list","split","feed"):
        layout.select_option(mode)
        expect(find("#library-page")).to_have_attribute("data-reading",mode)
        expect(find("#undo-home #undo-controls")).to_be_attached()
    find("#library-select-page").check()
    find("#library-delete-selected").click()
    expect(find("#undo-home #undo-count")).to_have_text("1")
    expect(find("#undo-home #undo-latest")).to_be_in_viewport(ratio=1)
    page.reload()
    expect(find("#undo-home #undo-count")).to_have_text("1")
    expect(find("#library-results .library-card:visible")).to_have_count(0)
    page.keyboard.press("u")
    expect(find("#undo-count")).to_have_text("0")
    expect(find("#library-results .library-card:visible")).to_have_count(5)
    find('[data-library-tab="tags"]').click()
    search = find("#library-tag-search")
    master = page.get_by_role("checkbox", name="Select matching tag branches", exact=True)
    root, match, sibling = [page.get_by_role("checkbox", name="Select branch "+path, exact=True)
                           for path in ("fixture", "fixture/europe", "fixture/asia")]
    expect(match).to_be_visible()
    branches = find('#library-tag-tree [data-tag-branch^="fixture/"]')
    branches.first.click()
    branches.last.click(modifiers=["Shift"])
    expect(find("#library-tag-selected-count")).to_contain_text("3 branches selected")
    expect(root).not_to_be_checked()
    find("#library-clear-tags").click()
    search.fill("europe")
    master.check()
    expect(match).to_be_checked()
    assert root.evaluate("box=>box.indeterminate")
    search.fill("")
    expect(sibling).not_to_be_checked()
    expect(find("#library-tag-selected-count")).to_contain_text("1 branch selected")
    find("#library-clear-tags").click()
    expect(master).not_to_be_checked()
    expect(match).not_to_be_checked()


def check_reader_tab_headers(page):
    for width in (1280, 850, 390):
        page.set_viewport_size({"width":width,"height":850})
        for page_id,tab_selector in (("library","[data-library-tab]"),("staging","[data-stage-view]")):
            page.evaluate("(id) => showPage(id+'-page')",page_id)
            section=page.locator(f"#{page_id}-page")
            header=section.locator(".reader-heading")
            tabs=header.locator(tab_selector)
            if page_id=="library":
                assert tabs.all_text_contents()==["Documents","Bookmarks","Notes","Tags","Withdrawn"]
            page.evaluate("window.scrollTo(0,0)")
            original=header.bounding_box()
            positions=[tab.bounding_box() for tab in tabs.all()]
            for tab in tabs.all():
                tab.click()
                expect(tab).to_have_attribute("aria-pressed","true")
                # Measure at the top after the new view has finished loading.
                page.wait_for_function("() => !libraryLoading && !stageListBusy")
                page.evaluate("window.scrollTo(0,0)")
                current=header.bounding_box()
                assert current==original,(width,page_id,tab.inner_text(),current,original)
                assert [item.bounding_box() for item in tabs.all()]==positions


def check_library_refresh(page, browser, origin):
    page.goto(origin+"/#collection=reference&page=library-page&library=sources")
    rows=page.locator("#library-page .desk-row")
    read=rows.get_by_role("button",name="Read Entry 02")
    read.click()
    active=page.locator("#library-results .current-item")
    expect(active.locator("h3").first).to_have_text("Entry 02")
    card=active.element_handle()
    before=rows.count()

    writer=browser.new_page()
    try:
        writer.goto(origin)
        expect(writer.locator("#dashboard-nav")).to_be_visible()
        arrival=envelope("Live Library arrival")
        arrival["context"]["user_note"]+="\n\n- **First**\n- Second\n\nLast paragraph"
        arrival["items"][0]["metadata"]={"title":"Live Library arrival"}
        writer.evaluate("(capture) => call('/api/v2/captures',capture)",arrival)
    finally:
        writer.close()
    page.bring_to_front()
    expect(rows).to_have_count(before+1)
    assert active.evaluate("(el,previous) => el===previous",card)
    expect(read).to_be_focused()

    entry=rows.filter(has_text="Entry 04")
    author=entry.get_by_role("link",name="Filter by author Fixture Author")
    date=entry.get_by_role("link",name="Filter by date 2020-01-02")
    page.mouse.move(0,0)
    for link in (author,date):
        expect(link).to_have_css("text-decoration-line","none")
        expect(link).to_have_css("color","rgb(156, 188, 215)")
    entry.get_by_role("button",name="Read Entry 04").press("Tab")
    expect(author).to_be_focused()
    expect(author).to_have_css("outline-style","solid")
    author.click()
    expect(rows).to_have_count(before)
    expect(page).to_have_url(re.compile(r"library-author=Fixture\+Author"))
    page.go_back(wait_until="commit")
    expect(rows).to_have_count(before+1)
    date.click()
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Entry 04")

    page.goto(origin+"/#collection=reference&page=library-page&library=sources")
    page.locator('[data-library-tab="notes"]').click()
    expect(page).to_have_url(re.compile("library=notes"))
    rows.get_by_role("button",name="Read Live Library arrival").click()
    note=page.locator("#library-results .current-item .library-note")
    expect(note).to_contain_text("Private review note <script>never()</script>")
    expect(note.locator("script")).to_have_count(0)
    expect(note.locator("ul > li")).to_have_text(["First","Second"])
    expect(note.locator("li strong")).to_have_text("First")
    expect(note.locator(".rendered-markdown > p").last).to_have_text("Last paragraph")
    page.reload()
    expect(page.locator('[data-library-tab="notes"]')).to_have_attribute("aria-pressed","true")


def check_staging_refresh(page, browser, origin):
    page.goto(origin+"/#collection=reference&page=staging-page&stage=inbox")
    stage=page.locator("#staging-page")
    rows=stage.locator(".desk-row")
    read=rows.nth(8).get_by_role("button",name=re.compile("Read "))
    read.click()
    active=stage.locator("#results .current-item")
    candidate=active.get_attribute("data-candidate")
    card=active.element_handle()
    button=read.element_handle()
    counter=page.locator("#staging-nav-count")
    expect(counter).to_have_text(re.compile(r"\d+"))
    before=int(counter.inner_text())
    scroll_list=stage.locator(".desk-list")
    scroll_list.evaluate("list=>list.scrollTop=180")
    offset=read.evaluate("button=>button.getBoundingClientRect().top-button.closest('.desk-list').getBoundingClientRect().top")
    assert scroll_list.evaluate("list=>list.scrollTop")>0
    writer=browser.new_page()
    try:
        writer.goto(origin+"/#collection=reference&page=overview-page")
        expect(writer.locator("#dashboard-nav")).to_be_visible()
        arrived=writer.evaluate("""async capture => {
            await call("/api/v2/captures",capture);
            return (await call("/api/v2/staging?limit=1")).items[0].candidate_id;
        }""",envelope("Live Staging arrival",handling="stage"))
    finally:
        writer.close()
    page.bring_to_front()
    expect(counter).to_have_text(str(before+1),timeout=10000)
    new_card=stage.locator(f'#results [data-candidate="{arrived}"]')
    expect(new_card).to_have_count(1,timeout=10000)
    assert arrived!=candidate
    expect(active).to_have_attribute("data-candidate",candidate)
    assert active.evaluate("(el,original)=>el===original",card)
    assert button.evaluate("el=>el===document.activeElement")
    assert abs(button.evaluate("el=>el.getBoundingClientRect().top-el.closest('.desk-list').getBoundingClientRect().top")-offset)<2


def choose_directory_row(page, label):
    options = page.locator("#site-navigation-list [role=option]")
    names = options.locator(":scope > div > span")
    expect(names.filter(has_text=re.compile("^"+re.escape(label)+"$"))).to_be_visible()
    index = names.all_text_contents().index(label)
    page.keyboard.press("Home")
    for _ in range(index):
        page.keyboard.press("j")
    expect(options.nth(index)).to_have_attribute("aria-selected","true")


def check_site_navigation(page, origin):
    page.goto(origin+"/#collection=reference&page=overview-page")
    navigate = page.locator("#site-navigator")
    directory = page.locator("#site-navigation-list")
    popup = page.locator("#site-navigation")
    query = popup.get_by_role("combobox",name="Find a destination")
    press = page.keyboard.press
    navigate.click()
    expect(directory).to_have_attribute("aria-label","reference")
    expect(directory.get_by_role("option",selected=True)).to_contain_text("Overview")
    initial = popup.bounding_box()
    choose_directory_row(page,"Library")
    expect(popup.locator(".directory-preview")).to_contain_text("Bookmarks")
    press("ArrowRight")
    expect(directory).to_have_attribute("aria-label","Library")
    assert popup.bounding_box()==initial
    press("ArrowLeft")
    expect(directory.get_by_role("option",selected=True)).to_contain_text("Library")
    press("l")
    choose_directory_row(page,"Tags")
    press("Enter")
    expect(page.locator("#library-tag-browser")).to_be_visible()
    expect(page).to_have_url(re.compile(r"library=tags"))
    press("c")
    choose_directory_row(page,"Operations")
    press("l")
    choose_directory_row(page,"Connector errors")
    press("Enter")
    expect(page.locator("#http-response-errors")).to_be_focused()
    press("c")
    choose_directory_row(page,"Sources")
    press("l")
    choose_directory_row(page,"Source records")
    press("l")
    first = directory.get_by_role("option").first
    expect(first).to_be_visible()
    name = first.locator("div > span").inner_text()
    press("Enter")
    expect(page.get_by_role("dialog",name=name+" source details")).to_be_visible()
    press("Escape")

    press("c")
    choose_directory_row(page,"Sources")
    press("f")
    expect(query).to_be_focused()
    query.fill("conn x fixt0")
    hit = directory.get_by_role("option",selected=True)
    expect(hit).to_contain_text(re.compile(r"@fixture0",re.IGNORECASE))
    expect(hit).to_contain_text("Connectors / X / Twitter")
    assert popup.bounding_box()==initial
    press("Escape")
    expect(directory).to_be_focused()
    expect(directory.get_by_role("option",selected=True)).to_contain_text("Sources")
    press("f")
    query.fill("conn x fixt0")
    expect(directory.get_by_role("option",selected=True)).to_contain_text(re.compile(r"@fixture0",re.IGNORECASE))
    press("Enter")
    source = page.get_by_role("dialog",name="Source details",exact=True)
    expect(source).to_contain_text(re.compile(r"@fixture0",re.IGNORECASE))
    press("Escape")
    for width in (390,1280):
        page.set_viewport_size({"width":width,"height":850})
        if width==390:
            page.locator("#section-picker").click()
        navigate.click()
        dialog = page.get_by_role("dialog",name="Navigate")
        expect(directory).to_be_focused()
        assert dialog.evaluate("el => el.getBoundingClientRect().width < innerWidth && el.scrollWidth <= el.clientWidth")
        press("Escape")
        expect(navigate).to_be_focused()


def check_collection_management(page, origin):
    page.goto(origin+"/#collection=reference&page=settings-page&settings=Collections")
    table = page.locator("#collections-list")
    reference = table.get_by_role("row").filter(has_text="reference")
    expect(reference).to_contain_text("Active")
    expect(reference.get_by_role("button",name="Delete",exact=True)).to_be_disabled()
    ident = page.evaluate('() => call("/api/v2/collections",{display_name:"Empty fixture"}).then(r=>r.id)')
    page.reload()
    row = table.get_by_role("row").filter(has_text="Empty fixture")
    row.get_by_role("button",name="Rename",exact=True).click()
    rename = page.get_by_role("dialog",name="Rename collection")
    rename.get_by_role("textbox",name="Collection display name").fill("Fixture workspace")
    rename.get_by_role("button",name="Save name").click()
    row = table.get_by_role("row").filter(has_text="Fixture workspace")
    expect(row).to_be_visible()
    with page.expect_request("**/collections/"+ident+"/collection-split/preview"):
        row.get_by_role("button",name="Split",exact=True).click()
    expect(page.locator("#collection-split-source")).to_contain_text("Fixture workspace")
    page.keyboard.press("Escape")
    row.get_by_role("button",name="Open",exact=True).click()
    chip = page.locator("#current-collection")
    popup = page.get_by_role("dialog",name="Navigate")
    expect(chip).to_have_text("Fixture workspace")
    expect(page).to_have_url(re.compile(r"page=settings-page"))
    for name in ["reference","Fixture workspace"]:
        page.locator("body").press("Shift+C")
        expect(chip).to_have_text(name)
        expect(popup).to_be_hidden()
    chip.click()
    expect(chip).to_have_text("reference")
    expect(popup).to_be_hidden()

    page.locator("body").press("Shift+C")
    expect(chip).to_have_text("Fixture workspace")
    page.locator("body").press("c")
    directory = page.locator("#site-navigation-list")
    expect(directory).to_have_attribute("aria-label","Fixture workspace")
    page.keyboard.press("h")
    expect(directory).to_have_attribute("aria-label","Collections")
    choose_directory_row(page,"reference")
    page.keyboard.press("l")
    choose_directory_row(page,"Connectors")
    page.keyboard.press("l")
    choose_directory_row(page,"X / Twitter")
    page.keyboard.press("l")
    author = directory.get_by_role("option",name=re.compile(r"^@fixture0\b",re.IGNORECASE))
    expect(author).to_be_visible()
    choose_directory_row(page,author.locator(":scope > div > span").inner_text())
    expect(chip).to_have_text("Fixture workspace")
    page.keyboard.press("Enter")
    expect(chip).to_have_text("reference")
    connector_source = page.get_by_role("dialog",name="Source details",exact=True)
    expect(connector_source).to_contain_text(re.compile(r"@fixture0",re.IGNORECASE))
    page.keyboard.press("Escape")
    page.locator("body").press("Shift+C")
    expect(chip).to_have_text("Fixture workspace")
    page.locator("body").press("c")
    page.keyboard.press("f")
    popup.get_by_role("combobox",name="Find a destination").fill("fixt0 conn x ref")
    expect(directory.get_by_role("option",selected=True)).to_contain_text(re.compile(r"@fixture0",re.IGNORECASE))
    expect(chip).to_have_text("Fixture workspace")
    page.keyboard.press("Enter")
    expect(chip).to_have_text("reference")
    expect(connector_source).to_contain_text(re.compile(r"@fixture0",re.IGNORECASE))
    page.keyboard.press("Escape")

    page.locator('#dashboard-nav [data-panel="staging-page"]').click()
    staging = page.locator("#staging-page")
    mode = staging.get_by_role("combobox",name="Reading layout")
    mode.select_option("feed")
    cards = staging.locator(".stage-card")
    expect(cards.nth(5)).to_be_visible()
    page.wait_for_function("() => !stageReadBusy")
    page.evaluate("window.scrollTo(0,500)")
    feed_position = page.evaluate("() => desk.captureReaderPosition(navigationHash)")
    assert feed_position["feedOffset"] is not None
    # A collection switch reloads the document. The returning page must use
    # the service's run ID and counters instead of starting a second run.
    classification={}
    starts=[]
    def classification_route(route):
        if route.request.method=="POST":
            body=route.request.post_data_json
            starts.append(body["request_id"])
            classification.update(id=body["request_id"],phase="running",total=4,processed=0,classified=0,
                                  skipped=0,filters=body["filters"],reclassify=body["reclassify"],
                                  active=[],reasons={},dispositions={},error=None)
        route.fulfill(json={"run":classification or None})
    classification_path="**/collections/reference/staging/classification"
    page.route(classification_path,classification_route)
    staging.locator("#stage-classify").click()
    expect(staging.locator("#stage-classify")).to_have_text("Pause reclassification")
    page.evaluate("window.scrollTo(0,500)")
    feed_position = page.evaluate("() => desk.captureReaderPosition(navigationHash)")
    page.locator("body").press("Shift+C")
    expect(chip).to_have_text("Fixture workspace")
    expect(page).to_have_url(re.compile(r"page=settings-page"))
    assert page.evaluate("stageClassification") is None
    classification.update(processed=2,classified=2)
    page.locator("body").press("Shift+C")
    expect(chip).to_have_text("reference")
    expect(page).to_have_url(re.compile(r"page=staging-page"))
    expect(mode).to_have_value("feed")
    expect(staging.locator("#stage-classify")).to_have_text("Pause reclassification")
    assert page.evaluate("[stageClassification.id, stageClassification.processed]")==[starts[0],2]
    page.wait_for_function("""pos => {
        const card=stageCards.get(pos.key);
        return card?.state==="loaded"&&
          Math.abs(card.row.getBoundingClientRect().top-visibleViewportTop()-pos.feedOffset)<2;
    }""",arg=feed_position)
    classification.update(phase="completed",processed=4,classified=4)
    page.evaluate("refreshStageClassification()")
    expect(page.locator("#status")).to_contain_text("4 classified")
    assert len(starts)==1
    page.unroute(classification_path)

    mode.select_option("split")
    search=staging.locator("#stage-keyword")
    search.fill('author:"Fixture Author"')
    search.press("Enter")
    expect(page).to_have_url(re.compile(r"stage-query=from%3A%22Fixture\+Author"))
    rows = staging.locator(".desk-row")
    rows.nth(8).get_by_role("button",name=re.compile("Read ")).click()
    selection = staging.locator('.desk-row[aria-current="true"] strong')
    shown = selection.inner_text()
    scroll_list = staging.locator(".desk-list")
    list_scroll = scroll_list.evaluate("list=>{list.scrollTop=250;return list.scrollTop}")
    assert list_scroll > 0
    page.locator("body").press("Shift+C")
    expect(chip).to_have_text("Fixture workspace")
    page.locator("body").press("Shift+C")
    expect(chip).to_have_text("reference")
    expect(page).to_have_url(re.compile(r"stage-query=from%3A%22Fixture\+Author"))
    expect(selection).to_have_text(shown)
    assert abs(scroll_list.evaluate("list=>list.scrollTop")-list_scroll)<2

    page.evaluate('() => call("/api/v2/collections",{display_name:"Third workspace"})')
    page.reload()
    expect(chip).to_have_text("reference")
    page.locator("body").press("Shift+C")
    expect(popup.get_by_role("option",selected=True)).to_contain_text("Fixture workspace")
    choose_directory_row(page,"Third workspace")
    page.keyboard.press("Enter")
    expect(chip).to_have_text("Third workspace")
    page.locator("body").press("Shift+C")
    expect(popup.get_by_role("option",selected=True)).to_contain_text("reference")
    page.keyboard.press("Enter")
    expect(chip).to_have_text("reference")

    page.locator('#dashboard-nav [data-panel="settings-page"]').click()
    page.get_by_role("button",name="Collections",exact=True).click()
    for name in ["Third workspace","Fixture workspace"]:
        target = table.get_by_role("row").filter(has_text=name)
        target.get_by_role("button",name="Delete",exact=True).click()
        confirm = page.get_by_role("dialog",name="Delete collection?")
        expect(confirm).to_contain_text(name)
        confirm.get_by_role("button",name="Delete collection",exact=True).click()
        expect(target).to_have_count(0)
    expect(chip).to_be_disabled()


def check_global_find(page, origin):
    page.goto(origin+"/#collection=reference&page=overview-page")
    chip = page.locator("#current-collection")
    expect(chip).to_have_text("reference")
    health = page.evaluate("""async () => {
        const {id}=await call("/api/v2/collections",{display_name:"Health fixture"});
        await call("/api/v2/collections/"+id+"/connectors/configure",{
            definition:{kind:"twitter",settings:{accounts:[
                {author_url:"https://x.com/Fixture0",enabled:false},
                {author_url:"https://x.com/ZedziesFixture",enabled:false}
            ]}}
        });
        localStorage.setItem("docsrc-shortcuts",JSON.stringify({forward:["f"],next:["Shift+n"]}));
        return id;
    }""")
    page.reload()
    expect(chip).to_have_text("reference")
    press = page.keyboard.press
    press("?")
    help = page.get_by_role("dialog",name="Keyboard shortcuts")
    expect(help.locator(".shortcut-line").filter(has_text="Forward item").locator("kbd")).to_have_text("Shift+f")
    expect(help.locator(".shortcut-line").filter(has_text="Next item").locator("kbd")).to_have_text("Shift+n")
    press("Escape")
    press("f")
    popup = page.get_by_role("dialog",name="Navigate")
    query = popup.get_by_role("combobox",name="Find a destination")
    directory = popup.get_by_role("listbox")
    selected = directory.get_by_role("option",selected=True)
    expect(query).to_be_focused()
    expect(query).to_have_value("")
    query.fill("fixture0 conn")
    expect(directory.get_by_role("option").filter(has_text="Health fixture / Connectors")).to_be_visible()
    expect(selected).to_contain_text("reference / Connectors")
    press("Tab")
    expect(directory).to_be_focused()
    press("j")
    expect(selected).to_contain_text("Health fixture / Connectors")
    press("k")
    expect(selected).to_contain_text("reference / Connectors")
    press("Shift+Tab")
    expect(query).to_be_focused()
    query.fill("fixture0")
    expect(directory.get_by_role("option").filter(has_text="reference / Sources")).to_be_visible()
    expect(selected).to_contain_text("reference / Connectors")
    query.fill("heal conn zedzies")
    expect(selected).to_contain_text("Health fixture / Connectors / X / Twitter")
    query.fill("zedz conn")
    expect(selected).to_contain_text("Health fixture / Connectors / X / Twitter")
    expect(chip).to_have_text("reference")
    press("Enter")
    expect(page).to_have_url(re.compile(r"collection="+re.escape(health)+r"&page=connectors-page"))
    expect(page.get_by_role("dialog",name="Source details",exact=True)).to_contain_text(re.compile("zedziesfixture",re.IGNORECASE))


def check_sources_from_library(page, origin):
    page.goto(origin+"/#collection=reference&page=sources-page")
    source = page.locator("#sources-page")
    source.get_by_role("button", name="From library", exact=True).click()
    authors = source.locator(".source-library-table")
    author = authors.get_by_role("row").filter(has_text="Fixture Byline")
    expect(author.get_by_role("cell").nth(1)).to_have_text("2")
    expect(author).to_contain_text("Byline only")
    add = author.get_by_role("button", name="Add to Sources")
    add.click()
    view = author.get_by_role("button", name="View source")
    expect(view).to_be_visible()
    view.click()
    panel = source.get_by_role("dialog", name="Fixture Byline source details")
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("No monitoring endpoints")
    page.keyboard.press("Escape")
    expect(panel).to_have_count(0)
    expect(view).to_be_focused()
    source.get_by_role("button", name="Table", exact=True).click()
    table = source.locator(".directory-table")
    opener = table.get_by_role("button", name="Fixture Byline", exact=True)
    opener.click()
    expect(panel).to_be_visible()
    page.mouse.click(5, 5)
    expect(panel).to_have_count(0)
    opener.click()
    panel.get_by_role("button", name="Close", exact=True).click()
    expect(panel).to_have_count(0)
    opener.click()
    panel.get_by_role("button", name="Edit", exact=True).click()
    categories = panel.get_by_role("group", name="Categories", exact=True)
    categories.get_by_role("button", name="Energy", exact=True).click()
    category = categories.get_by_role("textbox", name="New category")
    category.fill("Research")
    category.press("Enter")
    expect(categories.get_by_role("button", name="Research", exact=True)).to_have_attribute("aria-pressed","true")
    panel.get_by_role("button", name="Save", exact=True).click()
    expect(panel).to_have_count(0)
    row = table.get_by_role("row").filter(has_text="Fixture Byline")
    expect(row).to_contain_text("Energy")
    expect(row).to_contain_text("Research")
    expect(source.get_by_role("button", name="Table", exact=True)).to_have_attribute("aria-pressed","true")

    # A scoped search must never show the previous Library under the new label.
    opener.click()
    page.route("**/library/search*",lambda route:route.fulfill(status=503,json={"detail":"Unavailable"}),times=1)
    panel.get_by_role("button", name="Library", exact=True).click()
    results = page.locator("#library-results")
    expect(results.get_by_role("alert")).to_contain_text("Could not load documents")
    expect(page.locator("#library-page .desk-row")).to_have_count(0)
    expect(page.locator("#library-match-count")).to_have_text("")
    results.get_by_role("button",name="Retry",exact=True).click()
    expect(page.locator("#library-match-count")).to_have_attribute("data-total","2")
    expect(results.locator(".library-card")).to_have_count(2)

    sequence = page.evaluate("libraryApplied.sequence")
    arrival = envelope("Unrelated arrival during a source search")
    page.evaluate("(capture) => call('/api/v2/captures',capture)",arrival)
    page.wait_for_function("before => libraryApplied.sequence !== before",arg=sequence)
    expect(page.locator("#library-match-count")).to_have_attribute("data-total","2")
    expect(results.locator(".library-card")).to_have_count(2)
    expect(results).not_to_contain_text("Unrelated arrival")


def check_twitter_initial_collection(page, origin):
    page.goto(origin+"/#collection=reference&page=connectors-page")
    page.get_by_role("tab",name="X / Twitter").click()
    group=page.locator('.connector-group[data-connector-kind="twitter"]')
    group.get_by_role("button",name="Source details",exact=True).click()
    editor=group.locator(".connector-inline-editor")
    mode=editor.get_by_label("Author initial collection",exact=True)
    days=editor.get_by_label("Author backfill days",exact=True)
    author=group.locator('.watched-author[data-author$="/fixture0" i]')
    author.get_by_role("button",name="Edit",exact=True).click()
    expect(mode).to_have_count(0)
    expect(days).to_have_count(0)
    articles=editor.get_by_label("Automatically download linked articles",exact=True)
    expect(articles).not_to_be_checked()
    articles.check()
    editor.get_by_label("Author poll override (minutes)",exact=True).fill("45")
    editor.get_by_role("button",name="Save changes",exact=True).click()
    expect(editor).to_be_hidden()
    stored=page.evaluate("""async () => (await call("/api/v2/connectors/status")).items
        .find(item=>item.definition.kind==="twitter").definition.settings.accounts
        .find(account=>account.author_url.toLowerCase().endsWith("/fixture0"))""")
    assert stored["download_articles"] is True
    assert (stored["initial_mode"],stored["backfill_days"],stored["poll_interval_seconds"])==("backfill",1,2700)
    group.locator('button[data-author-add="bottom"]').click()
    expect(mode).to_have_count(0)
    expect(days).to_have_count(0)
    enable=editor.get_by_label("Start historical archival",exact=True)
    expect(enable).not_to_be_checked()
    enable.check()
    editor.get_by_label("Archive scope",exact=True).select_option("date")
    editor.get_by_label("Archive back to",exact=True).fill("2022-01-01")
    expect(editor.get_by_label("Apply normal source processing")).not_to_be_checked()
    editor.get_by_role("button",name="Cancel",exact=True).click()


def check_inactive_source(page, origin):
    page.set_viewport_size({"width": 1280, "height": 850})
    page.goto(origin+"/#collection=reference&page=overview-page")
    expect(page.locator('[data-scroll-key="overview-connectors"]')).to_be_visible()
    expect(page.locator('[data-scroll-key="overview-consumers"], .overview-classifier')).to_have_count(0)
    config = page.evaluate("""() => call("/api/v2/connectors/configure", {
        definition:{kind:"rss",settings:{endpoint:"https://inactive.example/feed"}}
    })""")
    nav = lambda name: page.locator(f'#dashboard-nav [data-panel="{name}-page"]').click()
    rss = page.get_by_role("tab",name="RSS",exact=True)
    remove_feed = page.get_by_role("button",name="Remove feed",exact=True)
    rss_health = page.locator('[data-scroll-key="overview-connectors"] [data-overview-focus="connector-rss"]')
    deleting = page.locator('#undo-actions [aria-label="Deleting connector"]')
    page.clock.install()
    nav("overview")
    page.evaluate("() => overview()")
    expect(rss_health).to_be_visible()
    nav("connectors")
    rss.click()
    page.get_by_role("button",name="Source details",exact=True).click()
    remove_feed.click()
    expect(rss).to_have_count(0)
    expect(deleting).to_have_count(1)
    nav("overview")
    expect(rss_health).to_have_count(0)
    page.reload()
    expect(deleting).to_have_count(1)
    expect(rss_health).to_have_count(0)
    page.locator("#undo-latest").click()
    expect(rss_health).to_be_visible()
    nav("connectors")
    rss.click()
    page.get_by_role("button",name="Source details",exact=True).click()
    expect(remove_feed).to_be_visible()
    remove_feed.click()
    expect(rss).to_have_count(0)
    page.clock.fast_forward(31_000)
    expect(page.locator("#routine-status")).to_contain_text("Connector deleted.")
    recreated = page.evaluate("""config => call("/api/v2/connectors/configure", {
        definition:config.definition
    })""", config)
    assert recreated["id"] == config["id"] and recreated["generation"] != config["generation"]
    page.evaluate("""config => call("/api/v2/connectors/"+config.id+"/actions", {
        action:"delete",revision:config.revision,generation:config.generation
    })""", recreated)
    page.locator('#dashboard-nav [data-panel="sources-page"]').click()
    expect(page.locator("#source-directory-status")).to_have_value("all")
    page.locator('[data-directory="details"]').click()
    card = page.locator(".source-directory-card").filter(has_text="inactive.example")
    expect(card.get_by_text("No longer monitored",exact=True)).to_be_visible()
    expect(card.get_by_role("button",name="Connector settings")).to_have_count(0)
    remove = card.get_by_role("button",name="Delete source",exact=True)
    remove.click()
    expect(card).to_be_hidden()
    page.locator("#undo-latest").click()
    expect(card).to_be_visible()
    remove.click()
    expect(card).to_be_hidden()
    page.clock.fast_forward(31_000)
    expect(card).to_have_count(0)


def check_transfer_storage(page):
    page.locator('#dashboard-nav [data-panel="settings-page"]').click()
    page.get_by_role("button",name="Storage",exact=True).click()
    card = page.locator("#server-transfer-storage")
    row = card.get_by_role("row").filter(has_text="Fixture transfer")
    expect(row).to_contain_text("Ready to send")
    expect(row.locator("time")).to_have_count(3)
    expect(card.locator("#server-transfer-storage-total")).to_have_text(re.compile(r"Total workspace size · [1-9]"))
    expiry = card.get_by_role("slider",name="Expire after inactivity")
    expect(expiry).to_have_attribute("aria-valuetext","14 days")
    expiry.press("Home")
    expect(expiry).to_have_attribute("aria-valuetext","No expiry")
    card.get_by_role("button",name="Save expiry").click()
    status = card.locator("#server-transfer-storage-status")
    expect(status).to_have_text("Expiry saved.")
    expect(row.locator("time")).to_have_count(2)
    card.get_by_role("button",name="Refresh",exact=True).click()
    expect(status).to_have_text("")
    expect(expiry).to_have_attribute("aria-valuetext","No expiry")


def check_undo_settings(page, origin):
    nav = lambda name: page.locator(f'#dashboard-nav [data-panel="{name}-page"]').click()
    history = page.locator("#undo-actions .undo-action")
    slider = page.get_by_role("slider",name="Undo timeout")
    def pending():
        return page.evaluate("readPendingActions().map(({id,deadline,undo})=>({id,deadline,undo,remaining:deadline-Date.now()}))")

    page.clock.install()
    page.goto(origin)
    nav("library")
    page.locator("#library-page .desk-row button.open-item").first.click()
    page.keyboard.press("d")
    expect(history).to_have_count(1)
    original, = pending()
    assert not original["undo"] and 20000 < original["remaining"] <= 30000

    nav("settings")
    expect(slider).to_have_attribute("aria-valuetext","30 seconds")
    slider.press("Home")
    expect(slider).to_have_attribute("aria-valuetext","5 seconds")
    page.get_by_role("button",name="Save undo timeout").click()
    expect(page.locator("#routine-status")).to_have_text("Undo timeout saved.")
    page.reload()
    expect(slider).to_have_attribute("aria-valuetext","5 seconds")
    expect(history).to_have_count(1)
    assert pending()[0]["deadline"] == original["deadline"]

    nav("staging")
    page.locator("#staging-page .desk-row button.open-item").first.click()
    expect(page.locator("#results .current-item footer").get_by_role("button",name="Set aside",exact=True)).to_be_enabled()
    page.keyboard.press("d")
    expect(history).to_have_count(2)
    first, second = pending()
    assert first["id"] == original["id"] and second["undo"]
    assert 0 < second["remaining"] <= 5000
    page.clock.fast_forward(5500)
    expect(history).to_have_count(1)
    assert pending()[0]["id"] == original["id"]
    page.locator("#undo-latest").click()
    expect(history).to_have_count(0)

    page.locator('[data-stage-view="filtered"]').click()
    page.locator("#staging-page .desk-row button.open-item").first.click()
    footer=page.locator("#results .current-item footer")
    restore=footer.get_by_role("button",name="Restore to inbox",exact=True)
    discard=footer.get_by_role("button",name="Discard",exact=True)
    for button,key in ((restore,"i"),(discard,"d")):
        expect(button).to_have_attribute("aria-keyshortcuts",key)
        expect(button.locator("kbd")).to_have_attribute("data-key",key)
        expect(button.locator("kbd")).to_be_visible()
    page.keyboard.press("d")
    expect(history).to_have_count(1)
    expect(discard).to_have_count(0)
    page.keyboard.press("u")
    expect(restore).to_be_enabled()
    page.keyboard.press("i")
    expect(page.locator("#routine-status")).to_have_text("Restored to Inbox.")
    expect(restore).to_have_count(0)
    page.keyboard.press("u")
    expect(history).to_have_count(0)

    nav("settings")
    page.locator("#settings-tabs").get_by_role("button",name="Acquisition",exact=True).click()
    budget=page.locator("#manual-media-mib")
    minutes=page.locator("#manual-audio-minutes")
    expect(budget).to_be_enabled()
    title_limit=page.get_by_role("slider",name="Maximum tweet title length")
    expect(title_limit).to_have_attribute("aria-valuetext","100 characters")
    title_limit.press("ArrowRight")
    budget.fill("512")
    minutes.fill("210")
    page.get_by_role("button",name="Save title and media limits",exact=True).click()
    expect(page.locator("#routine-status")).to_have_text("Tweet title and media limits saved for all collections.")
    page.reload()
    expect(title_limit).to_have_attribute("aria-valuetext","120 characters")
    expect(budget).to_have_value("512")
    expect(minutes).to_have_value("210")
    expect(page.locator("#manual-media-effective")).to_contain_text("504 MiB")


def check_tool_health(page, origin):
    page.goto(origin+"/#collection=reference&page=overview-page")
    issue=page.locator('#overview .overview-alert[data-tool="Whisper model"]')
    expect(issue).to_be_visible(timeout=30000)
    issue.get_by_role("button",name="Whisper model",exact=True).click()
    dialog=page.locator('#desk-dialog[data-kind="tool-health"]')
    expect(dialog).to_contain_text("doc model prepare")
    expect(dialog).to_contain_text("DOCSRC_WHISPER_MODEL")
    dialog.get_by_role("button",name="Check again").click()
    expect(dialog.get_by_role("status")).to_have_text("Missing or invalid model files",timeout=30000)
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    page.goto(origin+"/#collection=reference&page=operations-page")
    history=page.locator('[data-scroll-key="operations:capture-diagnostics"]')
    tabs=page.locator("#operations-tabs")
    expect(page.locator('[data-scroll-key="operations-recovery"]')).to_be_visible()
    expect(history).to_be_hidden()
    tabs.get_by_role("button",name="Captures").click()
    expect(history).to_be_visible()
    expect(page).to_have_url(re.compile(r"operations=Captures"))
    page.reload()
    expect(history).to_be_visible()
    expect(history).to_contain_text("Whisper segment 7")
    expect(history).to_contain_text("Capture 11111111-1111-4111-8111-111111111111")
    expect(history).to_contain_text("Warning")
    for tab,key in [("Library","saves"),("Reviews","reviews"),("Deliveries","deliveries"),("Connectors","connectors")]:
        tabs.get_by_role("button",name=tab,exact=True).click()
        expect(page.locator(f'[data-scroll-key="operations:{key}"]')).to_be_visible()
        expect(history).to_be_hidden()
    page.go_back()
    expect(page.locator('[data-scroll-key="operations:deliveries"]')).to_be_visible()
    page.goto(origin+"/#collection=reference&page=settings-page&settings=Acquisition")
    toggle=page.locator("#auto-delete-videos")
    expect(toggle).to_be_enabled()
    expect(toggle).not_to_be_checked()
    expect(page.locator("#video-inventory-summary")).to_contain_text("0 videos")
    toggle.check()
    days=page.get_by_role("slider",name="Delete after",exact=True)
    expect(days).to_have_attribute("aria-valuetext","7 days")
    days.press("End")
    page.locator("#save-video-retention").click()
    expect(page.locator("#routine-status")).to_have_text("Video retention saved.")
    page.reload()
    expect(days).to_have_attribute("aria-valuetext","365 days")
    toggle.uncheck()
    page.locator("#save-video-retention").click()
    expect(page.locator("#routine-status")).to_have_text("Video retention saved.")
    page.locator("#plan-video-purge").click()
    expect(page.locator("#routine-status")).to_have_text("No eligible transcription copies to purge.")


def check_next_freshness(page, origin):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    early = (now + timedelta(minutes=35)).isoformat(timespec="milliseconds").replace("+00:00","Z")
    late = (now + timedelta(hours=3)).isoformat()
    checks = [
        dict(error_code="network",freshness=dict(status="normal",verification_hours=1,check_at=early)),
        dict(configured_backend="adaptive",effective_backend="twexapi",
             freshness=dict(status="suspected",reason="silence",verification_hours=6,check_at=late)),
        dict(configured_backend="twexapi",effective_backend="twitter",error_code="network",
             freshness=dict(status="suspected",verification_hours=0,check_at=early)),
    ]
    def status(route):
        response = route.fetch()
        data = response.json()
        data["twexapi_ready"] = True
        item = data["items"][0]
        item["enabled"] = True
        for source, check in zip(item["authors"],checks,strict=True):
            source.update(check)
        route.fulfill(response=response,json=data)

    page.route("**/collections/reference/connectors",status)
    page.route("**/collections/reference/connectors/status",status)
    page.goto(origin+"/#collection=reference&page=connectors-page&connector=twitter")
    table = page.locator(".connector-group:visible .monitor-table table")
    expect(table.locator("tbody tr")).to_have_count(3)
    heading = table.get_by_role("columnheader",name="Next freshness check",exact=True)
    expect(heading).to_be_visible()
    headers = table.locator("thead .table-sort").all_text_contents()
    tier = headers.index("Tier")
    assert headers[tier:tier+5] == [
        "Tier","Latest post","Last live check","Next live poll","Next freshness check"
    ], headers
    index = heading.evaluate("th => th.cellIndex + 1")
    cells = table.locator(f"tbody td:nth-child({index})")
    def cell(author):
        row = table.locator("tbody tr").filter(has=page.locator(f'button[title="https://x.com/{author}" i]'))
        return row.locator(f"td:nth-child({index})")

    expect(cell("Fixture0")).to_have_text(re.compile(r"in \d+ min"))
    expect(cell("Fixture1")).to_have_text(re.compile(r"in \d+ h"))
    expect(cell("Fixture2")).to_have_text("—")
    scheduled = cell("Fixture0").locator("time")
    expect(scheduled).to_have_attribute("datetime",early)
    expect(scheduled).to_have_attribute("title",re.compile("TwexAPI verification"))
    check_column_alignment(table)
    sort = heading.get_by_role("button")
    sort.click()
    assert cells.all_text_contents() == [cell("Fixture1").inner_text(),cell("Fixture0").inner_text(),"—"]
    sort.click()
    assert cells.all_text_contents() == [cell("Fixture0").inner_text(),cell("Fixture1").inner_text(),"—"]

    checks[0]["error_code"] = None
    checks[1]["freshness"]["check_at"] = (now - timedelta(minutes=5)).isoformat()
    checks[2].update(configured_backend="twitter",freshness=dict(status="suspected",verification_hours=0))
    page.evaluate("refreshConnectors()")
    expect(cell("Fixture0")).to_have_text("—")
    expect(cell("Fixture1")).to_have_text("Now")
    expect(cell("Fixture2")).to_have_text("Off")
    expect(cells.first).to_have_text("Now")

    checks[0].update(error_code="network",freshness=dict(status="learning",verification_hours=1))
    checks[1]["enabled"] = False
    page.evaluate("refreshConnectors()")
    expect(cell("Fixture0")).to_have_text("No check scheduled")
    expect(cell("Fixture1")).to_have_text("Paused")


def check_overview_cache(page, origin):
    requests = []
    overview = page.locator("#overview")
    library = overview.locator('[data-scroll-key="overview-library"]')
    status = page.locator("#overview-updated")
    nav = lambda name: page.locator(f'#dashboard-nav [data-panel="{name}-page"]').click()
    path = "**/collections/reference/overview?days=all"
    page.route(path, lambda route: requests.append(route))
    page.clock.install()
    page.goto(origin+"/#collection=reference&page=capture-page")
    expect(page.locator("#capture-page")).to_be_visible()
    assert not requests
    with page.expect_request(path):
        nav("overview")
    expect(overview.get_by_role("heading",name="Operational status")).to_be_visible()
    expect(overview.get_by_role("button",name="Review staging")).to_be_visible()
    expect(library.get_by_text("Loading library totals…")).to_be_visible()
    expect(status).to_have_text("Loading status…")
    nav("capture")
    nav("overview")
    assert len(requests) == 1
    requests[0].continue_()
    expect(status.locator("time")).to_be_visible()
    card = library.element_handle()
    assert card is not None

    nav("capture")
    page.clock.fast_forward(16000)
    nav("overview")
    assert len(requests) == 1
    assert library.evaluate("(card,previous)=>card===previous",card)
    with page.expect_request(path):
        page.clock.fast_forward(16000)
    assert library.evaluate("(card,previous)=>card===previous",card)
    requests[1].fulfill(status=503,json={"detail":"Temporary fixture failure"})
    expect(status).to_contain_text("showing last confirmed information")
    assert library.evaluate("(card,previous)=>card===previous",card)


def check_overview_reload(page, origin):
    requests = []
    path = "**/collections/reference/overview?days=all"
    page.route(path, lambda route: requests.append(route))
    overview = page.locator("#overview")
    rows = overview.locator(".overview-connector-table tbody tr")
    status = page.locator("#overview-updated")

    def layout():
        return overview.evaluate("""async root => {
          await document.fonts.ready;
          return [...root.querySelectorAll(
            ".overview-jumps, [data-scroll-key], .overview-connector-table tbody tr, .overview-consumer-row, .overview-chart"
          )].map(node => {
            const {x,y,width,height}=node.getBoundingClientRect();
            return [node.dataset.scrollKey||node.className,x,y+scrollY,width,height];
          });
        }""")

    with page.expect_request(path):
        page.goto(origin+"/#collection=reference&page=overview-page")
    expect(overview.get_by_role("button",name="Review staging")).to_be_visible()
    response = requests[0].fetch()
    data = response.json()
    data["tool_health"] = {"checking":False,"issues":[],"checked_at":None}
    data["bookmarks"] = [{"title":"A saved bookmark","source_id":"private-bookmark-id"}]
    data["bookmark_count"] = 1
    for period in data["periods"].values():
        period["connectors"].append(dict(period["connectors"][0],kind="youtube",poll_health=None))
        period["buckets"][-1].update(discovered=2,accepted=1,saved_only=1)
        period["consumers"] = [dict(name="Example consumer",state="paused",counts={},acknowledged=0)]
    requests[0].fulfill(json=data)
    expect(rows).to_have_count(2)
    overview.get_by_role("button",name="7d",exact=True).click()
    slot = overview.locator(".overview-reliability .overview-chart-column").first
    slot.click()
    overview.locator(".overview-breakdown summary").click()
    overview.locator(".overview-connector-table").scroll_into_view_if_needed()
    before = layout()
    scroll = page.evaluate("scrollY")
    assert scroll > 0
    with page.expect_request(path):
        page.reload()
    expect(rows).to_have_count(2)
    expect(overview).to_have_attribute("aria-busy","true")
    expect(status).to_contain_text("Cached")
    expect(slot).to_have_attribute("aria-pressed","true")
    bookmark = overview.get_by_role("button",name="A saved bookmark")
    expect(bookmark).to_be_disabled()
    stored = page.evaluate("sessionStorage.getItem(overviewPreviewKey(selectedCollection))")
    assert data["library"] not in stored and "private-bookmark-id" not in stored
    assert layout() == before
    assert abs(page.evaluate("scrollY")-scroll) < 3
    requests[1].fulfill(json=data)
    expect(status).to_contain_text("Updated")
    expect(bookmark).to_be_enabled()
    expect(slot).to_have_attribute("aria-pressed","true")
    assert layout() == before
    assert abs(page.evaluate("scrollY")-scroll) < 3
    with page.expect_request(path):
        page.reload()
    expect(rows).to_have_count(2)
    for period in data["periods"].values():
        period["connectors"].pop()
    requests[2].fulfill(status=503,json={"detail":"Temporary fixture failure"})
    expect(status).to_contain_text("Showing cached information")
    expect(rows).to_have_count(2)
    with page.expect_request(path):
        status.get_by_role("button",name="Retry").click()
    requests[3].fulfill(json=data)
    expect(rows).to_have_count(1)
    expect(overview).not_to_have_attribute("aria-busy","true")

    # A mismatched preview must never render, even while the live read is paused.
    page.evaluate("""() => {
      const key=overviewPreviewKey(selectedCollection), preview=JSON.parse(sessionStorage.getItem(key));
      preview.collection="another-collection";
      sessionStorage.setItem(key,JSON.stringify(preview));
    }""")
    with page.expect_request(path):
        page.reload()
    expect(overview.get_by_text("Loading library totals…")).to_be_visible()
    expect(bookmark).to_have_count(0)
    requests[4].fulfill(json=data)
    expect(rows).to_have_count(1)


with tempfile.TemporaryDirectory() as tmp:
    state = Path(tmp)/"state"
    initialize(state,Path(tmp)/"notes")
    from docsrc.core.capture_diagnostics import record
    record(state,"reference","11111111-1111-4111-8111-111111111111","retain","Warning",
           "Whisper segment 7 ends at 12.500s beyond decoded audio (10.000s).")
    with open_installation(state) as (inst,db):
        library = Library(inst,db)
        stage = Staging(library)
        for i in range(35):
            doc = packet(f"item{i}", "Paragraph.\n\n"*100, title=f"Entry {i:02d}")
            if i==4:
                doc = replace(doc,metadata=replace(doc.metadata,published_at="2020-01-02T12:00:00Z"))
            if i in (1,2):
                doc = replace(doc,metadata=replace(doc.metadata,authors=(*doc.metadata.authors,"Fixture Byline")))
                doc = replace(doc,metadata=replace(doc.metadata,tags=("fixture/europe" if i==1 else "fixture/asia",)))
            if i == 3:
                doc = replace(doc,metadata=replace(doc.metadata,tags=("fixture/africa",)))
            if i in (0,34):
                doc = replace(doc,metadata=replace(doc.metadata,source_url=f"https://reader.example.org/post/{i}"))
            if i < 5:
                library.save(LOCAL_OWNER,command(f"save{i}",doc,AdmissionPolicy.AUTO_SAVE))
            else:
                stage.stage(LOCAL_OWNER,command(f"stage{i}",doc))
        Scheduler(library).configure(LOCAL_OWNER,ScheduleDefinition(kind="twitter",settings={
            "accounts":[{"author_url":f"https://x.com/Fixture{i}", "poll_tier":tier, "research_priority":priority,
                         **({"initial_mode":"backfill","backfill_days":1} if i==0 else {})}
                        for i,(tier,priority) in enumerate([("standard","standard"),("low","experimental"),("high","high")])]}))
        source=source_directory.list_sources(db,LOCAL_OWNER,"reference")["items"][0]
        source_directory.edit(db,LOCAL_OWNER,"reference",source_directory.EditInput(
            id=source["id"],revision=source["revision"],name=source["name"],kind=source["kind"],
            aliases=source["aliases"],categories=["Macro","Energy","Equities"]))
        split=preview(library,LOCAL_OWNER,"reference",new_name="Fixture transfer",server_transfer=True)
        stale=preview(library,LOCAL_OWNER,"reference",new_name="Expired fixture",server_transfer=True)
    server_transfer.prepare(state,"reference",new_name="Fixture transfer",confirmed=split["digest"],
                            workspace_id=split["workspace"])
    stale_workspace = Path(server_transfer.prepare(
        state,"reference",new_name="Expired fixture",confirmed=stale["digest"],workspace_id=stale["workspace"],
    )["bundle"]).parent
    aged = time.time() - 15 * 86400
    for path in (stale_workspace, stale_workspace/"selection.json", stale_workspace/"instance.lock"):
        os.utime(path, (aged, aged))
    service = subprocess.Popen([os.environ.get("DOCSRC_PYTHON",sys.executable),"-m","docsrc",
        "--installation",str(state),"serve","--port","0","--auth","trusted"],stdout=subprocess.DEVNULL,
        env=dict(os.environ,DOCSRC_WHISPER_MODEL=str(state/"unavailable-model")))
    try:
        for _ in range(150):
            if (state/"service.json").exists():
                break
            time.sleep(.1)
        origin = json.loads((state/"service.json").read_text())["http_origin"]
        for _ in range(50):
            if not stale_workspace.exists():
                break
            time.sleep(.1)
        assert not stale_workspace.exists(), "the service did not expire the aged workspace"
        with sync_playwright() as pw:
            browser = (pw.firefox.launch(executable_path=os.environ["CAPTURE_TEST_FIREFOX"])
                       if os.environ.get("CAPTURE_TEST_FIREFOX") else
                       pw.chromium.launch(executable_path=os.environ.get("CAPTURE_TEST_CHROMIUM")))
            search_page = browser.new_page()
            check_queue_ranges(search_page, origin)
            check_queue_search(search_page, origin)
            search_page.close()
            freshness_page = browser.new_page(viewport={"width":1280,"height":850})
            check_next_freshness(freshness_page,origin)
            freshness_page.close()
            overview_page = browser.new_page(viewport={"width":1280,"height":850})
            check_overview_cache(overview_page,origin)
            overview_page.close()
            for width in (1280,390):
                reload_page = browser.new_page(viewport={"width":width,"height":680})
                check_overview_reload(reload_page,origin)
                reload_page.close()
            tool_page = browser.new_page(viewport={"width":390,"height":680})
            check_tool_health(tool_page,origin)
            tool_page.close()
            if browser.browser_type.name == "chromium":
                phone = browser.new_page(viewport={"width":390,"height":844}, has_touch=True)
                check_reader_swipes(phone, origin)
                phone.close()
            selection_page = browser.new_page(viewport={"width":1280,"height":850})
            check_library_selection(selection_page,origin)
            selection_page.close()
            page = browser.new_page(viewport={"width":1280,"height":850})
            page.route("**/*",lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
            page.context.route("https://reader.example.org/**",lambda route:route.fulfill(content_type="text/html",body="Post"))
            page.goto(origin)
            storage = browser.new_page(viewport={"width":1280,"height":850})
            storage.route("**/*",lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
            storage.goto(origin)
            check_transfer_storage(storage)
            storage.close()
            check(page)
            check_library_refresh(browser.new_page(viewport={"width":1280,"height":850}),browser,origin)
            check_reader_tab_headers(page)
            check_sources_from_library(page, origin)
            check_twitter_initial_collection(page, origin)
            check_inactive_source(page, origin)
            undo_page = browser.new_page(viewport={"width":1280,"height":850})
            undo_page.route("**/*",lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
            check_undo_settings(undo_page,origin)
            check_site_navigation(browser.new_page(viewport={"width":1280,"height":850}),origin)
            check_collection_management(browser.new_page(viewport={"width":1280,"height":850}),origin)
            check_staging_refresh(browser.new_page(viewport={"width":1280,"height":850}),browser,origin)
            check_global_find(browser.new_page(viewport={"width":1280,"height":850}),origin)
            browser.close()
            print("Workbench browser checks passed")
    finally:
        service.terminate()
        service.wait(timeout=20)
