"""Tests for the Evernote sink (Thrift client mocked)."""

from __future__ import annotations

import hashlib
from io import BytesIO
from xml.etree import ElementTree as ET

import pytest
import requests
from evernote.edam.error.ttypes import EDAMUserException

from tests.support import SAMPLE_ROWS, FakeNoteStore, FakeResp, image_response, make_edit
from wikisync.models import DiffContent
from wikisync.sinks import evernote as ev
from wikisync.sinks.evernote import EvernoteSink


def _sink(**kw):
    return EvernoteSink(token='tok', **kw)


def _assert_repo_footer(enml):
    root = ET.fromstring(enml.encode('utf-8'))
    footer = root[-1]
    assert footer.tag == 'div'
    assert 'font-size:10px' in footer.get('style')
    assert ''.join(footer.itertext()) == 'Note created by wikipedia_diffs_to_evernote'
    assert footer.find('a').get('href') == 'https://github.com/vitaly-zdanevich/wikipedia_diffs_to_evernote'


# --- from_env ---------------------------------------------------------------
def test_from_env_requires_token():
    with pytest.raises(SystemExit):
        EvernoteSink.from_env({}, dedup=True)


def test_from_env_parses_options():
    sink = EvernoteSink.from_env(
        {'EVERNOTE_DEV_TOKEN': 't', 'EVERNOTE_NOTEBOOK': 'NB', 'EVERNOTE_TAGS': 'a, b', 'EVERNOTE_SANDBOX': 'true'},
        dedup=False,
    )
    assert sink.token == 't' and sink.notebook_name == 'NB'
    assert sink.tags == ['a', 'b']
    assert sink.service_host == 'sandbox.evernote.com'
    assert sink.dedup is False


# --- ENML construction ------------------------------------------------------
def test_build_enml_diff_is_wellformed_and_clean():
    enml = _sink()._build_enml(make_edit(comment='x & <y> "z"'), DiffContent('diff', SAMPLE_ROWS))
    _assert_repo_footer(enml)  # also raises if the ENML is not well-formed XML
    assert 'class=' not in enml and ' id=' not in enml and 'data-marker' not in enml
    assert '#d6f5d6' in enml and '#ffe0e0' in enml  # added/removed colours
    assert 'Editor:' not in enml and 'Special:Contributions/Tester' not in enml
    assert '&amp;' in enml and '&lt;y&gt;' in enml  # escaped summary
    assert '2026-06-12' not in enml  # timestamp is intentionally omitted
    assert '<hr' not in enml  # no divider before the inline diff
    assert '<table' not in enml and '<tr' not in enml and '<td' not in enml
    assert enml.count('unchanged') == 1  # duplicated left/right context is collapsed


def test_build_enml_newpage_and_unavailable_wellformed():
    sink = _sink()
    edit = make_edit(is_new=True, parentid=0)
    enml = sink._build_enml(edit, DiffContent('newpage', '== H == <b> & x'))
    _assert_repo_footer(enml)
    assert 'View revision on Wikipedia' not in enml
    _assert_repo_footer(sink._build_enml(edit, DiffContent('unavailable')))


# --- export / exists / notebook (note store mocked) -------------------------
def test_export_creates_note():
    sink = _sink(tags=['wikipedia'])
    sink._note_store = FakeNoteStore()
    sink.export(make_edit(), DiffContent('diff', SAMPLE_ROWS), 'My Title')

    assert len(sink._note_store.created) == 1
    token, note = sink._note_store.created[0]
    assert token == 'tok' and note.title == 'My Title'
    assert note.attributes.sourceURL.startswith('https://en.wikipedia.org/w/index.php')
    assert note.tagNames == ['wikipedia']
    assert not note.resources
    ET.fromstring(note.content.encode('utf-8'))


def test_export_attaches_commons_thumbnail_and_preserves_bytes_over_thrift(monkeypatch):
    title = 'Файл:January Uprising (Vilnius 3 June 1863).jpg'
    rows = f'<tr><td class="diff-addedline"><div>[[{title}|міні|Падпольная адозва]]</div></td></tr>'
    url = 'https://thumb.wikimedia.org/wikipedia/commons/thumb/f/f3/January_Uprising.jpg/500px-thumbnail.jpg'
    source = 'https://commons.wikimedia.org/wiki/File:January_Uprising.jpg'
    jpeg = b'\xff\xd8\xff\xdb\x00C\x80\xff\xd9'

    def get(session, target, **kwargs):
        assert session.headers['User-Agent'] == 'TestSync/1.0'
        if target == 'https://be-tarask.wikipedia.org/w/api.php':
            params = kwargs['params']
            assert params['prop'] == 'imageinfo' and params['iiurlwidth'] == 500
            assert params['titles'] == title
            page = {'missing': True, 'imageinfo': [{'thumburl': url, 'descriptionurl': source}]}
            return FakeResp({'query': {'pages': [page]}})
        assert target == url and kwargs['stream'] and not kwargs['allow_redirects']
        return image_response(jpeg)

    monkeypatch.setattr(requests.Session, 'get', get)
    sink = EvernoteSink.from_env({'EVERNOTE_DEV_TOKEN': 'tok', 'WIKIPEDIA_USER_AGENT': 'TestSync/1.0'}, dedup=True)
    sink._note_store = FakeNoteStore()
    edit = make_edit(host='be-tarask.wikipedia.org', title='Станіслаў Ішора')
    sink.export(edit, DiffContent('diff', rows), edit.title)
    note = sink._note_store.created[0][1]

    # Round-trip through the actual SDK. The generated Thrift bindings handle
    # both UTF-8 text and arbitrary binary data via their string methods.
    class Buffer(BytesIO):
        readAll = BytesIO.read

    buffer = Buffer()
    note.write(ev._EvernoteProtocol(buffer))
    buffer.seek(0)
    saved = ev.Note()
    saved.read(ev._EvernoteProtocol(buffer))
    assert saved.title == edit.title and title in saved.content
    assert saved.attributes.sourceURL == edit.diff_url
    (resource,) = saved.resources
    digest = hashlib.md5(jpeg, usedforsecurity=False).digest()
    assert resource.data.body == jpeg and resource.data.size == len(jpeg)
    assert resource.mime == 'image/jpeg' and resource.data.bodyHash == digest
    assert resource.attributes.sourceURL == source
    (media,) = ET.fromstring(saved.content).iter('en-media')
    assert media.attrib == {'type': resource.mime, 'hash': digest.hex()}
    _assert_repo_footer(saved.content)


def test_thumbnail_lookup_failure_keeps_note(monkeypatch):
    def timeout(*args, **kwargs):
        raise requests.Timeout('unavailable')

    monkeypatch.setattr(requests.Session, 'get', timeout)
    sink = _sink()
    sink._note_store = FakeNoteStore()
    text = '[[File:Example.jpg|thumb]]'
    sink.export(make_edit(is_new=True, parentid=0), DiffContent('newpage', text), 'New')
    note = sink._note_store.created[0][1]
    assert text in note.content and '<en-media' not in note.content
    assert not note.resources


def test_export_uses_revision_only_diff_url_for_unicode_title():
    sink = _sink()
    sink._note_store = FakeNoteStore()
    edit = make_edit(
        host='ru.wikipedia.org',
        title='Пенья, Хосе Луис Хордан',
        revid=154036623,
        parentid=153423849,
    )
    sink.export(edit, DiffContent('unavailable'), 'My Title')

    note = sink._note_store.created[0][1]
    assert edit.diff_url == 'https://ru.wikipedia.org/w/index.php?diff=154036623&oldid=153423849'
    assert note.attributes.sourceURL == edit.diff_url
    root = ET.fromstring(note.content.encode('utf-8'))
    assert [link.get('href') for link in root.iter('a')] == [edit.page_url, ev._REPO_URL]


def test_exists_dedup():
    sink = _sink(dedup=True)
    sink._note_store = FakeNoteStore(total_notes=1)
    edit = make_edit(title='C++ & "More"')
    assert sink.exists(edit) is True
    query = sink._note_store.find_queries[0]
    assert query.startswith('any: ')
    assert all(url.replace('"', '\\"') in query for url in edit.dedup_urls)
    sink._note_store = FakeNoteStore(total_notes=0)
    assert sink.exists(edit) is False


def test_exists_disabled_short_circuits():
    sink = _sink(dedup=False)
    sink._note_store = FakeNoteStore(total_notes=5)
    assert sink.exists(make_edit()) is False


def test_exists_swallows_edam_exception():
    sink = _sink(dedup=True)
    sink._note_store = FakeNoteStore(raise_on_find=EDAMUserException())
    assert sink.exists(make_edit()) is False


class _NB:
    def __init__(self, name, guid):
        self.name = name
        self.guid = guid


def test_resolve_existing_notebook():
    sink = _sink(notebook='Wiki')
    sink._note_store = FakeNoteStore(notebooks=[_NB('Wiki', 'g1')])
    assert sink._resolve_notebook() == 'g1'


def test_resolve_creates_missing_notebook():
    sink = _sink(notebook='New One')
    sink._note_store = FakeNoteStore(notebooks=[_NB('Other', 'g2')])
    assert sink._resolve_notebook() == 'nb-guid'
    assert sink._note_store.created_notebooks


def test_no_notebook_returns_none():
    sink = _sink(notebook=None)
    assert sink._resolve_notebook() is None


def test_store_builds_thrift_clients(monkeypatch):
    class FakeUserStoreClient:
        def __init__(self, proto):
            pass

        def getNoteStoreUrl(self, token):
            return 'https://shard.example/edam/note'

    class FakeNoteStoreClient:
        def __init__(self, proto):
            pass

    monkeypatch.setattr(ev.UserStore, 'Client', FakeUserStoreClient)
    monkeypatch.setattr(ev.NoteStore, 'Client', FakeNoteStoreClient)
    monkeypatch.setattr(ev.THttpClient, 'THttpClient', lambda uri: ('http', uri))

    store = _sink()._store()
    assert isinstance(store, FakeNoteStoreClient)
