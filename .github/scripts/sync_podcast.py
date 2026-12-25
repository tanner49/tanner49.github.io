"""Render the podcast page from official feeds; retain the published page on failure."""
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
FEED = 'https://api.substack.com/feed/podcast/11018089.rss'
PUBLICATION_FEED = 'https://thewhiteboxpodcast.substack.com/feed'
APPLE_SHOW_ID = 6832640751
APPLE_CATALOG = (f'https://itunes.apple.com/lookup?id={APPLE_SHOW_ID}'
                 '&entity=podcastEpisode&country=US&limit=200')
NS = {'itunes': 'http://www.itunes.com/dtds/podcast-1.0.dtd'}

class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(); self.parts = []
    def handle_data(self, data):
        self.parts.append(data)

def plain(value):
    parser = PlainText(); parser.feed(value or '')
    return ' '.join(' '.join(parser.parts).split())

def fetch(url):
    request = urllib.request.Request(url, headers={
        'User-Agent': 'WhiteBoxPodcastSite/1.0',
        'Accept': 'application/rss+xml, application/xml, text/xml;q=0.9',
    })
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                channel = ET.fromstring(response.read()).find('channel')
            if channel is None:
                raise ValueError('Feed has no RSS channel')
            return channel
        except (urllib.error.URLError, TimeoutError, ET.ParseError, ValueError) as error:
            if isinstance(error, urllib.error.HTTPError) and error.code not in {
                    403, 408, 429, 500, 502, 503, 504}:
                raise
            if attempt == 2:
                raise
            print(f'RSS request failed ({error}); retrying {url}.')
            time.sleep(2 ** attempt)


def audio_items(channel):
    return [item for item in channel.findall('item')
            if item.find('enclosure') is not None
            and item.find('enclosure').get('type', '').startswith('audio/')]


def https_url(value):
    if not isinstance(value, str):
        raise ValueError('Missing HTTPS URL')
    parsed = urlsplit(value)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None:
        raise ValueError('Expected an HTTPS URL')
    return value


def apple_catalog_channel():
    request = urllib.request.Request(APPLE_CATALOG, headers={
        'User-Agent': 'WhiteBoxPodcastSite/1.0',
        'Accept': 'application/json',
    })
    with urllib.request.urlopen(request, timeout=20) as response:
        records = json.load(response)['results']
    show = next((row for row in records if row.get('kind') == 'podcast'
                 and row.get('collectionId') == APPLE_SHOW_ID
                 and row.get('feedUrl') == FEED), None)
    if show is None:
        raise ValueError('Apple catalog did not identify the expected podcast')
    channel = ET.Element('channel')
    ET.SubElement(channel, '{' + NS['itunes'] + '}image', href=https_url(show['artworkUrl600']))
    ET.SubElement(channel, '{' + NS['itunes'] + '}subtitle').text = (
        'Telling the stories of the secret systems that run the modern world.')
    seen = set()
    for row in records:
        if (row.get('kind') != 'podcast-episode'
                or row.get('collectionId') != APPLE_SHOW_ID
                or row.get('episodeContentType') != 'audio'):
            continue
        track_id = row['trackId']
        if track_id in seen:
            continue
        seen.add(track_id)
        published = datetime.fromisoformat(row['releaseDate'].replace('Z', '+00:00'))
        title = row['trackName'].strip()
        if not title or published.tzinfo is None:
            raise ValueError('Invalid Apple episode title or release date')
        episode_link = https_url(row['trackViewUrl'])
        if urlsplit(episode_link).hostname != 'podcasts.apple.com':
            raise ValueError('Apple catalog returned an unexpected episode page')
        episode = ET.SubElement(channel, 'item')
        ET.SubElement(episode, 'title').text = title
        ET.SubElement(episode, 'link').text = episode_link
        ET.SubElement(episode, 'pubDate').text = format_datetime(published)
        ET.SubElement(episode, 'description').text = (
            row.get('shortDescription') or row.get('description') or '')
        duration = row.get('trackTimeMillis') or 0
        ET.SubElement(episode, '{' + NS['itunes'] + '}duration').text = str(max(0, duration // 1000))
        ET.SubElement(episode, 'enclosure', type='audio/mpeg',
                      url=https_url(row['episodeUrl']))
    if not seen or len(seen) < (show.get('trackCount') or 0):
        raise ValueError('Apple catalog did not return the full audio episode list')
    return channel


def podcast_channel():
    errors = []
    for source in (FEED, PUBLICATION_FEED):
        try:
            channel = fetch(source)
            if not audio_items(channel):
                raise ValueError('No audio episodes found')
            return channel, source
        except (urllib.error.URLError, TimeoutError, ET.ParseError, ValueError) as error:
            errors.append(f'{source}: {error}')
            print(f'Podcast feed unavailable: {source}: {error}')
    try:
        channel = apple_catalog_channel()
    except (OSError, KeyError, TypeError, AttributeError, ValueError) as error:
        errors.append(f'Apple Podcasts catalog: {error}')
    else:
        print('Using Apple Podcasts catalog after both Substack feeds failed.')
        return channel, APPLE_CATALOG
    raise RuntimeError('All podcast metadata sources failed; keeping the existing page. '
                       + '; '.join(errors))

def url(value):
    return escape(https_url(value), quote=True)

def render():
    channel, source = podcast_channel()
    try:
        summary_channel = fetch(PUBLICATION_FEED) if source == FEED else channel
        summaries = {i.findtext('link'): plain(i.findtext('description'))
                     for i in summary_channel.findall('item')}
    except Exception:
        summaries = {}
    items = audio_items(channel)
    if not items:
        raise ValueError('No audio episodes found; refusing to replace the page')
    items.sort(key=lambda i: parsedate_to_datetime(i.findtext('pubDate')), reverse=True)
    episode_link_label = ('Open in Apple Podcasts' if source == APPLE_CATALOG
                          else 'Episode &amp; show notes')
    cards = []
    for n, item in enumerate(items):
        title = escape(item.findtext('title'))
        link = item.findtext('link')
        published = parsedate_to_datetime(item.findtext('pubDate')).astimezone(timezone.utc)
        raw_duration = item.findtext('itunes:duration', '', NS)
        parts = raw_duration.split(':')
        seconds = sum(int(v) * 60 ** i for i, v in enumerate(reversed(parts))) if all(v.isdigit() for v in parts) else 0
        duration = f'{seconds // 3600} hr {seconds % 3600 // 60} min' if seconds >= 3600 else f'{seconds // 60} min'
        description = summaries.get(link) or plain(item.findtext('description'))
        description = re.sub(r'^Listen now \([^)]*\)\s*\|\s*', '', description)
        enclosure = url(item.find('enclosure').get('url'))
        transcript = item.find('{https://podcastindex.org/namespace/1.0}transcript')
        transcript_link = f'<a href="{url(transcript.get("url"))}">Transcript ↗</a>' if transcript is not None else ''
        cards.append(f'''<article class="episode" aria-labelledby="episode-{n}">
          <div class="episode-meta"><span>{'LATEST EPISODE' if n == 0 else 'EPISODE'}</span><time datetime="{published.date()}">{published.strftime('%b %d, %Y')}</time>{f'<span>{duration}</span>' if seconds else ''}</div>
          <h3 id="episode-{n}">{title}</h3><p class="episode-description">{escape(description)}</p>
          <audio controls preload="none" aria-label="Listen to {title}"><source src="{enclosure}" type="audio/mpeg">Your browser does not support audio. <a href="{enclosure}">Listen to the episode</a>.</audio>
          <div class="episode-links"><a href="{url(link)}">{episode_link_label} ↗</a>{transcript_link}</div>
        </article>''')
    template = (ROOT / '.github/templates/podcast.html').read_text(encoding='utf-8')
    rendered = template.replace('{{EPISODES}}', '\n'.join(cards)).replace('{{ARTWORK}}', url(channel.find('itunes:image', NS).get('href')))
    rendered = rendered.replace('{{DESCRIPTION}}', escape(plain(channel.findtext('itunes:subtitle', '', NS))))
    destination = ROOT / 'podcast/index.html'
    temporary = destination.with_suffix('.html.tmp')
    temporary.write_text(rendered, encoding='utf-8')
    temporary.replace(destination)
    print(f'Rendered {len(items)} podcast episode(s).')

if __name__ == '__main__':
    render()
