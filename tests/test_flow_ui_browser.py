"""flow_ui's render wait against a real browser, on a page that re-renders its video grid
all the time like Flow does (the cause of "Element is not attached to the DOM")."""
import os
import time

import pytest

playwright = pytest.importorskip("playwright.sync_api")

from filmmaker import flow_ui  # noqa: E402

UUID = "0123abcd-0000-4000-8000-0123456789ab"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 60_000

PAGE = """
<style>.cdk-overlay-container [role=menu] { display: block }</style>
<cdk-virtual-scroll-viewport id="grid"></cdk-virtual-scroll-viewport>
<div class="cdk-overlay-container"></div>
<script>
  const READY = %(ready)s;
  function render() {  // a fresh node every time, like Flow's virtual grid
    document.getElementById('grid').innerHTML = `
      <flow-grid-tile-container aria-label="New clip"><flow-video-tile>
        ${READY ? '<button aria-label="More options" onclick="openMenu()">…</button>' : ''}
      </flow-video-tile></flow-grid-tile-container>
      <flow-grid-tile-container aria-label="Old clip"><flow-video-tile></flow-video-tile></flow-grid-tile-container>`;
  }
  render(); setInterval(render, 40);
  function openMenu() {
    document.querySelector('.cdk-overlay-container').innerHTML = `<div role="menu">
      <div role="menuitem" onclick="this.parentNode.insertAdjacentHTML('beforeend',
        '<div role=menuitem onclick=grab()>Original size</div>')">Download</div></div>`;
  }
  function grab() { fetch('https://flow-content.google/video/%(uuid)s'); }
</script>
"""


@pytest.fixture
def page():
    with playwright.sync_playwright() as pw:
        try:
            exe = os.environ.get("PW_CHROMIUM")  # optional: a specific Chromium binary
            browser = pw.chromium.launch(**({"executable_path": exe} if exe else {}))
        except Exception as exc:  # no browser installed
            pytest.skip(f"no Chromium: {exc}")
        pg = browser.new_page()
        pg.route("https://flow-content.google/**", lambda r: r.fulfill(status=200, body=MP4, content_type="video/mp4"))
        yield pg
        browser.close()


def _poll(page, out, seconds=6.0):
    """The same loop body run_i2v uses while it waits for the render."""
    last_try, end = 0.0, time.time() + seconds
    while time.time() < end:
        try:
            if flow_ui._poll_download(page, ["Old clip"], out, last_try, every=0.5):
                return True
        except flow_ui.PollTried:
            last_try = time.time()
        except Exception as exc:
            assert flow_ui._transient(exc), f"would have aborted the render wait: {exc}"
            flow_ui._close_menus(page)
        time.sleep(0.1)
    return False


def test_rerendering_grid_does_not_abort_and_clip_downloads(page, tmp_path):
    page.set_content(PAGE % {"ready": "true", "uuid": UUID})
    out = tmp_path / "s02.mp4"
    assert _poll(page, out)
    assert out.read_bytes() == MP4
    assert flow_ui.LAST_MEDIA["id"] == UUID


def test_clip_still_rendering_keeps_waiting(page, tmp_path):
    page.set_content(PAGE % {"ready": "false", "uuid": UUID})
    out = tmp_path / "s02.mp4"
    assert not _poll(page, out, seconds=2.5)
    assert not out.exists()


def test_old_clip_is_never_taken(page, tmp_path):
    page.set_content(PAGE % {"ready": "true", "uuid": UUID})
    assert flow_ui._new_tile(page, ["New clip", "Old clip"]) is None
    assert flow_ui._new_tile(page, ["Old clip"]) == "New clip"


# --- attaching an upload: never "the first item", only the one just uploaded -----------------------------------

ATTACH_PAGE = """
<flow-creative-agent-prompt-box>
  <button aria-label="Add ingredients to the prompt box" onclick="draw()">+</button>
  <div id="chips"></div>
</flow-creative-agent-prompt-box>
<div id="pop"></div>
<input type="file" id="file" style="display:none" onchange="uploaded(this.files[0].name)">
<script>
  // Like Flow (seen 2026-11-11): an "Uploading" placeholder on top, the new upload listed below it with a
  // spinner for PROCESS_MS, the last-used OLDER upload still selected (so "Add to prompt" is on before we pick
  // ours), selection shown by the class asset-item-active (aria-selected stays "false"), one selected at a time
  // (a click moves it, a click on the selected one keeps it), and a click on a processing upload does nothing.
  const PROCESS_MS = %(process_ms)d;
  let items = [{name: "s08.png", ready: true, on: %(preselected)s}];
  function draw() {
    const any = items.some(it => it.on);
    document.getElementById('pop').innerHTML = `<flow-add-menu-popover-content>
      <div role="tab">Uploads</div>
      <button onclick="document.getElementById('file').click()">Upload media</button>
      ${items.map((it, i) => `<button role="option" class="asset-item${it.on ? ' asset-item-active' : ''}"
          aria-selected="false" onclick="pick(${i})"><span class="asset-title">${it.name}</span>
          ${it.ready ? '' : '<mat-spinner></mat-spinner>'}</button>`).join('')}
      <button id="add" ${any ? '' : 'disabled'} onclick="addIt()">Add to prompt</button>
    </flow-add-menu-popover-content>`;
  }
  function pick(i) { if (!items[i].ready) return; items.forEach(it => it.on = false); items[i].on = true; draw(); }
  function uploaded(name) {
    items.unshift({name: "Uploading", ready: false, on: false}); draw();
    setTimeout(() => { items[0] = {name, ready: false, on: false}; items.unshift({name: "image", ready: true, on: false});
      draw(); setTimeout(() => { items[1].ready = true; draw(); }, PROCESS_MS); }, 500);
  }
  function addIt() {
    items.filter(it => it.on).forEach(it => document.getElementById('chips').insertAdjacentHTML('beforeend',
      `<flow-ingredient-chip>${it.name}</flow-ingredient-chip>`));
    document.getElementById('pop').innerHTML = '';
  }
</script>
"""


def test_attach_picks_only_the_new_upload_never_an_older_one(page, tmp_path):
    img = tmp_path / "s07.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
    page.set_content(ATTACH_PAGE % {"process_ms": 6000, "preselected": "true"})
    flow_ui._attach(page, img, flow_ui.Deadline(120))
    chips = page.locator(flow_ui.CHIP).all_inner_texts()
    assert len(chips) == 1
    assert chips[0].startswith("fm-s07-") and chips[0].endswith(".png"), chips  # never "s08.png"


def test_attach_reuses_the_upload_the_project_already_has(page, tmp_path):
    img = tmp_path / "minh.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
    page.set_content(ATTACH_PAGE % {"process_ms": 0, "preselected": "true"})
    page.evaluate("n => items.push({name: n, ready: true, on: false})", flow_ui.upload_name(img))
    chosen = []
    page.on("filechooser", lambda fc: chosen.append(fc))
    flow_ui._attach(page, img, flow_ui.Deadline(60))
    assert page.locator(flow_ui.CHIP).all_inner_texts() == [flow_ui.upload_name(img)]
    assert not chosen  # nothing was uploaded


SETTINGS_PAGE = """
<flow-agent-panel></flow-agent-panel>
<script>
  let outputs = 'x1';
  const panel = document.querySelector('flow-agent-panel');
  function chat() { panel.innerHTML = `<button aria-label="Agent settings" onclick="settings()">s</button>
    <flow-creative-agent-prompt-box><div class="ProseMirror">.</div></flow-creative-agent-prompt-box>`; }
  function settings() { panel.innerHTML = `<button aria-label="Back" onclick="chat()">b</button>
    <button onclick="imagePage()">Image defaults</button>`; }
  function imagePage() { panel.innerHTML = `<button aria-label="Back" onclick="settings()">b</button>
    <flow-toggles aria-label="Number of outputs">` + ['x1','x2','x3','x4'].map(v =>
    `<button role="radio" aria-checked="${v === outputs}" onclick="outputs='${v}';imagePage()">${v}</button>`).join('') +
    '</flow-toggles>'; }
  chat();
</script>
"""


def test_image_defaults_are_set_to_four_outputs(page):
    page.set_content(SETTINGS_PAGE)
    flow_ui._set_image_outputs(page)
    assert page.evaluate("outputs") == "x4"
    assert page.locator(flow_ui.AGENT_SETTINGS_BTN).count() == 1  # back on the chat


def test_new_images_are_only_those_above_the_old_ones(page):
    tile = '<flow-grid-tile-container><flow-image-tile><img data-media-id="%s" src="%s"></flow-image-tile></flow-grid-tile-container>'
    page.set_content("<cdk-virtual-scroll-viewport>" + tile % ("n1", "https://x/asb/1") + tile % ("n2", "blob:loading")
                     + tile % ("n3", "https://x/asb/3") + tile % ("old", "https://x/asb/o")
                     + tile % ("older", "https://x/asb/p") + "</cdk-virtual-scroll-viewport>")
    assert [m for m, _ in flow_ui._new_images(page, ["old"])] == ["n1", "n3"]


def test_image_prompt_asks_for_four_separate_pictures():
    text = flow_ui.build_image_prompt("a veranda", refs=2, aspect="9:16", model=None, count=4)
    assert text.startswith("Make exactly 4 images") and "never a grid" in text


# --- Flow since 2026-12-21: the chat on its own page ----------------------------------------------------------------

ATTACH_PAGE_CHAT = """
<flow-creative-agent-prompt-box>
  <button aria-label="Add ingredients to the prompt box" onclick="draw()">+</button>
  <div id="chips"></div>
</flow-creative-agent-prompt-box>
<div id="pop"></div>
<input type="file" id="file" style="display:none" onchange="uploaded(this.files[0].name)">
<script>
  // Like Flow on 2026-12-21: the sections are a side list; the highlighted row (the first, an OLDER upload) has the
  // class asset-item-active; a click on a row attaches it at once and closes the menu (a click on one still being
  // processed does nothing); "Add to prompt" would attach the highlighted row.
  const PROCESS_MS = %(process_ms)d;
  let items = [{name: "s08.png", ready: true}];
  let adds = 0;
  function draw() {
    document.getElementById('pop').innerHTML = `<flow-add-menu-popover-content>
      <mat-list-item>All</mat-list-item><mat-list-item>Uploads</mat-list-item>
      <button onclick="document.getElementById('file').click()">Upload media</button>
      <input aria-label="Search assets">
      ${items.map((it, i) => `<button role="option" class="asset-item${i === 0 ? ' asset-item-active' : ''}"
          aria-selected="false" onclick="pick(${i})"><span class="asset-title">${it.name}</span>
          ${it.ready ? '' : '<mat-spinner></mat-spinner>'}</button>`).join('')}
      <button id="add" onclick="adds++; chip(items[0].name)">Add to prompt</button>
    </flow-add-menu-popover-content>`;
  }
  function chip(name) {
    document.getElementById('chips').insertAdjacentHTML('beforeend',
      `<flow-ingredient-chip>${name}<button aria-label="Remove">x</button></flow-ingredient-chip>`);
    document.getElementById('pop').innerHTML = '';
  }
  function pick(i) { if (items[i].ready) chip(items[i].name); }
  function uploaded(name) {
    items.push({name, ready: false}); draw();
    setTimeout(() => { items[items.length - 1].ready = true; draw(); }, PROCESS_MS);
  }
</script>
"""


def test_chat_page_attach_new_upload_by_its_own_row(page, tmp_path):
    img = tmp_path / "s07.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
    page.set_content(ATTACH_PAGE_CHAT % {"process_ms": 3000})
    flow_ui._attach(page, img, flow_ui.Deadline(120))
    chips = [t.replace("x", "").strip() for t in page.locator(flow_ui.CHIP).all_inner_texts()]
    assert len(chips) == 1 and chips[0].startswith("fm-s07-"), chips  # never the highlighted "s08.png"
    assert page.evaluate("adds") == 0


def test_chat_page_attach_reuses_upload_without_add_button(page, tmp_path):
    img = tmp_path / "minh.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
    page.set_content(ATTACH_PAGE_CHAT % {"process_ms": 0})
    page.evaluate("n => items.push({name: n, ready: true})", flow_ui.upload_name(img))
    chosen = []
    page.on("filechooser", lambda fc: chosen.append(fc))
    flow_ui._attach(page, img, flow_ui.Deadline(60))
    chips = [t.replace("x", "").strip() for t in page.locator(flow_ui.CHIP).all_inner_texts()]
    assert chips == [flow_ui.upload_name(img)]
    assert not chosen and page.evaluate("adds") == 0


def test_chat_page_clear_prompt_removes_attached_pictures(page):
    page.set_content("""<flow-creative-agent-prompt-box><div class="ProseMirror" contenteditable="true"></div>
      <flow-ingredient-chip>a<button onclick="this.parentNode.remove()">x</button></flow-ingredient-chip>
      <flow-ingredient-chip>b<button onclick="this.parentNode.remove()">x</button></flow-ingredient-chip>
      </flow-creative-agent-prompt-box>""")
    flow_ui._clear_prompt(page)
    assert page.locator(flow_ui.CHIP).count() == 0


CHAT_FEED_PAGE = """
<flow-agent-chat-page><flow-chat-feed>
  <flow-chat-request-bubble>Make exactly 1 video.</flow-chat-request-bubble>
  <div class="agent-reply">I will generate 1 video.
    <flow-chat-media-gallery id="gal"></flow-chat-media-gallery></div>
</flow-chat-feed></flow-agent-chat-page>
<div class="cdk-overlay-container"></div>
<style>.cdk-overlay-container [role=menu] { display: block }</style>
<script>
  function render() {  // a fresh node every time, oldest first like the chat
    document.getElementById('gal').innerHTML = `
      <div class="media-card" aria-label="Old clip" data-tile-id="old"><flow-video-tile></flow-video-tile></div>
      <div class="media-card" aria-label="Pic" data-tile-id="img1"><flow-image-tile><img src="https://x/asb/1"></flow-image-tile></div>
      <div class="media-card" aria-label="New clip" data-tile-id="new" oncontextmenu="openMenu(); return false">
        <flow-video-tile></flow-video-tile></div>`;
  }
  render(); setInterval(render, 40);
  function openMenu() {
    document.querySelector('.cdk-overlay-container').innerHTML = `<div role="menu">
      <div role="menuitem" onclick="this.parentNode.insertAdjacentHTML('beforeend',
        '<div role=menuitem onclick=grab()>Original size</div>')">Download</div></div>`;
  }
  function grab() { fetch('https://flow-content.google/video/%(uuid)s'); }
</script>
"""


def test_chat_page_new_clip_downloads_from_its_right_click_menu(page, tmp_path):
    page.set_content(CHAT_FEED_PAGE % {"uuid": UUID})
    assert flow_ui._video_titles(page) == ["New clip", "Old clip"]  # newest first
    assert flow_ui._new_tile(page, ["Old clip"]) == "New clip"
    out = tmp_path / "s03.mp4"
    assert _poll(page, out)
    assert out.read_bytes() == MP4 and flow_ui.LAST_MEDIA["id"] == UUID


def test_chat_page_images_use_their_tile_id(page):
    page.set_content(CHAT_FEED_PAGE % {"uuid": UUID})
    assert flow_ui._new_images(page, []) == [("img1", "https://x/asb/1")]


def test_chat_page_bubbles_are_request_then_agent_turn(page):
    page.set_content(CHAT_FEED_PAGE % {"uuid": UUID})
    texts = flow_ui._bubble_texts(page)
    assert len(texts) == 2 and texts[0].startswith("Make exactly") and texts[1].startswith("I will generate")


SETTINGS_DIALOG_PAGE = """
<flow-creative-agent-prompt-box>
  <button aria-label="Agent settings, Standard" onclick="pop()">Standard</button>
  <div class="ProseMirror">.</div>
</flow-creative-agent-prompt-box>
<div id="over"></div>
<script>
  let outputs = 'x1';
  const over = document.getElementById('over');
  function pop() { over.innerHTML = '<button onclick="dialog()">Image defaults</button>'; }
  function dialog() { over.innerHTML = `<flow-settings-dialog><button aria-label="Close" onclick="over.innerHTML=''">x</button>
    <flow-toggles aria-label="Number of outputs">` + ['x1','x2','x3','x4'].map(v =>
    `<button role="radio" aria-checked="${v === outputs}" onclick="outputs='${v}';dialog()">${v}</button>`).join('') +
    '</flow-toggles></flow-settings-dialog>'; }
</script>
"""


def test_image_defaults_dialog_is_set_to_four_outputs_and_closed(page):
    page.set_content(SETTINGS_DIALOG_PAGE)
    flow_ui._set_image_outputs(page)
    assert page.evaluate("outputs") == "x4"
    assert page.locator(flow_ui.SETTINGS_DIALOG).count() == 0
