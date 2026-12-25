from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from goals.models import Goal
from goals.services import sync_completions
from ledger.models import Transaction
from portfolio.models import Island, Module

User = get_user_model()


class GoalTestCase(APITestCase):
    url = "/api/v1/goals/"

    def setUp(self):
        self.user = User.objects.create_user(
            username="ahorrador", email="ahorrador@example.com", password="ClaveSegura123!"
        )
        module = Module.objects.create(user=self.user, name="Ahorros", type=Module.Type.SAVINGS)
        self.island = Island.objects.create(
            user=self.user, module=module, name="Nu", kind=Island.Kind.CASH, currency="MXN"
        )
        self.today = timezone.localdate()
        self.client.force_authenticate(self.user)

    def payload(self, **overrides):
        return {
            "island": self.island.pk,
            "target_amount": "1500.00",
            "frequency_days": 15,
            "start_date": self.today.isoformat(),
            **overrides,
        }

    def create_goal(self, **overrides):
        return Goal.objects.create(**{
            "user": self.user,
            "island": self.island,
            "target_amount": Decimal("1500.00"),
            "frequency_days": 15,
            "start_date": self.today,
            **overrides,
        })


class GoalFrequencyTests(GoalTestCase):
    def test_create_accepts_one_day_frequency(self):
        response = self.client.post(self.url, self.payload(frequency_days=1), format="json")
        self.assertEqual(response.status_code, 201)

    def test_create_rejects_zero_frequency(self):
        response = self.client.post(self.url, self.payload(frequency_days=0), format="json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Goal.objects.exists())

    def test_update_rejects_zero_frequency(self):
        goal = self.create_goal()
        response = self.client.patch(
            f"{self.url}{goal.pk}/", {"frequency_days": 0}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        goal.refresh_from_db()
        self.assertEqual(goal.frequency_days, 15)

    def test_sync_terminates_for_goal_already_saved_with_zero_frequency(self):
        """Rows saved before the validation existed must not hang the server."""
        goal = self.create_goal(frequency_days=0)
        steps = 0

        def limited_timedelta(*args, **kwargs):
            nonlocal steps
            steps += 1
            if steps > 100:
                self.fail("sync_completions loops forever when frequency_days is 0")
            return timedelta(*args, **kwargs)

        with patch("goals.services.timedelta", side_effect=limited_timedelta):
            self.assertEqual(sync_completions(goal), [])

    def test_sync_creates_one_row_per_period(self):
        goal = self.create_goal(start_date=self.today - timedelta(days=30))
        dates = [completion.expected_date for completion in sync_completions(goal)]
        self.assertEqual(
            dates,
            [self.today - timedelta(days=30), self.today - timedelta(days=15), self.today],
        )


class GoalAmountTests(GoalTestCase):
    def mark(self, goal, **data):
        return self.client.post(
            f"{self.url}{goal.pk}/completions/mark/",
            {"expected_date": self.today.isoformat(), **data},
            format="json",
        )

    def test_create_rejects_non_positive_target(self):
        for target in ("-1500.00", "0"):
            with self.subTest(target=target):
                response = self.client.post(
                    self.url, self.payload(target_amount=target), format="json"
                )
                self.assertEqual(response.status_code, 400)

    def test_mark_rejects_non_positive_amount(self):
        goal = self.create_goal()
        for amount in ("-500.00", "0"):
            with self.subTest(amount=amount):
                response = self.mark(goal, actual_amount=amount)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(Transaction.objects.exists())

    def test_mark_rejects_goal_already_saved_with_negative_target(self):
        response = self.mark(self.create_goal(target_amount=Decimal("-1500.00")))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Transaction.objects.exists())

    def test_mark_creates_deposit_for_given_amount(self):
        response = self.mark(self.create_goal(), actual_amount="500.00")
        self.assertEqual(response.status_code, 200)
        deposit = Transaction.objects.get()
        self.assertEqual((deposit.type, deposit.amount), ("deposit", Decimal("500.00")))

    def test_mark_defaults_to_target_amount(self):
        response = self.mark(self.create_goal())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Transaction.objects.get().amount, Decimal("1500.00"))
