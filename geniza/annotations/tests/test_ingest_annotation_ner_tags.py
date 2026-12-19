import csv
import json
import uuid
from io import StringIO

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError

from geniza.annotations.management.commands.ingest_annotation_ner_tags import Command
from geniza.annotations.models import Annotation, AnnotationNER
from geniza.corpus.ner import _find_in_string, convert_offsets
from geniza.footnotes.models import Footnote

HEADER = ("annotation_id", "json_formated_text", "ner_tags")
#: NER input: differs from stored content in formatting, with a hard line break
TEXT = '{ "body": [ { "value": "<p>from Musa in\nFustat</p>" } ] }'


def tags(*entities):
    """tags for entity text in TEXT"""
    return json.dumps(
        [
            {"tag": tag, "start": TEXT.index(text), "end": TEXT.index(text) + len(text)}
            for tag, text in entities
        ]
    )


TAGS = tags(("PER", "Musa"), ("LOC", "Fustat"))


@pytest.fixture
def anno(annotation):
    annotation.content["body"] = [{"value": "<p>from Musa in Fustat</p>"}]
    annotation.save()
    return annotation


def ingest(tmp_path, rows, *args, header=HEADER):
    """write rows to a CSV and run the command; returns output"""
    path = tmp_path / "tags.csv"
    with open(path, "w", encoding="utf-8", newline="") as csvfile:
        csv.writer(csvfile).writerows([header, *rows])
    out = StringIO()
    call_command("ingest_annotation_ner_tags", str(path), *args, stdout=out)
    return out.getvalue()


def test_convert_offsets():
    text = "a  Musa\nb"
    new_text = '"a Musa b"'
    tag = {"tag": "PER", "start": 3, "end": 7}
    assert convert_offsets(text, [tag], new_text) == [
        {"tag": "PER", "start": 3, "end": 7}
    ]
    with pytest.raises(ValueError, match="not found"):
        convert_offsets("Musa", [{"tag": "PER", "start": 0, "end": 4}], "Ali")

    # string moved, e.g. keys in a different order; whitespace characters differ
    text = '{"type": "TextualBody", "label": " Verso", "value": "x"}'
    new_text = '{"label": "\xa0Verso", "type": "TextualBody", "value": "x"}'
    tag = {"tag": "MISC", "start": text.index("Verso"), "end": text.index("Verso") + 5}
    converted = convert_offsets(text, [tag], new_text)
    assert new_text[converted[0]["start"] : converted[0]["end"]] == "Verso"


def test_find_in_string():
    text = '"x" "Verso"'
    start = text.index("Verso")
    # string found once: offsets shifted
    assert _find_in_string(text, start, start + 5, '"y" "x" "Verso"') == (9, 14)
    # string found more than once, or not at all
    assert _find_in_string(text, start, start + 5, '"Verso" "Verso"') is None
    assert _find_in_string(text, start, start + 5, '"x"') is None
    # tagged text is not in a string
    text = '"a" Verso "c"'
    start = text.index("Verso")
    assert _find_in_string(text, start, start + 5, text) is None


@pytest.mark.parametrize(
    "body,message",
    [
        # body value is not a string
        ({"value": 5, "label": "Musa"}, "could not be parsed"),
        # body text displayed differently (other entity tags are dropped)
        ({"value": "<p>Musa <ORG>x</ORG></p>"}, "text does not match"),
    ],
)
def test_parse_tags_display(anno, body, message):
    anno.content["body"] = [body]
    text = anno.content_json
    tags = json.dumps(
        [{"tag": "PER", "start": text.index("Musa"), "end": text.index("Musa") + 4}]
    )
    with pytest.raises(ValueError, match=message):
        Command.parse_tags(tags, text, anno)


def test_ingest(tmp_path, anno):
    modified = anno.modified
    other = Annotation.objects.create(
        footnote=anno.footnote, content=anno.content, ner_tags=[]
    )
    rows = [(anno.pk, TEXT, TAGS)]

    # dry run does not save
    assert "Would update 1 annotation(s)" in ingest(tmp_path, rows, "--dry-run")
    anno.refresh_from_db()
    assert anno.ner_tags is None

    assert "Updated 1 annotation(s)" in ingest(tmp_path, rows)
    anno = Annotation.objects.get(pk=anno.pk)
    # offsets converted to the stored content
    text = anno.content_json
    assert [text[t["start"] : t["end"]] for t in anno.ner_tags] == ["Musa", "Fustat"]
    assert '<mark class="entity-per">Musa</mark>' in anno.marked_body_content
    assert '<mark class="entity-loc">Fustat</mark>' in anno.marked_body_content
    assert anno.modified == modified
    # annotation not in the CSV is not changed
    other.refresh_from_db()
    assert other.ner_tags == []

    # rerun has nothing to update
    assert "Updated 0 annotation(s); 1 unchanged" in ingest(tmp_path, rows)

    # empty list replaces existing tags
    ingest(tmp_path, [(anno.pk, TEXT, "[]")])
    anno.refresh_from_db()
    assert anno.ner_tags == []


@pytest.mark.parametrize(
    "text,value",
    [
        (TEXT, ""),
        (TEXT, "not json"),
        (TEXT, "{}"),
        (TEXT, "[1]"),
        (TEXT, '[{"tag": "PER", "start": 1}]'),
        (TEXT, '[{"tag": "PER", "start": "1", "end": 2}]'),
        (TEXT, '[{"tag": "<b>", "start": 1, "end": 2}]'),
        (TEXT, '[{"tag": "PER", "start": 5, "end": 5}]'),
        (TEXT, '[{"tag": "PER", "start": 0, "end": 500}]'),
        # tag breaks the json
        (TEXT, '[{"tag": "PER", "start": 0, "end": 5}]'),
        # entity not in annotation
        (TEXT.replace("Musa", "Yosef"), tags(("PER", "Musa")).replace("Musa", "x")),
        # transcription differs
        (
            TEXT.replace("Fustat", "Misr"),
            json.dumps(
                [
                    {
                        "tag": "LOC",
                        "start": TEXT.index("Fustat"),
                        "end": TEXT.index("Fustat") + 4,
                    }
                ]
            ),
        ),
    ],
)
def test_skipped(tmp_path, anno, text, value):
    AnnotationNER.objects.create(annotation=anno, ner_tags=[])
    out = ingest(tmp_path, [(anno.pk, text, value)])
    assert "Updated 0 annotation(s)" in out
    assert ("1 invalid" if value else "1 blank") in out
    if value:
        assert (
            f"Skipped annotation {anno.pk} (PGPID {anno.footnote.object_id}): " in out
        )
    anno.refresh_from_db()
    assert anno.ner_tags == []


def test_skipped_not_on_document(tmp_path, anno, person):
    # footnote on something other than a document: no PGPID to report
    Footnote.objects.filter(pk=anno.footnote.pk).update(
        content_type=ContentType.objects.get_for_model(person), object_id=person.pk
    )
    out = ingest(tmp_path, [(anno.pk, TEXT, "not json")])
    assert f"Skipped annotation {anno.pk}: invalid JSON" in out


def test_not_found(tmp_path, anno):
    pk = uuid.uuid4()
    out = ingest(tmp_path, [(pk, TEXT, TAGS)])
    assert "1 not found" in out
    assert f"Skipped annotation {pk}: not found" in out


@pytest.mark.django_db
def test_invalid_csv(tmp_path):
    pk = uuid.uuid4()
    with pytest.raises(CommandError, match="missing columns: ner_tags"):
        ingest(tmp_path, [], header=HEADER[:2])
    with pytest.raises(CommandError, match="missing columns: json_formated_text"):
        ingest(tmp_path, [], header=("annotation_id", "ner_tags"))
    with pytest.raises(CommandError, match="Invalid annotation id on row 2"):
        ingest(tmp_path, [("abc", TEXT, TAGS)])
    with pytest.raises(CommandError, match="Duplicate annotation id"):
        ingest(tmp_path, [(pk, TEXT, TAGS), (pk, TEXT, TAGS)])
    with pytest.raises(CommandError, match="not found"):
        call_command("ingest_annotation_ner_tags", str(tmp_path / "no.csv"))
