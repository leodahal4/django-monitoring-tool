import importlib
import time
from unittest.mock import Mock, patch

from django.test import TestCase, Client, override_settings
from django.urls import reverse

from prometheus_client import REGISTRY

from django_health_metrics import views
from django_health_metrics.views import HealthChecker, checker


class HealthViewTests(TestCase):
    def setUp(self):
        self.client = Client()

    def test_health_view(self):
        response = self.client.get(reverse('health'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('memory', response.json())

    def test_health_view_reports_not_connected_when_unconfigured(self):
        response = self.client.get(reverse('health'))
        data = response.json()
        for service in ('redis', 'database', 'cache', 'rabbitmq', 'elasticsearch', 'celery', 'mongodb'):
            self.assertEqual(data[service]['status'], 'not_connected', msg=service)

    def test_metrics_view(self):
        response = self.client.get(reverse('metrics'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/plain')


class HealthCheckerRegressionTests(TestCase):
    """Regression tests for bugs found while verifying 1.0.1 against a real Django project."""

    def setUp(self):
        self.checker = HealthChecker()

    @override_settings(ENABLE_ELASTICSEARCH_CHECK=True, ELASTICSEARCH_HOST='http://fake:9200')
    @patch('django_health_metrics.views.Elasticsearch')
    def test_elasticsearch_check_reports_unhealthy_on_failed_ping(self, mock_es_cls):
        mock_es_cls.return_value.ping.return_value = False
        result = self.checker.check_elasticsearch()
        self.assertEqual(result, {"status": "unhealthy", "message": "Elasticsearch ping failed"})

    @override_settings(ENABLE_ELASTICSEARCH_CHECK=True, ELASTICSEARCH_HOST='http://fake:9200')
    @patch('django_health_metrics.views.Elasticsearch')
    def test_elasticsearch_check_healthy_when_ping_succeeds(self, mock_es_cls):
        mock_es_cls.return_value.ping.return_value = True
        result = self.checker.check_elasticsearch()
        self.assertEqual(result, {})

    @override_settings(ENABLE_CELERY_CHECK=True, CELERY_BROKER_URL='redis://fake')
    @patch('django_health_metrics.views.Celery')
    def test_celery_check_reports_unhealthy_when_no_workers_respond(self, mock_celery_cls):
        mock_celery_cls.return_value.control.ping.return_value = []
        result = self.checker.check_celery()
        self.assertEqual(result, {"status": "unhealthy", "message": "No workers responded"})

    @override_settings(ENABLE_CACHE_CHECK=True)
    @patch('django_health_metrics.views.cache')
    def test_cache_check_reports_unhealthy_on_read_write_mismatch(self, mock_cache):
        mock_cache.get.return_value = 'not-ok'
        result = self.checker.check_cache()
        self.assertEqual(result, {"status": "unhealthy", "message": "Cache read/write failed"})

    def test_mongodb_check_not_connected_when_disabled(self):
        result = self.checker.check_mongodb()
        self.assertEqual(result, {"status": "not_connected"})

    @override_settings(ENABLE_MONGODB_CHECK=True, MONGODB_URI='mongodb://fake:27017')
    @patch('django_health_metrics.views.MongoClient')
    def test_mongodb_check_healthy_when_ping_succeeds(self, mock_mongo_cls):
        mock_mongo_cls.return_value.admin.command.return_value = {"ok": 1.0}
        result = self.checker.check_mongodb()
        self.assertEqual(result, {})
        mock_mongo_cls.return_value.admin.command.assert_called_once_with('ping')

    @override_settings(ENABLE_MONGODB_CHECK=True, MONGODB_URI='mongodb://fake:27017')
    @patch('django_health_metrics.views.MongoClient')
    def test_mongodb_check_unhealthy_on_connection_error(self, mock_mongo_cls):
        mock_mongo_cls.return_value.admin.command.side_effect = Exception('connection refused')
        result = self.checker.run_check(self.checker.check_mongodb)
        self.assertEqual(result['status'], 'unhealthy')
        self.assertIn('connection refused', result['message'])

    def test_is_configured_picks_up_settings_changed_after_first_check(self):
        """Regression test: _is_configured used to be @lru_cache'd on the module-level
        singleton, so the first (disabled) result stuck forever even after settings changed."""
        self.assertFalse(checker._is_configured('redis'))
        with self.settings(ENABLE_REDIS_CHECK=True, REDIS_HOST='h', REDIS_PORT=1, REDIS_DB=0):
            self.assertTrue(checker._is_configured('redis'))
        self.assertFalse(checker._is_configured('redis'))

    @override_settings(CUSTOM_URLS_TO_CHECK=['http://up', 'http://error', 'http://down'])
    def test_custom_urls_unhealthy_when_any_url_fails(self):
        def get(url, timeout):
            if url == 'http://down':
                raise Exception('connection refused')
            return Mock(status_code=200 if url == 'http://up' else 404)

        with patch.object(checker._requests_session, 'get', side_effect=get):
            result = self.client.get(reverse('health')).json()['custom_urls']
        self.assertEqual(result['status'], 'unhealthy')
        self.assertEqual(result['urls'], {
            'http://up': {'status': 'healthy'},
            'http://error': {'status': 'unhealthy', 'message': 'HTTP 404'},
            'http://down': {'status': 'unhealthy', 'message': 'connection refused'},
        })

    @override_settings(CUSTOM_URLS_TO_CHECK=['http://up'])
    def test_custom_urls_healthy_when_all_succeed(self):
        with patch.object(self.checker._requests_session, 'get', return_value=Mock(status_code=200)):
            result = self.checker.check_custom_urls()
        self.assertEqual(result, {'status': 'healthy', 'urls': {'http://up': {'status': 'healthy'}}})

    def test_histogram_setting_loads_and_records_seconds(self):
        """Enabling the histogram used to crash on import with a duplicate metric name."""
        def check_slow():
            time.sleep(0.02)

        try:
            with self.settings(PROMETHEUS_HISOGRAM_ENABLED=True):
                importlib.reload(views)
                result = views.checker.run_check(check_slow)
            self.assertEqual(result['status'], 'healthy')
            total = REGISTRY.get_sample_value('health_check_latency_seconds_sum', {'service': 'slow'})
            self.assertGreaterEqual(total, 0.02)
            self.assertLess(total, 2)
        finally:
            if hasattr(views, 'health_check_latency'):
                REGISTRY.unregister(views.health_check_latency)
            importlib.reload(views)
