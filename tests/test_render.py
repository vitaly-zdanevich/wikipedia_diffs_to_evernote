"""Tests for the shared diff renderer (no network, no credentials)."""

from __future__ import annotations

from datetime import UTC, datetime
from xml.etree import ElementTree as ET

from tests.support import SAMPLE_ROWS
from wikisync import render
from wikisync.models import DiffContent, Edit


def test_xhtml_is_well_formed_and_inline_styled():
    xhtml = render.diff_rows_to_xhtml(SAMPLE_ROWS)
    # Must parse as XML (ENML requires well-formed XML).
    root = ET.fromstring(xhtml)
    assert root.tag == 'div'
    assert root.findall('.//table') == []
    assert root.findall('.//tr') == []
    assert root.findall('.//td') == []
    # ENML keeps style, not class/data-*.
    assert 'class=' not in xhtml
    assert 'data-marker' not in xhtml
    assert 'style=' in xhtml
    # Added/removed lines are colour-coded; inline changes highlighted.
    assert '#d6f5d6' in xhtml  # added line background
    assert '#ffe0e0' in xhtml  # deleted line background
    # The +/- marker glyphs survive as text.
    assert '−' in xhtml and '+' in xhtml
    # Left/right duplicates collapse into one ordered unified sequence.
    lines = [''.join(line.itertext()) for line in root]
    assert lines == ['@@ Line 1: @@', '−foo old', '+foo new', ' unchanged']
    assert root.find('.//del').get('style') == 'background:#ffacac;color:#000;text-decoration:none;'
    assert root.find('.//ins').get('style') == 'background:#8ef58e;color:#000;text-decoration:none;'


def test_text_diff_has_unified_markers():
    text = render.diff_rows_to_text(SAMPLE_ROWS)
    lines = text.splitlines()
    assert any(line.startswith('@@') for line in lines)
    assert any(line.startswith('-') for line in lines)
    assert any(line.startswith('+') for line in lines)


def test_added_images_ignore_context_removals_and_caption_changes():
    rows = """
    <tr><td class="diff-context">[[File:Context.jpg]]</td></tr>
    <tr><td class="diff-deletedline">[[File:Removed.png]]</td></tr>
    <tr>
      <td class="diff-deletedline">[[Image:Old_photo.jpg|<del>Old</del>]]</td>
      <td class="diff-addedline">[[File:Old photo.jpg|<ins>New</ins>]]</td>
    </tr>
    <tr>
      <td class="diff-deletedline">[[Файл:Вільня 186<del>2</del>.jpg|міні]]</td>
      <td class="diff-addedline diff-side-added"><div>[[Файл:Вільня 186<ins>3</ins>.jpg|міні]]</div></td>
    </tr>
    <tr><td class="diff-addedline">[[File:A &amp; B.svg]] [[File:A_&amp;_B.svg|thumb]]</td></tr>
    """
    assert render.added_image_titles(DiffContent('diff', rows)) == ['Файл:Вільня 1863.jpg', 'File:A & B.svg']


def test_new_page_images_exclude_plain_links():
    text = '[[Выява:Кніга.JPG|міні|Caption]] [[Image:Map.png]] [[:File:Link.jpg]] [[Article]] [[File:Song.ogg]]'
    text += '<!-- [[File:Hidden.jpg]] --> <nowiki>[[File:Example.svg]]</nowiki>'
    assert render.added_image_titles(DiffContent('newpage', text)) == ['Выява:Кніга.JPG', 'Image:Map.png']
    assert render.added_image_titles(DiffContent('unavailable')) == []


def _edit(**kw):
    base = {
        'host': 'en.wikipedia.org',
        'username': 'Jimbo Wales',
        'revid': 42,
        'parentid': 41,
        'title': 'Foo Bar',
        'timestamp': datetime(2026, 6, 12, 22, 0, tzinfo=UTC),
        'comment': '',
        'sizediff': -1234,
        'is_new': False,
        'is_minor': False,
        'is_top': True,
    }
    base.update(kw)
    return Edit(**base)


def test_title_default_and_clamping():
    title = render.format_title(_edit(), '{title} — {date:%Y-%m-%d} ({sizediff:+d} B)')
    assert title == 'Foo Bar — 2026-06-12 (-1234 B)'
    long_title = render.format_title(_edit(title='x' * 400), '{title}')
    assert len(long_title) == 255


def test_urls():
    e = _edit()
    assert e.diff_url == 'https://en.wikipedia.org/w/index.php?diff=42&oldid=41'
    assert e.user_contribs_url.endswith('/wiki/Special:Contributions/Jimbo_Wales')
    assert e.page_url.endswith('/wiki/Foo_Bar')
