from dal import autocomplete
from django.contrib.auth.decorators import permission_required
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.utils.http import url_has_allowed_host_and_scheme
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


@require_POST
@permission_required("corpus.change_document")
def toggle_entity_highlighting(request):
    """Turn named entity highlighting on or off for a single document
    (``document`` parameter, its id) in the current user's session
    (``highlight`` parameter, "on" or "off"), then redirect back to the
    ``next`` url if it is safe, or the home page otherwise."""
    value = request.POST.get("highlight")
    document_id = request.POST.get("document", "")
    if value in ("on", "off") and document_id.isdigit():
        set_document_highlight_entities(request, int(document_id), value == "on")
    next_url = request.POST.get("next")
    if not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = "/"
    # 303 so the browser (and Turbo) follows the redirect with a GET
    return HttpResponseRedirect(next_url, status=303)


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
