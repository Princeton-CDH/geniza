import csv
import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from geniza.corpus.models import Document, DocumentNER

TAGS = [{"tag": "LOC", "start": 10, "end": 16}]


@pytest.fixture
def doc(db):
    return Document.objects.create(description_en="Letter in Fustat")


def ingest(tmp_path, rows, *args, header=("PGPID", "db_ner_spans")):
    """write rows to a CSV and run the command; returns output"""
    path = tmp_path / "tags.csv"
    with open(path, "w", encoding="utf-8", newline="") as csvfile:
        csv.writer(csvfile).writerows([header, *rows])
    out = StringIO()
    call_command("ingest_engdocdesc_ner_tags", str(path), *args, stdout=out)
    return out.getvalue()


def test_ingest(tmp_path, doc):
    other = Document.objects.create(description_en="Letter", ner_tags=TAGS)
    last_modified = doc.last_modified
    rows = [(doc.pk, json.dumps(TAGS))]

    # dry run does not save
    assert "Would update 1 document(s)" in ingest(tmp_path, rows, "--dry-run")
    doc.refresh_from_db()
    assert doc.ner_tags is None

    assert "Updated 1 document(s)" in ingest(tmp_path, rows)
    doc.refresh_from_db()
    assert doc.ner_tags == TAGS
    assert doc.last_modified == last_modified
    # document not in the CSV is not changed
    other.refresh_from_db()
    assert other.ner_tags == TAGS

    # rerun has nothing to update
    assert "Updated 0 document(s); 1 unchanged" in ingest(tmp_path, rows)

    # empty list replaces existing tags
    ingest(tmp_path, [(doc.pk, "[]")])
    doc.refresh_from_db()
    assert doc.ner_tags == []


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not json",
        "{}",
        "[1]",
        '[{"tag": "LOC", "start": 1}]',
        '[{"tag": "LOC", "start": "1", "end": 2}]',
        '[{"tag": "LOC", "start": 5, "end": 5}]',
        '[{"tag": "LOC", "start": 10, "end": 17}]',
    ],
)
def test_skipped(tmp_path, doc, value):
    DocumentNER.objects.create(document=doc, ner_tags=TAGS)
    out = ingest(tmp_path, [(doc.pk, value)])
    assert "Updated 0 document(s)" in out
    assert ("1 invalid" if value else "1 blank") in out
    doc.refresh_from_db()
    assert doc.ner_tags == TAGS


def test_not_found(tmp_path, doc):
    out = ingest(tmp_path, [(doc.pk + 1000, "[]")])
    assert "1 not found" in out


@pytest.mark.django_db
def test_invalid_csv(tmp_path):
    with pytest.raises(CommandError, match="missing columns: db_ner_spans"):
        ingest(tmp_path, [], header=("PGPID", "other"))
    with pytest.raises(CommandError, match="Invalid PGPID on line 2"):
        ingest(tmp_path, [("abc", "[]")])
    with pytest.raises(CommandError, match="Duplicate PGPID"):
        ingest(tmp_path, [(1, "[]"), (1, "[]")])
    with pytest.raises(CommandError, match="not found"):
        call_command("ingest_engdocdesc_ner_tags", str(tmp_path / "missing.csv"))
