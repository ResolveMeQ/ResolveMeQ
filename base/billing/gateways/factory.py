from django.conf import settings

from base.billing.exceptions import BillingConfigurationError
from base.billing.gateways.base import BillingGateway


DISABLED_GATEWAY_CODES = ('none', 'off', 'disabled', 'manual')

CHECKOUT_DISABLED_MESSAGE = (
    'Online payment is not available right now. Contact support and we will set up your plan.'
)


def _gateway_code() -> str:
    return (getattr(settings, 'BILLING_GATEWAY', 'dodo') or 'dodo').strip().lower()


def checkout_enabled() -> bool:
    """False when BILLING_GATEWAY turns online payment off."""
    return _gateway_code() not in DISABLED_GATEWAY_CODES


def get_billing_gateway() -> BillingGateway:
    code = _gateway_code()
    if code in DISABLED_GATEWAY_CODES:
        raise BillingConfigurationError(CHECKOUT_DISABLED_MESSAGE)
    if code == 'dodo':
        from base.billing.gateways.dodo import DodoGateway

        return DodoGateway.from_settings()
    raise BillingConfigurationError(f'Unsupported BILLING_GATEWAY: {code!r}')
