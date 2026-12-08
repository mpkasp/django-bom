from django import template

from bom.utils import user_display_name

register = template.Library()


@register.filter
def display_name(user):
    return user_display_name(user) if user else ''
