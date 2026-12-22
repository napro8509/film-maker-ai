"""Flow since 2026-12-21: no side panel; "New chat" in the left rail opens /project/<id>/chat/new."""
from __future__ import annotations

from filmmaker import flow_ui


class Loc:
    def __init__(self, page, sel, text=None):
        self.page, self.sel, self.text = page, sel, text

    first = property(lambda self: self)

    def count(self):
        return self.page.present(self.sel)

    def is_visible(self):
        return self.count() > 0

    def click(self, **_kw):
        self.page.clicks.append(self.sel)
        if self.sel == flow_ui.NEW_CHAT_BTN:
            self.page.url = "https://flow.google.com/project/p/chat/new"


class Page:
    def __init__(self, has_new_chat=True):
        self.has_new_chat, self.clicks = has_new_chat, []
        self.url = "https://flow.google.com/project/p"

    def locator(self, sel, has_text=None):
        return Loc(self, sel, has_text)

    def present(self, sel):
        return int({flow_ui.NEW_CHAT_BTN: self.has_new_chat, flow_ui.EDITOR: True}.get(sel, False))


def test_new_session_opens_the_chat_page(monkeypatch):
    monkeypatch.setattr(flow_ui.time, "sleep", lambda _s: None)
    page = Page()
    flow_ui._new_session(page)
    assert page.clicks == [flow_ui.NEW_CHAT_BTN]
    assert page.url.endswith("/chat/new")


def test_offer_on_the_compact_card_is_read_too():
    for text, want in [("Would you like me to kick off this 1 video generation, costing 5 credits?", ("1", "5")),
                       ("Generate 1 video, costing 5 credits?", ("1", "5")),
                       ("kick off these 2 video generations, costing 10 credits?", ("2", "10"))]:
        assert flow_ui.CREDIT_RE.search(text).groups() == want


def test_step_lines_are_not_the_agents_words():
    text = ("Worked for 1s\nexpand_more\n\nI'll generate 1 video.\n\nWould you like me to kick off this 1 video "
            "generation, costing 5 credits?\n\ncheck\nApprove\nclose\nReject\nWorked\nexpand_more\n\n"
            "Your video generation has started.\nThinking · 4s")
    clean = flow_ui.strip_steps(text)
    assert clean.startswith("I'll generate") and "Worked" not in clean and "Thinking" not in clean
    assert flow_ui.promised_without_offer(clean)
    assert flow_ui.after_offer(clean).strip() == "Your video generation has started."
