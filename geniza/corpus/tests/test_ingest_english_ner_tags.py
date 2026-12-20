import csv
import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from geniza.corpus.management.commands.ingest_english_ner_tags import (
    Command,
    TextMismatch,
)
from geniza.corpus.models import Document, DocumentNER

TEXT = "Letter in Fustat"
TAGS = [{"tag": "LOC", "start": 10, "end": 16}]
HEADER = ("PGPID", "plain_text", "ner_spans")


@pytest.fixture
def doc(db):
    return Document.objects.create(description_en=TEXT)


def tags_for(text, *entities):
    """tags for the first occurrence of each (tag, entity text) in text"""
    return [
        {
            "tag": tag,
            "start": text.index(entity),
            "end": text.index(entity) + len(entity),
        }
        for tag, entity in entities
    ]


def ingest(tmp_path, rows, *args, header=HEADER):
    """write rows to a CSV and run the command; returns output"""
    path = tmp_path / "tags.csv"
    with open(path, "w", encoding="utf-8", newline="") as csvfile:
        csv.writer(csvfile).writerows([header, *rows])
    out = StringIO()
    call_command("ingest_english_ner_tags", str(path), *args, stdout=out)
    return out.getvalue()


def test_ingest(tmp_path, doc):
    other = Document.objects.create(description_en="Letter", ner_tags=TAGS)
    last_modified = doc.last_modified
    rows = [(doc.pk, TEXT, json.dumps(TAGS))]

    # dry run does not save
    assert "Would update 1 document(s)" in ingest(tmp_path, rows, "--dry-run")
    doc.refresh_from_db()
    assert doc.ner_tags is None

    out = ingest(tmp_path, rows)
    assert "Updated 1 document(s)" in out
    # text unchanged since NER ran: nothing to align
    assert "aligned" not in out
    doc.refresh_from_db()
    assert doc.ner_tags == TAGS
    assert doc.last_modified == last_modified
    # document not in the CSV is not changed
    other.refresh_from_db()
    assert other.ner_tags == TAGS

    # rerun has nothing to update
    assert "Updated 0 document(s); 1 unchanged" in ingest(tmp_path, rows)

    # empty list replaces existing tags
    ingest(tmp_path, [(doc.pk, TEXT, "[]")])
    doc.refresh_from_db()
    assert doc.ner_tags == []


def test_edited_description_aligned(tmp_path, doc):
    # description edited after NER ran, as for PGPID 8228: text added at the
    # start, and a doubled space collapsed by save()
    text = "Letter from  Musa in Fustat"
    tags = tags_for(text, ("PER", "Musa"), ("LOC", "Fustat"))
    doc.description_en = "123Letter from Musa in Fustat"
    doc.save()
    last_modified = Document.objects.get(pk=doc.pk).last_modified
    rows = [(doc.pk, text, json.dumps(tags))]

    out = ingest(tmp_path, rows)
    assert "Updated 1 document(s)" in out
    assert "0 failed (text mismatch)" in out
    assert "1 of these had tags aligned with an edited description" in out
    doc = Document.objects.get(pk=doc.pk)
    # tags cover the same words in the current description
    assert [doc.description_en[t["start"] : t["end"]] for t in doc.ner_tags] == [
        "Musa",
        "Fustat",
    ]
    assert '<mark class="entity-per">Musa</mark>' in doc.marked_description_html
    assert '<mark class="entity-loc">Fustat</mark>' in doc.marked_description_html
    assert doc.last_modified == last_modified
    # rerun: same result, nothing to update
    assert "Updated 0 document(s); 1 unchanged" in ingest(tmp_path, rows)


@pytest.mark.parametrize(
    "description,message",
    [
        # entity removed from the description
        ("Letter from Musa", "tag not found in current description"),
        # entity text revised
        ("Letter from Musa in Fustāṭ", "tag text differs in current description"),
    ],
)
def test_text_mismatch(tmp_path, doc, description, message):
    text = "Letter from Musa in Fustat"
    tags = tags_for(text, ("PER", "Musa"), ("LOC", "Fustat"))
    doc.description_en = description
    doc.save()
    DocumentNER.objects.create(document=doc, ner_tags=[])
    out = ingest(tmp_path, [(doc.pk, text, json.dumps(tags))])
    assert "Updated 0 document(s)" in out
    assert "1 failed (text mismatch)" in out
    assert "0 invalid" in out
    assert (
        f"Failed PGPID {doc.pk}: NER text doesn't match the current description; "
        f"{message}" in out
    )
    # reports the entity that couldn't be aligned
    assert "'Fustat'" in out
    # no tags ingested for the document; existing tags are left in place
    doc.refresh_from_db()
    assert doc.ner_tags == []


def test_parse_tags():
    assert Command.parse_tags(json.dumps(TAGS), TEXT, TEXT) == TAGS
    with pytest.raises(TextMismatch, match="not found"):
        Command.parse_tags(json.dumps(TAGS), "Letter", TEXT)
    # a text mismatch is a kind of invalid input
    assert issubclass(TextMismatch, ValueError)


@pytest.mark.parametrize(
    "text,value",
    [
        (TEXT, ""),
        (TEXT, "not json"),
        (TEXT, "{}"),
        (TEXT, "[1]"),
        (TEXT, '[{"tag": "LOC", "start": 1}]'),
        (TEXT, '[{"tag": "LOC", "start": "1", "end": 2}]'),
        (TEXT, '[{"tag": "LOC", "start": 5, "end": 5}]'),
        (TEXT, '[{"tag": "LOC", "start": 10, "end": 17}]'),
        # offsets must fit the NER text, not the description
        ("Letter", json.dumps(TAGS)),
        # blank text: tags can't fit
        ("", json.dumps(TAGS)),
    ],
)
def test_skipped(tmp_path, doc, text, value):
    DocumentNER.objects.create(document=doc, ner_tags=TAGS)
    out = ingest(tmp_path, [(doc.pk, text, value)])
    assert "Updated 0 document(s)" in out
    assert ("1 invalid" if value else "1 blank") in out
    if value:
        assert f"Skipped PGPID {doc.pk}: " in out
    doc.refresh_from_db()
    assert doc.ner_tags == TAGS


def test_offsets_checked_against_text(tmp_path, doc):
    out = ingest(tmp_path, [(doc.pk, "Letter", json.dumps(TAGS))])
    assert "offsets do not fit text of length 6" in out


def test_no_entities_blank_text(tmp_path, doc):
    # an empty list needs no text to align
    out = ingest(tmp_path, [(doc.pk, "", "[]")])
    assert "Updated 1 document(s)" in out
    doc.refresh_from_db()
    assert doc.ner_tags == []


def test_not_found(tmp_path, doc):
    out = ingest(tmp_path, [(doc.pk + 1000, TEXT, "[]")])
    assert "1 not found" in out


@pytest.mark.django_db
def test_invalid_csv(tmp_path):
    # the NER text column is required
    with pytest.raises(CommandError, match="missing columns: plain_text"):
        ingest(tmp_path, [], header=("PGPID", "ner_spans"))
    with pytest.raises(CommandError, match="missing columns: ner_spans, plain_text"):
        ingest(tmp_path, [], header=("PGPID", "other"))
    # the older db_ column names are not accepted
    with pytest.raises(CommandError, match="missing columns: ner_spans, plain_text"):
        ingest(tmp_path, [], header=("PGPID", "db_plain_text", "db_ner_spans"))
    with pytest.raises(CommandError, match="Invalid PGPID on line 2"):
        ingest(tmp_path, [("abc", TEXT, "[]")])
    with pytest.raises(CommandError, match="Duplicate PGPID"):
        ingest(tmp_path, [(1, TEXT, "[]"), (1, TEXT, "[]")])
    with pytest.raises(CommandError, match="not found"):
        call_command("ingest_english_ner_tags", str(tmp_path / "missing.csv"))
