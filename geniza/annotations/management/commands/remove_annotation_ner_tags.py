"""
Script to remove named entity tags from annotations on documents in a range of PGPIDs (inclusive of both the
first and last PGPID). Annotation content is not changed. Each annotation is
reported with its id and PGPID.

Intended to be run manually from the shell as follows:
./manage.py remove_annotation_ner_tags 444 500

Use the same PGPID twice to remove tags for a single document, and
--dry-run to preview without saving.
"""

from django.core.management.base import BaseCommand, CommandError

from geniza.annotations.models import Annotation, AnnotationNER


class Command(BaseCommand):
    """Remove named entity tags from annotations in a range of PGPIDs"""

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
            ner__isnull=False,
        )
        # report in order of PGPID; list before updating, since updated
        # annotations no longer match the filter
        found = list(
            annotations.order_by("footnote__object_id", "pk").values_list(
                "pk", "footnote__object_id"
            )
        )
        verb = "Would remove" if options["dry_run"] else "Removed"
        for pk, pgpid in found:
            self.stdout.write(f"{verb} tags from annotation {pk} (PGPID {pgpid})")
        count = len(found)
        if not options["dry_run"]:
            # delete tags directly; annotations (and their modified dates)
            # are not changed, and tags are not indexed
            AnnotationNER.objects.filter(
                annotation__in=[pk for pk, _ in found]
            ).delete()

        self.stdout.write(
            self.style.SUCCESS(
                "%s tags from %d annotation(s) in PGPID range %d-%d"
                % (
                    verb,
                    count,
                    start,
                    end,
                )
            )
        )
