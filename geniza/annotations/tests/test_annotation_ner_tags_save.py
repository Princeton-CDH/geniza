import json

import pytest

from geniza.annotations.models import Annotation, AnnotationNER
from geniza.footnotes.models import Footnote


def tag_for(anno, tag, text):
    """tag for the first occurrence of text in the annotation content json"""
    start = anno.content_json.index(text)
    return {"tag": tag, "start": start, "end": start + len(text)}


def tagged_text(anno):
    """list of (tag, text) for an annotation's tags, from the database"""
    anno = Annotation.objects.get(pk=anno.pk)
    text = anno.content_json
    return [(t["tag"], text[t["start"] : t["end"]]) for t in anno.ner_tags]


@pytest.fixture
def tagged(annotation):
    annotation.content["body"] = [
        {"label": "Recto", "value": "<p>from Musa in Fustat</p>"}
    ]
    annotation.save()
    annotation.ner_tags = [
        tag_for(annotation, "PER", "Musa"),
        tag_for(annotation, "LOC", "Fustat"),
    ]
    annotation.save()
    return annotation


def test_update_ner_tags_not_saved(tagged):
    # no saved version to compare with (e.g. deleted elsewhere): no update
    tags = list(tagged.ner_tags)
    Annotation.objects.filter(pk=tagged.pk).delete()
    tagged.content["body"][0]["value"] = "<p>a letter from Musa in Fustat</p>"
    assert tagged.update_ner_tags() is False
    assert tagged.ner_tags == tags


def test_content_json_key_order(tagged):
    # text does not depend on the order of keys
    content = dict(reversed(list(tagged.content.items())))
    assert Annotation(content=content).content_json == tagged.content_json
    assert json.loads(tagged.content_json) == tagged.content


class TestSave:
    def test_content_changed(self, tagged):
        modified = tagged.ner_tags
        tagged.content["body"][0]["value"] = "<p>A letter from Musa, in Fustat</p>"
        # cache highlighting for previous content
        assert "Musa" in tagged.marked_body_content
        tagged.save()
        assert tagged_text(tagged) == [("PER", "Musa"), ("LOC", "Fustat")]
        assert tagged.ner_tags != modified
        # cached highlighting updated
        assert tagged.marked_body_content == (
            '<p>A letter from <mark class="entity-per">Musa</mark>, in '
            '<mark class="entity-loc">Fustat</mark></p>'
        )

    def test_set_content(self, tagged):
        """content replaced, with keys in a different order, as from the editor"""
        data = dict(reversed(list(tagged.content.items())))
        data["body"] = [{"value": "<p>to Musa in Fustat</p>", "label": "Verso"}]
        tagged.set_content(data)
        tagged.save()
        assert tagged_text(tagged) == [("PER", "Musa"), ("LOC", "Fustat")]
        # entity removed
        data = dict(tagged.content)
        data["body"] = [{"value": "<p>to Musa</p>", "label": "Verso"}]
        tagged.set_content(data)
        tagged.save()
        assert tagged_text(tagged) == [("PER", "Musa")]

    def test_update_fields(self, tagged):
        original = tagged.ner_tags
        tagged.content["body"][0]["value"] = "<p>A letter from Musa in Fustat</p>"
        # content not saved
        tagged.save(update_fields=["via"])
        assert Annotation.objects.get(pk=tagged.pk).ner_tags == original
        # saved with content
        tagged.save(update_fields=["content"])
        assert tagged_text(tagged) == [("PER", "Musa"), ("LOC", "Fustat")]

    def test_not_changed(self, tagged):
        original = tagged.ner_tags
        # unchanged content, or other fields
        tagged.via = "https://example.com/annotation"
        tagged.save()
        assert Annotation.objects.get(pk=tagged.pk).ner_tags == original
        # new tags set along with new content
        tagged.content["body"][0]["value"] = "<p>Yosef in Fustat</p>"
        tagged.ner_tags = [tag_for(tagged, "PER", "Yosef")]
        tagged.save()
        assert tagged_text(tagged) == [("PER", "Yosef")]

    def test_no_tags(self, annotation):
        annotation.content["body"] = [{"value": "<p>from Musa</p>"}]
        annotation.save()
        assert Annotation.objects.get(pk=annotation.pk).ner_tags is None
        # new annotation
        anno = Annotation.objects.create(
            footnote=annotation.footnote,
            content={"body": [{"value": "Musa"}]},
            ner_tags=[{"tag": "PER", "start": 0, "end": 4}],
        )
        assert Annotation.objects.get(pk=anno.pk).ner_tags == anno.ner_tags

    def test_editor(self, tagged, admin_client):
        """tags are updated when an annotation is edited via the annotation API"""
        anno_dict = {
            "body": [{"value": "<p>Letter from Musa in Fustat</p>", "label": "Recto"}],
            "target": {
                "source": {
                    "id": tagged.content["target"]["source"]["id"],
                    "partOf": {"id": tagged.target_source_manifest_id},
                }
            },
            "dc:source": tagged.footnote.source.uri,
            "motivation": "transcribing",
        }
        response = admin_client.post(
            tagged.get_absolute_url(),
            json.dumps(anno_dict),
            content_type="application/json",
        )
        assert response.status_code == 200
        assert tagged_text(tagged) == [("PER", "Musa"), ("LOC", "Fustat")]
        assert '<mark class="entity-per">Musa</mark>' in (
            Annotation.objects.get(pk=tagged.pk).marked_body_content
        )


class TestAnnotationNER:
    """tags are stored in a separate table, one row per tagged annotation"""

    def test_table(self, tagged):
        assert AnnotationNER._meta.db_table == "annotations_ner"
        ner = AnnotationNER.objects.get(pk=tagged.pk)
        assert ner.annotation == tagged
        assert ner.ner_tags == tagged.ner_tags
        assert repr(ner) == f"<AnnotationNER annotation:{tagged.pk}>"

    def test_set_and_clear(self, annotation):
        # tags are saved with the annotation
        annotation.ner_tags = []
        assert not AnnotationNER.objects.filter(annotation=annotation).exists()
        annotation.save()
        assert Annotation.objects.get(pk=annotation.pk).ner_tags == []
        # None removes the row
        annotation.ner_tags = None
        annotation.save()
        assert not AnnotationNER.objects.filter(annotation=annotation).exists()
        assert Annotation.objects.get(pk=annotation.pk).ner_tags is None

    def test_update_fields(self, tagged):
        tags = tagged.ner_tags
        # tags not saved when update_fields does not include them
        tagged.ner_tags = []
        tagged.save(update_fields=["via"])
        assert Annotation.objects.get(pk=tagged.pk).ner_tags == tags
        # saved (without the annotation) when it does
        modified = Annotation.objects.get(pk=tagged.pk).modified
        tagged.save(update_fields=["ner_tags"])
        saved = Annotation.objects.get(pk=tagged.pk)
        assert saved.ner_tags == []
        assert saved.modified == modified

    def test_refresh_discards_unsaved(self, tagged):
        tags = tagged.ner_tags
        tagged.ner_tags = None
        tagged.refresh_from_db()
        assert tagged.ner_tags == tags

    def test_deleted_with_annotation(self, tagged):
        tagged.delete()
        assert not AnnotationNER.objects.exists()

    def test_marked_content_queries(self, tagged, django_assert_num_queries):
        # footnote loads tags with its annotations: one query for annotations
        # (with tags), one to check for lines
        footnote = Footnote.objects.get(pk=tagged.footnote.pk)
        with django_assert_num_queries(2):
            html = footnote.marked_content_html
        assert '<mark class="entity-per">Musa</mark>' in str(html)
