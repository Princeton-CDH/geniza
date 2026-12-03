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
    call_command("remove_annotation_marked_content", *args, stdout=out)
    return out.getvalue()


def marked():
    """PGPIDs of documents that have annotations with marked content"""
    return set(
        Annotation.objects.filter(marked_content__isnull=False).values_list(
            "footnote__object_id", flat=True
        )
    )


def test_remove(source):
    content = {"body": [{"value": "Musa"}]}
    for pk in [100010, 100011, 100012, 100013]:
        footnote = Footnote.objects.create(
            source=source, content_object=Document.objects.create(pk=pk)
        )
        Annotation.objects.create(
            footnote=footnote, content=content, marked_content="{}"
        )
    # footnote on another type of object, with an id in the range
    other = Footnote.objects.create(source=source, content_object=source)
    Footnote.objects.filter(pk=other.pk).update(object_id=100011)
    other_anno = Annotation.objects.create(
        footnote=other, content=content, marked_content="{}"
    )
    anno = Annotation.objects.get(footnote=footnote.pk)

    # dry run does not save
    assert "Would remove marked content from 2 annotation(s)" in remove(
        "100011", "100012", "--dry-run"
    )
    assert marked() == {100010, 100011, 100012, 100013}

    # both ends of range are included
    assert "Removed marked content from 2 annotation(s)" in remove("100011", "100012")
    other_anno.refresh_from_db()
    assert other_anno.marked_content == "{}"
    other_anno.delete()
    assert marked() == {100010, 100013}

    # nothing left to remove in range
    assert "from 0 annotation(s)" in remove("100011", "100012")

    # single document; nothing else is changed
    remove("100013", "100013")
    assert marked() == {100010}
    modified = anno.modified
    anno.refresh_from_db()
    assert anno.marked_content is None
    assert anno.content == content
    assert anno.modified == modified


def test_invalid_range():
    with pytest.raises(CommandError, match="must not be greater"):
        remove("13", "11")
    with pytest.raises(CommandError):
        remove("abc", "11")
