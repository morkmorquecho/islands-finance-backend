from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from ledger.models import Transaction
from ledger.services import current_asset_quantity, current_cash_balance
from portfolio.models import Island, Module

User = get_user_model()


class TransactionAmountTests(APITestCase):
    url = "/api/v1/transactions/"

    def setUp(self):
        self.user = User.objects.create_user(
            username="inversor", email="inversor@example.com", password="ClaveSegura123!"
        )
        module = Module.objects.create(user=self.user, name="Todo", type=Module.Type.SAVINGS)
        self.cash = Island.objects.create(
            user=self.user, module=module, name="Nu", kind=Island.Kind.CASH, currency="MXN"
        )
        self.asset = Island.objects.create(
            user=self.user, module=module, name="Bitcoin", kind=Island.Kind.ASSET,
            asset_type=Island.AssetType.CRYPTO, symbol="bitcoin", currency="USD",
        )
        self.today = timezone.localdate()
        self.deposit = Transaction.objects.create(
            user=self.user, island=self.cash, type="deposit", date=self.today,
            amount=Decimal("1000.00"),
        )
        self.buy = Transaction.objects.create(
            user=self.user, island=self.asset, type="buy", date=self.today,
            quantity=Decimal("2"), price_at_tx=Decimal("100.00"),
        )
        self.client.force_authenticate(self.user)

    def post(self, island, tx_type, **values):
        return self.client.post(
            self.url,
            {"island": island.pk, "type": tx_type, "date": self.today.isoformat(), **values},
            format="json",
        )

    def test_negative_or_zero_cash_amount_is_rejected(self):
        for tx_type in ("deposit", "withdrawal", "expense"):
            for amount in ("-100.00", "0"):
                with self.subTest(type=tx_type, amount=amount):
                    response = self.post(self.cash, tx_type, amount=amount)
                    self.assertEqual(response.status_code, 400)

    def test_negative_withdrawal_does_not_increase_balance(self):
        self.post(self.cash, "withdrawal", amount="-100.00")
        self.assertEqual(current_cash_balance(self.cash), Decimal("1000.00"))

    def test_negative_or_zero_asset_quantity_is_rejected(self):
        for tx_type in ("buy", "sell"):
            for quantity in ("-1", "0"):
                with self.subTest(type=tx_type, quantity=quantity):
                    response = self.post(
                        self.asset, tx_type, quantity=quantity, price_at_tx="100.00"
                    )
                    self.assertEqual(response.status_code, 400)

    def test_negative_sale_does_not_increase_holdings(self):
        self.post(self.asset, "sell", quantity="-1", price_at_tx="100.00")
        self.assertEqual(current_asset_quantity(self.asset), Decimal("2"))

    def test_negative_price_is_rejected(self):
        response = self.post(self.asset, "buy", quantity="1", price_at_tx="-100.00")
        self.assertEqual(response.status_code, 400)

    def test_edit_to_negative_amount_is_rejected(self):
        response = self.client.patch(
            f"{self.url}{self.deposit.pk}/", {"amount": "-5.00"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.amount, Decimal("1000.00"))

    def test_valid_withdrawal_reduces_balance(self):
        response = self.post(self.cash, "withdrawal", amount="100.00")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(current_cash_balance(self.cash), Decimal("900.00"))

    def test_smallest_valid_values_are_accepted(self):
        self.assertEqual(self.post(self.cash, "deposit", amount="0.01").status_code, 201)
        response = self.post(self.asset, "buy", quantity="0.00000001", price_at_tx="0")
        self.assertEqual(response.status_code, 201)
