"""Thin MediaWiki API client: list a user's contributions and fetch diffs and thumbnails.

No authentication required. Uses formatversion=2 for clean JSON shapes.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .models import DiffContent, Edit

log = logging.getLogger(__name__)

# Safety valve: never page through more than this many contributions in one run.
_HARD_CAP = 5000
_PAGE_SIZE = 500
_MAX_THUMBNAILS = 5
_MAX_THUMB_BYTES = 2 * 1024 * 1024
_THUMB_HOSTS = ('https://thumb.wikimedia.org/', 'https://upload.wikimedia.org/')

# Retry transient failures (429 rate-limit, 5xx) with exponential backoff,
# honouring any Retry-After header. GitHub-hosted runners share IPs that the
# Wikimedia API rate-limits, so this is essential for unattended runs.
_RETRY = Retry(
    total=5,
    backoff_factor=2.0,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset({'GET'}),
    respect_retry_after_header=True,
)


@dataclass(frozen=True)
class Thumbnail:
    mime: str
    body: bytes
    source_url: str | None


def _past_boundary(edit: Edit, since_revid: int | None, cutoff: datetime | None) -> bool:
    """True once a newest-first scan has passed the caller's stop conditions."""
    if since_revid is not None and edit.revid <= since_revid:
        return True
    return cutoff is not None and edit.timestamp < cutoff


class Wikipedia:
    def __init__(self, host: str, user_agent: str, session: requests.Session | None = None, timeout: int = 30):
        self.host = host
        self.api_url = f'https://{host}/w/api.php'
        self.timeout = timeout
        if session is None:
            session = requests.Session()
            session.mount('https://', HTTPAdapter(max_retries=_RETRY))
        session.headers.update({'User-Agent': user_agent})
        self.session = session

    def _get(self, params: dict) -> dict:
        params = {**params, 'format': 'json', 'formatversion': '2'}
        resp = self.session.get(self.api_url, params=params, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if 'error' in data:
            raise RuntimeError(f'MediaWiki API error: {data["error"]}')
        return data

    def iter_contributions(
        self,
        username: str,
        since_revid: int | None = None,
        cutoff: datetime | None = None,
    ) -> Iterator[Edit]:
        """Yield the user's edits newest-first.

        Stops at (and excludes) ``since_revid``, or once edits are older than
        ``cutoff``, or after the hard cap. The caller decides ordering/batching.
        """
        for item in self._iter_raw_contributions(username):
            edit = Edit.from_api(item, self.host)
            if _past_boundary(edit, since_revid, cutoff):
                return
            yield edit

    def _iter_raw_contributions(self, username: str) -> Iterator[dict]:
        """Page through raw usercontribs items, newest-first, bounded by the hard cap."""
        params = {
            'action': 'query',
            'list': 'usercontribs',
            'ucuser': username,
            'ucprop': 'ids|title|timestamp|comment|sizediff|flags',
            'uclimit': str(_PAGE_SIZE),
        }
        seen = 0
        uccontinue: str | None = None
        while True:
            page_params = dict(params)
            if uccontinue:
                page_params['uccontinue'] = uccontinue
            data = self._get(page_params)
            for item in data.get('query', {}).get('usercontribs', []):
                yield item
                seen += 1
                if seen >= _HARD_CAP:
                    log.warning('Hit hard cap of %d contributions; stopping pagination.', _HARD_CAP)
                    return
            cont = data.get('continue')
            uccontinue = cont.get('uccontinue') if cont else None
            if not uccontinue:
                return

    def fetch_diff(self, edit: Edit) -> DiffContent:
        """Fetch the change for an edit, propagating request and API failures."""
        if edit.parentid and not edit.is_new:
            data = self._get(
                {
                    'action': 'compare',
                    'fromrev': edit.parentid,
                    'torev': edit.revid,
                    'prop': 'diff',
                }
            )
            body = data.get('compare', {}).get('body')
            return DiffContent('diff', body) if body else DiffContent('unavailable')

        # New page (no parent revision): show the created wikitext as added content.
        data = self._get(
            {
                'action': 'parse',
                'oldid': edit.revid,
                'prop': 'wikitext',
            }
        )
        wikitext = data.get('parse', {}).get('wikitext')
        return DiffContent('newpage', wikitext) if wikitext else DiffContent('unavailable')

    def fetch_thumbnails(self, titles: list[str]) -> Iterator[Thumbnail]:
        """Ask the source wiki for Wikimedia thumbnails, including shared Commons files."""
        if not titles:
            return
        try:
            data = self._get(
                {
                    'action': 'query',
                    'prop': 'imageinfo',
                    'titles': '|'.join(titles[:_MAX_THUMBNAILS]),
                    'redirects': 1,
                    'iiprop': 'url',
                    'iiurlwidth': 500,
                }
            )
        except (requests.RequestException, RuntimeError) as exc:
            log.warning('Thumbnail lookup failed on %s: %s', self.host, exc)
            return

        for page in data.get('query', {}).get('pages', []):
            # Shared files may be marked "missing" locally but still have imageinfo.
            if not page.get('imageinfo'):
                continue
            try:
                thumbnail = self._download_thumbnail(page['imageinfo'][0])
            except requests.RequestException as exc:
                log.warning('Thumbnail download failed for %s: %s', page.get('title'), exc)
                continue
            if thumbnail:
                yield thumbnail

    def _download_thumbnail(self, info: dict) -> Thumbnail | None:
        url = info.get('thumburl') or ''
        if not url.startswith(_THUMB_HOSTS):
            return None
        with self.session.get(url, timeout=self.timeout, stream=True, allow_redirects=False) as response:
            response.raise_for_status()
            mime = response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
            if response.status_code != 200 or mime not in {'image/jpeg', 'image/png', 'image/gif'}:
                return None
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                body.extend(chunk)
                if len(body) > _MAX_THUMB_BYTES:
                    return None
            return Thumbnail(mime, bytes(body), info.get('descriptionurl')) if body else None
