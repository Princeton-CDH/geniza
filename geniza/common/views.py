from dal import autocomplete
from django.contrib.auth.decorators import permission_required
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_POST
from taggit.models import Tag

from geniza.common.utils import set_document_highlight_entities


class TagAutocompleteView(autocomplete.Select2QuerySetView):
    """
    DAL autocomplete view to replace taggit-selectize for picking tags on
    taggable records. from
    https://django-autocomplete-light.readthedocs.io/en/master/taggit.html
    """

    def get_queryset(self):
        """Filter tags by name"""
        if not self.request.user.is_authenticated:
            return Tag.objects.none()

        qs = Tag.objects.all()

        if self.q:
            qs = qs.filter(name__istartswith=self.q)

        return qs

    def get_create_option(self, context, q):
        """Handle new tag creation"""
        return []


def language_switcher(request):
    """
    Re-render the language switcher with translingual URLs based on the current request path.
    Used when the current request path is updated inside of a separate Turbo frame, rather
    than a full page load.
    """
    current_path = request.GET.get("current_path")
    return render(
        request,
        "snippets/language_switcher.html",
        {
            "current_path": current_path,
        },
    )


#: document pages with the entity highlighting switch, which it can redirect
#: back to: url name in the corpus namespace, and whether it has a source id
HIGHLIGHT_TOGGLE_PAGES = {
    "document": False,
    "document-scholarship": False,
    "related-documents": False,
    "document-transcribe": True,
    "document-translate": True,
}


@require_POST
@permission_required("corpus.change_document")
def toggle_entity_highlighting(request):
    """Turn named entity highlighting on or off for a single document
    (``document`` parameter, its id) in the current user's session
    (``highlight`` parameter, "on" or "off"), then redirect back to the
    document page it was submitted from (``page``, a url name in
    :data:`HIGHLIGHT_TOGGLE_PAGES`, and ``source`` id when needed).

    The redirect url is always built here from those values, never taken
    from the request, so that it cannot point anywhere else (open redirect).
    """
    value = request.POST.get("highlight")
    document_id = request.POST.get("document", "")
    if not document_id.isdigit():
        return HttpResponseRedirect("/", status=303)
    document_id = int(document_id)
    if value in ("on", "off"):
        set_document_highlight_entities(request, document_id, value == "on")

    page = request.POST.get("page")
    source_id = request.POST.get("source", "")
    if page not in HIGHLIGHT_TOGGLE_PAGES or (
        HIGHLIGHT_TOGGLE_PAGES[page] and not source_id.isdigit()
    ):
        page = "document"
    kwargs = {"pk": document_id}
    if HIGHLIGHT_TOGGLE_PAGES[page]:
        kwargs["source_pk"] = int(source_id)
    # 303 so the browser (and Turbo) follows the redirect with a GET
    return HttpResponseRedirect(reverse(f"corpus:{page}", kwargs=kwargs), status=303)


class SolrDownError(Exception):
    """Custom exception to indicate Solr is unreachable"""

    pass


class SolrDownMixin:
    """Mixin to use the solr_error template with a 500 status code when a view
    encounters a solr error"""

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except SolrDownError:
            # NOTE: Should be switched to 503 if/when infra issue is resolved
            return render(request, "solr_error.html", {}, status=500)
