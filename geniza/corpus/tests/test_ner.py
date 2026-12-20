import re

import pytest
from django.urls import reverse

from geniza.corpus.models import Document, DocumentNER
from geniza.corpus.ner import realign_tags

TAG_RE = re.compile(r"\[(PER|LOC):([^]]*)\]")


def parse(marked):
    """convert text like "from [PER:Musa]" to plain text and list of tags"""
    text, tags, pos = "", [], 0
    for match in TAG_RE.finditer(marked):
        text += marked[pos : match.start()]
        start = len(text)
        text += match[2]
        tags.append({"tag": match[1], "start": start, "end": len(text)})
        pos = match.end()
    return text + marked[pos:], tags


@pytest.mark.parametrize(
    "old,new",
    [
        # insert, delete, and replace text before, between, and after entities
        ("[PER:Musa] in [LOC:Fustat].", "A letter from [PER:Musa] in [LOC:Fustat]."),
        ("A letter from [PER:Musa] in [LOC:Fustat].", "[PER:Musa] in [LOC:Fustat]."),
        ("[PER:Musa] in [LOC:Fustat].", "[PER:Musa], who lived in [LOC:Fustat]."),
        ("[PER:Musa] in [LOC:Fustat].", "[PER:Musa] in [LOC:Fustat]. Dated 1042."),
        ("Letter to [PER:Musa].", "Lttr to [PER:Musa]."),
        # multiple edits
        (
            "Letter from [PER:Musa] to [PER:Yosef] in [LOC:Fustat].",
            "Business letter from [PER:Musa] sent to [PER:Yosef], [LOC:Fustat]. Old.",
        ),
        # whitespace and line breaks
        (" Letter from [PER:Musa]", "Letter from [PER:Musa]"),
        ("Letter\nfrom [PER:Musa b.\nYosef]", "Letter\r\nfrom [PER:Musa b.\r\nYosef]"),
        # diacritics and characters outside the basic multilingual plane
        ("𐋡 [PER:Abū Zikrī], [LOC:Fustat]", "𐋡𐋢 x [PER:Abū Zikrī], [LOC:Fustat]"),
        # repeated name
        ("[PER:Musa] and [PER:Musa]", "From [PER:Musa] and also [PER:Musa]"),
        # entity revised
        ("From [PER:Halfon b. Musa].", "From [PER:Ḥalfon b. Musa]."),
        ("From [PER:Halfon].", "From [PER:Ḥalfon]."),
        ("From [PER:Musa Kohen].", "From [PER:Musa b. Yosef Kohen]."),
        ("From [PER:Musa Yosef].", "From [PER:Musa]."),
        # entity removed or replaced
        ("From [PER:Musa] in [LOC:Fustat].", "From [PER:Musa]."),
        ("From [PER:Musa] in [LOC:Fustat].", "From [PER:Musa] in Qayrawan."),
        ("From [PER:Musa].", ""),
        # large insertion within an entity: no longer a single entity
        (
            "Letter from [PER:Yosef ben Musa] to Fustat.",
            "Letter from Yosef the merchant who travelled widely across the sea "
            "and lands ben Musa to Fustat.",
        ),
        # entity moved
        ("Letter from [PER:Musa] to Fustat.", "To Fustat, a letter from [PER:Musa]."),
        # entity missed by alignment of revised text nearby: found again by its text
        ("Letter from [PER:Musa] to Fustat.", "[PER:Musa] to Fustat letter from."),
    ],
)
def test_realign_tags(old, new):
    old_text, old_tags = parse(old)
    new_text, new_tags = parse(new)
    original = [dict(tag) for tag in old_tags]
    assert realign_tags(old_text, new_text, old_tags) == new_tags
    # original tags are not modified
    assert old_tags == original


def test_realign_tags_unchanged():
    text, tags = parse("From [PER:Musa]")
    assert realign_tags(text, text, tags) == tags


@pytest.fixture
def tagged_doc(db):
    text, tags = parse("Letter from [PER:Musa] in [LOC:Fustat].")
    return Document.objects.create(description_en=text, ner_tags=tags)


class TestDocumentSave:
    def test_description_changed(self, tagged_doc):
        text, tags = parse("Business letter from [PER:Musa] in [LOC:Fustat].")
        # cache highlighted version of previous text
        assert tagged_doc.marked_description_html.startswith("Letter")
        tagged_doc.description_en = text
        tagged_doc.save()
        assert '<mark class="entity-per">Musa</mark>' in (
            tagged_doc.marked_description_html
        )
        assert tagged_doc.marked_description_html.startswith("Business")
        assert Document.objects.get(pk=tagged_doc.pk).ner_tags == tags
        # saving again has no further effect
        tagged_doc.save()
        assert Document.objects.get(pk=tagged_doc.pk).ner_tags == tags
        # change again
        text, tags = parse("[PER:Musa] in [LOC:Fustat].")
        tagged_doc.description_en = text
        tagged_doc.save()
        assert Document.objects.get(pk=tagged_doc.pk).ner_tags == tags

    def test_nbsp_cleanup(self, tagged_doc):
        # offsets are based on text as saved, with whitespace normalized
        tagged_doc.description_en = "A\xa0  letter from Musa in Fustat."
        tagged_doc.save()
        _, tags = parse("A letter from [PER:Musa] in [LOC:Fustat].")
        assert Document.objects.get(pk=tagged_doc.pk).ner_tags == tags

    def test_update_fields(self, tagged_doc):
        text, tags = parse("Business letter from [PER:Musa] in [LOC:Fustat].")
        original = tagged_doc.ner_tags
        tagged_doc.description_en = text
        # description not saved
        tagged_doc.notes = "note"
        tagged_doc.save(update_fields=["notes"])
        assert Document.objects.get(pk=tagged_doc.pk).ner_tags == original
        # tags saved along with description
        tagged_doc.save(update_fields=["description_en"])
        saved = Document.objects.get(pk=tagged_doc.pk)
        assert saved.description_en == text
        assert saved.ner_tags == tags

    def test_tags_not_changed(self, tagged_doc):
        original = tagged_doc.ner_tags
        # other fields or languages
        tagged_doc.notes = "note"
        tagged_doc.description_he = "תיאור"
        tagged_doc.save()
        assert Document.objects.get(pk=tagged_doc.pk).ner_tags == original
        # new tags set along with new description
        text, tags = parse("[PER:Yosef] wrote to Musa")
        tagged_doc.description_en = text
        tagged_doc.ner_tags = tags
        tagged_doc.save()
        assert Document.objects.get(pk=tagged_doc.pk).ner_tags == tags
        # no tags
        doc = Document.objects.create(description_en="Musa")
        doc.description_en = "From Musa"
        doc.save()
        assert Document.objects.get(pk=doc.pk).ner_tags is None

    def test_admin(self, tagged_doc, admin_client):
        """tags are updated when a description is edited in the admin"""
        url = reverse("admin:corpus_document_change", args=[tagged_doc.pk])
        response = admin_client.get(url)
        # resubmit the form as displayed, with a new description
        data = {}
        forms = [response.context["adminform"].form]
        for formset in response.context["inline_admin_formsets"]:
            forms.append(formset.formset.management_form)
            # omit extra blank forms
            forms.extend(formset.formset.initial_forms)
        for form in forms:
            for field in form:
                value = field.value()
                if value is not None and value is not False:
                    data[field.html_name] = value
                if field.html_name.endswith("-TOTAL_FORMS"):
                    data[field.html_name] = form["INITIAL_FORMS"].value()
        data["description_en"] = "Business letter from Musa in Fustat."
        response = admin_client.post(url, data)
        assert response.status_code == 302
        saved = Document.objects.get(pk=tagged_doc.pk)
        assert saved.description_en == data["description_en"]
        _, tags = parse("Business letter from [PER:Musa] in [LOC:Fustat].")
        assert saved.ner_tags == tags


class TestDocumentNER:
    """tags are stored in a separate table, one row per tagged document"""

    def test_table(self, tagged_doc):
        assert DocumentNER._meta.db_table == "documents_ner"
        # primary key column is named pgpid
        assert DocumentNER._meta.pk.column == "pgpid"
        ner = DocumentNER.objects.get(pk=tagged_doc.pk)
        assert ner.document == tagged_doc
        assert ner.ner_tags == tagged_doc.ner_tags
        assert repr(ner) == f"<DocumentNER pgpid:{tagged_doc.pk}>"

    def test_set_and_clear(self, db):
        doc = Document.objects.create(description_en="Letter")
        # tags are saved with the document
        doc.ner_tags = []
        assert not DocumentNER.objects.filter(document=doc).exists()
        doc.save()
        assert Document.objects.get(pk=doc.pk).ner_tags == []
        # None removes the row
        doc.ner_tags = None
        doc.save()
        assert not DocumentNER.objects.filter(document=doc).exists()
        assert Document.objects.get(pk=doc.pk).ner_tags is None

    def test_update_fields(self, tagged_doc):
        tags = tagged_doc.ner_tags
        # tags not saved when update_fields does not include them
        tagged_doc.ner_tags = []
        tagged_doc.save(update_fields=["notes"])
        assert Document.objects.get(pk=tagged_doc.pk).ner_tags == tags
        # saved (without the document) when it does
        last_modified = Document.objects.get(pk=tagged_doc.pk).last_modified
        tagged_doc.save(update_fields=["ner_tags"])
        saved = Document.objects.get(pk=tagged_doc.pk)
        assert saved.ner_tags == []
        assert saved.last_modified == last_modified

    def test_refresh_discards_unsaved(self, tagged_doc):
        tags = tagged_doc.ner_tags
        tagged_doc.ner_tags = None
        tagged_doc.refresh_from_db()
        assert tagged_doc.ner_tags == tags

    def test_deleted_with_document(self, tagged_doc):
        tagged_doc.delete()
        assert not DocumentNER.objects.exists()
