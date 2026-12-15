"""The small text file written into a spanning folder on every account it is spread over.

Kept in its own tiny module (no imports) so the local scan, cloud verify and the upload code can
all agree on its name without importing each other."""
import re

MARKER_PREFIX = "_READ ME - part "
MARKER_GLOB = "_READ ME - part *.txt"          # for rclone --exclude (a space needs no escaping)
_MARKER_RE = re.compile(r"^_READ ME - part (\d+) of (\d+)\.txt$")


def marker_name(part_no, part_count):
    return "%s%d of %d.txt" % (MARKER_PREFIX, int(part_no), int(part_count))


def parse_marker(name):
    """(part_no, part_count) when name is a marker file name, else None."""
    m = _MARKER_RE.match(name or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def is_marker(name):
    return parse_marker(name) is not None
