def slugify(text):
    """Turn a title into a URL slug."""
    return "-".join(text.lower().split())
