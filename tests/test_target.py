import pytest

from x_thread_md.target import status_target

ID = "2000000000000000001"


@pytest.mark.parametrize(
    "url,expected",
    [
        (f"https://x.com/sample_user/status/{ID}", ("sample_user", ID)),
        (f"https://twitter.com/sample_user/status/{ID}", ("sample_user", ID)),
        (f"https://www.x.com/sample_user/status/{ID}", ("sample_user", ID)),
        (f"https://mobile.twitter.com/sample_user/statuses/{ID}", ("sample_user", ID)),
        (f"https://m.x.com/sample_user/status/{ID}", ("sample_user", ID)),
        (f"https://x.com/sample_user/status/{ID}?s=20&t=xyz", ("sample_user", ID)),
        (f"https://fxtwitter.com/sample_user/status/{ID}", ("sample_user", ID)),
        (f"https://vxtwitter.com/sample_user/status/{ID}", ("sample_user", ID)),
        (f"https://api.fxtwitter.com/sample_user/status/{ID}", ("sample_user", ID)),
        (
            "https://publish.twitter.com/oembed?url=https%3A%2F%2Fx.com%2F"
            f"sample_user%2Fstatus%2F{ID}",
            ("sample_user", ID),
        ),
        (ID, (None, ID)),
    ],
)
def test_accepted_targets(url, expected):
    assert status_target(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/sample_user",
        "https://x.com/home",
        "https://example.com/sample_user/status/123",
        "not a url",
        "",
        "https://fxtwitter.com/sample_user",
    ],
)
def test_rejected_targets(url):
    assert status_target(url) is None
