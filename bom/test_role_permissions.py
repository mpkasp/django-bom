from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.urls import reverse

from bom import constants
from bom.models import Change, Part, PartClass, PartRevision, PartRevisionPropertyDefinition, QuantityOfMeasure, SellerPart
from bom.services import change_orders
from bom.services.errors import ServiceError
from bom.test_organization_isolation import OrganizationIsolationTestCase, stored_rows


class RolePermissionTestCase(OrganizationIsolationTestCase):
    def setUp(self):
        super().setUp()
        self.part_class = self.own_part.number_class
        self.colleague = User.objects.create_user('colleague', 'colleague@example.com', 'password')
        self.colleague_profile = self.colleague.bom_profile(organization=self.organization)
        self.colleague_profile.role = constants.ROLE_TYPE_ADMIN
        self.colleague_profile.save()

    def settings_actions(self):
        """The Settings and part list posts that only an Admin may send."""
        settings_url = reverse('bom:settings')
        return {
            'edit organization': (settings_url, {
                'submit-edit-organization': '', 'name': 'Renamed', 'currency': 'EUR', 'owner': self.colleague.id}),
            'number length': (settings_url, {
                'submit-number-item-len': '', 'number_class_code_len': 3, 'number_item_len': 9,
                'number_variation_len': 2}),
            'create part class': (settings_url, {'submit-part-class-create': '', 'code': '777', 'name': 'Created'}),
            'upload part classes': (settings_url, {
                'submit-part-class-upload': '',
                'file': SimpleUploadedFile('classes.csv', b'code,name\n778,Uploaded\n', 'text/csv')}),
            'delete part classes': (settings_url, {
                'part-class-action': 'submit-part-class-delete', 'actions': [self.part_class.id]}),
            'remove member': (settings_url, {
                'submit-remove-user': '', f'remove_user_meta_id_{self.colleague_profile.id}': 'on'}),
            'delete parts': (reverse('bom:home'), {'part-action': 'Delete', 'actions': [self.own_part.id]}),
        }

    def admin_pages(self):
        """The pages that need delete, obsolete, schema or member permissions, which only an Admin has."""
        revision = self.revision_kwargs(self.own_part, self.own_revision)
        property_definition = PartRevisionPropertyDefinition.objects.create(
            name='Own', code='own', type=constants.PART_REVISION_PROPERTY_TYPE_STRING, organization=self.organization)
        quantity_of_measure = QuantityOfMeasure.objects.create(name='Own', organization=self.organization)
        return [
            ('part-delete', {'part_id': self.own_part.id}, {}),
            ('part-revision-delete', revision, {}),
            ('part-revision-obsolete', revision, {}),
            ('user-meta-edit', {'user_meta_id': self.colleague_profile.id}, {'role': constants.ROLE_TYPE_VIEWER}),
            ('part-class-edit', {'part_class_id': self.part_class.id}, {
                'code': self.part_class.code, 'name': 'Changed', 'prop-def-TOTAL_FORMS': 0,
                'prop-def-INITIAL_FORMS': 0}),
            ('part-class-create-starter', {}, {}),
            ('property-definition-delete', {'property_definition_id': property_definition.id}, {}),
            ('quantity-of-measure-delete', {'quantity_of_measure_id': quantity_of_measure.id}, {}),
        ]

    def editor_pages(self):
        """The pages that an Editor may use and a Viewer may not."""
        part = {'part_id': self.own_part.id}
        revision = self.revision_kwargs(self.own_part, self.own_revision)
        subpart = self.own_revision.assembly.subparts.first()
        subpart_kwargs = dict(revision, subpart_id=subpart.id)
        seller_part = SellerPart.objects.filter(manufacturer_part__part__organization=self.organization).first()
        manufacturer_part = seller_part.manufacturer_part
        description = {'description': 'Changed', 'revision': '9', 'configuration': 'D'}
        return [
            ('create-part', {}, dict(description, number_class=self.part_class.code)),
            ('part-edit', part, {'number_class': self.part_class.code, 'number_item': '7777', 'number_variation': '77'}),
            ('part-revision-new', part, description),
            ('part-manage-bom', revision, description),
            ('part-add-subpart', revision, {'subpart_part_number': subpart.part_revision.part.full_part_number()}),
            ('part-edit-subpart', subpart_kwargs, {'part_revision': subpart.part_revision_id, 'count': 999}),
            ('part-remove-subpart', subpart_kwargs, {}),
            ('part-remove-all-subparts', revision, {}),
            ('part-revision-release', revision, {}),
            ('part-add-manufacturer-part', part, {'manufacturer': 'New', 'manufacturer_part_number': 'NEW-1'}),
            ('manufacturer-create', {}, {'name': 'New', 'approval_status': constants.APPROVAL_STATUS_APPROVED}),
            ('manufacturer-delete', {'manufacturer_id': manufacturer_part.manufacturer_id}, {}),
            ('manufacturer-part-delete', {'manufacturer_part_id': manufacturer_part.id}, {}),
            ('seller-create', {}, {'name': 'New', 'approval_status': constants.APPROVAL_STATUS_APPROVED}),
            ('seller-delete', {'seller_id': seller_part.seller_id}, {}),
            ('seller-part-delete', {'seller_part_id': seller_part.id}, {}),
        ]

    def assertRefused(self, url, data):
        before = stored_rows()
        response = self.client.post(url, data, follow=True)
        self.assertRegex(response.content.decode(), 'not allowed|have permission|cannot edit change orders')
        self.assertEqual(stored_rows(), before)

    def assertAccepted(self, url, data):
        before = stored_rows()
        self.client.post(url, data)
        self.assertNotEqual(stored_rows(), before)


class RolePermissionTest(RolePermissionTestCase):
    def check_settings_actions(self, role, check):
        self.set_role(role)
        for name, (url, data) in self.settings_actions().items():
            with self.subTest(role=role, action=name), transaction.atomic():
                check(url, data)
                transaction.set_rollback(True)

    def check_pages(self, role, pages, check):
        self.set_role(role)
        for url_name, kwargs, data in pages:
            with self.subTest(role=role, url=url_name), transaction.atomic():
                check(reverse(f'bom:{url_name}', kwargs=kwargs), data)
                transaction.set_rollback(True)

    def test_only_an_admin_can_use_the_settings_actions_and_delete_parts(self):
        self.check_settings_actions(constants.ROLE_TYPE_VIEWER, self.assertRefused)
        self.check_settings_actions(constants.ROLE_TYPE_EDITOR, self.assertRefused)
        self.check_settings_actions(constants.ROLE_TYPE_ADMIN, self.assertAccepted)

    def test_only_an_admin_can_change_the_number_scheme(self):
        Part.objects.filter(organization=self.organization).delete()
        url, data = reverse('bom:settings'), {'change-number-scheme': ''}
        for role in (constants.ROLE_TYPE_VIEWER, constants.ROLE_TYPE_EDITOR):
            self.set_role(role)
            self.assertRefused(url, data)
        self.set_role(constants.ROLE_TYPE_ADMIN)
        self.assertAccepted(url, data)

    def test_pages_need_the_role_that_has_their_permission(self):
        admin_pages, editor_pages = self.admin_pages(), self.editor_pages()
        self.check_pages(constants.ROLE_TYPE_VIEWER, admin_pages + editor_pages, self.assertRefused)
        self.check_pages(constants.ROLE_TYPE_EDITOR, admin_pages, self.assertRefused)
        self.check_pages(constants.ROLE_TYPE_EDITOR, editor_pages, self.assertAccepted)
        self.check_pages(constants.ROLE_TYPE_ADMIN, admin_pages, self.assertAccepted)

    def test_a_viewer_cannot_use_the_other_pages_that_change_data(self):
        revision = self.revision_kwargs(self.own_part, self.own_revision)
        part = {'part_id': self.own_part.id}
        seller_part = SellerPart.objects.filter(manufacturer_part__part__organization=self.organization).first()
        manufacturer_part = {'manufacturer_part_id': seller_part.manufacturer_part_id}
        change = {'number': change_orders.create_change_order(
            self.organization, self.colleague, 'Rename', 'Because', [self.own_revision]).number}
        other_part = Part.objects.filter(organization=self.organization).exclude(pk=self.own_part.pk).first()
        self.check_pages(constants.ROLE_TYPE_VIEWER, [(url_name, kwargs, {}) for url_name, kwargs in (
            ('part-revision-edit', revision), ('part-revision-revise', revision), ('part-revision-draft', revision),
            ('part-image-upload', part), ('part-image-delete', part), ('part-upload-bom', part),
            ('import', {}), ('import-confirm', {}), ('upload-parts', {}), ('upload-bom', {}),
            ('manufacturer-edit', {'manufacturer_id': seller_part.manufacturer_part.manufacturer_id}),
            ('manufacturer-part-edit', manufacturer_part), ('manufacturer-part-make-primary', manufacturer_part),
            ('manufacturer-part-add-sellerpart', manufacturer_part),
            ('seller-edit', {'seller_id': seller_part.seller_id}),
            ('seller-part-edit', {'seller_part_id': seller_part.id}),
            ('property-definition-add', {}), ('quantity-of-measure-add', {}),
            ('change-cascade', change),
            ('change-revision-remove', dict(change, part_revision_id=self.own_revision.id)),
        )] + [('change-part-add', change, {'part_number': other_part.full_part_number()})], self.assertRefused)

    def test_the_owner_field_is_only_offered_to_people_who_manage_members(self):
        for role, is_offered in ((constants.ROLE_TYPE_EDITOR, False), (constants.ROLE_TYPE_ADMIN, True)):
            self.set_role(role)
            organization_form = self.client.get(reverse('bom:settings')).context['organization_form']
            self.assertEqual('owner' in organization_form.fields, is_offered)

    def test_only_an_admin_can_move_a_released_revision_back_to_draft(self):
        PartRevision.objects.filter(pk=self.own_revision.pk).update(configuration=constants.CONFIGURATION_TYPE_RELEASED)
        url = reverse('bom:part-revision-draft', kwargs=self.revision_kwargs(self.own_part, self.own_revision))
        self.set_role(constants.ROLE_TYPE_EDITOR)
        self.client.post(url)
        self.own_revision.refresh_from_db()
        self.assertEqual(self.own_revision.configuration, constants.CONFIGURATION_TYPE_RELEASED)

    def test_an_author_who_became_a_viewer_can_withdraw_but_not_submit(self):
        change = change_orders.create_change_order(
            self.organization, self.user, 'Rename', 'Because', [self.own_revision])
        self.set_role(constants.ROLE_TYPE_VIEWER)
        author = User.objects.get(pk=self.user.pk)

        with self.assertRaisesMessage(ServiceError, 'cannot edit change orders'):
            change_orders.submit(change, author)
        review = self.client.get(reverse('bom:change-review', kwargs={'number': change.number}))
        self.assertFalse(review.context['can_submit'])
        change_orders.withdraw(change, author)
        self.assertEqual(change.status, Change.STATUS_WITHDRAWN)

    def test_a_viewer_opens_a_drive_folder_but_does_not_create_one(self):
        self.organization.google_drive_parent = 'own-root'
        self.organization.save()
        url = reverse('google-drive:add-folder', kwargs={'part_id': self.own_part.id})

        with mock.patch.multiple('bom.third_party_apis.google_drive', has_drive_scope=mock.Mock(return_value=True),
                                 get_service=mock.DEFAULT, _folder_exists=mock.Mock(return_value=True),
                                 create_part_folder=mock.DEFAULT) as drive:
            self.set_role(constants.ROLE_TYPE_VIEWER)
            self.assertRedirects(self.client.get(url), '/', fetch_redirect_response=False)
            drive['create_part_folder'].assert_not_called()

            self.set_role(constants.ROLE_TYPE_EDITOR)
            self.client.get(url)
            drive['create_part_folder'].assert_called_once()

            self.set_role(constants.ROLE_TYPE_VIEWER)
            Part.objects.filter(pk=self.own_part.pk).update(google_drive_parent='own-folder')
            self.assertIn('own-folder', self.client.get(url).url)
