import django.db.models.deletion
from django.db import migrations, models

BATCH_SIZE = 1000


def move_tags_to_ner_table(apps, schema_editor):
    """copy NER tags from documents to the new table"""
    Document = apps.get_model("corpus", "Document")
    DocumentNER = apps.get_model("corpus", "DocumentNER")
    tagged = Document.objects.filter(ner_tags__isnull=False).values_list(
        "pk", "ner_tags"
    )
    DocumentNER.objects.bulk_create(
        (DocumentNER(document_id=pk, ner_tags=tags) for pk, tags in tagged.iterator()),
        batch_size=BATCH_SIZE,
    )


def move_tags_to_documents(apps, schema_editor):
    """copy NER tags back from the separate table to documents"""
    Document = apps.get_model("corpus", "Document")
    DocumentNER = apps.get_model("corpus", "DocumentNER")
    documents = [
        Document(pk=pk, ner_tags=tags)
        for pk, tags in DocumentNER.objects.values_list(
            "document_id", "ner_tags"
        ).iterator()
    ]
    # update directly, without changing last modified dates or reindexing
    Document.objects.bulk_update(documents, ["ner_tags"], batch_size=BATCH_SIZE)


class Migration(migrations.Migration):
    dependencies = [
        ("corpus", "0054_document_ner_tags"),
    ]

    operations = [
        migrations.CreateModel(
            name="DocumentNER",
            fields=[
                (
                    "document",
                    models.OneToOneField(
                        db_column="pgpid",
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="ner",
                        serialize=False,
                        to="corpus.document",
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
                "verbose_name": "document NER tags",
                "verbose_name_plural": "document NER tags",
                "db_table": "documents_ner",
            },
        ),
        migrations.RunPython(move_tags_to_ner_table, move_tags_to_documents),
        migrations.RemoveField(
            model_name="document",
            name="ner_tags",
        ),
    ]
