"""
Script to remove named entity tags from documents in a range of PGPIDs
(inclusive of both the first and last PGPID).

Intended to be run manually from the shell as follows:
./manage.py remove_engdocdesc_ner_tags 444 500

Use the same PGPID twice to remove tags from a single document, and
--dry-run to preview without saving.
"""

from django.core.management.base import BaseCommand, CommandError

from geniza.corpus.models import DocumentNER


class Command(BaseCommand):
    """Remove named entity tags from documents in a range of PGPIDs"""

    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("start", type=int, help="First PGPID in the range")
        parser.add_argument("end", type=int, help="Last PGPID in the range (inclusive)")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report how many documents would be changed without saving anything",
        )

    def handle(self, *args, **options):
        start, end = options["start"], options["end"]
        if start > end:
            raise CommandError(
                f"Start of range ({start}) must not be greater than end ({end})"
            )

        # (relations support gte/lte but not range)
        tags = DocumentNER.objects.filter(document__gte=start, document__lte=end)
        if options["dry_run"]:
            count = tags.count()
        else:
            # delete tags directly; documents (and their last modified dates)
            # are not changed, and tags are not indexed, so no need to reindex
            count, _ = tags.delete()

        self.stdout.write(
            self.style.SUCCESS(
                "%s tags from %d document(s) in PGPID range %d-%d"
                % (
                    "Would remove" if options["dry_run"] else "Removed",
                    count,
                    start,
                    end,
                )
            )
        )
