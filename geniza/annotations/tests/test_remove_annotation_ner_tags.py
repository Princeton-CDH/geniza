from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from geniza.annotations.models import Annotation
from geniza.corpus.models import Document
from geniza.footnotes.models import Footnote


def remove(*args):
    """run the command and return output"""
    out = StringIO()
    call_command("remove_annotation_ner_tags", *args, stdout=out)
    return out.getvalue()


def tagged():
    """PGPIDs of documents that have annotations with NER tags"""
    return set(
        Annotation.objects.filter(ner_tags__isnull=False).values_list(
            "footnote__object_id", flat=True
        )
    )


def test_remove(source):
    content = {"body": [{"value": "Musa"}]}
    for pk in [100010, 100011, 100012, 100013]:
        footnote = Footnote.objects.create(
            source=source, content_object=Document.objects.create(pk=pk)
        )
        Annotation.objects.create(footnote=footnote, content=content, ner_tags=[])
    # footnote on another type of object, with an id in the range
    other = Footnote.objects.create(source=source, content_object=source)
    Footnote.objects.filter(pk=other.pk).update(object_id=100011)
    other_anno = Annotation.objects.create(footnote=other, content=content, ner_tags=[])
    anno = Annotation.objects.get(footnote=footnote.pk)

    in_range = Annotation.objects.filter(
        footnote__object_id__in=[100011, 100012],
        footnote__content_type__model="document",
    ).order_by("footnote__object_id")

    # dry run does not save; reports each annotation with id and PGPID
    out = remove("100011", "100012", "--dry-run")
    assert "Would remove tags from 2 annotation(s)" in out
    for a in in_range:
        assert (
            f"Would remove tags from annotation {a.pk} "
            f"(PGPID {a.footnote.object_id})" in out
        )
    assert str(other_anno.pk) not in out
    assert tagged() == {100010, 100011, 100012, 100013}

    # both ends of range are included
    expected = [
        f"Removed tags from annotation {a.pk} (PGPID {a.footnote.object_id})"
        for a in in_range
    ]
    out = remove("100011", "100012")
    assert out.splitlines()[:2] == expected
    assert "Removed tags from 2 annotation(s)" in out
    other_anno.refresh_from_db()
    assert other_anno.ner_tags == []
    other_anno.delete()
    assert tagged() == {100010, 100013}

    # nothing left to remove in range
    assert "from 0 annotation(s)" in remove("100011", "100012")

    # single document; nothing else is changed
    remove("100013", "100013")
    assert tagged() == {100010}
    modified = anno.modified
    anno.refresh_from_db()
    assert anno.ner_tags is None
    assert anno.content == content
    assert anno.modified == modified


def test_invalid_range():
    with pytest.raises(CommandError, match="must not be greater"):
        remove("13", "11")
    with pytest.raises(CommandError):
        remove("abc", "11")
