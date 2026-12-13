def accepts(header, coding):
    """True when the Accept-Encoding header lists `coding` with q > 0."""
    for part in (header or '').split(','):
        name, *params = [p.strip() for p in part.split(';')]
        if name.lower() == coding:
            q = [p[2:] for p in params if p.lower().startswith('q=')]
            return not q or float(q[0]) > 0
    return False
