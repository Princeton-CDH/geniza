"""
Script to ingest named entity tags for English document descriptions from a CSV
with columns PGPID and db_ner_spans: a JSON list of tags, with start and end
character offsets (end exclusive) in the English description, e.g.
[{"tag": "LOC", "start": 59, "end": 65}]

Replaces any existing tags on the document with that PGPID. Rows with blank
tags are skipped, leaving existing tags in place; an empty list ([]) means
that there are no entities. Rows with invalid tags, or tags beyond the end of
the current description, are skipped and reported.

Intended to be run manually from the shell as follows:
./manage.py ingest_engdocdesc_ner_tags english_ner_tags.csv

Use --dry-run to preview without saving.
"""

import csv
import json
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from geniza.corpus.models import Document, DocumentNER


class Command(BaseCommand):
    """Ingest named entity tags for document descriptions from a CSV"""

    help = __doc__

    #: required CSV columns
    pgpid_column = "PGPID"
    tags_column = "db_ner_spans"

    def add_arguments(self, parser):
        parser.add_argument(
            "csv",
            help=f"Path to a CSV with {self.pgpid_column} and {self.tags_column} columns",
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
            for pgpid, value in rows.items():
                if pgpid not in documents:
                    stats["not found"] += 1
                    self.warn(f"PGPID {pgpid}: document not found")
                    continue
                if not value:
                    stats["blank"] += 1
                    continue
                description, existing_tags = documents[pgpid]
                try:
                    tags = self.parse_tags(value, description)
                except ValueError as err:
                    stats["invalid"] += 1
                    self.warn(f"PGPID {pgpid}: {err}")
                    continue
                if tags == existing_tags:
                    stats["unchanged"] += 1
                    continue
                stats["updated"] += 1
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
                "%s %d document(s); %d unchanged, %d blank, %d invalid, %d not found"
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
        """Read the CSV; returns a dictionary of tags values keyed on PGPID"""
        rows = {}
        try:
            # utf-8-sig handles files with or without a byte order mark
            with open(path, encoding="utf-8-sig", newline="") as csvfile:
                reader = csv.DictReader(csvfile)
                missing = {self.pgpid_column, self.tags_column} - set(
                    reader.fieldnames or []
                )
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
                    rows[pgpid] = (row[self.tags_column] or "").strip()
        except FileNotFoundError:
            raise CommandError(f"CSV file not found: {path}")
        return rows

    @staticmethod
    def parse_tags(value, description):
        """Parse and validate the JSON list of tags for a description;
        raises :class:`ValueError` if invalid"""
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
            if not 0 <= tag["start"] < tag["end"] <= len(description):
                raise ValueError(
                    f"offsets do not fit description of length {len(description)}: {tag}"
                )
        return tags
