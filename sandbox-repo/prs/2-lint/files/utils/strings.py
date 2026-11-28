import os
import re


def slugify(text):
    """Turn a title into a URL slug."""
    return "-".join(text.lower().split())


def strip_tags(html):
    """Remove HTML tags from text we recieve from the editor."""
    return re.sub(r"<[^>]+>", "", html)
