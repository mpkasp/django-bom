import csv
import io
import json
from decimal import Decimal
from html import unescape
from re import finditer
from unittest import skip
from unittest.mock import patch

from cryptography.fernet import Fernet, MultiFernet
from djmoney.money import Money
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import constants
from django.core.files.uploadedfile import SimpleUploadedFile

from .forms import (
    AddSubpartForm,
    BOMCSVForm,
    PartFormSemiIntelligent,
    PartInfoForm,
    PartRevisionForm,
    SellerPartForm,
    sanitize_cost,
)
from .helpers import (
    create_a_fake_assembly,
    create_a_fake_organization,
    create_a_fake_part_revision,
    create_a_fake_seller_part,
    create_a_fake_subpart,
    create_some_fake_manufacturers,
    create_some_fake_part_classes,
    create_some_fake_part_revision_property_definitions,
    create_some_fake_parts,
    create_some_fake_unit_definitions,
    create_user_and_organization,
)
from .services.boms import bom_csv, bom_report
from .services.parts import part_detail
from .services.imports import IMPORT_LABELS, detect_import_kind, read_csv_header_names, run_import
from .models import (
    Manufacturer,
    ManufacturerPart,
    Part,
    PartClass,
    PartRevision,
    PartRevisionProperty,
    PartRevisionPropertyDefinition,
    QuantityOfMeasure,
    Seller,
    SellerPart,
    Subpart,
    UnitDefinition,
)

TEST_FILES_DIR = "bom/test_files"

@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestBomAuth(TransactionTestCase):
    def setUp(self):
        self.client = Client()

    def test_create_organization(self):
        User.objects.create_user('kasper', 'kasper@McFadden.com', 'ghostpassword')
        self.client.login(username='kasper', password='ghostpassword')

        organization_form_data = {
            'name': 'Kasper Inc.',
            'number_scheme': 'S',
            'number_class_code_len': 3,
            'number_item_len': 4,
            'number_variation_len': 2,
        }

        response = self.client.post(reverse('bom:organization-create'), organization_form_data)
        self.assertEqual(response.status_code, 302)

    def test_create_organization_intelligent(self):
        User.objects.create_user('kasper', 'kasper@McFadden.com', 'ghostpassword')
        self.client.login(username='kasper', password='ghostpassword')

        organization_form_data = {
            'name': 'Kasper Inc.',
            'number_scheme': 'I',
        }

        response = self.client.post(reverse('bom:organization-create'), organization_form_data)
        self.assertEqual(response.status_code, 302)

    def test_create_organization_intelligent_with_fields(self):
        User.objects.create_user('kasper', 'kasper@McFadden.com', 'ghostpassword')
        self.client.login(username='kasper', password='ghostpassword')

        organization_form_data = {
            'name': 'Kasper Inc.',
            'number_scheme': 'I',
            'number_class_code_len': 3,
            'number_item_len': 4,
            'number_variation_len': 2,
        }

        response = self.client.post(reverse('bom:organization-create'), organization_form_data)
        self.assertEqual(response.status_code, 302)

    def _create_semi_intelligent_organization(self):
        User.objects.create_user('kasper', 'kasper@McFadden.com', 'ghostpassword')
        self.client.login(username='kasper', password='ghostpassword')
        self.client.post(reverse('bom:organization-create'), {
            'name': 'Kasper Inc.',
            'number_scheme': 'S',
            'number_class_code_len': 3,
            'number_item_len': 4,
            'number_variation_len': 2,
        })
        return User.objects.get(username='kasper').bom_profile().organization

    def test_create_organization_defaults_to_intelligent(self):
        User.objects.create_user('kasper', 'kasper@McFadden.com', 'ghostpassword')
        self.client.login(username='kasper', password='ghostpassword')

        response = self.client.get(reverse('bom:organization-create'))
        self.assertEqual(response.context['form']['number_scheme'].value(), constants.NUMBER_SCHEME_INTELLIGENT)

    def test_create_organization_semi_intelligent_gets_starter_part_classes(self):
        organization = self._create_semi_intelligent_organization()

        codes = list(PartClass.objects.filter(organization=organization).values_list('code', flat=True))
        self.assertEqual(codes, [f'{digit}00' for digit in range(1, 10)])

    def test_create_organization_intelligent_gets_no_part_classes(self):
        User.objects.create_user('kasper', 'kasper@McFadden.com', 'ghostpassword')
        self.client.login(username='kasper', password='ghostpassword')

        self.client.post(reverse('bom:organization-create'), {'name': 'Kasper Inc.', 'number_scheme': 'I'})
        self.assertFalse(PartClass.objects.exists())

    def test_starter_part_classes_prompt_until_organization_has_part_classes(self):
        self._create_semi_intelligent_organization()
        PartClass.objects.all().delete()  # An organization created before starter part classes existed.

        response = self.client.get(reverse('bom:import'))
        self.assertContains(response, 'Add starter part classes')

        self.client.post(reverse('bom:part-class-create-starter'))
        self.assertEqual(PartClass.objects.count(), len(constants.STARTER_PART_CLASSES))

        response = self.client.get(reverse('bom:import'))
        self.assertNotContains(response, 'Add starter part classes')

    def test_create_starter_part_classes_requires_manage_schema(self):
        organization = self._create_semi_intelligent_organization()
        PartClass.objects.all().delete()
        profile = User.objects.get(username='kasper').bom_profile()
        profile.role = constants.ROLE_TYPE_EDITOR
        profile.save()

        self.client.post(reverse('bom:part-class-create-starter'))
        self.assertFalse(PartClass.objects.filter(organization=organization).exists())

    def test_member_leaving_organization_is_redirected_home(self):
        _, organization = create_user_and_organization()
        member = User.objects.create_user('member', password='memberpassword')
        member_profile = member.bom_profile(organization=organization)
        member_profile.role = constants.ROLE_TYPE_ADMIN
        member_profile.save()
        self.client.force_login(member)

        response = self.client.post(reverse('bom:settings'), {'submit-leave-organization': ''})

        self.assertRedirects(response, reverse('bom:home'), fetch_redirect_response=False)
        member_profile.refresh_from_db()
        self.assertIsNone(member_profile.organization)


class TestStarterPartClasses(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('kasper', 'kasper@McFadden.com', 'ghostpassword')
        self.organization = create_a_fake_organization(self.user)

    def test_codes_pad_to_class_code_length(self):
        self.organization.number_class_code_len = 4
        self.organization.save()

        self.organization.create_starter_part_classes()
        self.assertTrue(PartClass.objects.filter(organization=self.organization, code='1000').exists())

    def test_skips_codes_already_in_use(self):
        PartClass.objects.create(organization=self.organization, code='300', name='Resistor')

        created = self.organization.create_starter_part_classes()
        self.assertEqual(len(created), len(constants.STARTER_PART_CLASSES) - 1)
        self.assertEqual(PartClass.objects.get(organization=self.organization, code='300').name, 'Resistor')

    def test_intelligent_organizations_get_none(self):
        self.organization.number_scheme = constants.NUMBER_SCHEME_INTELLIGENT
        self.organization.save()

        self.assertEqual(self.organization.create_starter_part_classes(), [])
        self.assertFalse(PartClass.objects.exists())

    def test_example_part_number_matches_first_new_part(self):
        self.assertEqual(self.organization.example_part_number(), '100-0001-00')

        PartClass.objects.create(organization=self.organization, code='050', name='Capacitor')
        self.organization.number_variation_len = 0
        self.organization.save()
        self.assertEqual(self.organization.example_part_number(), '050-0001')


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestBOM(TransactionTestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.organization = create_user_and_organization()
        self.profile = self.user.bom_profile(organization=self.organization)
        self.profile.role = 'A'
        self.profile.save()
        self.client.login(username='kasper', password='ghostpassword')

    def _import_file(self, url, data, **kwargs):
        """Posts an import and confirms its preview, returning the preview itself when it can't be confirmed."""
        preview = self.client.post(url, data)
        if preview.status_code != 200 or not preview.context.get('token'):
            return preview
        return self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']}, follow=True)

    @staticmethod
    def _upload_feedback(response):
        texts = [unescape(str(message.message)) for message in response.context.get('messages') or []]
        return ' '.join(texts + list(response.context.get('errors') or []) + list(response.context.get('warnings') or []))

    def test_home(self):
        response = self.client.post(reverse('bom:home'))
        self.assertEqual(response.status_code, 200)

        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        newest_p1_revision = create_a_fake_part_revision(part=p1, assembly=None, revision='2')

        response = self.client.post(reverse('bom:home'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['part_revs']), 4)
        self.assertIn(newest_p1_revision, response.context['part_revs'])

        # Make sure only one part shows up
        decoded_content = response.content.decode('utf-8')
        main_content = decoded_content[decoded_content.find('<main>')+len('<main>'):decoded_content.rfind('</main>')]
        occurances = [m.start() for m in finditer(p1.full_part_number(), main_content)]
        self.assertEqual(len(occurances), 1)

        response = self.client.get(reverse('bom:home'), {'q': p1.primary_manufacturer_part.manufacturer_part_number})
        self.assertEqual(response.status_code, 200)

        # Test search
        response = self.client.get(reverse('bom:home'), {'q': f'"{p1.full_part_number()}"'})
        self.assertEqual(len(response.context['part_revs']), 1)

    def test_part_info_renders_stored_datasheet(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        mp = p1.primary_manufacturer_part
        mp.datasheet_url = 'https://example.com/ds.pdf'
        mp.save()
        response = self.client.get(reverse('bom:part-info', kwargs={'part_id': p1.id}))
        self.assertContains(response, 'https://example.com/ds.pdf')

    def test_part_info(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.post(reverse('bom:part-info', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(reverse('bom:part-info', kwargs={'part_id': p2.id}))
        self.assertEqual(response.status_code, 200)

        # test having no revisions
        response = self.client.post(reverse('bom:part-info', kwargs={'part_id': p4.id}))
        self.assertEqual(response.status_code, 200)

        # set quantity
        response = self.client.post(reverse('bom:part-info', kwargs={'part_id': p1.id}), {'quantity': 1000})
        self.assertEqual(response.status_code, 200)

        # test cache hit - TODO: probably want to make sure cache works
        response = self.client.post(reverse('bom:part-info', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 200)

    def test_part_manage_bom(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.post(
            reverse('bom:part-manage-bom', kwargs={'part_id': p1.id, 'part_revision_id': p1.latest().id, }))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(
            reverse('bom:part-manage-bom', kwargs={'part_id': p2.id, 'part_revision_id': p2.latest().id, }))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(
            reverse('bom:part-manage-bom', kwargs={'part_id': p3.id, 'part_revision_id': p3.latest().id, }))
        self.assertEqual(response.status_code, 200)

    def test_part_export_bom(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.post(reverse('bom:part-export-bom', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(reverse('bom:part-export-bom-sourcing', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(reverse('bom:part-export-bom-sourcing-detailed', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(reverse('bom:part-revision-export-bom-sourcing', kwargs={'part_revision_id': p3.latest().id}))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(reverse('bom:part-revision-export-bom-sourcing-detailed', kwargs={'part_revision_id': p3.latest().id}))
        self.assertEqual(response.status_code, 200)

    def test_part_revision_export_bom(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.post(reverse('bom:part-revision-export-bom', kwargs={'part_revision_id': p1.latest().id}))
        self.assertEqual(response.status_code, 200)

    def test_part_revision_export_bom_flat(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.post(reverse('bom:part-revision-export-bom-flat', kwargs={'part_revision_id': p1.latest().id}))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(reverse('bom:part-revision-export-bom-flat-sourcing', kwargs={'part_revision_id': p1.latest().id}))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(reverse('bom:part-revision-export-bom-flat-sourcing-detailed', kwargs={'part_revision_id': p1.latest().id}))
        self.assertEqual(response.status_code, 200)

    def test_part_revision_export_bom_single_level(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        export_url = reverse('bom:part-revision-export-bom', kwargs={'part_revision_id': p3.latest().id})

        indented_rows = list(csv.DictReader(io.StringIO(self.client.get(export_url).content.decode('utf-8'))))
        self.assertIn('2', [row['level'] for row in indented_rows])

        response = self.client.get(export_url + '?levels=1')
        self.assertEqual(response['Content-Disposition'],
                         f'attachment; filename="indabom_export_{p3.full_part_number()}_rev{p3.latest().revision}_single_level.csv"')
        rows = list(csv.DictReader(io.StringIO(response.content.decode('utf-8'))))
        self.assertEqual(rows, [row for row in indented_rows if row['level'] in ('0', '1')])

        response = self.client.get(reverse('bom:part-revision-export-bom-sourcing', kwargs={'part_revision_id': p3.latest().id}) + '?levels=1')
        rows = list(csv.DictReader(io.StringIO(response.content.decode('utf-8'))))
        self.assertEqual({row['level'] for row in rows}, {'0', '1'})

    def test_single_level_bom_export_imports_without_changing_sub_assemblies(self):
        panel, drive, wire, screw = self._create_parts(4)
        self._import_file(reverse('bom:upload-bom'), {'file': self._bom_upload_file((0, panel, 1), (1, drive, 2), (2, wire, 15), (1, screw, 4))})

        exported = self.client.get(reverse('bom:part-revision-export-bom', kwargs={'part_revision_id': panel.latest().id}) + '?levels=1').content
        self.assertEqual([row['level'] for row in csv.DictReader(io.StringIO(exported.decode('utf-8')))], ['0', '1', '1'])

        response = self._import_file(reverse('bom:upload-bom'), {'file': SimpleUploadedFile('bom.csv', exported, content_type='text/csv')})
        self.assertIn('Imported', self._upload_feedback(response))
        self.assertEqual(self._line_counts(panel), {drive: 2, screw: 4})
        self.assertEqual(self._line_counts(drive), {wire: 15})

    def test_export_bom_manufacturer_approval_status(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        manufacturer = p1.primary_manufacturer_part.manufacturer
        manufacturer.approval_status = constants.APPROVAL_STATUS_APPROVED
        manufacturer.save()

        # Primary manufacturer's approval status populates the base column.
        response = self.client.post(reverse('bom:part-export-bom', kwargs={'part_id': p1.id}))
        rows = list(csv.DictReader(io.StringIO(response.content.decode('utf-8'))))
        self.assertEqual(rows[0]['manufacturer_approval_status'], constants.APPROVAL_STATUS_APPROVED)

        # Detailed sourcing populates the per-seller-part manufacturer_approval_status_N columns.
        response = self.client.post(reverse('bom:part-export-bom-sourcing-detailed', kwargs={'part_id': p1.id}))
        rows = list(csv.DictReader(io.StringIO(response.content.decode('utf-8'))))
        self.assertEqual(rows[0]['manufacturer_approval_status_1'], constants.APPROVAL_STATUS_APPROVED)

    def test_export_bom_properties(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.post(reverse('bom:part-export-bom', kwargs={'part_id': p1.id}))
        rows = list(csv.DictReader(io.StringIO(response.content.decode('utf-8'))))
        self.assertTrue(rows)
        self.assertEqual(rows[0]['property_voltage'], '.01')
        self.assertEqual(rows[0]['property_voltage_unit'], 'V')
        self.assertEqual(rows[0]['property_count'], '5.2')

    def test_export_parts(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.get(reverse('bom:home'), {'download': ''}, follow=True)
        self.assertEqual(response.status_code, 200)

        response = self.client.get(reverse('bom:home'), {'download': f'{p1.id}'}, follow=True)
        self.assertEqual(response.status_code, 200)

        # Property and unit columns must be populated, not left blank.
        rows = list(csv.DictReader(io.StringIO(response.content.decode('utf-8'))))
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row['property_voltage'], '.01')
            self.assertEqual(row['property_voltage_unit'], 'V')
            self.assertEqual(row['property_count'], '5.2')

    def test_part_upload_bom(self):
        sheen, voltage, _, _, _ = create_some_fake_part_revision_property_definitions(self.organization, False)
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        test_file = 'test_bom.csv' if self.organization.number_variation_len > 0 else 'test_bom_6_no_variations.csv'
        with open(f'{TEST_FILES_DIR}/{test_file}') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': p2.id}), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertNotEqual(msg.tags, "error", msg.message)

        subparts = p2.latest().assembly.subparts.all()

        expected_pn = '200-3333-00' if self.organization.number_variation_len > 0 else '200-3333'
        self.assertEqual(subparts[0].part_revision.part.full_part_number(), expected_pn)
        self.assertEqual(subparts[0].count, 104)  # append 4, 99, 1

        expected_pn = '500-5555-00' if self.organization.number_variation_len > 0 else '500-5555'
        self.assertEqual(subparts[1].part_revision.part.full_part_number(), expected_pn)
        self.assertEqual(subparts[1].reference, 'U3, IC2, IC3')
        self.assertEqual(subparts[1].count, 3)
        self.assertEqual(subparts[1].do_not_load, False)

        self.assertEqual(subparts[2].part_revision.part.full_part_number(), expected_pn)
        self.assertEqual(subparts[2].reference, 'R1, R2')
        self.assertEqual(subparts[2].count, 2)
        self.assertEqual(subparts[2].do_not_load, True)

        bom_part_count_before_upload = len(p1.latest().indented().parts)
        with open(f'{TEST_FILES_DIR}/test_bom_2.csv') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': p1.id}), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

        message_text = self._upload_feedback(response)
        self.assertIn("Row 5 - manufacturer_part_number: Uploading of this subpart skipped. No part found for manufacturer part number.", message_text)
        self.assertIn("Row 6 - manufacturer_part_number: Uploading of this subpart skipped. No part found for manufacturer part number.", message_text)

        # An upload with errors can't be confirmed, so none of its rows are saved.
        p1.refresh_from_db()
        bom = p1.latest().indented()
        self.assertEqual(len(bom.parts), bom_part_count_before_upload)

    def test_part_upload_bom_with_properties(self):
        sheen, voltage, _, _, _ = create_some_fake_part_revision_property_definitions(self.organization)
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        with open(f'{TEST_FILES_DIR}/test_bom_7_properties.csv') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': p2.id}), {'file': test_csv},
                                        follow=True)
        self.assertEqual(response.status_code, 200)

        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertNotEqual(msg.tags, "error", msg.message)

    def test_upload_bom(self):
        create_some_fake_part_revision_property_definitions(self.organization, some_required=False)
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        # Test OK page visit
        response = self.client.get(reverse('bom:import'))
        self.assertEqual(response.status_code, 200)

        # Test OK upload
        test_file = 'test_full_bom.csv' if self.organization.number_variation_len > 0 else 'test_full_bom_no_variations.csv'
        with open(f'{TEST_FILES_DIR}/{test_file}') as test_csv:
            response = self._import_file(reverse('bom:upload-bom'), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

        with open(f'{TEST_FILES_DIR}/{test_file}') as test_csv:
            reader = csv.DictReader(test_csv)
            test_list = list(reader)

        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertNotEqual(msg.tags, "error")

        parent_part_number = '100-0001-02' if self.organization.number_variation_len > 0 else '100-0001'
        parent_part = Part.from_part_number(parent_part_number, organization=self.organization)
        bom = parent_part.indented()
        bom_list = list(bom.parts.values())
        for idx, row in enumerate(test_list):
            self.assertEqual(row['part_number'], bom_list[idx].part.full_part_number(), f'Row {idx + 1}')
            self.assertIsNot(bom_list[idx].part.latest().synopsis(), '')

        # Check that we successfully updated an existing part (only tested for semi-intelligent scheme for now)
        if self.organization.number_scheme == constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
            p2.refresh_from_db()
            p2_rev = p2.latest()
            p2_mp = p2.primary_manufacturer_part
            self.assertEqual(p2_rev.revision, '88')  # previously 1
            self.assertEqual(p2_rev.description, "123")  # previously 'Brown dog'
            self.assertEqual(p2_mp.manufacturer.name, "a new manufacturer name")  # previously None
            self.assertEqual(p2_mp.manufacturer_part_number, "a new mpn")  # previously 'GRM1555C1H100JA01D'

        # Check that parts get uploaded correctly
        for idx, item in enumerate(test_list):
            assertion_message = f'Index: {idx}, CSV PN: {item["part_number"]}, BOM PN: {bom_list[idx].part.full_part_number()}'
            self.assertEqual(int(float(item['level'])), bom_list[idx].indent_level, assertion_message)
            self.assertEqual(item['part_number'], bom_list[idx].part.full_part_number(), assertion_message)
            self.assertEqual(item['revision'], bom_list[idx].part_revision.revision, assertion_message)
            mfg_name = bom_list[idx].part.primary_manufacturer_part.manufacturer.name if bom_list[
                idx].part.primary_manufacturer_part else ''
            self.assertEqual(item['manufacturer_name'], mfg_name, assertion_message)
            mpn = bom_list[idx].part.primary_manufacturer_part.manufacturer_part_number if bom_list[
                idx].part.primary_manufacturer_part else ''
            self.assertEqual(item['manufacturer_part_number'], mpn, assertion_message)
            if bom_list[idx].indent_level > 0:
                self.assertEqual(float(item['quantity']), bom_list[idx].subpart.count, assertion_message)

        # Test OK upload with parent part number
        test_file = 'test_full_bom.csv' if self.organization.number_variation_len > 0 else 'test_full_bom_no_variations.csv'
        p4_rev = create_a_fake_part_revision(p4, create_a_fake_assembly())
        with open(f'{TEST_FILES_DIR}/{test_file}') as test_csv:
            response = self._import_file(reverse('bom:upload-bom'), {'file': test_csv, 'parent_part_number': p4.full_part_number()}, follow=True)
        self.assertEqual(response.status_code, 200)

        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertNotEqual(msg.tags, "error", msg.message)

        p4.refresh_from_db()
        p4_rev.refresh_from_db()
        self.assertEqual(len(p4_rev.indented().parts), 36)

        # Test errors get thrown
        test_file = 'test_full_bom_with_errors.csv' if self.organization.number_variation_len > 0 else 'test_full_bom_no_variations_with_errors.csv'
        with open(f'{TEST_FILES_DIR}/{test_file}') as test_csv:
            response = self._import_file(reverse('bom:upload-bom'), {'file': test_csv, 'parent_part_number': p3.full_part_number()}, follow=True)
        self.assertEqual(response.status_code, 200)

        message_texts = self._upload_feedback(response)

        if self.organization.number_scheme == constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
            self.assertIn("Row 38 - part_number: Uploading of this subpart skipped. Couldn't parse part number.", message_texts)
            self.assertIn("Row 34 - code: Ensure this value has at most 3 characters (it has 9).", message_texts)
            self.assertIn("Row 33 - part_number: Uploading of this subpart skipped. Couldn't parse part number.", message_texts)
            self.assertIn("Row 35 - part_number: Uploading of this subpart skipped. Couldn't parse part number.", message_texts)
            self.assertIn("Row 36 - part_number: Uploading of this subpart skipped. Couldn't parse part number.", message_texts)
            self.assertIn("Row 37 - part_number: Uploading of this subpart skipped. Couldn't parse part number.", message_texts)
        self.assertIn("Row 39 - count: Ensure this value is greater than or equal to 0.", message_texts)
        self.assertIn("Row 40 - level: Assembly levels must decrease by no more than 1 from sequential rows.", message_texts)

        # Uploading the same file twice kept 103-0002-00 at 1, and the upload with errors saved nothing.
        parent_part_number = '107-0003-22' if self.organization.number_variation_len > 0 else '107-0003'
        parent_part = Part.from_part_number(parent_part_number, organization=self.organization)
        bom = parent_part.indented()
        part_number_to_check = '103-0002-00' if self.organization.number_variation_len > 0 else '103-0002'
        self.assertEqual(list(bom.parts.values())[6].part.full_part_number(), part_number_to_check)
        self.assertEqual(list(bom.parts.values())[6].subpart.count, 1)

        # Test infinite recursion error gets thrown
        test_file = 'test_full_bom_with_errors_infinite_recursion.csv' if self.organization.number_variation_len > 0 else 'test_full_bom_no_variations_with_errors_infinite_recursion.csv'
        with open(f'{TEST_FILES_DIR}/{test_file}') as test_csv:
            response = self._import_file(reverse('bom:upload-bom'), {'file': test_csv, 'parent_part_number': p3.full_part_number()}, follow=True)
        self.assertEqual(response.status_code, 200)

        errors = response.context['errors']
        self.assertEqual(len(errors), 1)
        self.assertIn("it would cause infinite recursion. Uploading of this subpart skipped.", errors[0])
        self.assertIn("Row 15", errors[0])

    def test_upload_bom_skipped_parent_does_not_crash_children(self):
        # Regression: a level-1 row that gets skipped (here, an unknown manufacturer part
        # number) followed by a deeper level-2 row used to push a None parent onto the tree
        # and crash with "'NoneType' object has no attribute 'assembly'". The child of a
        # skipped parent must instead be skipped/warned, never mis-nested or crashed. The
        # skip trigger is scheme-independent so this runs under both number schemes.
        create_some_fake_part_revision_property_definitions(self.organization, some_required=False)
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        csv_content = (
            "level,part_number,manufacturer_part_number,quantity\n"
            "1,,NONEXISTENT-MPN-XYZ,1\n"                # unknown mpn -> skipped (no valid parent)
            f"2,{p1.full_part_number()},,1\n"           # valid part, but its parent above was skipped
        )
        uploaded = SimpleUploadedFile("orphan_bom.csv", csv_content.encode("utf-8"), content_type="text/csv")

        part_count_before = Part.objects.filter(organization=self.organization).count()

        form = BOMCSVForm({}, {"file": uploaded}, parent_part=None, organization=self.organization)
        form.is_valid()  # runs clean(); must not raise or produce an "unexpected error"

        error_texts = [str(e) for errs in form.errors.values() for e in errs]
        for text in error_texts:
            self.assertNotIn("NoneType", text)
            self.assertNotIn("unexpected error", text.lower())

        # The unresolvable parent is reported, and its orphaned child is skipped with a warning.
        self.assertTrue(any("No part found for manufacturer part number" in t for t in error_texts))
        self.assertTrue(
            any("parent row above it was not uploaded" in w for w in form.warnings),
            msg=f"Expected an orphaned-child skip warning, got warnings: {form.warnings}",
        )

        # The orphaned child is skipped before saving, so no new part is created (and it is
        # certainly not rooted as a top-level part).
        self.assertEqual(Part.objects.filter(organization=self.organization).count(), part_count_before)

    def test_upload_bom_reference_designator_warnings(self):
        # Regression: duplicate reference designators emit a warning via a code path that
        # previously called a non-existent self.add_warning(), raising AttributeError that was
        # swallowed as an "unexpected error" and silently failed the row. Warnings must not
        # block a valid subpart from uploading.
        create_some_fake_part_revision_property_definitions(self.organization, some_required=False)
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        # Duplicate reference ("R1, R1") with a matching quantity (2) so SubpartForm accepts it
        # and processing reaches the duplicate-designator warning.
        csv_content = (
            "part_number,quantity,reference\n"
            f'{p1.full_part_number()},2,"R1, R1"\n'
        )
        uploaded = SimpleUploadedFile("ref_warnings.csv", csv_content.encode("utf-8"), content_type="text/csv")

        form = BOMCSVForm({}, {"file": uploaded}, parent_part=p2, organization=self.organization)
        self.assertTrue(form.is_valid(), msg=f"Warnings must not invalidate the form: {dict(form.errors)}")

        error_texts = [str(e) for errs in form.errors.values() for e in errs]
        self.assertFalse(any("unexpected error" in t.lower() for t in error_texts), msg=error_texts)

        self.assertTrue(any("Duplicate reference designators" in w for w in form.warnings), msg=form.warnings)

        # The subpart was actually uploaded despite the warning.
        p2.refresh_from_db()
        subpart_pns = [sp.part_revision.part.full_part_number() for sp in p2.latest().assembly.subparts.all()]
        self.assertIn(p1.full_part_number(), subpart_pns)

    def _create_parts(self, count):
        part_class = create_some_fake_part_classes(organization=self.organization)[0]
        parts = []
        for index in range(count):
            part = Part(number_class=part_class if self.organization.number_scheme == constants.NUMBER_SCHEME_SEMI_INTELLIGENT else None,
                        number_item=f'9{index:0{self.organization.number_item_len - 1}d}', organization=self.organization)
            part.save()
            PartRevision.objects.create(part=part, revision='1')
            parts.append(part)
        return parts

    def _bom_upload_file(self, *rows, header='level,part_number,quantity'):
        csv_lines = [header] + [','.join(str(value.full_part_number() if isinstance(value, Part) else value) for value in row) for row in rows]
        return SimpleUploadedFile('bom.csv', ('\n'.join(csv_lines) + '\n').encode('utf-8'), content_type='text/csv')

    @staticmethod
    def _line_counts(part):
        return {line.part_revision.part: line.count for line in part.latest().assembly.subparts.all()}

    def test_upload_bom_syncs_sub_assemblies(self):
        panel, drive, wire, cable = self._create_parts(4)
        url = reverse('bom:upload-bom')

        for _ in range(2):
            self._import_file(url, {'file': self._bom_upload_file((0, panel, 1), (1, drive, 1), (2, wire, 15), (2, cable, 1))})
            self.assertEqual(self._line_counts(drive), {wire: 15, cable: 1})
            self.assertEqual(self._line_counts(panel), {drive: 1})

        self._import_file(url, {'file': self._bom_upload_file((0, panel, 1), (1, drive, 1), (2, wire, 10))})
        self.assertEqual(self._line_counts(drive), {wire: 10})

        # A sub-assembly without rows beneath it is only referenced, so its BOM is left alone.
        self._import_file(url, {'file': self._bom_upload_file((0, panel, 1), (1, drive, 2))})
        self.assertEqual(self._line_counts(drive), {wire: 10})
        self.assertEqual(self._line_counts(panel), {drive: 2})

    def test_upload_bom_combines_repeated_rows_and_uses_first_sub_assembly_listing(self):
        panel, drive, wire, cable = self._create_parts(4)

        # An indented export repeats a sub-assembly's subparts under each place it is used.
        response = self._import_file(reverse('bom:upload-bom'), {'file': self._bom_upload_file(
            (0, panel, 1), (1, drive, 1), (2, wire, 15), (2, cable, 1), (2, cable, 1),
            (1, drive, 1), (2, wire, 15), (2, cable, 2))})
        self.assertEqual(self._line_counts(drive), {wire: 15, cable: 2})
        self.assertEqual(self._line_counts(panel), {drive: 2})
        self.assertNotIn('listed more than once', self._upload_feedback(response))

        preview = self.client.post(reverse('bom:upload-bom'), {'file': self._bom_upload_file(
            (0, panel, 1), (1, drive, 1), (2, wire, 15), (1, drive, 1), (2, wire, 20))})
        self.assertIn(f'{drive.full_part_number()} is listed more than once with different subparts',
                      self._upload_feedback(preview))

    def test_part_upload_bom_add_and_replace_modes(self):
        drive, wire, cable = self._create_parts(3)
        url = reverse('bom:part-upload-bom', kwargs={'part_id': drive.id})

        for _ in range(2):
            self._import_file(url, {'file': self._bom_upload_file((wire, 1), header='part_number,quantity')})
        self.assertEqual(self._line_counts(drive), {wire: 2})

        self._import_file(url, {'file': self._bom_upload_file((cable, 1), header='part_number,quantity'), 'mode': 'replace'})
        self.assertEqual(self._line_counts(drive), {cable: 1})

    def test_upload_bom_preview_saves_nothing_until_confirmed(self):
        drive, wire, cable = self._create_parts(3)
        url = reverse('bom:part-upload-bom', kwargs={'part_id': drive.id})
        self._import_file(url, {'file': self._bom_upload_file((wire, 15), header='part_number,quantity')})

        preview = self.client.post(url, {'file': self._bom_upload_file((cable, 3), header='part_number,quantity'), 'mode': 'replace'})
        self.assertEqual(self._line_counts(drive), {wire: 15})
        [assembly_change] = preview.context['assembly_changes']
        self.assertEqual(assembly_change['part_number'], drive.full_part_number())
        self.assertEqual([(line['change'], line['part_number']) for line in assembly_change['lines']],
                         [('removed', wire.full_part_number()), ('added', cable.full_part_number())])
        self.assertEqual([(count['number'], count['label']) for count in preview.context['change_counts']],
                         [(1, 'line added'), (1, 'line removed')])
        self.assertContains(preview, 'value="Import 2 changes"')

        self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token'], 'cancel': 'Cancel'})
        response = self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']}, follow=True)
        self.assertIn('This import preview has expired', self._upload_feedback(response))
        self.assertEqual(self._line_counts(drive), {wire: 15})

    def test_upload_bom_confirm_rejects_a_stale_preview(self):
        drive, wire = self._create_parts(2)
        url = reverse('bom:part-upload-bom', kwargs={'part_id': drive.id})
        self._import_file(url, {'file': self._bom_upload_file((wire, 1), header='part_number,quantity')})

        preview = self.client.post(url, {'file': self._bom_upload_file((wire, 5), header='part_number,quantity'), 'mode': 'replace'})
        wire_line = drive.latest().assembly.subparts.get()
        wire_line.count = 7
        wire_line.save()

        response = self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']})
        self.assertIn('The BOM changed after your preview', response.context['notice'])
        self.assertEqual(self._line_counts(drive), {wire: 7})

        self.client.post(reverse('bom:import-confirm'), {'token': response.context['token']})
        self.assertEqual(self._line_counts(drive), {wire: 5})

    def test_upload_bom_preview_notes_ignored_vendor_price_columns(self):
        drive, wire = self._create_parts(2)
        url = reverse('bom:part-upload-bom', kwargs={'part_id': drive.id})
        vendor_notice = 'Vendor price columns are ignored in a BOM import; use a vendor prices import.'

        preview = self.client.post(url, {'file': self._bom_upload_file((wire, 1), header='part_number,quantity')})
        self.assertNotIn(vendor_notice, preview.content.decode())

        preview = self.client.post(url, {'file': self._bom_upload_file((wire, 1, 'Digi-Key', '1.25'),
                                                                       header='part_number,quantity,seller,unit_cost')})
        self.assertIn(vendor_notice, preview.content.decode())
        self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']})
        self.assertEqual(self._line_counts(drive), {wire: 1})
        self.assertFalse(SellerPart.objects.filter(seller__organization=self.organization).exists())

    def _import_prices_file(self, *rows, header='part_number,seller,unit_cost'):
        return self._bom_upload_file(*rows, header=header)

    def _create_manufacturer_part(self, part, manufacturer_part_number, manufacturer_name='Murata'):
        manufacturer, _ = Manufacturer.objects.get_or_create(name=manufacturer_name, organization=self.organization)
        manufacturer_part = ManufacturerPart.objects.create(part=part, manufacturer_part_number=manufacturer_part_number,
                                                            manufacturer=manufacturer)
        part.primary_manufacturer_part = manufacturer_part
        part.save()
        return manufacturer_part

    def test_import_prices_creates_prices_for_existing_parts(self):
        by_number, by_mpn = self._create_parts(2)
        self._create_manufacturer_part(by_mpn, 'MPN-B')
        upload = {'file': self._import_prices_file(
            (by_number, 'MPN-A', 'Mouser', '1.25', ''), ('', 'MPN-B', 'Mouser', '2.50', '10'),
            header='part_number,manufacturer_part_number,seller,unit_cost,minimum_order_quantity')}

        preview = self.client.post(reverse('bom:import'), {'type': 'prices', **upload})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.context['errors'], [])
        changes = preview.context['changes']
        self.assertEqual([row['identifier'] for row in changes['created']],
                         [f'{by_number.full_part_number()} · Mouser · MOQ 1', f'{by_mpn.full_part_number()} · Mouser · MOQ 10'])
        self.assertEqual(changes['updated'], [])
        self.assertEqual(changes['sellers_created'], ['Mouser'])
        self.assertEqual(changes['manufacturer_parts_created'], [f'{by_number.full_part_number()}: MPN-A'])
        self.assertEqual(preview.context['change_counts'], [{'number': 2, 'label': 'new', 'kind': 'new'}])
        self.assertContains(preview, 'value="Import 2 changes"')
        self.assertFalse(SellerPart.objects.filter(seller__organization=self.organization).exists())
        self.assertFalse(Seller.objects.filter(organization=self.organization).exists())
        self.assertFalse(ManufacturerPart.objects.filter(part=by_number).exists())

        response = self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']}, follow=True)
        self.assertIn('Imported 2 rows: 2 prices created, 0 updated, 0 unchanged.', self._upload_feedback(response))
        by_number.refresh_from_db()
        self.assertEqual(by_number.primary_manufacturer_part.manufacturer_part_number, 'MPN-A')
        first = SellerPart.objects.get(manufacturer_part__part=by_number)
        self.assertEqual((first.seller.name, first.minimum_order_quantity, first.unit_cost.amount, str(first.unit_cost.currency)),
                         ('Mouser', 1, Decimal('1.25'), self.organization.currency))
        second = SellerPart.objects.get(manufacturer_part__part=by_mpn)
        self.assertEqual((second.minimum_order_quantity, second.unit_cost.amount, second.nre_cost.amount, second.data_source),
                         (10, Decimal('2.50'), Decimal('0'), None))
        self.assertEqual(Seller.objects.filter(organization=self.organization).count(), 1)

    def test_import_prices_rejects_unknown_and_ambiguous_parts_without_saving(self):
        known, first_twin, second_twin, removed = self._create_parts(4)
        self._create_manufacturer_part(known, 'MPN-K')
        self._create_manufacturer_part(first_twin, 'MPN-TWIN', 'Murata')
        self._create_manufacturer_part(second_twin, 'MPN-TWIN', 'Samsung')
        unknown_part_number = removed.full_part_number()
        removed.delete()
        url = reverse('bom:import')

        preview = self.client.post(url, {'type': 'prices', 'file': self._import_prices_file(
            (known, '', 'Mouser', '1.00'), (unknown_part_number, '', 'Mouser', '1.00'),
            ('', 'MPN-TWIN', 'Mouser', '1.00'), ('', 'MPN-MISSING', 'Mouser', '1.00'),
            header='part_number,manufacturer_part_number,seller,unit_cost')})
        self.assertIsNone(preview.context['token'])
        errors = ' '.join(preview.context['errors'])
        self.assertIn(f'Row 3: No part found with part number {unknown_part_number}.', errors)
        self.assertIn('Row 4: Manufacturer part number MPN-TWIN matches 2 parts', errors)
        self.assertIn('Row 5: No part found with manufacturer part number MPN-MISSING.', errors)
        self.assertFalse(SellerPart.objects.filter(seller__organization=self.organization).exists())
        self.assertFalse(Seller.objects.filter(organization=self.organization).exists())
        self.assertEqual(Part.objects.filter(organization=self.organization).count(), 3)

        preview = self.client.post(url, {'type': 'prices', 'file': self._import_prices_file(
            ('', 'MPN-TWIN', 'Samsung', 'Mouser', '1.00'),
            header='part_number,manufacturer_part_number,manufacturer_name,seller,unit_cost')})
        self.assertEqual([row['identifier'] for row in preview.context['changes']['created']],
                         [f'{second_twin.full_part_number()} · Mouser · MOQ 1'])

    def test_import_prices_updates_only_the_provided_fields(self):
        part, = self._create_parts(1)
        manufacturer_part = self._create_manufacturer_part(part, 'MPN-1')
        seller = Seller.objects.create(name='Mouser', organization=self.organization)
        price = create_a_fake_seller_part(seller, manufacturer_part, 1, 10, Decimal('1.00'), 14, Decimal('5.00'))
        price.seller_part_number = 'SPN-1'
        price.save()
        url = reverse('bom:import')

        preview = self.client.post(url, {'type': 'prices', 'file': self._import_prices_file(
            (part, 'mouser', '$2.00', '', ''), header='part_number,seller,unit_cost,seller_part_number,nre_cost')})
        updated = preview.context['changes']['updated']
        self.assertEqual([(row['identifier'], list(row['fields'])) for row in updated],
                         [(f'{part.full_part_number()} · Mouser · MOQ 1', ['unit_cost'])])
        self.assertEqual(preview.context['changes']['sellers_created'], [])
        self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']})
        price.refresh_from_db()
        self.assertEqual((price.unit_cost.amount, price.nre_cost.amount, price.seller_part_number, price.minimum_pack_quantity, price.lead_time_days),
                         (Decimal('2.00'), Decimal('5.00'), 'SPN-1', 10, 14))

        self._import_file(url, {'type': 'prices', 'file': self._import_prices_file(
            (part, 'Mouser', '1.50', '100', 'SPN-100'), header='part_number,seller,unit_cost,minimum_order_quantity,seller_part_number')})
        prices = SellerPart.objects.filter(manufacturer_part=manufacturer_part).order_by('minimum_order_quantity')
        self.assertEqual([(p.minimum_order_quantity, p.unit_cost.amount, p.seller_part_number, p.lead_time_days) for p in prices],
                         [(1, Decimal('2.00'), 'SPN-1', 14), (100, Decimal('1.50'), 'SPN-100', None)])

        preview = self.client.post(url, {'type': 'prices', 'file': self._import_prices_file((part, 'Mouser', '2.00'))})
        self.assertEqual(preview.context['changes'],
                         {'created': [], 'updated': [], 'unchanged': 1, 'sellers_created': [], 'manufacturer_parts_created': []})

    def test_import_prices_uses_the_default_seller_when_the_file_has_no_seller_column(self):
        part, bare = self._create_parts(2)
        self._create_manufacturer_part(part, 'MPN-1')
        url = reverse('bom:import')

        preview = self.client.post(url, {'type': 'prices', 'file': self._import_prices_file((part, '0.75'), header='part_number,unit_cost')})
        self.assertIn('Row 2: No vendor given', ' '.join(preview.context['errors']))
        self.assertFalse(SellerPart.objects.filter(seller__organization=self.organization).exists())

        response = self._import_file(url, {'type': 'prices', 'file': self._import_prices_file((part, '0.75'), header='part_number,unit_cost'),
                                          'default_seller': 'Arrow'})
        self.assertIn('Imported 1 row: 1 price created, 0 updated, 0 unchanged.', self._upload_feedback(response))
        price = SellerPart.objects.get(manufacturer_part__part=part)
        self.assertEqual((price.seller.name, price.unit_cost.amount, price.minimum_order_quantity), ('Arrow', Decimal('0.75'), 1))

        preview = self.client.post(url, {'type': 'prices', 'file': self._import_prices_file((bare, '0.75'), header='part_number,unit_cost'),
                                         'default_seller': 'Arrow'})
        self.assertIn('has no manufacturer part', ' '.join(preview.context['errors']))
        self.assertEqual(SellerPart.objects.filter(seller__organization=self.organization).count(), 1)

    def test_export_vendor_prices_round_trips_as_an_unchanged_import(self):
        first, second = self._create_parts(2)
        mouser = Seller.objects.create(name='Mouser', organization=self.organization)
        digikey = Seller.objects.create(name='Digi-Key', organization=self.organization)
        first_manufacturer_part = self._create_manufacturer_part(first, 'MPN-1')
        second_manufacturer_part = self._create_manufacturer_part(second, 'MPN-2', 'Samsung')
        create_a_fake_seller_part(mouser, first_manufacturer_part, 100, 10, Decimal('1190'), 14, Decimal('0'))
        create_a_fake_seller_part(mouser, first_manufacturer_part, 1, 1, Decimal('1500.5'), None, Decimal('25'))
        create_a_fake_seller_part(digikey, second_manufacturer_part, 1, 1, Decimal('0.0125'), 7, Decimal('0'))

        response = self.client.get(reverse('bom:export-vendor-prices'))
        self.assertEqual(response.status_code, 200)
        exported = response.content.decode()
        rows = list(csv.reader(io.StringIO(exported)))
        self.assertEqual(rows[0], ['part_number', 'manufacturer_name', 'manufacturer_part_number', 'seller', 'seller_part_number',
                                   'unit_cost', 'minimum_order_quantity', 'nre_cost', 'minimum_pack_quantity', 'lead_time_days'])
        self.assertEqual([row[:4] + row[6:7] for row in rows[1:]],
                         [[first.full_part_number(), 'Murata', 'MPN-1', 'Mouser', '1'],
                          [first.full_part_number(), 'Murata', 'MPN-1', 'Mouser', '100'],
                          [second.full_part_number(), 'Samsung', 'MPN-2', 'Digi-Key', '1']])
        self.assertNotIn('$', exported)
        self.assertEqual((Decimal(rows[2][5]), Decimal(rows[2][7]), rows[2][8], rows[2][9], rows[1][9]), (Decimal('1190'), Decimal('0'), '10', '14', ''))
        self.assertEqual(detect_import_kind(read_csv_header_names(response.content)), 'prices')

        import_form, committed = run_import(self.organization, 'prices', response.content, {'default_seller': ''})
        self.assertFalse(committed)
        self.assertEqual(import_form.errors, {})
        self.assertEqual(import_form.changes(),
                         {'created': [], 'updated': [], 'unchanged': 3, 'sellers_created': [], 'manufacturer_parts_created': []})
        import_form, committed = run_import(self.organization, 'prices', response.content, {'default_seller': ''},
                                            expected_changes_digest=import_form.changes_digest())
        self.assertTrue(committed)
        self.assertEqual(SellerPart.objects.filter(seller__organization=self.organization).count(), 3)

        preview = self.client.post(reverse('bom:import'),
                                   {'type': 'prices', 'file': SimpleUploadedFile('prices.csv', response.content, content_type='text/csv')})
        self.assertEqual(preview.context['change_counts'], [{'number': 3, 'label': 'unchanged', 'kind': 'unchanged'}])
        self.assertContains(preview, '3 rows match what')

        template_rows = list(csv.reader(io.StringIO(self.client.get(reverse('bom:import-template-prices')).content.decode())))
        self.assertEqual(template_rows, rows[:3])

    def test_import_page_offers_every_type_and_preselects_from_the_query_string(self):
        response = self.client.get(reverse('bom:import'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([choice[1] for choice in response.context['import_type_choices']],
                         ['Detect automatically', 'Parts', 'Vendor prices', 'Bill of materials'])
        self.assertEqual(response.context['selected_type'], 'detect')
        for import_type in ('parts', 'prices', 'bom'):
            response = self.client.get(reverse('bom:import'), {'type': import_type})
            self.assertEqual(response.context['selected_type'], import_type)
            self.assertContains(response, f'value="{import_type}" checked')
        self.assertEqual(self.client.get(reverse('bom:import'), {'type': 'unknown'}).context['selected_type'], 'detect')

    def test_import_page_fills_in_the_assembly_from_the_query_string(self):
        response = self.client.get(reverse('bom:import'), {'type': 'bom', 'parent': '100-0001-00'})
        self.assertContains(response, 'value="100-0001-00"')
        self.assertNotContains(response, 'id="import-mode" hidden')
        self.assertContains(self.client.get(reverse('bom:import'), {'type': 'bom'}), 'id="import-mode" hidden')

    def test_import_page_detects_the_type_from_the_file_columns(self):
        drive, wire = self._create_parts(2)
        self._create_manufacturer_part(wire, 'MPN-W')
        create_a_fake_seller_part(Seller.objects.create(name='Mouser', organization=self.organization), wire.primary_manufacturer_part, 1, 1, Decimal('0.5'), 7, Decimal('0'))
        exports = {
            'parts': self.client.get(reverse('bom:export-part-list')).content,
            'prices': self.client.get(reverse('bom:export-vendor-prices')).content,
            'bom': self._bom_upload_file((0, drive, 1), (1, wire, 2)).read(),
        }
        for kind, csv_bytes in exports.items():
            preview = self.client.post(reverse('bom:import'), {'type': 'detect', 'file': SimpleUploadedFile(f'{kind}.csv', csv_bytes, content_type='text/csv')})
            self.assertEqual((preview.context['kind'], preview.context['errors']), (kind, []), kind)
            self.assertEqual(preview.context['title'], f'Review {IMPORT_LABELS[kind]}')
            self.assertEqual(preview.context['return_url'], f"{reverse('bom:import')}?type={kind}")

    def test_import_page_without_a_file_shows_the_page_again(self):
        response = self.client.post(reverse('bom:import'), {'type': 'prices'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['selected_type'], 'prices')
        self.assertIn('Choose a CSV file to import.', self._upload_feedback(response))

    def test_old_upload_urls_redirect_to_the_import_page(self):
        import_url = reverse('bom:import')
        for url_name, target in (('upload-parts', f'{import_url}?type=parts'), ('upload-bom', f'{import_url}?type=bom'),
                                 ('upload-parts-help', f'{import_url}#parts-columns')):
            response = self.client.get(reverse(f'bom:{url_name}'))
            self.assertEqual((response.status_code, response['Location']), (301, target), url_name)

    def test_import_confirm_with_an_expired_token_redirects_to_the_import_page(self):
        response = self.client.post(reverse('bom:import-confirm'), {'token': 'expired'})
        self.assertRedirects(response, reverse('bom:import'))

    def test_import_template_prices_uses_placeholders_when_the_organization_has_no_prices(self):
        create_some_fake_part_classes(self.organization)
        rows = list(csv.reader(io.StringIO(self.client.get(reverse('bom:import-template-prices')).content.decode())))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][0], 'part_number')
        self.assertEqual(rows[1][3:7], ['Digi-Key', '490-1234-1-ND', '0.0125', '1'])
        for row in rows[1:]:
            Part.parse_part_number(row[0], self.organization)

    def test_import_parts_updates_existing_parts_by_part_number_and_manufacturer_part_number(self):
        by_number, by_mpn = self._create_parts(2)
        PartRevision.objects.create(part=by_number, revision='2')
        self._create_manufacturer_part(by_mpn, 'MPN-B')
        url = reverse('bom:upload-parts')

        preview = self.client.post(url, {'file': self._bom_upload_file(
            (by_number, '', 'First'), ('', 'MPN-B', 'Second'), header='part_number,manufacturer_part_number,description')})
        self.assertEqual(preview.context['errors'], [])
        self.assertEqual(preview.context['changes']['created'], [])
        self.assertEqual([(row['identifier'], row['fields']) for row in preview.context['changes']['updated']],
                         [(by_number.full_part_number(), {'description': ('', 'First')}),
                          (by_mpn.full_part_number(), {'description': ('', 'Second')})])
        self.assertEqual(preview.context['change_counts'], [{'number': 2, 'label': 'updated', 'kind': 'updated'}])
        self.assertEqual([revision.description for revision in by_number.revisions().order_by('revision')], ['', ''])

        response = self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']}, follow=True)
        self.assertIn('Imported 2 rows: 0 parts created, 2 updated, 0 unchanged.', self._upload_feedback(response))
        # Without a revision column the latest revision is the one updated.
        self.assertEqual([revision.description for revision in by_number.revisions().order_by('revision')], ['', 'First'])
        self.assertEqual(by_mpn.latest().description, 'Second')
        self.assertEqual(Part.objects.filter(organization=self.organization).count(), 2)

        response = self._import_file(url, {'file': self._bom_upload_file(
            (by_mpn, 'Samsung', 'MPN-C'), header='part_number,manufacturer_name,manufacturer_part_number')})
        self.assertIn(f'{by_mpn.full_part_number()} already had a manufacturer part', self._upload_feedback(response))
        by_mpn.refresh_from_db()
        self.assertEqual(by_mpn.primary_manufacturer_part.manufacturer_part_number, 'MPN-B')
        self.assertEqual(sorted(by_mpn.manufacturer_parts().values_list('manufacturer_part_number', flat=True)), ['MPN-B', 'MPN-C'])

    def test_import_parts_updates_the_named_revision_or_creates_it(self):
        part, = self._create_parts(1)
        PartRevision.objects.create(part=part, revision='2', description='Second')
        url = reverse('bom:upload-parts')

        preview = self.client.post(url, {'file': self._bom_upload_file(
            (part, '1', 'First'), (part, '3', 'Third'), header='part_number,revision,description')})
        self.assertEqual(preview.context['errors'], [])
        self.assertEqual([row['fields'] for row in preview.context['changes']['updated']],
                         [{'description': ('', 'First')}, {'revision': (None, '3'), 'description': (None, 'Third')}])
        self.assertEqual(part.revisions().count(), 2)

        self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']})
        self.assertEqual({revision.revision: revision.description for revision in part.revisions()},
                         {'1': 'First', '2': 'Second', '3': 'Third'})
        self.assertEqual(part.revisions().get(revision='3').assembly.subparts.count(), 0)

    def test_import_parts_keeps_released_revision_fields_but_updates_its_vendor_price(self):
        part, = self._create_parts(1)
        manufacturer_part = self._create_manufacturer_part(part, 'MPN-1')
        seller = Seller.objects.create(name='Mouser', organization=self.organization)
        price = create_a_fake_seller_part(seller, manufacturer_part, 1, 1, Decimal('1.00'), None, Decimal('0'))
        revision = part.latest()
        revision.description = 'Released widget'
        revision.configuration = constants.CONFIGURATION_TYPE_RELEASED
        revision.save()
        url = reverse('bom:upload-parts')

        preview = self.client.post(url, {'file': self._bom_upload_file(
            (part, 'Renamed', 'Mouser', '2.00'), header='part_number,description,seller,unit_cost')})
        self.assertEqual(preview.context['errors'], [])
        self.assertEqual(preview.context['warnings'],
                         [f'Row 2: {part.full_part_number()} revision 1 is Released; description left unchanged. '
                          'Create a new revision to change them.'])
        self.assertEqual([row['fields'] for row in preview.context['changes']['updated']],
                         [{'Mouser MOQ 1 unit_cost': (Decimal('1.00'), Decimal('2.00'))}])

        self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']})
        price.refresh_from_db()
        revision.refresh_from_db()
        self.assertEqual((price.unit_cost.amount, revision.description), (Decimal('2.00'), 'Released widget'))

    def test_import_parts_upserts_vendor_prices_and_leaves_blank_cells_alone(self):
        part, = self._create_parts(1)
        revision = part.latest()
        revision.description = 'Keep me'
        revision.save()
        url = reverse('bom:upload-parts')
        header = 'part_number,description,manufacturer_name,manufacturer_part_number,seller,seller_part_number,unit_cost,minimum_order_quantity,lead_time_days'
        row = (part, '', 'Murata', 'MPN-1', 'Digi-Key', 'DK-1', '$0.50', '100', '7')

        preview = self.client.post(url, {'file': self._bom_upload_file(row, header=header)})
        self.assertEqual(preview.context['errors'], [])
        self.assertEqual(preview.context['changes']['sellers_created'], ['Digi-Key'])
        self.assertEqual(preview.context['changes']['manufacturer_parts_created'], [f'{part.full_part_number()}: Murata MPN-1'])
        self.assertEqual(list(preview.context['changes']['updated'][0]['fields']),
                         ['manufacturer_part', 'Digi-Key MOQ 100 unit_cost', 'Digi-Key MOQ 100 lead_time_days',
                          'Digi-Key MOQ 100 seller_part_number'])
        self.assertFalse(ManufacturerPart.objects.filter(part=part).exists())
        self.assertFalse(Seller.objects.filter(organization=self.organization).exists())

        response = self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']}, follow=True)
        self.assertIn('Imported 1 row: 0 parts created, 1 updated, 0 unchanged.', self._upload_feedback(response))
        part.refresh_from_db()
        self.assertEqual((part.latest().description, part.primary_manufacturer_part.manufacturer_part_number), ('Keep me', 'MPN-1'))
        price = SellerPart.objects.get(manufacturer_part__part=part)
        self.assertEqual((price.seller.name, price.seller_part_number, price.unit_cost.amount, price.minimum_order_quantity, price.lead_time_days),
                         ('Digi-Key', 'DK-1', Decimal('0.50'), 100, 7))

        preview = self.client.post(url, {'file': self._bom_upload_file(row, header=header)})
        self.assertEqual(preview.context['changes'],
                         {'created': [], 'updated': [], 'unchanged': 1, 'sellers_created': [], 'manufacturer_parts_created': []})

    def test_vendor_prices_import_matches_parts_numbered_before_the_current_format(self):
        if self.organization.number_scheme != constants.NUMBER_SCHEME_SEMI_INTELLIGENT or not self.organization.number_variation_len:
            self.skipTest('Only semi-intelligent numbers with a variation can predate the format.')
        part, = self._create_parts(1)
        Part.objects.filter(id=part.id).update(number_variation='1')  # shorter than the organization's variation length
        part.refresh_from_db()
        self._create_manufacturer_part(part, 'MPN-LEGACY')

        preview = self.client.post(reverse('bom:import'), {
            'type': 'prices', 'file': self._import_prices_file((part.full_part_number(), 'Mouser', '2.50'))})

        self.assertEqual(preview.context['errors'], [])
        self.assertEqual([row['identifier'] for row in preview.context['changes']['created']],
                         [f'{part.full_part_number()} · Mouser · MOQ 1'])

    def test_export_part_list_round_trips_as_an_unchanged_import(self):
        _, voltage, _, _, _ = create_some_fake_part_revision_property_definitions(self.organization, some_required=False)
        volts = create_some_fake_unit_definitions(self.organization)[0]
        first, second = self._create_parts(2)
        if first.number_class is not None:
            first.number_class.property_definitions.add(voltage)
        manufacturer_part = self._create_manufacturer_part(first, 'MPN-1')
        seller = Seller.objects.create(organization=self.organization, name='Arrow')
        SellerPart.objects.create(manufacturer_part=manufacturer_part, seller=seller, unit_cost=Money('1.25', 'USD'),
                                  nre_cost=Money(0, 'USD'), minimum_order_quantity=10)
        revision = first.latest()
        revision.description = 'Widget, 3.3V'
        revision.save()
        PartRevisionProperty.objects.create(part_revision=revision, property_definition=voltage, value_raw='3.30', unit_definition=volts)

        exported = self.client.get(reverse('bom:export-part-list')).content
        header = exported.decode().splitlines()[0].split(',')
        self.assertIn('property_voltage_unit', header)
        self.assertIn('Arrow', exported.decode())
        preview = self.client.post(reverse('bom:upload-parts'),
                                   {'file': SimpleUploadedFile('parts.csv', exported, content_type='text/csv')})
        self.assertEqual(preview.context['errors'], [])
        self.assertEqual(preview.context['warnings'], [])
        self.assertEqual(preview.context['changes'],
                         {'created': [], 'updated': [], 'unchanged': 2, 'sellers_created': [], 'manufacturer_parts_created': []})

        response = self._import_file(reverse('bom:upload-parts'),
                                     {'file': SimpleUploadedFile('parts.csv', exported.replace(b'3.30', b'5'), content_type='text/csv')})
        self.assertIn('Imported 2 rows: 0 parts created, 1 updated, 1 unchanged.', self._upload_feedback(response))
        self.assertEqual(revision.properties.get(property_definition=voltage).value_raw, '5')
        self.assertEqual(Part.objects.filter(organization=self.organization).count(), 2)

    def test_export_part_list_puts_each_vendor_price_under_its_own_manufacturer_part(self):
        part, = self._create_parts(1)
        alternate = self._create_manufacturer_part(part, 'MPN-ALT', manufacturer_name='Yageo')
        primary = self._create_manufacturer_part(part, 'MPN-PRIMARY')
        for manufacturer_part, seller_name, unit_cost in ((primary, 'Arrow', '1.25'), (alternate, 'Digi-Key', '0.75')):
            SellerPart.objects.create(manufacturer_part=manufacturer_part, unit_cost=Money(unit_cost, 'USD'),
                                      seller=Seller.objects.create(organization=self.organization, name=seller_name),
                                      nre_cost=Money(0, 'USD'), minimum_order_quantity=1)

        exported = self.client.get(reverse('bom:export-part-list')).content
        rows = list(csv.DictReader(io.StringIO(exported.decode())))
        self.assertEqual({row['seller']: (row['manufacturer_name'], row['manufacturer_part_number']) for row in rows},
                         {'Arrow': ('Murata', 'MPN-PRIMARY'), 'Digi-Key': ('Yageo', 'MPN-ALT')})

        preview = self.client.post(reverse('bom:upload-parts'),
                                   {'file': SimpleUploadedFile('parts.csv', exported, content_type='text/csv')})
        self.assertEqual(preview.context['changes'],
                         {'created': [], 'updated': [], 'unchanged': 2, 'sellers_created': [], 'manufacturer_parts_created': []})

        ManufacturerPart.objects.filter(part=part).delete()
        self._import_file(reverse('bom:upload-parts'), {'file': SimpleUploadedFile('parts.csv', exported, content_type='text/csv')})
        part.refresh_from_db()
        self.assertEqual(part.primary_manufacturer_part.manufacturer_part_number, 'MPN-PRIMARY')
        self.assertEqual({(seller_part.seller.name, seller_part.manufacturer_part.manufacturer_part_number, seller_part.unit_cost.amount)
                          for seller_part in part.seller_parts()},
                         {('Arrow', 'MPN-PRIMARY', Decimal('1.25')), ('Digi-Key', 'MPN-ALT', Decimal('0.75'))})

    def test_upload_bom_keeps_missing_lines_when_a_row_is_skipped(self):
        drive, wire, cable = self._create_parts(3)
        self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': drive.id}),
                         {'file': self._bom_upload_file((wire, 15), header='part_number,quantity')})

        uploaded = self._bom_upload_file((cable, '', 1), ('', 'NONEXISTENT-MPN', 1),
                                         header='part_number,manufacturer_part_number,quantity')
        form = BOMCSVForm({'mode': 'replace'}, {'file': uploaded}, parent_part=drive, organization=self.organization)
        self.assertFalse(form.is_valid())

        self.assertEqual(self._line_counts(drive), {wire: 15, cable: 1})
        self.assertTrue(any('because some of its rows were skipped' in warning for warning in form.warnings), form.warnings)

    def test_upload_bom_adds_released_parts_without_changing_them(self):
        panel, drive, wire, cable = self._create_parts(4)
        url = reverse('bom:upload-bom')
        self._import_file(url, {'file': self._bom_upload_file((0, panel, 1), (1, drive, 1), (2, cable, 1))})
        for part in (drive, wire):
            part_revision = part.latest()
            part_revision.configuration = constants.CONFIGURATION_TYPE_RELEASED
            part_revision.save()
        wire_description = wire.latest().description

        header = 'level,part_number,quantity,description,manufacturer_name,manufacturer_part_number'
        response = self._import_file(url, {'file': self._bom_upload_file(
            (0, panel, 1, '', '', ''), (1, drive, 2, '', '', ''), (2, wire, 5, '', '', ''),
            (1, wire, 3, 'Changed description', 'NewCo', 'NEWCO-1'), header=header)})

        self.assertEqual(self._line_counts(panel), {drive: 2, wire: 3})
        self.assertEqual(self._line_counts(drive), {cable: 1})
        self.assertEqual(wire.latest().description, wire_description)
        self.assertFalse(Manufacturer.objects.filter(name='NewCo', organization=self.organization).exists())
        self.assertIn(f'Skipped the rows beneath {drive.full_part_number()} because its revision is Released',
                      self._upload_feedback(response))

        self._import_file(url, {'file': self._bom_upload_file((0, panel, 1), (1, wire, 4))})
        self.assertEqual(self._line_counts(panel), {wire: 4})

    def test_upload_bom_skips_obsolete_parts(self):
        drive, wire, cable = self._create_parts(3)
        url = reverse('bom:part-upload-bom', kwargs={'part_id': drive.id})
        self._import_file(url, {'file': self._bom_upload_file((wire, 1), header='part_number,quantity')})
        wire_revision = wire.latest()
        wire_revision.configuration = constants.CONFIGURATION_TYPE_OBSOLETE
        wire_revision.save()

        preview = self.client.post(url, {'file': self._bom_upload_file((wire, 5), (cable, 1), header='part_number,quantity'),
                                         'mode': 'replace'})
        self.assertIn(f'Skipped {wire.full_part_number()} because the existing revision is Obsolete',
                      self._upload_feedback(preview))
        self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']})
        self.assertEqual(self._line_counts(drive), {wire: 1, cable: 1})

    def test_upload_bom_row_without_a_revision_uses_the_latest_revision(self):
        drive, wire, cable = self._create_parts(3)
        wire_latest = PartRevision.objects.create(part=wire, revision='2')
        new_part_number = cable.full_part_number()
        cable.delete()

        self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': drive.id}),
                          {'file': self._bom_upload_file((wire, 2), (new_part_number, 1), header='part_number,quantity')})

        lines = {line.part_revision: line.count for line in drive.latest().assembly.subparts.all()}
        created = PartRevision.objects.get(part__organization=self.organization, part__number_item=cable.number_item)
        self.assertEqual(lines, {wire_latest: 2, created: 1})
        self.assertEqual(created.revision, '1')
        self.assertEqual([revision.revision for revision in wire.revisions().order_by('id')], ['1', '2'])

    def test_upload_bom_with_properties(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        # Test OK upload
        test_file = 'test_full_bom.csv'
        with open(f'{TEST_FILES_DIR}/{test_file}') as test_csv:
            response = self._import_file(reverse('bom:upload-bom'), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

    def test_part_upload_bom_corner_cases(self):
        create_some_fake_part_revision_property_definitions(self.organization, False)
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        with open(f'{TEST_FILES_DIR}/test_bom_3_recursion.csv') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': p1.id}), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

        errors = response.context['errors']
        self.assertEqual(len(errors), 1)
        self.assertIn("recursion", errors[0])

        with open(f'{TEST_FILES_DIR}/test_bom_4_no_part_rev.csv') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': p1.id}), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertNotEqual(msg.tags, "error", msg.message)  # Should be OK since we will default revision to 1

    def test_export_part_list(self):
        create_some_fake_parts(organization=self.organization)

        response = self.client.post(reverse('bom:export-part-list'))
        self.assertEqual(response.status_code, 200)

    def test_create_edit_part_class(self):
        part_class_code = 978
        part_class_form_data = {
            'submit-part-class-create': '',
            'code': part_class_code,
            'name': 'test part name',
            'comment': 'this test part class description!'
        }

        response = self.client.post(reverse('bom:settings'), part_class_form_data)
        self.assertEqual(response.status_code, 200)

        part_classes = PartClass.objects.filter(code=part_class_code)
        self.assertEqual(part_classes.count(), 1)
        part_class = part_classes[0]

        # Test edit with property definitions
        _, prop_def, _, _, _ = create_some_fake_part_revision_property_definitions(self.organization, False)
        part_class_form_data['name'] = 'edited test part name'
        part_class_form_data.update({
            'prop-def-TOTAL_FORMS': '1',
            'prop-def-INITIAL_FORMS': '0',
            'prop-def-MIN_NUM_FORMS': '0',
            'prop-def-MAX_NUM_FORMS': '1000',
            'prop-def-0-property_definition': prop_def.id,
        })

        response = self.client.post(reverse('bom:part-class-edit', kwargs={'part_class_id': part_class.id}), part_class_form_data)
        self.assertEqual(response.status_code, 302)

        part_class.refresh_from_db()
        self.assertEqual(part_class.name, part_class_form_data['name'])
        self.assertEqual(part_class.property_definitions.count(), 1)
        prop_def = part_class.property_definitions.first()
        self.assertEqual(prop_def.name, 'Voltage')

        # Test deleting property definition
        part_class_form_data.update({
            'prop-def-INITIAL_FORMS': '1',
            'prop-def-0-property_definition': prop_def.id,
            'prop-def-0-DELETE': 'on',
        })
        response = self.client.post(reverse('bom:part-class-edit', kwargs={'part_class_id': part_class.id}),
                                    part_class_form_data)
        self.assertEqual(response.status_code, 302)
        part_class.refresh_from_db()
        self.assertEqual(part_class.property_definitions.count(), 0)

    def test_create_part(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        new_part_mpn = 'STM32F401-NEW-PART'
        new_part_form_data = {
            'manufacturer_part_number': new_part_mpn,
            'manufacturer': p1.primary_manufacturer_part.manufacturer.id,
            'number_class': str(p1.number_class),
            'number_item': '',
            'number_variation': '',
            'configuration': 'D',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        try:
            created_part_id = response.url[6:-1]
            created_part = Part.objects.get(id=created_part_id)
        except IndexError:
            self.assertFalse(True, "Part maybe not created? Url looks like: {}".format(response.url))

        self.assertEqual(created_part.latest().description, 'IC, MCU 32 Bit')
        self.assertEqual(created_part.manufacturer_parts().first().manufacturer_part_number, new_part_mpn)

        new_part_form_data = {
            'manufacturer_part_number': 'STM32F401',
            'manufacturer': p1.primary_manufacturer_part.manufacturer.id,
            'number_class': str(p1.number_class),
            'number_item': '9999',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        if self.organization.number_variation_len > 0:
            new_part_form_data['number_variation'] = '01'

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        new_part_form_data = {
            'manufacturer_part_number': '',
            'manufacturer': '',
            'number_class': str(p1.number_class),
            'number_item': '',
            'number_variation': '',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        new_part_form_data = {
            'manufacturer_part_number': '',
            'manufacturer': '',
            'number_class': str(p1.number_class),
            'number_item': '1234',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        if self.organization.number_variation_len > 0:
            new_part_form_data['number_variation'] = 'AZ'

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        new_part_form_data = {
            'manufacturer_part_number': '',
            'manufacturer': '',
            'number_class': str(p1.number_class),
            'number_item': '1235',
            'number_variation': '',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        # fail nicely - if manufacturer part number exists, so should a manufacturer
        new_part_form_data = {
            'manufacturer_part_number': 'ABC123',
            'manufacturer': '',
            'number_class': str(p1.number_class),
            'number_item': '',
            'number_variation': '',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 200)

        # Make sure only one part shows up
        response = self.client.get(reverse('bom:home'))
        self.assertEqual(response.status_code, 200)
        decoded_content = response.content.decode('utf-8')
        main_content = decoded_content[decoded_content.find('<main>')+len('<main>'):decoded_content.rfind('</main>')]

        occurances = [m.start() for m in finditer(p1.full_part_number(), main_content)]
        self.assertEqual(len(occurances), 1)

    def test_create_part_with_image(self):
        from PIL import Image

        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        buffer = io.BytesIO()
        Image.new('RGB', (8, 8), color='red').save(buffer, format='PNG')
        image = SimpleUploadedFile('part.png', buffer.getvalue(), content_type='image/png')

        new_part_form_data = {
            'configuration': 'D',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
            'image': image,
        }
        if self.organization.number_scheme == constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
            new_part_form_data['number_class'] = str(p1.number_class)
            new_part_form_data['number_item'] = ''
            new_part_form_data['number_variation'] = ''
        else:
            new_part_form_data['number_item'] = 'IMG-PART'

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        created_part = Part.objects.get(id=response.url[6:-1])
        self.assertTrue(created_part.image)
        self.assertTrue(created_part.image.name.startswith('part_images/'))

        # The part-info page should render the uploaded picture.
        response = self.client.get(response.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(created_part.image.url, response.content.decode('utf-8'))

        # Removing the picture clears the field and deletes the file from storage.
        image_storage = created_part.image.storage
        image_name = created_part.image.name
        response = self.client.post(reverse('bom:part-image-delete', kwargs={'part_id': created_part.id}))
        self.assertEqual(response.status_code, 302)
        created_part.refresh_from_db()
        self.assertFalse(created_part.image)
        self.assertFalse(image_storage.exists(image_name))

    def test_part_image_upload_replace_remove(self):
        from PIL import Image

        def make_image(color):
            buffer = io.BytesIO()
            Image.new('RGB', (8, 8), color=color).save(buffer, format='PNG')
            return SimpleUploadedFile(f'{color}.png', buffer.getvalue(), content_type='image/png')

        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        # Upload
        response = self.client.post(reverse('bom:part-image-upload', kwargs={'part_id': p1.id}),
                                    {'image': make_image('red')})
        self.assertEqual(response.status_code, 302)
        p1.refresh_from_db()
        self.assertTrue(p1.image)
        first_name = p1.image.name
        self.assertTrue(p1.image.storage.exists(first_name))

        # Part page renders the editable thumbnail and the modal upload form.
        response = self.client.get(reverse('bom:part-info', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode('utf-8')
        self.assertIn('part-image-modal', body)
        self.assertIn(p1.image.url, body)

        # Replace: new file is stored and the previous one is removed from storage.
        storage = p1.image.storage
        response = self.client.post(reverse('bom:part-image-upload', kwargs={'part_id': p1.id}),
                                    {'image': make_image('blue')})
        self.assertEqual(response.status_code, 302)
        p1.refresh_from_db()
        self.assertNotEqual(p1.image.name, first_name)
        self.assertTrue(storage.exists(p1.image.name))
        self.assertFalse(storage.exists(first_name))

        # Remove
        second_name = p1.image.name
        response = self.client.post(reverse('bom:part-image-delete', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 302)
        p1.refresh_from_db()
        self.assertFalse(p1.image)
        self.assertFalse(storage.exists(second_name))

    def test_create_part_variation(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        new_part_mpn = 'STM32F401-NEW-PART'
        new_part_form_data = {
            'manufacturer_part_number': new_part_mpn,
            'manufacturer': p1.primary_manufacturer_part.manufacturer.id,
            'number_class': (p1.number_class),
            'number_item': '2000',
            'number_variation': '01',
            'configuration': 'D',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        new_part_form_data['number_variation'] = '02'
        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        # Part should be created because the variation is different, redirect means part was created
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        # Part should NOT be created because the variation is the same, 200 means error
        self.assertEqual(response.status_code, 200)
        self.assertTrue('error' in str(response.content))
        self.assertTrue('already in use' in str(response.content))

    def test_create_part_no_manufacturer_part(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        new_part_mpn = 'STM32F401-NEW-PART'
        new_part_form_data = {
            'manufacturer_part_number': '',
            'manufacturer': '',
            'number_class': str(p1.number_class),
            'number_item': '2000',
            'configuration': 'D',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        number_variation = None
        if self.organization.number_variation_len > 0:
            number_variation = '01'
            new_part_form_data['number_variation'] = number_variation

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        part = Part.objects.get(number_class=p1.number_class.id, number_item='2000', number_variation=number_variation)
        self.assertEqual(len(part.manufacturer_parts()), 0)

    def test_part_edit(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.get(reverse('bom:part-edit', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 200)

        edit_part_form_data = {
            'number_class': str(p1.number_class),
            'number_item': '',
            'number_variation': '',
        }

        response = self.client.post(reverse('bom:part-edit', kwargs={'part_id': p1.id}), edit_part_form_data)
        self.assertEqual(response.status_code, 302)

    def test_part_delete(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(reverse('bom:part-delete', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 302)

    def test_add_obsolete_subpart_shows_error(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        obsolete_revision = p2.latest()
        obsolete_revision.configuration = constants.CONFIGURATION_TYPE_OBSOLETE
        obsolete_revision.save()

        form_data = {'subpart_part_number': p2.full_part_number(), 'count': 1, 'reference': '', 'do_not_load': False}
        response = self.client.post(reverse('bom:part-add-subpart', kwargs={'part_id': p1.id, 'part_revision_id': p1.latest().id, }), form_data, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Obsolete parts cannot be added to new BOMs.')
        self.assertFalse(p1.latest().assembly.subparts.filter(part_revision=obsolete_revision).exists())

    def test_add_subpart(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        # Submit with no form data
        response = self.client.post(reverse('bom:part-add-subpart', kwargs={'part_id': p1.id, 'part_revision_id': p1.latest().id, }))
        self.assertEqual(response.status_code, 302)

        # Test adding two of the same subparts that also have assemblies. Make sure quantity gets incremented, and not 2 parts that are the same added
        form_data = {'subpart_part_number': p2.full_part_number(), 'count': 3, 'reference': '', 'do_not_load': False}
        response = self.client.post(reverse('bom:part-add-subpart', kwargs={'part_id': p3.id, 'part_revision_id': p3.latest().id, }), form_data)
        self.assertEqual(response.status_code, 302)

        # Below - make sure quantity gets incremented, not that there are > 1 parts
        repeat_part_revision = p2.latest()
        parts_p2 = 0
        qty_p2 = 0
        indented_bom = p3.latest().indented()
        for _, p in indented_bom.parts.items():
            if p.part_revision == repeat_part_revision:
                parts_p2 += 1
                qty_p2 = p.quantity
        self.assertEqual(1, parts_p2)
        self.assertEqual(7, qty_p2)

        # Test adding a third, but make it DNL
        form_data = {'subpart_part_number': p2.full_part_number(), 'count': 3, 'reference': '', 'do_not_load': True}
        response = self.client.post(reverse('bom:part-add-subpart', kwargs={'part_id': p3.id, 'part_revision_id': p3.latest().id, }), form_data)
        self.assertEqual(response.status_code, 302)

        # Below - make sure quantity gets incremented, not that there are > 1 parts
        repeat_part_revision = p2.latest()
        parts_p2 = 0
        qty_p2_load = 0
        qty_p2_do_not_load = 0
        indented_bom = p3.latest().indented()
        for _, p in indented_bom.parts.items():
            if p.part_revision == repeat_part_revision:
                parts_p2 += 1
            if p.part_revision == repeat_part_revision and p.do_not_load:
                qty_p2_do_not_load += p.quantity
            elif p.part_revision == repeat_part_revision:
                qty_p2_load += p.quantity

        self.assertEqual(2, parts_p2)
        self.assertEqual(3, qty_p2_do_not_load)
        self.assertEqual(7, qty_p2_load)

    def test_add_subpart_infinite_recursion(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        # Test preventing infinite recursion
        form_data = {'subpart_part_number': p3.full_part_number(), 'count': 3, 'reference': '', 'do_not_load': False}
        response = self.client.post(reverse('bom:part-add-subpart', kwargs={'part_id': p3.id, 'part_revision_id': p3.latest().id, }), form_data)
        self.assertEqual(response.status_code, 302)
        found_error = False
        rejected_add = False
        for m in response.wsgi_request._messages:
            if 'Added' in str(m):
                found_error = True
            if "Infinite recursion!" in str(m):
                rejected_add = True
        self.assertFalse(found_error)
        self.assertTrue(rejected_add)

        # Test preventing infinite recursion - Check that a subpart doesnt exist in a parent's parent assy / deep recursion
        # p3 has p2 in its assy, dont let p2 add p3 to it
        form_data = {'subpart_part_number': p3.full_part_number(), 'count': 3, 'reference': '', 'do_not_load': False}
        response = self.client.post(reverse('bom:part-add-subpart', kwargs={'part_id': p2.id, 'part_revision_id': p2.latest().id, }), form_data)
        self.assertEqual(response.status_code, 302)
        found_error = False
        rejected_add = False
        for m in response.wsgi_request._messages:
            if 'Added' in str(m):
                found_error = True
            if "Infinite recursion!" in str(m):
                rejected_add = True
        self.assertFalse(found_error)
        self.assertTrue(rejected_add)

    def test_remove_subpart(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        subpart = p3.latest().assembly.subparts.first()

        response = self.client.post(
            reverse('bom:part-remove-subpart',
                    kwargs={'part_id': p3.id, 'subpart_id': subpart.id, 'part_revision_id': p3.latest().id, }))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(p3.latest().assembly.subparts.filter(id=subpart.id).exists())

    def test_remove_all_subparts(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        part = p3
        part_revision = part.latest()

        subparts = part_revision.assembly.subparts.all()
        subpart_ids = list(subparts.values_list('id', flat=True))

        response = self.client.post(
            reverse('bom:part-remove-all-subparts', kwargs={'part_id': part.id, 'part_revision_id': part_revision.id}))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(0, len(part_revision.assembly.subparts.all()))

        subparts = Subpart.objects.filter(id__in=subpart_ids)
        self.assertEqual(0, len(subparts))

    def test_upload_parts(self):
        create_some_fake_part_classes(self.organization)

        # Should pass
        with open(f'{TEST_FILES_DIR}/test_new_parts.csv') as test_csv:
            response = self._import_file(reverse('bom:upload-parts'), {'file': test_csv})
        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertEqual(msg.tags, 'info')
        new_part_count = Part.objects.all().count()
        self.assertEqual(new_part_count, 4)

        # Part revs should be created for each part
        for p in Part.objects.all():
            self.assertIsNotNone(p.latest())

        # Should fail because class doesn't exist
        with open(f'{TEST_FILES_DIR}/test_new_parts_2.csv') as test_csv:
            response = self._import_file(reverse('bom:upload-parts'), {'file': test_csv})
        self.assertIsNone(response.context['token'])
        self.assertIn("Row 2: Part class 216 doesn't exist", self._upload_feedback(response))

        # A row naming an existing part (here by manufacturer part GhostBuster2000) updates it instead of being skipped.
        with open(f'{TEST_FILES_DIR}/test_new_parts_3.csv') as test_csv:
            response = self._import_file(reverse('bom:upload-parts'), {'file': test_csv})
        feedback = self._upload_feedback(response)
        self.assertNotIn('already exists', feedback)
        self.assertIn("Row 3: Part class 503 doesn't exist", feedback)
        self.assertEqual(response.context['changes']['unchanged'], 1)
        self.assertEqual(Part.objects.all().count(), 4)

    def test_upload_parts_template_imports_cleanly(self):
        self.organization.create_starter_part_classes()
        template = self.client.get(reverse('bom:upload-parts-template'))
        upload = SimpleUploadedFile('template.csv', template.content, content_type='text/csv')

        response = self._import_file(reverse('bom:upload-parts'), {'file': upload})
        self.assertEqual([message.tags for message in response.context['messages']], ['info'])
        self.assertTrue(Part.objects.filter(organization=self.organization).exists())

    def _upload_parts_with_revisions(self, revisions):
        """Imports one part per revision, numbered to suit this organization's scheme; returns the preview or the confirmed page."""
        if not PartClass.objects.filter(organization=self.organization).exists():
            self.organization.create_starter_part_classes()
        if self.organization.number_scheme == constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
            number_header = 'part_class'
            numbers = [PartClass.objects.filter(organization=self.organization).first().code] * len(revisions)
        else:
            number_header = 'part_number'
            numbers = [f'SUMMARY-{i}' for i in range(len(revisions))]
        csv_text = io.StringIO()
        writer = csv.writer(csv_text)
        writer.writerow([number_header, 'description', 'revision'])
        for i, (number, revision) in enumerate(zip(numbers, revisions)):
            writer.writerow([number, f'Part {i}', revision])
        upload = SimpleUploadedFile('parts.csv', csv_text.getvalue().encode(), content_type='text/csv')
        return self._import_file(reverse('bom:upload-parts'), {'file': upload})

    def test_upload_parts_summarizes_and_reports_imports_alongside_errors(self):
        # A row error blocks the whole import: the preview lists every error and nothing is saved.
        preview = self._upload_parts_with_revisions(['A'] * 12 + ['TOOLONG'] * 12)
        self.assertIsNone(preview.context['token'])
        self.assertEqual(len(preview.context['errors']), 12)
        self.assertEqual(Part.objects.filter(organization=self.organization).count(), 0)

        response = self._upload_parts_with_revisions(['A'] * 12)
        messages = list(response.context['messages'])
        self.assertEqual([message.tags for message in messages], ['info'])
        self.assertEqual(messages[0].message, 'Imported 12 rows: 12 parts created, 0 updated, 0 unchanged.')
        self.assertEqual(Part.objects.filter(organization=self.organization).count(), 12)

    def test_upload_parts_summary_for_a_single_row(self):
        preview = self._upload_parts_with_revisions(['A', 'TOOLONG'])
        self.assertEqual(preview.context['errors'], ['Row 3: Revision TOOLONG is more than the maximum 4 characters.'])

        response = self._upload_parts_with_revisions(['A'])
        self.assertEqual(list(response.context['messages'])[0].message, 'Imported 1 row: 1 part created, 0 updated, 0 unchanged.')

    def test_upload_parts_without_a_file(self):
        response = self.client.post(reverse('bom:upload-parts'))
        self.assertEqual(response.status_code, 200)

    def test_upload_parts_break_too_many_characters(self):
        pc1, _, _ = create_some_fake_part_classes(self.organization)
        create_some_fake_part_revision_property_definitions(self.organization, part_class=pc1)

        # Should break with data error
        with open(f'{TEST_FILES_DIR}/test_new_parts_broken.csv') as test_csv:
            response = self._import_file(reverse('bom:upload-parts'), {'file': test_csv})
        errors = response.context['errors']

        self.assertEqual(len(errors), 1)
        self.assertIn('Row 2: property_sheen: Ensure this value has at most 255 characters (it has 483)', errors[0])

    def test_upload_part_with_sellers(self):
        create_some_fake_part_classes(self.organization)
        # Should pass
        initial_parts_count = Part.objects.all().count()
        with open('bom/test_files/test_new_parts_sellers.csv') as test_csv:
            response = self._import_file(reverse('bom:upload-parts'), {'file': test_csv})
        self.assertEqual(response.status_code, 200)

        parts_count = Part.objects.all().count()
        self.assertEqual(parts_count - initial_parts_count, 4)

    def test_sanitize_cost(self):
        # Currency symbols and thousands separators are stripped to a plain decimal string;
        # empty/None are passed through so existing validation/skip behavior is preserved.
        self.assertEqual(sanitize_cost("A$1,190.00"), "1190")
        self.assertEqual(sanitize_cost("A$0.00"), "0")
        self.assertEqual(sanitize_cost("$1234.56"), "1234.56")
        self.assertEqual(sanitize_cost("1.2345"), "1.2345")
        self.assertEqual(sanitize_cost(""), "")
        self.assertIsNone(sanitize_cost(None))

    def test_upload_part_costs_with_currency_symbol_and_export_roundtrip(self):
        # Regression: costs were exported as "A$0.00"/"A$1,190.00", which failed re-import
        # ("costs must be decimal values only"). Export now emits plain decimal amounts, and
        # import tolerates a currency symbol / thousands separators.
        create_some_fake_part_classes(self.organization)

        if self.organization.number_scheme == constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
            csv_content = (
                "part_class,description,revision,manufacturer,manufacturer_part_number,seller,unit_cost,part_nre_cost,moq,mpq\n"
                '200,Cost Test,A,MfgX,MPN-COST-1,SellerX,"A$1,190.00","A$0.00",100,10\n'
            )
        else:
            csv_content = (
                "part_number,description,revision,manufacturer,manufacturer_part_number,seller,unit_cost,part_nre_cost,moq,mpq\n"
                'PC-COST-1,Cost Test,A,MfgX,MPN-COST-1,SellerX,"A$1,190.00","A$0.00",100,10\n'
            )

        f = io.BytesIO(csv_content.encode())
        f.name = "costs.csv"
        response = self._import_file(reverse("bom:upload-parts"), {"file": f})
        self.assertEqual(response.status_code, 200)

        # The currency-formatted costs imported into a real SellerPart with the right amounts.
        seller_part = SellerPart.objects.get(manufacturer_part__manufacturer_part_number="MPN-COST-1")
        self.assertEqual(seller_part.unit_cost.amount, Decimal("1190"))
        self.assertEqual(seller_part.nre_cost.amount, Decimal("0"))

        # Export emits plain decimal amounts, not currency-formatted Money ("A$...").
        exported = seller_part.as_dict_for_export()
        self.assertEqual(exported["unit_cost"], Decimal("1190"))
        self.assertNotIn("$", str(exported["unit_cost"]))
        self.assertNotIn("$", str(exported["nre_cost"]))

    def test_upload_parts_no_manufacturer_column_does_not_create_blank_manufacturer(self):
        # Bug: uploading a parts CSV that has manufacturer_part_number but no manufacturer
        # column (or an empty manufacturer value) should NOT create a Manufacturer with a
        # blank/empty name, and the part should have no primary_manufacturer_part.
        create_some_fake_part_classes(self.organization)

        if self.organization.number_scheme == constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
            csv_no_manufacturer_col = (
                "part_class,description,revision,manufacturer_part_number\n"
                "500,Test Widget,1,MPN-001\n"
            )
            csv_empty_manufacturer_val = (
                "part_class,description,revision,manufacturer,manufacturer_part_number\n"
                "500,Test Widget 2,1,,MPN-002\n"
            )
        else:
            csv_no_manufacturer_col = (
                "part_number,description,revision,manufacturer_part_number\n"
                "W001,Test Widget,1,MPN-001\n"
            )
            csv_empty_manufacturer_val = (
                "part_number,description,revision,manufacturer,manufacturer_part_number\n"
                "W002,Test Widget 2,1,,MPN-002\n"
            )

        for label, csv_content in [
            ("no manufacturer column", csv_no_manufacturer_col),
            ("empty manufacturer value", csv_empty_manufacturer_val),
        ]:
            with self.subTest(label=label):
                f = io.BytesIO(csv_content.encode())
                f.name = 'test.csv'
                response = self._import_file(reverse('bom:upload-parts'), {'file': f})
                self.assertEqual(response.status_code, 200, label)

                blank_manufacturers = Manufacturer.objects.filter(name='')
                self.assertEqual(blank_manufacturers.count(), 0, f"{label}: blank-named Manufacturer was created")

                null_manufacturers = Manufacturer.objects.filter(name__isnull=True)
                self.assertEqual(null_manufacturers.count(), 0, f"{label}: null-named Manufacturer was created")

                created_part = Part.objects.filter(organization=self.organization).last()
                self.assertIsNotNone(created_part, f"{label}: no part was created by the upload")
                self.assertIsNone(
                    created_part.primary_manufacturer_part,
                    f"{label}: part should have no primary_manufacturer_part",
                )

    def test_upload_bom_no_manufacturer_column_does_not_create_blank_manufacturer(self):
        # Bug: uploading a BOM CSV without a manufacturer column (or with an empty value)
        # should NOT create a Manufacturer with a blank/empty name.
        create_some_fake_part_revision_property_definitions(self.organization, some_required=False)
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        # p4 has no assembly/children so it is safe to use as a standalone level-0 row.
        parent_pn = p4.full_part_number()

        csv_no_manufacturer_col = (
            f"part_number,level,quantity,revision,manufacturer_part_number\n"
            f"{parent_pn},0,1,1,MPN-BOM-001\n"
        )
        csv_empty_manufacturer_val = (
            f"part_number,level,quantity,revision,manufacturer_name,manufacturer_part_number\n"
            f"{parent_pn},0,1,1,,MPN-BOM-002\n"
        )

        for label, csv_content in [
            ("no manufacturer column", csv_no_manufacturer_col),
            ("empty manufacturer value", csv_empty_manufacturer_val),
        ]:
            with self.subTest(label=label):
                f = io.BytesIO(csv_content.encode())
                f.name = 'test.csv'
                response = self._import_file(reverse('bom:upload-bom'), {'file': f})
                self.assertEqual(response.status_code, 200, label)

                messages_list = list(response.context['messages']) if response.context and 'messages' in response.context else []
                error_messages = [m for m in messages_list if m.tags == 'error']
                self.assertEqual(len(error_messages), 0, f"{label}: upload had errors: {[str(m) for m in error_messages]}")

                blank_manufacturers = Manufacturer.objects.filter(name='')
                self.assertEqual(blank_manufacturers.count(), 0, f"{label}: blank-named Manufacturer was created")

                null_manufacturers = Manufacturer.objects.filter(name__isnull=True)
                self.assertEqual(null_manufacturers.count(), 0, f"{label}: null-named Manufacturer was created")

    def test_upload_bom_invalid_manufacturer_reports_row_error(self):
        create_some_fake_part_revision_property_definitions(self.organization, some_required=False)
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        parent_pn = p4.full_part_number()
        manufacturer_count_before = Manufacturer.objects.count()

        whitespace_csv = (
            f"part_number,level,quantity,revision,manufacturer_name,manufacturer_part_number\n"
            f"{parent_pn},0,1,1, ,MPN-BOM-003\n"
        )
        f = io.BytesIO(whitespace_csv.encode())
        f.name = 'test.csv'
        response = self._import_file(reverse('bom:upload-bom'), {'file': f})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('unexpected error', self._upload_feedback(response))
        self.assertEqual(Manufacturer.objects.count(), manufacturer_count_before)

        too_long_name = 'M' * 129
        too_long_csv = (
            f"part_number,level,quantity,revision,manufacturer_name,manufacturer_part_number\n"
            f"{parent_pn},0,1,1,{too_long_name},MPN-BOM-004\n"
        )
        f = io.BytesIO(too_long_csv.encode())
        f.name = 'test.csv'
        response = self._import_file(reverse('bom:upload-bom'), {'file': f})
        feedback = self._upload_feedback(response)
        self.assertNotIn('unexpected error', feedback)
        self.assertIn('Row 2 - name:', feedback)
        self.assertFalse(Manufacturer.objects.filter(name=too_long_name).exists())

    def test_upload_bom_no_part_class_column_does_not_overwrite_class_name(self):
        # Bug: uploading a BOM CSV that has no `part_class` / `class` column (or has an
        # empty value) should NOT overwrite the existing PartClass name with a blank string.
        # PartClassForm is called with name=None which Django converts to '' and saves.
        if self.organization.number_scheme != constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
            self.skipTest('PartClass names only exist in semi-intelligent scheme')

        create_some_fake_part_revision_property_definitions(self.organization, some_required=False)
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        # p2 is 500-0001-00; its part class (code=500) has name='Wendy'.
        pc = PartClass.objects.get(code='500', organization=self.organization)
        original_name = pc.name
        self.assertEqual(original_name, 'Wendy')

        part_pn = p2.full_part_number()

        csv_no_class_col = (
            f"part_number,level,quantity,revision\n"
            f"{part_pn},0,1,1\n"
        )
        csv_empty_class_val = (
            f"part_number,level,quantity,revision,part_class\n"
            f"{part_pn},0,1,1,\n"
        )

        for label, csv_content in [
            ("no part_class column", csv_no_class_col),
            ("empty part_class value", csv_empty_class_val),
        ]:
            with self.subTest(label=label):
                # Restore the name before each subtest in case a previous run overwrote it
                pc.name = original_name
                pc.save()

                f = io.BytesIO(csv_content.encode())
                f.name = 'test.csv'
                response = self._import_file(reverse('bom:upload-bom'), {'file': f})
                self.assertEqual(response.status_code, 200, label)

                pc.refresh_from_db()
                self.assertEqual(
                    pc.name, original_name,
                    f"{label}: PartClass name was overwritten; got '{pc.name}'"
                )

    def test_upload_part_classes(self):
        # Should pass
        with open(f'{TEST_FILES_DIR}/test_part_classes.csv') as test_csv:
            response = self.client.post(reverse('bom:settings'), {'file': test_csv, 'submit-part-class-upload': ''})
        self.assertEqual(response.status_code, 200)

        new_part_class_count = PartClass.objects.all().count()
        self.assertEqual(new_part_class_count, 37)

        # Should not hit 500 errors on anything below
        # Submit with no file
        response = self.client.post(reverse('bom:settings'), {'submit-part-class-upload': ''})
        self.assertEqual(response.status_code, 200)

        # Submit with blank header and comments
        with open(f'{TEST_FILES_DIR}/test_part_classes_no_comment.csv') as test_csv:
            response = self.client.post(reverse('bom:settings'), {'file': test_csv, 'submit-part-class-upload': ''})
        self.assertEqual(response.status_code, 200)
        self.assertTrue('Row 3: Part class 102 Resistor already defined.' in str(response.content))

        # Submit with a weird csv file that sort of works
        with open(f'{TEST_FILES_DIR}/test_part_classes_blank_rows.csv') as test_csv:
            response = self.client.post(reverse('bom:settings'), {'file': test_csv, 'submit-part-class-upload': ''})
        self.assertEqual(response.status_code, 200)
        self.assertTrue('Row 3: Missing code.' in str(response.content))
        self.assertTrue('Row 4: Missing code.' in str(response.content))

        # Submit with a csv file exported with a byte order mask, typically from MS word I think
        with open(f'{TEST_FILES_DIR}/test_part_classes_byte_order.csv') as test_csv:
            response = self.client.post(reverse('bom:settings'), {'file': test_csv, 'submit-part-class-upload': ''}, follow=True)
        self.assertEqual(response.status_code, 200)
        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertTrue('None on row' not in str(msg.message))

    def test_upload_part_classes_caps_the_error_message(self):
        if self.organization.number_scheme != constants.NUMBER_SCHEME_SEMI_INTELLIGENT:
            self.skipTest('Part classes are only uploaded for the semi-intelligent scheme.')
        csv_content = 'name,code,comment\n' + ''.join(f'Class {index},,\n' for index in range(12))
        upload = SimpleUploadedFile('classes.csv', csv_content.encode('utf-8'), content_type='text/csv')

        response = self.client.post(reverse('bom:settings'), {'file': upload, 'submit-part-class-upload': ''})

        error_messages = [str(message.message) for message in response.context['messages'] if message.tags == 'error']
        self.assertEqual(len(error_messages), 1)
        self.assertIn('12 errors, showing the first 10', error_messages[0])
        self.assertIn('Missing code', error_messages[0])

    def test_upload_part_classes_sample(self):
        # Should pass
        with open(f'{TEST_FILES_DIR}/sample_part_classes.csv') as test_csv:
            response = self.client.post(reverse('bom:settings'), {'file': test_csv, 'submit-part-class-upload': ''})
        self.assertEqual(response.status_code, 200)

        new_part_class_count = PartClass.objects.all().count()
        self.assertEqual(new_part_class_count, 37)

    def test_upload_part_classes_parts_and_boms(self):
        self.organization.number_item_len = 5
        self.organization.save()

        # Upload part classes
        with open(f'{TEST_FILES_DIR}/test_part_classes_4.csv') as test_csv:
            response = self.client.post(reverse('bom:settings'), {'file': test_csv, 'submit-part-class-upload': ''})
        self.assertEqual(response.status_code, 200)

        new_part_class_count = PartClass.objects.all().count()
        self.assertEqual(new_part_class_count, 39)

        # Upload parts
        with open(f'{TEST_FILES_DIR}/test_new_parts_4.csv') as test_csv:
            response = self._import_file(reverse('bom:upload-parts'), {'file': test_csv})
        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertEqual(msg.tags, 'info')

        self.assertEqual(response.status_code, 200)
        new_part_count = Part.objects.all().count()
        self.assertEqual(new_part_count, 88)
        for p in Part.objects.all():
            self.assertIsNotNone(p.latest())

        pcba_class = PartClass.objects.filter(code=652).first()
        pcba = Part.objects.filter(number_class=pcba_class, number_item='00003', number_variation='0A').first()

        with open(f'{TEST_FILES_DIR}/test_bom_652-00003-0A.csv') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': pcba.id}), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

        messages = list(response.context.get('messages'))

        for msg in messages:
            self.assertNotEqual(msg.tags, "error")
            self.assertEqual(msg.tags, "info")

        subparts = pcba.latest().assembly.subparts.all().order_by('id')
        self.assertEqual(subparts[0].reference, 'C1')
        self.assertEqual(subparts[1].reference, 'C2, C21')
        self.assertEqual(subparts[2].reference, 'C23')
        pcba = Part.objects.filter(number_class=pcba_class, number_item='00004', number_variation='0A').first()

        with open(f'{TEST_FILES_DIR}/test_bom_652-00004-0A.csv') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': pcba.id}), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

        messages = list(response.context.get('messages'))
        for idx, msg in enumerate(messages):
            self.assertNotEqual(msg.tags, "error")

        # Check that that rows that have a part number already used but which denote a distinct designator are
        # consolidated into one subpart with one part number but multiple designators and matching quantity counts.
        subparts = pcba.latest().assembly.subparts.all().order_by('id')
        self.assertEqual(subparts[0].reference, 'C1, C2')
        self.assertEqual(subparts[0].count, 2)
        self.assertEqual(subparts[1].reference, 'C3, C4, C5, C6, C11')
        self.assertEqual(subparts[1].count, 5)
        self.assertEqual(subparts[2].reference, 'C7, C8, C9, C10, C14, C18, C22, C33')
        self.assertEqual(subparts[2].count, 8)
        self.assertEqual(subparts[16].reference, 'Y1')
        self.assertEqual(subparts[16].count, 1)

    def test_edit_user_meta(self):
        response = self.client.post(reverse('bom:user-meta-edit', kwargs={'user_meta_id': self.user.bom_profile().id}))
        self.assertEqual(response.status_code, 200)

    def test_add_seller_part(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.get(reverse('bom:manufacturer-part-add-sellerpart', kwargs={'manufacturer_part_id': p1.primary_manufacturer_part.id}))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(reverse('bom:manufacturer-part-add-sellerpart', kwargs={'manufacturer_part_id': p1.primary_manufacturer_part.id}))
        self.assertEqual(response.status_code, 200)

        new_sellerpart_form_data = {
            'seller': p1.optimal_seller().seller.id,
            'seller_part_number': p1.optimal_seller().seller_part_number,
            'minimum_order_quantity': 1000,
            'minimum_pack_quantity': 500,
            'unit_cost_0': '1.23',
            'unit_cost_1': 'USD',
            'lead_time_days': 25,
            'nre_cost_0': 2000,
            'nre_cost_1': 'USD',
            'ncnr': False,
        }

        response = self.client.post(reverse('bom:manufacturer-part-add-sellerpart',
                                            kwargs={'manufacturer_part_id': p1.primary_manufacturer_part.id}),
                                    new_sellerpart_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

    def test_sellerpart_edit(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        edit_sellerpart_form_data = {
            'seller': 'indabom',
            'seller_part_number': '123-45678',
            'minimum_order_quantity': 100,
            'minimum_pack_quantity': 200,
            'unit_cost_0': '1.2',
            'unit_cost_1': 'USD',
            'lead_time_days': 5,
            'nre_cost_0': 1000,
            'nre_cost_1': 'USD',
            'ncnr': True,
        }

        response = self.client.post(reverse('bom:seller-part-edit', kwargs={'seller_part_id': p1.optimal_seller().id}),
                                    edit_sellerpart_form_data)
        self.assertEqual(response.status_code, 302)

    def test_seller_part_delete(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(
            reverse('bom:seller-part-delete', kwargs={'seller_part_id': p1.optimal_seller().id}))

        self.assertEqual(response.status_code, 302)

    def test_add_manufacturer_part(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        # Test GET
        response = self.client.get(reverse('bom:part-add-manufacturer-part', kwargs={'part_id': p1.id}))

        # Test POSTs
        mfg_form_data = {'manufacturer': p1.primary_manufacturer_part.manufacturer.name,
                         'manufacturer_part_number': p1.primary_manufacturer_part.manufacturer_part_number,
                         'approval_status': 'P'}
        response = self.client.post(reverse('bom:part-add-manufacturer-part', kwargs={'part_id': p2.id}), mfg_form_data)
        self.assertEqual(response.status_code, 302)

        mfg_form_data = {'manufacturer': "A new mfg name",
                         'manufacturer_part_number': "a new pn"}
        response = self.client.post(reverse('bom:part-add-manufacturer-part', kwargs={'part_id': p1.id}), mfg_form_data)
        self.assertEqual(response.status_code, 302)

    def test_manufacturers(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(reverse('bom:manufacturers'))
        self.assertEqual(response.status_code, 200)

    def test_manufacturer_info(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(reverse('bom:manufacturer-info', kwargs={'manufacturer_id': p1.primary_manufacturer_part.manufacturer.id}))
        self.assertEqual(response.status_code, 200)

    def test_manufacturer_edit(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        manufacturer_data = {'name': 'kasper', 'approval_status': 'P'}
        response = self.client.post(
            reverse('bom:manufacturer-edit', kwargs={'manufacturer_id': p1.primary_manufacturer_part.manufacturer.id}),
            manufacturer_data)
        self.assertEqual(response.status_code, 302)

    def test_manufacturer_delete(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(reverse('bom:manufacturer-delete', kwargs={'manufacturer_id': p1.primary_manufacturer_part.manufacturer.id}))
        self.assertEqual(response.status_code, 302)

    def test_sellers(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(reverse('bom:sellers'))
        self.assertEqual(response.status_code, 200)

    def test_seller_info(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(reverse('bom:seller-info', kwargs={'seller_id': p2.primary_manufacturer_part.optimal_seller().seller_id}))
        self.assertEqual(response.status_code, 200)

    def test_seller_edit(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(
            reverse('bom:seller-edit', kwargs={'seller_id': p2.primary_manufacturer_part.optimal_seller().seller_id}),
            {'name': 'Mousah', 'approval_status': 'P'})
        self.assertEqual(response.status_code, 302)

    def test_seller_delete(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(reverse('bom:seller-delete', kwargs={'seller_id': p2.primary_manufacturer_part.optimal_seller().seller_id}))
        self.assertEqual(response.status_code, 302)

    def test_manufacturer_part_edit(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.get(
            reverse('bom:manufacturer-part-edit', kwargs={'manufacturer_part_id': p1.primary_manufacturer_part.id}))
        self.assertEqual(response.status_code, 200)

        data = {
            'manufacturer_part_number': 'ABC123',
            'manufacturer': p1.primary_manufacturer_part.manufacturer.id,
            'name': '',
        }

        response = self.client.post(reverse('bom:manufacturer-part-edit', kwargs={'manufacturer_part_id': p1.primary_manufacturer_part.id}), data)
        self.assertEqual(response.status_code, 302)

        data = {
            'manufacturer_part_number': 'ABC123',
            'manufacturer': p1.primary_manufacturer_part.manufacturer.id,
            'name': 'A new manufacturer',
        }

        old_id = p1.primary_manufacturer_part.manufacturer.id
        response = self.client.post(reverse('bom:manufacturer-part-edit', kwargs={'manufacturer_part_id': p1.primary_manufacturer_part.id}), data)
        self.assertEqual(response.status_code, 302)
        p1.refresh_from_db()
        self.assertNotEqual(p1.primary_manufacturer_part.manufacturer.id, old_id)

        data = {
            'manufacturer_part_number': 'ABC123',
            'manufacturer': '',
            'name': '',
        }

        response = self.client.post(
            reverse('bom:manufacturer-part-edit', kwargs={'manufacturer_part_id': p1.primary_manufacturer_part.id}),
            data)
        self.assertEqual(response.status_code, 200)  # 200 means it failed validation

    def test_manufacturer_part_delete(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(
            reverse('bom:manufacturer-part-delete', kwargs={'manufacturer_part_id': p1.primary_manufacturer_part.id}))

        self.assertEqual(response.status_code, 302)

    def test_part_revision_release(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.get(
            reverse('bom:part-revision-release', kwargs={'part_id': p1.id, 'part_revision_id': p1.latest().id}))
        self.assertEqual(response.status_code, 200)

        response = self.client.post(
            reverse('bom:part-revision-release', kwargs={'part_id': p1.id, 'part_revision_id': p1.latest().id}))

        self.assertEqual(response.status_code, 302)

    def test_part_revision_draft(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(
            reverse('bom:part-revision-draft', kwargs={'part_id': p1.id, 'part_revision_id': p1.latest().id}))

        self.assertEqual(response.status_code, 302)

    def test_part_revision_new(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.get(reverse('bom:part-revision-new', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 200)

        # Create new part revision from part without an existing part revision
        response = self.client.get(reverse('bom:part-revision-new', kwargs={'part_id': p4.id}))
        self.assertEqual(response.status_code, 200)

        new_part_revision_form_data = {
            'description': 'new rev',
            'revision': '4',
            'attribute': 'resistance',
            'value': '10k',
            'part': p1.id,
            'configuration': 'D',
            'copy_assembly': 'False',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(
            reverse('bom:part-revision-new', kwargs={'part_id': p1.id}), new_part_revision_form_data)

        self.assertEqual(response.status_code, 302)

        # Create new part revision, copy over the assembly, increment revision, then make sure the old revision
        # didn't change
        new_part_revision_form_data = {
            'description': 'new rev',
            'revision': '5',
            'part': p3.id,
            'configuration': 'D',
            'copy_assembly': 'true',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(
            reverse('bom:part-revision-new', kwargs={'part_id': p3.id}), new_part_revision_form_data)

        revs = p3.revisions().order_by('-id')
        latest = revs[0]
        previous = revs[1]
        previous_subpart_ids = previous.assembly.subparts.all().values_list('id', flat=True)
        new_subpart_ids = latest.assembly.subparts.all().values_list('id', flat=True)

        self.assertEqual(response.status_code, 302)
        self.assertNotEqual([], new_subpart_ids)
        for nsid in new_subpart_ids:
            self.assertNotIn(nsid, previous_subpart_ids)

    def test_part_revision_edit(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.get(
            reverse('bom:part-revision-edit', kwargs={'part_id': p1.id, 'part_revision_id': p1.latest().id}))

        self.assertEqual(response.status_code, 302)

        edit_part_revision_form_data = {
            'description': 'new rev',
            'revision': '4',
            'attribute': 'resistance',
            'value': '10k',
            'part': p1.id,
            'property_sheen': 'Flat',
            'property_voltage': '0',
        }

        response = self.client.post(
            reverse('bom:part-edit-revision', kwargs={'part_id': p1.id, 'part_revision_id': p1.latest().id}),
            edit_part_revision_form_data)

        self.assertEqual(response.status_code, 302)

    def test_part_revision_delete(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        response = self.client.post(
            reverse('bom:part-revision-delete', kwargs={'part_id': p1.id, 'part_revision_id': p1.latest().id}))

        self.assertEqual(response.status_code, 302)

@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestBOMIntelligent(TestBOM):
    def setUp(self):
        self.client = Client()
        self.user, self.organization = create_user_and_organization()
        self.profile = self.user.bom_profile(organization=self.organization)
        self.organization.number_scheme = constants.NUMBER_SCHEME_INTELLIGENT
        self.organization.save()
        self.client.login(username='kasper', password='ghostpassword')

    def test_create_part(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        new_part_mpn = 'STM32F401-NEW-PART'
        new_part_form_data = {
            'manufacturer_part_number': new_part_mpn,
            'manufacturer': p1.primary_manufacturer_part.manufacturer.id,
            'number_item': 'ABC1',
            'configuration': 'D',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        try:
            created_part_id = response.url[6:-1]
            created_part = Part.objects.get(id=created_part_id)
        except IndexError:
            self.assertFalse(True, "Part maybe not created? Url looks like: {}".format(response.url))

        self.assertEqual(created_part.latest().description, 'IC, MCU 32 Bit')
        self.assertEqual(created_part.manufacturer_parts().first().manufacturer_part_number, new_part_mpn)

        new_part_form_data = {
            'manufacturer_part_number': 'STM32F401',
            'manufacturer': p1.primary_manufacturer_part.manufacturer.id,
            'number_item': '9999',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        new_part_form_data = {
            'manufacturer_part_number': '',
            'manufacturer': '',
            'number_item': '5432',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        new_part_form_data = {
            'manufacturer_part_number': '',
            'manufacturer': '',
            'number_item': '1234A',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        new_part_form_data = {
            'manufacturer_part_number': '',
            'manufacturer': '',
            'number_item': '1235',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue('/part/' in response.url)

        # fail nicely
        new_part_form_data = {
            'manufacturer_part_number': 'ABC123',
            'manufacturer': '',
            'number_item': p1.number_item,
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        self.assertEqual(response.status_code, 200)

        # Make sure only one part shows up
        response = self.client.post(reverse('bom:home'))
        self.assertEqual(response.status_code, 200)
        decoded_content = response.content.decode('utf-8')
        main_content = decoded_content[decoded_content.find('<main>')+len('<main>'):decoded_content.rfind('</main>')]
        occurances = [m.start() for m in finditer(p1.full_part_number(), main_content)]
        self.assertEqual(len(occurances), 1)

    @skip('Not applicable')
    def test_create_part_variation(self):
        pass

    def test_create_part_no_manufacturer_part(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        new_part_mpn = 'STM32F401-NEW-PART'
        new_part_form_data = {
            'manufacturer_part_number': '',
            'manufacturer': '',
            'number_item': '2000',
            'configuration': 'D',
            'description': 'IC, MCU 32 Bit',
            'revision': 'A',
            'property_sheen': 'flat',
            'property_voltage': '1.34',
        }

        response = self.client.post(reverse('bom:create-part'), new_part_form_data)
        part = Part.objects.get(number_item='2000')
        self.assertEqual(len(part.manufacturer_parts()), 0)

    def test_part_edit(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        response = self.client.get(reverse('bom:part-edit', kwargs={'part_id': p1.id}))
        self.assertEqual(response.status_code, 200)

        edit_part_form_data = {
            'number_item': 'HEYA',
        }

        response = self.client.post(reverse('bom:part-edit', kwargs={'part_id': p1.id}), edit_part_form_data)
        self.assertEqual(response.status_code, 302)

    def test_part_upload_bom(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        p5, _ = Part.objects.get_or_create(number_item='500-5555-00', organization=self.organization)
        assy = create_a_fake_assembly()
        pr5 = create_a_fake_part_revision(part=p5, assembly=assy)

        p6, _ = Part.objects.get_or_create(number_item='200-3333-00', organization=self.organization)
        assy = create_a_fake_assembly()
        pr6 = create_a_fake_part_revision(part=p5, assembly=assy)

        with open(f'{TEST_FILES_DIR}/test_bom.csv') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': p2.id}), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertNotEqual(msg.tags, "error", msg.message)

        subparts = p2.latest().assembly.subparts.all()

        self.assertEqual(subparts[0].part_revision.part.full_part_number(), '3333')
        self.assertEqual(subparts[0].count, 4)
        self.assertEqual(subparts[1].part_revision.part.full_part_number(), '500-5555-00')
        self.assertEqual(subparts[1].reference, 'U3, IC2, IC3')
        self.assertEqual(subparts[1].count, 3)
        self.assertEqual(subparts[1].do_not_load, False)
        self.assertEqual(subparts[2].part_revision.part.full_part_number(), '500-5555-00')
        self.assertEqual(subparts[2].reference, 'R1, R2')
        self.assertEqual(subparts[2].count, 2)
        self.assertEqual(subparts[2].do_not_load, True)

    def test_upload_parts(self):
        create_some_fake_part_classes(self.organization)

        # part_count = Part.objects.all().count()
        # Should pass
        with open(f'{TEST_FILES_DIR}/test_new_parts_5_intelligent.csv') as test_csv:
            response = self._import_file(reverse('bom:upload-parts'), {'file': test_csv})
        self.assertEqual(response.status_code, 200)
        new_part_count = Part.objects.all().count()
        self.assertEqual(new_part_count, 4)

        # Importing the same file again updates the existing parts (here: nothing changed) instead of reporting them as already existing.
        with open(f'{TEST_FILES_DIR}/test_new_parts_5_intelligent.csv') as test_csv:
            preview = self.client.post(reverse('bom:upload-parts'), {'file': test_csv})
        self.assertNotIn('already exists', self._upload_feedback(preview))
        self.assertEqual((preview.context['changes']['created'], preview.context['changes']['unchanged']), ([], 4))
        self.client.post(reverse('bom:import-confirm'), {'token': preview.context['token']})

        # Only one part should exist
        self.assertEqual(Part.objects.filter(number_item='C0402X5R10V001').count(), 1)

        # Uploading this BOM should work, and multiple parts should not be created
        p = Part.objects.first()
        with open(f'{TEST_FILES_DIR}/test_bom_5_intelligent.csv') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': p.id}), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertTrue("This should not happen." not in msg.message, msg=msg.message)

    def test_upload_part_with_sellers(self):
        # Should pass
        initial_parts_count = Part.objects.all().count()
        with open('bom/test_files/test_new_parts_sellers_intelligent.csv') as test_csv:
            response = self._import_file(reverse('bom:upload-parts'), {'file': test_csv})
        self.assertEqual(response.status_code, 200)

        parts_count = Part.objects.all().count()
        self.assertEqual(parts_count - initial_parts_count, 4)

    @skip('not applicable')
    def test_upload_part_classes(self):
        pass

    @skip('not applicable')
    def test_part_upload_bom_corner_cases(self):
        pass

    def test_upload_part_classes_parts_and_boms(self):
        # TODO: Make this more robust
        self.organization.number_item_len = 5
        self.organization.save()

        with open(f'{TEST_FILES_DIR}/test_new_parts_5_intelligent.csv') as test_csv:
            response = self._import_file(reverse('bom:upload-parts'), {'file': test_csv})
        messages = list(response.context.get('messages'))
        for msg in messages:
            self.assertEqual(msg.tags, 'info')

        self.assertEqual(response.status_code, 200)
        new_part_count = Part.objects.all().count()
        self.assertEqual(new_part_count, 4)

        pcba = Part.objects.get(number_item='DYSON-123')

        with open(f'{TEST_FILES_DIR}/test_bom_5_intelligent.csv') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': pcba.id}), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)

        messages = list(response.context.get('messages'))

        for msg in messages:
            self.assertNotEqual(msg.tags, "error")
            self.assertEqual(msg.tags, "info")

        subparts = pcba.latest().assembly.subparts.all().order_by('id')
        self.assertEqual(subparts[0].reference, 'C1, C2, C3')
        self.assertEqual(subparts[1].reference, 'C4, C5')
        self.assertEqual(subparts[2].reference, '')

        pt1, pt2, pt3, pt4 = create_some_fake_parts(self.organization)
        with open(f'{TEST_FILES_DIR}/test_bom_5_intelligent_no_reference.csv') as test_csv:
            response = self._import_file(reverse('bom:part-upload-bom', kwargs={'part_id': pt1.id}), {'file': test_csv}, follow=True)
        self.assertEqual(response.status_code, 200)
        subparts = pt1.latest().assembly.subparts.all().order_by('id')
        self.assertNotEqual(subparts[0].count, 0)
        self.assertNotEqual(subparts[1].count, 0)
        self.assertNotEqual(subparts[2].count, 0)

@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestBOMNoVariation(TestBOM):
    def setUp(self):
        self.client = Client()
        self.user, self.organization = create_user_and_organization()
        self.profile = self.user.bom_profile(organization=self.organization)
        self.organization.number_variation_len = 0
        self.organization.save()
        self.client.login(username='kasper', password='ghostpassword')

    @skip('not applicable')
    def test_create_part_variation(self):
        pass

    @skip('too specific of a test case for now...')
    def test_upload_part_classes_parts_and_boms(self):
        pass

    @skip('not applicable')
    def test_part_upload_bom_corner_cases(self):
        pass

    @skip('too specific of a test case for now...')
    def test_part_upload_bom_with_properties(self):
        pass

    @skip('too specific of a test case for now...')
    def test_upload_parts_break_too_many_characters(self):
        pass

    @skip('too specific of a test case for now...')
    def test_part_upload_bom(self):
        pass


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestImportServices(TestCase):
    def test_detect_import_kind(self):
        self.assertEqual(detect_import_kind(['level', 'part_number', 'qty']), 'bom')
        self.assertEqual(detect_import_kind(['part_number', 'count', 'seller', 'unit_cost']), 'bom')
        self.assertEqual(detect_import_kind(['part_number', 'seller', 'unit_cost']), 'prices')
        self.assertEqual(detect_import_kind(['manufacturer_part_number', 'part_cost']), 'prices')
        self.assertEqual(detect_import_kind(['part_number', 'revision', 'description']), 'parts')
        self.assertEqual(detect_import_kind(['part_class', 'description', 'manufacturer_name', 'manufacturer_part_number', 'seller', 'unit_cost']), 'parts')
        self.assertEqual(detect_import_kind(['part_number', 'property_voltage', 'unit_cost']), 'parts')
        self.assertEqual(detect_import_kind(['part_number', 'manufacturer_part_number']), 'parts')
        self.assertEqual(detect_import_kind([]), 'parts')

    def test_read_csv_header_names(self):
        self.assertEqual(read_csv_header_names('\ufeffPart Number,Quantity\n1,2\n'.encode('utf-8')), ['part number', 'quantity'])
        self.assertEqual(read_csv_header_names(b''), [])


class TestForms(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user('kasper', 'kasper@McFadden.com', 'ghostpassword')
        self.organization = create_a_fake_organization(self.user)
        self.profile = self.user.bom_profile(organization=self.organization)

    def test_part_info_form(self):
        form_data = {'quantity': 10}
        form = PartInfoForm(data=form_data)
        self.assertTrue(form.is_valid())

    def test_part_info_form_blank(self):
        form = PartInfoForm({})
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors, {
            'quantity': [u'This field is required.'],
        })

    def test_part_form(self):
        (pc1, pc2, pc3) = create_some_fake_part_classes(self.organization)
        form_data = {
            'number_class': str(pc1),
            'description': "ASSY, ATLAS WRISTBAND 10",
            'revision': 'AA'
        }

        form = PartFormSemiIntelligent(data=form_data, organization=self.organization)
        self.assertTrue(form.is_valid())

        (m1, m2, m3) = create_some_fake_manufacturers(self.organization)

        form_data = {
            'number_class': str(pc2),
            'description': "ASSY, ATLAS WRISTBAND 5",
            'revision': '1',
        }

        form = PartFormSemiIntelligent(data=form_data, organization=self.organization)
        self.assertTrue(form.is_valid())

        new_part, created = Part.objects.get_or_create(
            number_class=form.cleaned_data['number_class'],
            number_item=form.cleaned_data['number_item'],
            number_variation=form.cleaned_data['number_variation'],
            organization=self.organization)

        self.assertTrue(created)
        self.assertEqual(new_part.number_class.id, pc2.id)

    def test_part_form_blank(self):
        (pc1, pc2, pc3) = create_some_fake_part_classes(self.organization)

        form = PartFormSemiIntelligent(data={}, organization=self.organization)

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors, {
            'number_class': [u'This field is required.'],
        })

    def test_add_subpart_form(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        form_data = {'subpart_part_number': p1.full_part_number(), 'count': 10, 'reference': '', 'do_not_load': False}
        form = AddSubpartForm(organization=self.organization, data=form_data, part_revision_id=p2.latest().id)
        self.assertTrue(form.is_valid())

    def test_add_subpart_form_blank(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)

        form = AddSubpartForm({}, organization=self.organization, part_revision_id=p1.latest().id)
        self.assertFalse(form.is_valid())
        self.assertTrue('subpart_part_number' in str(form.errors))
        self.assertTrue('This field is required.' in str(form.errors))

    def test_add_seller_part_form(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        form = SellerPartForm()
        self.assertFalse(form.is_valid())

        seller = Seller.objects.filter(organization=self.organization)[0]

        form_data = {
            'seller': seller.id,
            'seller_part_number': '123-45678',
            'minimum_order_quantity': 1000,
            'minimum_pack_quantity': 100,
            'unit_cost_0': 1.2332,
            'unit_cost_1': 'USD',
            'lead_time_days': 14,
            'nre_cost_0': 1000,
            'nre_cost_1': 'USD',
            'ncnr': True,
        }

        filled_form = SellerPartForm(form_data, organization=self.organization)
        self.assertTrue(filled_form.is_valid(), filled_form.errors)

        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        sp = p1.optimal_seller()
        sp.unit_cost = 10
        sp.nre_cost = 22
        sp.save()

        filled_form = SellerPartForm(instance=sp, organization=self.organization)
        self.assertFalse("$10.0" in filled_form.as_ul())
        self.assertFalse("$22.0" in filled_form.as_ul())

@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestJsonViews(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user('kasper', 'kasper@McFadden.com', 'ghostpassword')
        self.organization = create_a_fake_organization(self.user)
        self.profile = self.user.bom_profile(organization=self.organization)
        self.client.login(username='kasper', password='ghostpassword')

    def test_sourcing_match_bom(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        self.assertGreaterEqual(len(p3.latest().assembly.subparts.all()), 1)
        response = self.client.get(reverse('json:sourcing-match-bom', kwargs={'part_revision_id': p3.latest().id}))

        self.assertEqual(response.status_code, 200)

    def test_sourcing_match_bom_honors_org_provider(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        self.organization.sourcing_provider = 'nexar'
        self.organization.save()

        with patch('bom.third_party_apis.sourcing.NexarProvider.match', return_value={}) as mock_match:
            response = self.client.get(reverse('json:sourcing-match-bom', kwargs={'part_revision_id': p3.latest().id}))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(mock_match.called)

    def _fake_match(self):
        from djmoney.money import Money

        from bom.third_party_apis.sourcing import Offer, PriceBreak

        def fake_match(manufacturer_parts, currency=None):
            currency = currency or 'USD'
            return {
                mp.id: [Offer(
                    seller_name='Mouser',
                    seller_part_number='SPN-1',
                    manufacturer_name=mp.manufacturer.name if mp.manufacturer else '',
                    price_breaks=[
                        PriceBreak(moq=1, unit_cost=Money('5.00', currency)),
                        PriceBreak(moq=100, unit_cost=Money('3.00', currency)),
                    ],
                    product_url='https://example.com/p',
                    data_sheet='https://example.com/ds.pdf',
                    stock=42,
                    lead_time_days=14,
                )]
                for mp in manufacturer_parts
            }
        return fake_match

    def test_sourcing_match_bom_attribution_and_reference_breaks(self):
        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        PartClass.objects.filter(organization=self.organization).update(sourcing_enabled=True)

        with patch('bom.views.json_views.build_provider') as mock_build:
            mock_build.return_value.match.side_effect = self._fake_match()
            response = self.client.get(reverse('json:sourcing-match-bom', kwargs={'part_revision_id': p3.latest().id}))

        self.assertEqual(response.status_code, 200)
        content = response.json()['content']
        self.assertIn('provider', content)
        self.assertIn('fetched_at', content)
        self.assertEqual(content['currency'], str(self.organization.currency))

        sourced = [part for part in content['flat_bom']['parts'].values() if part.get('api_info')]
        self.assertGreaterEqual(len(sourced), 1)
        line = sourced[0]
        api_info = line['api_info']
        self.assertEqual(api_info['provider'], content['provider'])
        # Internal key is 'nexar' but the user-facing label is 'Octopart'.
        self.assertEqual(content['provider_label'], 'Octopart')
        self.assertEqual(api_info['provider_label'], 'Octopart')
        self.assertEqual(api_info['product_detail_url'], 'https://example.com/p')
        # price_breaks is shipped for reference display only (server still does the roll-up).
        self.assertEqual([(pb['moq'], pb['unit_cost']) for pb in api_info['price_breaks']], [(1, 5.0), (100, 3.0)])
        # Every distributor offer is surfaced (for the Sourcing tab's all-vendors list).
        self.assertEqual(len(api_info['offers']), 1)
        self.assertEqual(api_info['offers'][0]['seller'], 'Mouser')
        self.assertEqual([(pb['moq'], pb['unit_cost']) for pb in api_info['offers'][0]['price_breaks']], [(1, 5.0), (100, 3.0)])
        # Exact/near-match flag is surfaced for the UI indicator.
        self.assertIn('is_exact', api_info)
        # Quantity/cost columns are exposed as clean numerics for the BOM table.
        self.assertIn('total_extended_quantity', line)
        self.assertIn('order_quantity', line)
        self.assertIn('order_cost', line)

    def test_sourcing_match_bom_surfaces_all_vendors(self):
        # Nexar aggregates multiple distributors; every offer must reach the client so the Sourcing
        # tab can list all vendors (not just the primary one).
        from djmoney.money import Money

        from bom.third_party_apis.sourcing import Offer, PriceBreak

        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        PartClass.objects.filter(organization=self.organization).update(sourcing_enabled=True)

        def multi_vendor_match(manufacturer_parts, currency=None):
            return {mp.id: [
                Offer(seller_name='Digi-Key', seller_part_number='DK', manufacturer_name='',
                      price_breaks=[PriceBreak(moq=1, unit_cost=Money('5.00', 'USD'))]),
                Offer(seller_name='Mouser', seller_part_number='MO', manufacturer_name='',
                      price_breaks=[PriceBreak(moq=1, unit_cost=Money('4.00', 'USD'))]),
            ] for mp in manufacturer_parts}

        with patch('bom.views.json_views.build_provider') as mock_build:
            mock_build.return_value.match.side_effect = multi_vendor_match
            response = self.client.get(reverse('json:sourcing-match-bom', kwargs={'part_revision_id': p3.latest().id}))

        content = response.json()['content']
        sourced = [part for part in content['flat_bom']['parts'].values() if part.get('api_info')]
        self.assertGreaterEqual(len(sourced), 1)
        sellers = [offer['seller'] for offer in sourced[0]['api_info']['offers']]
        self.assertEqual(sellers, ['Digi-Key', 'Mouser'])

    def test_sourcing_match_bom_surfaces_unpriced_match(self):
        # A matched-but-unpriced part (obsolete / region-restricted) keeps its api_info -- with the
        # reason and no seller_part -- so the UI can explain the lack of price.
        from bom.third_party_apis.sourcing import Offer

        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        PartClass.objects.filter(organization=self.organization).update(sourcing_enabled=True)
        from bom.models import SellerPart
        SellerPart.objects.filter(seller__organization=self.organization).delete()  # no stored price either

        def unpriced_match(manufacturer_parts, currency=None):
            return {mp.id: [Offer(seller_name='Mouser', seller_part_number='M', manufacturer_name='',
                                  price_breaks=[], product_url='https://mouser.com/p',
                                  unavailable_reason='Obsolete. Not sold in your region.')]
                    for mp in manufacturer_parts}

        with patch('bom.views.json_views.build_provider') as mock_build:
            mock_build.return_value.match.side_effect = unpriced_match
            response = self.client.get(reverse('json:sourcing-match-bom', kwargs={'part_revision_id': p3.latest().id}))

        content = response.json()['content']
        sourced = [part for part in content['flat_bom']['parts'].values() if part.get('api_info')]
        self.assertGreaterEqual(len(sourced), 1)
        line = sourced[0]
        self.assertEqual(line['api_info']['price_breaks'], [])
        self.assertIn('Obsolete', line['api_info']['unavailable_reason'])
        self.assertIsNone(line['seller_part'])  # nothing purchasable -> no optimal seller part

    def test_sourcing_match_bom_quantity_param_drives_pricing(self):
        # The browser re-requests with ?quantity=; the server must price for that quantity
        # (MOQ-aware) instead of the cached page quantity.
        from bom.models import SellerPart

        (p1, p2, p3, p4) = create_some_fake_parts(organization=self.organization)
        PartClass.objects.filter(organization=self.organization).update(sourcing_enabled=True)
        # Drop stored seller parts so only the live offer breaks (moq1@5 / moq100@3) are candidates,
        # making the optimal selection deterministic per quantity.
        SellerPart.objects.filter(seller__organization=self.organization).delete()

        def sourced_unit_costs(flat_bom):
            return [float(part['seller_part']['unit_cost'])
                    for part in flat_bom['parts'].values()
                    if part.get('api_info') and part.get('seller_part')]

        url = reverse('json:sourcing-match-bom', kwargs={'part_revision_id': p3.latest().id})
        with patch('bom.views.json_views.build_provider') as mock_build:
            mock_build.return_value.match.side_effect = self._fake_match()
            low = self.client.get(url, {'quantity': 1}).json()['content']['flat_bom']
            high = self.client.get(url, {'quantity': 1000}).json()['content']['flat_bom']

        # qty 1 -> the moq=1 @ $5 break; qty 1000 -> the cheaper moq=100 @ $3 break.
        self.assertIn(5.0, sourced_unit_costs(low))
        self.assertIn(3.0, sourced_unit_costs(high))


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestLivePricingIsUserInitiated(TestCase):
    """Live pricing is metered against the organization's own provider allowance, so the part page
    never fetches it on load -- it renders the stored estimate and waits for a click."""

    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user('kasper', 'kasper@McFadden.com', 'ghostpassword')
        self.organization = create_a_fake_organization(self.user)
        self.profile = self.user.bom_profile(organization=self.organization)
        self.client.login(username='kasper', password='ghostpassword')
        (self.p1, self.p2, self.p3, self.p4) = create_some_fake_parts(organization=self.organization)
        # The live-pricing UI only renders for BOMs that have sourceable parts.
        PartClass.objects.filter(organization=self.organization).update(sourcing_enabled=True)

    def test_part_page_offers_live_pricing_without_fetching_it(self):
        response = self.client.get(reverse('bom:part-info', kwargs={'part_id': self.p3.id}))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['sourcing_parts'])
        self.assertContains(response, 'id="sourcing-fetch-button"')
        # Deferring the live call must not defer the quote: the stored estimate still renders.
        self.assertContains(response, 'sourcing-est-cost')
        # Exactly one trigger, and it is the click handler -- nothing fetches on load or on edit.
        self.assertContains(response, 'fetchSourcing(currentQuantity())', count=1)
        self.assertContains(response, "$('#sourcing-fetch-button').on('click'")


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestProviderCredentialSchema(TestCase):
    def test_schema_exposes_per_provider_fields(self):
        from bom.third_party_apis.sourcing import provider_credential_schema

        schema = provider_credential_schema()
        # Mouser: single key field; Nexar: client id + secret. Single source of truth for the UI.
        mouser_attrs = [f['attr'] for f in schema['mouser']]
        nexar_attrs = [f['attr'] for f in schema['nexar']]
        self.assertEqual(mouser_attrs, ['sourcing_api_key'])
        self.assertEqual(nexar_attrs, ['sourcing_api_key', 'sourcing_api_secret'])
        self.assertEqual(schema['mouser'][0]['label'], 'API Key')
        self.assertEqual(schema['nexar'][0]['label'], 'Client ID')
        self.assertTrue(schema['mouser'][0]['help_url'])


FERNET_KEY = Fernet.generate_key().decode()


@override_settings(BOM_SOURCING_ENCRYPTION_KEYS=[FERNET_KEY])
class TestEncryptedTextField(TestCase):
    def setUp(self):
        self.user, self.organization = create_user_and_organization()

    def _reload(self):
        return self.organization.__class__.objects.get(pk=self.organization.pk)

    def test_round_trips_plaintext(self):
        self.organization.sourcing_api_key = 'super-secret-token'
        self.organization.save()
        self.assertEqual(self._reload().sourcing_api_key, 'super-secret-token')

    def test_db_column_holds_ciphertext(self):
        self.organization.sourcing_api_key = 'plaintext-secret'
        self.organization.save()

        with connection.cursor() as cursor:
            cursor.execute(
                f'SELECT sourcing_api_key FROM {self.organization._meta.db_table} WHERE id = %s',
                [self.organization.pk],
            )
            stored = cursor.fetchone()[0]

        self.assertNotIn('plaintext-secret', stored)
        decrypted = MultiFernet([Fernet(FERNET_KEY)]).decrypt(stored.encode()).decode()
        self.assertEqual(decrypted, 'plaintext-secret')

    def test_key_rotation_decrypts_old_values(self):
        old_key = Fernet.generate_key().decode()
        new_key = Fernet.generate_key().decode()
        with override_settings(BOM_SOURCING_ENCRYPTION_KEYS=[old_key]):
            self.organization.sourcing_api_key = 'rotate-me'
            self.organization.save()
        # New key first (encrypts new writes), old key retained so old rows still decrypt.
        with override_settings(BOM_SOURCING_ENCRYPTION_KEYS=[new_key, old_key]):
            self.assertEqual(self._reload().sourcing_api_key, 'rotate-me')

    def test_null_value_needs_no_key(self):
        with override_settings(BOM_SOURCING_ENCRYPTION_KEYS=None):
            self.organization.sourcing_api_key = None
            self.organization.save()  # must not touch Fernet
            self.assertIsNone(self._reload().sourcing_api_key)

    def test_missing_key_raises(self):
        with override_settings(BOM_SOURCING_ENCRYPTION_KEYS=None):
            self.organization.sourcing_api_key = 'needs-a-key'
            with self.assertRaises(ImproperlyConfigured):
                self.organization.save()


class TestGoogleDriveScope(TestCase):
    """django-bom owns the Drive integration; the Google login itself is the host's concern.
    The integration must distinguish an identity-only Google connection from one that was
    actually granted Drive access."""

    DRIVE_SCOPE = 'https://www.googleapis.com/auth/drive.file'

    def setUp(self):
        self.user, self.organization = create_user_and_organization()

    def _connect(self, extra_data, uid='kasper@x.com'):
        from social_django.models import UserSocialAuth
        return UserSocialAuth.objects.create(user=self.user, provider='google-oauth2', uid=uid, extra_data=extra_data)

    def test_no_connection_has_no_drive_scope(self):
        from bom.third_party_apis.google_drive import has_drive_scope
        self.assertFalse(has_drive_scope(self.user))

    def test_identity_only_connection_has_no_drive_scope(self):
        from bom.third_party_apis.google_drive import has_drive_scope
        self._connect({'scopes': ['openid', 'email', 'profile']})
        self.assertFalse(has_drive_scope(self.user))

    def test_drive_grant_has_drive_scope(self):
        from bom.third_party_apis.google_drive import has_drive_scope
        self._connect({'scopes': ['email', 'profile', self.DRIVE_SCOPE]})
        self.assertTrue(has_drive_scope(self.user))

    def test_connection_without_tracked_scopes_fails_closed(self):
        # No 'scopes' key (identity-only, or predates scope tracking): assuming Drive was
        # granted would let the user hit a hard 403 at the Drive API, so we fail closed and
        # make them reconnect via the ?drive=1 link.
        from bom.third_party_apis.google_drive import has_drive_scope
        self._connect({'access_token': 'legacy'})
        self.assertFalse(has_drive_scope(self.user))

    def test_store_drive_scope_persists_granted_scopes(self):
        from bom.third_party_apis.google_drive import has_drive_scope, store_drive_scope
        social = self._connect({'access_token': 'x'})
        backend = type('B', (), {'name': 'google-oauth2'})()
        store_drive_scope(backend, self.user, {'scope': f'email profile {self.DRIVE_SCOPE}'}, social=social)
        self.assertTrue(has_drive_scope(self.user))

    def test_store_drive_scope_updates_only_the_signed_in_account(self):
        from bom.third_party_apis.google_drive import store_drive_scope
        other = self._connect({'scopes': [self.DRIVE_SCOPE]}, uid='other@x.com')
        social = self._connect({'access_token': 'x'})
        backend = type('B', (), {'name': 'google-oauth2'})()
        store_drive_scope(backend, self.user, {'scope': 'email profile'}, social=social)
        other.refresh_from_db()
        social.refresh_from_db()
        self.assertEqual(other.extra_data['scopes'], [self.DRIVE_SCOPE])
        self.assertEqual(social.extra_data['scopes'], ['email', 'profile'])

    def test_drive_scope_found_among_several_google_accounts(self):
        from bom.third_party_apis.google_drive import has_drive_scope
        self._connect({'scopes': [self.DRIVE_SCOPE]}, uid='drive@x.com')
        self._connect({'scopes': ['email', 'profile']}, uid='identity@x.com')
        self.assertTrue(has_drive_scope(self.user))

    def test_get_service_uses_latest_drive_account(self):
        from social_django.models import UserSocialAuth
        from bom.third_party_apis import google_drive
        self._connect({'scopes': [self.DRIVE_SCOPE], 'access_token': 'older'}, uid='older@x.com')
        self._connect({'scopes': [self.DRIVE_SCOPE], 'access_token': 'newer'}, uid='newer@x.com')
        self._connect({'scopes': ['email'], 'access_token': 'identity'}, uid='identity@x.com')
        with patch.object(UserSocialAuth, 'get_access_token', autospec=True,
                          side_effect=lambda social, strategy: social.extra_data['access_token']), \
                patch.object(google_drive, 'Credentials') as mock_credentials, \
                patch.object(google_drive, 'build'):
            google_drive.get_service(self.user)
        mock_credentials.assert_called_once_with('newer')

    def test_initialize_parent_skips_without_drive_scope(self):
        from bom.third_party_apis import google_drive
        backend = type('B', (), {'name': 'google-oauth2'})()
        with patch.object(google_drive, 'create_root') as mock_create:
            google_drive.initialize_parent(backend, self.user, {'scope': 'email profile'})
        self.assertFalse(mock_create.called)

    def test_initialize_parent_provisions_with_drive_scope(self):
        from bom.third_party_apis import google_drive
        backend = type('B', (), {'name': 'google-oauth2'})()
        with patch.object(google_drive, 'create_root') as mock_create:
            google_drive.initialize_parent(backend, self.user, {'scope': f'email {self.DRIVE_SCOPE}'})
        self.assertTrue(mock_create.called)

    def test_initialize_parent_keeps_existing_root(self):
        # Every later sign-in carries the Drive scope too, so an existing root must not be replaced.
        from bom.third_party_apis import google_drive
        self.organization.google_drive_parent = 'existing-root'
        self.organization.save()
        backend = type('B', (), {'name': 'google-oauth2'})()
        with patch.object(google_drive, 'create_root') as mock_create:
            google_drive.initialize_parent(backend, self.user, {'scope': f'email {self.DRIVE_SCOPE}'})
        self.assertFalse(mock_create.called)

    def _open_part_folder(self, trashed):
        from unittest.mock import MagicMock
        from bom.third_party_apis import google_drive
        self._connect({'scopes': [self.DRIVE_SCOPE]})
        self.client.force_login(self.user)
        self.organization.google_drive_parent = 'root-id'
        self.organization.save()
        part = create_some_fake_parts(organization=self.organization)[0]
        part.google_drive_parent = 'part-id'
        part.save()
        service = MagicMock()
        service.files.return_value.get.return_value.execute.return_value = {'trashed': trashed}
        with patch.object(google_drive, 'get_service', return_value=service), \
                patch.object(google_drive, 'create_root') as mock_create_root, \
                patch.object(google_drive, 'create_part_folder') as mock_create_part_folder:
            response = self.client.get(reverse('google-drive:add-folder', kwargs={'part_id': part.id}))
        self.assertRedirects(response, 'https://drive.google.com/drive/folders/part-id', fetch_redirect_response=False)
        return mock_create_root, mock_create_part_folder

    def test_open_part_folder_recreates_trashed_folders(self):
        # Drive still returns trashed folders from files.get, so new part folders would land in the trash.
        mock_create_root, mock_create_part_folder = self._open_part_folder(trashed=True)
        self.assertTrue(mock_create_root.called)
        self.assertTrue(mock_create_part_folder.called)

    def test_open_part_folder_reuses_existing_folders(self):
        mock_create_root, mock_create_part_folder = self._open_part_folder(trashed=False)
        self.assertFalse(mock_create_root.called)
        self.assertFalse(mock_create_part_folder.called)

    def test_initialize_parent_drive_error_keeps_sign_in(self):
        from django.contrib.messages import get_messages
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory
        from bom.third_party_apis import google_drive
        request = RequestFactory().get('/auth/complete/google-oauth2/')
        request.session = self.client.session
        request._messages = FallbackStorage(request)
        backend = type('B', (), {'name': 'google-oauth2', 'strategy': type('S', (), {'request': request})()})()
        drive_api_disabled = self._http_error(403, [{'reason': 'accessNotConfigured'}])
        with patch.object(google_drive, 'create_root', side_effect=drive_api_disabled), \
                self.assertLogs('bom.third_party_apis.google_drive', 'ERROR'):
            google_drive.initialize_parent(backend, self.user, {'scope': f'email {self.DRIVE_SCOPE}'})
        self.assertEqual(len(list(get_messages(request))), 1)

    def test_connect_google_drive_starts_sign_in_with_post(self):
        # social-auth-app-django 6 only starts sign-in from a POST, so the button must be a form.
        self.client.force_login(self.user)
        begin_url = reverse('social:begin', kwargs={'backend': 'google-oauth2'})
        response = self.client.get(reverse('bom:settings', kwargs={'tab_anchor': 'organization'}))
        self.assertContains(response, f'action="{begin_url}?drive=1"')
        self.assertNotContains(response, f'href="{begin_url}')

        response = self.client.post(f'{begin_url}?drive=1')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('https://accounts.google.com/'))

    def test_drive_token_error_redirects_to_connect_button(self):
        # An expired access token with no refresh token can't be renewed, so social-auth raises.
        self._connect({'scopes': [self.DRIVE_SCOPE], 'access_token': 'expired', 'auth_time': 1_000_000_000, 'expires': 3600})
        self.client.force_login(self.user)
        response = self.client.get(reverse('google-drive:add-folder', kwargs={'part_id': 1}))
        self.assertRedirects(response, reverse('bom:settings', kwargs={'tab_anchor': 'organization'}),
                             fetch_redirect_response=False)

    def _http_error(self, status, details):
        from googleapiclient.errors import HttpError
        resp = type('R', (), {'status': status, 'reason': ''})()
        content = json.dumps({'error': {'message': 'x', 'details': details}}).encode('utf-8')
        return HttpError(resp, content)

    def test_insufficient_scope_detected(self):
        from bom.third_party_apis.google_drive import _is_insufficient_scope
        err = self._http_error(403, [{'message': 'Insufficient Permission', 'reason': 'insufficientPermissions'}])
        self.assertTrue(_is_insufficient_scope(err))

    def test_other_403_not_treated_as_insufficient_scope(self):
        from bom.third_party_apis.google_drive import _is_insufficient_scope
        err = self._http_error(403, [{'message': 'Rate limit', 'reason': 'rateLimitExceeded'}])
        self.assertFalse(_is_insufficient_scope(err))

    def test_404_not_treated_as_insufficient_scope(self):
        from bom.third_party_apis.google_drive import _is_insufficient_scope
        err = self._http_error(404, [{'reason': 'notFound'}])
        self.assertFalse(_is_insufficient_scope(err))

    def test_part_folder_name_tolerates_missing_description(self):
        from bom.third_party_apis.google_drive import _part_folder_name
        part = create_some_fake_parts(organization=self.organization)[0]
        part.revisions().update(description=None)
        self.assertEqual(_part_folder_name(part), part.full_part_number())

        part.revisions().delete()
        self.assertEqual(_part_folder_name(part), part.full_part_number())


@override_settings(BOM_SOURCING_ENCRYPTION_KEYS=[FERNET_KEY])
class TestSourcingSettings(TestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.organization = create_user_and_organization()  # owner -> admin role
        self.client.login(username='kasper', password='ghostpassword')

    def _reload(self):
        return self.organization.__class__.objects.get(pk=self.organization.pk)

    def _post(self, data):
        return self.client.post(reverse('bom:settings', kwargs={'tab_anchor': 'organization'}), data)

    def test_settings_page_renders(self):
        response = self.client.get(reverse('bom:settings', kwargs={'tab_anchor': 'organization'}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Live Sourcing')
        self.assertNotContains(response, 'id="integrations-nav"')
        # The provider <select> must carry an id (materializecss omits it) so the JS toggle
        # that shows/hides the secret field per provider can target it.
        self.assertContains(response, 'id="id_sourcing_provider"')

    def test_admin_can_set_provider_and_key(self):
        self._post({'submit-edit-sourcing': '', 'sourcing_provider': 'mouser', 'sourcing_api_key': 'my-key', 'sourcing_api_secret': ''})
        org = self._reload()
        self.assertEqual(org.sourcing_provider, 'mouser')
        self.assertEqual(org.sourcing_api_key, 'my-key')

    def test_blank_key_keeps_existing(self):
        self.organization.sourcing_api_key = 'keep-me'
        self.organization.save()
        self._post({'submit-edit-sourcing': '', 'sourcing_provider': 'nexar', 'sourcing_api_key': '', 'sourcing_api_secret': 'client-secret'})
        org = self._reload()
        self.assertEqual(org.sourcing_api_key, 'keep-me')       # unchanged on blank submit
        self.assertEqual(org.sourcing_api_secret, 'client-secret')
        self.assertEqual(org.sourcing_provider, 'nexar')

    def test_secret_never_rendered(self):
        self.organization.sourcing_api_key = 'top-secret-value'
        self.organization.save()
        response = self.client.get(reverse('bom:settings', kwargs={'tab_anchor': 'organization'}))
        self.assertNotContains(response, 'top-secret-value')

    def test_status_shows_connected_and_hides_form_when_configured(self):
        self.organization.sourcing_provider = 'mouser'
        self.organization.sourcing_api_key = 'my-key'
        self.organization.save()
        response = self.client.get(reverse('bom:settings', kwargs={'tab_anchor': 'organization'}))
        self.assertContains(response, 'Connected to')
        self.assertContains(response, 'Disconnect Mouser')
        self.assertContains(response, 'Test connection')
        # Form is hidden while connected.
        self.assertNotContains(response, 'name="submit-edit-sourcing"')

    def test_form_shown_when_not_connected(self):
        self.organization.sourcing_provider = 'mouser'
        self.organization.save()
        response = self.client.get(reverse('bom:settings', kwargs={'tab_anchor': 'organization'}))
        self.assertContains(response, 'name="submit-edit-sourcing"')
        self.assertNotContains(response, 'Disconnect')

    def test_nexar_needs_both_key_and_secret_to_be_connected(self):
        self.organization.sourcing_provider = 'nexar'
        self.organization.sourcing_api_key = 'client-id-only'
        self.organization.save()
        response = self.client.get(reverse('bom:settings', kwargs={'tab_anchor': 'organization'}))
        # Only the client id is set, so Nexar is not connected -- the form is still shown.
        self.assertContains(response, 'name="submit-edit-sourcing"')
        self.assertNotContains(response, 'Disconnect')

    def test_test_connection_success(self):
        self.organization.sourcing_provider = 'mouser'
        self.organization.sourcing_api_key = 'my-key'
        self.organization.save()
        with patch('bom.views.views.build_provider') as mock_build:
            mock_build.return_value.match.return_value = {}
            response = self._post({'submit-test-sourcing': '1'})
        self.assertTrue(mock_build.return_value.match.called)
        self.assertContains(response, 'connection OK')

    def test_test_connection_surfaces_provider_error(self):
        from bom.third_party_apis.base_api import BaseApiError

        self.organization.sourcing_provider = 'mouser'
        self.organization.sourcing_api_key = 'my-key'
        self.organization.save()
        with patch('bom.views.views.build_provider') as mock_build:
            mock_build.return_value.match.side_effect = BaseApiError("Nexar denied access ... Supply role/plan")
            response = self._post({'submit-test-sourcing': '1'})
        self.assertContains(response, 'connection failed')
        self.assertContains(response, 'Supply role/plan')

    def test_test_connection_requires_admin(self):
        self.organization.sourcing_provider = 'mouser'
        self.organization.sourcing_api_key = 'my-key'
        self.organization.save()
        viewer = User.objects.create_user('viewer2', 'v2@x.com', 'pw')
        viewer.bom_profile(organization=self.organization)
        self.client.logout()
        self.client.login(username='viewer2', password='pw')
        with patch('bom.views.views.build_provider') as mock_build:
            self._post({'submit-test-sourcing': '1'})
        self.assertFalse(mock_build.called)

    def test_clear_credentials(self):
        self.organization.sourcing_api_key = 'my-key'
        self.organization.sourcing_api_secret = 'my-secret'
        self.organization.save()
        self._post({'submit-clear-sourcing': '1'})
        org = self._reload()
        self.assertFalse(org.sourcing_api_key)
        self.assertFalse(org.sourcing_api_secret)

    def test_non_admin_cannot_edit(self):
        viewer = User.objects.create_user('viewer', 'v@x.com', 'pw')
        viewer.bom_profile(organization=self.organization)  # default role -> not admin
        self.client.logout()
        self.client.login(username='viewer', password='pw')
        self.client.post(reverse('bom:settings', kwargs={'tab_anchor': 'organization'}),
                         {'submit-edit-sourcing': '', 'sourcing_provider': 'mouser', 'sourcing_api_key': 'sneaky', 'sourcing_api_secret': ''})
        self.assertNotEqual(self._reload().sourcing_api_key, 'sneaky')


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestImmutableRevisioning(TransactionTestCase):
    """Test immutable revisioning feature for Released PartRevisions."""

    def setUp(self):
        self.client = Client()
        self.user, self.organization = create_user_and_organization()
        self.profile = self.user.bom_profile(organization=self.organization)
        self.profile.role = 'A'
        self.profile.save()

        self.p1, self.p2, self.p3, self.p4 = create_some_fake_parts(organization=self.organization)
        self.pr1 = self.p1.latest()

        self.prop_def, _, _, _, _ = create_some_fake_part_revision_property_definitions(self.organization)

    def test_released_parts_are_locked(self):
        """Confirm Released parts reject changes to attributes, properties, and BOMs."""
        from django.core.exceptions import ValidationError
        from .models import PartRevisionProperty

        # 1. Setup a Draft part with data
        self.pr1.configuration = constants.CONFIGURATION_TYPE_DRAFT
        self.pr1.save()
        prop = PartRevisionProperty.objects.create(part_revision=self.pr1, property_definition=self.prop_def,
                                                   value_raw="10")
        subpart = self.pr1.assembly.subparts.first()  # Created by fake_parts

        # 2. Lock it (Release)
        self.pr1.configuration = constants.CONFIGURATION_TYPE_RELEASED
        self.pr1.save()

        # 3. Assert Attributes are Locked
        self.pr1.description = "Hacker was here"
        with self.assertRaisesRegex(ValidationError, "Cannot modify Released PartRevision"):
            self.pr1.save()

        # 4. Assert Properties are Locked (Edit/Add/Delete)
        prop.value_raw = "20"
        with self.assertRaisesRegex(ValidationError, "Cannot modify properties"):
            prop.save()

        with self.assertRaisesRegex(ValidationError, "Cannot modify properties"):
            PartRevisionProperty.objects.create(part_revision=self.pr1, property_definition=self.prop_def,
                                                value_raw="99")

        # 5. Assert BOM is Locked
        if subpart:
            subpart.count = 999
            with self.assertRaisesRegex(ValidationError, "Cannot modify subparts"):
                subpart.save()

    def test_state_transitions(self):
        """Test valid and invalid lifecycle movements."""
        from django.core.exceptions import ValidationError

        self.pr1.configuration = constants.CONFIGURATION_TYPE_RELEASED
        self.pr1.save()

        # Fail: Released -> Draft (Without Admin user passed)
        self.pr1.configuration = constants.CONFIGURATION_TYPE_DRAFT
        with self.assertRaisesRegex(ValidationError, "Only Admins"):
            self.pr1.save()

        # Pass: Released -> Draft (WITH Admin user passed)
        self.pr1.configuration = constants.CONFIGURATION_TYPE_DRAFT
        self.pr1.save(user=self.user)
        self.assertEqual(self.pr1.configuration, constants.CONFIGURATION_TYPE_DRAFT)

    def test_obsolete_constraints(self):
        """Test unique logic for Obsolete parts (cant be added to new BOMs)."""
        from django.core.exceptions import ValidationError

        self.pr1.configuration = constants.CONFIGURATION_TYPE_OBSOLETE
        self.pr1.save()

        # Try to use this obsolete part in a NEW BOM
        new_subpart = Subpart(part_revision=self.pr1, count=1)
        with self.assertRaisesRegex(ValidationError, "Cannot add Obsolete PartRevision"):
            new_subpart.save()

    def test_immutable_helper(self):
        """Verify is_immutable returns correct boolean for all states."""
        # DRAFT = False
        self.pr1.configuration = constants.CONFIGURATION_TYPE_DRAFT
        self.assertFalse(self.pr1.is_immutable())

        # IN_REVIEW = True (Fixed from AI's version)
        self.pr1.configuration = constants.CONFIGURATION_TYPE_IN_REVIEW
        self.assertTrue(self.pr1.is_immutable())

        # RELEASED = True
        self.pr1.configuration = constants.CONFIGURATION_TYPE_RELEASED
        self.assertTrue(self.pr1.is_immutable())


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestQueryCountDoesNotGrowWithRows(TestCase):
    def setUp(self):
        self.user, self.organization = create_user_and_organization()
        self.part_class = PartClass.objects.create(code='500', name='Switches', organization=self.organization)
        self.manufacturer = Manufacturer.objects.create(name='Acme', organization=self.organization)
        self.assembly_part = self.create_part_with_revision()
        self.rows_added = 0
        self.client.force_login(self.user)

    def create_part_with_revision(self):
        part = Part.objects.create(number_class=self.part_class, organization=self.organization)
        manufacturer_part = ManufacturerPart.objects.create(
            part=part, manufacturer=self.manufacturer, manufacturer_part_number=f'MPN-{part.id}')
        part.primary_manufacturer_part = manufacturer_part
        part.save()
        PartRevision.objects.create(part=part, revision='1', description=f'Part {part.id}')
        return part

    def add_rows(self, count):
        for _ in range(count):
            self.rows_added += 1
            self.create_part_with_revision()
            member = User.objects.create_user(f'member{self.rows_added}', password='memberpassword')
            member.bom_profile(organization=self.organization)
            quantity_of_measure = QuantityOfMeasure.objects.create(
                name=f'Quantity {self.rows_added}', organization=self.organization)
            for index in range(4):
                UnitDefinition.objects.create(
                    name=f'Unit {self.rows_added}.{index}', symbol=f'u{index}', organization=self.organization,
                    quantity_of_measure=quantity_of_measure, base_multiplier=Decimal(10) ** index)

    def query_count(self, url):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(queries)

    def assertQueryCountConstant(self, url):
        self.add_rows(3)
        query_count_with_few_rows = self.query_count(url)
        self.add_rows(3)
        self.assertEqual(self.query_count(url), query_count_with_few_rows)

    def test_part_list(self):
        self.assertQueryCountConstant(reverse('bom:home'))

    def test_manage_bom(self):
        part_revision = self.assembly_part.latest()
        self.assertQueryCountConstant(reverse(
            'bom:part-manage-bom', kwargs={'part_id': self.assembly_part.id, 'part_revision_id': part_revision.id}))

    def test_settings(self):
        self.assertQueryCountConstant(reverse('bom:settings'))

    def test_part_info_bom(self):
        part_revision = self.assembly_part.latest()
        seller = Seller.objects.create(name='Digi', organization=self.organization)

        def add_subparts(count):
            for _ in range(count):
                subassembly_part = self.create_part_with_revision()
                part_revision.assembly.subparts.add(create_a_fake_subpart(subassembly_part.latest(), count=2))
                leaf_part = self.create_part_with_revision()
                subassembly_part.latest().assembly.subparts.add(create_a_fake_subpart(leaf_part.latest(), count=3))
                for part in (subassembly_part, leaf_part):
                    ManufacturerPart.objects.create(part=part, manufacturer=self.manufacturer,
                                                    manufacturer_part_number=f'ALT-{part.id}')
                    create_a_fake_seller_part(seller, part.primary_manufacturer_part, 1, 1, 1, 7, nre_cost=0)

        url = reverse('bom:part-info-history',
                      kwargs={'part_id': self.assembly_part.id, 'part_revision_id': part_revision.id})
        add_subparts(3)
        query_count_with_few_subparts = self.query_count(url)
        add_subparts(3)
        self.assertEqual(self.query_count(url), query_count_with_few_subparts)

    def test_optimal_seller(self):
        part = self.create_part_with_revision()
        seller = Seller.objects.create(name='Digi', organization=self.organization)

        def add_seller_parts(count):
            for minimum_order_quantity in range(1, count + 1):
                create_a_fake_seller_part(seller, part.primary_manufacturer_part, minimum_order_quantity, 1, 1, 7,
                                          nre_cost=0)

        def optimal_seller_query_count():
            with CaptureQueriesContext(connection) as queries:
                part.optimal_seller(quantity=100)
                part.primary_manufacturer_part.optimal_seller(quantity=100)
            return len(queries)

        add_seller_parts(3)
        query_count_with_few_seller_parts = optimal_seller_query_count()
        add_seller_parts(3)
        self.assertEqual(optimal_seller_query_count(), query_count_with_few_seller_parts)

    def test_part_revision_form_properties(self):
        part_revision = self.assembly_part.latest()

        def add_properties(count):
            for _ in range(count):
                self.rows_added += 1
                quantity_of_measure = QuantityOfMeasure.objects.create(
                    name=f'Quantity {self.rows_added}', organization=self.organization)
                unit = UnitDefinition.objects.create(
                    name=f'Unit {self.rows_added}', symbol='u', organization=self.organization,
                    quantity_of_measure=quantity_of_measure)
                definition = PartRevisionPropertyDefinition.objects.create(
                    code=f'property{self.rows_added}', name=f'Property {self.rows_added}',
                    type=constants.PART_REVISION_PROPERTY_TYPE_DECIMAL, organization=self.organization,
                    quantity_of_measure=quantity_of_measure)
                self.part_class.property_definitions.add(definition)
                PartRevisionProperty.objects.create(part_revision=part_revision, property_definition=definition,
                                                    value_raw='1', unit_definition=unit)

        def form_query_count():
            with CaptureQueriesContext(connection) as queries:
                PartRevisionForm(instance=part_revision, organization=self.organization, part_class=self.part_class)
            return len(queries)

        add_properties(3)
        query_count_with_few_properties = form_query_count()
        add_properties(3)
        self.assertEqual(form_query_count(), query_count_with_few_properties)


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT, CACHES={'default': {
    'BACKEND': 'django.core.cache.backends.db.DatabaseCache', 'LOCATION': 'bom_test_cache'}})
class TestPricingQueryCountWithDatabaseCache(TestCase):
    """Production uses DatabaseCache, so each read of a part's cached build quantity is a query too."""

    def setUp(self):
        call_command('createcachetable', verbosity=0)
        self.user, self.organization = create_user_and_organization()
        self.part_class = PartClass.objects.create(code='500', name='Switches', organization=self.organization)
        self.manufacturer = Manufacturer.objects.create(name='Acme', organization=self.organization)
        self.seller = Seller.objects.create(name='Digi', organization=self.organization)
        self.assembly_part = self.create_part()
        self.client.force_login(self.user)

    def create_part(self):
        part = Part.objects.create(number_class=self.part_class, organization=self.organization)
        part.primary_manufacturer_part = self.create_manufacturer_part(part, f'MPN-{part.id}')
        part.save()
        PartRevision.objects.create(part=part, revision='1', description=f'Part {part.id}')
        return part

    def create_manufacturer_part(self, part, manufacturer_part_number):
        manufacturer_part = ManufacturerPart.objects.create(
            part=part, manufacturer=self.manufacturer, manufacturer_part_number=manufacturer_part_number)
        create_a_fake_seller_part(self.seller, manufacturer_part, 1, 1, 2, 7, nre_cost=0)
        create_a_fake_seller_part(self.seller, manufacturer_part, 10, 1, 1, 7, nre_cost=0)
        return manufacturer_part

    def add_bom_lines_and_sourcing(self, count):
        part_revision = self.assembly_part.latest()
        for _ in range(count):
            subassembly_part = self.create_part()
            part_revision.assembly.subparts.add(create_a_fake_subpart(subassembly_part.latest(), count=2))
            leaf_part = self.create_part()
            subassembly_part.latest().assembly.subparts.add(create_a_fake_subpart(leaf_part.latest(), count=3))
            for part in (subassembly_part, leaf_part, self.assembly_part):
                self.create_manufacturer_part(part, f'ALT-{part.id}-{ManufacturerPart.objects.count()}')

    def assertQueryCountConstant(self, function):
        def query_count():
            with CaptureQueriesContext(connection) as queries:
                function()
            return len(queries)

        self.add_bom_lines_and_sourcing(3)
        query_count_with_few_lines = query_count()
        self.add_bom_lines_and_sourcing(3)
        self.assertEqual(query_count(), query_count_with_few_lines)

    def test_part_info(self):
        url = reverse('bom:part-info', kwargs={'part_id': self.assembly_part.id})
        self.assertQueryCountConstant(lambda: self.assertEqual(self.client.get(url).status_code, 200))

    def test_manufacturer_info(self):
        url = reverse('bom:manufacturer-info', kwargs={'manufacturer_id': self.manufacturer.id})
        self.assertQueryCountConstant(lambda: self.assertEqual(self.client.get(url).status_code, 200))

    def test_bom_report(self):
        for flat in (False, True):
            with self.subTest(flat=flat):
                self.assertQueryCountConstant(lambda: bom_report(self.assembly_part.latest(), quantity=10, flat=flat))

    def test_part_detail(self):
        self.assertQueryCountConstant(lambda: part_detail(self.assembly_part.latest()))

    def test_bom_csv_sourcing_detailed_seller_parts(self):
        def seller_part_and_cache_query_count():
            with CaptureQueriesContext(connection) as queries:
                bom_csv(self.assembly_part.latest(), sourcing_detailed=True)
            return len([query for query in queries if 'bom_sellerpart' in query['sql'] or 'bom_test_cache' in query['sql']])

        self.add_bom_lines_and_sourcing(3)
        query_count_with_few_lines = seller_part_and_cache_query_count()
        self.add_bom_lines_and_sourcing(3)
        self.assertEqual(seller_part_and_cache_query_count(), query_count_with_few_lines)

    def test_prefetched_optimal_seller_matches_single_part_lookup(self):
        self.add_bom_lines_and_sourcing(1)
        cache.set(f'{self.assembly_part.id}_qty', 5)
        manufacturer_parts = ManufacturerPart.prefetch_seller_parts(self.assembly_part.manufacturer_parts())
        for manufacturer_part in manufacturer_parts:
            self.assertEqual(manufacturer_part.optimal_seller_part, manufacturer_part.optimal_seller())
            self.assertEqual(list(manufacturer_part.sellerpart_set.all()), list(manufacturer_part.seller_parts()))


class TestBomLinePairsManufacturerPartWithSeller(TestCase):
    def setUp(self):
        self.user, self.organization = create_user_and_organization()
        part_class = PartClass.objects.create(code='500', name='Capacitors', organization=self.organization,
                                              sourcing_enabled=True)
        self.digi = Seller.objects.create(name='Digi', organization=self.organization)
        self.lcsc = Seller.objects.create(name='LCSC', organization=self.organization)

        self.assembly_part = Part.objects.create(number_class=part_class, organization=self.organization)
        PartRevision.objects.create(part=self.assembly_part, revision='1')
        self.capacitor = Part.objects.create(number_class=part_class, organization=self.organization)
        PartRevision.objects.create(part=self.capacitor, revision='1')
        self.assembly_part.latest().assembly.subparts.add(create_a_fake_subpart(self.capacitor.latest(), count=1))

        self.primary = ManufacturerPart.objects.create(
            part=self.capacitor, manufacturer_part_number='TCC1206',
            manufacturer=Manufacturer.objects.create(name='CCTC', organization=self.organization))
        self.alternate = ManufacturerPart.objects.create(
            part=self.capacitor, manufacturer_part_number='GRM31',
            manufacturer=Manufacturer.objects.create(name='Murata', organization=self.organization))
        self.capacitor.primary_manufacturer_part = self.primary
        self.capacitor.save()
        self.primary_offer = create_a_fake_seller_part(self.digi, self.primary, 1, 1, 0.10, 7, nre_cost=0)
        self.alternate_offer = create_a_fake_seller_part(self.lcsc, self.alternate, 1, 1, 0.01, 7, nre_cost=0)

    def capacitor_line(self, report):
        return next(line for line in report['items'] if line['part_number'] == self.capacitor.full_part_number())

    def capacitor_csv_row(self, **kwargs):
        rows = csv.DictReader(io.StringIO(bom_csv(self.assembly_part.latest(), **kwargs)))
        return next(row for row in rows if row['part_number'] == self.capacitor.full_part_number())

    def test_line_buys_from_primary_even_when_an_alternate_is_cheaper(self):
        for flat in (False, True):
            with self.subTest(flat=flat):
                line = self.capacitor_line(bom_report(self.assembly_part.latest(), quantity=10, flat=flat))
                self.assertEqual((line['manufacturer'], line['manufacturer_part_number'], line['seller']),
                                 ('CCTC', 'TCC1206', 'Digi'))

    def test_line_falls_back_to_an_alternate_and_shows_its_manufacturer_part(self):
        self.primary_offer.delete()
        line = self.capacitor_line(bom_report(self.assembly_part.latest(), quantity=10))
        self.assertEqual((line['manufacturer'], line['manufacturer_part_number'], line['seller']),
                         ('Murata', 'GRM31', 'LCSC'))

    def test_export_manufacturer_and_seller_columns_describe_the_same_part(self):
        self.primary_offer.delete()
        row = self.capacitor_csv_row()
        self.assertEqual((row['manufacturer_name'], row['manufacturer_part_number'], row['seller']),
                         ('Murata', 'GRM31', 'LCSC'))

    def test_sourcing_detailed_export_lists_the_other_offers_once(self):
        row = self.capacitor_csv_row(sourcing_detailed=True)
        self.assertEqual((row['manufacturer_part_number'], row['seller']), ('TCC1206', 'Digi'))
        self.assertEqual((row['manufacturer_part_number_1'], row['seller_1']), ('GRM31', 'LCSC'))
        self.assertNotIn('seller_2', row)

    def test_bom_tables_mark_a_line_priced_from_an_alternate(self):
        self.client.force_login(self.user)
        url = reverse('bom:part-info', kwargs={'part_id': self.assembly_part.id})
        self.assertNotContains(self.client.get(url), '>Alternate</span>')
        self.primary_offer.delete()
        self.assertContains(self.client.get(url), '>Alternate</span>', count=2)
        line = self.assembly_part.latest().flat(10).as_dict()['parts'][str(self.capacitor.latest().id)]
        self.assertFalse(line['manufacturer_part']['is_primary'])

    def test_live_pricing_quotes_the_primary_manufacturer_part(self):
        ManufacturerPart.objects.create(part=self.capacitor, manufacturer_part_number='CL31')
        sourcing_parts = self.assembly_part.latest().flat(10).sourcing_parts()
        self.assertEqual(sourcing_parts[str(self.capacitor.latest().id)], self.primary)
