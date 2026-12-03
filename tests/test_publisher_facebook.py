from filmmaker import publisher as P


def _fake(calls, states, thumb_error=False):
    def http(url, **kw):
        calls.append((url, kw))
        if url.endswith("?fields=status"):
            return 200, {}, {"status": states.pop(0)}
        if url.endswith("/thumbnails"):
            if thumb_error:
                raise P.PublishError("HTTP 403: (#200)")
            return 200, {}, {"success": True}
        return 200, {}, {"video_id": "42", "success": True}
    return http


def _files(tmp_path):
    video, thumb = tmp_path / "final.mp4", tmp_path / "thumbnail.jpg"
    video.write_bytes(b"video")
    thumb.write_bytes(b"jpegbytes")
    return video, thumb


def test_cover_is_set_after_processing(tmp_path):
    _, thumb = _files(tmp_path)
    calls, waits = [], []
    states = [{"video_status": "processing"}, {"video_status": "ready"}]
    assert P.set_facebook_thumbnail("42", thumb, access_token="t", http_fn=_fake(calls, states),
                                    sleep_fn=waits.append, log=lambda _: None)
    url, kw = calls[-1]
    assert url.endswith("/42/thumbnails") and waits == [5]
    assert b'name="is_preferred"\r\n\r\ntrue' in kw["data"] and b"jpegbytes" in kw["data"]


def test_rejected_cover_does_not_fail_the_reel(tmp_path):
    video, thumb = _files(tmp_path)
    logs = []
    info = P.upload_facebook_reel(
        video, page_id="1", access_token="t", title="a", description="b", thumbnail_path=thumb,
        http_fn=_fake([], [{"video_status": "ready"}], thumb_error=True), log=logs.append)
    assert info["video_id"] == "42" and info["thumbnail_uploaded"] is False
    assert any("pages_manage_engagement" in m for m in logs)


def test_page_token_is_resolved_from_user_token():
    def http(url, **kw):
        return 200, {}, {"data": [{"id": "1", "access_token": "page"}]}
    assert P.resolve_page_token("1", "user", http_fn=http) == "page"
