import hashlib
import json
import logging
import re
import uuid
from collections import defaultdict
from functools import cached_property

import bleach
from bs4 import BeautifulSoup
from django.conf import settings
from django.contrib import admin
from django.db import models, transaction
from django.urls import reverse

from geniza.common.models import TrackChangesModel
from geniza.common.utils import absolutize_url
from geniza.corpus.annotation_utils import document_id_from_manifest_uri
from geniza.corpus.ner import realign_tags

logger = logging.getLogger(__name__)

#: named entity types highlighted in marked annotation content, mapped to
#: private-use sentinel characters used while converting to HTML
ENTITY_SENTINELS = {"PER": "", "LOC": ""}
#: sentinel marking the end of an entity
ENTITY_END = ""
SENTINEL_RE = re.compile("[-]")
#: entity tags added by the NER model to annotation body html
ENTITY_TAG_RE = re.compile(r"<(/?)(PER|LOC|ORG|MISC)>")


def _sentinels_to_html(html):
    """Replace entity sentinels in html with ``<mark class="entity-<type>">``
    elements. Sentinels within html tags are dropped; entities spanning html
    tags are closed before and reopened after the tag, so output stays
    well-formed."""
    classes = {s: f"entity-{t.lower()}" for t, s in ENTITY_SENTINELS.items()}
    output = []
    current = None  # entity class currently open (logically)
    mark_open = False  # whether a <mark> is currently emitted
    for segment in re.split(r"(<[^>]*>)", html):
        if segment.startswith("<"):
            if mark_open:
                output.append("</mark>")
                mark_open = False
            output.append(SENTINEL_RE.sub("", segment))
            continue
        for char in segment:
            if char in classes:
                if mark_open:
                    output.append("</mark>")
                    mark_open = False
                current = classes[char]
            elif char == ENTITY_END:
                if mark_open:
                    output.append("</mark>")
                    mark_open = False
                current = None
            elif SENTINEL_RE.match(char):
                continue
            else:
                # open mark lazily so empty marks are never emitted
                if current and not mark_open:
                    output.append(f'<mark class="{current}">')
                    mark_open = True
                output.append(char)
    if mark_open:
        output.append("</mark>")
    return "".join(output)


def marked_content_html(marked_content):
    """Convert NER output for an annotation (the annotation JSON, with entity
    tags such as ``<PER>`` and ``<LOC>`` in the body html) to the annotation
    body HTML, with PER and LOC entities wrapped in
    ``<mark class="entity-per">`` / ``<mark class="entity-loc">``; other
    entity tags are dropped, keeping their text. Returns None if content
    cannot be parsed."""
    try:
        html = json.loads(marked_content)["body"][0]["value"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None

    def entity_sentinel(match):
        if match.group(2) not in ENTITY_SENTINELS:
            return ""
        return ENTITY_END if match.group(1) else ENTITY_SENTINELS[match.group(2)]

    # replace entity tags with sentinels so they are not treated as html tags
    return _sentinels_to_html(ENTITY_TAG_RE.sub(entity_sentinel, html))


def overlay_ner_tags(text, ner_tags):
    """Insert named entity tags (e.g. ``<PER>...</PER>``) into text, from a
    list of dictionaries with tag and start and end character offsets (end
    exclusive). Tags with invalid or overlapping offsets are skipped."""
    parts = []
    position = 0

    def start(entity):
        value = entity.get("start") if isinstance(entity, dict) else None
        return value if type(value) is int else -1

    for entity in sorted(ner_tags, key=start):
        try:
            tag, start, end = entity["tag"], entity["start"], entity["end"]
        except (KeyError, TypeError):
            continue
        if (
            not isinstance(tag, str)
            or not re.fullmatch(r"[A-Z]+", tag)
            or type(start) is not int
            or type(end) is not int
            or not position <= start < end <= len(text)
        ):
            continue
        parts.extend([text[position:start], f"<{tag}>", text[start:end], f"</{tag}>"])
        position = end
    parts.append(text[position:])
    return "".join(parts)


def annotations_to_list(annotations, uri):
    """Generate an AnnotationList from a list of annotations.
    Must specify the uri for the annotation list id.
    Returns a dict that can be serialized as JSON."""
    return {
        "@context": "http://iiif.io/api/presentation/2/context.json",
        "@id": uri,  # @id and not id per iiif spec
        "@type": "sc:AnnotationList",
        # exclude context on individual annotations,
        # redundant within AnnotationList context
        "resources": [a.compile(include_context=False) for a in annotations],
    }


class AnnotationQuerySet(models.QuerySet):
    def by_target_context(self, uri):
        """filter queryset by the context of the target (i.e, the manifest
        the canvas belongs to)"""
        return self.filter(footnote__object_id=document_id_from_manifest_uri(uri))

    def group_by_canvas(self):
        """Aggregate annotations by canvas id; returns a dictionary of lists,
        keys are canvas ids, items are lists of annotations."""
        # aggregate annotations by canvas id
        annos_by_canvas = defaultdict(list)
        for anno in self.all():
            # ignore if target source is unset
            if anno.target_source_id:
                annos_by_canvas[anno.target_source_id].append(anno)
        return annos_by_canvas

    def group_by_manifest(self):
        """Aggregate annotations by manifest uri; returns a dictionary of lists,
        keys are manifest uri, items are lists of annotations."""
        # aggregate annotations by target manifest
        annos_by_manifest = defaultdict(list)
        for anno in self.all():
            # ignore if target source manifest is unset
            if anno.target_source_id:
                annos_by_manifest[anno.target_source_manifest_id].append(anno)
        return annos_by_manifest


class Annotation(TrackChangesModel):
    """Annotation model for storing annotations in the database.

    Annotations may be either block-level or line-level. Block-level annotation is the default;
    in most cases, a block-level annotation's content is stored as a TextualBody in its `content`
    JSON.

    However, block-level annotations may also be used to group line-level annotations, in which case
    they have no textual content themselves, except for an optional label. Instead, their content
    is serialized by joining TextualBody values from all associated line-level annotations.

    Line-level annotations are associated with blocks via the `block` property, and that relationship
    is serialized as `partOf` at the root of the line-level annotation."""

    #: annotation id (uuid, autogenerated when created)
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    #: date created
    created = models.DateTimeField(auto_now_add=True)
    #: date last modified
    modified = models.DateTimeField(auto_now=True)
    #: json content of the annotation. in addition to W3C Web Annotation Data Model properties,
    #: may also include: "schema:position", which tracks the order of the annotation with respect
    #: to others in the same block or canvas; and "textGranularity", which indicates whether this
    #: is a block- or line-level annotation
    content = models.JSONField()
    #: optional canonical identifier, for annotations imported from another source
    canonical = models.CharField(max_length=255, blank=True)
    #: uri of annotation when imported from another copy (optional)
    via = models.URLField(blank=True)
    #: related scholarship record; used for source and manifest uri in JSON serialization
    footnote = models.ForeignKey(
        "footnotes.Footnote",
        on_delete=models.CASCADE,
        null=False,
    )
    #: block-level annotation associated with this (line-level) annotation. if null, this is a
    #: block-level annotation. if a block is deleted, all associated lines will be deleted.
    block = models.ForeignKey(
        to="Annotation",
        on_delete=models.CASCADE,
        related_name="lines",
        null=True,
    )

    # use custom manager & queryset
    objects = AnnotationQuerySet.as_manager()

    # allowed tags and attributes for annotation body content HTML
    ALLOWED_TAGS = ["del", "li", "ol", "p", "span", "sup", "i"]
    ALLOWED_ATTRIBUTES = ["lang", "dir"]

    # error message for malformed annotations
    MALFORMED_ERROR = (
        "Malformed annotation. Annotation must include manifest and source URIs."
    )

    class Meta:
        # by default, order by creation time
        ordering = ["created"]

    def __repr__(self):
        return f"<Annotation id:{self.id}>"

    def get_absolute_url(self):
        """url for this annotation (relative to the current application)"""
        return reverse("annotations:annotation", kwargs={"pk": self.pk})

    #: cached properties that depend on :attr:`ner_tags`
    NER_CACHED_PROPERTIES = (
        "ner_marked_content",
        "marked_body_content",
        "marked_block_content_html",
    )

    @property
    def ner_tags(self):
        """named entity tags in the annotation content, stored in
        :class:`AnnotationNER`: a list of dictionaries with tag and start
        and end character offsets (end exclusive) in :attr:`content_json`,
        e.g. ``[{"tag": "PER", "start": 217, "end": 228}]``; None if the
        annotation has not been tagged. Tags that are set are saved
        with the annotation."""
        if "_ner_tags" in self.__dict__:
            # set but not yet saved
            return self._ner_tags
        if self._state.adding:
            return None
        try:
            return self.ner.ner_tags
        except AnnotationNER.DoesNotExist:
            return None

    @ner_tags.setter
    def ner_tags(self, value):
        self._ner_tags = value
        for name in self.NER_CACHED_PROPERTIES:
            self.__dict__.pop(name, None)

    def save_ner_tags(self):
        """Save tags set on :attr:`ner_tags`, if any: creates, updates, or
        (for None) deletes the annotation's :class:`AnnotationNER`"""
        if "_ner_tags" not in self.__dict__:
            return
        tags = self.__dict__.pop("_ner_tags")
        if tags is None:
            AnnotationNER.objects.filter(annotation=self).delete()
            self._state.fields_cache.pop("ner", None)
        else:
            self.ner, _ = AnnotationNER.objects.update_or_create(
                annotation=self, defaults={"ner_tags": tags}
            )

    def refresh_from_db(self, *args, **kwargs):
        """Reload from the database, discarding unsaved :attr:`ner_tags`"""
        self.__dict__.pop("_ner_tags", None)
        super().refresh_from_db(*args, **kwargs)

    @admin.display(
        ordering="id",
        description="URI",
    )
    def uri(self):
        """URI for this annotation (absolute url)"""
        return absolutize_url(self.get_absolute_url())

    @cached_property
    def target_source_id(self):
        """convenience method to access target source id"""
        return self.content.get("target", {}).get("source", {}).get("id")

    @cached_property
    def target_source_manifest_id(self):
        """convenience method to access manifest id for target source"""
        return "%s%s" % (
            settings.ANNOTATION_MANIFEST_BASE_URL,
            reverse("corpus-uris:document-manifest", args=[self.footnote.object_id]),
        )

    @cached_property
    def label(self):
        """convenience method to get annotation label"""
        try:
            return self.content.get("body", [])[0].get("label", "")
        except IndexError:
            pass

    @cached_property
    def body_content(self):
        """convenience method to get annotation body content"""
        try:
            return self.content.get("body", [])[0].get("value", "")
        except IndexError:
            pass

    @staticmethod
    def to_json(content):
        """serialize annotation content as JSON text, as for :attr:`content_json`"""
        # sort keys so that text does not depend on the order of keys, which
        # differs between edited content and content loaded from the database
        return json.dumps(content, ensure_ascii=False, sort_keys=True)

    @property
    def content_json(self):
        """annotation :attr:`content` as JSON text; offsets in
        :attr:`ner_tags` refer to this text"""
        return self.to_json(self.content)

    @cached_property
    def ner_marked_content(self):
        """annotation content as JSON text, with named entities from
        :attr:`ner_tags` marked up as XML tags (e.g. ``<PER>...</PER>``);
        None if there are no NER tags"""
        if self.ner_tags is None:
            return None
        return overlay_ner_tags(self.content_json, self.ner_tags)

    @cached_property
    def marked_body_content(self):
        """annotation body content with named entities from :attr:`ner_tags`
        highlighted; falls back to :attr:`body_content` when there are no
        tags or the marked content cannot be parsed"""
        marked = self.ner_marked_content
        if marked:
            html = marked_content_html(marked)
            if html is None:
                logger.warning(
                    "Could not parse marked content for annotation %s", self.pk
                )
            # NER output may normalize whitespace; only use it if the text
            # otherwise matches the current transcription
            elif self._strip_ws(re.sub(r"</?mark[^>]*>", "", html)) == self._strip_ws(
                self.body_content or ""
            ):
                return html
        return self.body_content

    @staticmethod
    def _strip_ws(html):
        """remove whitespace (including non-breaking spaces) for comparison"""
        return re.sub(r"\s|\xa0|&nbsp;", "", html)

    @cached_property
    def block_content_html(self):
        """convenience method to get HTML content, including label and any associated lines,
        of a block-level annotation, as a list of HTML strings"""
        return self.get_block_content_html()

    @cached_property
    def marked_block_content_html(self):
        """:attr:`block_content_html` with named entities highlighted"""
        return self.get_block_content_html(marked=True)

    def get_block_content_html(self, marked=False):
        """HTML content of a block-level annotation as in
        :attr:`block_content_html`; when ``marked`` is True, uses
        :attr:`marked_body_content` to highlight named entities"""
        body_attr = "marked_body_content" if marked else "body_content"
        content = []
        if self.label:
            content.append(f"<h3>{self.label}</h3>")
        if self.has_lines:
            # if this block annotation has separate line annotations, serialize as ordered list
            content.append("<ol>")
            lines = self.lines.all().order_by("content__schema:position")
            if marked:
                # load NER tags in the same query
                lines = lines.select_related("ner")
            for l in lines:
                content.append(f"<li>{getattr(l, body_attr)}</li>")
            content.append("</ol>")
        elif getattr(self, body_attr):
            content.append(getattr(self, body_attr))
        return content

    @cached_property
    def has_lines(self):
        """cached property to indicate whether or not this is a block-level
        annotation with line-level children"""
        return self.lines.exists()

    def save(self, *args, **kwargs):
        """Save annotation; if content has changed, updates offsets in
        :attr:`ner_tags` to match. Tags that have been set are saved too,
        unless ``update_fields`` is given without ``ner_tags``."""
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

    def update_ner_tags(self, update_fields=None):
        """If annotation content differs from the saved version, update
        offsets in :attr:`ner_tags` to match. Does not save; returns True if
        tags were changed. Tags that have also been changed are left as is."""
        if not self.ner_tags or self._state.adding:
            return False
        # content is not being saved
        if update_fields is not None and "content" not in update_fields:
            return False
        # compare with the database, since the saved tags refer to that content
        # (content may be changed in place, so changes can't be tracked)
        saved = (
            Annotation.objects.filter(pk=self.pk)
            .values_list("content", "ner__ner_tags")
            .first()
        )
        if not saved:
            return False
        old_content, old_tags = saved
        old_text, new_text = self.to_json(old_content), self.content_json
        if old_text == new_text or old_tags != self.ner_tags:
            return False
        tags = realign_tags(old_text, new_text, old_tags)
        # clear cached properties based on the previous content
        self.__dict__.pop("body_content", None)
        if tags == old_tags:
            return False
        # setting tags also clears cached properties based on them
        self.ner_tags = tags
        return True

    def set_content(self, data):
        """Set or update annotation content and model fields.

        If :attr:`via` or :attr:`canonical` are set and the values
        differ in the new data, a :class:`ValueError` exception will be raised
        and the data will not be saved.
        """
        # remove any values tracked on the model; redundant in json field
        for val in ["id", "created", "modified", "@context", "type", "etag"]:
            if val in data:
                del data[val]

        # store via and canonical if set; error if set and different
        if "canonical" in data:
            if self.canonical and self.canonical != data["canonical"]:
                # TODO: custom exception?
                raise ValueError("canonical id differs")
            self.canonical = data["canonical"]
            del data["canonical"]
        if "via" in data:
            if self.via and self.via != data["via"]:
                raise ValueError("canonical id differs")
            self.via = data["via"]
            del data["via"]

        # sanitize any html in body value
        if len(data.get("body", [])) and "value" in data["body"][0]:
            data["body"][0]["value"] = self.sanitize_html(
                data.get("body", [])[0].get("value", "")
            )

        self.content = data

    @classmethod
    def flatten_html_list(cls, html_string):
        """If the passed-in html string has nested lists, this method flattens it to a single list of one level of items.
        The method doesn't drop any item nor sub-item, instead it promotes the sub-items up as many levels as necessary to
        bring them all as the items of the single list"""
        soup = BeautifulSoup(html_string, "html.parser")
        li_elem = soup.find(["li"])
        if not li_elem:
            return html_string
        top_list = soup.find(["ul", "ol"])
        if not top_list:
            return html_string
        # allow attrs in top-level list
        top_list_with_attrs, _ = str(top_list).split(">", 1)
        start = f"{top_list_with_attrs}>"
        end = f"</{top_list.name}>"
        needs_closing = re.sub(r"</?(ol|ul)[^>]*>", "", html_string)
        # prepend start tag before first li, while allowing li attrs to remain
        needs_closing = re.sub(
            r"(<li[^>]*>)", lambda m: f"{start}{m.group(1)}", needs_closing, count=1
        )
        splitted = needs_closing.rsplit("</li>", 1)
        if len(splitted) >= 2:
            return f"{splitted[0]}</li>{end}{splitted[1]}"

        # fallback
        return html_string

    @classmethod
    def sanitize_html(cls, html):
        """Sanitizes passed HTML according to allowed tags and attributes, stripping out any
        that are not allowed, and spans with no attributes."""
        # strip down to allowed tags and attributes
        cleaned_html = bleach.clean(
            html,
            tags=cls.ALLOWED_TAGS,
            attributes=cls.ALLOWED_ATTRIBUTES,
            strip=True,
        )

        # replace Unicode non-breaking space \xa0
        cleaned_html = re.sub(r"[\xa0 ]+", " ", cleaned_html)

        # if resulting text has any span elements with no attributes, remove them;
        # if resulting text has any p elements inside li, unwrap them
        # (leave out ">" from opening tag in case of attributes)
        if "<span" in cleaned_html or "<p" in cleaned_html:
            # parse as html to identify spans with no attributes
            soup = BeautifulSoup(cleaned_html)
            for span in soup.find_all("span"):
                # if span has no attributes, unwrap the text and remove the span tag
                if not span.attrs:
                    span.unwrap()
            # unwrap nested <p> inside <li>
            for li in soup.find_all("li"):
                for p in li.find_all("p"):
                    # ensure dir attr (ltr or rtl) is propagated back up to the parent li
                    if p.has_attr("dir"):
                        li["dir"] = p["dir"]
                    p.unwrap()
            # serialize back out as html without wrapping html/body tags
            cleaned_html = "".join(str(el) for el in soup.html.body.children)
        return cls.flatten_html_list(cleaned_html)

    @property
    def etag(self):
        """Compute and return an md5 hash of content to use as an ETag.

        NOTE: Only :attr:`content` can be modified in the editor, so it is the only hashed
        attribute. If other attributes become mutable, modify this function to include them in
        the ETag computation."""
        # must be a string encoded as utf-8 to compute md5 hash
        content_str = json.dumps(self.content, sort_keys=True).encode("utf-8")
        # ETag should be wrapped in double quotes, per Django @condition docs
        return f'"{hashlib.md5(content_str).hexdigest()}"'

    def compile(self, include_context=True):
        """Combine annotation data and return as a dictionary that
        can be serialized as JSON.  Includes context by default,
        but may be omitted when annotation will be included in context
        that already has it defined."""

        # by default, include annotation context;
        # redundant when included in annotation list or container
        anno = {}
        if include_context:
            anno = {"@context": "http://www.w3.org/ns/anno.jsonld"}
        else:
            # NOTE: ETag required here for inclusion in annotation list, which is how
            # annotations are fetched during editing; need to associate each ETag with
            # an individual annotation, for comparison with response ETag on POST/DELETE
            anno = {"etag": self.etag}

        # define fields in desired order
        anno.update(
            {
                "id": self.uri(),
                "type": "Annotation",
                "created": self.created.isoformat(),
                "modified": self.modified.isoformat(),
            }
        )
        if self.canonical:
            anno["canonical"] = self.canonical
        if self.via:
            anno["via"] = self.via

        # populate source and manifest uri based on footnote and
        # related source/document objects
        if self.footnote:
            anno["dc:source"] = self.footnote.source.uri
            anno["target"] = self.content["target"] if "target" in self.content else {}
            if "source" not in anno["target"]:
                anno["target"]["source"] = {}
            anno["target"]["source"]["partOf"] = {
                "id": self.footnote.content_object.manifest_uri
            }

        # make a copy of the base annotation data
        base_anno = anno.copy()
        # update with the rest of the annotation content
        anno.update(self.content)
        # overwrite with the base annotation data in case of any collisions
        # between content and model fields
        anno.update(base_anno)

        # if this is a line-level annotation with block, include in content
        if self.block:
            anno.update({"partOf": self.block.uri()})

        return anno


class AnnotationNER(models.Model):
    """Named entity tags for an :class:`Annotation`, stored separately from
    the annotation; accessed as :attr:`Annotation.ner_tags`"""

    #: tagged annotation; also the primary key
    annotation = models.OneToOneField(
        Annotation,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="ner",
    )
    #: named entity tags as a list of dictionaries with tag and start and
    #: end character offsets (end exclusive) in the annotation's
    #: :attr:`~Annotation.content_json`; an empty list means no entities
    ner_tags = models.JSONField(
        verbose_name="NER tags",
        help_text="Named entity tags with start and end character offsets",
    )

    class Meta:
        db_table = "annotations_ner"
        verbose_name = "annotation NER tags"
        verbose_name_plural = "annotation NER tags"

    def __repr__(self):
        return f"<AnnotationNER annotation:{self.annotation_id}>"
