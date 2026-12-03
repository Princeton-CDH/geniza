from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from geniza.corpus.models import Document

TAGS = [{"tag": "LOC", "start": 10, "end": 16}]


def remove(*args):
    """run the command and return output"""
    out = StringIO()
    call_command("remove_engdocdesc_ner_tags", *args, stdout=out)
    return out.getvalue()


def tagged():
    """PGPIDs of documents with tags, including empty lists"""
    return set(
        Document.objects.filter(ner_tags__isnull=False).values_list("pk", flat=True)
    )


@pytest.mark.django_db
def test_remove():
    for pk in [10, 11, 13, 14]:
        Document.objects.create(pk=pk, description_en="Letter in Fustat", ner_tags=TAGS)
    # no entities found; also removed
    Document.objects.create(pk=12, ner_tags=[])
    last_modified = Document.objects.get(pk=11).last_modified

    # dry run does not save
    assert "Would remove tags from 3 document(s)" in remove("11", "13", "--dry-run")
    assert tagged() == {10, 11, 12, 13, 14}

    # both ends of range are included
    assert "Removed tags from 3 document(s)" in remove("11", "13")
    assert tagged() == {10, 14}
    doc = Document.objects.get(pk=11)
    assert doc.ner_tags is None
    assert doc.description_en == "Letter in Fustat"
    assert doc.last_modified == last_modified

    # nothing left to remove in range
    assert "Removed tags from 0 document(s)" in remove("11", "13")

    # single document
    remove("14", "14")
    assert tagged() == {10}


def test_invalid_range():
    with pytest.raises(CommandError, match="must not be greater"):
        remove("13", "11")
    with pytest.raises(CommandError):
        remove("abc", "11")
