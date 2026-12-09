from datetime import timedelta

from django.core import signing
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.urls import reverse

from bom.models import User
from bom.services.email_limits import count_email_sent_by

EMAIL_CONFIRMATION_SALT = 'bom.email-confirmation'
EMAIL_CONFIRMATION_MAX_AGE = timedelta(days=7)


class InvalidEmailConfirmation(Exception):
    pass


def send_email_confirmation(request, user, email):
    """Email a link that marks `email` as verified for `user`. When `email` isn't the account's current address,
    opening the link also switches the account to it."""
    count_email_sent_by(user)
    token = signing.dumps({'user': user.id, 'from': user.email, 'to': email}, salt=EMAIL_CONFIRMATION_SALT)
    is_change = email.lower() != user.email.lower()
    subject = 'Confirm your new email address' if is_change else 'Confirm your email address'
    context = {
        'subject': subject,
        'user': user,
        'email': email,
        'is_change': is_change,
        'confirm_url': request.build_absolute_uri(reverse('bom:confirm-email', kwargs={'token': token})),
        'expires_in_days': EMAIL_CONFIRMATION_MAX_AGE.days,
    }
    send_mail(
        subject=subject,
        message=render_to_string('bom/emails/email-confirmation.txt', context, request=request),
        from_email=None,
        recipient_list=[email],
        html_message=render_to_string('bom/emails/email-confirmation.html', context, request=request),
    )


def confirm_email(token):
    """Apply a link from send_email_confirmation and return its user. The link only works while the account still has
    the address it was sent from, so it can't be replayed after a later change."""
    try:
        payload = signing.loads(token, salt=EMAIL_CONFIRMATION_SALT, max_age=EMAIL_CONFIRMATION_MAX_AGE)
    except signing.SignatureExpired:
        raise InvalidEmailConfirmation("This confirmation link has expired.")
    except signing.BadSignature:
        raise InvalidEmailConfirmation("This confirmation link is not valid.")
    user = User.objects.filter(pk=payload['user'], is_active=True).first()
    if user is None or user.email.lower() != payload['from'].lower():
        raise InvalidEmailConfirmation("This confirmation link is no longer valid.")
    email = payload['to']
    if email.lower() != user.email.lower():
        if User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
            raise InvalidEmailConfirmation(f"Another account already uses {email}.")
        user.email = email
        user.save(update_fields=['email'])
    user.bom_profile().mark_email_verified()
    return user
