from .permissions import booking_role
from .services.ai_research import AI_SEARCH_JOBS


def booking_context(request):
    role = booking_role(request.user, getattr(request, 'active_group', None))
    match = getattr(request, 'resolver_match', None)
    name = match.url_name if match and match.namespace == 'booking' else ''
    kind = match.kwargs.get('kind') if match else None
    section = 'overview'
    if name == 'blacklist':
        section = 'blacklist'
    elif kind == 'locations' or name in ('locations', 'location_detail'):
        section = 'locations'
    elif kind == 'contacts' or name.startswith('contact'):
        section = 'contacts'
    elif name == 'leads':
        section = 'leads'
    elif kind in ('artists', 'artist_gigs'):
        section = 'comparisons'
    elif kind == 'opportunities' or name in ('gigs', 'gig', 'publication', 'rehearsal_new', 'rehearsal_edit'):
        section = 'opportunities'
    elif name.startswith('resource') or name == 'epk_edit':
        section = 'outreach'
    elif name in ('usage', 'usage_export'):
        section = 'usage'
    elif name in ('preferences', 'settings', 'roles', 'suppressions', 'email_retention'):
        section = 'preferences'
    elif name in ('drafts', 'draft', 'compose', 'send', 'message'):
        section = 'outreach'
    elif name.startswith(('template', 'campaign')):
        section = 'outreach'
    elif name in ('jobs', 'research_run') or (name == 'research_preview' and (kind in AI_SEARCH_JOBS or kind == 'web_discovery')):
        section = 'jobs'
    elif name in ('research', 'research_preview', 'candidate', 'draft_ai', 'extraction_preview'):
        section = 'review'
    return {'can_view_booking': bool(role), 'is_booking_manager': role == 'booking_manager',
        'booking_section': section, 'in_booking': bool(name) and name != 'connections'}
