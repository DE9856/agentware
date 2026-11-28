from payments.refund import refund


class Order:
    def __init__(self):
        self.id, self.total, self.refunded = 1, 100, 0


def test_refund_adds_amount():
    assert refund(Order(), 10).refunded == 10
