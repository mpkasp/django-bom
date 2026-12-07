from django.conf import settings
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from django.views.generic import TemplateView

from bom.third_party_apis import google_drive
from bom.views import changes as change_views, json_views, views

BOM_CONFIG = getattr(settings, 'BOM_CONFIG', {})
standalone_mode = BOM_CONFIG.get('standalone_mode', True)
bom_patterns = [
    # BOM urls
    path('', views.home, name='home'),
    # path('bom/', views.home, name='home'),
    path('create-organization/', views.organization_create, name='organization-create'),
    path('help/', views.Help.as_view(), name=views.Help.name),
    path('help/ai/', views.HelpAI.as_view(), name=views.HelpAI.name),
    path('search-help/', views.search_help, name='search-help'),
    path('bom-signup/', views.bom_signup, name='bom-signup'),
    path('settings/', views.bom_settings, name='settings'),
    path('settings/<str:tab_anchor>/', views.bom_settings, name='settings'),

    path('manufacturers/', views.manufacturers, name='manufacturers'),
    path('manufacturer/create/', views.manufacturer_manage, name='manufacturer-create'),
    path('manufacturer/<int:manufacturer_id>/', views.manufacturer_info, name='manufacturer-info'),
    path('manufacturer/<int:manufacturer_id>/edit/', views.manufacturer_manage, name='manufacturer-edit'),
    path('manufacturer/<int:manufacturer_id>/delete/', views.manufacturer_delete, name='manufacturer-delete'),

    path('vendors/', views.sellers, name='sellers'),
    path('vendor/create/', views.seller_manage, name='seller-create'),
    path('vendor/<int:seller_id>/', views.seller_info, name='seller-info'),
    path('vendor/<int:seller_id>/edit/', views.seller_manage, name='seller-edit'),
    path('vendor/<int:seller_id>/delete/', views.seller_delete, name='seller-delete'),

    path('part/<int:part_id>/manufacturer-part/add/', views.manufacturer_part_manage, name='part-add-manufacturer-part'),
    path('manufacturer-part/<int:manufacturer_part_id>/edit/', views.manufacturer_part_manage, name='manufacturer-part-edit'),
    path('manufacturer-part/<int:manufacturer_part_id>/delete/', views.manufacturer_part_delete, name='manufacturer-part-delete'),
    path('manufacturer-part/<int:manufacturer_part_id>/make-primary/', views.manufacturer_part_make_primary, name='manufacturer-part-make-primary'),

    path('manufacturer-part/<int:manufacturer_part_id>/vendor-part/add/', views.seller_part_manage, name='manufacturer-part-add-sellerpart'),
    path('vendor-part/<int:seller_part_id>/edit/', views.seller_part_manage, name='seller-part-edit'),
    path('vendor-part/<int:seller_part_id>/delete/', views.seller_part_delete, name='seller-part-delete'),

    path('export/', views.export_part_list, name='export-part-list'),
    path('export/vendor-prices/', views.export_vendor_prices, name='export-vendor-prices'),
    path('user-meta/<int:user_meta_id>/edit/', views.user_meta_edit, name='user-meta-edit'),
    path('organization/invite/<str:token>/', views.organization_invite, name='organization-invite'),
    path('email/confirm/<str:token>/', views.confirm_email_address, name='confirm-email'),
    path('part-class/<int:part_class_id>/edit/', views.part_class_edit, name='part-class-edit'),
    path('part-class/create-starter/', views.part_class_create_starter, name='part-class-create-starter'),
    path('property-definition/add/', views.property_definition_edit, name='property-definition-add'),
    path('property-definition/<int:property_definition_id>/edit/', views.property_definition_edit, name='property-definition-edit'),
    path('property-definition/<int:property_definition_id>/delete/', views.property_definition_delete, name='property-definition-delete'),
    path('quantity-of-measure/add/', views.quantity_of_measure_edit, name='quantity-of-measure-add'),
    path('quantity-of-measure/<int:quantity_of_measure_id>/edit/', views.quantity_of_measure_edit, name='quantity-of-measure-edit'),
    path('quantity-of-measure/<int:quantity_of_measure_id>/delete/', views.quantity_of_measure_delete, name='quantity-of-measure-delete'),
    path('changes/', change_views.change_list, name='change-list'),
    path('changes/new/', change_views.change_new, name='change-new'),
    path('changes/parts/search/', change_views.change_part_search, name='change-part-search'),
    path('changes/<int:number>/', change_views.change_review, name='change-review'),
    path('changes/<int:number>/submit/', change_views.change_submit, name='change-submit'),
    path('changes/<int:number>/apply/', change_views.change_apply, name='change-apply'),
    path('changes/<int:number>/reject/', change_views.change_reject, name='change-reject'),
    path('changes/<int:number>/withdraw/', change_views.change_withdraw, name='change-withdraw'),
    path('changes/<int:number>/cascade/', change_views.change_cascade, name='change-cascade'),
    path('changes/<int:number>/parts/add/', change_views.change_part_add, name='change-part-add'),
    path('changes/<int:number>/revisions/<int:part_revision_id>/remove/', change_views.change_revision_remove,
         name='change-revision-remove'),
    path('create-part/', views.create_part, name='create-part'),
    path('import/', views.import_data, name='import'),
    path('import/confirm/', views.import_confirm, name='import-confirm'),
    path('import/template/prices/', views.import_template_prices, name='import-template-prices'),
    path('upload-parts-template/', views.upload_parts_template, name='upload-parts-template'),
    # Former per-type upload pages; kept so bookmarks and in-flight uploads still work.
    path('upload-parts/', views.import_redirect, name='upload-parts', kwargs={'kind': 'parts'}),
    path('upload-bom/', views.import_redirect, name='upload-bom', kwargs={'kind': 'bom'}),
    path('upload-parts-help/', views.import_redirect, name='upload-parts-help', kwargs={'anchor': '#parts-columns'}),
    path('part/<int:part_id>/', views.part_info, name='part-info'),
    path('part/<int:part_id>/export/', views.part_export_bom, name='part-export-bom'),
    path('part/<int:part_id>/export-sourcing/', views.part_export_bom, name='part-export-bom-sourcing', kwargs={'sourcing': True}),
    path('part/<int:part_id>/export-sourcing-detailed/', views.part_export_bom, name='part-export-bom-sourcing-detailed', kwargs={'sourcing_detailed': True}),
    path('part/<int:part_id>/upload/', views.part_upload_bom, name='part-upload-bom'),
    path('part/<int:part_id>/edit/', views.part_edit, name='part-edit'),
    path('part/<int:part_id>/delete/', views.part_delete, name='part-delete'),
    path('part/<int:part_id>/image/upload/', views.part_image_upload, name='part-image-upload'),
    path('part/<int:part_id>/image/delete/', views.part_image_delete, name='part-image-delete'),
    path('part/<int:part_id>/rev/new/', views.part_revision_new, name='part-revision-new'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/', views.part_info, name='part-info-history'),
    path('part/<int:part_id>/diff/<int:revision_a_id>/<int:revision_b_id>/', views.part_diff, name='part-diff'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/edit/', views.part_revision_edit, name='part-revision-edit'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/delete/', views.part_revision_delete, name='part-revision-delete'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/revise/', views.part_revision_revise, name='part-revision-revise'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/release/', views.part_revision_release, name='part-revision-release'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/obsolete/', views.part_revision_obsolete, name='part-revision-obsolete'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/draft/', views.part_revision_draft, name='part-revision-draft'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/remove-all-subparts/', views.remove_all_subparts, name='part-remove-all-subparts'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/edit-subpart/<int:subpart_id>', views.edit_subpart, name='part-edit-subpart'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/remove-subpart/<int:subpart_id>/', views.remove_subpart, name='part-remove-subpart'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/manage-bom/', views.manage_bom, name='part-edit-revision'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/manage-bom/', views.manage_bom, name='part-manage-bom'),
    path('part/<int:part_id>/rev/<int:part_revision_id>/add-subpart/', views.add_subpart, name='part-add-subpart'),

    path('part-rev/<int:part_revision_id>/export/', views.part_export_bom, name='part-revision-export-bom'),
    path('part-rev/<int:part_revision_id>/export-sourcing/', views.part_export_bom, name='part-revision-export-bom-sourcing', kwargs={'sourcing': True}),
    path('part-rev/<int:part_revision_id>/export-sourcing-detailed/', views.part_export_bom, name='part-revision-export-bom-sourcing-detailed', kwargs={'sourcing_detailed': True}),
    path('part-rev/<int:part_revision_id>/export-flat/', views.part_export_bom, name='part-revision-export-bom-flat', kwargs={'flat': True}),
    path('part-rev/<int:part_revision_id>/export-flat-sourcing/', views.part_export_bom, name='part-revision-export-bom-flat-sourcing', kwargs={'flat': True, 'sourcing': True}),
    path('part-rev/<int:part_revision_id>/export-flat-sourcing-detailed/', views.part_export_bom, name='part-revision-export-bom-flat-sourcing-detailed', kwargs={'flat': True, 'sourcing_detailed': True}),
]


google_drive_patterns = [
    path('folder/<int:part_id>/', google_drive.get_or_create_and_open_folder, name='add-folder'),
]

json_patterns = [
    path('sourcing-match-bom/<int:part_revision_id>/', json_views.SourcingMatchBOM.as_view(), name='sourcing-match-bom'),
]

urlpatterns = [
    path('', include((bom_patterns, 'bom'))),
    path('google-drive/', include((google_drive_patterns, 'google-drive'))),
    path('json/', include((json_patterns, 'json'))),
]

if standalone_mode:
    urlpatterns += [
        path('', include('social_django.urls', namespace='social')),
        path('admin/', admin.site.urls),
        path('signup/', views.signup, name='signup'),
        path('login/', auth_views.LoginView.as_view(redirect_authenticated_user=True), name='login'),
        path('logout/', auth_views.LogoutView.as_view(next_page='/'), name='logout'),
        path('account/delete/', TemplateView.as_view(template_name='bom/account-delete.html'), name='account-delete'),
    ]

if 'hijack' in settings.INSTALLED_APPS:
    urlpatterns += [
        path('hijack/', include('hijack.urls')),
    ]

# Serve user-uploaded media (e.g. part images) via runserver in development. In production the
# web server or object storage backend is responsible for MEDIA_URL.
if settings.DEBUG:
    from django.conf.urls.static import static

    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)