import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.test import RequestFactory, TestCase
from django.urls import reverse

from . import constants
from .helpers import create_a_fake_organization, create_user_and_organization
from .services.email_confirmation import confirm_email, send_email_confirmation
from .services.email_limits import EMAILS_PER_USER_PER_HOUR, EmailLimitReached, count_email_sent_by


class TestOrganizationInvites(TestCase):
    def setUp(self):
        self.admin, self.organization = create_user_and_organization()
        self.organization.subscription_quantity = 3
        self.organization.save()
        self.invitee = User.objects.create_user('bob', 'Bob@Example.com', 'pw')

    def send_invite(self, email='bob@example.com', role=constants.ROLE_TYPE_EDITOR, sender=None):
        self.client.force_login(sender or self.admin)
        return self.client.post(reverse('bom:settings'), {'submit-invite-member': '1', 'email': email, 'role': role},
                                follow=True)

    def invite_path(self):
        return re.search(r'https?://[^/]+(/\S+)', mail.outbox[-1].body).group(1)

    def test_accepting_invite_joins_with_invited_role(self):
        response = self.send_invite()
        self.assertContains(response, 'Invitation sent to bob@example.com')
        self.assertEqual(mail.outbox[-1].to, ['bob@example.com'])
        html, mimetype = mail.outbox[-1].alternatives[0]
        self.assertEqual(mimetype, 'text/html')
        self.assertIn(f'href="http://testserver{self.invite_path()}"', html)

        self.client.force_login(self.invitee)
        response = self.client.get(self.invite_path())
        self.assertContains(response, 'Join organization')
        self.assertIsNone(self.invitee.bom_profile().organization)

        self.client.post(self.invite_path())
        profile = self.invitee.bom_profile()
        self.assertEqual(profile.organization, self.organization)
        self.assertEqual(profile.role, constants.ROLE_TYPE_EDITOR)
        self.assertIsNotNone(profile.email_verified_at)

    def test_only_the_invited_email_can_accept(self):
        self.send_invite()
        other_user = User.objects.create_user('carol', 'carol@example.com', 'pw')
        self.client.force_login(other_user)
        response = self.client.post(self.invite_path())
        self.assertContains(response, 'This invitation was sent to bob@example.com')
        self.assertIsNone(other_user.bom_profile().organization)

    def test_member_of_another_organization_cannot_accept(self):
        self.send_invite()
        other_organization = create_a_fake_organization(User.objects.create_user('dan', 'dan@example.com', 'pw'))
        profile = self.invitee.bom_profile()
        profile.organization = other_organization
        profile.save()

        self.client.force_login(self.invitee)
        response = self.client.post(self.invite_path())
        self.assertContains(response, "already a member of")
        self.assertEqual(self.invitee.bom_profile().organization, other_organization)

    def test_expired_invite_is_rejected(self):
        self.send_invite()
        self.client.force_login(self.invitee)
        with patch('bom.services.membership.INVITE_MAX_AGE', timedelta(seconds=-1)):
            response = self.client.post(self.invite_path())
        self.assertContains(response, 'This invitation has expired')
        self.assertIsNone(self.invitee.bom_profile().organization)

    def test_tampered_invite_is_rejected(self):
        self.send_invite()
        self.client.force_login(self.invitee)
        response = self.client.post(self.invite_path().rstrip('/') + 'x/')
        self.assertContains(response, 'This invitation link is not valid')
        self.assertIsNone(self.invitee.bom_profile().organization)

    def test_seats_are_checked_again_on_accept(self):
        self.send_invite()
        self.organization.subscription_quantity = 1
        self.organization.save()
        self.client.force_login(self.invitee)
        response = self.client.post(self.invite_path())
        self.assertContains(response, 'member capacity')
        self.assertIsNone(self.invitee.bom_profile().organization)

    def test_anonymous_visitor_is_sent_to_login(self):
        self.send_invite()
        self.client.logout()
        response = self.client.get(self.invite_path())
        self.assertEqual(response.status_code, 302)
        self.assertIn('next=', response.url)

    def test_non_admin_cannot_invite(self):
        viewer = User.objects.create_user('erin', 'erin@example.com', 'pw')
        profile = viewer.bom_profile(organization=self.organization)
        profile.role = constants.ROLE_TYPE_VIEWER
        profile.save()
        response = self.send_invite(sender=viewer)
        self.assertContains(response, 'You are not allowed to manage users')
        self.assertEqual(len(mail.outbox), 0)

    def test_existing_member_is_not_invited(self):
        response = self.send_invite(email='KASPER@mcfadden.com')
        self.assertContains(response, 'already a member of')
        self.assertEqual(len(mail.outbox), 0)

    def test_editor_invite_needs_a_paid_seat(self):
        self.organization.subscription_quantity = 1
        self.organization.save()
        response = self.send_invite()
        self.assertContains(response, 'member capacity')
        self.assertEqual(len(mail.outbox), 0)

    def test_free_organization_cannot_invite(self):
        self.organization.subscription = constants.SUBSCRIPTION_TYPE_FREE
        self.organization.save()
        response = self.send_invite()
        self.assertContains(response, 'You need a Pro subscription')
        self.assertEqual(len(mail.outbox), 0)


class TestMemberManagementPermissions(TestCase):
    def setUp(self):
        self.admin, self.organization = create_user_and_organization()
        self.viewer = User.objects.create_user('erin', 'erin@example.com', 'pw')
        self.viewer_profile = self.viewer.bom_profile(organization=self.organization)
        self.viewer_profile.role = constants.ROLE_TYPE_VIEWER
        self.viewer_profile.save()

    def test_viewer_cannot_change_roles(self):
        self.client.force_login(self.viewer)
        self.client.post(reverse('bom:user-meta-edit', kwargs={'user_meta_id': self.viewer_profile.id}),
                         {'role': constants.ROLE_TYPE_ADMIN})
        self.viewer_profile.refresh_from_db()
        self.assertEqual(self.viewer_profile.role, constants.ROLE_TYPE_VIEWER)

    def test_admin_of_another_organization_cannot_change_roles(self):
        outsider = User.objects.create_user('frank', 'frank@example.com', 'pw')
        outsider_profile = outsider.bom_profile(organization=create_a_fake_organization(outsider))
        outsider_profile.role = constants.ROLE_TYPE_ADMIN
        outsider_profile.save()
        self.client.force_login(outsider)
        response = self.client.post(reverse('bom:user-meta-edit', kwargs={'user_meta_id': self.viewer_profile.id}),
                                    {'role': constants.ROLE_TYPE_ADMIN})
        self.assertEqual(response.status_code, 404)
        self.viewer_profile.refresh_from_db()
        self.assertEqual(self.viewer_profile.role, constants.ROLE_TYPE_VIEWER)

    def test_admin_can_change_roles(self):
        self.client.force_login(self.admin)
        self.client.post(reverse('bom:user-meta-edit', kwargs={'user_meta_id': self.viewer_profile.id}),
                         {'role': constants.ROLE_TYPE_EDITOR})
        self.viewer_profile.refresh_from_db()
        self.assertEqual(self.viewer_profile.role, constants.ROLE_TYPE_EDITOR)

    def test_viewer_cannot_remove_members(self):
        other_viewer = User.objects.create_user('gail', 'gail@example.com', 'pw')
        other_profile = other_viewer.bom_profile(organization=self.organization)
        self.client.force_login(self.viewer)
        self.client.post(reverse('bom:settings'),
                         {'submit-remove-user': '1', f'remove_user_meta_id_{other_profile.id}': 'on'})
        other_profile.refresh_from_db()
        self.assertEqual(other_profile.organization, self.organization)


class TestEmailChange(TestCase):
    def setUp(self):
        self.user, self.organization = create_user_and_organization()
        User.objects.create_user('bob', 'Bob@Example.com', 'pw')
        self.client.force_login(self.user)

    def change_email(self, email, first_name='Kasper'):
        response = self.client.post(reverse('bom:settings'), {'submit-edit-user': '1', 'first_name': first_name,
                                                              'last_name': 'McFadden', 'email': email}, follow=True)
        self.user.refresh_from_db()
        return response

    def confirm_path(self):
        return re.search(r'https?://[^/]+(/\S+)', mail.outbox[-1].body).group(1)

    def test_email_used_by_another_account_is_rejected(self):
        original_email = self.user.email
        self.change_email('bob@example.com')
        self.assertEqual(self.user.email, original_email)
        self.assertEqual(len(mail.outbox), 0)

    def test_own_email_in_another_case_is_kept(self):
        self.change_email('KASPER@mcfadden.com')
        self.assertEqual(self.user.email, 'KASPER@mcfadden.com')
        self.assertEqual(len(mail.outbox), 0)

    def test_accounts_already_sharing_an_email_can_still_save(self):
        User.objects.filter(pk=self.user.pk).update(email='bob@example.com')
        self.change_email('bob@example.com', first_name='Renamed')
        self.assertEqual(self.user.first_name, 'Renamed')

    def test_blank_email_is_rejected(self):
        original_email = self.user.email
        self.change_email('')
        self.assertEqual(self.user.email, original_email)

    def test_new_email_waits_for_confirmation(self):
        original_email = self.user.email
        response = self.change_email('kasper@example.com', first_name='Renamed')
        self.assertContains(response, 'We sent a confirmation link to kasper@example.com')
        self.assertEqual(self.user.email, original_email)
        self.assertEqual(self.user.first_name, 'Renamed')
        self.assertEqual(mail.outbox[-1].to, ['kasper@example.com'])

        response = self.client.get(self.confirm_path(), follow=True)
        self.assertContains(response, 'kasper@example.com is confirmed')
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'kasper@example.com')
        self.assertIsNotNone(self.user.bom_profile().email_verified_at)

    def test_link_works_without_signing_in(self):
        self.change_email('kasper@example.com')
        self.client.logout()
        self.client.get(self.confirm_path())
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'kasper@example.com')

    def test_link_is_stale_once_the_email_changes(self):
        self.change_email('first@example.com')
        first_path = self.confirm_path()
        self.change_email('second@example.com')
        self.client.get(self.confirm_path())

        response = self.client.get(first_path, follow=True)
        self.assertContains(response, 'This confirmation link is no longer valid')
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'second@example.com')

    def test_address_taken_before_confirming_is_rejected(self):
        original_email = self.user.email
        self.change_email('kasper@example.com')
        User.objects.create_user('carol', 'Kasper@Example.com', 'pw')
        response = self.client.get(self.confirm_path(), follow=True)
        self.assertContains(response, 'Another account already uses kasper@example.com')
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, original_email)

    def test_expired_link_is_rejected(self):
        original_email = self.user.email
        self.change_email('kasper@example.com')
        with patch('bom.services.email_confirmation.EMAIL_CONFIRMATION_MAX_AGE', timedelta(seconds=-1)):
            response = self.client.get(self.confirm_path(), follow=True)
        self.assertContains(response, 'This confirmation link has expired')
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, original_email)

    def test_tampered_link_is_rejected(self):
        self.change_email('kasper@example.com')
        response = self.client.get(self.confirm_path().replace(':', 'x:', 1), follow=True)
        self.assertContains(response, 'This confirmation link is not valid')


class TestEmailConfirmation(TestCase):
    def setUp(self):
        self.user, self.organization = create_user_and_organization()

    def test_confirming_the_current_email_marks_it_verified(self):
        request = RequestFactory().get('/')
        send_email_confirmation(request, self.user, self.user.email)
        self.assertEqual(mail.outbox[-1].subject, 'Confirm your email address')
        token = re.search(r'/email/confirm/([^/]+)/', mail.outbox[-1].body).group(1)
        html, mimetype = mail.outbox[-1].alternatives[0]
        self.assertEqual(mimetype, 'text/html')
        self.assertIn(f'/email/confirm/{token}/', html)

        self.assertEqual(confirm_email(token).email, self.user.email)
        self.assertIsNotNone(self.user.bom_profile().email_verified_at)


class TestEmailFirstDisplay(TestCase):
    def setUp(self):
        self.user, self.organization = create_user_and_organization()
        self.client.force_login(self.user)

    def test_settings_offers_to_resend_confirmation(self):
        response = self.client.get(reverse('bom:settings'))
        self.assertContains(response, "Your email isn't confirmed yet.")
        self.assertNotContains(response, 'Your username is')

        response = self.client.post(reverse('bom:settings'), {'submit-resend-confirmation': '1'}, follow=True)
        self.assertContains(response, f'We sent a confirmation link to {self.user.email}.')
        self.assertEqual(mail.outbox[-1].to, [self.user.email])

        token = re.search(r'/email/confirm/([^/]+)/', mail.outbox[-1].body).group(1)
        self.client.get(reverse('bom:confirm-email', kwargs={'token': token}))
        response = self.client.get(reverse('bom:settings'))
        self.assertContains(response, 'Your email is confirmed.')

    def test_members_are_shown_by_name_and_email_not_username(self):
        member = User.objects.create_user('zz_member_handle', 'erin@example.com', 'pw', first_name='Erin',
                                          last_name='Example')
        profile = member.bom_profile(organization=self.organization)
        profile.role = constants.ROLE_TYPE_VIEWER
        profile.save()
        response = self.client.get(reverse('bom:settings'))
        self.assertContains(response, 'Erin Example')
        self.assertNotContains(response, 'zz_member_handle')

    def test_display_name_falls_back_to_email_then_username(self):
        from .utils import user_display_name
        self.assertEqual(user_display_name(User(username='h', email='e@example.com', first_name='Ann')), 'Ann')
        self.assertEqual(user_display_name(User(username='h', email='e@example.com')), 'e@example.com')
        self.assertEqual(user_display_name(User(username='h')), 'h')


class TestEmailLimit(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user, self.organization = create_user_and_organization()
        self.organization.subscription_quantity = 3
        self.organization.save()
        self.client.force_login(self.user)

    def test_settings_stops_sending_after_the_hourly_limit(self):
        for _ in range(EMAILS_PER_USER_PER_HOUR):
            self.client.post(reverse('bom:settings'), {'submit-resend-confirmation': '1'})
        self.assertEqual(len(mail.outbox), EMAILS_PER_USER_PER_HOUR)

        response = self.client.post(reverse('bom:settings'), {'submit-resend-confirmation': '1'}, follow=True)
        self.assertContains(response, "You've sent too many emails in the last hour.")
        response = self.client.post(reverse('bom:settings'), {
            'submit-invite-member': '1', 'email': 'new@example.com', 'role': constants.ROLE_TYPE_EDITOR}, follow=True)
        self.assertContains(response, "You've sent too many emails in the last hour.")
        self.assertNotContains(response, 'Invitation sent')
        self.assertEqual(len(mail.outbox), EMAILS_PER_USER_PER_HOUR)

    def test_limit_is_per_account(self):
        other_user = User.objects.create_user('other', 'other@example.com', 'pw')
        for _ in range(EMAILS_PER_USER_PER_HOUR):
            count_email_sent_by(self.user)
        with self.assertRaises(EmailLimitReached):
            count_email_sent_by(self.user)
        count_email_sent_by(other_user)
