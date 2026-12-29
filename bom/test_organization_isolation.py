import io
from tempfile import TemporaryDirectory
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from bom import constants
from bom.helpers import (create_a_fake_organization, create_some_fake_parts, create_some_fake_quantities_of_measure,
                         create_user_and_organization)
from bom.models import (AssemblySubparts, Change, Manufacturer, ManufacturerPart, Organization, Part, PartClass,
                        PartRevision, PartRevisionPropertyDefinition, QuantityOfMeasure, Seller, SellerPart, Subpart,
                        UserMeta)

TRACKED_MODELS = (AssemblySubparts, Change, Manufacturer, ManufacturerPart, Organization, Part, PartClass, PartRevision,
                  PartRevisionPropertyDefinition, QuantityOfMeasure, Seller, SellerPart, Subpart, UserMeta)


def stored_rows():
    return {model.__name__: list(model.objects.order_by('pk').values()) for model in TRACKED_MODELS}


def editable_assembly(organization):
    return PartRevision.objects.filter(
        part__organization=organization, assembly__subparts__isnull=False,
        configuration=constants.CONFIGURATION_TYPE_DRAFT).first()


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class OrganizationIsolationTestCase(TestCase):
    """The signed-in user is an admin of their own organization, and tries to reach another one."""

    def setUp(self):
        _, self.other_organization = create_user_and_organization()
        create_some_fake_parts(self.other_organization)
        self.other_revision = editable_assembly(self.other_organization)
        self.other_part = self.other_revision.part
        self.other_subpart = self.other_revision.assembly.subparts.first()
        self.other_seller_part = SellerPart.objects.filter(
            manufacturer_part__part__organization=self.other_organization).first()
        self.other_manufacturer_part = self.other_seller_part.manufacturer_part

        self.user = User.objects.create_user('outsider', 'outsider@example.com', 'password')
        self.organization = create_a_fake_organization(self.user)
        self.set_role(constants.ROLE_TYPE_ADMIN)
        create_some_fake_parts(self.organization)
        self.own_revision = editable_assembly(self.organization)
        self.own_part = self.own_revision.part
        PartRevisionPropertyDefinition.objects.update(required=False)
        self.client.force_login(self.user, backend='django.contrib.auth.backends.ModelBackend')

    def set_role(self, role):
        profile = self.user.bom_profile(organization=self.organization)
        profile.role = role
        profile.save()

    def revision_kwargs(self, part, part_revision, **kwargs):
        return dict(kwargs, part_id=part.id, part_revision_id=part_revision.id)


class OtherOrganizationTest(OrganizationIsolationTestCase):
    def assertNotFoundAndUnchanged(self, url_name, kwargs, data=None):
        before = stored_rows()
        url = reverse(url_name, kwargs=kwargs)
        with self.subTest(url=url_name, kwargs=kwargs), transaction.atomic():
            self.assertIn(self.client.get(url).status_code, (404, 405))
            self.assertEqual(self.client.post(url, data or {}).status_code, 404)
            self.assertEqual(stored_rows(), before)

    def test_objects_of_another_organization_are_not_found(self):
        part = {'part_id': self.other_part.id}
        revision = self.revision_kwargs(self.other_part, self.other_revision)
        subpart = dict(revision, subpart_id=self.other_subpart.id)
        manufacturer_part = {'manufacturer_part_id': self.other_manufacturer_part.id}
        seller_part = {'seller_part_id': self.other_seller_part.id}

        for url_name, kwargs in (
                ('bom:part-delete', part),
                ('bom:part-image-delete', part),
                ('bom:part-revision-delete', revision),
                ('bom:part-revision-draft', revision),
                ('bom:part-revision-obsolete', revision),
                ('bom:part-remove-subpart', subpart),
                ('bom:part-remove-all-subparts', revision),
                ('bom:manufacturer-delete', {'manufacturer_id': self.other_manufacturer_part.manufacturer_id}),
                ('bom:seller-delete', {'seller_id': self.other_seller_part.seller_id}),
                ('bom:manufacturer-part-delete', manufacturer_part),
                ('bom:seller-part-delete', seller_part)):
            self.assertNotFoundAndUnchanged(url_name, kwargs)

        self.assertNotFoundAndUnchanged('bom:part-edit', part, {
            'number_class': self.own_part.number_class.code, 'number_item': '7777', 'number_variation': '77'})
        self.assertNotFoundAndUnchanged('bom:part-revision-new', part, {
            'description': 'Taken', 'revision': '99', 'configuration': 'D'})
        self.assertNotFoundAndUnchanged('bom:part-add-subpart', revision, {
            'subpart_part_number': self.own_part.full_part_number(), 'count': 1})
        self.assertNotFoundAndUnchanged('bom:part-edit-subpart', subpart, {
            'part_revision': self.other_subpart.part_revision_id, 'count': 999})
        self.assertNotFoundAndUnchanged('bom:part-class-edit', {'part_class_id': self.other_part.number_class_id}, {
            'code': '987', 'name': 'Taken', 'prop-def-TOTAL_FORMS': 0, 'prop-def-INITIAL_FORMS': 0})

    def test_an_own_part_does_not_give_access_to_a_revision_of_another_organization(self):
        mismatched = self.revision_kwargs(self.own_part, self.other_revision)
        mismatched_subpart = dict(mismatched, subpart_id=self.other_subpart.id)

        for url_name, kwargs in (
                ('bom:part-info-history', mismatched),
                ('bom:part-revision-delete', mismatched),
                ('bom:part-revision-draft', mismatched),
                ('bom:part-remove-subpart', mismatched_subpart),
                ('bom:part-remove-all-subparts', mismatched)):
            self.assertNotFoundAndUnchanged(url_name, kwargs)

        self.assertNotFoundAndUnchanged('bom:part-manage-bom', mismatched, {
            'description': 'Taken', 'revision': self.other_revision.revision, 'configuration': 'D'})
        self.assertNotFoundAndUnchanged('bom:part-add-subpart', mismatched, {
            'subpart_part_number': self.own_part.full_part_number(), 'count': 1})
        self.assertNotFoundAndUnchanged('bom:part-edit-subpart', mismatched_subpart, {
            'part_revision': self.other_subpart.part_revision_id, 'count': 999})

    def test_an_own_revision_does_not_give_access_to_a_subpart_of_another_organization(self):
        kwargs = self.revision_kwargs(self.own_part, self.own_revision, subpart_id=self.other_subpart.id)
        self.assertNotFoundAndUnchanged('bom:part-remove-subpart', kwargs)
        self.assertNotFoundAndUnchanged('bom:part-edit-subpart', kwargs, {
            'part_revision': self.other_subpart.part_revision_id, 'count': 999})

    def own_leaf_used_by_the_other_organization(self):
        leaf_revision = self.own_revision.assembly.subparts.first().part_revision
        self.other_subpart.part_revision = leaf_revision
        self.other_subpart.save()
        return leaf_revision

    def test_where_used_does_not_show_an_assembly_of_another_organization(self):
        leaf_revision = self.own_leaf_used_by_the_other_organization()

        for where_used in (leaf_revision.where_used(), leaf_revision.part.where_used()):
            self.assertIn(self.own_revision, where_used)
            self.assertNotIn(self.other_revision, where_used)
        for report in (leaf_revision.where_used_recursive(), leaf_revision.part.where_used_recursive()):
            self.assertEqual({item.part.organization for item in report.items.values()}, {self.organization})

    def test_a_release_does_not_change_an_assembly_of_another_organization(self):
        leaf_revision = self.own_leaf_used_by_the_other_organization()
        PartRevision.objects.filter(pk=leaf_revision.pk).update(configuration=constants.CONFIGURATION_TYPE_RELEASED)
        kwargs = self.revision_kwargs(leaf_revision.part, leaf_revision)
        self.client.post(reverse('bom:part-revision-revise', kwargs=kwargs))
        draft = leaf_revision.part.latest()
        release_url = reverse('bom:part-revision-release', kwargs=self.revision_kwargs(leaf_revision.part, draft))

        PartRevision.objects.filter(pk=self.other_revision.pk).update(
            configuration=constants.CONFIGURATION_TYPE_RELEASED)
        self.client.post(release_url, {'cascade_parent_id': self.other_revision.id})
        self.assertEqual(self.other_part.revisions().count(), 1)

        PartRevision.objects.filter(pk=self.other_revision.pk).update(configuration=constants.CONFIGURATION_TYPE_DRAFT)
        self.client.post(release_url)
        self.assertEqual(self.own_revision.assembly.subparts.first().part_revision, draft)
        self.other_subpart.refresh_from_db()
        self.assertEqual(self.other_subpart.part_revision, leaf_revision)

    def test_the_part_list_filter_does_not_find_a_part_class_of_another_organization(self):
        PartClass.objects.filter(pk=self.other_part.number_class_id).update(name='Confidential')
        self.assertNotContains(self.client.get(reverse('bom:home'), {'part_class': 'confid'}), 'Confidential')

    def test_a_new_revision_does_not_roll_into_an_assembly_of_another_organization(self):
        leaf_revision = self.own_leaf_used_by_the_other_organization()

        response = self.client.post(reverse('bom:part-revision-new', kwargs={'part_id': leaf_revision.part_id}), {
            'description': 'Next', 'revision': '99', 'configuration': 'D',
            'roll': [self.own_revision.id, self.other_revision.id]})

        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(self.own_revision.assembly.subparts.first().part_revision, leaf_revision)
        self.other_subpart.refresh_from_db()
        self.assertEqual(self.other_subpart.part_revision, leaf_revision)

    def test_a_picture_cannot_be_uploaded_to_a_part_of_another_organization(self):
        picture = io.BytesIO()
        Image.new('RGB', (4, 4)).save(picture, 'PNG')
        with TemporaryDirectory() as media_root, self.settings(MEDIA_ROOT=media_root):
            response = self.client.post(
                reverse('bom:part-image-upload', kwargs={'part_id': self.other_part.id}),
                {'image': SimpleUploadedFile('picture.png', picture.getvalue(), 'image/png')})
        self.assertEqual(response.status_code, 404)
        self.other_part.refresh_from_db()
        self.assertFalse(self.other_part.image)

    def test_a_bom_cannot_be_uploaded_to_a_part_of_another_organization(self):
        response = self.client.post(
            reverse('bom:part-upload-bom', kwargs={'part_id': self.other_part.id}),
            {'file': SimpleUploadedFile('bom.csv', b'part_number,quantity\n', 'text/csv')},
            HTTP_REFERER=reverse('bom:home'), follow=True)
        self.assertContains(response, 'No part found with given part_id')

    def test_sourcing_does_not_return_the_bom_of_another_organization(self):
        with mock.patch('bom.views.json_views.build_provider') as build_provider:
            build_provider.return_value.match.return_value = {}
            own, other = (self.client.get(reverse('json:sourcing-match-bom', kwargs={'part_revision_id': revision.id}))
                          for revision in (self.own_revision, self.other_revision))
        self.assertEqual((own.status_code, other.status_code), (200, 404))

    def test_drive_does_not_open_the_folder_of_another_organization(self):
        self.organization.google_drive_parent = 'own-root'
        self.organization.save()
        Part.objects.filter(pk=self.other_part.pk).update(google_drive_parent='other-folder')
        with mock.patch.multiple('bom.third_party_apis.google_drive', has_drive_scope=mock.Mock(return_value=True),
                                 get_service=mock.DEFAULT, _folder_exists=mock.Mock(return_value=True)):
            response = self.client.get(reverse('google-drive:add-folder', kwargs={'part_id': self.other_part.id}))
        self.assertRedirects(response, reverse('bom:home'), fetch_redirect_response=False)


class PartClassActionTest(OrganizationIsolationTestCase):
    def act(self, action, organization):
        part_class_ids = list(PartClass.objects.filter(organization=organization).values_list('id', flat=True))
        return self.client.post(reverse('bom:settings', kwargs={'tab_anchor': 'indabom'}),
                                {'part-class-action': action, 'actions': part_class_ids})

    def test_actions_do_not_reach_another_organization(self):
        PartClass.objects.filter(organization=self.other_organization, code='500').update(sourcing_enabled=True)
        before = stored_rows()
        for action in ('enable-sourcing', 'disable-sourcing', 'delete'):
            with self.subTest(action=action), transaction.atomic():
                self.act(f'submit-part-class-{action}', self.other_organization)
                self.assertEqual(stored_rows(), before)

    def test_actions_need_the_permission_that_shows_them(self):
        own_part_classes = PartClass.objects.filter(organization=self.organization)
        own_part_classes.update(sourcing_enabled=False)
        part_class_count = own_part_classes.count()

        self.set_role(constants.ROLE_TYPE_VIEWER)
        self.assertContains(self.act('submit-part-class-enable-sourcing', self.organization), 'not allowed to manage')
        self.assertFalse(own_part_classes.filter(sourcing_enabled=True).exists())

        self.set_role(constants.ROLE_TYPE_EDITOR)
        self.act('submit-part-class-enable-sourcing', self.organization)
        self.assertEqual(own_part_classes.filter(sourcing_enabled=True).count(), part_class_count)
        self.assertContains(self.act('submit-part-class-delete', self.organization), 'not allowed to manage')
        self.assertEqual(own_part_classes.count(), part_class_count)

        self.set_role(constants.ROLE_TYPE_ADMIN)
        self.act('submit-part-class-delete', self.organization)
        self.assertFalse(own_part_classes.exists())


class PostOnlyTest(OrganizationIsolationTestCase):
    def test_opening_a_link_never_changes_data(self):
        revision = self.revision_kwargs(self.own_part, self.own_revision)
        seller_part = SellerPart.objects.filter(manufacturer_part__part__organization=self.organization).first()
        manufacturer_part = seller_part.manufacturer_part
        property_definition = PartRevisionPropertyDefinition.objects.create(
            name='Own', code='own', type=constants.PART_REVISION_PROPERTY_TYPE_STRING, organization=self.organization)
        _, _, quantity_of_measure = create_some_fake_quantities_of_measure(self.organization)
        before = stored_rows()

        for url_name, kwargs in (
                ('part-delete', {'part_id': self.own_part.id}),
                ('part-image-delete', {'part_id': self.own_part.id}),
                ('part-revision-delete', revision),
                ('part-revision-draft', revision),
                ('part-revision-obsolete', revision),
                ('part-remove-subpart', dict(revision, subpart_id=self.own_revision.assembly.subparts.first().id)),
                ('part-remove-all-subparts', revision),
                ('manufacturer-delete', {'manufacturer_id': manufacturer_part.manufacturer_id}),
                ('manufacturer-part-delete', {'manufacturer_part_id': manufacturer_part.id}),
                ('seller-delete', {'seller_id': seller_part.seller_id}),
                ('seller-part-delete', {'seller_part_id': seller_part.id}),
                ('property-definition-delete', {'property_definition_id': property_definition.id}),
                ('quantity-of-measure-delete', {'quantity_of_measure_id': quantity_of_measure.id})):
            with self.subTest(url=url_name), transaction.atomic():
                self.assertEqual(self.client.get(reverse(f'bom:{url_name}', kwargs=kwargs)).status_code, 405)
                self.assertEqual(stored_rows(), before)
