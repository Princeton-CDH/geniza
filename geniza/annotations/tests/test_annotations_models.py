import json
from unittest.mock import patch

import pytest
from django.urls import reverse

from geniza.annotations.models import Annotation, marked_content_html, overlay_ner_tags
from geniza.common.utils import absolutize_url
from geniza.footnotes.models import Footnote


class TestAnnotation:
    def test_repr(self):
        # unsaved annotation gets a uuid on instantiation
        anno = Annotation()
        assert repr(anno) == "<Annotation id:%s>" % anno.pk

    def test_get_absolute_url(self):
        anno = Annotation()
        assert anno.get_absolute_url() == "/annotations/%s/" % anno.pk

    def test_etag(self, annotation):
        old_etag = annotation.etag
        # should be surrounded by doublequotes
        assert old_etag[0] == old_etag[-1] == '"'
        # should be length of an md5 hash + two characters
        assert len(old_etag) == 34
        # changing content should change etag
        annotation.content.update(
            {
                "foo": "bar",
                "id": "bogus",
                "created": "yesterday",
                "modified": "today",
            }
        )
        assert annotation.etag != old_etag
        new_etag = annotation.etag
        # changing other properties on the annotation should not change etag
        annotation.footnote = Footnote()
        assert annotation.etag == new_etag

    @pytest.mark.django_db
    def test_uri(self):
        anno = Annotation()
        assert anno.uri() == absolutize_url("/annotations/%s/" % anno.pk)

    @pytest.mark.django_db
    def test_set_content(self, source, document):
        footnote = Footnote.objects.create(source=source, content_object=document)
        content = {
            "@context": "http://www.w3.org/ns/anno.jsonld",
            "id": absolutize_url("/annotations/1"),
            "type": "Annotation",
            "foo": "bar",
            "etag": "abcd1234",
        }
        anno = Annotation(footnote=footnote)
        anno.set_content(content)

        # check that appropriate fields were removed
        for field in ["@context", "id", "type", "etag"]:
            assert field not in anno.content
        # remaining content was set
        assert anno.content["foo"] == "bar"

        # set via and canonical
        content["canonical"] = "urn:uuid:123"
        content["via"] = "http://example.com/annotations/123"
        content["foo"] = "bar baz"
        anno.set_content(content)
        # canonical and via are set, and removed from content data
        assert anno.canonical == "urn:uuid:123"
        assert anno.via == "http://example.com/annotations/123"
        assert "canonical" not in anno.content
        assert "via" not in anno.content
        # remaining content was set
        assert anno.content["foo"] == "bar baz"

        # should refuse to update if via or canonical differs
        bad_content = content.copy()
        bad_content["canonical"] = "urn:uuid:456"
        with pytest.raises(ValueError):
            anno.set_content(bad_content)

        bad_content = content.copy()
        bad_content["via"] = "http://example.com/annotations/456"
        with pytest.raises(ValueError):
            anno.set_content(bad_content)

        # should call sanitize_html on body value
        with patch.object(Annotation, "sanitize_html") as mock_sanitize:
            content_with_body = content.copy()
            content_with_body["body"] = [{"value": "some html"}]
            anno.set_content(content_with_body)
            mock_sanitize.assert_called_once_with("some html")
            mock_sanitize.reset_mock()

            # should not call sanitize_html if no body
            anno.set_content(content)
            mock_sanitize.assert_not_called

    @pytest.mark.django_db
    def test_compile(self, annotation):
        # create so we get id, created, modified
        annotation.content.update(
            {
                "foo": "bar",
                "id": "bogus",
                "created": "yesterday",
                "modified": "today",
            }
        )
        compiled = annotation.compile()

        # fields from model should take precedence if there's any collison with content
        assert compiled["id"] == annotation.uri()
        assert compiled["@context"] == "http://www.w3.org/ns/anno.jsonld"
        assert compiled["type"] == "Annotation"
        assert compiled["created"] == annotation.created.isoformat()
        assert compiled["modified"] == annotation.modified.isoformat()
        # content should be set
        assert compiled["foo"] == "bar"
        # canonical and via should not be set
        assert "canonical" not in compiled
        assert "via" not in compiled

        # should set source and manifest URIs based on footnote
        assert compiled["dc:source"] == annotation.footnote.source.uri
        assert (
            compiled["target"]["source"]["partOf"]["id"]
            == annotation.footnote.content_object.manifest_uri
        )

        # set via and canonical
        annotation.via = "http://example.com/annotations/123"
        annotation.canonical = "urn:uuid:123"
        compiled = annotation.compile()
        assert compiled["canonical"] == annotation.canonical
        assert compiled["via"] == annotation.via

        line = Annotation.objects.create(
            footnote=annotation.footnote, block=annotation, content={}
        )
        compiled = line.compile()
        assert compiled["partOf"] == annotation.uri()

        # when include_context=False (i.e. part of a list), should include etag, since
        # we need a way to associate individual ETag to each item returned in list response
        compiled = line.compile(include_context=False)
        assert compiled["etag"] == line.etag
        assert "@context" not in compiled

    def test_flatten_html_lists(self):
        html_nested_ol = "<p></p><ol><li><p>First</p></li><ol><li><p>First.one</p></li><li><p>First.two</p></li></ol><li><p>Second</p></li><ul><li><p>Second.one</p></li><li><p>Second.two</p></li></ul><li><p>Third</p></li><ol><li><p>Third.one</p></li><li><p>Third.two</p></li></ol></ol>"
        assert (
            Annotation.flatten_html_list(html_nested_ol)
            == "<p></p><ol><li><p>First</p></li><li><p>First.one</p></li><li><p>First.two</p></li><li><p>Second</p></li><li><p>Second.one</p></li><li><p>Second.two</p></li><li><p>Third</p></li><li><p>Third.one</p></li><li><p>Third.two</p></li></ol>"
        )
        html_nested_ul = "<p></p><ul><li><p>First</p></li><ol><li><p>First.one</p></li><li><p>First.two</p></li></ol><li><p>Second</p></li><ul><li><p>Second.one</p></li><li><p>Second.two</p></li></ul><li><p>Third</p></li><ol><li><p>Third.one</p></li><li><p>Third.two</p></li></ol></ul>"
        assert (
            Annotation.flatten_html_list(html_nested_ul)
            == "<p></p><ul><li><p>First</p></li><li><p>First.one</p></li><li><p>First.two</p></li><li><p>Second</p></li><li><p>Second.one</p></li><li><p>Second.two</p></li><li><p>Third</p></li><li><p>Third.one</p></li><li><p>Third.two</p></li></ul>"
        )

        # should preserve attributes on the top-level list
        html_nested_ol_attr = '<p></p><ol dir="rtl"><li><p>First</p></li><ol><li><p>First.one</p></li></ol></ol>'
        assert (
            Annotation.flatten_html_list(html_nested_ol_attr)
            == '<p></p><ol dir="rtl"><li><p>First</p></li><li><p>First.one</p></li></ol>'
        )

        # should fallback to original string if there are no <li> elements
        html_no_li = "<p>Just a standard paragraph</p>"
        assert Annotation.flatten_html_list(html_no_li) == html_no_li

        # should fallback to original string if there is an <li> but no <ol> or <ul>
        html_orphan_li = "<li>orphan item</li>"
        assert Annotation.flatten_html_list(html_orphan_li) == html_orphan_li

        # should fallback to original string if there is no closing </li> tag
        html_unclosed_li = "<ul><li>unclosed item</ul>"
        assert Annotation.flatten_html_list(html_unclosed_li) == html_unclosed_li

    def test_sanitize_html(self):
        html = '<table><div><p style="foo:bar;">test</p></div><ol><li>line</li></ol></table>'
        # should strip out all unwanted elements and attributes (table, div, style)
        assert Annotation.sanitize_html(html) == "<p>test</p><ol><li>line</li></ol>"

        # should do nothing to html with all allowed elements
        html = '<p>test <span lang="en">en</span></p><ol><li>line 1</li><li>line 2</li></ol>'
        assert Annotation.sanitize_html(html) == html

        # should allow dir attribute on permitted elements
        html_dir = '<p dir="rtl">test <span dir="ltr">en</span></p><ol dir="rtl"><li dir="rtl">line 1</li></ol>'
        assert Annotation.sanitize_html(html_dir) == html_dir

        # should unwrap <p> tags nested inside <li> tags
        html_nested_p = "<ol><li><p>line 1</p></li></ol>"
        assert Annotation.sanitize_html(html_nested_p) == "<ol><li>line 1</li></ol>"

        # should propagate dir attribute up from <p> to <li>
        html_p_dir = '<ol><li><p dir="ltr">line 1</p></li></ol>'
        assert (
            Annotation.sanitize_html(html_p_dir) == '<ol><li dir="ltr">line 1</li></ol>'
        )

        # should remove span elements with no attributes after bleaching
        html = '<p>text <span style="foo:bar">and</span> more text</p>'
        assert Annotation.sanitize_html(html) == "<p>text and more text</p>"

        # should remove \xa0 Unicode non-breaking space
        html = "<p>text\xa0and more \xa0 text</p>"
        assert Annotation.sanitize_html(html) == "<p>text and more text</p>"

    def test_block_content_html(self, annotation):
        annotation.content["body"][0]["label"] = "Test label"
        # should include label and content
        block_html = annotation.block_content_html
        assert len(block_html) == 2
        assert block_html[0] == "<h3>Test label</h3>"
        assert block_html[1] == annotation.body_content

        # with associated lines, should produce ordered list
        del annotation.content["body"][0]["value"]
        line_1 = Annotation.objects.create(
            block=annotation,
            content={"body": [{"value": "Line 1"}], "schema:position": 1},
            footnote=annotation.footnote,
        )
        line_2 = Annotation.objects.create(
            block=annotation,
            content={"body": [{"value": "Line 2"}], "schema:position": 2},
            footnote=annotation.footnote,
        )

        # invalidate cached properties
        del annotation.has_lines
        del annotation.block_content_html

        # should now show that it has lines and produce the ordered list
        assert annotation.has_lines == True
        block_html = annotation.block_content_html
        assert len(block_html) == 5
        assert block_html[0] == "<h3>Test label</h3>"
        assert block_html[1] == "<ol>"
        assert block_html[2] == f"<li>{line_1.body_content}</li>"
        assert block_html[3] == f"<li>{line_2.body_content}</li>"

    @pytest.mark.django_db
    def test_marked_body_content(self):
        anno = Annotation(content={"body": [{"value": "<p>from Musa in Misr</p>"}]})
        # no tags: falls back to body content
        assert anno.ner_marked_content is None
        assert anno.marked_body_content == anno.body_content

        text = anno.content_json
        anno.ner_tags = [
            {"tag": "PER", "start": text.index("Musa"), "end": text.index("Musa") + 4}
        ]
        del anno.ner_marked_content
        del anno.marked_body_content
        # marked block content uses marked body; unmarked block content does not
        assert '<mark class="entity-per">Musa</mark>' in anno.marked_body_content
        assert anno.marked_block_content_html == [anno.marked_body_content]
        assert anno.block_content_html == [anno.body_content]

    @pytest.mark.django_db
    def test_marked_body_content_ner_tags(self):
        anno = Annotation(content={"body": [{"value": "<p>from Musa in Misr</p>"}]})
        text = anno.content_json
        assert json.loads(text) == anno.content
        anno.ner_tags = [
            {"tag": "LOC", "start": text.index("Misr"), "end": text.index("Misr") + 4},
            {"tag": "PER", "start": text.index("Musa"), "end": text.index("Musa") + 4},
        ]
        # tags overlaid on the content json
        assert anno.ner_marked_content == text.replace(
            "Musa", "<PER>Musa</PER>"
        ).replace("Misr", "<LOC>Misr</LOC>")
        assert anno.marked_body_content == (
            '<p>from <mark class="entity-per">Musa</mark> in '
            '<mark class="entity-loc">Misr</mark></p>'
        )
        # empty list: no entities
        anno.ner_tags = []
        del anno.ner_marked_content
        del anno.marked_body_content
        assert anno.marked_body_content == anno.body_content

        # tags breaking the json: falls back to body content
        anno.ner_tags = [{"tag": "PER", "start": 0, "end": 3}]
        del anno.ner_marked_content
        del anno.marked_body_content
        assert anno.marked_body_content == anno.body_content

        # non-ascii text is not escaped, so offsets count characters
        anno = Annotation(content={"body": [{"value": "من موسى"}]})
        start = anno.content_json.index("موسى")
        anno.ner_tags = [{"tag": "PER", "start": start, "end": start + 4}]
        assert anno.marked_body_content == 'من <mark class="entity-per">موسى</mark>'


class TestOverlayNerTags:
    def test_overlay(self):
        tags = [
            {"tag": "LOC", "start": 10, "end": 16},
            {"tag": "PER", "start": 0, "end": 4},
        ]
        assert overlay_ner_tags("Musa from Fustat", tags) == (
            "<PER>Musa</PER> from <LOC>Fustat</LOC>"
        )

    def test_invalid(self):
        text = "Musa from Fustat"
        for tag in [
            {"tag": "PER", "start": 5, "end": 5},
            {"tag": "PER", "start": 10, "end": 20},
            {"tag": "PER", "start": "0", "end": 4},
            {"tag": "<b>", "start": 0, "end": 4},
            {"start": 0, "end": 4},
            "PER",
        ]:
            assert overlay_ner_tags(text, [tag]) == text
        # overlapping
        tags = [
            {"tag": "PER", "start": 0, "end": 9},
            {"tag": "LOC", "start": 5, "end": 9},
        ]
        assert overlay_ner_tags(text, tags) == "<PER>Musa from</PER> Fustat"


def marked_json(value):
    """NER output format for an annotation with the given body value"""
    return json.dumps(
        {"body": [{"type": "TextualBody", "value": value, "format": "text/html"}]}
    )


class TestMarkedContentHtml:
    def test_entities(self):
        html = marked_content_html(
            marked_json(
                "<PER>Yosef b. Kulayb</PER> in <LOC>Fustat</LOC> "
                "<MISC>Allah</MISC> <ORG>Dar</ORG>"
            )
        )
        # only PER and LOC are highlighted; other entity text is kept
        assert html == (
            '<mark class="entity-per">Yosef b. Kulayb</mark> in '
            '<mark class="entity-loc">Fustat</mark> Allah Dar'
        )

    def test_html_boundaries(self):
        # entity spanning an html tag is closed and reopened around it
        html = marked_content_html(marked_json("<li><PER>Abu</li><li>Sa'd</PER></li>"))
        assert html == (
            '<li><mark class="entity-per">Abu</mark></li>'
            '<li><mark class="entity-per">Sa\'d</mark></li>'
        )

    def test_entity_not_closed(self):
        # entity starting before the previous one is closed: previous one ends
        html = marked_content_html(marked_json("<PER>Musa <LOC>Fustat</LOC>"))
        assert html == (
            '<mark class="entity-per">Musa </mark>'
            '<mark class="entity-loc">Fustat</mark>'
        )
        # entity not closed at the end of the text
        html = marked_content_html(marked_json("from <PER>Musa"))
        assert html == 'from <mark class="entity-per">Musa</mark>'

    def test_other_sentinel_characters(self):
        # other characters in the range reserved for sentinels are dropped
        html = marked_content_html(marked_json("Mu\ue0ffsa"))
        assert html == "Musa"

    def test_unparseable(self):
        assert marked_content_html("not json") is None
        assert marked_content_html('{"body": []}') is None
        assert marked_content_html('{"body": [{}]}') is None


@pytest.mark.django_db
class TestAnnotationQuerySet:
    def test_by_target_context(self, annotation, join):
        # join fixture not in annotation; should get none back
        annos = Annotation.objects.by_target_context(join.manifest_uri)
        assert not annos.exists()

        anno_manifest = annotation.target_source_manifest_id
        annos = Annotation.objects.by_target_context(anno_manifest)
        assert annos.count() == 1
        assert annos.first() == annotation

    def test_group_by_canvas(self, annotation):
        # copy fixture annotation to make a second annotation on the same canvas
        anno2 = Annotation.objects.create(
            footnote=annotation.footnote,
            content={
                "target": {"source": {"id": annotation.target_source_id}},
                "body": [{"value": "foo"}],
            },
        )
        other_canvas = "http://ex.co/iiif/canvas/3421"
        other_anno = Annotation.objects.create(
            footnote=annotation.footnote,
            content={
                "target": {"source": {"id": other_canvas}},
                "body": [{"value": "bar"}],
            },
        )
        # should be ignored but not cause an error
        no_target_anno = Annotation.objects.create(
            footnote=annotation.footnote, content={"body": [{"value": "foo bar"}]}
        )

        annos_by_canvas = Annotation.objects.all().group_by_canvas()
        # expect two canvas uris
        assert len(annos_by_canvas.keys()) == 2
        # two annotations for fixture anno canvas
        assert len(annos_by_canvas[annotation.target_source_id]) == 2
        # check annotations are present where they should be
        assert annotation in annos_by_canvas[annotation.target_source_id]
        assert anno2 in annos_by_canvas[annotation.target_source_id]

        # one for the other canvas
        assert len(annos_by_canvas[other_canvas]) == 1
        assert other_anno in annos_by_canvas[other_canvas]

    def test_group_by_manifest(self, annotation, join, source):
        # copy fixture annotation to make a second annotation on the same manifest
        anno2 = Annotation.objects.create(
            footnote=annotation.footnote,
            content={
                "body": [{"value": "foo bar"}],
                "target": {
                    "source": {
                        "id": annotation.target_source_id,
                    }
                },
            },
        )
        # and another annotation on a different manifest
        other_footnote = Footnote.objects.create(source=source, content_object=join)

        other_anno = Annotation.objects.create(
            footnote=other_footnote,
            content={
                "body": [{"value": "foo bar baz"}],
                "target": {
                    "source": {
                        "id": annotation.target_source_id,
                    }
                },
            },
        )
        # should be ignored but not cause an error
        no_target_anno = Annotation.objects.create(
            footnote=other_footnote, content={"body": [{"value": "foo"}]}
        )

        annos_by_manifest = Annotation.objects.all().group_by_manifest()
        # expect two manifest uris
        assert len(annos_by_manifest.keys()) == 2
        # two annotations for fixture anno manifest
        assert len(annos_by_manifest[annotation.target_source_manifest_id]) == 2
        # check annotations are present where they should be
        assert annotation in annos_by_manifest[annotation.target_source_manifest_id]
        assert anno2 in annos_by_manifest[annotation.target_source_manifest_id]

        # one for the other canvas
        assert len(annos_by_manifest[join.manifest_uri]) == 1
        assert other_anno in annos_by_manifest[join.manifest_uri]
