import itertools
import logging
import re
from collections import defaultdict
from copy import deepcopy
from datetime import datetime
from functools import cached_property
from itertools import chain

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.contrib.humanize.templatetags.humanize import ordinal
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models, transaction
from django.db.models.functions import Concat
from django.db.models.query import Prefetch
from django.db.models.signals import pre_delete
from django.templatetags.static import static
from django.urls import reverse
from django.utils.html import strip_tags
from django.utils.safestring import mark_safe
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from djiffy.models import Manifest
from modeltranslation.manager import MultilingualQuerySet
from parasolr.django.indexing import ModelIndexable
from piffle.image import IIIFImageClient
from piffle.presentation import IIIFException, IIIFPresentation
from requests.exceptions import ConnectionError
from taggit.managers import TaggableManager
from unidecode import unidecode
from urllib3.exceptions import HTTPError, NewConnectionError

from geniza.annotations.models import Annotation
from geniza.common.models import (
    DisplayLabelMixin,
    TaggableMixin,
    TrackChangesModel,
    cached_class_property,
)
from geniza.common.signals import detach_logentries
from geniza.common.utils import absolutize_url
from geniza.corpus.annotation_utils import document_id_from_manifest_uri
from geniza.corpus.dates import DocumentDateMixin, PartialDate, standard_date_display
from geniza.corpus.iiif_utils import GenizaManifestImporter, get_iiif_string
from geniza.corpus.ner import realign_tags
from geniza.corpus.solr_queryset import DocumentSolrQuerySet
from geniza.footnotes.models import Creator, Footnote

logger = logging.getLogger(__name__)


class CollectionManager(models.Manager):
    """Custom manager for :class:`Collection` with natural key lookup"""

    def get_by_natural_key(self, name, library):
        """get by natural key: combination of name and library"""
        return self.get(name=name, library=library)


class Collection(models.Model):
    """Collection or library that holds Geniza fragments"""

    library = models.CharField(max_length=255, blank=True)  # optional
    lib_abbrev = models.CharField("Library Abbreviation", max_length=255, blank=True)
    abbrev = models.CharField("Collection Abbreviation", max_length=255, blank=True)
    name = models.CharField(
        "Collection Name",
        max_length=255,
        blank=True,
        help_text="Collection name, if different than Library",
    )
    location = models.CharField(
        max_length=255, help_text="Current location of the collection", blank=True
    )
    url = models.URLField(
        "URL", blank=True, help_text="Link to this collection on the web"
    )

    objects = CollectionManager()

    class Meta:
        # sort on the combination of these fields, since many are optional
        # NOTE: this causes problems for sorting related models in django admin
        # (i.e., sorting fragments by collection); see corpus admin for workaround
        ordering = [
            Concat(
                models.F("lib_abbrev"),
                models.F("abbrev"),
                models.F("name"),
                models.F("library"),
            )
        ]
        constraints = [
            # require at least one of library OR name
            models.CheckConstraint(
                check=(models.Q(library__regex=".+") | models.Q(name__regex=".+")),
                name="req_library_or_name",
            ),
            models.UniqueConstraint(
                fields=["library", "name"], name="unique_library_name"
            ),
        ]

    def __str__(self):
        # by default, combine abbreviations
        values = [val for val in (self.lib_abbrev, self.abbrev) if val]
        # but abbreviations are optional, so fallback to names
        if not values:
            values = [val for val in (self.name, self.library) if val]
        return ", ".join(values)

    def natural_key(self):
        """natural key: tuple of name and library"""
        return (self.name, self.library)

    @property
    def full_name(self):
        """attempt to combine library and collection name into a human readable format"""
        return ", ".join([n for n in [self.library, self.name] if n])


class LanguageScriptManager(models.Manager):
    """Custom manager for :class:`LanguageScript` with natural key lookup"""

    def get_by_natural_key(self, language, script):
        """get by natural key: combination of language and script"""
        return self.get(language=language, script=script)


class LanguageScript(models.Model):
    """Combination language and script"""

    language = models.CharField(max_length=255)
    script = models.CharField(max_length=255)
    display_name = models.CharField(
        max_length=255,
        blank=True,
        unique=True,
        null=True,
        help_text="Option to override the autogenerated language-script name",
    )
    iso_code = models.CharField(
        "ISO Code",
        max_length=3,
        blank=True,
        help_text="ISO 639 code for this language (2 or 3 letters)",
    )

    objects = LanguageScriptManager()

    class Meta:
        verbose_name = "Language + Script"
        verbose_name_plural = "Languages + Scripts"
        ordering = ["display_name", "language"]
        constraints = [
            models.UniqueConstraint(
                fields=["language", "script"], name="unique_language_script"
            )
        ]

    def __str__(self):
        # Allow display_name to override autogenerated string
        # otherwise combine language and script
        #   e.g. Judaeo-Arabic (Hebrew script)
        return self.display_name or f"{self.language} ({self.script} script)"

    def natural_key(self):
        """natural key: tuple of language and script"""
        return (self.language, self.script)


class Provenance(models.Model):
    """A provenance designation for a :class:`Fragment`."""

    name = models.CharField(max_length=255)

    def __str__(self):
        return self.name


class MaterialSupport(models.Model):
    """The physical material of a `Fragment`."""

    name = models.CharField(max_length=255)

    def __str__(self):
        return self.name


class FragmentManager(models.Manager):
    """Custom manager for :class:`Fragment` with natural key lookup"""

    def get_by_natural_key(self, shelfmark):
        """get fragment by natural key: shelfmark"""
        return self.get(shelfmark=shelfmark)


class Fragment(TrackChangesModel):
    """A single fragment or multifragment held by a
    particular library or archive."""

    shelfmark = models.CharField(max_length=255, unique=True)
    # multiple, semicolon-delimited values. Keeping as single-valued for now
    old_shelfmarks = models.CharField(
        "Historical Shelfmarks",
        blank=True,
        max_length=500,
        help_text="Semicolon-delimited list of previously used shelfmarks; "
        + "automatically updated on shelfmark change.",
    )
    collection = models.ForeignKey(
        Collection, blank=True, on_delete=models.SET_NULL, null=True
    )
    url = models.URLField(
        "URL", blank=True, help_text="Link to library catalog record for this fragment."
    )
    iiif_url = models.URLField("IIIF URL", blank=True)
    is_multifragment = models.BooleanField(
        "Multifragment",
        default=False,
        help_text="True if there are multiple fragments in one shelfmark",
    )

    material_support = models.ForeignKey(
        MaterialSupport,
        verbose_name="Material support",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        help_text="The physical material of the fragment",
    )
    provenance_display = models.ForeignKey(
        Provenance,
        verbose_name="Provenance",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        help_text="Origin of this fragment, for public display.",
    )
    provenance = models.TextField(
        "Provenance notes",
        blank=True,
        help_text="Detailed origin and acquisition history of this fragment.",
    )
    notes = models.TextField(blank=True)
    needs_review = models.TextField(
        blank=True,
        help_text="Enter text here if an administrator needs to review this fragment.",
    )

    manifest = models.ForeignKey(Manifest, null=True, on_delete=models.SET_NULL)

    created = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True)

    objects = FragmentManager()

    # NOTE: may want to add optional ForeignKey to djiffy Manifest here
    # (or property to find by URI if not an actual FK)

    class Meta:
        ordering = ["shelfmark"]

    def __str__(self):
        return self.shelfmark

    def natural_key(self):
        """natural key: shelfmark"""
        return (self.shelfmark,)

    def iiif_images(self, allow_network_reqs=True):
        """IIIF image URLs for this fragment. Returns a list of
        :class:`~piffle.image.IIIFImageClient` and corresponding list of labels,
        or None if this fragement has no IIIF url associated."""

        # if there is no iiif for this fragment, bail out
        if not self.iiif_url:
            return None
        images = []
        labels = []
        canvases = []
        # use images from locally cached manifest if possible
        if self.manifest:
            manifest_canvases = self.manifest.canvases.all()
            # handle no canvases on manifest; cached QS will not incur extra DB hit
            if not manifest_canvases.count():
                return None
            else:
                for canvas in manifest_canvases:
                    images.append(canvas.image)
                    labels.append(canvas.label)
                    canvases.append(canvas.uri)

        # if not cached, load from remote url
        elif allow_network_reqs:
            try:
                manifest = IIIFPresentation.from_url(self.iiif_url)
                for canvas in manifest.sequences[0].canvases:
                    image_id = canvas.images[0].resource.service.id
                    images.append(IIIFImageClient(*image_id.rsplit("/", 1)))
                    # label provides library's recto/verso designation
                    labels.append(canvas.label)
                    canvases.append(canvas.id)
            except (IIIFException, ConnectionError, HTTPError):
                logger.warning("Error loading IIIF manifest: %s" % self.iiif_url)
                return None

        return images, labels, canvases

    @staticmethod
    def admin_thumbnails(images, labels, canvases=[], selected=[]):
        """Convenience method for generating IIIF thumbnails HTML from lists of images and labels;
        separated for reuse in Document"""
        return mark_safe(
            " ".join(
                # include label as title for now; include canvas as data attribute for reordering
                # on Document
                '<div class="admin-thumbnail%s" title="%s" %s><img src="%s" loading="lazy" height="%d" /></div>'
                % (
                    " selected" if i in selected else "",
                    labels[i],
                    (
                        f'data-canvas="{list(canvases)[i]}"'
                        if canvases and len(canvases) > i
                        else ""
                    ),
                    img,
                    img.size.options["height"] if hasattr(img, "size") else 200,
                )
                for i, img in enumerate(images)
            )
        )

    def iiif_thumbnails(self, selected=[], canvases=[]):
        """html for thumbnails of iiif image, for display in admin"""
        iiif_images = self.iiif_images()
        if iiif_images is None:
            # if there are no iiif images for this fragment, use placeholder
            # images for recto/verso side selection
            recto_img = static("img/ui/all/all/recto-placeholder.svg")
            verso_img = static("img/ui/all/all/verso-placeholder.svg")
            image_urls = [recto_img, verso_img]
            labels = [f"{self.shelfmark} recto", f"{self.shelfmark} verso"]
        else:
            images, labels, canvases = iiif_images
            labels = [f"{self.shelfmark} {label}" for label in labels]
            image_urls = [img.size(height=200) for img in images]
        return Fragment.admin_thumbnails(
            image_urls, labels, canvases=canvases, selected=selected
        )

    # CUDL manifests attribution include a metadata statement, but it
    # is not relevant for us since we aren't displaying their metadata
    cudl_metadata_str = "This metadata is published free of restrictions, under the terms of the Creative Commons CC0 1.0 Universal Public Domain Dedication."

    @property
    def attribution(self):
        """Generate an attribution for this fragment"""
        # pull from locally cached manifest
        # (don't hit remote url if not cached)
        if self.manifest:
            attribution = get_iiif_string(
                self.manifest.extra_data.get("attribution", "")
            )
            if attribution:
                # Remove CUDL metadata string from displayed attribution
                return mark_safe(
                    attribution.replace(self.cudl_metadata_str, "").strip()
                )

    @property
    @admin.display(description="Provenance from IIIF manifest")
    def iiif_provenance(self):
        """Generate a provenance statement for this fragment from IIIF"""
        if self.manifest and self.manifest.metadata:
            return get_iiif_string(self.manifest.metadata.get("Provenance", ""))

    def clean(self):
        """Custom validation and cleaning; currently only :meth:`clean_iiif_url`"""
        self.clean_iiif_url()

    def clean_iiif_url(self):
        """Remove redundant manifest parameter from IIIF url when present"""
        # some iiif viewers have a terrible convention of repeating the full manifest
        # url in a query string; strip that out if it's there
        self.iiif_url = self.iiif_url.split("?manifest=")[0]

    @classmethod
    def view_to_iiif_url(cls, url):
        """Generate IIIF Manifest URL based on view url, if it can
        be determined automatically"""

        if (
            "cudl.lib.cam.ac.uk/view/" in url
            or "digitalcollections.manchester.ac.uk/view/" in url
        ):
            # cambridge (and manchester digital collections) iiif manifest
            # links use the same id as view links
            # NOTE: should exclude search link like this one:
            # https://cudl.lib.cam.ac.uk/search?fileID=&keyword=T-s%2013J33.12
            iiif_link = url.replace("/view/", "/iiif/")
            # view links end with /1 or /2 but iiif link does not include it
            return re.sub(r"/\d$", "", iiif_link)
        elif "colenda.library.upenn.edu/catalog/" in url:
            # UPenn view links are /catalog/81431-p3891287r
            # and iiif links are /items/ark:/81431/p3891287r
            return re.sub(
                r"/catalog/([A-Za-z0-9]+)-([A-Za-z0-9]+)$",
                r"/items/ark:/\1/\2/manifest",
                url,
            )
        return ""

    def save(self, *args, **kwargs):
        """Remember how shelfmarks have changed by keeping a semi-colon list
        in the old_shelfmarks field"""
        if self.pk and self.has_changed("shelfmark"):
            if self.old_shelfmarks:
                old_shelfmarks = set(self.old_shelfmarks.split(";"))
                old_shelfmarks.add(self.initial_value("shelfmark"))
                self.old_shelfmarks = ";".join(old_shelfmarks - {self.shelfmark})
            else:
                self.old_shelfmarks = self.initial_value("shelfmark")

        if self.url and not self.iiif_url:
            self.iiif_url = Fragment.view_to_iiif_url(self.url)

        # if iiif url is set and manifest is not available, or iiif url has changed,
        # import the manifest
        if self.iiif_url and not self.manifest or self.has_changed("iiif_url"):
            # if iiif url has changed and there is a value, import and update
            if self.iiif_url:
                try:
                    # importer should return the relevant manifest
                    # (either newly imported or already in the database)
                    imported = GenizaManifestImporter().import_paths([self.iiif_url])
                    self.manifest = imported[0] if imported else None
                except (IIIFException, NewConnectionError, ConnectionError):
                    # clear out the manifest if there was an error
                    self.manifest = None
                    # if saved via admin, alert the user
                    if hasattr(self, "request"):
                        messages.error(self.request, "Error loading IIIF manifest")

                # if there was no error but manifest is unset, warn
                if self.manifest is None and hasattr(self, "request"):
                    messages.warning(self.request, "Failed to cache IIIF manifest")
            else:
                # otherwise, clear the associated manifest (iiif url has been removed)
                self.manifest = None

        super(Fragment, self).save(*args, **kwargs)


class DocumentTypeManager(models.Manager):
    """Custom manager for :class:`DocumentType` with natural key lookup"""

    def get_by_natural_key(self, name):
        "natural key lookup, based on name"
        return self.get(name_en=name)


class DocumentType(DisplayLabelMixin, models.Model):
    """Controlled vocabulary of document types."""

    name = models.CharField(max_length=255, unique=True)
    display_label = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional label for display on the public site",
    )
    objects = DocumentTypeManager()

    @cached_class_property
    def objects_by_label(cls):
        return super().objects_by_label()

    class Meta:
        ordering = ["display_label", "name"]


class DocumentSignalHandlers:
    """Signal handlers for indexing :class:`Document` records when
    related records are saved or deleted."""

    # lookup from model verbose name to attribute on documents
    # for use in queryset filter
    model_filter = {
        "fragment": "fragments",
        "tag": "tags",
        "document type": "doctype",
        "tagged item": "tagged_items",
        "Related Fragment": "textblock",  # textblock verbose name
        "footnote": "footnotes",
        "source": "footnotes__source",
        "creator": "footnotes__source__authorship__creator",
        "annotation": "footnotes__annotation",
    }

    @staticmethod
    def related_change(instance, raw, mode):
        """reindex all associated documents when related data is changed"""
        # common logic for save and delete
        # raw = saved as presented; don't query the database
        if raw or not instance.pk:
            return
        # get related lookup for document filter
        model_name = instance._meta.verbose_name
        doc_attr = DocumentSignalHandlers.model_filter.get(model_name)
        # if handler fired on an model we don't care about, warn and exit
        if not doc_attr:
            logger.warning(
                "Indexing triggered on %s but no document attribute is configured"
                % model_name
            )
            return

        doc_filter = {"%s__pk" % doc_attr: instance.pk}
        docs = Document.items_to_index().filter(**doc_filter)
        if docs.exists():
            logger.debug(
                "%s %s, reindexing %d related document(s)",
                model_name,
                mode,
                docs.count(),
            )
            ModelIndexable.index_items(docs)

    @staticmethod
    def related_save(sender, instance=None, raw=False, **_kwargs):
        """reindex associated documents when a related object is saved"""
        # delegate to common method
        DocumentSignalHandlers.related_change(instance, raw, "save")

    @staticmethod
    def related_delete(sender, instance=None, raw=False, **_kwargs):
        """reindex associated documents when a related object is deleted"""
        # delegate to common method
        DocumentSignalHandlers.related_change(instance, raw, "delete")

    @staticmethod
    def related_save_doctype(
        sender, instance=None, raw=False, update_fields=None, **_kwargs
    ):
        """reindex associated documents when a related DocumentType is saved"""
        # for document type, if updating, only reindex docs if name_en or display_label_en updated
        if (
            not update_fields
            or "name_en" in update_fields
            or "display_label_en" in update_fields
        ):
            # delegate to common method
            DocumentSignalHandlers.related_change(instance, raw, "save")


class TagSignalHandlers:
    """Signal handlers for :class:`taggit.Tag` records."""

    @staticmethod
    def unidecode_tag(sender, instance, **kwargs):
        """Convert saved tags to ascii, stripping diacritics."""
        instance.name = unidecode(instance.name)

    @staticmethod
    def tagged_item_change(sender, instance, action, **kwargs):
        """Ensure document (=instance) is indexed after the tags m2m relationship is saved and the
        list of tags is pulled from the database, on any tag change."""
        if action in ["post_add", "post_remove", "post_clear"]:
            logger.debug("taggit.TaggedItem %s, reindexing related document", action)
            ModelIndexable.index_items(Document.objects.filter(pk=instance.pk))


class DocumentQuerySet(MultilingualQuerySet):
    def metadata_prefetch(self):
        """
        Returns a further QuerySet that has been prefetched for relevant document information.
        """
        return self.select_related("doctype").prefetch_related(
            "tags",
            "languages",
            Prefetch(
                "textblock_set",
                queryset=TextBlock.objects.select_related(
                    "fragment", "fragment__collection"
                ),
            ),
        )
        # NOTE: footnotes likely should be prefetched depending on use case,
        # but nested prefetching may vary

    def get_by_any_pgpid(self, pgpid):
        """Find a document by current or old pgpid"""
        return self.get(models.Q(id=pgpid) | models.Q(old_pgpids__contains=[pgpid]))


class PermalinkMixin:
    """Mixin to generate a permalink for Django model objects by removing language code
    from the object's absolute URL."""

    @property
    def permalink(self):
        # generate permalink without language url so that all versions have
        # the same link and users will be directed to their preferred language
        # - get current active language, or default language if not active
        lang = get_language() or settings.LANGUAGE_CODE
        return absolutize_url(self.get_absolute_url().replace(f"/{lang}/", "/"))


class DescriptionAuthorship(models.Model):
    """Ordered relationship between :class:`Creator` and :class:`Document`."""

    creator = models.ForeignKey(Creator, on_delete=models.CASCADE)
    document = models.ForeignKey("Document", on_delete=models.CASCADE)
    sort_order = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ("sort_order",)

    def __str__(self) -> str:
        return '%s, %s description author on "%s"' % (
            self.creator,
            ordinal(self.sort_order),
            "PGPID %d" % self.document.id,
        )


class Document(ModelIndexable, DocumentDateMixin, PermalinkMixin, TaggableMixin):
    """A unified document such as a letter or legal document that
    appears on one or more fragments."""

    id = models.AutoField("PGPID", primary_key=True)

    fragments = models.ManyToManyField(
        Fragment, through="TextBlock", related_name="documents"
    )
    image_overrides = models.JSONField(
        null=False, blank=True, default=dict, verbose_name="Image Order/Rotation"
    )
    shelfmark_override = models.CharField(
        "Shelfmark Override",
        blank=True,
        max_length=500,
        help_text="Override default shelfmark display, e.g. to indicate a range of shelfmarks.",
    )
    description = models.TextField(blank=True)
    doctype = models.ForeignKey(
        DocumentType,
        blank=True,
        on_delete=models.SET_NULL,
        null=True,
        verbose_name="Type",
        help_text='Refer to <a href="%s" target="_blank">PGP Document Type Guide</a>'
        % settings.PGP_DOCTYPE_GUIDE,
    )
    tags = TaggableManager(blank=True, related_name="tagged_document")
    languages = models.ManyToManyField(
        LanguageScript, blank=True, verbose_name="Primary Languages"
    )
    secondary_languages = models.ManyToManyField(
        LanguageScript, blank=True, related_name="secondary_document"
    )
    language_note = models.TextField(
        blank=True, help_text="Notes on diacritics, vocalisation, etc."
    )
    notes = models.TextField(blank=True)
    created = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True)
    needs_review = models.TextField(
        blank=True,
        help_text="Enter text here if an administrator needs to review this document.",
    )
    old_pgpids = ArrayField(models.IntegerField(), null=True, verbose_name="Old PGPIDs")

    objects = DocumentQuerySet.as_manager()

    PUBLIC = "P"
    STATUS_PUBLIC = "Public"
    SUPPRESSED = "S"
    STATUS_SUPPRESSED = "Suppressed"
    STATUS_CHOICES = (
        (PUBLIC, STATUS_PUBLIC),
        (SUPPRESSED, STATUS_SUPPRESSED),
    )
    PUBLIC_LABEL = "Public"
    #: status of record; currently choices are public or suppressed
    status = models.CharField(
        max_length=2,
        choices=STATUS_CHOICES,
        default=PUBLIC,
        help_text="Decide whether a document should be publicly visible",
    )
    events = models.ManyToManyField(
        to="entities.Event",
        related_name="documents",
        verbose_name="Related Events",
        through="DocumentEventRelation",
    )
    footnotes = GenericRelation(Footnote, related_query_name="document")
    log_entries = GenericRelation(LogEntry, related_query_name="document")
    authors = models.ManyToManyField(
        to=Creator, verbose_name="Description Authors", through=DescriptionAuthorship
    )

    # Placeholder canvas to use when not all IIIF images are available
    PLACEHOLDER_CANVAS = {
        "image": {
            "info": static("img/ui/all/all/image-unavailable.png"),
        },
        "placeholder": True,
    }

    # NOTE: default ordering disabled for now because it results in duplicates
    # in django admin; see admin for ArrayAgg sorting solution
    class Meta:
        pass
        # abstract = False
        # ordering = [Least('textblock__fragment__shelfmark')]

    def __str__(self):
        if not self.id:
            return f"{self.shelfmark_override or '??'} (PGPID ??)"
        return f"{self.shelfmark_display or '??'} (PGPID {self.id or '??'})"

    def save(self, *args, **kwargs):
        # update standardized date if appropriate/supported
        # TODO: could improve by making use of track changes;
        # should we overwrite standard if original changed?
        try:
            self.standardize_date(update=True)
        except ValueError as e:
            # report to user when called via django admin and request is set
            if hasattr(self, "request"):
                messages.warning(self.request, "Error standardizing date: %s" % e)
            # otherwise ignore (unsupported date format)

        # cleanup unicode \xa0 from description, in all translated languages
        for lang_code, _ in settings.LANGUAGES:
            desc = getattr(self, "description_%s" % lang_code)
            if desc:
                # normalize to ascii space
                desc = re.sub(r"[\xa0 ]+", " ", desc)
                setattr(self, "description_%s" % lang_code, desc)

        # keep named entity tags in sync with the description; tags that have
        # been set are saved too, unless update_fields is given without them
        update_fields = kwargs.get("update_fields")
        realigned = self.update_ner_tags(update_fields)
        save_tags = realigned or update_fields is None or "ner_tags" in update_fields
        if update_fields is not None:
            # tags are not a field of this model
            kwargs["update_fields"] = set(update_fields) - {"ner_tags"}

        with transaction.atomic():
            # (saves nothing if update_fields is now empty)
            super().save(*args, **kwargs)
            if save_tags:
                self.save_ner_tags()

    #: cached properties that depend on :attr:`ner_tags`
    NER_CACHED_PROPERTIES = (
        "merged_ner_tags",
        "marked_description_html",
        "description_segments",
    )

    @property
    def ner_tags(self):
        """named entity tags in the English description, stored in
        :class:`DocumentNER`: a list of dictionaries with tag and start and
        end character offsets (end exclusive) in :attr:`description_en`,
        e.g. ``[{"tag": "LOC", "start": 59, "end": 65}]``; None if the
        description has not been tagged. Tags that are set are saved with
        the document."""
        if "_ner_tags" in self.__dict__:
            # set but not yet saved
            return self._ner_tags
        if self._state.adding:
            return None
        try:
            return self.ner.ner_tags
        except DocumentNER.DoesNotExist:
            return None

    @ner_tags.setter
    def ner_tags(self, value):
        self._ner_tags = value
        for name in self.NER_CACHED_PROPERTIES:
            self.__dict__.pop(name, None)

    def save_ner_tags(self):
        """Save tags set on :attr:`ner_tags`, if any: creates, updates, or
        (for None) deletes the document's :class:`DocumentNER`"""
        if "_ner_tags" not in self.__dict__:
            return
        tags = self.__dict__.pop("_ner_tags")
        if tags is None:
            DocumentNER.objects.filter(document=self).delete()
            self._state.fields_cache.pop("ner", None)
        else:
            self.ner, _ = DocumentNER.objects.update_or_create(
                document=self, defaults={"ner_tags": tags}
            )

    def refresh_from_db(self, *args, **kwargs):
        """Reload from the database, discarding unsaved :attr:`ner_tags`"""
        self.__dict__.pop("_ner_tags", None)
        super().refresh_from_db(*args, **kwargs)

    def update_ner_tags(self, update_fields=None):
        """If the English description differs from the saved version, update
        offsets in :attr:`ner_tags` to match. Does not save; returns True if
        tags were changed. Tags that have also been changed are left as is."""
        if self._state.adding or not self.ner_tags:
            return False
        # description is not being saved
        if update_fields is not None and not {"description", "description_en"} & set(
            update_fields
        ):
            return False
        # compare with the database, since the saved tags refer to that text
        saved = (
            Document.objects.filter(pk=self.pk)
            .values_list("description_en", "ner__ner_tags")
            .first()
        )
        if not saved:
            return False
        old_text, old_tags = saved[0] or "", saved[1]
        new_text = self.description_en or ""
        if old_text == new_text or old_tags != self.ner_tags:
            return False
        tags = realign_tags(old_text, new_text, old_tags)
        if tags == old_tags:
            return False
        # setting tags also clears cached properties based on them
        self.ner_tags = tags
        return True

    # NOTE: inherits clean() method from DocumentDateMixin
    # make sure to call super().clean() if extending!

    @classmethod
    def from_manifest_uri(cls, uri):
        """Given a manifest URI (as used in transcription annotations), find a Document matching
        its pgpid"""
        # will raise Resolver404 if url does not resolve
        return cls.objects.get(pk=document_id_from_manifest_uri(uri))

    @property
    def shelfmark(self):
        """shelfmarks for associated fragments"""
        # access via textblock so we follow specified order,
        # use dict keys to ensure unique
        return " + ".join(
            dict.fromkeys(
                block.fragment.shelfmark
                for block in self.textblock_set.all()
                if block.certain  # filter locally instead of in the db
            )
        )

    @property
    @admin.display(description="Shelfmark", ordering="shelfmk_all")
    def shelfmark_display(self):
        """Label for this document; by default, based on the combined shelfmarks from all certain
        associated fragments; uses :attr:`shelfmark_override` if set"""
        return self.shelfmark_override or self.shelfmark

    @property
    @admin.display(description="Historical shelfmarks")
    def fragment_historical_shelfmarks(self):
        """Property to display set of all historical shelfmarks on the document"""
        all_textblocks = self.textblock_set.all()
        all_fragments = [tb.fragment for tb in all_textblocks]
        return "; ".join(
            [frag.old_shelfmarks for frag in all_fragments if frag.old_shelfmarks]
        )

    @property
    def collections(self):
        """collection objects for associated fragments"""
        # append to a list in order.
        collections = []
        # cannot cast as set and then order because we need these ordered by
        # TextBlock.order, which cannot be retrieved from Collection objects
        # (the objects that would populate the set)
        for block in self.textblock_set.all().order_by("order"):
            if (
                block.fragment.collection
                and block.fragment.collection not in collections
            ):
                collections.append(block.fragment.collection)
        return collections

    @property
    def collection(self):
        """collection (abbreviation) for associated fragments"""
        return ", ".join([coll.abbrev for coll in self.collections])

    def all_languages(self):
        """comma delimited string of all primary languages for this document"""
        return ", ".join([str(lang) for lang in self.languages.all()])

    all_languages.short_description = "Language"

    def all_secondary_languages(self):
        """comma delimited string of all secondary languages for this document"""
        return ",".join([str(lang) for lang in self.secondary_languages.all()])

    all_secondary_languages.short_description = "Secondary Language"

    @cached_property
    def primary_lang_code(self):
        """Primary language code for this document, when there is only one
        primary language set and it has an ISO code available. Returns
        None if unset or unavailable.
        """
        # avoid using count() and first() so we don't hit the db for indexing
        if len(self.languages.all()) == 1:
            return self.languages.all()[0].iso_code or None

    @cached_property
    def primary_script(self):
        """Primary script for this document, if shared across all primary languages."""
        # aggregate all scripts for primary document languages
        # convert to set for uniqueness
        scripts = set([ls.script for ls in self.languages.all()])
        # if there is only one script, return it; otherwire return None
        if len(scripts) == 1:
            return list(scripts)[0]

    @property
    def formatted_citation(self):
        """a formatted citation for display at the bottom of Document detail pages"""
        available = "Available"
        if self.authors.exists():
            author = ""
            author_fullnames = [
                a.creator.firstname_lastname()
                for a in self.descriptionauthorship_set.all()
            ]
            # combine the last pair with and; combine all others with comma
            # thanks to https://stackoverflow.com/a/30084022
            if len(author_fullnames) > 1:
                author = " and ".join(
                    [", ".join(author_fullnames[:-1]), author_fullnames[-1]]
                )
            else:
                author = author_fullnames[0]
            available = "Description by %s available" % author
        at_pgp = "online through the Princeton Geniza Project at"
        today = datetime.today().strftime("%B %-d, %Y")
        tb_set = self.textblock_set.all()
        long_name = (
            " + ".join(
                dict.fromkeys(
                    f"{block.fragment.collection.full_name}, {block.fragment.shelfmark}"
                    for block in tb_set
                    if block.certain  # filter locally instead of in the db
                )
            )
            if all(block.fragment.collection for block in tb_set)
            else self.shelfmark
        )
        # Translators: accessibility label for permanent link to a document
        perma_label = _("Permalink")
        permalink = f'<a href="{self.permalink}" rel="bookmark" aria-label="{perma_label}">{self.permalink}</a>'
        return mark_safe(
            f"{long_name}. {available} {at_pgp} {permalink} (accessed {today})."
        )

    #: named entity tags in :attr:`ner_tags` to highlight
    ENTITY_TAGS = ("PER", "LOC")
    #: text between two person entities that are parts of one name ("b." for
    #: ben/ibn or "bt." for bat/bint, e.g. Yosef b. Kulayb)
    PATRONYMIC_RE = re.compile(r"\s+bt?\.\s*")

    @cached_property
    def merged_ner_tags(self):
        """Entities from :attr:`ner_tags` to highlight in the English
        description, as a list of (tag, start, end) in order. Only includes
        :attr:`ENTITY_TAGS`, without invalid or overlapping offsets; PER
        entities separated only by "b." or "bt." are merged into one."""
        text = self.description_en or ""
        entities = []
        position = 0
        for entity in sorted(self.ner_tags or [], key=lambda e: e["start"]):
            tag, start, end = entity["tag"], entity["start"], entity["end"]
            if tag not in self.ENTITY_TAGS or not position <= start < end <= len(text):
                continue
            if (
                entities
                and tag == entities[-1][0] == "PER"
                and self.PATRONYMIC_RE.fullmatch(text, position, start)
            ):
                # extend the previous entity, including the text between
                entities[-1] = (tag, entities[-1][1], end)
            else:
                entities.append((tag, start, end))
            position = end
        return entities

    @cached_property
    def description_segments(self):
        """English description split into segments for the admin editor,
        as a list of ``(text, tag)``; tag is the entity tag (e.g. "PER") for
        named entities in :attr:`merged_ner_tags`, None for other text. The
        text of all segments joined is the description, unchanged."""
        text = self.description_en or ""
        segments = []
        position = 0
        for tag, start, end in self.merged_ner_tags:
            if position < start:
                segments.append((text[position:start], None))
            segments.append((text[start:end], tag))
            position = end
        if position < len(text):
            segments.append((text[position:], None))
        return segments

    @cached_property
    def marked_description_html(self):
        """English description with named entities from :attr:`ner_tags`
        overlaid, as HTML for display. Entities in :attr:`ENTITY_TAGS` are
        wrapped in ``<mark class="entity-<tag>">`` (e.g. ``entity-per``); other
        tags, and any with invalid or overlapping offsets, are skipped. People
        separated only by "b." or "bt." are marked as a single entity.
        Offsets count unicode characters; the end offset is exclusive."""
        # NOTE: use the English field explicitly; with modeltranslation,
        # description depends on the active language
        text = self.description_en
        if not text or not self.ner_tags:
            return ""
        # text is not escaped, matching how description is rendered
        # (descriptions may contain inline HTML such as <b> and <em>)
        parts = []
        position = 0
        for tag, start, end in self.merged_ner_tags:
            parts.append(text[position:start])
            # if an entity includes inline HTML tags, only mark the text
            # around them, so that marks are not improperly nested
            for segment in re.split(r"(</?[A-Za-z][^<>]*>)", text[start:end]):
                if not segment.strip() or re.match(r"</?[A-Za-z]", segment):
                    parts.append(segment)
                else:
                    parts.append(f'<mark class="entity-{tag.lower()}">{segment}</mark>')
            position = end
        parts.append(text[position:])
        return "".join(parts)

    @property
    def description_translations(self):
        """list of dictionaries of translated descriptions, with one dict per
        language present, for the Document detail view. Example::

            [{'lang': 'he', 'content': 'he description'},
             {'lang': 'en', 'content': 'en description'}]
        """
        return self.get_description_translations()

    def get_description_translations(self, marked=False):
        """list of dictionaries of translated descriptions, as in
        :attr:`description_translations`. When ``marked`` is True, the
        English description is replaced by :attr:`marked_description_html`
        when available (e.g. for authenticated users)."""
        descriptions = []
        # check all languages we have configured
        for lang, _ in settings.LANGUAGES:
            field_name = f"description_{lang}"
            content = getattr(self, field_name, "")
            # use the NER-marked description for English when available
            if marked and lang == "en" and self.marked_description_html:
                content = self.marked_description_html
            # only include if it has content in this language
            if content and content.strip():
                descriptions.append({"lang": lang, "content": content})
        return descriptions

    def is_public(self):
        """admin display field indicating if doc is public or suppressed"""
        return self.status == self.PUBLIC

    is_public.short_description = "Public"
    is_public.boolean = True
    is_public.admin_order_field = "status"

    def get_absolute_url(self):
        """url for this document"""
        return reverse("corpus:document", args=[str(self.id)])

    def iiif_urls(self):
        """List of IIIF urls for images of the Document's Fragments."""
        return list(
            dict.fromkeys(
                filter(None, [b.fragment.iiif_url for b in self.textblock_set.all()])
            )
        )

    def iiif_images(self, filter_side=False, with_placeholders=False, thumbnail=False):
        """
        Dict of IIIF images and labels for images of the Document's Fragments, keyed on canvas.


        :param filter_side: if TextBlocks have side info, filter images by side (default: False)
        :param with_placeholders: if there are digital editions with canvases missing images,
            include placeholder images for each additional canvas (default: False)"""
        iiif_images = {}
        textblocks = self.textblock_set.all()

        # map textblock pks to their order for sorting
        tb_order_map = {tb.pk: tb.order for tb in textblocks}

        for b in textblocks:
            frag_images = b.fragment.iiif_images(allow_network_reqs=not thumbnail)
            if frag_images is not None:
                images, labels, canvases = frag_images
                for i, img in enumerate(images):
                    # include if filter inactive, no images selected, or this image is selected
                    if (
                        not filter_side
                        or not len(b.selected_images)
                        or i in b.selected_images
                    ):
                        iiif_images[canvases[i]] = {
                            "image": img,
                            "label": labels[i],
                            "canvas": canvases[i],
                            "shelfmark": b.fragment.shelfmark,
                            "rotation": 0,  # rotation to 0 by default; will change if overridden
                            "excluded": len(b.selected_images)
                            and i not in b.selected_images,
                            "tb_order": tb_order_map.get(b.pk, float("inf")),
                        }

        # when requested, include any placeholder canvas URIs referenced by any associated
        # transcriptions or translations
        if with_placeholders:
            # get all distinct canvas URIs across all annotations on this document
            distinct_canvases = (
                Annotation.objects.filter(
                    footnote__content_type=ContentType.objects.get_for_model(Document),
                    footnote__object_id=self.pk,
                    content__target__source__id__isnull=False,
                )
                .order_by()
                .values_list("content__target__source__id", flat=True)
                .distinct()
            )
            # loop through each canvas in case we need to add any placeholders
            for canvas_uri in distinct_canvases:
                if canvas_uri not in iiif_images:
                    # use placeholder image for each canvas not in iiif_images
                    iiif_images[canvas_uri] = deepcopy(Document.PLACEHOLDER_CANVAS)
                    uri_match = re.search(
                        r"textblock\/(?P<tb_pk>\d+)\/canvas\/(?P<canvas>\d)\/",
                        canvas_uri,
                    )
                    if uri_match:
                        # if this was created using placeholders in the transcription editor,
                        # try to ascertain and display the right fragment shelfmark and label
                        tb_pk = int(uri_match.group("tb_pk"))
                        tb_match_shelfmarks = [
                            tb.fragment.shelfmark for tb in textblocks if tb.pk == tb_pk
                        ]
                        if tb_match_shelfmarks:
                            iiif_images[canvas_uri]["shelfmark"] = tb_match_shelfmarks[
                                0
                            ]
                        iiif_images[canvas_uri]["label"] = (
                            "recto" if int(uri_match.group("canvas")) == 1 else "verso"
                        )
                        # keep track of textblock order for later sort
                        iiif_images[canvas_uri]["tb_order"] = tb_order_map.get(
                            tb_pk, float("inf")
                        )

        # if image_overrides not present, return list, sorted by TextBlock order
        if not self.image_overrides:
            return dict(
                sorted(
                    iiif_images.items(),
                    key=lambda item: item[1].get("tb_order", float("inf"))
                    or float("inf"),
                )
            )

        # sort canvases by "order" value
        sorted_overrides = sorted(
            self.image_overrides.items(),  # this will produce (canvas, overrides) tuples
            # get order if present; use ∞ as fallback to sort unordered to end of list
            key=lambda item: item[1].get("order", float("inf")),
        )
        # use that recreate dict keyed on canvas, but now in the overriden order
        ordered_images = {
            canvas: {
                # get values from original unordered dict
                **iiif_images.pop(canvas),
                # include rotation: overridden value or 0 degrees
                "rotation": int(override.get("rotation", 0)),
            }
            for canvas, override in sorted_overrides
            if canvas in iiif_images
        } or {}  # if condition is never met, instantiate empty dict (instead of set!)
        ordered_images.update(
            iiif_images  # add any remaining images after ordered ones
        )
        return ordered_images

    def list_thumbnail(self):
        """generate html for thumbnail of first image, for display in related documents lists"""
        iiif_images = self.iiif_images(thumbnail=True)
        if not iiif_images:
            return ""
        img = list(iiif_images.values())[0]
        return Fragment.admin_thumbnails(
            images=[
                img["image"]
                .size(height=60, width=60)
                .rotation(degrees=img["rotation"])
                .region(square=True)
            ],
            labels=[img["label"]],
            canvases=iiif_images.keys(),
        )

    def admin_thumbnails(self):
        """generate html for thumbnails of all iiif images, for image reordering UI in admin"""
        iiif_images = self.iiif_images(with_placeholders=True)
        if not iiif_images:
            return ""
        images = iiif_images.values()
        placeholder = lambda label: f"/static/img/ui/all/all/{label}-placeholder.svg"
        default_placeholder = Document.PLACEHOLDER_CANVAS["image"]["info"]
        # include shelfmark + page label
        labels = [
            " ".join(
                [
                    img["shelfmark"] if "shelfmark" in img else "",
                    img["label"] if "label" in img else "",
                ]
            )
            for img in images
        ]
        return Fragment.admin_thumbnails(
            images=[
                (
                    img["image"].size(height=200).rotation(degrees=img["rotation"])
                    if hasattr(img["image"], "size")
                    else (
                        placeholder(img["label"])
                        if "label" in img
                        else default_placeholder
                    )
                )
                for img in images
            ],
            labels=labels,
            canvases=iiif_images.keys(),
        )

    admin_thumbnails.short_description = "Image order/rotation overrides"

    def fragment_urls(self):
        """List of external URLs to view the Document's Fragments."""
        return list(
            dict.fromkeys(
                filter(None, [b.fragment.url for b in self.textblock_set.all()])
            )
        )

    def fragments_other_docs(self):
        """List of other documents that are on the same fragment(s) as this
        document (does not include suppressed documents). Returns a list of
        :class:`~corpus.models.Document` objects."""
        # get the set of all documents from all fragments, remove current document,
        # then convert back to a list
        return list(
            set(
                [
                    doc
                    for frag in self.fragments.all()
                    for doc in frag.documents.filter(status=Document.PUBLIC)
                ]
            )
            - {self}
        )

    @cached_property
    def related_documents(self):
        """List of other documents with any of the same shelfmarks as this
        document; does not include suppressed documents. Queries Solr and
        returns a list of :class:`dict` objects."""
        return DocumentSolrQuerySet().related_to(self)

    def has_transcription(self):
        """Admin display field indicating if document has a transcription."""
        # avoids an additional DB call for admin list view
        return any(
            [
                Footnote.DIGITAL_EDITION in note.doc_relation
                for note in self.footnotes.all()
            ]
        )

    has_transcription.short_description = "Transcription"
    has_transcription.boolean = True

    def has_translation(self):
        """Helper method to determine if document has a translation.

        :return: Whether document has translation
        :rtype: bool
        """
        return any(
            [
                Footnote.DIGITAL_TRANSLATION in note.doc_relation
                for note in self.footnotes.all()
            ]
        )

    has_translation.short_description = "Translation"
    has_translation.boolean = True

    def has_image(self):
        """Admin display field indicating if document has a IIIF image."""
        return any(self.iiif_urls())

    has_image.short_description = "Image"
    has_image.boolean = True
    has_image.admin_order_field = "textblock__fragment__iiif_url"

    def has_digital_content(self):
        """Helper method for the ITT viewer on the public front-end to determine whether a document
        has any images, digital editions, or digital translations."""
        return any(
            [
                self.has_image(),
                any(
                    [
                        Footnote.DIGITAL_EDITION in note.doc_relation
                        or Footnote.DIGITAL_TRANSLATION in note.doc_relation
                        for note in self.footnotes.all()
                    ]
                ),
            ]
        )

    @property
    def available_digital_content(self):
        """Helper method for the ITT viewer to collect all available panels into a list"""

        # NOTE: this is ordered by priority, with images first, then translations over
        # transcriptions.
        available_panels = []
        if self.has_image():
            available_panels.append("images")
        if self.has_translation():
            available_panels.append("translation")
        if self.has_transcription():
            available_panels.append("transcription")
        return available_panels

    @property
    def title(self):
        """Short title for identifying the document, e.g. via search."""
        return f"{self.doctype or _('Unknown type')}: {self.shelfmark_display or '??'}"

    def dating_range(self):
        """
        Return the start and end of the document's possible date range, as PartialDate objects,
        including standardized document dates and inferred Datings, if any exist.
        """
        # it is unlikely, but technically possible, that a document could have both on-document
        # dates and inferred datings, so find the min and max out of all of them.

        # start_date and end_date are PartialDate instances
        dating_range = [self.start_date or None, self.end_date or None]

        # bail out if we don't have any inferred datings
        # (use list on .all() for prefetch compatibility)
        inferred_datings = list(self.dating_set.all())
        if not inferred_datings:
            return tuple(dating_range)

        # loop through inferred datings to find min and max among all dates (including both
        # on-document and inferred)
        for inferred in inferred_datings:
            # get start from standardized date range (formatted as "date1/date2" or "date")
            split_date = inferred.standard_date.split("/")
            start = PartialDate(split_date[0])
            # get end from standardized date range
            end = PartialDate(split_date[1]) if len(split_date) > 1 else start
            dating_range = PartialDate.get_date_range(
                old_range=dating_range, new_range=[start, end]
            )

        return tuple(dating_range)

    def solr_dating_range(self):
        """Return the document's dating range, including inferred, as a Solr date range."""
        solr_dating_range = []
        # self.dating_range() should always return a tuple of two values
        for i, date in enumerate(self.dating_range()):
            if date:
                # min/max from dating_range, formatted YYYY-MM-DD or YYYY-MM or YYYY
                solr_dating_range.append(
                    date.isoformat(mode="max" if i == 1 else "min")
                )
        if not solr_dating_range:
            return None
        # if a single date instead of a range, just return that date
        if solr_dating_range[0] == solr_dating_range[1]:
            return solr_dating_range[0]
        # if there's more than one date, return as a range
        return "[%s TO %s]" % tuple(solr_dating_range)

    def editions(self):
        """All footnotes for this document where the document relation includes
        edition."""
        return self.footnotes.filter(doc_relation__contains=Footnote.EDITION).order_by(
            "source"
        )

    def digital_editions(self):
        """All footnotes for this document where the document relation includes
        digital edition."""

        return self.footnotes.filter(
            doc_relation__contains=Footnote.DIGITAL_EDITION
        ).order_by("source")

    def editors(self):
        """All unique authors of digital editions for this document."""
        return Creator.objects.filter(
            source__footnote__doc_relation__contains=Footnote.DIGITAL_EDITION,
            source__footnote__document=self,
        ).distinct()

    def digital_translations(self):
        """All footnotes for this document where the document relation includes
        digital translation."""

        return self.footnotes.filter(
            doc_relation__contains=Footnote.DIGITAL_TRANSLATION
        ).order_by("source")

    @property
    def default_translation(self):
        """The first translation footnote that is in the current language, or the first
        translation footnote ordered alphabetically by source if one is not available
        in the current language."""

        translations = self.digital_translations()
        in_language = translations.filter(source__languages__code=get_language())
        return in_language.first() or translations.first()

    def digital_footnotes(self):
        """All footnotes for this document where the document relation includes
        digital edition or digital translation."""

        return self.footnotes.filter(
            models.Q(doc_relation__contains=Footnote.DIGITAL_EDITION)
            | models.Q(doc_relation__contains=Footnote.DIGITAL_TRANSLATION)
        ).distinct()

    def sources(self):
        """All unique sources attached to footnotes on this document."""
        # use set and local references to avoid an extra db call
        return set([fn.source for fn in self.footnotes.all()])
        # return Source.objects.filter(footnote__document=self).distinct()

    def attribution(self):
        """Generate a tuple of three attribution components for use in IIIF manifests
        or wherever images/transcriptions need attribution."""

        # NOTE: For individual fragment attribution, use :class:`Fragment` method instead.

        # keep track of unique attributions so we can include them all
        extra_attrs_set = set()
        for url in self.iiif_urls():
            # NOTE: If this url fails, may raise IIIFException
            remote_manifest = IIIFPresentation.from_url(url)
            # CUDL attribution has some variation in tags;
            # would be nice to preserve tagged version,
            # for now, ignore tags so we can easily de-dupe
            try:
                extra_attrs_set.add(strip_tags(remote_manifest.attribution))
            except AttributeError:
                # attribution is optional, so ignore if not present
                pass
        pgp = _("Princeton Geniza Project")
        # Translators: attribution for local IIIF manifests
        attribution = _("Compilation by %(pgp)s." % {"pgp": pgp})
        if self.has_transcription():
            # Translators: attribution for local IIIF manifests that include transcription
            attribution = _("Compilation and transcription by %(pgp)s." % {"pgp": pgp})
        # Translators: manifest attribution note that content from other institutions may have restrictions
        additional_restrictions = _("Additional restrictions may apply.")

        return (
            attribution,
            additional_restrictions,
            extra_attrs_set,
        )

    @property
    def fragments_by_provenance(self):
        """Associated fragments ordered by provenance_display, if set"""
        return [
            frag
            for frag in self.fragments.order_by("provenance_display__name")
            if frag.provenance_display
        ]

    @property
    def fragments_by_material_support(self):
        """Associated fragments ordered by material_support, if set"""
        return [
            frag
            for frag in self.fragments.order_by("material_support__name")
            if frag.material_support
        ]

    @classmethod
    def total_to_index(cls):
        """static method to efficiently count the number of documents to index in Solr"""
        # quick count for parasolr indexing (don't do prefetching just to get the total!)
        return cls.objects.count()

    @classmethod
    def items_to_index(cls):
        """Custom logic for finding items to be indexed when indexing in
        bulk."""
        return Document.objects.prefetch_related(
            "tags",
            "languages",
            "secondary_languages",
            "log_entries",
            Prefetch(
                "textblock_set",
                queryset=TextBlock.objects.select_related(
                    "fragment", "fragment__collection", "fragment__manifest"
                ).prefetch_related(
                    "fragment__manifest__canvases",
                    "fragment__textblock_set",
                    "fragment__textblock_set__document",
                ),
            ),
            Prefetch(
                "footnotes",
                queryset=Footnote.objects.select_related(
                    "source", "source__source_type"
                ).prefetch_related(
                    "source__authorship_set",
                    "source__authorship_set__creator",
                    "source__languages",
                    "annotation_set",
                ),
            ),
        )

    @classmethod
    def prep_index_chunk(cls, chunk):
        """Prefetch related information when indexing in chunks
        (modifies queryset chunk in place)"""
        models.prefetch_related_objects(
            chunk,
            "doctype",
            "tags",
            "languages",
            "log_entries",
            "dating_set",
            "persondocumentrelation_set",
            "documentplacerelation_set",
            Prefetch(
                "textblock_set",
                queryset=TextBlock.objects.select_related(
                    "fragment", "fragment__collection", "fragment__manifest"
                ).prefetch_related(
                    "fragment__manifest__canvases",
                    "fragment__textblock_set",
                    "fragment__textblock_set__document",
                ),
            ),
            Prefetch(
                "footnotes",
                queryset=Footnote.objects.select_related(
                    "source", "source__source_type"
                ).prefetch_related(
                    "source__authorship_set",
                    "source__authorship_set__creator",
                    "source__languages",
                    "annotation_set",
                ),
            ),
        )
        return chunk

    def index_data(self):
        """data for indexing in Solr"""
        index_data = super().index_data()

        # get fragments via textblocks for correct order
        # and to take advantage of prefetching
        fragments = [tb.fragment for tb in self.textblock_set.all()]

        # get related documents: other textblocks on this document's fragments
        other_textblocks_docs = [
            f.textblock_set.exclude(document__pk=self.pk).values_list(
                "document__pk", flat=True
            )
            for f in fragments
        ]
        related_document_pks = set(itertools.chain.from_iterable(other_textblocks_docs))
        # filter by side so that search results only show the relevant side image(s)
        images = self.iiif_images(filter_side=True).values()
        # get related place IDs for join query on document dates
        places = list(self.documentplacerelation_set.values_list("place", flat=True))
        index_data.update(
            {
                "pgpid_i": self.id,
                # type gets matched back to DocumentType object in get_result_document, for i18n;
                # should always be indexed in English
                "type_s": (
                    (
                        self.doctype.display_label_en
                        or self.doctype.name_en
                        or str(self.doctype)
                    )
                    if self.doctype
                    else "Unknown type"
                ),
                "description_en_bigram": strip_tags(self.description_en),
                "description_he_bigram": strip_tags(self.description_he),
                "description_ar_bigram": strip_tags(self.description_ar),
                "notes_t": self.notes or None,
                "needs_review_t": self.needs_review or None,
                # index shelfmark label as a string (combined shelfmark OR shelfmark override)
                "shelfmark_s": self.shelfmark_display,
                # index individual shelfmarks for search (includes uncertain fragments)
                "fragment_shelfmark_ss": [f.shelfmark for f in fragments],
                # index any old/historic shelfmarks as a list
                # split multiple shelfmarks on any one fragment into a list;
                # flatten the lists into a single list
                "fragment_old_shelfmark_ss": list(
                    chain(*[f.old_shelfmarks.split("; ") for f in fragments])
                ),
                # combined original/standard document date for display
                "document_date_t": strip_tags(self.document_date) or None,
                # inferred document date for display
                "document_dating_t": standard_date_display(
                    "/".join([d.isoformat() for d in self.dating_range() if d])
                ),
                # date range for filtering
                "document_date_dr": self.solr_date_range(),
                # date range for filtering, but including inferred datings if any exist
                "document_dating_dr": self.solr_dating_range(),
                # historic date, for searching
                # start/end of document date or date range
                "start_date_i": (
                    self.start_date.numeric_format() if self.start_date else None
                ),
                "end_date_i": (
                    self.end_date.numeric_format(mode="max") if self.end_date else None
                ),
                # start/end of document date or date range, including inferred datings, for sort
                "start_dating_i": (
                    self.dating_range()[0].numeric_format()
                    if self.dating_range()[0]
                    else None
                ),
                "end_dating_i": (
                    self.dating_range()[1].numeric_format(mode="max")
                    if self.dating_range()[1]
                    else None
                ),
                # library/collection possibly redundant?
                "collection_ss": [str(f.collection) for f in fragments],
                "tags_ss_lower": [t.name for t in self.tags.all()],
                "status_s": self.get_status_display(),
                "old_pgpids_is": self.old_pgpids,
                "language_code_s": self.primary_lang_code,
                "language_script_s": self.primary_script,
                "language_name_ss": [str(l) for l in self.languages.all()],
                # use image info link without trailing info.json to easily convert back to iiif image client
                # NOTE: if/when piffle supports initializing from full image uris, we could simplify this
                # code to index the full image url, with rotation overrides applied
                "iiif_images_ss": [
                    img["image"].info()[:-10]  # i.e., remove /info.json
                    for img in images
                ],
                "iiif_labels_ss": [img["label"] for img in images],
                "iiif_rotations_is": [img["rotation"] for img in images],
                "has_image_b": len(images) > 0,
                "people_count_i": self.persondocumentrelation_set.count(),
                "places_count_i": len(places),
                "places_ids_ss": [f"place.{id}" for id in places],
                "documents_count_i": len(related_document_pks),
            }
        )

        # count scholarship records by type
        footnotes = self.footnotes.all()
        counts = defaultdict(int)
        # collect transcription and translation texts for indexing
        transcription_texts = []
        transcription_texts_plaintext = []
        transcription_texts_plaintext_names = []
        translation_texts = []
        translation_texts_plaintext = []
        translation_texts_plaintext_names = []
        # keep track of translation language for RTL/LTR display
        translation_langcode = ""
        translation_langdir = "ltr"
        # keep track of translation language names for faceted filtering
        translation_languages = []

        # dict of sets of relations; keys are each source attached to any footnote on this document
        source_relations = defaultdict(set)

        for fn in footnotes:
            # if this is an edition/transcription, get html version for indexing
            if Footnote.DIGITAL_EDITION in fn.doc_relation:
                content = fn.content_html_str
                if content:
                    transcription_texts.append(Footnote.explicit_line_numbers(content))
                    fn_name = str(fn.source)
                    for canvas in fn.content_text_canvases:
                        # index plaintext only, per-canvas, for regex
                        transcription_texts_plaintext.append(canvas)
                        transcription_texts_plaintext_names.append(fn_name)
            elif Footnote.DIGITAL_TRANSLATION in fn.doc_relation:
                content = fn.content_html_str
                if content:
                    translation_texts.append(Footnote.explicit_line_numbers(content))
                    fn_name = str(fn.source)
                    for canvas in fn.content_text_canvases:
                        # index plaintext only, per-canvas, for regex
                        translation_texts_plaintext.append(canvas)
                        translation_texts_plaintext_names.append(fn_name)
                    # TODO: Index translations in different languages separately
                    if fn.source.languages.exists():
                        lang = fn.source.languages.first()
                        translation_langcode = lang.code
                        translation_langdir = lang.direction
                        translation_languages = [
                            l.name
                            for l in fn.source.languages.all()
                            if "Unspecified" not in l.name
                        ]
            # add any doc relations to this footnote's source's set in source_relations
            source_relations[fn.source] = source_relations[fn.source].union(
                fn.doc_relation
            )

        # make sure digital editions/translations are also counted,
        # whether or not there is a separate edition/translation footnote
        for source, doc_relations in source_relations.items():
            if Footnote.DIGITAL_EDITION in doc_relations:
                source_relations[source].add(Footnote.EDITION)
            if Footnote.DIGITAL_TRANSLATION in doc_relations:
                source_relations[source].add(Footnote.TRANSLATION)

        # flatten sets of relations by source into a list of relations
        for relation in list(chain(*source_relations.values())):
            # add one for each relation in the flattened list
            counts[relation] += 1

        index_data.update(
            {
                "num_editions_i": counts[Footnote.EDITION],
                "num_translations_i": counts[Footnote.TRANSLATION],
                "num_discussions_i": counts[Footnote.DISCUSSION],
                # count each unique source as one scholarship record
                "scholarship_count_i": len(source_relations.keys()),
                # preliminary scholarship record indexing
                # (may need splitting out and weighting based on type of scholarship)
                "scholarship_t": [fn.display() for fn in footnotes],
                # transcription content as html
                "text_transcription": transcription_texts,
                # transcription content as plaintext
                "transcription_regex": transcription_texts_plaintext,
                "transcription_regex_names_ss": transcription_texts_plaintext_names,
                "translation_languages_ss": translation_languages,
                "translation_language_code_s": translation_langcode,
                "translation_language_direction_s": translation_langdir,
                # translation content as html
                "text_translation": translation_texts,
                "translation_regex": translation_texts_plaintext,
                "translation_regex_names_ss": translation_texts_plaintext_names,
                "has_digital_edition_b": bool(counts[Footnote.DIGITAL_EDITION]),
                "has_digital_translation_b": bool(counts[Footnote.DIGITAL_TRANSLATION]),
                "has_discussion_b": bool(counts[Footnote.DISCUSSION]),
            }
        )

        # convert to list so we can do negative indexing, instead of calling last()
        # which incurs a database call
        try:
            last_log_entry = list(self.log_entries.all())[-1]
        except IndexError:
            # occurs in unit tests, and sometimes when new documents are indexed before
            # log entry is populated
            last_log_entry = None

        if last_log_entry:
            index_data["input_year_i"] = last_log_entry.action_time.year
            # TODO: would be nice to use full date to display year
            # instead of indexing separately
            # (may require parasolr datetime conversion support? or implement
            # in local queryset?)
            index_data["input_date_dt"] = (
                last_log_entry.action_time.isoformat().replace("+00:00", "Z")
            )
        elif self.created:
            # when log entry not available, use created date on document object
            # (will always exist except in some unit tests)
            index_data["input_year_i"] = self.created.year
            index_data["input_date_dt"] = self.created.isoformat().replace(
                "+00:00", "Z"
            )

        return index_data

    # define signal handlers to update the index based on changes
    # to other models
    index_depends_on = {
        "fragments": {
            "post_save": DocumentSignalHandlers.related_save,
            "pre_delete": DocumentSignalHandlers.related_delete,
        },
        "tags": {
            "post_save": DocumentSignalHandlers.related_save,
            "pre_delete": DocumentSignalHandlers.related_delete,
        },
        "doctype": {
            "post_save": DocumentSignalHandlers.related_save_doctype,
            "pre_delete": DocumentSignalHandlers.related_delete,
        },
        "textblock_set": {
            "post_save": DocumentSignalHandlers.related_save,
            "pre_delete": DocumentSignalHandlers.related_delete,
        },
        "footnotes.footnote": {
            "post_save": DocumentSignalHandlers.related_save,
            "pre_delete": DocumentSignalHandlers.related_delete,
        },
        "footnotes.source": {
            "post_save": DocumentSignalHandlers.related_save,
            "pre_delete": DocumentSignalHandlers.related_delete,
        },
        "footnotes.creator": {
            "post_save": DocumentSignalHandlers.related_save,
            "pre_delete": DocumentSignalHandlers.related_delete,
        },
        "annotations.annotation": {
            "post_save": DocumentSignalHandlers.related_save,
            "pre_delete": DocumentSignalHandlers.related_delete,
        },
    }

    @cached_property
    def manifest_uri(self):
        # manifest uri for the current document
        return "%s%s" % (
            settings.ANNOTATION_MANIFEST_BASE_URL,
            reverse("corpus-uris:document-manifest", args=[self.pk]),
        )

    def merge_with(self, merge_docs, rationale, user=None):
        """Merge the specified documents into this one. Combines all
        metadata into this document, adds the merged documents into
        list of old PGP IDs, and creates a log entry documenting
        the merge, including the rationale."""

        # if user is not specified, log entry will be associated with
        # script and document will be flagged for review
        script = False
        if user is None:
            user = User.objects.get(username=settings.SCRIPT_USERNAME)
            script = True

        # language codes are needed to merge description, which is translated
        language_codes = [lang_code for lang_code, lang_name in settings.LANGUAGES]

        # handle translated description: create a dict of descriptions
        # per supported language to aggregate and merge
        description_chunks = {
            lang_code: [getattr(self, "description_%s" % lang_code) or ""]
            for lang_code in language_codes
        }
        language_notes = [self.language_note] if self.language_note else []
        notes = [self.notes] if self.notes else []
        needs_review = [self.needs_review] if self.needs_review else []

        for doc in merge_docs:
            # handle document dates validation before making any changes;
            # mismatch should result in exception (caught by DocumentMerge.form_valid)
            if (
                (
                    # both documents have standard dates, and they don't match
                    doc.doc_date_standard
                    and self.doc_date_standard
                    and self.doc_date_standard != doc.doc_date_standard
                )
                or (
                    # both documents have original dates, and they don't match
                    doc.doc_date_original
                    and self.doc_date_original
                    and self.doc_date_original != doc.doc_date_original
                )
                or (
                    # other document has original, this doc has standard, and they don't match
                    doc.doc_date_original
                    and self.doc_date_standard
                    and doc.standardize_date() != self.doc_date_standard
                )
                or (
                    # other document has standard, this doc has original, and they don't match
                    doc.doc_date_standard
                    and self.doc_date_original
                    and self.standardize_date() != doc.doc_date_standard
                )
            ):
                raise ValidationError(
                    "Merged documents must not contain conflicting dates; resolve before merge"
                )

            # add any tags from merge document tags to primary doc
            self.tags.add(*doc.tags.names())

            # if not in conflict (i.e. missing or exact duplicate), copy dates to result document
            if doc.doc_date_standard:
                self.doc_date_standard = doc.doc_date_standard
            if doc.doc_date_original:
                self.doc_date_original = doc.doc_date_original
                self.doc_date_calendar = doc.doc_date_calendar

            # add inferred datings (conflicts or duplicates are post-merge
            # data cleanup tasks)
            for dating in doc.dating_set.all():
                self.dating_set.add(dating)

            # initialize old pgpid list if previously unset
            if self.old_pgpids is None:
                self.old_pgpids = []
            # add merge id to old pgpid list
            self.old_pgpids.append(doc.id)
            # add description if set and not duplicated
            # for all supported languages
            for lang_code in language_codes:
                description_field = "description_%s" % lang_code
                doc_description = getattr(doc, description_field)
                current_description = getattr(self, description_field) or ""
                if doc_description and doc_description not in current_description:
                    description_chunks[lang_code].append(
                        "Description from PGPID %s:\n%s" % (doc.id, doc_description)
                    )
            # add any notes
            if doc.notes:
                notes.append("Notes from PGPID %s:\n%s" % (doc.id, doc.notes))
            if doc.needs_review:
                needs_review.append(doc.needs_review)

            # add languages and secondary languages
            for lang in doc.languages.all():
                self.languages.add(lang)
            for lang in doc.secondary_languages.all():
                self.secondary_languages.add(lang)
            if doc.language_note:
                language_notes.append(doc.language_note)

            # if there are any textblocks with fragments not already
            # asociated with this document, reassociate
            # (i.e., for newly discovered joins)
            # does not deal with discrepancies between text block fields or order
            for textblock in doc.textblock_set.all():
                if textblock.fragment not in self.fragments.all():
                    self.textblock_set.add(textblock)

            # merge description authors
            self.authors.add(*doc.authors.all())

            self._merge_footnotes(doc)
            self._merge_logentries(doc)

            # merge relationships with models from the entities module
            self._merge_entities(doc, "person", "persondocumentrelation_set")
            self._merge_entities(doc, "place", "documentplacerelation_set")
            self._merge_entities(
                # DocumentEventRelation doens't have a type field
                doc,
                "event",
                "documenteventrelation_set",
                has_type=False,
            )

        # combine aggregated content for text fields
        for lang_code in language_codes:
            description_field = "description_%s" % lang_code
            # combine, but filter out any None values from unset content
            setattr(
                self,
                description_field,
                "\n".join([d for d in description_chunks[lang_code] if d]),
            )

        self.notes = "\n".join(notes)
        self.language_note = "; ".join(language_notes)
        # if merged via script, flag for review
        if script:
            needs_review.insert(0, "SCRIPTMERGE")
        self.needs_review = "\n".join(needs_review)

        # save current document with changes; delete merged documents
        self.save()
        merged_ids = ", ".join([str(doc.id) for doc in merge_docs])
        for doc in merge_docs:
            doc.delete()
        # create log entry documenting the merge; include rationale
        doc_contenttype = ContentType.objects.get_for_model(Document)
        LogEntry.objects.log_action(
            user_id=user.id,
            content_type_id=doc_contenttype.pk,
            object_id=self.pk,
            object_repr=str(self),
            change_message="merged with %s: %s" % (merged_ids, rationale),
            action_flag=CHANGE,
        )

    def _merge_footnotes(self, doc):
        # combine footnotes; footnote logic for merge_with
        for footnote in doc.footnotes.all():
            # check for match. for each pair of footnotes, there are two possible cases for
            # non-equivalence:
            # - the footnote to be merged in has annotations
            # - there are fields on the footnotes that don't match
            # in the former case, merge the two by migrating the annotations from the footnote to
            # be merged in to an otherwise matching footnote if there is one; else, add it to doc.
            # in the latter case, simply add the footnote to this document.

            if footnote.annotation_set.exists():
                try:
                    # if the footnote to be merged in has annotations, try to reassign them to an
                    # otherwise matching footnote to avoid unique constraint violation
                    self_fn = self.footnotes.get(
                        # for multiselect field list, need to cast to list to compare
                        doc_relation__in=list(footnote.doc_relation),
                        source_id=footnote.source.pk,
                    )
                    # copy over notes, location, url if missing from self_fn
                    for attr in ["notes", "location", "emendations", "url"]:
                        if not getattr(self_fn, attr) and getattr(footnote, attr):
                            setattr(self_fn, attr, getattr(footnote, attr))
                    self_fn.save()
                    # reassign each annotation's footnote to the footnote on this doc
                    for annotation in footnote.annotation_set.all():
                        annotation.footnote = self_fn
                        annotation.save()
                except Footnote.DoesNotExist:
                    # if there is no match, we are clear of any unique constaint violation and can
                    # simply add the footnote to this document
                    self.footnotes.add(footnote)
            elif not self.footnotes.includes_footnote(footnote):
                # if there is otherwise not a match, add the footnote to this document

                # first remove any digital doc relations to avoid unique constraint violation;
                # footnote should not have such a relation anyway if there are 0 annotations, so
                # this would be a data error.
                if Footnote.DIGITAL_EDITION in footnote.doc_relation:
                    footnote.doc_relation.remove(Footnote.DIGITAL_EDITION)
                    footnote.save()
                if Footnote.DIGITAL_TRANSLATION in footnote.doc_relation:
                    footnote.doc_relation.remove(Footnote.DIGITAL_TRANSLATION)
                    footnote.save()

                # then add to this document
                self.footnotes.add(footnote)

    def _merge_logentries(self, doc):
        # reassociate log entries; logic for merge_with
        # make a list of currently associated log entries to skip duplicates
        current_logs = [
            "%s_%s" % (le.user_id, le.action_time.isoformat())
            for le in self.log_entries.all()
        ]
        for log_entry in doc.log_entries.all():
            # check duplicate log entries, based on user id and time
            # (likely only applies to historic input & revision)
            if (
                "%s_%s" % (log_entry.user_id, log_entry.action_time.isoformat())
                in current_logs
            ):
                # skip if it's a duplicate
                continue

            # otherwise annotate and reassociate
            # - modify change message to document which object this event applied to
            log_entry.change_message = "%s [PGPID %d]" % (
                log_entry.change_message,
                doc.pk,
            )

            # - associate with the primary document
            log_entry.object_id = self.id
            log_entry.content_type_id = ContentType.objects.get_for_model(Document)
            log_entry.save()

    def _merge_entities(
        self, doc, related_model_name, related_manager_name, has_type=True
    ):
        # reassociate related people/places/events; reusable logic for merge_with.
        # (made reusable by factoring out related manager and entity model names)

        # iterate through the join table to preserve metadata on the joins (type, notes)
        primary_doc_relations = getattr(self, related_manager_name).all()
        merge_doc_relations = getattr(doc, related_manager_name).all()
        for relation in merge_doc_relations:
            # filter existing relationships to find a match
            filter_kwargs = {related_model_name: getattr(relation, related_model_name)}
            if has_type:
                # on person and place, match by relation type as well
                filter_kwargs.update({"type": relation.type})
            same_relation = primary_doc_relations.filter(**filter_kwargs)
            if same_relation.exists():
                # if a relationship already exists, combine the notes
                existing_rel = same_relation.first()
                if relation.notes and relation.notes not in existing_rel.notes:
                    existing_rel.notes = "\n".join(
                        note
                        for note in [
                            existing_rel.notes,
                            "Notes from PGPID %s: %s" % (doc.id, relation.notes),
                        ]
                        if note  # filter out empty strings
                    )
                    existing_rel.save()
            else:
                # otherwise simply reassign the relationship to the primary document
                relation.document = self
                relation.save()


# attach pre-delete for generic relation to log entries
pre_delete.connect(detach_logentries, sender=Document)


class DocumentNER(models.Model):
    """Named entity tags for a :class:`Document`'s English description,
    stored separately from the document; accessed as
    :attr:`Document.ner_tags`"""

    #: tagged document; also the primary key, in column ``pgpid``
    document = models.OneToOneField(
        Document,
        on_delete=models.CASCADE,
        primary_key=True,
        db_column="pgpid",
        related_name="ner",
    )
    #: named entity tags as a list of dictionaries with tag and start and
    #: end character offsets (end exclusive) in the document's
    #: :attr:`~Document.description_en`; an empty list means no entities
    ner_tags = models.JSONField(
        verbose_name="NER tags",
        help_text="Named entity tags with start and end character offsets",
    )

    class Meta:
        db_table = "documents_ner"
        verbose_name = "document NER tags"
        verbose_name_plural = "document NER tags"

    def __repr__(self):
        return f"<DocumentNER pgpid:{self.document_id}>"


class TextBlock(models.Model):
    """The portion of a document that appears on a particular fragment."""

    document = models.ForeignKey(Document, on_delete=models.CASCADE)
    fragment = models.ForeignKey(Fragment, on_delete=models.CASCADE)
    certain = models.BooleanField(
        default=True,
        help_text=(
            "Are you certain that this fragment belongs to this document? "
            + "Uncheck this box if you are uncertain of a potential join."
        ),
    )
    RECTO = "recto"
    VERSO = "verso"
    RECTO_VERSO = "recto and verso"
    selected_images = ArrayField(
        models.IntegerField(),
        default=list,
        blank=True,
        verbose_name="Selected image indices",
    )
    region = models.CharField(
        blank=True,
        max_length=255,
        help_text="Label for region of fragment that document text occupies",
    )
    multifragment = models.CharField(
        max_length=255,
        blank=True,
        help_text="Identifier for fragment part, if part of a multifragment",
    )
    order = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Order with respect to other text blocks in this document, "
        + "top to bottom or right to left",
    )

    class Meta:
        ordering = ["order"]
        verbose_name = "Related Fragment"  # for researcher legibility in admin

    def __str__(self):
        # combine shelfmark, multifragment, side, region, and certainty
        certainty_str = "(?)" if not self.certain else ""
        parts = [
            self.fragment.shelfmark,
            self.multifragment,
            self.side,
            self.region,
            certainty_str,
        ]
        return " ".join(p for p in parts if p)

    @property
    def side(self):
        """Recto/verso side information based on selected image indices"""
        if len(self.selected_images) == 1:
            if self.selected_images[0] == 0:
                return self.RECTO
            elif self.selected_images[0] == 1:
                return self.VERSO
        elif len(self.selected_images) == 2 and all(
            i in self.selected_images for i in [0, 1]
        ):
            return self.RECTO_VERSO
        return ""

    def thumbnail(self):
        """iiif thumbnails for this TextBlock, with selected images highlighted"""
        # get any placeholder canvas URIs that have been annotated
        annotated_canvases = (
            Annotation.objects.filter(
                footnote__content_type=ContentType.objects.get_for_model(Document),
                footnote__object_id=self.document.pk,
                content__target__source__id__isnull=False,
            )
            .order_by()
            .values_list("content__target__source__id", flat=True)
            .distinct()
        )
        # match placeholder on document and textblock PK; extract canvas number
        placeholder_re = re.compile(
            rf"{self.document.pk}/iiif/textblock/{self.pk}/canvas/(\d+)/"
        )
        placeholder_canvases = [
            canvas_uri
            for canvas_uri in annotated_canvases
            if placeholder_re.search(canvas_uri)
        ]
        # ensure order of placeholders is 1, 2 (recto, verso) by canvas number
        placeholder_canvases.sort(
            key=lambda uri: int(placeholder_re.search(uri).group(1))
        )

        # get any real iiif images
        iiif_images = self.fragment.iiif_images()
        if not iiif_images:
            # if none, return placeholders
            return self.fragment.iiif_thumbnails(
                selected=self.selected_images, canvases=placeholder_canvases
            )

        _, _, canvases = iiif_images
        thumbnails = self.fragment.iiif_thumbnails(
            selected=self.selected_images, canvases=canvases
        )

        # if we have both, combine their thumbnails
        if placeholder_canvases:
            # generate placeholder thumbnails and append
            recto_img = static("img/ui/all/all/recto-placeholder.svg")
            verso_img = static("img/ui/all/all/verso-placeholder.svg")
            placeholder_images = []
            placeholder_labels = []
            for uri in placeholder_canvases:
                canvas_num = int(placeholder_re.search(uri).group(1))
                if canvas_num == 1:
                    placeholder_images.append(recto_img)
                    placeholder_labels.append(f"{self.fragment.shelfmark} recto")
                else:
                    placeholder_images.append(verso_img)
                    placeholder_labels.append(f"{self.fragment.shelfmark} verso")
            placeholder_thumbs = Fragment.admin_thumbnails(
                images=placeholder_images,
                labels=placeholder_labels,
                canvases=placeholder_canvases,
                selected=self.selected_images,
            )
            thumbnails += placeholder_thumbs

        return thumbnails


class Dating(models.Model):
    """An inferred date for a document."""

    class Meta:
        verbose_name_plural = "Inferred datings (not written on the document)"

    document = models.ForeignKey(
        Document, on_delete=models.CASCADE, null=False, blank=False
    )
    display_date = models.CharField(
        "Display date",
        help_text='The dating as it should appear in the public site, such as "Late 12th century"',
        max_length=255,
        blank=True,  # use standard date for display if this is blank
    )
    standard_date = models.CharField(
        "CE date",
        help_text=DocumentDateMixin.standard_date_helptext,
        blank=False,
        null=False,
        max_length=255,
        validators=[RegexValidator(DocumentDateMixin.re_date_format)],
    )
    PALEOGRAPHY = "PA"
    PALEOGRAPHY_LABEL = "Paleography"
    PERSON = "PE"
    PERSON_LABEL = "Person mentioned"
    EVENT = "E"
    EVENT_LABEL = "Event mentioned"
    COINAGE = "C"
    COINAGE_LABEL = "Coinage"
    OTHER = "O"
    OTHER_LABEL = "Other (please specify)"
    RATIONALE_CHOICES = (
        (PALEOGRAPHY, PALEOGRAPHY_LABEL),
        (PERSON, PERSON_LABEL),
        (EVENT, EVENT_LABEL),
        (COINAGE, COINAGE_LABEL),
        (OTHER, OTHER_LABEL),
    )
    rationale = models.CharField(
        max_length=2,
        choices=RATIONALE_CHOICES,
        default=OTHER,
        help_text="An explanation for how this date was inferred",
        blank=False,
        null=False,
    )
    notes = models.TextField(
        help_text="Optional further details about the rationale",
    )

    @property
    def standard_date_display(self):
        """Standard date in human-readable format for document details pages"""
        return standard_date_display(self.standard_date)


class DocumentEventRelation(models.Model):
    """A relationship between a document and an event"""

    document = models.ForeignKey(Document, on_delete=models.CASCADE)
    event = models.ForeignKey("entities.Event", on_delete=models.CASCADE)
    notes = models.TextField(blank=True)

    def __str__(self):
        return f"Document-Event relation: {self.document} and {self.event}"
