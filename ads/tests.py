from django.test import RequestFactory, SimpleTestCase

from .utils import can_view_dashboard, get_date_filters


class DashboardFilterTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_custom_period_uses_end_exclusive_datetime_bounds(self):
        request = self.factory.get('/ads/', {
            'start_date': '2025-02-01', 'end_date': '2025-02-28',
        })
        query, active = get_date_filters(request, strict=True)

        self.assertEqual(active['mode'], 'custom')
        bounds = dict(query.children)
        self.assertEqual(bounds['dateheurecargaison__gte'].date().isoformat(), '2025-02-01')
        self.assertEqual(bounds['dateheurecargaison__lt'].date().isoformat(), '2025-03-01')

    def test_invalid_or_unbounded_filters_are_rejected(self):
        for params in (
            {'start_date': '2025-02-01'},
            {'start_date': '2025-03-01', 'end_date': '2025-02-01'},
            {'start_date': '2010-01-01', 'end_date': '2025-01-01'},
            {'start_date': '0001-01-01', 'end_date': '0001-01-02'},
            {'year': '99999'},
        ):
            with self.subTest(params=params), self.assertRaises(ValueError):
                get_date_filters(self.factory.get('/ads/', params), strict=True)

    def test_dashboard_role_gate(self):
        class User:
            is_authenticated = True
            role_id = 7

        user = User()
        self.assertTrue(can_view_dashboard(user))
        user.role_id = 2
        self.assertFalse(can_view_dashboard(user))
