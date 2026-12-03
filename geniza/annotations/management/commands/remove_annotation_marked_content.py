"""
Script to remove marked content (annotation content with named entity tags)
from annotations on documents in a range of PGPIDs (inclusive of both the
first and last PGPID). Annotation content is not changed.

Intended to be run manually from the shell as follows:
./manage.py remove_annotation_marked_content 444 500

Use the same PGPID twice to remove marked content for a single document, and
--dry-run to preview without saving.
"""

from django.core.management.base import BaseCommand, CommandError

from geniza.annotations.models import Annotation


class Command(BaseCommand):
    """Remove marked content from annotations in a range of PGPIDs"""

    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("start", type=int, help="First PGPID in the range")
        parser.add_argument("end", type=int, help="Last PGPID in the range (inclusive)")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report how many annotations would be changed without saving anything",
        )

    def handle(self, *args, **options):
        start, end = options["start"], options["end"]
        if start > end:
            raise CommandError(
                f"Start of range ({start}) must not be greater than end ({end})"
            )

        annotations = Annotation.objects.filter(
            footnote__content_type__app_label="corpus",
            footnote__content_type__model="document",
            footnote__object_id__range=(start, end),
            marked_content__isnull=False,
        )
        if options["dry_run"]:
            count = annotations.count()
        else:
            # update directly instead of calling save, which would change
            # the modified date; marked content is not indexed
            count = annotations.update(marked_content=None)

        self.stdout.write(
            self.style.SUCCESS(
                "%s marked content from %d annotation(s) in PGPID range %d-%d"
                % (
                    "Would remove" if options["dry_run"] else "Removed",
                    count,
                    start,
                    end,
                )
            )
        )
