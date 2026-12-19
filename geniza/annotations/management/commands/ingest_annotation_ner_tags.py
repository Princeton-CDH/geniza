"""
Script to ingest named entity tags for annotations from a CSV with columns
annotation_id, json_formated_text (the annotation JSON text that NER was run
on) and ner_tags: a JSON list of tags, with start and end character offsets
(end exclusive) in json_formated_text, e.g.
[{"tag": "PER", "start": 217, "end": 228}]. Any other columns are ignored.

Offsets are converted to refer to the annotation's content as stored (see
:attr:`~geniza.annotations.models.Annotation.content_json`), by aligning the
two texts; differences in formatting and whitespace are allowed.

Replaces any existing tags on the annotation with that id. Rows with blank
tags are skipped, leaving existing tags in place; an empty list ([]) means that
there are no entities. Rows with invalid tags, tags that cannot be converted, or
transcription text that does not match the current annotation, are skipped and
reported with the annotation id and the PGPID of its document.

Intended to be run manually from the shell as follows:
./manage.py ingest_annotation_ner_tags arabic_all.csv

Use --dry-run to preview without saving.
"""

import csv
import json
import re
import uuid
from collections import Counter
from difflib import SequenceMatcher

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F

from geniza.annotations.models import Annotation, AnnotationNER, marked_content_html

# annotation content may exceed the default limit of 128 KB per field
CSV_FIELD_SIZE_LIMIT = 10 * 1024 * 1024
#: a JSON string, including quotes
JSON_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"', re.DOTALL)


def _find_in_string(text, start, end, new_text):
    """Find text[start:end] in new_text by the JSON string that contains it,
    for strings that have moved (e.g. keys in a different order); returns
    new offsets, or None if the string (allowing for differences in
    whitespace characters) is not found exactly once"""
    for match in JSON_STRING_RE.finditer(text):
        if match.start() < start and end < match.end():
            # allow differences in whitespace, e.g. non-breaking spaces,
            # as long as the length is the same
            key = re.sub(r"\s", " ", match[0])
            found = [
                m.start()
                for m in JSON_STRING_RE.finditer(new_text)
                if re.sub(r"\s", " ", m[0]) == key
            ]
            if len(found) != 1:
                return None
            shift = found[0] - match.start()
            return start + shift, end + shift
        if match.start() >= end:
            break
    return None


def convert_offsets(text, tags, new_text):
    """Convert tag offsets in text to offsets in new_text, a version of the
    same text that may differ in formatting; raises :class:`ValueError` if a
    tag cannot be found in new_text"""
    positions = {}
    matcher = SequenceMatcher(None, text, new_text, autojunk=False)
    for op, i1, i2, j1, _ in matcher.get_opcodes():
        if op == "equal":
            for k in range(i2 - i1):
                positions[i1 + k] = j1 + k
    converted = []
    for tag in tags:
        start, end = tag["start"], tag["end"]
        matched = [positions[k] for k in range(start, end) if k in positions]
        if matched:
            new_start, new_end = matched[0], matched[-1] + 1
        else:
            found = _find_in_string(text, start, end, new_text)
            if not found:
                raise ValueError(f"tag not found in annotation content: {tag}")
            new_start, new_end = found
        # allow differences in whitespace only
        if re.sub(r"\s", "", new_text[new_start:new_end]) != re.sub(
            r"\s", "", text[start:end]
        ):
            raise ValueError(f"tag text differs in annotation content: {tag}")
        converted.append({**tag, "start": new_start, "end": new_end})
    return converted


class Command(BaseCommand):
    """Ingest named entity tags for annotations from a CSV"""

    help = __doc__

    #: required CSV columns
    id_column = "annotation_id"
    text_column = "json_formated_text"
    tags_column = "ner_tags"

    def add_arguments(self, parser):
        parser.add_argument(
            "csv",
            help=f"Path to a CSV with {self.id_column}, {self.text_column} "
            f"and {self.tags_column} columns",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be updated without saving anything",
        )

    def handle(self, *args, **options):
        rows = self.read_csv(options["csv"])
        annotations = {
            anno.pk: anno
            for anno in Annotation.objects.filter(pk__in=rows)
            .select_related("ner")
            .only("pk", "content", "ner__ner_tags")
            .annotate(
                fn_app_label=F("footnote__content_type__app_label"),
                fn_model=F("footnote__content_type__model"),
                fn_object_id=F("footnote__object_id"),
            )
        }

        stats = Counter()
        updated = []
        # save all or nothing
        with transaction.atomic():
            for pk, (text, value) in rows.items():
                if pk not in annotations:
                    stats["not found"] += 1
                    self.warn(pk, None, "not found")
                    continue
                if not value:
                    stats["blank"] += 1
                    continue
                anno = annotations[pk]
                try:
                    tags = self.parse_tags(value, text, anno)
                except ValueError as err:
                    stats["invalid"] += 1
                    self.warn(pk, self.pgpid(anno), err)
                    continue
                if tags == anno.ner_tags:
                    stats["unchanged"] += 1
                    continue
                stats["updated"] += 1
                updated.append(AnnotationNER(annotation_id=pk, ner_tags=tags))
            if updated and not options["dry_run"]:
                # save tags directly; annotations (and their modified dates)
                # are not changed, and tags are not indexed
                AnnotationNER.objects.bulk_create(
                    updated,
                    update_conflicts=True,
                    unique_fields=["annotation"],
                    update_fields=["ner_tags"],
                )

        self.stdout.write(
            self.style.SUCCESS(
                "%s %d annotation(s); %d unchanged, %d blank, %d invalid, %d not found"
                % (
                    "Would update" if options["dry_run"] else "Updated",
                    stats["updated"],
                    stats["unchanged"],
                    stats["blank"],
                    stats["invalid"],
                    stats["not found"],
                )
            )
        )

    @staticmethod
    def pgpid(anno):
        """PGPID of the document the annotation's footnote is on, or None if
        the footnote is not on a document"""
        if (anno.fn_app_label, anno.fn_model) == ("corpus", "document"):
            return anno.fn_object_id
        return None

    def warn(self, pk, pgpid, message):
        """Report a skipped row, with its annotation id and PGPID (if known)"""
        where = f" (PGPID {pgpid})" if pgpid is not None else ""
        self.stdout.write(
            self.style.WARNING(f"Skipped annotation {pk}{where}: {message}")
        )

    def read_csv(self, path):
        """Read the CSV; returns a dictionary of (text, tags value) keyed on
        annotation id"""
        rows = {}
        required = {self.id_column, self.text_column, self.tags_column}
        csv.field_size_limit(CSV_FIELD_SIZE_LIMIT)
        try:
            # utf-8-sig handles files with or without a byte order mark
            with open(path, encoding="utf-8-sig", newline="") as csvfile:
                reader = csv.DictReader(csvfile)
                missing = required - set(reader.fieldnames or [])
                if missing:
                    raise CommandError(
                        "CSV is missing columns: %s" % ", ".join(sorted(missing))
                    )
                # count rows rather than lines; values may contain line breaks
                for row_num, row in enumerate(reader, start=2):
                    try:
                        pk = uuid.UUID((row[self.id_column] or "").strip())
                    except ValueError:
                        raise CommandError(
                            "Invalid annotation id on row %d: %r"
                            % (row_num, row[self.id_column])
                        )
                    if pk in rows:
                        raise CommandError(f"Duplicate annotation id in CSV: {pk}")
                    rows[pk] = (
                        row[self.text_column] or "",
                        (row[self.tags_column] or "").strip(),
                    )
        except FileNotFoundError:
            raise CommandError(f"CSV file not found: {path}")
        return rows

    @staticmethod
    def parse_tags(value, text, anno):
        """Parse and validate tags for an annotation, and convert offsets to
        refer to its content; raises :class:`ValueError` if invalid"""
        try:
            tags = json.loads(value)
        except json.JSONDecodeError as err:
            raise ValueError(f"invalid JSON ({err})")
        if not isinstance(tags, list):
            raise ValueError("tags must be a list")
        for tag in tags:
            if not (
                isinstance(tag, dict)
                and set(tag) == {"tag", "start", "end"}
                and isinstance(tag["tag"], str)
                and re.fullmatch(r"[A-Z]+", tag["tag"])
                and type(tag["start"]) is int
                and type(tag["end"]) is int
            ):
                raise ValueError(f"invalid tag {tag}")
            if not 0 <= tag["start"] < tag["end"] <= len(text):
                raise ValueError(
                    f"offsets do not fit text of length {len(text)}: {tag}"
                )
        tags = convert_offsets(text, tags, anno.content_json)

        # check highlighting, as displayed: tags must not break the json, and
        # transcription text must match the current annotation
        marked = Annotation(content=anno.content, ner_tags=tags)
        try:
            html = marked_content_html(marked.ner_marked_content)
        except TypeError:
            # body value is not a string
            html = None
        if html is None:
            raise ValueError("annotation content with tags could not be parsed")
        text = re.sub(r"</?mark[^>]*>", "", html)
        if marked._strip_ws(text) != marked._strip_ws(marked.body_content or ""):
            raise ValueError("text does not match annotation content")
        return tags
