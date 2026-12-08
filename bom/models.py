from __future__ import unicode_literals

import hashlib
import logging
import secrets
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError, ObjectDoesNotExist
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Prefetch, prefetch_related_objects
from django.utils import timezone
from django.utils.text import slugify
from djmoney.contrib.exchange.exceptions import MissingRate
from djmoney.contrib.exchange.models import convert_money
from djmoney.models.fields import CURRENCY_CHOICES, CurrencyField, MoneyField
from math import ceil
from social_django.models import UserSocialAuth

from .base_classes import AsDictModel
from .constants import *
from .csv_headers import PartsListCSVHeaders, PartsListCSVHeadersSemiIntelligent, BOMIndentedCSVHeaders, \
    BOMFlatCSVHeaders
from .fields import EncryptedTextField
from .part_bom import PartBom, PartBomItem, PartIndentedBomItem, WhereUsed, WhereUsedItem
from .utils import increment_str, listify_string, prep_for_sorting_nicely, stringify_list, strip_trailing_zeros
from .validators import alphanumeric

logger = logging.getLogger(__name__)

MANUFACTURER_PARTS_LOCKED_MESSAGE = 'Revise this part to change its manufacturer parts.'
User = get_user_model()


def get_user_meta_model():
    from django.apps import apps
    from django.conf import settings
    return apps.get_model(settings.BOM_USER_META_MODEL)


def get_organization_model():
    from django.apps import apps
    from django.conf import settings
    return apps.get_model(settings.BOM_ORGANIZATION_MODEL)


def _user_meta(self, organization=None):
    from django.apps import apps
    from django.conf import settings
    UserMetaModel = apps.get_model(settings.BOM_USER_META_MODEL)
    meta, created = UserMetaModel.objects.get_or_create(
        user=self,
        defaults={'organization': organization}
    )
    return meta


class OrganizationManager(models.Manager):
    def available_to(self, organization):
        return self.get_queryset().filter(
            models.Q(organization=organization) |
            models.Q(organization__isnull=True)
        )

    def for_user(self, user):
        profile = user.bom_profile()
        organization = profile.organization
        return self.available_to(organization)


class OrganizationScopedModel(models.Model):
    organization = models.ForeignKey(settings.BOM_ORGANIZATION_MODEL, on_delete=models.CASCADE, db_index=True)

    objects = OrganizationManager()

    class Meta:
        abstract = True


class OrganizationOptionalModel(models.Model):
    organization = models.ForeignKey(settings.BOM_ORGANIZATION_MODEL, on_delete=models.CASCADE, db_index=True,
                                     null=True, blank=True, help_text="Leave empty for a Global/System record.")

    objects = OrganizationManager()

    class Meta:
        abstract = True


class AbstractOrganization(models.Model):
    name = models.CharField(max_length=255, default=None)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    number_scheme = models.CharField(max_length=1, choices=NUMBER_SCHEMES, default=NUMBER_SCHEME_SEMI_INTELLIGENT)
    number_class_code_len = models.PositiveIntegerField(default=NUMBER_CLASS_CODE_LEN_DEFAULT,
                                                        validators=[MinValueValidator(NUMBER_CLASS_CODE_LEN_MIN),
                                                                    MaxValueValidator(NUMBER_CLASS_CODE_LEN_MAX)])
    number_item_len = models.PositiveIntegerField(default=NUMBER_ITEM_LEN_DEFAULT,
                                                  validators=[MinValueValidator(NUMBER_ITEM_LEN_MIN),
                                                              MaxValueValidator(NUMBER_ITEM_LEN_MAX)])
    number_variation_len = models.PositiveIntegerField(default=NUMBER_VARIATION_LEN_DEFAULT,
                                                       validators=[MinValueValidator(NUMBER_VARIATION_LEN_MIN),
                                                                   MaxValueValidator(NUMBER_VARIATION_LEN_MAX)])
    google_drive_parent = models.CharField(max_length=128, blank=True, default=None, null=True)
    currency = CurrencyField(max_length=3, choices=CURRENCY_CHOICES, default='USD')
    sourcing_provider = models.CharField(max_length=32, choices=SOURCING_PROVIDERS, default='nexar', blank=True)
    sourcing_api_key = EncryptedTextField(null=True, blank=True)
    sourcing_api_secret = EncryptedTextField(null=True, blank=True)

    subscription = models.CharField(max_length=1, choices=SUBSCRIPTION_TYPES)
    subscription_quantity = models.IntegerField(default=0)

    def number_cs(self):
        return "C" * self.number_class_code_len

    def number_ns(self):
        return "N" * self.number_item_len

    def number_vs(self):
        return "V" * self.number_variation_len

    def _starter_class_code(self, digit):
        return str(digit).ljust(self.number_class_code_len, '0')

    def create_starter_part_classes(self):
        """Create STARTER_PART_CLASSES for a semi-intelligent organization, skipping codes already in use.

        Semi-intelligent numbering requires a part class on every part, so a new organization with no
        part classes can't create or upload a single part until it has some.
        """
        if self.number_scheme != NUMBER_SCHEME_SEMI_INTELLIGENT:
            return []

        existing_codes = set(PartClass.objects.filter(organization=self).values_list('code', flat=True))
        part_classes = []
        for digit, name, comment in STARTER_PART_CLASSES:
            code = self._starter_class_code(digit)
            if code not in existing_codes:
                part_classes.append(PartClass(organization=self, code=code, name=name, comment=comment))
        return PartClass.objects.bulk_create(part_classes)

    def example_part_number(self):
        """A part number in this organization's format, numbered the way a first new part would be."""
        if self.number_scheme == NUMBER_SCHEME_INTELLIGENT:
            return 'C0402X5R33PF'

        first_part_class = PartClass.objects.filter(organization=self).first()
        code = first_part_class.code if first_part_class else self._starter_class_code(1)
        part_number = f"{code}-{'1'.zfill(self.number_item_len)}"
        if self.number_variation_len > 0:
            part_number += f"-{'0'.zfill(self.number_variation_len)}"
        return part_number

    def __str__(self):
        return u'%s' % self.name

    def seller_parts(self):
        return SellerPart.objects.filter(seller__organization=self)

    def part_list_csv_headers(self):
        if self.number_scheme == NUMBER_SCHEME_INTELLIGENT:
            headers = PartsListCSVHeaders()
        else:
            headers = PartsListCSVHeadersSemiIntelligent()

        # Add dynamic headers
        definitions = PartRevisionPropertyDefinition.objects.available_to(self).all()
        headers.add_dynamic_headers(definitions)
        return headers

    def bom_indented_csv_headers(self):
        headers = BOMIndentedCSVHeaders()
        definitions = PartRevisionPropertyDefinition.objects.available_to(self).all()
        headers.add_dynamic_headers(definitions)
        return headers

    def bom_flat_csv_headers(self):
        headers = BOMFlatCSVHeaders()
        definitions = PartRevisionPropertyDefinition.objects.available_to(self).all()
        headers.add_dynamic_headers(definitions)
        return headers

    @property
    def email(self):
        return self.owner.email

    class Meta:
        abstract = True


class Organization(AbstractOrganization):
    class Meta:
        swappable = 'BOM_ORGANIZATION_MODEL'
        permissions = (
            ("manage_members", "Can manage organization members"),
        )


class AbstractUserMeta(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, db_index=True, on_delete=models.CASCADE)
    organization = models.ForeignKey(settings.BOM_ORGANIZATION_MODEL, blank=True, null=True, on_delete=models.CASCADE)
    role = models.CharField(max_length=1, choices=ROLE_TYPES)
    email_verified_at = models.DateTimeField(null=True, blank=True)

    def mark_email_verified(self):
        self.email_verified_at = timezone.now()
        self.save(update_fields=['email_verified_at'])

    def get_or_create_organization(self):
        if self.organization is None:
            if self.user.first_name == '' and self.user.last_name == '':
                org_name = self.user.username
            else:
                org_name = self.user.first_name + ' ' + self.user.last_name

            OrganizationModel = apps.get_model(settings.BOM_ORGANIZATION_MODEL)
            organization, created = OrganizationModel.objects.get_or_create(owner=self.user, defaults={'name': org_name,
                                                                                                       'subscription': 'F'})

            self.organization = organization
            self.role = 'A'
            self.save()
        return self.organization

    def google_authenticated(self) -> bool:
        try:
            self.user.social_auth.get(provider='google-oauth2')
            return True
        except UserSocialAuth.DoesNotExist:
            return False

    def is_organization_owner(self) -> bool:
        return self.organization.owner == self.user if self.organization else False

    def can_manage_organization(self) -> bool:
        return self.role == ROLE_TYPE_ADMIN or self.is_organization_owner()

    class Meta:
        abstract = True


class UserMeta(AbstractUserMeta):
    class Meta:
        swappable = 'BOM_USER_META_MODEL'


class PartClass(OrganizationScopedModel):
    code = models.CharField(max_length=NUMBER_CLASS_CODE_LEN_MAX, validators=[alphanumeric])
    name = models.CharField(max_length=255, default=None)
    comment = models.CharField(max_length=255, default='', blank=True)
    sourcing_enabled = models.BooleanField(default=False)
    property_definitions = models.ManyToManyField('PartRevisionPropertyDefinition', blank=True,
                                                  related_name='part_classes')

    class Meta(OrganizationScopedModel.Meta):
        unique_together = [['code', 'organization', ], ]
        ordering = ['code']
        indexes = [
            models.Index(fields=['organization', 'code']),
        ]

    def __str__(self):
        return f'{self.code}: {self.name}'


class Manufacturer(OrganizationScopedModel, AsDictModel):
    name = models.CharField(max_length=128, default=None)
    approval_status = models.CharField(
        max_length=1,
        choices=APPROVAL_STATUS_TYPES,
        default=APPROVAL_STATUS_PROBATION
    )
    last_audit_date = models.DateField(null=True, blank=True)

    class Meta(OrganizationScopedModel.Meta):
        ordering = ['name']

    def __str__(self):
        return u'%s' % self.name


# Part contains the root information for a component. Parts have attributes that can be changed over time
# (see PartRevision). Part numbers can be changed over time, but these cannot be tracked, as it is not a practice
# that should be done often.
class Part(OrganizationScopedModel):
    number_class = models.ForeignKey(PartClass, default=None, blank=True, null=True, related_name='number_class', on_delete=models.CASCADE, db_index=True)
    number_item = models.CharField(max_length=NUMBER_ITEM_LEN_MAX, default=None, blank=True)
    number_variation = models.CharField(max_length=NUMBER_VARIATION_LEN_MAX, default=None, blank=True, null=True, validators=[alphanumeric])
    primary_manufacturer_part = models.ForeignKey('ManufacturerPart', default=None, null=True, blank=True,
                                                  on_delete=models.SET_NULL, related_name='primary_manufacturer_part')
    google_drive_parent = models.CharField(max_length=128, blank=True, default=None, null=True)
    image = models.ImageField(upload_to='part_images/', blank=True, null=True,
                              help_text='A picture to help identify this part.')

    class Meta(OrganizationScopedModel.Meta):
        unique_together = ['number_class', 'number_item', 'number_variation', 'organization', ]
        indexes = [
            models.Index(fields=['organization', 'number_class']),
        ]

    def full_part_number(self):
        if self.organization.number_scheme == NUMBER_SCHEME_SEMI_INTELLIGENT and self.number_class is not None:
            if self.organization.number_variation_len > 0:
                return f"{self.number_class.code}-{self.number_item}-{self.number_variation}"
            else:
                return f"{self.number_class.code}-{self.number_item}"
        else:
            return self.number_item

    @staticmethod
    def _expect_length(value, expected_len, units_word, label):
        if len(value) != expected_len:
            raise AttributeError(f"Expect {expected_len} {units_word} for {label}")

    @staticmethod
    def verify_format_number_class(number_class, organization):
        Part._expect_length(number_class, organization.number_class_code_len, 'digits', 'number class')
        if number_class is not None:
            for c in number_class:
                if not (c.isdigit() or c.isalpha()):
                    raise AttributeError(f"{c} is not a proper character for a number class")
        return number_class

    @staticmethod
    def verify_format_number_item(number_item, organization):
        Part._expect_length(number_item, organization.number_item_len, 'digits', 'number item')
        if number_item is not None:
            for c in number_item:
                if not c.isdigit():
                    raise AttributeError(f"{c} is not a proper character for a number item")
        return number_item

    @staticmethod
    def verify_format_number_variation(number_variation, organization):
        Part._expect_length(number_variation, organization.number_variation_len, 'characters', 'number variation')
        if number_variation is not None:
            for c in number_variation:
                if not c.isalnum():
                    raise AttributeError(f"{c} is not a proper character for a number variation. Must be alphanumeric.")
        return number_variation

    @staticmethod
    def parse_part_number(part_number, organization):
        if part_number is None:
            raise AttributeError("Cannot parse empty part number")
        if organization.number_scheme == NUMBER_SCHEME_SEMI_INTELLIGENT:
            try:
                (number_class, number_item, number_variation) = Part.parse_partial_part_number(part_number, organization)
            except IndexError:
                raise AttributeError("Invalid part number. Does not match organization preferences.")

            if number_class is None:
                raise AttributeError("Missing part number part class")
            if number_item is None:
                raise AttributeError("Missing part number item number")
            if number_variation is None and organization.number_class_code_len != 0 and organization.number_variation_len > 0:
                raise AttributeError("Missing part number part item variation")

            return number_class, number_item, number_variation
        else:
            return None, part_number, None

    @staticmethod
    def parse_partial_part_number(part_number, organization, validate=True):
        if organization.number_scheme == NUMBER_SCHEME_SEMI_INTELLIGENT:
            elements = part_number.split('-')

            number_class = elements[0] if len(elements) >= 1 else None
            number_item = elements[1] if len(elements) >= 2 else None
            number_variation = elements[2] if len(elements) >= 3 else None

            if validate:
                if len(elements) >= 2:
                    number_class = Part.verify_format_number_class(elements[0], organization)
                    number_item = Part.verify_format_number_item(elements[1], organization)
                if len(elements) >= 3:
                    number_variation = Part.verify_format_number_variation(elements[2], organization)

            return number_class, number_item, number_variation
        else:
            return None, part_number, None

    @classmethod
    def from_part_number(cls, part_number, organization):
        (number_class, number_item, number_variation) = Part.parse_part_number(part_number, organization)
        if organization.number_scheme == NUMBER_SCHEME_SEMI_INTELLIGENT:
            return Part.objects.get(
                number_class__code=number_class,
                number_class__organization=organization,
                number_item=number_item,
                number_variation=number_variation,
                organization=organization
            )
        return Part.objects.get(
            number_item=number_item,
            organization=organization
        )

    @classmethod
    def from_manufacturer_part_number(cls, manufacturer_part_number, organization):
        part = Part.objects.filter(
            primary_manufacturer_part__manufacturer_part_number=manufacturer_part_number,
            organization=organization
        )
        if len(part) == 1:
            return part[0]
        elif len(part) == 0:
            return None
        else:
            raise ValueError('Too many objects found')

    def description(self):
        return self.latest().description if self.latest() is not None else ''

    def latest(self):
        return self.revisions().order_by('-id').first()

    def manufacturer_parts_locked(self):
        latest = self.latest()
        return latest is not None and latest.is_immutable()

    def revisions(self):
        return PartRevision.objects.filter(part=self)

    def seller_parts(self, exclude_primary=False):
        manufacturer_parts = ManufacturerPart.objects.filter(part=self)
        q = SellerPart.objects.filter(manufacturer_part__in=manufacturer_parts).order_by('seller', 'minimum_order_quantity')\
            .select_related('manufacturer_part').select_related('manufacturer_part__manufacturer').select_related('seller')
        primary_optimal_seller = self.primary_manufacturer_part.optimal_seller() \
            if exclude_primary and self.primary_manufacturer_part is not None else None
        if primary_optimal_seller:
            return q.exclude(id=primary_optimal_seller.id)
        return q

    def manufacturer_parts(self, exclude_primary=False):
        q = ManufacturerPart.objects.filter(part=self).select_related('manufacturer')
        if exclude_primary and self.primary_manufacturer_part is not None and self.primary_manufacturer_part.id is not None:
            return q.exclude(id=self.primary_manufacturer_part.id)
        return q

    def where_used(self):
        revisions = PartRevision.objects.filter(part=self)
        used_in_subparts = Subpart.objects.filter(part_revision__in=revisions)
        used_in_assembly_ids = AssemblySubparts.objects.filter(subpart__in=used_in_subparts).values_list('assembly', flat=True)
        used_in_prs = PartRevision.objects.filter(assembly__in=used_in_assembly_ids)
        return used_in_prs

    def where_used_recursive(self):
        wu = WhereUsed(part=self)
        revisions = self.revisions().all()
        for rev in revisions:
            rev_wu = rev.where_used_recursive()
            wu.items.update(rev_wu.items)
        return wu

    def indented(self, part_revision=None):
        if part_revision is None:
            return self.latest().indented() if self.latest() is not None else None
        else:
            return part_revision.indented()

    def optimal_seller(self, quantity=None):
        if not quantity:
            qty_cache_key = str(self.id) + '_qty'
            quantity = int(cache.get(qty_cache_key, 100))

        manufacturer_parts = ManufacturerPart.objects.filter(part=self)
        sellerparts = SellerPart.objects.filter(manufacturer_part__in=manufacturer_parts)\
            .select_related('seller', 'manufacturer_part__manufacturer', 'manufacturer_part__part__organization')
        # sellerparts = SellerPart.objects.filter(manufacturer_part__part=self)
        return SellerPart.optimal(sellerparts, int(quantity))

    def assign_part_number(self):
        if self.number_item is None or self.number_item == '':
            last_number_item = Part.objects.filter(
                number_class=self.number_class,
                organization=self.organization
            ).order_by('number_item').last()
            if not last_number_item:
                self.number_item = str(1).zfill(self.organization.number_item_len)
            else:
                next_num = int(last_number_item.number_item) + 1
                self.number_item = str(next_num).zfill(self.organization.number_item_len)
        if (self.number_variation is None or self.number_variation == '') and self.organization.number_variation_len > 0:
            last_number_variation = Part.objects.filter(
                number_class=self.number_class,
                number_item=self.number_item
            ).order_by('number_variation').last()

            if not last_number_variation:
                self.number_variation = '0'.zfill(self.organization.number_variation_len)
            else:
                try:
                    next_var = int(last_number_variation.number_variation) + 1
                    self.number_variation = str(next_var).zfill(self.organization.number_variation_len)
                except ValueError:
                    self.number_variation = f"{increment_str(last_number_variation.number_variation)}"

    def save(self, *args, **kwargs):
        if self.organization.number_scheme == NUMBER_SCHEME_SEMI_INTELLIGENT:
            self.assign_part_number()
        super(Part, self).save()

    def __str__(self):
        return u'%s' % (self.full_part_number())


class QuantityOfMeasure(OrganizationOptionalModel):
    """
    Defines the physical dimension (e.g., Length, Voltage, Mass).
    Acts as the 'bucket' for compatible units.
    """
    name = models.CharField(max_length=64, help_text="e.g. Voltage")

    def get_base_unit(self):
        return self.units.filter(base_multiplier=1.0).first()

    class Meta:
        unique_together = (('organization', 'name',),)

    def __str__(self):
        return self.name


class UnitDefinition(OrganizationOptionalModel):
    """
    Defines valid units.
    """
    name = models.CharField(max_length=64)  # e.g. Millivolt
    symbol = models.CharField(max_length=16)  # e.g. mV
    quantity_of_measure = models.ForeignKey(QuantityOfMeasure, on_delete=models.CASCADE, related_name='units')
    base_multiplier = models.DecimalField(default=Decimal('1.0'), max_digits=40, decimal_places=20)

    class Meta:
        unique_together = (('organization', 'quantity_of_measure', 'symbol'),)
        ordering = ['base_multiplier']

    def __str__(self):
        return f"{self.symbol}"


class PartRevisionPropertyDefinition(OrganizationOptionalModel):
    code = models.CharField(max_length=64, blank=True)  # The internal slug (e.g., max_operating_temp).
    name = models.CharField(max_length=64)  # The user-friendly text displayed in the UI
    type = models.CharField(max_length=1, choices=PART_REVISION_PROPERTY_TYPES)
    required = models.BooleanField(default=False)
    quantity_of_measure = models.ForeignKey(QuantityOfMeasure, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        unique_together = ('organization', 'code',)

    @property
    def form_field_name(self):
        return f'property_{self.code}'

    @property
    def form_unit_field_name(self):
        return f'{self.form_field_name}_unit'

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.code:
            self.code = slugify(self.name)

        super(PartRevisionPropertyDefinition, self).save(*args, **kwargs)


class PartRevision(models.Model):
    part = models.ForeignKey(Part, on_delete=models.CASCADE, db_index=True)
    timestamp = models.DateTimeField(default=timezone.now)
    configuration = models.CharField(max_length=1, choices=CONFIGURATION_TYPES, default='D')
    revision = models.CharField(max_length=4, db_index=True, default='1')
    assembly = models.ForeignKey('Assembly', default=None, null=True, on_delete=models.CASCADE, db_index=True)
    displayable_synopsis = models.CharField(editable=False, default="", null=True, blank=True, max_length=255, db_index=True)
    searchable_synopsis = models.CharField(editable=False, default="", null=True, blank=True, max_length=255, db_index=True)
    description = models.CharField(max_length=255, default="", null=True, blank=True)

    IMMUTABLE_STATES = [
        CONFIGURATION_TYPE_IN_REVIEW,
        CONFIGURATION_TYPE_RELEASED,
        CONFIGURATION_TYPE_OBSOLETE
    ]

    VALID_STATE_TRANSITIONS = {
        CONFIGURATION_TYPE_DRAFT: [CONFIGURATION_TYPE_IN_REVIEW, CONFIGURATION_TYPE_RELEASED,
                                   CONFIGURATION_TYPE_OBSOLETE],
        CONFIGURATION_TYPE_IN_REVIEW: [CONFIGURATION_TYPE_DRAFT, CONFIGURATION_TYPE_RELEASED,
                                       CONFIGURATION_TYPE_OBSOLETE],
        CONFIGURATION_TYPE_RELEASED: [CONFIGURATION_TYPE_OBSOLETE],
        CONFIGURATION_TYPE_OBSOLETE: [],
    }

    class Meta:
        unique_together = (('part', 'revision'),)
        ordering = ['part']

    def generate_synopsis(self, make_searchable=False):
        def verbosify(val, units=None, numeric=False, pre=None, pre_whitespace=True, post=None, post_whitespace=True):
            elaborated = ""
            if val is not None and val != '':
                try:
                    elaborated = strip_trailing_zeros(str(val)) if numeric else str(val)
                    if units is not None and units != '': elaborated += units
                    if pre is not None and pre != '':
                        elaborated = pre + (' ' if pre_whitespace else '') + elaborated
                    if post is not None and post != '': elaborated += (' ' if post_whitespace else '') + post
                    elaborated = elaborated + ' '
                except ValueError:
                    pass
            return elaborated

        s = ""
        s += verbosify(self.description)

        # TODO: We no longer order these, in the future we will add a template / inheritance type pattern like
        #   Capacitor: {Capacitance} {Units}, {Voltage}, {Package}
        if self.id:
            for prop in self.properties.all().select_related('property_definition', 'unit_definition'):
                val = prop.value_raw
                units = prop.unit_definition.symbol if prop.unit_definition else None
                numeric = prop.property_definition.type == PART_REVISION_PROPERTY_TYPE_DECIMAL
                s += verbosify(val, units=units, numeric=numeric)

        return s[:255]

    def synopsis(self, return_displayable=True):
        return self.displayable_synopsis if return_displayable else self.searchable_synopsis

    def update_synopsis(self):
        self.searchable_synopsis = self.generate_synopsis(True)
        self.displayable_synopsis = self.generate_synopsis(False)
        # Use update() to avoid triggering save() again and potentially recursion
        PartRevision.objects.filter(id=self.id).update(
            searchable_synopsis=self.searchable_synopsis,
            displayable_synopsis=self.displayable_synopsis
        )

    def is_immutable(self):
        return self.configuration in PartRevision.IMMUTABLE_STATES

    def is_obsolete(self):
        return self.configuration == CONFIGURATION_TYPE_OBSOLETE

    def get_allowed_transitions(self):
        return self.VALID_STATE_TRANSITIONS.get(self.configuration, [])

    def save(self, *args, **kwargs):
        user = kwargs.pop('user', None)

        if self.pk:  # Only check immutability for existing instances (updates)
            try:
                old_instance = PartRevision.objects.get(pk=self.pk)
                fields_to_check = ['revision', 'description', 'assembly_id']
                data_changed = any(getattr(old_instance, field) != getattr(self, field) for field in fields_to_check)

                if old_instance.is_immutable() and data_changed:
                    raise ValidationError(
                        f"Cannot modify {old_instance.get_configuration_display()} PartRevision {old_instance}. "
                        f"Create a new revision, or revert to Draft to make changes."
                    )

                # Check if configuration transition is valid
                if old_instance.configuration != self.configuration:
                    allowed = self.VALID_STATE_TRANSITIONS.get(old_instance.configuration, [])
                    if self.configuration not in allowed:
                        is_admin = False
                        if user:
                            profile = user.bom_profile(self.part.organization)
                            if profile and profile.role == 'A':
                                is_admin = True
                        if not is_admin:
                            raise ValidationError(
                                f"Cannot change configuration from {old_instance.get_configuration_display()} "
                                f"to {self.get_configuration_display()}. Only Admins can override this"
                            )
            except PartRevision.DoesNotExist:
                pass  # New instance, allow save

        if self.assembly is None:
            self.assembly = Assembly.objects.create()

        self.searchable_synopsis = self.generate_synopsis(True)
        self.displayable_synopsis = self.generate_synopsis(False)

        super(PartRevision, self).save(*args, **kwargs)

    def get_field_value(self, field_name):
        if hasattr(self, field_name):
            return getattr(self, field_name)

        is_unit = field_name.endswith('_unit')
        prop_name = field_name[:-5] if is_unit else field_name

        for prop in self.properties.all():
            if prop.property_definition.form_field_name == prop_name:
                if is_unit:
                    return prop.unit_definition.symbol if prop.unit_definition else ''
                else:
                    return prop.value_raw
        return None

    def bom_tree(self, max_level=None):
        """Loads this revision's BOM a level at a time: the subparts under each assembly id, and the seller parts of
        each part, so building a BOM costs a few queries per level instead of several per line."""
        subparts_by_assembly_id = {}
        assembly_ids = {self.assembly_id} - {None}
        level = 0
        while assembly_ids and (max_level is None or level < max_level):
            subparts_by_assembly_id.update({assembly_id: [] for assembly_id in assembly_ids})
            assembly_subparts = AssemblySubparts.objects.filter(assembly_id__in=assembly_ids).select_related(
                'subpart__part_revision__part__organization',
                'subpart__part_revision__part__number_class',
                'subpart__part_revision__part__primary_manufacturer_part__manufacturer',
            ).order_by('subpart_id')
            next_assembly_ids = set()
            for assembly_subpart in assembly_subparts:
                subpart = assembly_subpart.subpart
                subparts_by_assembly_id[assembly_subpart.assembly_id].append(subpart)
                if subpart.part_revision is not None:
                    next_assembly_ids.add(subpart.part_revision.assembly_id)
            # Already-loaded assemblies are skipped so a circular BOM still ends here and fails later with RecursionError.
            assembly_ids = next_assembly_ids - subparts_by_assembly_id.keys() - {None}
            level += 1

        parts = [self.part] + [subpart.part_revision.part for subparts in subparts_by_assembly_id.values()
                               for subpart in subparts if subpart.part_revision is not None]
        prefetch_related_objects(parts, Prefetch(
            'manufacturerpart_set', queryset=ManufacturerPart.objects.select_related('manufacturer')))
        seller_parts_by_part_id = {part.id: [] for part in parts}
        for seller_part in SellerPart.objects.filter(manufacturer_part__part__in=seller_parts_by_part_id.keys())\
                .select_related('seller', 'manufacturer_part__manufacturer', 'manufacturer_part__part__organization'):
            seller_parts_by_part_id[seller_part.manufacturer_part.part_id].append(seller_part)
        return subparts_by_assembly_id, seller_parts_by_part_id

    def indented(self, top_level_quantity=100, max_level=None):
        subparts_by_assembly_id, seller_parts_by_part_id = self.bom_tree(max_level=max_level)

        def indented_given_bom(bom, part_revision, parent_id=None, parent=None, qty=1, parent_qty=1, indent_level=0, subpart=None, reference='', do_not_load=False):
            bom_item_id = (parent_id or '') + (str(part_revision.id) + '-dnl' if do_not_load else str(part_revision.id))
            extended_quantity = parent_qty * qty
            total_extended_quantity = top_level_quantity * extended_quantity

            seller_part = SellerPart.preferred(seller_parts_by_part_id[part_revision.part_id],
                                               part_revision.part.primary_manufacturer_part_id, int(total_extended_quantity))

            bom.append_item_and_update(PartIndentedBomItem(
                bom_id=bom_item_id,
                part=part_revision.part,
                part_revision=part_revision,
                do_not_load=do_not_load,
                references=reference,
                quantity=qty,
                extended_quantity=extended_quantity,
                parent_quantity=parent_qty,  # Do we need this?
                indent_level=indent_level,
                parent_id=parent_id,
                subpart=subpart,
                seller_part=seller_part,
            ))

            indent_level = indent_level + 1
            if max_level is not None and indent_level > max_level:
                return
            parent_qty *= qty
            for sp in subparts_by_assembly_id.get(part_revision.assembly_id, []):
                qty = sp.count
                reference = sp.reference
                indented_given_bom(bom, sp.part_revision, parent_id=bom_item_id, parent=part_revision, qty=qty, parent_qty=parent_qty,
                                   indent_level=indent_level, subpart=sp, reference=reference, do_not_load=sp.do_not_load)

        bom = PartBom(part_revision=self, quantity=top_level_quantity)
        indented_given_bom(bom, self)

        return bom

    def flat(self, top_level_quantity=100, sort=False):
        subparts_by_assembly_id, seller_parts_by_part_id = self.bom_tree()

        def flat_given_bom(bom, part_revision, parent=None, qty=1, parent_qty=1, subpart=None, reference=''):
            extended_quantity = parent_qty * qty
            total_extended_quantity = top_level_quantity * extended_quantity

            seller_part = SellerPart.preferred(seller_parts_by_part_id[part_revision.part_id],
                                               part_revision.part.primary_manufacturer_part_id, int(total_extended_quantity))

            try:
                do_not_load = subpart.do_not_load
            except AttributeError:
                do_not_load = False

            bom_item_id = str(part_revision.id) + '-dnl' if do_not_load else str(part_revision.id)
            bom.append_item_and_update(PartBomItem(
                bom_id=bom_item_id,
                part=part_revision.part,
                part_revision=part_revision,
                do_not_load=do_not_load,
                references=reference,
                quantity=qty,
                extended_quantity=extended_quantity,
                seller_part=seller_part,
            ))

            parent_qty *= qty
            for sp in subparts_by_assembly_id.get(part_revision.assembly_id, []):
                qty = sp.count
                reference = sp.reference
                flat_given_bom(bom, sp.part_revision, parent=part_revision, qty=qty, parent_qty=parent_qty, subpart=sp, reference=reference)

        flat_bom = PartBom(part_revision=self, quantity=top_level_quantity)
        flat_given_bom(flat_bom, self)

        # Sort by references, if no references then use part number.
        # Note that need to convert part number to a list so can be compared with the 
        # list-ified string returned by prep_for_sorting_nicely.
        def sort_by_references(p):
            return prep_for_sorting_nicely(p.references) if p.references else p.__str__().split()
        if sort:
            flat_bom.parts = sorted(flat_bom.parts.values(), key=sort_by_references)
        return flat_bom

    def where_used(self):
        # Where is a part_revision used???
        # it gets used by being a subpart to an assembly of a part_revision
        # so we can look up subparts, then their assemblys, then their partrevisions
        used_in_subparts = Subpart.objects.filter(part_revision=self)
        used_in_assembly_ids = AssemblySubparts.objects.filter(subpart__in=used_in_subparts).values_list('assembly', flat=True)
        used_in_pr = PartRevision.objects.filter(assembly__in=used_in_assembly_ids).order_by('-revision')
        return used_in_pr

    def where_used_full(self):
        def where_used_given_part(used_in_parts, part):
            where_used = part.where_used()
            used_in_parts.update(where_used)
            for p in where_used:
                where_used_given_part(used_in_parts, p)
            return used_in_parts

        used_in_parts = set()
        where_used_given_part(used_in_parts, self)
        return list(used_in_parts)

    def where_used_recursive(self):
        wu = WhereUsed(part_revision=self)

        def get_all_paths(rev, seen):
            if rev.id in seen:
                return []

            used_in_subparts = Subpart.objects.filter(part_revision=rev)
            parents = PartRevision.objects.filter(assembly__subparts__in=used_in_subparts).distinct()

            if not parents:
                return []

            paths = []
            for p in parents:
                sps = Subpart.objects.filter(part_revision=rev, assemblysubparts__assembly=p.assembly)
                for sp in sps:
                    sub_paths = get_all_paths(p, seen | {rev.id})
                    if not sub_paths:
                        paths.append([(p, None), (rev, sp)])
                    else:
                        for path in sub_paths:
                            paths.append(path + [(rev, sp)])
            return paths

        try:
            all_paths = get_all_paths(self, set())
        except (RuntimeError, RecursionError):
            return wu

        for path in all_paths:
            parent_id = None
            for i, (rev, sp) in enumerate(path):
                id_parts = []
                for j in range(i + 1):
                    r, s = path[j]
                    if s:
                        id_parts.append(str(s.id))
                    else:
                        id_parts.append(f"r{r.id}")
                node_id = "-".join(id_parts)

                if node_id not in wu.items:
                    wu.items[node_id] = WhereUsedItem(
                        bom_id=node_id,
                        part=rev.part,
                        part_revision=rev,
                        indent_level=i,
                        parent_id=parent_id,
                        quantity=sp.count if sp else 1,
                        references=sp.reference if sp else ''
                    )
                parent_id = node_id
        return wu

    def next_revision(self):
        try:
            return int(self.revision) + 1
        except ValueError:
            return increment_str(self.revision)

    def __str__(self):
        return u'{}, Rev {}'.format(self.part.full_part_number(), self.revision)


class PartRevisionProperty(models.Model):
    part_revision = models.ForeignKey(PartRevision, on_delete=models.CASCADE, related_name='properties')
    property_definition = models.ForeignKey(PartRevisionPropertyDefinition, on_delete=models.CASCADE)
    value_raw = models.CharField(max_length=255)  # Base unit value, e.g. 0.01 (to describe 10mV)
    unit_definition = models.ForeignKey(UnitDefinition, null=True, blank=True, on_delete=models.SET_NULL)
    value_normalized = models.DecimalField(null=True, blank=True, max_digits=40, decimal_places=20)

    def clean(self):
        super().clean()

        if self.unit_definition and self.property_definition.quantity_of_measure:
            if self.unit_definition.quantity_of_measure != self.property_definition.quantity_of_measure:
                raise ValidationError(
                    f"Unit '{self.unit_definition}' matches {self.unit_definition.quantity_of_measure}, but property requires {self.property_definition.quantity_of_measure}")

        # Validate property is allowed for this part class
        part = self.part_revision.part
        if part.number_class:
            allowed_definitions = part.number_class.property_definitions.all()
            if not allowed_definitions.filter(id=self.property_definition.id).exists():
                raise ValidationError(
                    f"The property '{self.property_definition.name}' is not valid for the Part Class '{part.number_class.name}'."
                )

    def save(self, *args, **kwargs):
        # Enforce immutability for properties of immutable PartRevisions
        if self.part_revision and self.part_revision.is_immutable():
            raise ValidationError(
                f"Cannot modify properties of {self.part_revision.get_configuration_display()} "
                f"PartRevision {self.part_revision}. Create a new revision, or revert to draft to make changes."
            )

        if self.unit_definition and self.value_raw:
            try:
                val = Decimal(str(self.value_raw))
                multiplier = Decimal(str(self.unit_definition.base_multiplier))
                self.value_normalized = val * multiplier
            except (ValueError, InvalidOperation):
                self.value_normalized = None
        else:
            self.value_normalized = None
        super(PartRevisionProperty, self).save(*args, **kwargs)

        if self.part_revision:
            self.part_revision.update_synopsis()

    def delete(self, *args, **kwargs):
        if self.part_revision and self.part_revision.is_immutable():
            raise ValidationError(
                f"Cannot delete properties from Released PartRevision {self.part_revision}. "
                f"Create a new revision to make changes."
            )
        super(PartRevisionProperty, self).delete(*args, **kwargs)

    def __str__(self):
        unit_sym = self.unit_definition.symbol if self.unit_definition else ""
        return f"{self.property_definition.name}: {self.value_raw} {unit_sym}"


class AssemblySubparts(models.Model):
    assembly = models.ForeignKey('Assembly', models.CASCADE)
    subpart = models.ForeignKey('Subpart', models.CASCADE)

    class Meta:
        db_table = 'bom_assembly_subparts'
        unique_together = (('assembly', 'subpart'),)


class Subpart(models.Model):
    part_revision = models.ForeignKey('PartRevision', related_name='assembly_subpart', null=True, on_delete=models.CASCADE)
    count = models.FloatField(default=1, validators=[MinValueValidator(0)])
    reference = models.TextField(default='', blank=True, null=True)
    do_not_load = models.BooleanField(default=False, verbose_name='Do Not Load')

    def get_parent_part_revisions(self):
        """Get all PartRevisions that contain this subpart in their assembly."""
        if not self.pk:
            return PartRevision.objects.none()

        return PartRevision.objects.filter(assembly__subparts=self).distinct()

    def save(self, *args, **kwargs):
        if self.part_revision and self.part_revision.is_obsolete():
            if not self.pk:
                raise ValidationError(
                    f"Cannot add Obsolete PartRevision {self.part_revision} to BOM. "
                    f"Obsolete parts cannot be added to new BOMs."
                )

        immutable_parent = self.get_parent_part_revisions().filter(
            configuration__in=PartRevision.IMMUTABLE_STATES).first()

        if immutable_parent:
            raise ValidationError(
                f"Cannot modify subparts of {immutable_parent.get_configuration_display()} "
                f"PartRevision {immutable_parent}. Create a new revision, or revert to draft to make changes."
            )

        # Make sure reference designators are formated as a string with comma-separated fields.
        try:
            reference = stringify_list(listify_string(self.reference))
            self.reference = reference
        except TypeError:
            pass
        super(Subpart, self).save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        immutable_parent = self.get_parent_part_revisions().filter(
            configuration__in=PartRevision.IMMUTABLE_STATES).first()

        if immutable_parent:
            raise ValidationError(
                f"Cannot delete subparts from {immutable_parent.get_configuration_display()} "
                f"PartRevision {immutable_parent}. Create a new revision to make changes."
            )
        super(Subpart, self).delete(*args, **kwargs)

    def __str__(self):
        return u'{} {}'.format(self.part_revision, self.count)


class Assembly(models.Model):
    subparts = models.ManyToManyField(Subpart, related_name='assemblies', through='AssemblySubparts')


class ManufacturerPart(models.Model, AsDictModel):
    part = models.ForeignKey(Part, on_delete=models.CASCADE, db_index=True)
    manufacturer_part_number = models.CharField(max_length=128, default='', blank=True)
    manufacturer = models.ForeignKey(Manufacturer, default=None, blank=True, null=True, on_delete=models.CASCADE)
    sourcing_disable = models.BooleanField(default=False)
    link = models.URLField(null=True, blank=True)
    datasheet_url = models.URLField(null=True, blank=True)  # fallback when live sourcing has none

    class Meta:
        unique_together = [
            'part',
            'manufacturer_part_number',
            'manufacturer']

    def seller_parts(self):
        return SellerPart.objects.filter(manufacturer_part=self).order_by('seller', 'minimum_order_quantity')

    def optimal_seller(self, quantity=None, seller_parts=None):
        if quantity is None:
            qty_cache_key = str(self.part_id) + '_qty'
            quantity = int(cache.get(qty_cache_key, 100))
        if seller_parts is None:
            seller_parts = SellerPart.objects.filter(manufacturer_part=self)\
                .select_related('seller', 'manufacturer_part__manufacturer', 'manufacturer_part__part__organization')
        return SellerPart.optimal(seller_parts, quantity)

    @staticmethod
    def prefetch_seller_parts(manufacturer_parts):
        """Loads the seller parts of every manufacturer part, ordered like seller_parts(), into sellerpart_set and
        sets optimal_seller_part at its part's cached quantity, with a fixed number of queries for the whole list."""
        manufacturer_parts = list(manufacturer_parts)
        prefetch_related_objects(manufacturer_parts, 'part__organization', Prefetch(
            'sellerpart_set',
            queryset=SellerPart.objects.select_related('seller').order_by('seller', 'minimum_order_quantity')))
        quantities = cache.get_many({f'{manufacturer_part.part_id}_qty' for manufacturer_part in manufacturer_parts})
        for manufacturer_part in manufacturer_parts:
            # Sorted by id to break cost ties the way the unordered single-part query does.
            seller_parts = sorted(manufacturer_part.sellerpart_set.all(), key=lambda seller_part: seller_part.id)
            manufacturer_part.optimal_seller_part = manufacturer_part.optimal_seller(
                int(quantities.get(f'{manufacturer_part.part_id}_qty', 100)), seller_parts=seller_parts)
        return manufacturer_parts

    def as_dict_for_export(self):
        return {
            'manufacturer_name': self.manufacturer.name if self.manufacturer is not None else '',
            'manufacturer_part_number': self.manufacturer_part_number,
            'manufacturer_approval_status': self.manufacturer.approval_status if self.manufacturer is not None else '',
        }

    def clean(self):
        super().clean()

        try:
            if self.part.manufacturer_parts_locked():
                raise ValidationError(MANUFACTURER_PARTS_LOCKED_MESSAGE)
        except ObjectDoesNotExist:
            pass

        if self.manufacturer and self.manufacturer.approval_status == APPROVAL_STATUS_RESTRICTED:
            raise ValidationError(
                f"Manufacturer '{self.manufacturer.name}' is Restricted. You cannot create new parts for them.")

    def __str__(self):
        return u'%s' % self.manufacturer_part_number


class Seller(OrganizationScopedModel, AsDictModel):
    name = models.CharField(max_length=128, default=None)
    approval_status = models.CharField(
        max_length=1,
        choices=APPROVAL_STATUS_TYPES,
        default=APPROVAL_STATUS_PROBATION
    )
    last_audit_date = models.DateField(null=True, blank=True)

    def __str__(self):
        return u'%s' % self.name


class SellerPart(models.Model, AsDictModel):
    seller = models.ForeignKey(Seller, on_delete=models.CASCADE)
    seller_part_number = models.CharField(max_length=64, default='', blank=True, null=True)
    manufacturer_part = models.ForeignKey(ManufacturerPart, on_delete=models.CASCADE)
    minimum_order_quantity = models.PositiveIntegerField(default=1)
    minimum_pack_quantity = models.PositiveIntegerField(default=1)
    data_source = models.CharField(max_length=32, default=None, null=True, blank=True)
    # "To comply with certain strict accounting or financial regulations, you may consider using max_digits=19 and decimal_places=4"
    unit_cost = MoneyField(max_digits=19, decimal_places=4, default_currency='USD')
    lead_time_days = models.PositiveIntegerField(null=True, blank=True)
    nre_cost = MoneyField(max_digits=19, decimal_places=4, default_currency='USD')
    link = models.URLField(null=True, blank=True)
    ncnr = models.BooleanField(default=False)

    def as_dict(self):
        d = super().as_dict()
        d['unit_cost'] = self.unit_cost.amount
        d['nre_cost'] = self.nre_cost.amount
        return d

    def as_dict_for_export(self):
        return {
            'manufacturer_name': self.manufacturer_part.manufacturer.name if self.manufacturer_part.manufacturer is not None else '',
            'manufacturer_part_number': self.manufacturer_part.manufacturer_part_number,
            'manufacturer_approval_status': self.manufacturer_part.manufacturer.approval_status if self.manufacturer_part.manufacturer is not None else '',
            'seller': self.seller.name,
            'seller_part_number': self.seller_part_number,
            'unit_cost': self.unit_cost.amount,
            'minimum_order_quantity': self.minimum_order_quantity,
            'nre_cost': self.nre_cost.amount
        }

    @staticmethod
    def optimal(sellerparts, quantity):
        seller = None
        for sellerpart in sellerparts:
            if seller is None:
                seller = sellerpart
            else:
                new_quantity = quantity if sellerpart.minimum_order_quantity < quantity else sellerpart.minimum_order_quantity
                new_total_cost = new_quantity * sellerpart.unit_cost
                old_quantity = quantity if seller.minimum_order_quantity < quantity else seller.minimum_order_quantity
                old_total_cost = old_quantity * seller.unit_cost

                # Fetch target currency from the related Organization
                target_currency = sellerpart.manufacturer_part.part.organization.currency

                try:
                    # Convert costs to the Organization's base currency for a true apples-to-apples comparison
                    new_cost_converted = convert_money(new_total_cost, target_currency)
                    old_cost_converted = convert_money(old_total_cost, target_currency)

                    if new_cost_converted < old_cost_converted:
                        seller = sellerpart
                except MissingRate as e:
                    logger.error(f"[models.py] Missing exchange rate in SellerPart.optimal: {e}")
                    pass

        return seller

    @staticmethod
    def preferred(seller_parts, primary_manufacturer_part_id, quantity):
        """The seller part a BOM line buys: the optimal offer on the part's primary manufacturer part, else on any of
        its manufacturer parts, so a line's manufacturer and seller always describe the same part."""
        primary_seller_parts = [seller_part for seller_part in seller_parts
                                if seller_part.manufacturer_part_id == primary_manufacturer_part_id]
        return SellerPart.optimal(primary_seller_parts or seller_parts, quantity)

    def order_quantity(self, extended_quantity):
        order_qty = extended_quantity
        if self.minimum_order_quantity and extended_quantity > self.minimum_order_quantity:
            order_qty = ceil(extended_quantity / float(self.minimum_order_quantity)) * self.minimum_order_quantity
        return order_qty

    @property
    def unit_cost_normalized(self):
        target_currency = self.manufacturer_part.part.organization.currency
        if str(self.unit_cost.currency) == str(target_currency):
            return None  # No need to display a conversion if they match

        try:
            return convert_money(self.unit_cost, target_currency)
        except MissingRate:
            return None

    @property
    def nre_cost_normalized(self):
        target_currency = self.manufacturer_part.part.organization.currency
        if str(self.nre_cost.currency) == str(target_currency):
            return None

        try:
            return convert_money(self.nre_cost, target_currency)
        except MissingRate:
            return None

    def clean(self):
        super().clean()

        try:
            if self.seller and self.seller.approval_status == APPROVAL_STATUS_RESTRICTED:
                raise ValidationError(f"Vendor '{self.seller.name}' is Restricted. You cannot add sourcing from them.")
        except ObjectDoesNotExist:
            pass

    def __str__(self):
        return u'%s' % (self.manufacturer_part.part.full_part_number() + ' ' + self.seller.name)


User.add_to_class('bom_profile', _user_meta)


class APIToken(models.Model):
    """A bearer token that lets an API or MCP client act as a user within one organization.

    The plaintext is shown once at creation and only its SHA-256 hash is stored. ``scopes`` narrows
    what the token may do on top of the user's role; it never widens it.
    """
    SCOPE_READ = 'read'
    SCOPE_WRITE = 'write'
    SCOPE_RELEASE = 'release'
    SCOPES = ((SCOPE_READ, 'Read'), (SCOPE_WRITE, 'Write'), (SCOPE_RELEASE, 'Release'))
    LEVELS = (
        ('read', 'Read', (SCOPE_READ,)),
        ('edit', 'Edit', (SCOPE_READ, SCOPE_WRITE)),
        ('release', 'Edit and release', (SCOPE_READ, SCOPE_WRITE, SCOPE_RELEASE)),
    )
    PLAINTEXT_PREFIX = 'ibom_'
    PREFIX_LEN = 8

    organization = models.ForeignKey(settings.BOM_ORGANIZATION_MODEL, on_delete=models.CASCADE, related_name='api_tokens')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='bom_api_tokens')
    name = models.CharField(max_length=128)
    prefix = models.CharField(max_length=PREFIX_LEN, db_index=True)
    hashed_key = models.CharField(max_length=64, unique=True)
    scopes = models.CharField(max_length=64, default=SCOPE_READ)  # comma-separated
    oauth_client_id = models.CharField(max_length=128, blank=True, db_index=True)
    level_set_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    @staticmethod
    def hash_plaintext(plaintext):
        return hashlib.sha256(plaintext.encode()).hexdigest()

    @classmethod
    def issue(cls, user, organization, name, scopes=(SCOPE_READ,), expires_at=None):
        """Create a token and return ``(token, plaintext)``; the plaintext is not recoverable afterwards."""
        plaintext = cls.PLAINTEXT_PREFIX + secrets.token_urlsafe(32)
        token = cls.objects.create(
            user=user, organization=organization, name=name,
            prefix=plaintext[len(cls.PLAINTEXT_PREFIX):len(cls.PLAINTEXT_PREFIX) + cls.PREFIX_LEN],
            hashed_key=cls.hash_plaintext(plaintext),
            scopes=','.join(scopes), expires_at=expires_at,
        )
        return token, plaintext

    @classmethod
    def connect(cls, user, organization, oauth_client_id, name, scopes, granted_at, consented=True):
        """The active connection record for an OAuth client, created on first use.

        The stored level is authoritative. ``scopes`` set it when the connection is created, and again only when
        they come from a consent (``consented``, not a refreshed token) granted after the level was last set, so a
        reconnect applies while a token issued before a change in Settings does not undo it.

        Returns ``None`` when the client's latest connection was revoked after ``granted_at``. Its hashed key is
        random and never revealed, so a connection cannot be used as a pasted token.
        """
        connections = cls.objects.filter(user=user, organization=organization, oauth_client_id=oauth_client_id)
        connection = connections.select_related('user', 'organization').order_by('-created_at', '-id').first()
        if connection is not None and connection.revoked_at is not None and connection.revoked_at >= granted_at:
            return None
        if connection is None or connection.revoked_at is not None:
            connection = cls.objects.create(
                user=user, organization=organization, oauth_client_id=oauth_client_id, name=name[:128],
                prefix='', hashed_key=cls.hash_plaintext(secrets.token_urlsafe(32)), scopes=','.join(scopes),
                level_set_at=granted_at)
        elif consented and (connection.level_set_at is None or granted_at > connection.level_set_at):
            connection.scopes = ','.join(scopes)
            connection.level_set_at = granted_at
            connection.save(update_fields=['scopes', 'level_set_at'])
        return connection

    @classmethod
    def authenticate(cls, plaintext):
        """The active token matching ``plaintext``, or ``None``. Records the use."""
        if not plaintext or not plaintext.startswith(cls.PLAINTEXT_PREFIX):
            return None
        try:
            token = cls.objects.select_related('user', 'organization').get(hashed_key=cls.hash_plaintext(plaintext))
        except cls.DoesNotExist:
            return None
        if not token.is_active():
            return None
        cls.objects.filter(pk=token.pk).update(last_used_at=timezone.now())
        return token

    def is_active(self):
        if self.revoked_at is not None:
            return False
        return self.expires_at is None or self.expires_at > timezone.now()

    def scope_list(self):
        return [scope for scope in self.scopes.split(',') if scope]

    def has_scope(self, scope):
        return scope in self.scope_list()

    def level(self):
        """The broadest of ``LEVELS`` the scopes cover, as its key: release needs write, and both need read."""
        granted = set(self.scope_list())
        return next((key for key, _label, scopes in reversed(self.LEVELS) if set(scopes) <= granted), 'read')

    def level_display(self):
        return next(label for key, label, _scopes in self.LEVELS if key == self.level())

    def set_level(self, level):
        self.scopes = ','.join(next(scopes for key, _label, scopes in self.LEVELS if key == level))
        self.level_set_at = timezone.now()
        self.save(update_fields=['scopes', 'level_set_at'])

    def is_connection(self):
        return bool(self.oauth_client_id)

    def revoke(self):
        self.revoked_at = timezone.now()
        self.save(update_fields=['revoked_at'])
        if self.is_connection():
            self._delete_oauth_grants()

    def _delete_oauth_grants(self):
        """Remove the client's access and refresh tokens for this user, when django-oauth-toolkit is installed."""
        if 'oauth2_provider' not in settings.INSTALLED_APPS:
            return
        from oauth2_provider.models import get_access_token_model, get_application_model, get_refresh_token_model

        applications = get_application_model().objects.filter(client_id=self.oauth_client_id)
        get_refresh_token_model().objects.filter(user=self.user, application__in=applications).delete()
        get_access_token_model().objects.filter(user=self.user, application__in=applications).delete()

    def __str__(self):
        return f"{self.name} ({self.PLAINTEXT_PREFIX}{self.prefix}…)"


class Change(OrganizationScopedModel):
    """A change order (numbered, holding the revisions it releases) or the History record of one saved edit."""
    STATUS_DRAFT = 'draft'
    STATUS_OPEN = 'open'
    STATUS_APPLIED = 'applied'
    STATUS_REJECTED = 'rejected'
    STATUS_WITHDRAWN = 'withdrawn'
    STATUSES = (
        (STATUS_DRAFT, 'Draft'), (STATUS_OPEN, 'Open'), (STATUS_APPLIED, 'Applied'),
        (STATUS_REJECTED, 'Rejected'), (STATUS_WITHDRAWN, 'Withdrawn'),
    )
    PENDING_STATUSES = (STATUS_DRAFT, STATUS_OPEN)
    # A change order that was sent back keeps its revisions and can be edited and submitted again.
    EDITABLE_STATUSES = (STATUS_DRAFT, STATUS_REJECTED)
    ACTIVE_STATUSES = (STATUS_DRAFT, STATUS_OPEN, STATUS_REJECTED)

    number = models.PositiveIntegerField(null=True, blank=True)
    title = models.CharField(max_length=255)
    rationale = models.TextField(blank=True)
    status = models.CharField(max_length=16, choices=STATUSES, default=STATUS_DRAFT, db_index=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='bom_changes')
    api_token = models.ForeignKey('APIToken', null=True, blank=True, on_delete=models.SET_NULL, related_name='changes')
    agent_client = models.CharField(max_length=64, blank=True)
    agent_model = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='+')
    protection_overridden_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                                 on_delete=models.SET_NULL, related_name='+')
    resolved_api_token = models.ForeignKey('APIToken', null=True, blank=True, on_delete=models.SET_NULL,
                                           related_name='+')
    rejection_reason = models.TextField(blank=True)
    cascade = models.JSONField(null=True, blank=True)
    is_direct_edit = models.BooleanField(default=False)
    base_part_revision = models.ForeignKey('PartRevision', null=True, blank=True, on_delete=models.SET_NULL,
                                           related_name='+')

    class Meta:
        unique_together = ('organization', 'number')
        ordering = ['-number']

    def __str__(self):
        return f"Change #{self.number}: {self.title}" if self.number else self.title


class ChangeRevision(models.Model):
    """A working revision a change order will release, and the revision it is compared with."""
    change = models.ForeignKey(Change, on_delete=models.CASCADE, related_name='revisions')
    part_revision = models.ForeignKey('PartRevision', on_delete=models.CASCADE, related_name='change_revisions')
    base_revision = models.ForeignKey('PartRevision', null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name='+')

    class Meta:
        unique_together = ('change', 'part_revision')
        ordering = ['id']

    def __str__(self):
        return f"{self.part_revision} in {self.change}"


class ChangeItem(models.Model):
    KIND_CREATE_PART = 'create_part'
    KIND_UPDATE_PART_REVISION = 'update_part_revision'
    KIND_ADD_SUBPART = 'add_subpart'
    KIND_UPDATE_SUBPART = 'update_subpart'
    KIND_REMOVE_SUBPART = 'remove_subpart'
    KIND_ADD_MANUFACTURER_PART = 'add_manufacturer_part'
    KIND_ADD_SELLER_PART = 'add_seller_part'
    KIND_CSV_IMPORT = 'csv_import'
    KIND_CREATE_PART_REVISION = 'create_part_revision'
    KIND_UPDATE_PART = 'update_part'
    KIND_UPDATE_MANUFACTURER_PART = 'update_manufacturer_part'
    KIND_DELETE_MANUFACTURER_PART = 'delete_manufacturer_part'
    KIND_UPDATE_SELLER_PART = 'update_seller_part'
    KIND_DELETE_SELLER_PART = 'delete_seller_part'
    KIND_RELEASE_REVISION = 'release_revision'
    KINDS = (
        (KIND_CREATE_PART, 'Create part'),
        (KIND_UPDATE_PART_REVISION, 'Update part revision'),
        (KIND_ADD_SUBPART, 'Add subpart'),
        (KIND_UPDATE_SUBPART, 'Update subpart'),
        (KIND_REMOVE_SUBPART, 'Remove subpart'),
        (KIND_ADD_MANUFACTURER_PART, 'Add manufacturer part'),
        (KIND_ADD_SELLER_PART, 'Add seller part'),
        (KIND_CSV_IMPORT, 'CSV import'),
        (KIND_CREATE_PART_REVISION, 'Create part revision'),
        (KIND_UPDATE_PART, 'Update part'),
        (KIND_UPDATE_MANUFACTURER_PART, 'Update manufacturer part'),
        (KIND_DELETE_MANUFACTURER_PART, 'Delete manufacturer part'),
        (KIND_UPDATE_SELLER_PART, 'Update seller part'),
        (KIND_DELETE_SELLER_PART, 'Delete seller part'),
        (KIND_RELEASE_REVISION, 'Release revision'),
    )
    change = models.ForeignKey(Change, on_delete=models.CASCADE, related_name='items')
    position = models.PositiveIntegerField()
    kind = models.CharField(max_length=32, choices=KINDS)
    payload = models.JSONField(default=dict)
    part = models.ForeignKey(Part, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    part_revision = models.ForeignKey(PartRevision, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    manufacturer_part = models.ForeignKey(ManufacturerPart, null=True, blank=True, on_delete=models.SET_NULL,
                                          related_name='+')
    summary = models.CharField(max_length=255)
    before = models.JSONField(null=True, blank=True)
    result = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ['position']
        unique_together = ('change', 'position')

    def __str__(self):
        return self.summary


class ChangeSettings(models.Model):
    organization = models.OneToOneField(settings.BOM_ORGANIZATION_MODEL, on_delete=models.CASCADE,
                                        related_name='change_settings')
    require_release_approval = models.BooleanField(default=False)

    class Meta:
        verbose_name_plural = 'change settings'

    def __str__(self):
        return f"Change settings for {self.organization}"
