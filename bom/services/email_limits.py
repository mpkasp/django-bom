from django.core.cache import cache

EMAILS_PER_USER_PER_HOUR = 20


class EmailLimitReached(Exception):
    pass


def count_email_sent_by(user):
    """Invites and email changes go to any address a person types, so each account can only send so many an hour."""
    cache_key = f'bom-emails-sent:{user.pk}'
    sent = cache.get(cache_key, 0) + 1
    if sent > EMAILS_PER_USER_PER_HOUR:
        raise EmailLimitReached("You've sent too many emails in the last hour. Try again later.")
    cache.set(cache_key, sent, timeout=60 * 60)
