import base64
import csv
import itertools
import logging
import uuid
from json import dumps
from types import SimpleNamespace
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import NON_FIELD_ERRORS, ImproperlyConfigured, ValidationError
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db.models import Count, ProtectedError, Q
from django.http import HttpResponse, HttpResponsePermanentRedirect, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import smart_str
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.html import format_html, format_html_join
from django.views.decorators.http import require_POST
from django.views.generic.base import TemplateView
from social_django.models import UserSocialAuth

import bom.constants as constants
from bom.csv_headers import (
    PartClassesCSVHeaders,
    SellerPartCSVHeaders,
    VendorPricesCSVHeaders,
)
from bom.decorators import bom_permission_required
from bom.forms import (
    AddSubpartForm,
    APITokenCreateForm,
    ChangeSettingsForm,
    FileForm,
    ManufacturerForm,
    ManufacturerPartForm,
    MemberRoleForm,
    OrganizationCreateForm,
    OrganizationFormEditSettings,
    OrganizationInviteForm,
    OrganizationNumberLenForm,
    PartClassCSVForm,
    PartClassForm,
    PartClassSelectionForm,
    PartImageForm,
    PartInfoForm,
    PartRevisionForm,
    PartRevisionNewForm,
    PartRevisionPropertyDefinitionForm,
    PartRevisionPropertyDefinitionFormSet,
    QuantityOfMeasureForm,
    Seller,
    SellerForm,
    SellerPartForm,
    SourcingSettingsForm,
    SubpartForm,
    UnitDefinitionFormSet,
    UploadBOMForm,
    UserCreateForm,
    UserForm,
    UserMetaForm,
    part_form_from_organization,
)
from bom.mcp.consent import grantable_levels
from bom.models import (
    MANUFACTURER_PARTS_LOCKED_MESSAGE,
    APIToken,
    Assembly,
    AssemblySubparts,
    Change,
    ChangeItem,
    ChangeSettings,
    Manufacturer,
    ManufacturerPart,
    Part,
    PartClass,
    PartRevision,
    PartRevisionPropertyDefinition,
    QuantityOfMeasure,
    SellerPart,
    Subpart,
    UnitDefinition,
    User,
    get_user_meta_model
)
from bom.permissions import BomPerms
from bom.services import change_orders, edits
from bom.services.boms import bom_csv
from bom.services.changes import (log_event, newer_draft_revision, part_history, record_csv_import,
                                  record_direct_edit, release_approval_required, release_preview, release_revision,
                                  revise_revision)
from bom.services.diffs import revision_diff
from bom.services.email_confirmation import InvalidEmailConfirmation, confirm_email, send_email_confirmation
from bom.services.email_limits import EmailLimitReached
from bom.services.errors import ServiceError
from bom.services.flags import change_orders_enabled
from bom.services.imports import IMPORT_FORMS, IMPORT_LABELS, IMPORT_TYPE_NAMES, detect_import_kind, read_csv_header_names, run_import
from bom.services.membership import (InvalidInvite, invite_acceptance_error, load_organization_invite,
                                     member_seat_error, send_organization_invite)
from bom.services.parts import revision_values
from bom.services.search import latest_part_revisions, search_parts
from bom.third_party_apis.base_api import BaseApiError
from bom.third_party_apis.google_drive import has_drive_scope
from bom.third_party_apis.sourcing import PROBE_CANDIDATE_LIMIT, build_provider, provider_credential_schema, provider_is_configured
from bom.utils import check_references_for_duplicates, prep_for_sorting_nicely

logger = logging.getLogger(__name__)
UserMeta = get_user_meta_model()
BOM_LOGIN_URL = getattr(settings, "BOM_LOGIN_URL", None) or settings.LOGIN_URL

def add_form_error_messages(request, form):
    """Add each validation error from a form or formset as a separate plain-text error toast.

    Passing a raw ErrorDict to messages.error() renders nested <ul class="errorlist"> HTML
    inside the toast, so flatten the errors into "Field: message" strings instead. Non-field
    (and non-form) errors are shown as-is, without a field prefix.
    """
    subforms = form.forms if hasattr(form, "forms") else [form]
    error_dicts = [subform.errors for subform in subforms]
    if hasattr(form, "non_form_errors"):
        error_dicts.append({NON_FIELD_ERRORS: form.non_form_errors()})
    for errors in error_dicts:
        for field, field_errors in errors.items():
            for error in field_errors:
                if field == NON_FIELD_ERRORS:
                    messages.error(request, error)
                else:
                    messages.error(request, f"{field.capitalize()}: {error}")


def _is_fetch(request):
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


def _form_error_response(form):
    return JsonResponse({'error': ' '.join(error for errors in form.errors.values() for error in errors)}, status=400)


CSV_UPLOAD_MESSAGE_LIMIT = 10


def add_csv_upload_messages(request, csv_form, singular_noun, plural_noun):
    """Summarize a CSV upload in at most three messages: imported, errors and warnings.

    One message per row buried large uploads under thousands of alerts. Rows are imported while the
    form cleans, so successes are reported even when other rows failed and the form is invalid.
    """
    # Reading errors runs the import, which is also what fills in successes and warnings.
    errors = [str(error) for field_errors in csv_form.errors.values() for error in field_errors]
    successes = getattr(csv_form, 'successes', [])
    summary = csv_form.summary()
    if summary:
        messages.info(request, f"Imported {summary}")
    elif successes:
        noun = singular_noun if len(successes) == 1 else plural_noun
        messages.info(request, f"Imported {len(successes):,} {noun}.")
    _add_capped_message(request, messages.ERROR, errors, 'error')
    _add_capped_message(request, messages.WARNING, getattr(csv_form, 'warnings', []), 'warning')


def _add_capped_message(request, level, texts, noun):
    if not texts:
        return
    # Messages render with |safe, so CSV-derived text is escaped here.
    if len(texts) == 1:
        messages.add_message(request, level, format_html('{}', texts[0]))
        return
    shown = texts[:CSV_UPLOAD_MESSAGE_LIMIT]
    summary = f"{len(texts):,} {noun}s"
    if len(shown) < len(texts):
        summary += f", showing the first {len(shown)}"
    items = format_html_join('', '<li>{}</li>', ((text,) for text in shown))
    messages.add_message(request, level, format_html('{}:<ul class="browser-default">{}</ul>', summary, items))


@login_required(login_url=BOM_LOGIN_URL)
def home(request):
    profile = request.user.bom_profile()
    organization = profile.organization
    if not organization:
        return HttpResponseRedirect(reverse('bom:organization-create'))

    query = request.GET.get('q', '')
    head_title = f'{organization.name}\'s'

    # Note that posting a PartClass selection does not include a named parameter in
    # the POST, so this case is the de facto "else" clause.
    part_class_selection_form = PartClassSelectionForm(organization=organization)

    if request.method == 'GET':
        part_class_selection_form = PartClassSelectionForm(request.GET, organization=organization)
    elif request.method == 'POST':
        if 'actions' in request.POST and 'part-action' in request.POST:
            action = request.POST.get('part-action')
            if action == 'Delete' and not request.user.has_perm(BomPerms.DELETE_PART, organization):
                messages.error(request, "You are not allowed to delete parts, contact your organization admin.")
            elif action == 'Delete':
                part_ids = [part_id for part_id in request.POST.getlist('actions') if part_id.isdigit()]
                for part_id in part_ids:
                    try:
                        part = Part.objects.get(id=part_id, organization=organization)
                        part_number = part.full_part_number()
                        part.delete()
                        messages.success(request, f"Deleted part {part_number}")
                    except Part.DoesNotExist:
                        messages.error(request, "Can't delete part. No part found with given id {}.".format(part_id))

    if part_class_selection_form.is_valid():
        part_class = part_class_selection_form.cleaned_data['part_class']
    else:
        part_class = None

    if part_class or query:
        head_title += ' - Search Results'
    else:
        head_title += ' Part List'

    if part_class:
        parts = Part.objects.filter(Q(organization=organization) & Q(number_class__code=part_class.code))
    else:
        parts = Part.objects.filter(organization=organization)

    part_ids = list(parts.values_list('id', flat=True))

    part_revs = latest_part_revisions(part_ids)

    autocomplete_dict = {}
    enable_autocomplete = settings.BOM_CONFIG.get('admin_dashboard', {}).get('enable_autocomplete', False)
    if enable_autocomplete:
        manufacturer_parts = ManufacturerPart.objects.filter(part__in=parts).select_related('manufacturer')

        for pr in part_revs:
            autocomplete_dict.update({pr.searchable_synopsis.replace('"', ''): None})
            autocomplete_dict.update({pr.part.full_part_number(): None})

        for mpn in manufacturer_parts:
            if mpn.manufacturer_part_number:
                autocomplete_dict.update({mpn.manufacturer_part_number.replace('"', ''): None})
            if mpn.manufacturer is not None and mpn.manufacturer.name:
                autocomplete_dict.update({mpn.manufacturer.name.replace('"', ''): None})

    autocomplete = dumps(autocomplete_dict)

    if query:
        parts = search_parts(organization, query, part_class.code if part_class else None)
        part_ids = list(parts.values_list('id', flat=True))
        part_revs = latest_part_revisions(part_ids)

    if 'download' in request.GET:
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="indabom_parts_search.csv"'
        write_parts_csv(response, organization, part_revs)
        return response

    page_size = settings.BOM_CONFIG.get('admin_dashboard', {}).get('page_size', 25)
    paginator = Paginator(part_revs, page_size)

    page = request.GET.get('page')
    try:
        part_revs = paginator.page(page)
    except PageNotAnInteger:
        part_revs = paginator.page(1)
    except EmptyPage:
        part_revs = paginator.page(paginator.num_pages)

    return TemplateResponse(request, 'bom/dashboard.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
def organization_create(request):
    user = request.user
    profile = user.bom_profile()
    title = 'Welcome to IndaBOM!'

    if user.first_name == '' and user.last_name == '':
        org_name = user.username
    else:
        org_name = user.first_name + ' ' + user.last_name

    # Intelligent keeps the part numbers people already have, so an existing parts list imports as-is.
    form = OrganizationCreateForm(initial={
        'name': org_name,
        'number_item_len': 4,
        'number_scheme': constants.NUMBER_SCHEME_INTELLIGENT,
    })
    if request.method == 'POST':
        form = OrganizationCreateForm(request.POST)
        if form.is_valid():
            organization = form.save(commit=False)
            organization.owner = user
            organization.subscription = constants.SUBSCRIPTION_TYPE_FREE
            organization.save()
            organization.create_starter_part_classes()
            profile.organization = organization
            profile.role = constants.ROLE_TYPE_ADMIN
            profile.save()
            return HttpResponseRedirect(reverse('bom:home'))
    return TemplateResponse(request, 'bom/organization-create.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
def search_help(request):
    title = 'Help with searching for parts'
    return TemplateResponse(request, 'bom/search-help.html', locals())


def signup(request):
    name = 'signup'

    if request.method == 'POST':
        form = UserCreateForm(request.POST)
        if form.is_valid():
            new_user = form.save()
            login(request, new_user, backend='django.contrib.auth.backends.ModelBackend')
            return HttpResponseRedirect(reverse('bom:home'))
    else:
        form = UserCreateForm()

    return TemplateResponse(request, 'bom/signup.html', locals())


@login_required
def bom_signup(request):
    user = request.user
    organization = user.bom_profile().organization
    title = 'Set Up Your BOM Organization'

    if organization is not None:
        return HttpResponseRedirect(reverse('bom:home'))

    return TemplateResponse(request, 'bom/bom-signup.html', locals())


@login_required
def bom_settings(request, tab_anchor=None):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization
    if organization is None:
        return HttpResponseRedirect(reverse('bom:home'))

    title = 'Settings'
    owner = organization.owner
    name = 'settings'

    part_classes = PartClass.objects.all().filter(organization=organization)
    property_definitions = PartRevisionPropertyDefinition.objects.available_to(organization=organization).order_by(
        'name').select_related('quantity_of_measure')
    quantities_of_measure = QuantityOfMeasure.objects.available_to(organization=organization).order_by('name')\
        .select_related('organization').prefetch_related('units')

    organization_user_metas = UserMeta.objects.filter(organization=organization).select_related('user').order_by(
        'user__first_name', 'user__last_name', 'user__email')
    users_in_organization = User.objects.filter(
        id__in=UserMeta.objects.filter(organization=organization).values_list('user', flat=True)).order_by(
        'first_name', 'last_name', 'email')
    users_in_organization_count = users_in_organization.count()
    free_viewer_seats = getattr(organization, 'free_viewer_seats', 0)
    if free_viewer_seats > 0:
        viewer_count = UserMeta.objects.filter(organization=organization, role=constants.ROLE_TYPE_VIEWER).count()
        non_viewer_count = users_in_organization_count - viewer_count
        paid_user_count = non_viewer_count + max(viewer_count - free_viewer_seats, 0)
    else:
        viewer_count = 0
        paid_user_count = users_in_organization_count
    has_paid_capacity = paid_user_count < organization.subscription_quantity
    has_free_viewer_capacity = viewer_count < free_viewer_seats
    has_member_capacity = has_paid_capacity or has_free_viewer_capacity
    # Seats available for adding new members (never negative)
    seats_available = max(organization.subscription_quantity - paid_user_count, 0)
    is_pro = organization.subscription == constants.SUBSCRIPTION_TYPE_PRO
    user_can_manage_members = request.user.has_perm('bom.manage_members', organization)
    user_can_manage_schema = request.user.has_perm(BomPerms.MANAGE_SCHEMA, organization)
    schema_actions = {'submit-number-item-len', 'submit-part-class-create', 'submit-part-class-upload',
                      'change-number-scheme'}
    google_authentication = UserSocialAuth.objects.filter(user=user).first()

    organization_parts_count = Part.objects.filter(organization=organization).count()

    USER_TAB = 'user'
    ORGANIZATION_TAB = 'organization'
    INDABOM_TAB = 'indabom'
    API_TAB = 'api'
    new_api_token_plaintext = None

    if request.method == 'POST':
        part_class_action_ids = request.POST.getlist('actions')
        part_class_action = request.POST.get('part-class-action')
        if 'submit-edit-user' in request.POST:
            tab_anchor = USER_TAB
            user_form = UserForm(request.POST, instance=user)
            if user_form.is_valid():
                user = user_form.save()
                if user_form.pending_email:
                    try:
                        send_email_confirmation(request, user, user_form.pending_email)
                        messages.info(request, f"We sent a confirmation link to {user_form.pending_email}. "
                                               f"Your email changes to it when you open the link.")
                    except EmailLimitReached as e:
                        messages.error(request, str(e))
            else:
                add_form_error_messages(request, user_form)

        elif 'submit-resend-confirmation' in request.POST:
            tab_anchor = USER_TAB
            if user.email:
                try:
                    send_email_confirmation(request, user, user.email)
                    messages.info(request, f"We sent a confirmation link to {user.email}.")
                except EmailLimitReached as e:
                    messages.error(request, str(e))

        elif 'refresh-edit-user' in request.POST:
            tab_anchor = USER_TAB
            user_form = UserForm(instance=user)

        elif 'submit-invite-member' in request.POST:
            tab_anchor = ORGANIZATION_TAB
            invite_form = OrganizationInviteForm(request.POST, organization=organization)
            if not user_can_manage_members:
                messages.error(request, "You are not allowed to manage users, contact your organization admin.")
            elif invite_form.is_valid():
                email = invite_form.cleaned_data['email']
                role = invite_form.cleaned_data['role']
                seat_error = member_seat_error(organization, role)
                if seat_error:
                    messages.error(request, seat_error)
                else:
                    try:
                        send_organization_invite(request, organization, email, role)
                        messages.info(request, f"Invitation sent to {email}.")
                    except EmailLimitReached as e:
                        messages.error(request, str(e))
            else:
                add_form_error_messages(request, invite_form)

        elif 'submit-remove-user' in request.POST and not user_can_manage_members:
            tab_anchor = ORGANIZATION_TAB
            messages.error(request, "You are not allowed to manage users, contact your organization admin.")

        elif 'submit-remove-user' in request.POST:
            tab_anchor = ORGANIZATION_TAB
            for item in request.POST:
                if 'remove_user_meta_id_' in item:
                    user_meta_id = item.partition('remove_user_meta_id_')[2]
                    try:
                        user_meta = UserMeta.objects.get(id=user_meta_id, organization=organization)
                        if user_meta.user == organization.owner:
                            messages.error(request, "Can't remove organization owner.")
                        else:
                            user_meta.organization = None
                            user_meta.role = ''
                            user_meta.save()
                    except UserMeta.DoesNotExist:
                        messages.error(request, "No user found with given id {}.".format(user_meta_id))
            users_in_organization.all()
            users_in_organization_count = users_in_organization.count()
            viewer_count = UserMeta.objects.filter(organization=organization, role=constants.ROLE_TYPE_VIEWER).count() if free_viewer_seats > 0 else 0
            paid_user_count = (users_in_organization_count - viewer_count + max(viewer_count - free_viewer_seats, 0)) if free_viewer_seats > 0 else users_in_organization_count
            has_paid_capacity = paid_user_count < organization.subscription_quantity
            has_free_viewer_capacity = viewer_count < free_viewer_seats
            has_member_capacity = has_paid_capacity or has_free_viewer_capacity
            seats_available = max(organization.subscription_quantity - paid_user_count, 0)

        elif 'submit-edit-organization' in request.POST and not user_can_manage_members:
            tab_anchor = ORGANIZATION_TAB
            messages.error(request, "You are not allowed to edit the organization, contact your organization admin.")

        elif 'submit-edit-organization' in request.POST:
            tab_anchor = ORGANIZATION_TAB
            organization_form = OrganizationFormEditSettings(request.POST, instance=organization, user=user)
            if organization_form.is_valid():
                organization_form.save()
            else:
                add_form_error_messages(request, organization_form)

        elif 'refresh-edit-organization' in request.POST:
            tab_anchor = ORGANIZATION_TAB
            organization_form = OrganizationFormEditSettings(instance=organization, user=user)

        elif 'submit-edit-sourcing' in request.POST:
            tab_anchor = ORGANIZATION_TAB
            # BYOK credentials carry direct API billing, so restrict to org admins.
            if not request.user.has_perm('bom.manage_members', organization):
                messages.error(request, "You are not allowed to manage sourcing credentials, contact your organization admin.")
            else:
                sourcing_settings_form = SourcingSettingsForm(request.POST, instance=organization)
                if sourcing_settings_form.is_valid():
                    try:
                        sourcing_settings_form.save()
                        messages.info(request, "Sourcing settings saved.")
                    except ImproperlyConfigured:
                        messages.error(request, "Sourcing credentials can't be stored: encryption key (BOM_SOURCING_ENCRYPTION_KEYS) is not configured.")
                else:
                    add_form_error_messages(request, sourcing_settings_form)

        elif 'submit-clear-sourcing' in request.POST:
            tab_anchor = ORGANIZATION_TAB
            if not request.user.has_perm('bom.manage_members', organization):
                messages.error(request, "You are not allowed to manage sourcing credentials, contact your organization admin.")
            else:
                organization.sourcing_api_key = ''
                organization.sourcing_api_secret = ''
                organization.save()
                messages.info(request, "Sourcing credentials cleared.")

        elif 'submit-test-sourcing' in request.POST:
            tab_anchor = ORGANIZATION_TAB
            if not request.user.has_perm('bom.manage_members', organization):
                messages.error(request, "You are not allowed to manage sourcing credentials, contact your organization admin.")
            else:
                provider_name = organization.sourcing_provider or constants.SOURCING_PROVIDER_NEXAR
                provider_label = dict(constants.SOURCING_PROVIDERS).get(provider_name, provider_name)
                # A common jellybean MPN guaranteed to match, so the provider resolves seller/offer
                # data -- this is what surfaces role/authorization problems (not just bad credentials).
                probe = SimpleNamespace(id=0, manufacturer_part_number='RC0805FR-0710KL', manufacturer=None)
                try:
                    provider = build_provider(provider_name, organization)
                    provider.match([probe], currency=organization.currency, candidate_limit=PROBE_CANDIDATE_LIMIT)
                    messages.success(request, f"{provider_label} connection OK — credentials are valid and authorized.")
                except BaseApiError as err:
                    messages.error(request, f"{provider_label} connection failed: {err}")

        elif 'submit-create-token' in request.POST:
            tab_anchor = API_TAB
            api_token_form = APITokenCreateForm(request.POST)
            if api_token_form.is_valid():
                _, new_api_token_plaintext = APIToken.issue(
                    user, organization, api_token_form.cleaned_data['name'], api_token_form.scopes(),
                    api_token_form.expiry())
            else:
                add_form_error_messages(request, api_token_form)

        elif 'submit-revoke-token' in request.POST:
            tab_anchor = API_TAB
            revocable_tokens = APIToken.objects.filter(organization=organization, revoked_at__isnull=True)
            if not user_can_manage_members:
                revocable_tokens = revocable_tokens.filter(user=user)
            token_to_revoke = revocable_tokens.filter(id=request.POST.get('token_id') or 0).first()
            if token_to_revoke is None:
                messages.error(request, "No active token found to revoke.")
            else:
                token_to_revoke.revoke()
                messages.info(request, f"Revoked token {token_to_revoke.name}.")

        elif 'submit-connection-level' in request.POST:
            tab_anchor = API_TAB
            connection = APIToken.objects.filter(
                organization=organization, user=user, revoked_at__isnull=True,
                id=request.POST.get('token_id') or 0).exclude(oauth_client_id='').first()
            level = request.POST.get('level')
            if connection is None:
                messages.error(request, "No connected app found to change.")
            elif level not in dict(grantable_levels(user, organization)):
                messages.error(request, "Your role does not allow that access level.")
            else:
                connection.set_level(level)
                messages.info(request, f"{connection.name} now has {connection.level_display()} access.")

        elif 'submit-protections' in request.POST:
            tab_anchor = ORGANIZATION_TAB
            if not user_can_manage_members:
                messages.error(request, "You are not allowed to manage release approval, contact your organization admin.")
            else:
                change_settings_form = ChangeSettingsForm(
                    request.POST, instance=ChangeSettings.objects.get_or_create(organization=organization)[0])
                if change_settings_form.is_valid():
                    change_settings_form.save()
                    messages.info(request, "Release approval saved.")
                else:
                    add_form_error_messages(request, change_settings_form)

        elif schema_actions & request.POST.keys() and not user_can_manage_schema:
            tab_anchor = INDABOM_TAB
            messages.error(request, "You are not allowed to manage part classes or part numbers, contact your organization admin.")

        elif 'submit-number-item-len' in request.POST:
            tab_anchor = INDABOM_TAB
            organization_number_len_form = OrganizationNumberLenForm(request.POST, instance=organization)
            if organization_number_len_form.is_valid():
                organization_number_len_form.save()
            else:
                add_form_error_messages(request, organization_number_len_form)

        elif 'refresh-number-item-len' in request.POST:
            tab_anchor = INDABOM_TAB
            organization_number_len_form = OrganizationNumberLenForm(organization)

        elif 'submit-part-class-create' in request.POST:
            tab_anchor = INDABOM_TAB
            part_class_form = PartClassForm(request.POST, request.FILES, organization=organization)
            if part_class_form.is_valid():
                part_class_form.save()
            else:
                add_form_error_messages(request, part_class_form)

        elif 'cancel-part-class-create' in request.POST:
            tab_anchor = INDABOM_TAB
            part_class_form = PartClassForm(organization=organization)

        elif 'submit-part-class-upload' in request.POST and request.FILES.get('file') is not None:
            tab_anchor = INDABOM_TAB
            part_class_csv_form = PartClassCSVForm(request.POST, request.FILES, organization=organization)
            add_csv_upload_messages(request, part_class_csv_form, 'part class', 'part classes')

        elif 'submit-part-class-export' in request.POST:
            response = HttpResponse(content_type='text/csv')
            response['Content-Disposition'] = 'attachment; filename="indabom_parts_search.csv"'
            csv_headers = PartClassesCSVHeaders()
            writer = csv.DictWriter(response, fieldnames=csv_headers.get_default_all())
            writer.writeheader()
            part_classes = PartClass.objects.filter(organization=organization)
            for part_class in part_classes:
                row = {}
                for field_name in csv_headers.get_default_all():
                    attr = getattr(part_class, field_name)
                    row.update({csv_headers.get_default(field_name): attr if attr is not None else ''})
                writer.writerow({k: smart_str(v) for k, v in row.items()})
            return response

        elif 'part-class-action' in request.POST and part_class_action is not None:
            selected_part_classes = PartClass.objects.filter(id__in=part_class_action_ids, organization=organization)
            part_class_action_permission = BomPerms.MANAGE_SCHEMA if part_class_action == 'submit-part-class-delete' \
                else BomPerms.MANAGE_SOURCING
            if len(part_class_action_ids) <= 0:
                messages.warning(request, "No action was taken because no part classes were selected. Select part classes by checking the checkboxes below.")
            elif not request.user.has_perm(part_class_action_permission, organization):
                tab_anchor = INDABOM_TAB
                messages.error(request, "You are not allowed to manage part classes, contact your organization admin.")
            elif part_class_action == 'submit-part-class-enable-sourcing':
                tab_anchor = INDABOM_TAB
                selected_part_classes.update(sourcing_enabled=True)
            elif part_class_action == 'submit-part-class-disable-sourcing':
                tab_anchor = INDABOM_TAB
                selected_part_classes.update(sourcing_enabled=False)
            elif part_class_action == 'submit-part-class-delete':
                tab_anchor = INDABOM_TAB
                try:
                    selected_part_classes.delete()
                except PartClass.DoesNotExist as err:
                    messages.error(request, f"No part class found: {err}")
                except ProtectedError as err:
                    messages.error(request, f"Cannot delete a part class because it has parts. You must delete those parts first. {err}")
        elif 'change-number-scheme' in request.POST:
            tab_anchor = INDABOM_TAB
            if organization_parts_count > 0:
                messages.error(request, f"Please export, then delete all of your {organization_parts_count} parts before changing your organization's number scheme.")
            else:
                if organization.number_scheme == constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
                    organization.number_scheme = constants.NUMBER_SCHEME_INTELLIGENT
                    organization.number_item_len = 128
                else:
                    organization.number_scheme = constants.NUMBER_SCHEME_SEMI_INTELLIGENT
                    organization.number_item_len = 3
                organization.save()
        elif 'submit-leave-organization' in request.POST:
            if organization.owner == user:
                messages.error(request, "You are the owner of the organization. For now we're not letting owners leave their organization. This will change in the future. Contact info@indabom.com "
                                        "if you want us to manually remove you from your organization.")
            else:
                profile.organization = None
                profile.save()
                if users_in_organization == 0:
                    organization.delete()
                return HttpResponseRedirect(reverse('bom:home'))
        else:
            messages.warning(request, "No action was taken because no form field was submitted.")

    user_form = UserForm(instance=user)
    invite_form = OrganizationInviteForm()
    invite_form_action = reverse('bom:settings', kwargs={'tab_anchor': ORGANIZATION_TAB})
    user_meta_form = UserMetaForm()

    organization_form = OrganizationFormEditSettings(instance=organization, user=user)
    sourcing_settings_form = SourcingSettingsForm(instance=organization)
    sourcing_provider_schema = provider_credential_schema()
    active_sourcing_provider = organization.sourcing_provider or constants.SOURCING_PROVIDER_NEXAR
    sourcing_configured = provider_is_configured(active_sourcing_provider, organization)
    sourcing_provider_label = dict(constants.SOURCING_PROVIDERS).get(active_sourcing_provider, active_sourcing_provider)
    google_drive_connected = has_drive_scope(user)
    organization_number_len_form = OrganizationNumberLenForm(instance=organization)
    part_class_form = PartClassForm(organization=organization)
    part_class_form_action = reverse('bom:settings', kwargs={'tab_anchor': INDABOM_TAB})
    part_class_csv_form = PartClassCSVForm(organization=organization)

    api_token_form = APITokenCreateForm()
    api_tokens = APIToken.objects.filter(organization=organization).select_related('user')
    if not user_can_manage_members:
        api_tokens = api_tokens.filter(user=user)
    api_tokens = api_tokens.filter(revoked_at__isnull=True)
    connected_apps = api_tokens.exclude(oauth_client_id='')
    connection_levels = grantable_levels(user, organization)
    connection_level_keys = [key for key, _label in connection_levels]
    personal_api_tokens = api_tokens.filter(oauth_client_id='')
    mcp_oauth_enabled = bool(settings.BOM_CONFIG.get('mcp_oauth_issuer_url'))
    mcp_server_url = mcp_url()
    mcp_install_links = editor_install_links(mcp_server_url)
    if user_can_manage_members:
        change_settings_form = ChangeSettingsForm(
            instance=ChangeSettings.objects.filter(organization=organization).first()
            or ChangeSettings(organization=organization))
    show_protections = user_can_manage_members and change_orders_enabled(organization)

    return TemplateResponse(request, 'bom/settings.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
def manufacturers(request):
    profile = request.user.bom_profile()
    organization = profile.organization
    name = 'manufacturers'
    if not organization:
        return HttpResponseRedirect(reverse('bom:organization-create'))

    query = request.GET.get('q', '')
    title = 'Manufacturers'

    manufacturers = Manufacturer.objects.filter(organization=organization, name__icontains=query).annotate(manufacturerpart_count=Count('manufacturerpart')).order_by('name')

    autocomplete_dict = {}
    for manufacturer in manufacturers:
        autocomplete_dict.update({manufacturer.name: None})
    autocomplete = dumps(autocomplete_dict)

    paginator = Paginator(manufacturers, 50)

    page = request.GET.get('page')
    try:
        manufacturers = paginator.page(page)
    except PageNotAnInteger:
        manufacturers = paginator.page(1)
    except EmptyPage:
        manufacturers = paginator.page(paginator.num_pages)

    return TemplateResponse(request, 'bom/manufacturers.html', locals())

@login_required(login_url=BOM_LOGIN_URL)
def manufacturer_info(request, manufacturer_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    manufacturer = get_object_or_404(Manufacturer, pk=manufacturer_id)

    if manufacturer.organization != organization:
        messages.error(request, "Can't access a manufacturer that is not yours!")
        return HttpResponseRedirect(reverse('bom:home'))

    manufacturer_parts = ManufacturerPart.prefetch_seller_parts(
        ManufacturerPart.objects.filter(manufacturer=manufacturer).select_related('part__number_class')
        .order_by('manufacturer_part_number'))

    return TemplateResponse(request, 'bom/manufacturer-info.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SOURCING)
def manufacturer_manage(request, manufacturer_id=None):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    if manufacturer_id:
        manufacturer = get_object_or_404(
            Manufacturer.objects.filter(organization=organization),
            pk=manufacturer_id
        )
        title = f'Edit Manufacturer: {manufacturer.name}'
        default_next = reverse('bom:manufacturer-info', kwargs={'manufacturer_id': manufacturer.id})
    else:
        manufacturer = None
        title = "Create New Manufacturer"
        default_next = reverse('bom:manufacturers')

    next_url = _next_url_or(request, default_next)

    if request.method == 'POST':
        form = ManufacturerForm(request.POST, instance=manufacturer, organization=organization)
        if form.is_valid():
            obj = form.save()
            verb = "Updated" if manufacturer_id else "Created"
            messages.success(request, f"{verb} manufacturer {obj.name}.")
            return HttpResponseRedirect(next_url)
        else:
            messages.error(request, f"Please correct the errors below.")
    else:
        form = ManufacturerForm(instance=manufacturer, organization=organization)

    return TemplateResponse(request, 'bom/bom-form.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SOURCING)
@require_POST
def manufacturer_delete(request, manufacturer_id):
    organization = request.user.bom_profile().organization
    manufacturer = get_object_or_404(Manufacturer, pk=manufacturer_id, organization=organization)
    manufacturer.delete()
    return HttpResponseRedirect(reverse('bom:manufacturers'))


@login_required(login_url=BOM_LOGIN_URL)
def sellers(request):
    profile = request.user.bom_profile()
    organization = profile.organization
    name = 'sellers'
    query = request.GET.get('q', '')
    title = 'Vendors'

    sellers = Seller.objects.filter(organization=organization, name__icontains=query).annotate(sellerpart_count=Count('sellerpart')).order_by('name')

    autocomplete_dict = {}
    for seller in sellers:
        autocomplete_dict.update({seller.name: None})

    autocomplete = dumps(autocomplete_dict)

    paginator = Paginator(sellers, 50)
    page = request.GET.get('page')
    try:
        sellers = paginator.page(page)
    except PageNotAnInteger:
        sellers = paginator.page(1)
    except EmptyPage:
        sellers = paginator.page(paginator.num_pages)

    return TemplateResponse(request, 'bom/sellers.html', locals())

@login_required(login_url=BOM_LOGIN_URL)
def seller_info(request, seller_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    seller = get_object_or_404(Seller, pk=seller_id)

    if seller.organization != organization:
        messages.error(request, "Can't access a seller that is not yours!")
        return HttpResponseRedirect(reverse('bom:home'))

    seller_parts = SellerPart.objects.filter(seller=seller).order_by('manufacturer_part__part__number_class',
                                                                     'manufacturer_part__part__number_item',
                                                                     'manufacturer_part__part__number_variation',
                                                                     'manufacturer_part__manufacturer__name',
                                                                     'manufacturer_part__manufacturer_part_number',
                                                                     'seller__name',
                                                                     'minimum_order_quantity')
    return TemplateResponse(request, 'bom/seller-info.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SOURCING)
def seller_manage(request, seller_id=None):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    if seller_id:
        seller = get_object_or_404(
            Seller.objects.filter(organization=organization),
            pk=seller_id
        )
        title = f"Edit Vendor: {seller.name}"
        default_next = reverse('bom:seller-info', kwargs={'seller_id': seller.id})
    else:
        seller = None
        title = "Create New Vendor"
        default_next = reverse('bom:sellers')

    next_url = _next_url_or(request, default_next)

    if request.method == 'POST':
        form = SellerForm(request.POST, instance=seller, organization=organization)
        if form.is_valid():
            obj = form.save()
            verb = "Updated" if seller_id else "Created"
            messages.success(request, f"{verb} vendor {obj.name}.")
            return HttpResponseRedirect(next_url)
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = SellerForm(instance=seller, organization=organization)

    return TemplateResponse(request, 'bom/bom-form.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SOURCING)
@require_POST
def seller_delete(request, seller_id):
    organization = request.user.bom_profile().organization
    seller = get_object_or_404(Seller, pk=seller_id, organization=organization)
    seller.delete()
    return HttpResponseRedirect(reverse('bom:sellers'))

@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_MEMBERS)
def user_meta_edit(request, user_meta_id):
    organization = request.user.bom_profile().organization
    user_meta = get_object_or_404(UserMeta, pk=user_meta_id, organization=organization)
    user = user_meta.user
    title = f'Manage Member'

    if request.method == 'POST':
        form = MemberRoleForm(request.POST, instance=user_meta)
        if form.is_valid():
            form.save()
            return HttpResponseRedirect(reverse('bom:settings', kwargs={'tab_anchor': 'organization'}))
        else:
            add_form_error_messages(request, form)
        return TemplateResponse(request, 'bom/edit-user-meta.html', locals())
    else:
        form = MemberRoleForm(instance=user_meta)
    return TemplateResponse(request, 'bom/edit-user-meta.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
def organization_invite(request, token):
    title = 'Organization Invitation'
    try:
        invite = load_organization_invite(token)
    except InvalidInvite as error:
        invite_error = str(error)
        return TemplateResponse(request, 'bom/organization-invite.html', locals())

    profile = request.user.bom_profile()
    if profile.organization == invite.organization:
        messages.info(request, f"You're already a member of {invite.organization.name}.")
        return HttpResponseRedirect(reverse('bom:home'))

    invite_error = invite_acceptance_error(request.user, invite)
    if request.method == 'POST' and invite_error is None:
        profile.organization = invite.organization
        profile.role = invite.role
        profile.email_verified_at = timezone.now()
        profile.save()
        messages.success(request, f"Welcome to {invite.organization.name}.")
        return HttpResponseRedirect(reverse('bom:home'))
    return TemplateResponse(request, 'bom/organization-invite.html', locals())


def confirm_email_address(request, token):
    try:
        user = confirm_email(token)
    except InvalidEmailConfirmation as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Thanks, {user.email} is confirmed.")
    return HttpResponseRedirect(reverse('bom:settings', kwargs={'tab_anchor': 'user'}))


@login_required(login_url=BOM_LOGIN_URL)
def part_info(request, part_id, part_revision_id=None):
    tab_anchor = request.GET.get('tab_anchor', None)

    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    part = get_object_or_404(Part, pk=part_id)

    part_revision = None
    if part_revision_id is None:
        part_revision = part.latest()
    else:
        part_revision = get_object_or_404(PartRevision, pk=part_revision_id, part=part)

    try:
        selected_rev_is_latest = part_revision.revision == part.latest().revision
    except AttributeError:
        selected_rev_is_latest = False

    revisions = PartRevision.objects.filter(part=part_id).order_by('-id')
    latest_revision = part.latest()
    previous_revision = revisions.filter(id__lt=part_revision.id).first() if part_revision else None

    if part.organization != organization:
        messages.error(request, "Can't access a part that is not yours!")
        return HttpResponseRedirect(reverse('bom:home'))

    qty_cache_key = str(part_id) + '_qty'
    qty = cache.get(qty_cache_key, 100)
    part_info_form = PartInfoForm(initial={'quantity': qty})
    upload_file_to_part_form = FileForm()

    if request.method == 'POST':
        part_info_form = PartInfoForm(request.POST)
        if part_info_form.is_valid():
            qty = request.POST.get('quantity', 100)

    try:
        qty = int(qty)
    except ValueError:
        qty = 100

    cache.set(qty_cache_key, qty, timeout=None)

    try:
        indented_bom = part_revision.indented(top_level_quantity=qty)
    except (RuntimeError, RecursionError):
        messages.error(request, "Error: infinite recursion in part relationship. Contact info@indabom.com to resolve.")
        indented_bom = []
    except AttributeError as err:
        # No part revision found, that's OK
        indented_bom = []

    try:
        flat_bom = part_revision.flat(top_level_quantity=qty)
    except (RuntimeError, RecursionError):
        messages.error(request, "Error: infinite recursion in part relationship. Contact info@indabom.com to resolve.")
        flat_bom = []
    except AttributeError as err:
        # No part revision found, that's OK
        flat_bom = []

    try:
        where_used = part_revision.where_used_recursive()
    except AttributeError:
        where_used = None

    try:
        sourcing_parts = len(flat_bom.sourcing_parts().keys()) > 0
    except AttributeError:
        sourcing_parts = False

    where_used_part = part.where_used_recursive()
    seller_parts = part.seller_parts()
    manufacturer_parts = ManufacturerPart.prefetch_seller_parts(part.manufacturer_parts())
    change_order = change_orders.change_order_for(part_revision) \
        if part_revision is not None and change_orders_enabled(organization) else None
    can_start_change_order = change_orders_enabled(organization) and part_revision is not None \
        and change_order is None and part_revision.id == part.latest().id \
        and part_revision.configuration in (constants.CONFIGURATION_TYPE_DRAFT, constants.CONFIGURATION_TYPE_RELEASED)
    history_entries = part_history(part)
    return TemplateResponse(request, 'bom/part-info.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
def part_diff(request, part_id, revision_a_id, revision_b_id):
    organization = request.user.bom_profile().organization
    part = get_object_or_404(Part, pk=part_id, organization=organization)
    revision_a = get_object_or_404(PartRevision, pk=revision_a_id, part=part)
    revision_b = get_object_or_404(PartRevision, pk=revision_b_id, part=part)
    diff_items = [
        _preview_item(entry['label'], entry['summary'], before=entry['before'], after=entry['after'])
        for entry in revision_diff(revision_a, revision_b)]
    return TemplateResponse(request, 'bom/part-diff.html', {
        'title': f'{part.full_part_number()} rev {revision_a.revision} to rev {revision_b.revision}',
        'profile': request.user.bom_profile(), 'part': part, 'revision_a': revision_a, 'revision_b': revision_b,
        'items': _numbered(diff_items)})


@login_required(login_url=BOM_LOGIN_URL)
def part_export_bom(request, part_id=None, part_revision_id=None, flat=False, sourcing=False, sourcing_detailed=False):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    if part_id is not None:
        part = get_object_or_404(Part, pk=part_id)
        part_revision = part.latest()
    elif part_revision_id is not None:
        part_revision = get_object_or_404(PartRevision, pk=part_revision_id)
        part = part_revision.part
    else:
        messages.error(request, "View requires part or part revision.")
        return HttpResponseRedirect(request.META.get('HTTP_REFERER'), '/')

    if part.organization != organization:
        messages.error(request, "Cant export a part that is not yours!")
        return HttpResponseRedirect(request.META.get('HTTP_REFERER'), '/')

    single_level = not flat and request.GET.get('levels') == '1'
    if flat:
        layout = 'flat'
    elif single_level:
        layout = 'single_level'
    else:
        layout = 'indented'

    qty_cache_key = str(part_id) + '_qty'
    qty = cache.get(qty_cache_key, 1000)

    try:
        csv_text = bom_csv(part_revision, layout, qty, sourcing=sourcing, sourcing_detailed=sourcing_detailed)
    except ServiceError as err:
        messages.error(request, f"Error: {err.message} Contact info@indabom.com to resolve.")
        return HttpResponseRedirect(request.META.get('HTTP_REFERER'), '/')
    except AttributeError as err:
        messages.error(request, err)
        return HttpResponseRedirect(request.META.get('HTTP_REFERER'), '/')

    response = HttpResponse(csv_text, content_type='text/csv')
    filename = f'indabom_export_{part.full_part_number()}_rev{part_revision.revision}_{layout}'
    response['Content-Disposition'] = f'attachment; filename="{filename}.csv"'
    return response


PENDING_IMPORT_SESSION_KEY = 'pending_import'


IMPORT_TYPE_CHOICES = [
    ('detect', 'Detect automatically', 'From the column headers', 'auto_awesome'),
    ('parts', IMPORT_TYPE_NAMES['parts'], 'One row per part', 'memory'),
    ('prices', IMPORT_TYPE_NAMES['prices'], 'One row per price break', 'sell'),
    ('bom', IMPORT_TYPE_NAMES['bom'], 'One row per BOM line', 'account_tree'),
]


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.CREATE_PART)
def import_data(request, kind=None):
    organization = request.user.bom_profile().organization
    selected_type = kind or request.POST.get('type') or request.GET.get('type')
    if selected_type not in IMPORT_FORMS:
        selected_type = 'detect'
    upload_bom_form = UploadBOMForm(initial={'parent_part_number': request.GET.get('parent', '')}, organization=organization)

    if request.method == 'POST':
        if request.FILES.get('file') is None:
            messages.error(request, "Choose a CSV file to import.")
        else:
            csv_bytes = request.FILES['file'].read()
            kind = selected_type if selected_type in IMPORT_FORMS else detect_import_kind(read_csv_header_names(csv_bytes))
            options = {}
            if kind == 'bom':
                upload_bom_form = UploadBOMForm(request.POST, organization=organization)
                options = _bom_import_options(request, upload_bom_form.parent_part) if upload_bom_form.is_valid() else None
            elif kind == 'prices':
                options = {'default_seller': request.POST.get('default_seller', '')}
            if options is not None:
                return _preview_import(request, organization, kind, csv_bytes, options, return_url=_import_url(kind))
            add_form_error_messages(request, upload_bom_form)

    return TemplateResponse(request, 'bom/import.html', {
        'title': 'Import',
        'profile': request.user.bom_profile(),
        'organization': organization,
        'import_type_choices': IMPORT_TYPE_CHOICES,
        'selected_type': selected_type,
        'upload_bom_form': upload_bom_form,
        'seller_names': Seller.objects.filter(organization=organization).order_by('name').values_list('name', flat=True),
    })


def import_redirect(request, kind=None, anchor=''):
    """The old per-type upload URLs: bookmarks land on the Import page, and a file posted to them still imports."""
    if request.method == 'POST' and kind:
        return import_data(request, kind=kind)
    return HttpResponsePermanentRedirect(_import_url(kind) + anchor)


def _import_url(kind=None):
    return reverse('bom:import') + (f'?type={kind}' if kind else '')


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.CREATE_PART)
def part_upload_bom(request, part_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    try:
        parent_part = Part.objects.get(id=part_id, organization=organization)
    except Part.DoesNotExist:
        messages.error(request, "No part found with given part_id {}.".format(part_id))
        return HttpResponseRedirect(request.META.get('HTTP_REFERER'), '/')

    return_url = request.META.get('HTTP_REFERER')
    if not url_has_allowed_host_and_scheme(return_url, allowed_hosts={request.get_host()}):
        return_url = reverse('bom:part-info', kwargs={'part_id': part_id})

    if request.method == 'POST' and request.FILES.get('file') is not None:
        return _preview_import(request, organization, 'bom', request.FILES['file'].read(),
                               _bom_import_options(request, parent_part), return_url=return_url)

    return HttpResponseRedirect(return_url)


def _bom_import_options(request, parent_part):
    return {'mode': request.POST.get('mode'), 'parent_part_id': parent_part.id if parent_part else None}


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.CREATE_PART)
@require_POST
def import_confirm(request):
    organization = request.user.bom_profile().organization
    pending_import = request.session.get(PENDING_IMPORT_SESSION_KEY)
    if not pending_import or pending_import['token'] != request.POST.get('token'):
        messages.error(request, "This import preview has expired. Choose the file again.")
        return HttpResponseRedirect(reverse('bom:import'))

    del request.session[PENDING_IMPORT_SESSION_KEY]
    return_url = pending_import['return_url']
    if 'cancel' in request.POST:
        messages.info(request, "Import canceled. Nothing was changed.")
        return HttpResponseRedirect(return_url)

    kind = pending_import['kind']
    csv_bytes = base64.b64decode(pending_import['csv'])
    try:
        import_form, committed = run_import(organization, kind, csv_bytes, pending_import['options'],
                                            expected_changes_digest=pending_import['changes_digest'])
    except Part.DoesNotExist:
        messages.error(request, "The part this upload was for no longer exists.")
        return HttpResponseRedirect(reverse('bom:import'))
    if not committed:
        return _render_import_preview(
            request, import_form, kind, csv_bytes, pending_import['options'], return_url,
            notice=f"The {IMPORT_LABELS[kind]} changed after your preview, so nothing was saved. "
                   f"Review the updated changes below.")

    counts = _import_change_counts(import_form, kind)
    summary = ', '.join(f"{count['number']} {count['label']}" for count in counts) or 'no changes'
    record_csv_import(organization, request.user, IMPORT_LABELS[kind], pending_import['changes_digest'],
                      f"Imported {IMPORT_LABELS[kind]}: {summary}")
    add_csv_upload_messages(request, import_form, f'{IMPORT_LABELS[kind]} row', f'{IMPORT_LABELS[kind]} rows')
    return HttpResponseRedirect(return_url)


def _preview_import(request, organization, kind, csv_bytes, options, return_url):
    import_form, _ = run_import(organization, kind, csv_bytes, options)
    return _render_import_preview(request, import_form, kind, csv_bytes, options, return_url)


def _render_import_preview(request, import_form, kind, csv_bytes, options, return_url, notice=None):
    errors = [str(error) for field_errors in import_form.errors.values() for error in field_errors]
    token = None
    if errors:
        request.session.pop(PENDING_IMPORT_SESSION_KEY, None)
    else:
        token = uuid.uuid4().hex
        request.session[PENDING_IMPORT_SESSION_KEY] = {
            'token': token,
            'kind': kind,
            'csv': base64.b64encode(csv_bytes).decode('ascii'),
            'options': options,
            'changes_digest': import_form.changes_digest(),
            'return_url': return_url,
        }

    changes = import_form.changes()
    context = {
        'title': f'Review {IMPORT_LABELS[kind]}',
        'profile': request.user.bom_profile(),
        'kind': kind,
        'changes': changes,
        'errors': errors,
        'warnings': import_form.warnings,
        'notice': notice,
        'token': token,
        'return_url': return_url,
    }
    if kind == 'bom':
        context.update(_bom_preview_context(import_form))
    else:
        context['preview_component'] = 'bom/components/import-preview-sourcing.html'
        context['change_counts'] = _import_change_counts(import_form, kind)
        context['row_items'] = _row_preview_items(changes)
    context['change_count'] = sum(count['number'] for count in context['change_counts'] if count['kind'] != 'unchanged')
    return TemplateResponse(request, 'bom/import-preview.html', context)


def _preview_item(kind_label, summary, before=None, after=None):
    """An import preview entry in the shape of a ChangeItem, for the shared change-items component."""
    return SimpleNamespace(kind='csv_import', get_kind_display=kind_label, summary=summary, before=before,
                           payload=after or {}, result=None)


def _numbered(preview_items):
    for position, preview_item in enumerate(preview_items, start=1):
        preview_item.position = position
    return preview_items


def _row_preview_items(changes):
    created = [_preview_item('New', row['identifier'], after={name: values[1] for name, values in row['fields'].items()})
               for row in changes['created']]
    updated = [_preview_item('Updated', row['identifier'], before={name: values[0] for name, values in row['fields'].items()},
                             after={name: values[1] for name, values in row['fields'].items()})
               for row in changes['updated']]
    return _numbered(created + updated)


def _line_preview_item(assembly, line):
    summary = f"{line['part_number']} rev {line['revision']} in {assembly['part_number']} rev {assembly['revision']}"
    before = {'count': line['old_count'], 'reference': line['old_reference']}
    after = {'count': line['new_count'], 'reference': line['new_reference'], 'do_not_load': line['do_not_load']}
    if line['change'] == 'added':
        return _preview_item('Add line', summary, after=after)
    if line['change'] == 'removed':
        return _preview_item('Remove line', summary, before=before)
    return _preview_item('Update line', summary, before=before, after=after)


def _assembly_line_groups(assembly):
    return [{'change': change, 'items': _numbered([_line_preview_item(assembly, line) for line in lines])}
            for change, lines in itertools.groupby(assembly['lines'], key=lambda line: line['change'])]


def _change_counts(*counts):
    """The non-zero counts shown at the top of an import preview, from (number, (singular, plural), kind)."""
    return [{'number': number, 'label': labels[number != 1], 'kind': kind} for number, labels, kind in counts if number]


def _import_change_counts(import_form, kind):
    if kind == 'bom':
        return _bom_preview_context(import_form)['change_counts']
    changes = import_form.changes()
    return _change_counts(
        (len(changes['created']), ('new', 'new'), 'new'),
        (len(changes['updated']), ('updated', 'updated'), 'updated'),
        (changes['unchanged'], ('unchanged', 'unchanged'), 'unchanged'))


def _bom_preview_context(bom_csv_form):
    changes = bom_csv_form.changes()
    parts_created = [c for c in changes['parts'] if c['kind'] == 'part_created']
    revisions_created = [c for c in changes['parts'] if c['kind'] == 'revision_created']
    line_changes = [line['change'] for assembly in changes['assemblies'] for line in assembly['lines']]
    return {
        'preview_summary_component': 'bom/components/import-preview-bom-summary.html',
        'preview_component': 'bom/components/import-preview-bom.html',
        'parent_part': bom_csv_form.parent_part,
        'adds_to_parent_part': bom_csv_form.adds_to_parent_part,
        'ignores_vendor_price_columns': bom_csv_form.ignores_vendor_price_columns,
        'parts_created': parts_created,
        'revisions_created': revisions_created,
        'manufacturers_created': changes['manufacturers_created'],
        'assembly_changes': [dict(assembly, line_groups=_assembly_line_groups(assembly))
                             for assembly in changes['assemblies']],
        'change_counts': _change_counts(
            (line_changes.count('added'), ('line added', 'lines added'), 'new'),
            (line_changes.count('updated'), ('line changed', 'lines changed'), 'updated'),
            (line_changes.count('removed'), ('line removed', 'lines removed'), 'removed'),
            (len(parts_created), ('new part', 'new parts'), 'new'),
            (len(revisions_created), ('new revision', 'new revisions'), 'new')),
    }


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.CREATE_PART)
def upload_parts_template(request):
    """A parts CSV that imports as-is for this organization, using its own numbering and part classes."""
    organization = request.user.bom_profile().organization

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="indabom_parts_template.csv"'
    writer = csv.writer(response)
    columns = ['description', 'revision', 'manufacturer_name', 'manufacturer_part_number']

    if organization.number_scheme == constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
        # Leaving part_number out lets IndaBOM assign the next number in each class.
        writer.writerow(['part_class'] + columns)
        for part_class in PartClass.objects.filter(organization=organization)[:3]:
            writer.writerow([part_class.code, f'Example {part_class.name} part', 'A', '', ''])
    else:
        writer.writerow(['part_number'] + columns)
        writer.writerow(['C0402X7R100NF', 'Capacitor 100nF 16V 0402 X7R', 'A', 'Murata', 'GRM155R71C104KA88D'])
        writer.writerow(['R0402-10K', 'Resistor 10k 0402 1%', 'A', 'Yageo', 'RC0402FR-0710KL'])
    return response


def _vendor_price_rows(organization):
    """One row per vendor price, in the vendor prices import columns, ordered by part number, vendor and MOQ."""
    seller_parts = SellerPart.objects.filter(manufacturer_part__part__organization=organization).select_related(
        'seller', 'manufacturer_part__manufacturer', 'manufacturer_part__part__number_class',
        'manufacturer_part__part__organization').order_by(
        'manufacturer_part__part__number_class__code', 'manufacturer_part__part__number_item',
        'manufacturer_part__part__number_variation', 'seller__name', 'minimum_order_quantity')
    for seller_part in seller_parts:
        exported = seller_part.as_dict_for_export()
        yield {
            'part_number': seller_part.manufacturer_part.part.full_part_number(),
            'manufacturer_name': exported['manufacturer_name'],
            'manufacturer_part_number': exported['manufacturer_part_number'],
            'seller': exported['seller'],
            'seller_part_number': exported['seller_part_number'] or '',
            'unit_cost': exported['unit_cost'],
            'minimum_order_quantity': exported['minimum_order_quantity'],
            'nre_cost': exported['nre_cost'],
            'minimum_pack_quantity': seller_part.minimum_pack_quantity,
            'lead_time_days': seller_part.lead_time_days if seller_part.lead_time_days is not None else '',
        }


def _vendor_prices_csv_response(filename):
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    writer = csv.DictWriter(response, fieldnames=VendorPricesCSVHeaders().get_default_all())
    writer.writeheader()
    return response, writer


@login_required(login_url=BOM_LOGIN_URL)
def export_vendor_prices(request):
    organization = request.user.bom_profile().organization
    response, writer = _vendor_prices_csv_response('indabom_vendor_prices.csv')
    writer.writerows(_vendor_price_rows(organization))
    return response


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.CREATE_PART)
def import_template_prices(request):
    """A vendor prices CSV with two example rows: this organization's own prices when it has any."""
    organization = request.user.bom_profile().organization
    response, writer = _vendor_prices_csv_response('indabom_vendor_prices_template.csv')
    example_rows = list(itertools.islice(_vendor_price_rows(organization), 2))
    if not example_rows:
        part_numbers = _example_part_numbers(organization)
        example_rows = [
            dict(zip(writer.fieldnames, [part_numbers[0], 'Murata', 'GRM155R71C104KA88D', 'Digi-Key', '490-1234-1-ND', '0.0125', '1', '0', '1', '14'])),
            dict(zip(writer.fieldnames, [part_numbers[1], 'Yageo', 'RC0402FR-0710KL', 'Mouser', '603-RC0402FR-0710KL', '0.0041', '1000', '0', '1000', '21'])),
        ]
    writer.writerows(example_rows)
    return response


def _example_part_numbers(organization):
    if organization.number_scheme != constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
        return ['C0402X7R100NF', 'R0402-10K']
    part_class = PartClass.objects.filter(organization=organization).order_by('code').first()
    class_code = part_class.code if part_class else '2' * organization.number_class_code_len
    variation = '-' + '1'.zfill(organization.number_variation_len) if organization.number_variation_len else ''
    return [f"{class_code}-{str(item).zfill(organization.number_item_len)}{variation}" for item in (1, 2)]


@login_required(login_url=BOM_LOGIN_URL)
def export_part_list(request):
    organization = request.user.bom_profile().organization

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="indabom_parts.csv"'

    parts = Part.objects.filter(organization=organization).order_by('number_class__code', 'number_item', 'number_variation')
    part_revisions = []
    for part in parts:
        latest_revision = part.latest()
        if latest_revision is None:
            messages.warning(request, "No change history for part: {}. Can't export.".format(part.full_part_number()))
        else:
            part_revisions.append(latest_revision)
    write_parts_csv(response, organization, part_revisions)
    return response


def write_parts_csv(response, organization, part_revisions):
    """Writes the parts list in the shape the parts import reads back: one row per vendor price, or one row when a part has none."""
    csv_headers = organization.part_list_csv_headers()
    seller_csv_headers = SellerPartCSVHeaders()
    part_columns = ['part_number', 'part_category', 'part_synopsis', 'part_revision', 'part_manufacturer',
                    'part_manufacturer_part_number'] + seller_csv_headers.get_default_all()
    property_columns = [name for name in csv_headers.get_default_all()
                        if name not in csv_headers.get_defaults_list(part_columns)]

    def manufacturer_columns(manufacturer_part):
        return {
            csv_headers.get_default('part_manufacturer'): manufacturer_part.manufacturer.name
            if manufacturer_part is not None and manufacturer_part.manufacturer is not None else '',
            csv_headers.get_default('part_manufacturer_part_number'): manufacturer_part.manufacturer_part_number
            if manufacturer_part is not None else '',
        }

    writer = csv.DictWriter(response, fieldnames=csv_headers.get_default_all())
    writer.writeheader()
    for part_revision in part_revisions:
        part = part_revision.part
        row = {
            csv_headers.get_default('part_number'): part.full_part_number(),
            csv_headers.get_default('part_revision'): part_revision.revision,
            **manufacturer_columns(part.primary_manufacturer_part),
        }
        if organization.number_scheme == constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
            row[csv_headers.get_default('part_category')] = part.number_class.name
        for name in property_columns:
            value = part_revision.get_field_value(name)
            row[csv_headers.get_default(name)] = value if value is not None else ''

        seller_parts = part.seller_parts()
        if not seller_parts:
            writer.writerow({key: smart_str(value) for key, value in row.items()})
        for seller_part in seller_parts:
            row.update(manufacturer_columns(seller_part.manufacturer_part))
            for name in seller_csv_headers.get_default_all():
                value = getattr(seller_part, name)
                row[csv_headers.get_default(name)] = value if value is not None else ''
            writer.writerow({key: smart_str(value) for key, value in row.items()})


def _revision_label(part_revision):
    return f'{part_revision.part.full_part_number()} rev {part_revision.revision}'


def _refuse_immutable_edit(request, part_revision, subpart=None):
    """An error message and redirect when the revision, or the revision holding the subpart, cannot be edited."""
    revisions = [part_revision] + (list(subpart.get_parent_part_revisions()) if subpart else [])
    immutable = next((revision for revision in revisions if revision.is_immutable()), None)
    if immutable is None:
        return None
    messages.error(request, f'{_revision_label(immutable)} is {immutable.get_configuration_display()} and cannot be '
                            f'edited. Revise it to make changes in a new Draft.')
    return HttpResponseRedirect(reverse('bom:part-info-history', kwargs={
        'part_id': immutable.part_id, 'part_revision_id': immutable.id}))


def _refuse_locked_manufacturer_parts(request, part):
    if not part.manufacturer_parts_locked():
        return None
    messages.error(request, MANUFACTURER_PARTS_LOCKED_MESSAGE)
    return HttpResponseRedirect(_next_url_or(
        request, reverse('bom:part-info', kwargs={'part_id': part.id}) + '?tab_anchor=sourcing'))


def _subpart_values(subpart):
    return {'count': subpart.count, 'reference': subpart.reference or '', 'do_not_load': subpart.do_not_load,
            'subpart_part_number': subpart.part_revision.part.full_part_number()}


def _manufacturer_part_values(manufacturer_part):
    return {'manufacturer': manufacturer_part.manufacturer.name if manufacturer_part.manufacturer else '',
            'manufacturer_part_number': manufacturer_part.manufacturer_part_number,
            'link': manufacturer_part.link or '', 'datasheet_url': manufacturer_part.datasheet_url or '',
            'sourcing_disable': manufacturer_part.sourcing_disable}


def _seller_part_values(seller_part):
    return {'seller': seller_part.seller.name, 'seller_part_number': seller_part.seller_part_number or '',
            'unit_cost': str(seller_part.unit_cost.amount), 'nre_cost': str(seller_part.nre_cost.amount),
            'minimum_order_quantity': seller_part.minimum_order_quantity,
            'minimum_pack_quantity': seller_part.minimum_pack_quantity, 'lead_time_days': seller_part.lead_time_days}


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.CREATE_PART)
def create_part(request):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization
    PartForm = part_form_from_organization(organization)
    title = 'Create part'

    if request.method == 'POST':
        part_form = PartForm(request.POST, request.FILES, organization=organization)
        part_revision_form = PartRevisionForm(request.POST, organization=organization)
        manufacturer_part_form = ManufacturerPartForm(request.POST, organization=organization)

        sourcing_attempted = any([
            request.POST.get('manufacturer_part_number'),
            request.POST.get('manufacturer'),
            request.POST.get('link')
        ])

        is_valid = part_form.is_valid() and part_revision_form.is_valid()
        if sourcing_attempted:
            is_valid = is_valid and manufacturer_part_form.is_valid()

        if is_valid:
            new_part = part_form.save()
            new_rev = part_revision_form.save(commit=False)
            new_rev.part = new_part
            new_rev.save()

            if sourcing_attempted:
                mp = manufacturer_part_form.save(commit=False)
                mp.part = new_part
                mp.save()

                new_part.primary_manufacturer_part = mp
                new_part.save()

            record_direct_edit(
                organization, user, new_part, ChangeItem.KIND_CREATE_PART,
                f"Create part {new_part.full_part_number()}: {new_rev.description or ''}", part_revision=new_rev,
                payload={'revision': new_rev.revision, 'description': new_rev.description},
                result={'part_id': new_part.id, 'part_number': new_part.full_part_number(),
                        'part_revision_id': new_rev.id})
            messages.success(request, f"Created {new_part.full_part_number()}")
            return HttpResponseRedirect(reverse('bom:part-info', kwargs={'part_id': new_part.id}))
        else:
            messages.error(request, "Please correct the errors below.")

    else:
        part_form = PartForm(organization=organization, initial={'organization': organization})
        part_revision_form = PartRevisionForm(organization=organization,
                                              initial={'revision': '1', 'organization': organization})
        manufacturer_part_form = ManufacturerPartForm(organization=organization, initial={'organization': organization})

    return TemplateResponse(request, 'bom/create-part.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
def part_edit(request, part_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    part = get_object_or_404(Part, pk=part_id, organization=organization)
    title = 'Edit Part {}'.format(part.full_part_number())

    action = reverse('bom:part-edit', kwargs={'part_id': part_id})
    next_url = reverse('bom:part-info', kwargs={'part_id': part_id})

    PartForm = part_form_from_organization(organization)

    if request.method == 'POST':
        form = PartForm(request.POST, request.FILES, instance=part, organization=organization)
        if form.is_valid():
            form.save()
            if form.changed_data:
                record_direct_edit(organization, user, part, ChangeItem.KIND_UPDATE_PART,
                                   f"Edit part {part.full_part_number()}", payload={'fields': form.changed_data})
            return HttpResponseRedirect(next_url)
    else:
        form = PartForm(instance=part, organization=organization)

    return TemplateResponse(request, 'bom/bom-form.html', locals())


def _edit_page_url(part_id, part_revision_id):
    return reverse('bom:part-edit-revision', kwargs={'part_id': part_id, 'part_revision_id': part_revision_id})


def _next_url_or(request, default):
    next_url = request.GET.get('next') or request.POST.get('next', '')
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()},
                                                    require_https=request.is_secure()):
        return next_url
    return default


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
def manage_bom(request, part_id, part_revision_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    part = get_object_or_404(Part, pk=part_id)

    part_revision = get_object_or_404(PartRevision, pk=part_revision_id, part=part)

    if part.organization != organization:
        messages.error(request, "Cant access a part that is not yours!")
        return HttpResponseRedirect(request.META.get('HTTP_REFERER'), '/')

    title = f'Edit {part.full_part_number()} rev {part_revision.revision}'

    if part_revision.is_immutable():
        messages.error(request, f'{part_revision.get_configuration_display()} revisions cannot be edited. '
                                'Revise it to make changes in a new Draft.')
        return TemplateResponse(request, 'bom/part-revision-manage-bom.html', {
            'title': title, 'profile': profile, 'organization': organization, 'part': part,
            'part_revision': part_revision, 'immutable': True})

    edit_url = _edit_page_url(part_id, part_revision_id)
    if request.method == 'POST':
        if _refuse_under_review(request, part_revision):
            return HttpResponseRedirect(edit_url)
        before = revision_values(part_revision)
        part_revision_form = PartRevisionForm(request.POST, instance=part_revision, organization=organization)
        if part_revision_form.is_valid():
            part_revision_form.save()
            log_event('edit_save', organization, user, part)
            if part_revision_form.has_changed():
                record_direct_edit(
                    organization, user, part, ChangeItem.KIND_UPDATE_PART_REVISION,
                    f"Update description and properties of {_revision_label(part_revision)}",
                    part_revision=part_revision, before=before, payload={'fields': part_revision_form.changed_data},
                    result={'part_revision_id': part_revision.id})
            messages.success(request, 'Saved description and properties.')
            return HttpResponseRedirect(edit_url)
    else:
        part_revision_form = PartRevisionForm(instance=part_revision, organization=organization)

    manufacturer_parts = part.manufacturer_parts().order_by('manufacturer_part_number')

    add_subpart_form = AddSubpartForm(initial={'count': 1, }, organization=organization,
                                      part_revision_id=part_revision_id)
    upload_subparts_csv_form = FileForm()

    subparts = part_revision.assembly.subparts.select_related(
        'part_revision__part__number_class', 'part_revision__part__organization').order_by(
        'part_revision__part__number_class__code', 'part_revision__part__number_item',
        'part_revision__part__number_variation')

    references_seen = set()
    duplicate_references = set()
    for sp in subparts:
        check_references_for_duplicates(sp.reference, references_seen, duplicate_references)

    if len(duplicate_references) > 0:
        sorted_duplicate_references = sorted(duplicate_references, key=prep_for_sorting_nicely)
        messages.warning(request, "Warning: The following BOM references are associated with multiple parts: " + str(sorted_duplicate_references))

    change_order = change_orders.change_order_for(part_revision) if change_orders_enabled(organization) else None
    return TemplateResponse(request, 'bom/part-revision-manage-bom.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.DELETE_PART)
@require_POST
def part_delete(request, part_id):
    organization = request.user.bom_profile().organization
    part = get_object_or_404(Part, pk=part_id, organization=organization)
    part.delete()
    return HttpResponseRedirect(reverse('bom:home'))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
def part_image_upload(request, part_id):
    organization = request.user.bom_profile().organization
    part = get_object_or_404(Part, pk=part_id, organization=organization)
    if request.method == 'POST':
        old_name = part.image.name
        form = PartImageForm(request.POST, request.FILES, instance=part)
        if form.is_valid():
            part = form.save()
            # Remove the previous file so replacing a picture doesn't orphan it in storage.
            if old_name and old_name != part.image.name:
                part.image.storage.delete(old_name)
            messages.success(request, "Updated part picture.")
        else:
            messages.error(request, "; ".join(form.errors.get('image', ["Couldn't upload that picture."])))
    return HttpResponseRedirect(reverse('bom:part-info', kwargs={'part_id': part_id}))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
@require_POST
def part_image_delete(request, part_id):
    organization = request.user.bom_profile().organization
    part = get_object_or_404(Part, pk=part_id, organization=organization)
    if part.image:
        # delete() removes the file from storage and clears the field, then persists the row.
        part.image.delete(save=True)
        messages.success(request, "Removed part picture.")
    return HttpResponseRedirect(reverse('bom:part-info', kwargs={'part_id': part_id}))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
def add_subpart(request, part_id, part_revision_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    part_revision = get_object_or_404(PartRevision, pk=part_revision_id, part_id=part_id,
                                      part__organization=organization)
    refusal = _refuse_immutable_edit(request, part_revision)
    if refusal:
        return refusal

    if request.method == 'POST':
        add_subpart_form = AddSubpartForm(request.POST, organization=organization, part_revision_id=part_revision_id)
        if add_subpart_form.is_valid():
            subpart_part = add_subpart_form.subpart_part
            reference = add_subpart_form.cleaned_data['reference']
            subpart = edits.add_subpart(
                organization, user, part_revision, add_subpart_form.cleaned_data['subpart_part_number'],
                add_subpart_form.cleaned_data['count'], reference, add_subpart_form.cleaned_data['do_not_load'])
            if _is_fetch(request):
                return JsonResponse({'row': render_to_string('bom/components/manage-bom-row.html', {
                    'subpart': subpart, 'part': part_revision.part, 'part_revision': part_revision})})

            info_msg = "Added subpart "
            if reference:
                info_msg += ' ' + reference
            info_msg += " {} to part {}".format(subpart_part, part_revision)
            messages.info(request, info_msg)

        elif _is_fetch(request):
            return _form_error_response(add_subpart_form)
        else:
            add_form_error_messages(request, add_subpart_form)

    return HttpResponseRedirect(_edit_page_url(part_id, part_revision_id) + '#bom')


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
@require_POST
def remove_subpart(request, part_id, part_revision_id, subpart_id):
    organization = request.user.bom_profile().organization
    part_revision = get_object_or_404(PartRevision, pk=part_revision_id, part_id=part_id,
                                      part__organization=organization)
    subpart = get_object_or_404(Subpart, pk=subpart_id, assemblies__partrevision=part_revision)
    refusal = _refuse_immutable_edit(request, part_revision, subpart)
    if refusal:
        return refusal
    before = _subpart_values(subpart)
    subpart.delete()
    record_direct_edit(
        organization, request.user, part_revision.part, ChangeItem.KIND_REMOVE_SUBPART,
        f"Remove {before['subpart_part_number']} from {_revision_label(part_revision)}",
        part_revision=part_revision, before=before, payload={'subpart_part_number': before['subpart_part_number'],
                                                             'do_not_load': before['do_not_load']},
        result={'part_revision_id': part_revision.id})
    return HttpResponseRedirect(_edit_page_url(part_id, part_revision_id) + '#bom')


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SCHEMA)
def property_definition_edit(request, property_definition_id=None):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    if property_definition_id:
        property_definition = get_object_or_404(PartRevisionPropertyDefinition, pk=property_definition_id)
        if property_definition.organization != organization:
            messages.error(request, "Can't access a property definition that is not yours!")
            return HttpResponseRedirect(reverse('bom:settings', kwargs={'tab_anchor': 'indabom'}))
        title = f'Edit Property Definition {property_definition.name}'
    else:
        property_definition = None
        title = 'Add Property Definition'
    next_url = reverse('bom:settings', kwargs={'tab_anchor': 'indabom'})

    if request.method == 'POST':
        form = PartRevisionPropertyDefinitionForm(request.POST, instance=property_definition, organization=organization)
        if form.is_valid():
            property_definition = form.save(commit=False)
            property_definition.organization = organization
            property_definition.save()
            return HttpResponseRedirect(next_url)
    else:
        form = PartRevisionPropertyDefinitionForm(instance=property_definition, organization=organization)

    return TemplateResponse(request, 'bom/bom-form.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SCHEMA)
@require_POST
def property_definition_delete(request, property_definition_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization
    property_definition = get_object_or_404(PartRevisionPropertyDefinition, pk=property_definition_id)
    if property_definition.organization != organization:
        messages.error(request, "Can't delete a property definition that is not yours!")
    else:
        property_definition.delete()
    return HttpResponseRedirect(reverse('bom:settings', kwargs={'tab_anchor': 'indabom'}))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SCHEMA)
def quantity_of_measure_edit(request, quantity_of_measure_id=None):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    if quantity_of_measure_id:
        quantity_of_measure = get_object_or_404(QuantityOfMeasure, pk=quantity_of_measure_id)
        if quantity_of_measure.organization != organization:
            messages.error(request, "Can't access a quantity of measure that is not yours!")
            return HttpResponseRedirect(reverse('bom:settings', kwargs={'tab_anchor': 'indabom'}))
        title = f'Edit Quantity of Measure {quantity_of_measure.name}'
    else:
        quantity_of_measure = None
        title = 'Add Quantity of Measure'

    if request.method == 'POST':
        form = QuantityOfMeasureForm(request.POST, instance=quantity_of_measure, organization=organization)
        unit_formset = UnitDefinitionFormSet(
            request.POST,
            queryset=quantity_of_measure.units.all() if quantity_of_measure else UnitDefinition.objects.none(),
            form_kwargs={'organization': organization},
            prefix='units'
        )

        if form.is_valid() and unit_formset.is_valid():
            quantity_of_measure = form.save()
            units = unit_formset.save(commit=False)
            base_multipliers = [float(unit.base_multiplier) for unit in units]
            if 1.0 not in base_multipliers:
                messages.error(request, "Must have a base multiplier of 1.0 for at least 1 unit.")
                return TemplateResponse(request, 'bom/edit-quantity-of-measure.html', locals())

            for unit in units:
                unit.organization = organization
                unit.quantity_of_measure = quantity_of_measure
                unit.save()
            for obj in unit_formset.deleted_objects:
                obj.delete()
            return HttpResponseRedirect(reverse('bom:settings', kwargs={'tab_anchor': 'indabom'}))
        else:
            if not form.is_valid():
                add_form_error_messages(request, form)
            if not unit_formset.is_valid():
                add_form_error_messages(request, unit_formset)
    else:
        form = QuantityOfMeasureForm(instance=quantity_of_measure, organization=organization)
        unit_formset = UnitDefinitionFormSet(
            queryset=quantity_of_measure.units.all() if quantity_of_measure else UnitDefinition.objects.none(),
            form_kwargs={'organization': organization},
            prefix='units'
        )

    return TemplateResponse(request, 'bom/edit-quantity-of-measure.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SCHEMA)
@require_POST
def quantity_of_measure_delete(request, quantity_of_measure_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization
    quantity_of_measure = get_object_or_404(QuantityOfMeasure, pk=quantity_of_measure_id)
    if quantity_of_measure.organization != organization:
        messages.error(request, "Can't delete a quantity of measure that is not yours!")
    else:
        quantity_of_measure.delete()
    return HttpResponseRedirect(reverse('bom:settings', kwargs={'tab_anchor': 'indabom'}))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SCHEMA)
@require_POST
def part_class_create_starter(request):
    organization = request.user.bom_profile().organization
    created = organization.create_starter_part_classes()
    if created:
        messages.info(request, f"Added {len(created)} starter part classes. You can rename or remove them in Settings.")
    else:
        messages.info(request, "Your organization already has the starter part classes.")
    return HttpResponseRedirect(request.META.get('HTTP_REFERER', reverse('bom:home')))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SCHEMA)
def part_class_edit(request, part_class_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    part_class = get_object_or_404(PartClass, pk=part_class_id, organization=organization)
    title = 'Edit Part Class {}'.format(part_class.__str__())

    if request.method == 'POST':
        part_class_form = PartClassForm(request.POST, instance=part_class, organization=organization)
        property_definitions_formset = PartRevisionPropertyDefinitionFormSet(
            request.POST,
            form_kwargs={'organization': organization},
            prefix='prop-def'
        )

        if part_class_form.is_valid() and property_definitions_formset.is_valid():
            part_class = part_class_form.save()

            # Clear current associations and re-add from formset
            part_class.property_definitions.clear()
            for form in property_definitions_formset:
                if form.cleaned_data and not form.cleaned_data.get('DELETE'):
                    definition = form.cleaned_data.get('property_definition')
                    if definition:
                        part_class.property_definitions.add(definition)

            return HttpResponseRedirect(reverse('bom:settings', kwargs={'tab_anchor': 'indabom'}))

        else:
            if not part_class_form.is_valid():
                add_form_error_messages(request, part_class_form)
            if not property_definitions_formset.is_valid():
                add_form_error_messages(request, property_definitions_formset)
            return TemplateResponse(request, 'bom/edit-part-class.html', locals())

    else:
        part_class_form = PartClassForm(instance=part_class, organization=organization)
        initial = [{'property_definition': pd} for pd in part_class.property_definitions.all().order_by('name')]
        property_definitions_formset = PartRevisionPropertyDefinitionFormSet(
            initial=initial,
            form_kwargs={'organization': organization},
            prefix='prop-def',
        )

    return TemplateResponse(request, 'bom/edit-part-class.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
def edit_subpart(request, part_id, part_revision_id, subpart_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization
    action = reverse('bom:part-edit-subpart', kwargs={'part_id': part_id, 'subpart_id': subpart_id, 'part_revision_id': part_revision_id})

    part = get_object_or_404(Part, pk=part_id, organization=organization)
    part_revision = get_object_or_404(PartRevision, pk=part_revision_id, part=part)
    subpart = get_object_or_404(Subpart, pk=subpart_id, assemblies__partrevision=part_revision)
    refusal = _refuse_immutable_edit(request, part_revision, subpart)
    if refusal:
        return refusal
    title = f'Edit subpart {subpart.part_revision.part.full_part_number()}'
    before = _subpart_values(subpart)
    next_url = _edit_page_url(part_id, part_revision_id) + '#bom'

    if request.method == 'POST':
        form = SubpartForm(request.POST, instance=subpart, organization=organization, part_id=subpart.part_revision.part.id)
        if form.is_valid():
            form.save()
            record_direct_edit(
                organization, user, part, ChangeItem.KIND_UPDATE_SUBPART,
                f"Update {before['subpart_part_number']} in {_revision_label(part_revision)}",
                part_revision=part_revision, before=before,
                payload={'subpart_part_number': before['subpart_part_number'], 'count': form.cleaned_data['count'],
                         'reference': form.cleaned_data['reference'],
                         'do_not_load': form.cleaned_data['do_not_load']},
                result={'part_revision_id': part_revision.id, 'subpart_id': subpart.id})
            return JsonResponse({}) if _is_fetch(request) else HttpResponseRedirect(next_url)
        elif _is_fetch(request):
            return _form_error_response(form)
        else:
            return TemplateResponse(request, 'bom/bom-form.html', locals())

    else:
        form = SubpartForm(instance=subpart, organization=organization, part_id=subpart.part_revision.part.id)

    return TemplateResponse(request, 'bom/bom-form.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
@require_POST
def remove_all_subparts(request, part_id, part_revision_id):
    organization = request.user.bom_profile().organization
    part_revision = get_object_or_404(PartRevision, pk=part_revision_id, part_id=part_id,
                                      part__organization=organization)
    refusal = _refuse_immutable_edit(request, part_revision)
    if refusal:
        return refusal
    lines = [_subpart_values(line) for line in part_revision.assembly.subparts.select_related('part_revision__part')]
    part_revision.assembly.subparts.all().delete()
    if lines:
        record_direct_edit(
            organization, request.user, part_revision.part, ChangeItem.KIND_REMOVE_SUBPART,
            f"Remove all {len(lines)} lines from {_revision_label(part_revision)}", part_revision=part_revision,
            before={'lines': lines}, payload={'all': True}, result={'part_revision_id': part_revision.id})
    return HttpResponseRedirect(_edit_page_url(part_id, part_revision_id) + '#bom')


def _save_seller_part(request, organization, form, manufacturer_part, before=None):
    part = manufacturer_part.part
    saved = form.save()
    verb = 'Update' if before else 'Add'
    record_direct_edit(
        organization, request.user, part,
        ChangeItem.KIND_UPDATE_SELLER_PART if before else ChangeItem.KIND_ADD_SELLER_PART,
        f"{verb} {saved.seller.name} price on {manufacturer_part.manufacturer_part_number} of "
        f"{part.full_part_number()}",
        before=before, payload=_seller_part_values(saved), result={'seller_part_id': saved.id})


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SOURCING)
def seller_part_add(request, manufacturer_part_id):
    organization = request.user.bom_profile().organization
    mp = get_object_or_404(ManufacturerPart, pk=manufacturer_part_id, part__organization=organization)

    instance = SellerPart(manufacturer_part=mp)
    next_url = reverse('bom:part-info', kwargs={'part_id': mp.part.id}) + '?tab_anchor=sourcing'

    if request.method == 'POST':
        form = SellerPartForm(request.POST, instance=instance, organization=organization)
        if form.is_valid():
            form.save()
            return HttpResponseRedirect(next_url)
    else:
        form = SellerPartForm(instance=instance, organization=organization)

    title = f"Add Vendor Part for {mp.manufacturer_part_number}"
    create_new_url = reverse('bom:seller-create') + f"?next={request.path}"
    create_new_label = "Vendor"
    return TemplateResponse(request, 'bom/bom-form.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SOURCING)
def manufacturer_part_manage(request, part_id=None, manufacturer_part_id=None):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    if manufacturer_part_id:
        instance = get_object_or_404(ManufacturerPart.objects.filter(part__organization=organization),
                                     pk=manufacturer_part_id)
        part = instance.part
        before = _manufacturer_part_values(instance)
        title = f"Edit Manufacturer Part for {part.full_part_number()}"
    else:
        part = get_object_or_404(Part.objects.filter(organization=organization), pk=part_id)
        instance = ManufacturerPart(part=part)
        before = None
        title = f"Add Manufacturer Part to {part.full_part_number()}"

    refusal = _refuse_locked_manufacturer_parts(request, part)
    if refusal:
        return refusal
    next_url = _next_url_or(request, reverse('bom:part-info', kwargs={'part_id': part.id}) + '?tab_anchor=sourcing')

    if request.method == 'POST':
        form = ManufacturerPartForm(request.POST, instance=instance, organization=organization)
        if form.is_valid():
            obj = form.save()
            if part.primary_manufacturer_part is None:
                part.primary_manufacturer_part = obj
                part.save()
            record_direct_edit(
                organization, user, part,
                ChangeItem.KIND_UPDATE_MANUFACTURER_PART if before else ChangeItem.KIND_ADD_MANUFACTURER_PART,
                f"{'Update' if before else 'Add'} manufacturer part {obj.manufacturer} "
                f"{obj.manufacturer_part_number} of {part.full_part_number()}",
                before=before, payload=_manufacturer_part_values(obj),
                result={'part_id': part.id, 'manufacturer_part_id': obj.id})
            messages.success(request, "Manufacturer part saved.")
            return HttpResponseRedirect(next_url)
        else:
            messages.error(request, "Error saving manufacturer part.")
    else:
        form = ManufacturerPartForm(instance=instance, organization=organization)

    create_new_url = reverse('bom:manufacturer-create') + f"?next={request.path}"
    create_new_label = "Manufacturer"

    return TemplateResponse(request, 'bom/bom-form.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SOURCING)
@require_POST
def manufacturer_part_delete(request, manufacturer_part_id):
    organization = request.user.bom_profile().organization
    manufacturer_part = get_object_or_404(ManufacturerPart, pk=manufacturer_part_id,
                                          part__organization=organization)
    part = manufacturer_part.part
    refusal = _refuse_locked_manufacturer_parts(request, part)
    if refusal:
        return refusal
    before = _manufacturer_part_values(manufacturer_part)
    manufacturer_part.delete()
    record_direct_edit(
        organization, request.user, part, ChangeItem.KIND_DELETE_MANUFACTURER_PART,
        f"Delete manufacturer part {before['manufacturer_part_number']} of {part.full_part_number()}",
        before=before, payload={'manufacturer_part_id': manufacturer_part_id}, result={'part_id': part.id})
    return HttpResponseRedirect(_next_url_or(
        request, reverse('bom:part-info', kwargs={'part_id': part.id}) + '?tab_anchor=sourcing'))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SOURCING)
@require_POST
def manufacturer_part_make_primary(request, manufacturer_part_id):
    organization = request.user.bom_profile().organization
    manufacturer_part = get_object_or_404(ManufacturerPart.objects.filter(part__organization=organization),
                                          pk=manufacturer_part_id)
    part = manufacturer_part.part
    refusal = _refuse_locked_manufacturer_parts(request, part)
    if refusal:
        return refusal
    if part.primary_manufacturer_part_id != manufacturer_part.id:
        before = {'primary_manufacturer_part_id': part.primary_manufacturer_part_id}
        part.primary_manufacturer_part = manufacturer_part
        part.save()
        record_direct_edit(
            organization, request.user, part, ChangeItem.KIND_UPDATE_PART,
            f"Make {manufacturer_part.manufacturer} {manufacturer_part.manufacturer_part_number} the primary "
            f"manufacturer part of {part.full_part_number()}",
            before=before, payload={'primary_manufacturer_part_id': manufacturer_part.id},
            result={'part_id': part.id})
        messages.success(request, f'{manufacturer_part.manufacturer_part_number} is now the primary manufacturer part.')
    return HttpResponseRedirect(_next_url_or(
        request, reverse('bom:part-info', kwargs={'part_id': part.id}) + '?tab_anchor=sourcing'))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SOURCING)
def seller_part_manage(request, manufacturer_part_id=None, seller_part_id=None):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    if seller_part_id:
        instance = get_object_or_404(SellerPart.objects.filter(seller__organization=organization), pk=seller_part_id)
        mp = instance.manufacturer_part
        title = f"Edit Vendor Sourcing"
    else:
        mp = get_object_or_404(ManufacturerPart.objects.filter(part__organization=organization),
                               pk=manufacturer_part_id)
        instance = SellerPart(manufacturer_part=mp)
        title = f"Add Vendor for {mp.manufacturer_part_number}"
    before = _seller_part_values(instance) if instance.pk else None
    next_url = reverse('bom:part-info', kwargs={'part_id': mp.part.id}) + '?tab_anchor=sourcing'

    if request.method == 'POST':
        form = SellerPartForm(request.POST, instance=instance, organization=organization)
        if form.is_valid():
            _save_seller_part(request, organization, form, mp, before)
            messages.success(request, "Vendor sourcing updated.")
            return HttpResponseRedirect(next_url)
    else:
        form = SellerPartForm(instance=instance, organization=organization)

    # Escape hatch for missing Vendor
    create_new_url = reverse('bom:seller-create') + f"?next={request.path}"
    create_new_label = "Vendor"

    return TemplateResponse(request, 'bom/bom-form.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.MANAGE_SOURCING)
@require_POST
def seller_part_delete(request, seller_part_id):
    organization = request.user.bom_profile().organization
    sp = get_object_or_404(SellerPart, pk=seller_part_id, manufacturer_part__part__organization=organization)
    part = sp.manufacturer_part.part
    before = _seller_part_values(sp)
    summary = (f"Delete {sp.seller.name} price on {sp.manufacturer_part.manufacturer_part_number} of "
               f"{part.full_part_number()}")
    sp.delete()
    record_direct_edit(organization, request.user, part,
                       ChangeItem.KIND_DELETE_SELLER_PART, summary, before=before,
                       payload={'seller_part_id': seller_part_id}, result={'part_id': part.id})
    return HttpResponseRedirect(reverse('bom:part-info', kwargs={'part_id': part.id}) + '?tab_anchor=sourcing')


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.RELEASE_REVISION)
def part_revision_release(request, part_id, part_revision_id):
    organization = request.user.bom_profile().organization
    part_revision = get_object_or_404(PartRevision.objects.select_related('part'), pk=part_revision_id,
                                      part_id=part_id, part__organization=organization)
    revision_url = reverse('bom:part-info-history', kwargs={'part_id': part_id, 'part_revision_id': part_revision_id})

    if request.method == 'POST':
        try:
            cascade_parent_ids = [int(value) for value in request.POST.getlist('cascade_parent_id')]
            note = request.POST.get('note', '').strip()
            if request.POST.get('action') == 'add_to_change_order':
                change = _add_to_change_order(request, organization, part_revision, note)
                messages.success(request, f'Added {_revision_label(part_revision)} to change order #{change.number}.')
                return HttpResponseRedirect(reverse('bom:change-review', kwargs={'number': change.number}))
            release_revision(part_revision, request.user, note, cascade_parent_ids,
                             override_approval='override' in request.POST)
        except ServiceError as error:
            messages.error(request, str(error))
            return HttpResponseRedirect(request.path_info)
        except ValueError:
            messages.error(request, 'Select valid assemblies.')
            return HttpResponseRedirect(request.path_info)
        messages.success(request, f'Released {part_revision.part.full_part_number()} rev {part_revision.revision}.')
        return HttpResponseRedirect(revision_url)

    review_enabled = change_orders_enabled(organization)
    change_order = change_orders.change_order_for(part_revision) if review_enabled else None
    if change_order is not None:
        messages.info(request, f'{_revision_label(part_revision)} is in change order #{change_order.number}; '
                               f'approve that to release it.')
        return HttpResponseRedirect(reverse('bom:change-review', kwargs={'number': change_order.number}))

    if part_revision.configuration not in (constants.CONFIGURATION_TYPE_DRAFT, constants.CONFIGURATION_TYPE_IN_REVIEW):
        messages.error(request, f'{part_revision} is {part_revision.get_configuration_display()}; '
                                f'only a Draft or In Review revision can be released.')
        return HttpResponseRedirect(revision_url)

    part = part_revision.part
    preview = release_preview(part_revision)
    draft_subparts = part_revision.assembly.subparts.filter(
        part_revision__configuration=constants.CONFIGURATION_TYPE_DRAFT).select_related('part_revision__part')
    diff_items = _numbered([
        _preview_item(entry['label'], entry['summary'], before=entry['before'], after=entry['after'])
        for entry in preview['diff']])
    title = f'Release {part.full_part_number()} rev {part_revision.revision} {part_revision.synopsis()}'
    profile = request.user.bom_profile()
    approval_required = release_approval_required(organization)
    return TemplateResponse(request, 'bom/part-revision-release.html', {
        'title': title, 'profile': profile, 'organization': organization, 'part': part,
        'part_revision': part_revision, 'preview': preview, 'items': diff_items, 'draft_subparts': draft_subparts,
        'revision_url': revision_url, 'approval_required': approval_required,
        'can_add_to_change_order': review_enabled,
        'editable_change_orders': _editable_change_orders(organization) if review_enabled else [],
        'can_release': not approval_required, 'can_override': approval_required and profile.role == constants.ROLE_TYPE_ADMIN})


def _editable_change_orders(organization):
    """Change orders a revision can still be added to. One that lists edits and holds no revisions is a change from
    before change orders."""
    return Change.objects.filter(
        Q(revisions__isnull=False) | Q(items__isnull=True), organization=organization,
        status__in=Change.EDITABLE_STATUSES, is_direct_edit=False).distinct()


def _add_to_change_order(request, organization, part_revision, note):
    """Put the revision into the change order chosen on the release page, or into a new draft one."""
    number = request.POST.get('change_order')
    if not number:
        return change_orders.create_change_order(
            organization, request.user, f'Release {_revision_label(part_revision)}', note, [part_revision])
    change = _editable_change_orders(organization).filter(number=number).first() if number.isdigit() else None
    if change is None:
        raise ServiceError(f'Change order #{number} is not open for adding revisions.')
    change_orders.add_revision(change, request.user, part_revision)
    return change


def _refuse_under_review(request, part_revision):
    """An error message when the revision is locked by a change order that is being reviewed."""
    change_order = change_orders.change_order_for(part_revision)
    if change_order is None or change_order.status != Change.STATUS_OPEN:
        return False
    messages.error(request, f'{_revision_label(part_revision)} is under review in change order '
                            f'#{change_order.number}. Reject or withdraw that to change it.')
    return True


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
@require_POST
def part_revision_draft(request, part_id, part_revision_id):
    user = request.user
    organization = request.user.bom_profile().organization
    part_revision = get_object_or_404(PartRevision, pk=part_revision_id, part_id=part_id,
                                      part__organization=organization)
    if not _refuse_under_review(request, part_revision):
        part_revision.configuration = constants.CONFIGURATION_TYPE_DRAFT
        try:
            part_revision.save(user=user)
            messages.success(request, "Part revision reverted to Draft.")
        except ValidationError as e:
            messages.error(request, e.message)
    return HttpResponseRedirect(reverse('bom:part-info-history', kwargs={'part_id': part_id, 'part_revision_id': part_revision_id}))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.OBSOLETE_REVISION)
@require_POST
def part_revision_obsolete(request, part_id, part_revision_id):
    organization = request.user.bom_profile().organization
    part_revision = get_object_or_404(PartRevision, pk=part_revision_id, part_id=part_id,
                                      part__organization=organization)

    if not request.user.has_perm(BomPerms.OBSOLETE_REVISION, part_revision):
        messages.error(request, 'Part is immutable. You do not have permission to perform this action.')
        return HttpResponseRedirect(
            reverse('bom:part-info-history', kwargs={'part_id': part_id, 'part_revision_id': part_revision.id}))

    part_revision.configuration = constants.CONFIGURATION_TYPE_OBSOLETE
    try:
        part_revision.save(user=request.user)
        messages.warning(request, f"{part_revision} is now Obsolete.")
    except ValidationError as e:
        messages.error(request, e.message)
    return HttpResponseRedirect(
        reverse('bom:part-info-history', kwargs={'part_id': part_id, 'part_revision_id': part_revision_id}))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
@require_POST
def part_revision_revise(request, part_id, part_revision_id):
    organization = request.user.bom_profile().organization
    part_revision = get_object_or_404(PartRevision, pk=part_revision_id, part_id=part_id,
                                      part__organization=organization)
    try:
        new_revision = revise_revision(part_revision, request.user)
    except ServiceError as error:
        newer_draft = newer_draft_revision(part_revision)
        if newer_draft is None:
            messages.error(request, str(error))
        else:
            messages.error(request, format_html('{} <a href="{}">Open it</a> to keep editing.', str(error), reverse(
                'bom:part-info-history', kwargs={'part_id': part_id, 'part_revision_id': newer_draft.id})))
        return HttpResponseRedirect(reverse('bom:part-info-history', kwargs={
            'part_id': part_id, 'part_revision_id': part_revision_id}))
    messages.success(request, f'Created Draft rev {new_revision.revision}.')
    return HttpResponseRedirect(_edit_page_url(part_id, new_revision.id))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
def part_revision_new(request, part_id):
    user = request.user
    profile = user.bom_profile()
    organization = profile.organization

    part = get_object_or_404(Part, pk=part_id, organization=organization)
    title = 'New Revision for {}'.format(part.full_part_number())
    action = reverse('bom:part-revision-new', kwargs={'part_id': part_id})

    latest_revision = part.latest()
    next_revision_number = latest_revision.next_revision() if latest_revision else None

    all_part_revisions = part.revisions()
    all_used_part_revisions = PartRevision.objects.filter(part=part)
    used_in_subparts = Subpart.objects.filter(part_revision__in=all_used_part_revisions)
    used_in_assembly_ids = AssemblySubparts.objects.filter(subpart__in=used_in_subparts).values_list('assembly', flat=True)
    all_used_in_prs = PartRevision.objects.filter(assembly__in=used_in_assembly_ids, part__organization=organization)
    used_part_revisions = all_used_in_prs.filter(configuration=constants.CONFIGURATION_TYPE_DRAFT)

    if request.method == 'POST':
        part_revision_new_form = PartRevisionNewForm(request.POST, part=part, revision=next_revision_number,
                                                     assembly=latest_revision.assembly, organization=organization)
        if part_revision_new_form.is_valid():
            new_part_revision = part_revision_new_form.save()

            revisions_to_roll = request.POST.getlist('roll')
            # TODO: could optimize this, but probably shouldn't get too crazy so may be fine...
            for used_part_revision in used_part_revisions.filter(id__in=revisions_to_roll):
                subparts = used_part_revision.assembly.subparts \
                    .filter(part_revision__in=all_part_revisions)
                subparts.update(part_revision=new_part_revision)

            if part_revision_new_form.cleaned_data['copy_assembly']:
                old_subparts = latest_revision.assembly.subparts.all() if latest_revision.assembly is not None else None
                new_assembly = latest_revision.assembly if latest_revision.assembly is not None else Assembly()
                new_assembly.pk = None
                new_assembly.save()

                part_revision_new_form.cleaned_data['assembly'] = new_assembly

                new_part_revision.assembly = new_assembly
                new_part_revision.save()
                for sp in old_subparts:
                    new_sp = sp
                    new_sp.pk = None
                    new_sp.save()
                    AssemblySubparts.objects.create(assembly=new_assembly, subpart=new_sp)
            record_direct_edit(
                organization, user, part, ChangeItem.KIND_CREATE_PART_REVISION,
                f"Create {_revision_label(new_part_revision)}", part_revision=new_part_revision,
                payload={'revision': new_part_revision.revision,
                         'copy_assembly': part_revision_new_form.cleaned_data['copy_assembly']},
                result={'part_revision_id': new_part_revision.id})
            return HttpResponseRedirect(reverse('bom:part-info', kwargs={'part_id': part_id}))

    else:
        if latest_revision:
            messages.info(request, 'New revision automatically incremented to `{}` from your last revision `{}`.'.format(next_revision_number, latest_revision.revision))
            latest_revision.revision = next_revision_number  # use updated object to populate form but don't save changes
            part_revision_new_form = PartRevisionNewForm(instance=latest_revision, organization=organization)
        else:
            part_revision_new_form = PartRevisionNewForm(organization=organization)

    return TemplateResponse(request, 'bom/part-revision-new.html', locals())


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.EDIT_PART)
def part_revision_edit(request, part_id, part_revision_id):
    return HttpResponseRedirect(_edit_page_url(part_id, part_revision_id))


@login_required(login_url=BOM_LOGIN_URL)
@bom_permission_required(BomPerms.DELETE_PART)
@require_POST
def part_revision_delete(request, part_id, part_revision_id):
    organization = request.user.bom_profile().organization
    part_revision = get_object_or_404(PartRevision, pk=part_revision_id, part_id=part_id,
                                      part__organization=organization)
    part = part_revision.part
    part_revision.delete()

    if part.revisions().count() == 0:
        part.delete()
        messages.info(request, 'Deleted {}.'.format(part.full_part_number()))
        return HttpResponseRedirect(reverse('bom:home'))

    messages.info(request, 'Deleted {} Rev {}.'.format(part.full_part_number(), part_revision.revision))

    return HttpResponseRedirect(reverse('bom:part-info', kwargs={'part_id': part.id}))


class HelpAI(TemplateView):
    name = 'help-ai'
    template_name = 'bom/help-ai.html'
    extra_context = {'title': 'Connect an AI assistant'}

    def get_context_data(self, *args, **kwargs):
        context = super().get_context_data(**kwargs)
        context['oauth_enabled'] = bool(settings.BOM_CONFIG.get('mcp_oauth_issuer_url'))
        context['mcp_url'] = mcp_url()
        context['install_links'] = editor_install_links(context['mcp_url'])
        return context


def mcp_url():
    configured = settings.BOM_CONFIG.get('mcp_resource_url')
    if configured:
        return configured
    site_url = settings.BOM_CONFIG.get('site_url', '').rstrip('/')
    return f'{site_url}/mcp' if site_url else 'https://your-server/mcp'


def editor_install_links(server_url):
    """One-click install links in the formats Grok Build (formerly Cursor, whose link format it kept) and VS Code
    document for remote MCP servers."""
    cursor_config = base64.b64encode(dumps({'url': server_url}).encode()).decode()
    return {
        'cursor': f'cursor://anysphere.cursor-deeplink/mcp/install?name=indabom&config={quote(cursor_config)}',
        'vscode': f"vscode:mcp/install?{quote(dumps({'name': 'indabom', 'type': 'http', 'url': server_url}))}",
    }


class Help(TemplateView):
    name = 'help'
    template_name = f'bom/{name}.html'
    extra_context = {'title': 'IndaBOM Guide'}

    def get_context_data(self, *args, **kwargs):
        context = super(Help, self).get_context_data(**kwargs)
        context['name'] = self.name
        return context