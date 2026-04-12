"""
forms.py — FleetOps V2 Authentication
=======================================
A single custom AuthenticationForm subclass that injects our Tailwind design
system directly into Django's standard form widget attributes.

Why subclass rather than use a third-party package:
  - No crispy-forms, no django-widget-tweaks. Those add dependencies and
    template logic for a problem that is cleanly solved here in 40 lines.
  - Widget attrs are set once on the form class; every template that renders
    this form gets the correct styling for free.
  - The parent AuthenticationForm handles all authentication logic (brute-force
    protection via request binding, inactive user detection, etc.). We inherit
    all of that and only touch presentation.

Design tokens used (defined in base.html's tailwind.config):
  bg-fleet-bg         — dark input background
  border-fleet-border — default border
  text-fleet-text     — primary text
  font-mono           — monospace for credentials (load IDs, IDs feel "techy")
  focus:border-fleet-amber / focus:ring-fleet-amber/40 — amber focus ring
  placeholder:text-fleet-faint — subtle placeholder
"""

from django.contrib.auth.forms import AuthenticationForm
from django.utils.translation import gettext_lazy as _


# Shared Tailwind classes applied to every text input on the login form.
# Extracted to a constant so username and password stay in sync visually
# without duplicating the class string.
_INPUT_CLASSES = (
    "w-full px-3 py-2.5 rounded-lg border border-fleet-border "
    "bg-fleet-bg text-fleet-text text-sm font-mono "
    "placeholder:text-fleet-faint "
    "focus:outline-none focus:border-fleet-amber focus:ring-1 "
    "focus:ring-fleet-amber/40 transition-colors duration-150 "
    # Remove browser-native autofill yellow background (webkit only).
    "[&:-webkit-autofill]:shadow-[inset_0_0_0_1000px_#0b1120] "
    "[&:-webkit-autofill]:[color-scheme:dark]"
)


class FleetAuthForm(AuthenticationForm):
    """
    Tailwind-styled authentication form for FleetOps V2.

    Inherits Django's AuthenticationForm unchanged except for widget
    presentation. The parent class:
      - Calls authenticate() and login() internally.
      - Raises ValidationError on bad credentials (displayed as non-field errors).
      - Detects inactive accounts and raises a separate error.
      - Binds to request for rate-limiting hooks.

    Template usage:
        {{ form.username }}  — renders the styled input directly
        {{ form.password }}  — ditto
        {{ form.non_field_errors }} — credential errors, rendered manually
                                      in the template for full styling control.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # ── Username field ────────────────────────────────────────────────
        self.fields['username'].widget.attrs.update({
            'class':       _INPUT_CLASSES,
            'placeholder': 'Username',
            'autofocus':   True,
            'autocomplete': 'username',
            'spellcheck':  'false',
        })
        self.fields['username'].label = ''  # Label rendered manually in template.

        # ── Password field ────────────────────────────────────────────────
        self.fields['password'].widget.attrs.update({
            'class':       _INPUT_CLASSES,
            'placeholder': 'Password',
            'autocomplete': 'current-password',
        })
        self.fields['password'].label = ''  # Label rendered manually in template.