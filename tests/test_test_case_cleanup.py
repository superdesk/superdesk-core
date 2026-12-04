import gc
import weakref
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, call, patch

from superdesk.core.app import SuperdeskAsyncApp
from superdesk.factory.app import SuperdeskApp
from superdesk.tests import AsyncFlaskTestCase, AsyncTestCase, MockWSGI, setup, stop_previous_app
from superdesk.tests import TestCase as FlaskTestCase


class AppReference:
    def __init__(self, app):
        self.app = app


class TestClassCleanup(IsolatedAsyncioTestCase):
    async def test_first_async_class_is_replaced_by_default_flask_class(self):
        class AsyncCase(AsyncTestCase):
            pass

        class FlaskCase(FlaskTestCase):
            pass

        with patch.dict(setup.__dict__, clear=True), patch("superdesk.core.app._global_app", None):
            try:
                await AsyncCase.asyncSetUpClass()
                async_app = AsyncCase.app
                await AsyncCase.asyncTearDownClass()

                await FlaskCase.asyncSetUpClass()

                self.assertIsInstance(FlaskCase.app, SuperdeskApp)
                self.assertIsNot(FlaskCase.app, async_app)
                self.assertFalse(async_app.running)
            finally:
                if "test_context" in FlaskCase.__dict__:
                    await FlaskCase.test_context.pop()
                await stop_previous_app()
                await FlaskCase.asyncTearDownClass()

    async def test_stops_standalone_async_app_after_connection_cleanup(self):
        with (
            patch("superdesk.core.app._global_app", None),
            patch("superdesk.tests.cleanup_async_db_connections", new_callable=AsyncMock) as cleanup,
        ):
            app = SuperdeskAsyncApp(MockWSGI(config={}))
            app.start()
            lifecycle = Mock()
            lifecycle.attach_mock(cleanup, "cleanup")
            app.on_app_shutdown.connect(lifecycle.shutdown)

            with patch.object(setup, "app", app, create=True):
                await stop_previous_app()

            self.assertEqual(lifecycle.mock_calls, [call.cleanup(app), call.shutdown(app)])
            self.assertFalse(app.running)

    async def test_stops_wsgi_backed_async_app_after_connection_cleanup(self):
        with (
            patch("superdesk.core.app._global_app", None),
            patch("superdesk.tests.cleanup_db_connections", new_callable=AsyncMock) as cleanup_wsgi,
            patch("superdesk.tests.cleanup_async_db_connections", new_callable=AsyncMock) as cleanup_async,
        ):
            async_app = SuperdeskAsyncApp(MockWSGI(config={}))
            async_app.start()
            app = Mock(spec=SuperdeskApp, async_app=async_app)
            lifecycle = Mock()
            lifecycle.attach_mock(cleanup_wsgi, "cleanup_wsgi")
            lifecycle.attach_mock(cleanup_async, "cleanup_async")
            async_app.on_app_shutdown.connect(lifecycle.shutdown)

            await stop_previous_app(SimpleNamespace(app=app))

            self.assertEqual(
                lifecycle.mock_calls,
                [call.cleanup_wsgi(app), call.cleanup_async(async_app), call.shutdown(async_app)],
            )
            self.assertFalse(async_app.running)

    async def test_flask_test_class_releases_its_app_references(self):
        class Case(AsyncFlaskTestCase):
            pass

        app = AppReference(None)
        app_ref = weakref.ref(app)
        Case.app = app
        Case.async_app = AppReference(app)
        Case.client = AppReference(app)
        Case.test_client = AppReference(app)
        Case.test_context = AppReference(app)
        Case.mail = AppReference(app)
        Case._config_backup = {"app": app}
        del app

        current_app = AppReference(None)
        with patch.object(setup, "app", current_app, create=True):
            await Case.asyncTearDownClass()
            self.assertIs(setup.app, current_app)

        gc.collect()
        self.assertIsNone(app_ref())
        for name in ("app", "async_app", "client", "test_client", "test_context", "mail", "_config_backup"):
            self.assertNotIn(name, Case.__dict__)

    async def test_async_test_class_releases_only_its_own_app(self):
        class Parent(AsyncTestCase):
            pass

        class Case(Parent):
            pass

        parent_app = AppReference(None)
        Parent.app = parent_app
        app = AppReference(None)
        app_ref = weakref.ref(app)
        Case.app = app
        del app

        await Case.asyncTearDownClass()

        self.assertIsNone(app_ref())
        self.assertNotIn("app", Case.__dict__)
        self.assertIs(Parent.app, parent_app)
