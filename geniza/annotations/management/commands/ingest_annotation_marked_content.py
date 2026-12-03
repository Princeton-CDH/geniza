"""
Script to ingest marked content (annotation content with named entity tags)
for annotations from a CSV with columns annotation_id and
json_formated_ner_text: the annotation JSON, with entity tags such as
<PER>...</PER> in the body html. Any other columns are ignored.

Replaces any existing marked content on the annotation with that id. Line
breaks are replaced with spaces, since NER output may be wrapped in the middle
of a JSON string. Rows with blank marked content are skipped, leaving existing
content in place. Rows that cannot be parsed, or with text that does not match
the current annotation (which would not be displayed), are skipped and reported.

Intended to be run manually from the shell as follows:
./manage.py ingest_annotation_marked_content arabic_all.csv

Use --dry-run to preview without saving.
"""

import csv
import re
import uuid
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from geniza.annotations.models import Annotation, marked_content_html

# annotation content may exceed the default limit of 128 KB per field
CSV_FIELD_SIZE_LIMIT = 10 * 1024 * 1024


class Command(BaseCommand):
    """Ingest marked content for annotations from a CSV"""

    help = __doc__

    #: required CSV columns
    id_column = "annotation_id"
    content_column = "json_formated_ner_text"

    def add_arguments(self, parser):
        parser.add_argument(
            "csv",
            help=f"Path to a CSV with {self.id_column} and {self.content_column} columns",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be updated without saving anything",
        )

    def handle(self, *args, **options):
        rows = self.read_csv(options["csv"])
        annotations = {
            pk: (content, marked_content)
            for pk, content, marked_content in Annotation.objects.filter(
                pk__in=rows
            ).values_list("pk", "content", "marked_content")
        }

        stats = Counter()
        # save all or nothing
        with transaction.atomic():
            for pk, value in rows.items():
                if pk not in annotations:
                    stats["not found"] += 1
                    self.warn(f"annotation {pk}: not found")
                    continue
                if not value:
                    stats["blank"] += 1
                    continue
                content, existing = annotations[pk]
                try:
                    self.validate(value, content)
                except ValueError as err:
                    stats["invalid"] += 1
                    self.warn(f"annotation {pk}: {err}")
                    continue
                if value == existing:
                    stats["unchanged"] += 1
                    continue
                stats["updated"] += 1
                if not options["dry_run"]:
                    # update directly instead of calling save, which would change
                    # the modified date; marked content is not indexed
                    Annotation.objects.filter(pk=pk).update(marked_content=value)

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

    def warn(self, message):
        """Report a skipped row"""
        self.stdout.write(self.style.WARNING(f"Skipped {message}"))

    def read_csv(self, path):
        """Read the CSV; returns a dictionary of marked content keyed on
        annotation id"""
        rows = {}
        csv.field_size_limit(CSV_FIELD_SIZE_LIMIT)
        try:
            # utf-8-sig handles files with or without a byte order mark
            with open(path, encoding="utf-8-sig", newline="") as csvfile:
                reader = csv.DictReader(csvfile)
                missing = {self.id_column, self.content_column} - set(
                    reader.fieldnames or []
                )
                if missing:
                    raise CommandError(
                        "CSV is missing columns: %s" % ", ".join(sorted(missing))
                    )
                for row in reader:
                    try:
                        pk = uuid.UUID((row[self.id_column] or "").strip())
                    except ValueError:
                        raise CommandError(
                            "Invalid annotation id on line %d: %r"
                            % (reader.line_num, row[self.id_column])
                        )
                    if pk in rows:
                        raise CommandError(f"Duplicate annotation id in CSV: {pk}")
                    value = (row[self.content_column] or "").strip()
                    rows[pk] = re.sub(r"[\r\n]+", " ", value)
        except FileNotFoundError:
            raise CommandError(f"CSV file not found: {path}")
        return rows

    @staticmethod
    def validate(value, content):
        """Check that marked content can be parsed and its text matches the
        annotation content; raises :class:`ValueError` if not"""
        try:
            html = marked_content_html(value)
        except TypeError:
            # body value is not a string
            html = None
        if html is None:
            raise ValueError("marked content could not be parsed")
        # same comparison used to decide whether to display marked content
        marked = Annotation(content=content, marked_content=value)
        text = re.sub(r"</?mark[^>]*>", "", html)
        if marked._strip_ws(text) != marked._strip_ws(marked.body_content or ""):
            raise ValueError("text does not match annotation content")
