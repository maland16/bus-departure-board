"""The reported version, and that every kind of version tools/version.sh prints works as a firmware version."""

import pytest

from busboard.boards import VERSION_RE
from busboard.version import read_version


def test_read_version(tmp_path):
    path = tmp_path / "VERSION"
    assert read_version(path) == "unknown"
    path.write_text("")
    assert read_version(path) == "unknown"
    path.write_text("1.2.0\n")
    assert read_version(path) == "1.2.0"


@pytest.mark.parametrize("ver", ["1.2.0", "1.2.0-dev.3.g4a91625", "1.10.12-dev.123.g4a91625.dirty",
                                 "1.10.12-dev.123.d1220150606"])
def test_firmware_versions_are_accepted(ver):
    assert VERSION_RE.match(ver)
