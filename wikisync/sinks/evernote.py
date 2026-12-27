"""Evernote sink — one note per edit via the Evernote Cloud API.

Authenticates with a *developer token* (Premium accounts can mint one), so there
is no interactive OAuth at runtime. We drive the generated Thrift ``NoteStore``
client directly, which avoids the SDK's ``oauth2`` dependency and works on
modern Python.
"""

from __future__ import annotations

import hashlib
import logging
from xml.sax.saxutils import escape, quoteattr

import thrift.protocol.TBinaryProtocol as TBinaryProtocol
import thrift.transport.THttpClient as THttpClient
from evernote.edam.error.ttypes import EDAMUserException
from evernote.edam.notestore import NoteStore
from evernote.edam.notestore.ttypes import NoteFilter, NotesMetadataResultSpec
from evernote.edam.type.ttypes import Data, Note, NoteAttributes, Notebook, Resource, ResourceAttributes
from evernote.edam.userstore import UserStore

from .. import render
from ..config import env_bool, wikipedia_user_agent
from ..models import DiffContent, Edit
from ..wikipedia import Wikipedia
from .base import Sink

log = logging.getLogger(__name__)

_ENML_HEADER = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE en-note SYSTEM "http://xml.evernote.com/pub/enml2.dtd">\n'
)
# Keep notes comfortably under Evernote's 5 MB ENML limit.
_MAX_DIFF_CHARS = 400_000
_REPO_URL = 'https://github.com/vitaly-zdanevich/wikipedia_diffs_to_evernote'


def _esc(text: str) -> str:
    return escape(text or '')


def _attr(value: str) -> str:
    # quoteattr returns the value *with* surrounding quotes, XML-escaped.
    return quoteattr(value or '')


def _size_color(sizediff: int) -> str:
    if sizediff > 0:
        return '#187a18'
    if sizediff < 0:
        return '#a11111'
    return '#555555'


def _search_phrase(value: str) -> str:
    """Escape a value embedded in an Evernote quoted search term."""
    return value.replace('\\', '\\\\').replace('"', '\\"')


class _EvernoteProtocol(TBinaryProtocol.TBinaryProtocol):
    """evernote3 encodes text itself and uses the same Thrift fields for raw image bytes."""

    # Standalone Thrift splits binary and text; the copy bundled with evernote3
    # already reads and writes bytes via readString/writeString.
    if hasattr(TBinaryProtocol.TBinaryProtocol, 'readBinary'):
        readString = TBinaryProtocol.TBinaryProtocol.readBinary

        def writeString(self, value):
            self.writeBinary(value.encode('utf-8') if isinstance(value, str) else value)


class EvernoteSink(Sink):
    name = 'evernote'

    def __init__(self, token, notebook=None, service_host='www.evernote.com', dedup=True, tags=None, user_agent=None):
        self.token = token
        self.notebook_name = notebook
        self.service_host = service_host
        self.dedup = dedup
        self.tags = tags or []
        self.user_agent = wikipedia_user_agent(user_agent)
        self._note_store = None
        self._notebook_guid = None

    @classmethod
    def from_env(cls, env, dedup):
        token = (env.get('EVERNOTE_DEV_TOKEN') or '').strip()
        if not token:
            raise SystemExit("EVERNOTE_DEV_TOKEN is required for the 'evernote' sink.")
        if env_bool(env.get('EVERNOTE_SANDBOX')):
            service_host = 'sandbox.evernote.com'
        else:
            service_host = (env.get('EVERNOTE_SERVICE_HOST') or 'www.evernote.com').strip()
        tags = [t.strip() for t in (env.get('EVERNOTE_TAGS') or '').split(',') if t.strip()]
        return cls(
            token=token,
            notebook=(env.get('EVERNOTE_NOTEBOOK') or '').strip() or None,
            service_host=service_host,
            dedup=dedup,
            tags=tags,
            user_agent=env.get('WIKIPEDIA_USER_AGENT'),
        )

    # --- Thrift plumbing --------------------------------------------------
    def _store(self) -> NoteStore.Client:
        if self._note_store is None:
            user_store_uri = f'https://{self.service_host}/edam/user'
            user_store = UserStore.Client(_EvernoteProtocol(THttpClient.THttpClient(user_store_uri)))
            note_store_url = user_store.getNoteStoreUrl(self.token)
            self._note_store = NoteStore.Client(_EvernoteProtocol(THttpClient.THttpClient(note_store_url)))
        return self._note_store

    def _resolve_notebook(self) -> str | None:
        if self.notebook_name is None:
            return None
        if self._notebook_guid is None:
            store = self._store()
            for notebook in store.listNotebooks(self.token):
                if notebook.name == self.notebook_name:
                    self._notebook_guid = notebook.guid
                    break
            else:
                created = store.createNotebook(self.token, Notebook(name=self.notebook_name))
                self._notebook_guid = created.guid
                log.info('Created Evernote notebook %r', self.notebook_name)
        return self._notebook_guid

    # --- Sink API ---------------------------------------------------------
    def exists(self, edit: Edit) -> bool:
        if not self.dedup:
            return False
        try:
            terms = [f'sourceURL:"{_search_phrase(url)}"' for url in edit.dedup_urls]
            note_filter = NoteFilter(words='any: ' + ' '.join(terms))
            result = self._store().findNotesMetadata(
                self.token, note_filter, 0, 1, NotesMetadataResultSpec(includeTitle=False)
            )
            return (result.totalNotes or 0) > 0
        except EDAMUserException as exc:
            log.warning('Evernote dedup search failed (%s); will create anyway.', exc)
            return False

    def export(self, edit: Edit, diff: DiffContent, title: str) -> None:
        note = Note()
        note.title = title
        resources = self._image_resources(edit, diff)
        if resources:
            note.resources = resources
        note.content = self._build_enml(edit, diff, resources)
        attributes = NoteAttributes()
        attributes.sourceURL = edit.diff_url
        attributes.sourceApplication = 'diffs_to_evernote'
        note.attributes = attributes
        notebook_guid = self._resolve_notebook()
        if notebook_guid:
            note.notebookGuid = notebook_guid
        if self.tags:
            note.tagNames = list(self.tags)
        self._store().createNote(self.token, note)

    def _image_resources(self, edit: Edit, diff: DiffContent) -> list[Resource]:
        titles = render.added_image_titles(diff)
        if not titles:
            return []
        wiki = Wikipedia(edit.host, self.user_agent, timeout=10)
        resources = {}
        for image in wiki.fetch_thumbnails(titles):
            # Evernote requires the binary MD5 in Data and its hex form in en-media.
            digest = hashlib.md5(image.body, usedforsecurity=False).digest()
            resources[digest] = Resource(
                data=Data(body=image.body, size=len(image.body), bodyHash=digest),
                mime=image.mime,
                attributes=ResourceAttributes(sourceURL=image.source_url),
            )
        return list(resources.values())

    # --- ENML construction ------------------------------------------------
    def _build_enml(self, edit: Edit, diff: DiffContent, resources: list[Resource] | None = None) -> str:
        sign_color = _size_color(edit.sizediff)
        flags = []
        if edit.is_new:
            flags.append('new page')
        if edit.is_minor:
            flags.append('minor')
        flag_text = f' · {", ".join(flags)}' if flags else ''

        header = (
            '<div style="font-size:15px;margin-bottom:6px;">'
            + f'<b><a href={_attr(edit.page_url)}>{_esc(edit.title)}</a></b></div>'
        )
        meta = (
            '<div style="margin-bottom:4px;">'
            + f'<span style="color:{sign_color};font-weight:bold;">{edit.sizediff:+d} bytes</span>'
            + f'{_esc(flag_text)}</div>'
        )
        parts = [header, meta]
        if edit.comment:
            parts.append(f'<div style="margin-bottom:4px;">Summary: <i>{_esc(edit.comment)}</i></div>')
        for resource in resources or []:
            parts.append(f'<div><en-media type={_attr(resource.mime)} hash="{resource.data.bodyHash.hex()}"/></div>')
        parts.append(self._render_diff(diff))
        parts.append(
            '<div style="font-size:10px;color:#777777;margin-top:12px;">'
            + f'Note created by <a href={_attr(_REPO_URL)}>wikipedia_diffs_to_evernote</a></div>'
        )
        return _ENML_HEADER + '<en-note>' + ''.join(parts) + '</en-note>'

    def _render_diff(self, diff: DiffContent) -> str:
        if diff.kind == 'diff' and diff.html:
            try:
                xhtml = render.diff_rows_to_xhtml(diff.html)
            except Exception as exc:
                log.warning('Diff render failed (%s); see the note source URL.', exc)
                return '<div><i>Diff could not be rendered inline — open the source URL in note info.</i></div>'
            if len(xhtml) > _MAX_DIFF_CHARS:
                return '<div><i>Diff is too large to embed — open the source URL in note info.</i></div>'
            return xhtml
        if diff.kind == 'newpage' and diff.html:
            text = diff.html
            if len(text) > _MAX_DIFF_CHARS:
                text = text[:_MAX_DIFF_CHARS] + '\n… (truncated)'
            return (
                '<div style="background:#d6f5d6;border:1px solid #b5e6b5;padding:6px;'
                'white-space:pre-wrap;word-break:break-word;font-family:monospace;font-size:12px;">'
                f'{_esc(text)}</div>'
            )
        return '<div><i>Diff unavailable — open the source URL in note info.</i></div>'
