"""Muse videos are asked for in a side chat, never in the main chat."""
import pytest

from filmmaker import muse_ui

THREAD = "https://muse.ai/thread/abc123"


class Loc:
    def __init__(self, page, sel):
        self.page, self.sel, self.first = page, sel, self

    def wait_for(self, **kw):
        pass

    def click(self, **kw):
        if not self.page.has_button:
            raise TimeoutError("no button")
        self.page.url = "https://muse.ai/thread/new"
        self.page.opened += 1


class Page:
    def __init__(self, has_button=True, gone=False):
        self.url, self.opened, self.visits = "about:blank", 0, []
        self.has_button, self.gone = has_button, gone

    def goto(self, url, **kw):
        self.visits.append(url)
        self.url = muse_ui.MUSE + "/" if self.gone else url

    def locator(self, sel):
        return Loc(self, sel)

    def wait_for_url(self, pattern, **kw):
        assert "/thread/" in self.url

    def screenshot(self, path):
        pass


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(muse_ui, "NO_CHAT_SHOTS", tmp_path)
    monkeypatch.setitem(muse_ui.FAIL_SHOTS, "dir", None)
    monkeypatch.setitem(muse_ui.SIDE_CHAT, "url", None)


def test_first_video_opens_a_new_side_chat():
    page = Page()
    muse_ui._open_side_chat(page, None)
    assert page.opened == 1 and page.url.endswith("/thread/new")


def test_next_video_goes_back_to_the_same_side_chat():
    muse_ui.SIDE_CHAT["url"] = THREAD
    page = Page()
    muse_ui._open_side_chat(page, None)
    assert page.visits == [THREAD] and page.opened == 0


def test_side_chat_that_is_gone_is_replaced():
    muse_ui.SIDE_CHAT["url"] = THREAD
    page = Page(gone=True)
    muse_ui._open_side_chat(page, None)
    assert page.opened == 1 and muse_ui.SIDE_CHAT["url"] is None


def test_no_side_chat_button_sends_nothing():
    with pytest.raises(muse_ui.Fail) as e:
        muse_ui._open_side_chat(Page(has_button=False), None)
    assert e.value.code == muse_ui.EXIT_DRIFT and not e.value.spent


def test_new_chat_has_no_address_yet():
    page = Page()
    page.url = "https://muse.ai/thread/new"
    assert muse_ui._thread_url(page) is None
    page.url = THREAD + "?x=1"
    assert muse_ui._thread_url(page) == THREAD


class Row:
    def __init__(self, page):
        self.page = page

    def nth(self, i):
        assert i == 1  # the newest side chat, below the main chat
        return self

    def click(self, **kw):
        self.page.url = THREAD

    def inner_text(self):
        return self.page.text


class SidebarPage:
    def __init__(self, text):
        self.url, self.text = "https://muse.ai/thread/new", text

    def locator(self, sel):
        return Row(self)


def test_address_is_read_from_the_sidebar_when_the_new_chat_keeps_none():
    assert muse_ui._side_chat_url(SidebarPage("... our marker ..."), "our marker") == THREAD


def test_another_side_chat_is_not_taken_for_ours(monkeypatch):
    monkeypatch.setattr(muse_ui, "_wait_for", lambda fn, seconds: bool(fn()))
    assert muse_ui._side_chat_url(SidebarPage("someone else's chat"), "our marker") is None
