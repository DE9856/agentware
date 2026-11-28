import logging

log = logging.getLogger(__name__)

MAX_REFUND = 500


def refund(order, amount):
    """Refund part of an order."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    if amount > min(order.total, MAX_REFUND):
        raise ValueError("refund too large")
    order.refunded += amount
    log.info("refunded %s on order %s", amount, order.id)
    return order
