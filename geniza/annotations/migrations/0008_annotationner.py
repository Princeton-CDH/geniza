import django.db.models.deletion
from django.db import migrations, models

BATCH_SIZE = 1000


def move_tags_to_ner_table(apps, schema_editor):
    """copy NER tags from annotations to the new table"""
    Annotation = apps.get_model("annotations", "Annotation")
    AnnotationNER = apps.get_model("annotations", "AnnotationNER")
    tagged = Annotation.objects.filter(ner_tags__isnull=False).values_list(
        "pk", "ner_tags"
    )
    AnnotationNER.objects.bulk_create(
        (
            AnnotationNER(annotation_id=pk, ner_tags=tags)
            for pk, tags in tagged.iterator()
        ),
        batch_size=BATCH_SIZE,
    )


def move_tags_to_annotations(apps, schema_editor):
    """copy NER tags back from the separate table to annotations"""
    Annotation = apps.get_model("annotations", "Annotation")
    AnnotationNER = apps.get_model("annotations", "AnnotationNER")
    annotations = []
    for pk, tags in AnnotationNER.objects.values_list(
        "annotation_id", "ner_tags"
    ).iterator():
        annotations.append(Annotation(pk=pk, ner_tags=tags))
    # update directly, without changing modified dates
    Annotation.objects.bulk_update(annotations, ["ner_tags"], batch_size=BATCH_SIZE)


class Migration(migrations.Migration):
    dependencies = [
        ("annotations", "0007_annotation_ner_tags"),
    ]

    operations = [
        migrations.CreateModel(
            name="AnnotationNER",
            fields=[
                (
                    "annotation",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="ner",
                        serialize=False,
                        to="annotations.annotation",
                    ),
                ),
                (
                    "ner_tags",
                    models.JSONField(
                        help_text="Named entity tags with start and end character offsets",
                        verbose_name="NER tags",
                    ),
                ),
            ],
            options={
                "verbose_name": "annotation NER tags",
                "verbose_name_plural": "annotation NER tags",
                "db_table": "annotations_ner",
            },
        ),
        migrations.RunPython(move_tags_to_ner_table, move_tags_to_annotations),
        migrations.RemoveField(
            model_name="annotation",
            name="ner_tags",
        ),
    ]
