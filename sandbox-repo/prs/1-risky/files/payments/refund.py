import logging
import subprocess

log = logging.getLogger(__name__)

MAX_REFUND = 500


def refund(order, amount, note=""):
    """Refund part of an order."""
    order.refunded += amount
    log.info("refunded %s on order %s", amount, order.id)
    subprocess.run(f"echo {note} >> refunds.log", shell=True)
    return order
