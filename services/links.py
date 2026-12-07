import re
from hashlib import sha256
from urllib.parse import urlsplit

DOMAINS = {
    'instagram.com': 'instagram', 'tiktok.com': 'tiktok',
    'youtube.com': 'youtube', 'youtu.be': 'youtube',
    'facebook.com': 'facebook', 'fb.watch': 'facebook',
    'twitter.com': 'twitter', 'x.com': 'twitter',
}


def extract_link(content):
    for match in re.finditer(r'https?://[^\s<>]+', content, re.IGNORECASE):
        url = match.group().rstrip('.,!?;:)\'"')
        try:
            host = (urlsplit(url).hostname or '').lower()
        except ValueError:
            continue
        for domain, platform in DOMAINS.items():
            if host == domain or host.endswith('.' + domain):
                return url, platform
    return None


def media_cache_key(url, platform):
    parts = urlsplit(url)
    if platform == "instagram":
        post = re.fullmatch(r"/(reels?|p|tv)/([A-Za-z0-9_-]+)/?", parts.path, re.IGNORECASE)
        if post:
            kind, shortcode = post.groups()
            kind = "reel" if kind.lower() == "reels" else kind.lower()
            return sha256(f"instagram/{kind}/{shortcode}".encode()).hexdigest()
    normalized = parts._replace(netloc=parts.netloc.lower(), fragment="").geturl()
    return sha256(normalized.encode()).hexdigest()
