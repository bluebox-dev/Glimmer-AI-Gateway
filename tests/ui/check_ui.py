"""Headless check of the web console: log in, open every page, send a playground message, capture errors."""
import os
import sys

from playwright.sync_api import sync_playwright

from signin import sign_in

out, base = sys.argv[1], "http://127.0.0.1:8088"  # plain HTTP on purpose: must be redirected to HTTPS
errors = []
with sync_playwright() as p:
    b = p.chromium.launch()
    for theme, w in (("light", 1360), ("dark", 1360)):
        ctx = b.new_context(viewport={"width": w, "height": 900}, color_scheme=theme, ignore_https_errors=True)
        ctx.add_init_script(f"localStorage.setItem('gw-theme', '{theme}')")
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.on("console", lambda m: errors.append(f"console: {m.text}") if m.type == "error" else None)
        page.goto(base)
        page.wait_for_selector("#pw")
        assert page.url.startswith("https://"), page.url
        if theme == "light":
            page.screenshot(path=f"{out}/login.png")
        if theme == "light":  # a wrong password stops at the first step: no second step is offered
            page.fill("#un", os.environ["GW_ADMIN_USER"])
            page.fill("#pw", "not-the-password")
            page.click("#pwBtn")
            page.wait_for_selector("#loginErr:not(:empty)")
            assert not page.is_visible("#otpField") and not page.is_visible("#otpSetup")
        sign_in(page)
        assert page.inner_text("#uName") == os.environ["GW_ADMIN_USER"]
        for name in ("overview", "apps", "musage", "analytics", "usage", "team", "admins", "providers", "keys", "routes", "security", "agent", "costs", "alerts", "reports", "extras", "logs", "system", "playground"):
            page.click(f'#nav [data-p="{name}"]')  # every page is one click away in the left menu
            page.wait_for_timeout(700)
            assert page.evaluate("page") == name and page.locator("#nav a.on").get_attribute("data-p") == name, name
            assert page.locator("main h1").count() == 1 and page.inner_text("#crumb b"), name
            if name == "routes" and theme == "dark":
                page.click('#mSeg button[data-v="grid"]')
                assert page.locator(".mcard").count() >= 1
                page.fill("#mQ", "zzz-no-such-model")
                assert "ไม่พบ" in page.inner_text("#mList")
                page.fill("#mQ", "")
                page.screenshot(path=f"{out}/dark-routes-grid.png")
                page.click('#mSeg button[data-v="table"]')
            if name == "keys" and theme == "light":
                assert not page.is_visible("#modal")
                page.click(".phd .btn.primary")  # the dialog opens from the button in the page header
                page.fill("#kname", "ui-check")  # create a key limited to one model, edit it, rotate it, revoke both
                page.click(".madv summary")
                page.uncheck("#nAllM")
                page.check(".nM >> nth=0")
                page.select_option("#nLvl", "confidential")
                page.click("#mOk")
                page.wait_for_selector(".keybox")
                page.click("tbody button.more >> nth=0")  # each row's actions are in its ⋯ menu; they open dialogs
                page.click('#rmenu button:has-text("จัดการสิทธิ์")')
                page.wait_for_selector("#eTMode")
                page.screenshot(path=f"{out}/light-keys-edit.png")
                page.select_option("#eTMode", "none")
                page.click("#mOk")
                page.wait_for_timeout(500)
                print("key chips:", page.inner_text("tbody tr >> nth=0 >> .chips").replace("\n", " | "))
                page.click("tbody button.more >> nth=0")
                page.click('#rmenu button:has-text("หมุน key")')
                page.fill("#mIn", "1")
                page.click("#mOk")
                page.wait_for_selector(".keybox .ink2")
                print("rotate:", page.inner_text(".keybox .ink2"))
                page.screenshot(path=f"{out}/light-keys.png")
                for _ in range(2):
                    page.click("tbody button.more >> nth=0")
                    page.click('#rmenu button:has-text("ยกเลิก key")')
                    page.click("#mOk")
                    page.wait_for_timeout(500)
            if name == "logs":
                page.click("#logs .acth >> nth=0")  # a request opens in place, with its four detail groups
                page.wait_for_timeout(200)
                assert page.locator("#logs .act.open .box").count() == 4 and "Request ID" in page.inner_text("#logs .act.open .actd")
                n = page.locator("#logs .act").count()
                if page.locator("#logMore").count():  # long lists come 30 at a time
                    page.click("#logMore")
                    assert page.locator("#logs .act").count() > n
                    n = page.locator("#logs .act").count()
                page.select_option("#la", index=1)
                assert 0 < page.locator("#logs .act").count() <= n
                page.select_option("#la", "")
            if name in ("apps", "musage", "analytics", "usage"):  # usage pages: every time range loads, charts answer the pointer
                for rng in ("1h", "4h", "24h", "30d", "7d"):
                    page.click(f'#rSeg [data-r="{rng}"]')
                    page.wait_for_timeout(350)
                    assert page.locator(f'#rSeg [data-r="{rng}"].on').count() == 1 and page.locator("main h1").count() == 1, (name, rng)
                if name == "apps":
                    assert page.locator(".agrid .card").count() >= 1 and page.locator(".agrid .bar.thin").count() >= 1
                    page.click('#avSeg [data-v="models"]')
                    page.wait_for_timeout(350)
                    assert page.locator(".agrid .card").count() >= 1
                    page.screenshot(path=f"{out}/{theme}-apps-models.png")
                    page.click('#avSeg [data-v="apps"]')
                    page.wait_for_timeout(350)
                else:
                    if name == "usage":
                        for t in ("models", "errors", "cache", "costs", "requests"):
                            page.click(f'#uTabs [data-v="{t}"]')
                            page.wait_for_timeout(350)
                            assert page.locator("main .plot svg, main table").count() >= 1, t
                    if name == "analytics":
                        page.click('#anT [data-v="bar"]')
                        page.wait_for_timeout(350)
                    first = page.locator("main .plot").first
                    first.locator(".hit").last.hover()
                    assert first.locator(".tip2").is_visible() and first.locator(".tip2").inner_text().strip(), name
                    page.select_option("#rKey", index=1)  # one API key only
                    page.wait_for_timeout(400)
                    assert page.locator("main .plot svg, main table").count() >= 1
                    page.select_option("#rKey", "")
                    page.wait_for_timeout(400)
            if name == "team" and theme == "light":  # default limits can be set and cleared; a member opens for editing; teams tab has its form
                assert page.locator("main table tbody tr").count() >= 1 or "ยังไม่มี key" in page.inner_text("main")
                page.click("#dlBtn")
                page.fill("#dlRpm", "100000")
                page.click("#mOk")
                page.wait_for_selector('.chips .chip:has-text("100,000 คำขอ/นาที")')
                page.screenshot(path=f"{out}/light-team.png", full_page=True)
                page.click("#dlBtn")
                page.fill("#dlRpm", "")
                page.click("#mOk")
                page.wait_for_selector("text=ยังไม่ได้ตั้ง — key ที่ไม่มีอัตรา")
                page.click('#tTabs [data-v="teams"]')
                page.click("#tAdd")
                page.wait_for_selector("#tfName")
                page.screenshot(path=f"{out}/light-team-teams.png")
                page.keyboard.press("Escape")
                page.click('#tTabs [data-v="members"]')
                page.wait_for_selector("#dlBtn")
            if name == "admins":  # the people who can sign in: this account is listed as ready, and cannot switch itself off
                me = page.locator("main tbody tr", has_text=os.environ["GW_ADMIN_USER"])
                assert me.count() == 1 and "Google Authenticator" in me.inner_text() and me.locator("button.more").count() == 1
                page.click("#adAdd")
                page.fill("#adName", "Not Valid!")
                page.click("#mOk")
                page.wait_for_selector("#mErr:not(:empty)")
                page.keyboard.press("Escape")
            if name == "providers":
                assert page.locator("main table tbody tr").count() >= 2 and "••••" in page.inner_text("main table")
                page.click('#pvSeg [data-v="bad"]')
                page.wait_for_timeout(300)
                page.click('#pvSeg [data-v="all"]')
                page.wait_for_timeout(300)
                if theme == "light":
                    page.click("#pvReload")
                    page.wait_for_selector("#pvReload:not([disabled])")
            if name == "overview":
                page.wait_for_selector("#ovPlot svg")
                assert page.locator("#ovStats .tile .spark").count() == 4 and page.locator("#ovStrip .tile").count() == 4
            tabs = page.locator("#ptabs button")  # pages with several topics are split into tabs: each shows something, nothing is lost
            if tabs.count():
                seen = 0
                for i in range(tabs.count()):
                    tabs.nth(i).click()
                    shown = page.locator("main .card:not(.tile):visible").count() + page.locator("main [data-tab]:visible").count()
                    assert shown >= 1, f"{name}: tab {i} is empty"
                    seen += page.locator("main > .card:visible, main > .grid:not(.tiles) > .card:visible").count()
                assert seen == page.locator("main > .card, main > .grid:not(.tiles) > .card").count(), f"{name}: a card is in no tab"
                tabs.nth(0).click()
            if name == "playground":
                page.fill("#pgIn", "สวัสดีครับ แนะนำตัวสั้นๆ 1 ประโยค")
                page.press("#pgIn", "Enter")
                page.wait_for_selector("#pgSend:not(.hide)", timeout=90000)
                print(theme, "playground meta:", page.inner_text(".msg.assistant .meta"))
                print(theme, "playground answer:", page.inner_text(".msg.assistant > div:not(.meta)")[:120])
            if not (name == "keys" and theme == "light"):
                page.screenshot(path=f"{out}/{theme}-{name}.png", full_page=name in ("security", "overview"))
        if theme == "light":
            page.click('.side .brand')
            page.wait_for_timeout(500)
            page.hover("#chart .hit >> nth=58")
            print("chart tooltip:", page.inner_text("#chart .tip"))
            page.keyboard.press("Control+k")  # search: a page by name, then a request id handed to Logs
            page.fill("#palIn", "audit")
            page.screenshot(path=f"{out}/light-palette.png")
            page.keyboard.press("Enter")
            page.wait_for_timeout(500)
            assert page.evaluate("page") == "system"
            page.click("#searchBtn")
            page.fill("#palIn", "req-does-not-exist")
            page.keyboard.press("Enter")
            page.wait_for_selector("#lq")
            assert page.input_value("#lq") == "req-does-not-exist"
            page.fill("#lq", "")
            page.click(".side .brand")
            page.wait_for_selector(".qa")
            page.click('.qa [data-p="costs"]')  # quick actions on the overview
            page.wait_for_timeout(500)
            assert page.evaluate("page") == "costs"
            page.fill("#navQ", "audit")  # "search links" narrows the left menu; Enter opens the first hit
            assert page.locator("#nav a:visible").count() == 1
            page.screenshot(path=f"{out}/light-navfilter.png")
            page.press("#navQ", "Enter")
            page.wait_for_timeout(500)
            assert page.evaluate("page") == "system"
            assert page.locator("#nav a:visible").count() == 19
            page.click("#sideBtn")  # shrink the menu to icons, still usable, and remembered
            page.wait_for_timeout(200)
            assert page.evaluate("document.querySelector('#side').offsetWidth") == 64
            page.click('#nav [data-p="logs"]')
            page.wait_for_selector("#lq")
            page.screenshot(path=f"{out}/light-mini.png")
            page.click("#sideBtn")
            assert page.evaluate("document.querySelector('#side').offsetWidth") == 256
            page.click("#userBtn")
            assert page.is_visible('#userMenu button:has-text("ออกจากระบบ")')
            page.screenshot(path=f"{out}/light-usermenu.png")
            page.keyboard.press("Escape")
            assert not page.is_visible("#userMenu")
            page.click('#themeSeg [data-t="dark"]')
            assert page.evaluate("document.documentElement.dataset.theme") == "dark"
            page.click('#themeSeg [data-t="system"]')
            assert page.evaluate("document.documentElement.dataset.theme") == "light"  # this browser prefers light
            page.click('#themeSeg [data-t="light"]')
            page.click(".side .brand")
            page.wait_for_selector("#ovStats .tile")
            page.set_viewport_size({"width": 420, "height": 800})
            page.wait_for_timeout(300)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), "mobile: page scrolls sideways"
            page.screenshot(path=f"{out}/mobile-overview.png")
            assert page.evaluate("document.querySelector('#side').getBoundingClientRect().right") <= 0
            page.click("#sideBtn")
            page.wait_for_timeout(350)
            page.screenshot(path=f"{out}/mobile-menu.png")
            page.click('#nav [data-p="keys"]')
            page.click(".phd .btn.primary")
            page.wait_for_selector("#kname")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), "mobile keys: page scrolls sideways"
            page.screenshot(path=f"{out}/mobile-keys.png")
            page.goto(base.replace("http://", "https://").replace(":8088", ":8443") + "/portal")
            page.wait_for_selector("#py")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), "mobile portal: page scrolls sideways"
            page.screenshot(path=f"{out}/mobile-portal.png")
            page.click("#sideBtn")  # phone: the menu slides in and jumps to a section
            page.wait_for_timeout(300)
            page.click('#nav [data-s="errors"]')
            page.wait_for_timeout(400)
            assert page.locator('#nav a.on').get_attribute("data-s") == "errors"
            page.set_viewport_size({"width": 1360, "height": 900})
            page.click('#tabs [data-t="curl"]')
            assert page.is_visible("#curl") and not page.is_visible("#py")
            page.screenshot(path=f"{out}/light-portal.png", full_page=True)
            assert page.locator(".toc > a").count() == 6 and page.is_visible(".toc")
            page.fill("#navQ", "idempotency")  # the menu search looks inside the sections too
            assert page.locator("#nav a:visible").count() >= 1 and page.locator("#nav a:visible").count() < 6
            page.fill("#navQ", "")
            page.click('#themeSeg [data-t="dark"]')
            assert page.evaluate("document.documentElement.dataset.theme") == "dark"
            page.screenshot(path=f"{out}/dark-portal.png")
            page.click('#themeSeg [data-t="light"]')
        ctx.close()
    # English throughout: the switch is remembered, and the page furniture of every page carries no Thai
    ctx = b.new_context(viewport={"width": 1360, "height": 900}, ignore_https_errors=True)
    page = ctx.new_page()
    page.on("pageerror", lambda e: errors.append(f"pageerror (en): {e}"))
    page.goto(base.replace("http://", "https://").replace(":8088", ":8443"))
    page.wait_for_selector("#pw")
    page.click('#login [data-lang="en"]')
    page.wait_for_selector('html[lang="en"] .lform h1:text-is("Sign in")')
    assert page.inner_text(".lform h1") == "Sign in" and page.evaluate("document.documentElement.lang") == "en"
    page.screenshot(path=f"{out}/en-login.png")
    sign_in(page)
    thai = "() => [...document.querySelectorAll('#side, .top, main h1, main .sub, main h2, main th, main .ptabs, main .seg, main .btn, main .tile .k, main dt')].map(e => e.innerText).join(' ').match(/[\\u0E00-\\u0E7F]+/g)"
    left = {}
    for name in page.evaluate("Object.keys(PAGES)"):
        page.click(f'#nav [data-p="{name}"]')
        page.wait_for_timeout(800)
        tabs = page.locator("#ptabs button")
        for i in range(max(1, tabs.count())):
            if tabs.count():
                tabs.nth(i).click()
                assert page.locator("main > .card:visible, main > .grid:not(.tiles) > .card:visible, main [data-tab]:visible").count() >= 1, f"en {name}: tab {i} is empty"
            found = [w for w in (page.evaluate(thai) or []) if w != "ไทย"]
            if found:
                left[f"{name}/{i}"] = sorted(set(found))[:8]
        if name in ("overview", "apps", "keys", "logs", "security", "system", "team"):
            page.screenshot(path=f"{out}/en-{name}.png")
    assert not left, f"Thai left in English mode: {left}"
    assert "/" in page.evaluate("fmtT(1796000000)") and "2569" not in page.evaluate("fmtT(1796000000)")  # Gregorian dates in English
    page.goto(base.replace("http://", "https://").replace(":8088", ":8443") + "/portal")
    page.wait_for_selector("#py")
    assert page.inner_text("main h1") == "Glimmer AI Gateway developer guide" and not [w for w in (page.evaluate("() => document.querySelector('.app').innerText.match(/[\\u0E00-\\u0E7F]+/g)") or []) if w not in ("ไทย", "สวัสดีครับ")]
    page.screenshot(path=f"{out}/en-portal.png")
    page.click('[data-lang="th"]')
    page.wait_for_selector('html[lang="th"] #py')
    assert page.inner_text("main h1").startswith("คู่มือนักพัฒนา") and page.evaluate("localStorage.getItem('gw-lang')") == "th"
    ctx.close()
    b.close()
print("errors:", errors or "none")
