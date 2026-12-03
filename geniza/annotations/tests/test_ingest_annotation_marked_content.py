import csv
import json
import uuid
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from geniza.annotations.models import Annotation

HEADER = ("annotation_id", "json_formated_text", "json_formated_ner_text")


@pytest.fixture
def anno(annotation):
    annotation.content["body"] = [{"value": "<p>from Musa in Fustat</p>"}]
    annotation.save()
    return annotation


def marked_json(value):
    return json.dumps({"body": [{"value": value}]})


MARKED = marked_json("<p>from <PER>Musa</PER> in Fustat</p>")


def ingest(tmp_path, rows, *args, header=HEADER):
    """write rows to a CSV and run the command; returns output"""
    path = tmp_path / "marked.csv"
    with open(path, "w", encoding="utf-8", newline="") as csvfile:
        csv.writer(csvfile).writerows([header, *rows])
    out = StringIO()
    call_command("ingest_annotation_marked_content", str(path), *args, stdout=out)
    return out.getvalue()


def test_ingest(tmp_path, anno):
    content, modified = anno.content, anno.modified
    other = Annotation.objects.create(
        footnote=anno.footnote, content=content, marked_content="other"
    )
    rows = [(anno.pk, "", MARKED)]

    # dry run does not save
    assert "Would update 1 annotation(s)" in ingest(tmp_path, rows, "--dry-run")
    anno.refresh_from_db()
    assert anno.marked_content is None

    assert "Updated 1 annotation(s)" in ingest(tmp_path, rows)
    anno = Annotation.objects.get(pk=anno.pk)
    assert anno.marked_content == MARKED
    assert '<mark class="entity-per">Musa</mark>' in anno.marked_body_content
    assert anno.content == content
    assert anno.modified == modified
    # annotation not in the CSV is not changed
    other.refresh_from_db()
    assert other.marked_content == "other"

    # rerun has nothing to update
    assert "Updated 0 annotation(s); 1 unchanged" in ingest(tmp_path, rows)


@pytest.mark.parametrize("linebreak", ["\n", "\r\n"])
def test_wrapped_json(tmp_path, anno, linebreak):
    # line break within a JSON string
    wrapped = MARKED.replace("from ", f"from{linebreak}")
    assert "Updated 1 annotation(s)" in ingest(tmp_path, [(anno.pk, "", wrapped)])
    anno.refresh_from_db()
    assert anno.marked_content == MARKED


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not json",
        "[]",
        '{"body": []}',
        '{"body": [{"value": 1}]}',
        # entity tag outside of the JSON string
        '{"body": [{"value": "<p>from <PER>Musa in Fustat</p>"</PER>}]}',
        # different text
        marked_json("<p>from <PER>Musa</PER></p>"),
    ],
)
def test_skipped(tmp_path, anno, value):
    Annotation.objects.filter(pk=anno.pk).update(marked_content=MARKED)
    out = ingest(tmp_path, [(anno.pk, "", value)])
    assert "Updated 0 annotation(s)" in out
    assert ("1 invalid" if value else "1 blank") in out
    anno.refresh_from_db()
    assert anno.marked_content == MARKED


def test_not_found(tmp_path, anno):
    out = ingest(tmp_path, [(uuid.uuid4(), "", MARKED)])
    assert "1 not found" in out


@pytest.mark.django_db
def test_invalid_csv(tmp_path):
    pk = uuid.uuid4()
    with pytest.raises(CommandError, match="missing columns: json_formated_ner_text"):
        ingest(tmp_path, [], header=("annotation_id", "other"))
    with pytest.raises(CommandError, match="Invalid annotation id on line 2"):
        ingest(tmp_path, [("abc", "", MARKED)])
    with pytest.raises(CommandError, match="Duplicate annotation id"):
        ingest(tmp_path, [(pk, "", MARKED), (pk, "", MARKED)])
    with pytest.raises(CommandError, match="not found"):
        call_command("ingest_annotation_marked_content", str(tmp_path / "no.csv"))
