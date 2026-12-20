"""
Script to ingest named entity tags for English document descriptions from a CSV
with columns PGPID, plain_text (the description text that NER was run on)
and ner_spans: a JSON list of tags, with start and end character offsets
(end exclusive) in plain_text, e.g. [{"tag": "LOC", "start": 59, "end": 65}].
Any other columns are ignored.

Offsets are converted to refer to the document's current English description
by aligning the two texts character by character, as for annotations (see
:func:`~geniza.corpus.ner.convert_offsets`), so tags still fit when the two
differ in spacing or by small edits. If any tag can't be found in the current
description, or no longer covers the same text (ignoring whitespace), no tags
are ingested for that document and it is reported as failed: the NER text
doesn't match the current description. This happens when either one has been
revised since the other was exported, e.g. NER run on text from a more
up-to-date database.

Replaces any existing tags on the document with that PGPID. Rows with blank
tags are skipped, leaving existing tags in place; an empty list ([]) means
that there are no entities. Rows with invalid tags or tags beyond the end of
plain_text are also skipped and reported.

Intended to be run manually from the shell as follows:
./manage.py ingest_english_ner_tags english_all_ner_plain.csv

Use --dry-run to preview without saving.
"""

import csv
import json
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from geniza.corpus.models import Document, DocumentNER
from geniza.corpus.ner import convert_offsets

# descriptions may exceed the default limit of 128 KB per field
CSV_FIELD_SIZE_LIMIT = 10 * 1024 * 1024


class TextMismatch(ValueError):
    """Tags can't be aligned with the current description, because the text
    NER was run on differs from it (either one may be the newer version)"""


class Command(BaseCommand):
    """Ingest named entity tags for document descriptions from a CSV"""

    help = __doc__

    #: required CSV columns
    pgpid_column = "PGPID"
    #: description text that NER was run on
    text_column = "plain_text"
    tags_column = "ner_spans"

    def add_arguments(self, parser):
        parser.add_argument(
            "csv",
            help=f"Path to a CSV with {self.pgpid_column}, {self.text_column} "
            f"and {self.tags_column} columns",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be updated without saving anything",
        )

    def handle(self, *args, **options):
        rows = self.read_csv(options["csv"])
        documents = {
            pk: (description or "", ner_tags)
            for pk, description, ner_tags in Document.objects.values_list(
                "pk", "description_en", "ner__ner_tags"
            )
        }

        stats = Counter()
        updated = []
        # save all or nothing
        with transaction.atomic():
            for pgpid, (text, value) in rows.items():
                if pgpid not in documents:
                    stats["not found"] += 1
                    self.warn(f"PGPID {pgpid}: document not found")
                    continue
                if not value:
                    stats["blank"] += 1
                    continue
                description, existing_tags = documents[pgpid]
                try:
                    tags = self.parse_tags(value, description, text)
                except TextMismatch as err:
                    stats["mismatch"] += 1
                    self.stdout.write(
                        self.style.WARNING(
                            f"Failed PGPID {pgpid}: NER text doesn't match the "
                            f"current description; {err}"
                        )
                    )
                    continue
                except ValueError as err:
                    stats["invalid"] += 1
                    self.warn(f"PGPID {pgpid}: {err}")
                    continue
                if tags == existing_tags:
                    stats["unchanged"] += 1
                    continue
                stats["updated"] += 1
                if text != description:
                    stats["aligned"] += 1
                updated.append(DocumentNER(document_id=pgpid, ner_tags=tags))
            if updated and not options["dry_run"]:
                # save tags directly; documents (and their last modified
                # dates) are not changed, and tags are not indexed, so no
                # need to reindex
                DocumentNER.objects.bulk_create(
                    updated,
                    update_conflicts=True,
                    unique_fields=["document"],
                    update_fields=["ner_tags"],
                )

        self.stdout.write(
            self.style.SUCCESS(
                "%s %d document(s); %d unchanged, %d blank, %d invalid, "
                "%d failed (text mismatch), %d not found"
                % (
                    "Would update" if options["dry_run"] else "Updated",
                    stats["updated"],
                    stats["unchanged"],
                    stats["blank"],
                    stats["invalid"],
                    stats["mismatch"],
                    stats["not found"],
                )
            )
        )
        if stats["aligned"]:
            self.stdout.write(
                "%d of these had tags aligned with an edited description"
                % stats["aligned"]
            )

    def warn(self, message):
        """Report a skipped row"""
        self.stdout.write(self.style.WARNING(f"Skipped {message}"))

    def read_csv(self, path):
        """Read the CSV; returns a dictionary of (text, tags value) keyed on
        PGPID"""
        rows = {}
        csv.field_size_limit(CSV_FIELD_SIZE_LIMIT)
        try:
            # utf-8-sig handles files with or without a byte order mark
            with open(path, encoding="utf-8-sig", newline="") as csvfile:
                reader = csv.DictReader(csvfile)
                missing = {
                    self.pgpid_column,
                    self.text_column,
                    self.tags_column,
                } - set(reader.fieldnames or [])
                if missing:
                    raise CommandError(
                        "CSV is missing columns: %s" % ", ".join(sorted(missing))
                    )
                for row in reader:
                    try:
                        pgpid = int(row[self.pgpid_column])
                    except ValueError:
                        raise CommandError(
                            "Invalid PGPID on line %d: %r"
                            % (reader.line_num, row[self.pgpid_column])
                        )
                    if pgpid in rows:
                        raise CommandError(f"Duplicate PGPID in CSV: {pgpid}")
                    rows[pgpid] = (
                        row[self.text_column] or "",
                        (row[self.tags_column] or "").strip(),
                    )
        except FileNotFoundError:
            raise CommandError(f"CSV file not found: {path}")
        return rows

    @staticmethod
    def parse_tags(value, description, text):
        """Parse and validate the JSON list of tags for a description, with
        offsets in ``text`` (the text that NER was run on), and convert them
        to refer to the current description. Raises :class:`TextMismatch` if
        the tags can't be aligned with the description, and
        :class:`ValueError` if they are otherwise invalid."""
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
                and type(tag["start"]) is int
                and type(tag["end"]) is int
            ):
                raise ValueError(f"invalid tag {tag}")
            if not 0 <= tag["start"] < tag["end"] <= len(text):
                raise ValueError(
                    f"offsets do not fit text of length {len(text)}: {tag}"
                )
        if text == description:
            return tags
        try:
            return convert_offsets(text, tags, description, "current description")
        except ValueError as err:
            raise TextMismatch(str(err))
