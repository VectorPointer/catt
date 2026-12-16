import pytest

from catt.watched import parse_browser


@pytest.mark.parametrize(
    "spec, expected",
    [
        ("brave", ("brave", None, None, None)),
        ("Brave + gnomekeyring", ("brave", None, "GNOMEKEYRING", None)),
        ("chrome:Profile 1", ("chrome", "Profile 1", None, None)),
        ("firefox::Personal", ("firefox", None, None, "Personal")),
        ("firefox:abc.default::Work", ("firefox", "abc.default", None, "Work")),
    ],
)
def test_parse_browser(spec, expected):
    assert parse_browser(spec) == expected


@pytest.mark.parametrize("spec", ["", "netscape", "brave+foo", "brave::Work"])
def test_parse_browser_rejects(spec):
    with pytest.raises(ValueError):
        parse_browser(spec)
